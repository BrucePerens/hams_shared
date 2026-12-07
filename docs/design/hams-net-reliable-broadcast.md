# Reliable broadcast on the hams.com network (design note, draft)

Status: reviewed and ready to merge, 2026-12-04 (review findings folded in; decisions D1 to D11 are Bruce's, built to the recommended answers until he says otherwise). To-do: `night_shift_todo/high/hams-net-reliable-broadcast-crl-first.md` (hams_com).
Related: `docs/design/hams-ssh-unencrypted.md` (hams_shared PR #1617, the cached-CRL rule), `docs/explain/signing-keys-and-certificates.md` (hams_com, merged; gap G01).

## Goal and scope

Bruce's requirement: anyone can create a broadcast channel and anyone can subscribe. The revocation list (CRL) is the first channel, not a special case. A publisher sends once; subscribers on the hams.com network, including those behind AREDN RF hops, receive it reliably, with low overhead. Payloads are signed, so nothing that carries them is trusted. Nothing is encrypted.

Ships first: the CRL channel on the general mechanism, plus fixing the CRL's growth. Designed for but not shipped: root/CA updates, signed manifests, relay operator lists (all already signed by the relay issuer key), user channels.

## 1. The CRL itself (ships first)

### 1.1 Stop it growing (G01), shipped

G01 is fixed on main (hams_com `daemons/relay_ca/main.py`: `expired_serials` and `_publish_crl`, test `test_the_crl_drops_expired_certificates_and_stays_under_the_one_mib_reply_cap`). `_publish_crl` omits a revoked certificate once it is past its `notAfter` (RFC 5280 section 5.3.3; a node also rejects an expired certificate by date) and keeps the record in the signer's `revoked` table. There is no grace period: the first draft of this note proposed 30 days for slow clocks, and that is dropped (D7), because a node whose clock is that wrong has a larger problem than one CRL entry. The CRL is bounded by *live* revoked certificates, not by history. Nothing in this note's work changes it.

Size (my estimate, unmeasured): a DER CRL entry for a 64-bit serial with a date and reason is about 40 bytes (the JSON the signer returns is about 73 per entry, measured in G01). 100 live entries is about 4 KB, 2,000 is about 80 KB. Pruning bounds the full file; the delta of section 1.2 keeps the usual broadcast under about 250 bytes anyway (measured, the delta alone).

### 1.2 Delta protocol (Bruce's design): every file is opaque bytes

The CRL is not special. A channel's content is a file, a sequence of versions N-1, N, N+1; for the CRL, N is the CRL number.

**Message** (signed, section 2.2): `{channel, N, issued_at, pub_call, sha256 of the whole new file, delta_format, payload}`; N is the channel's `seq` (one counter, for the CRL the CRL number). The publisher signs every field but the payload, with `SHA-256(payload)` in its place (the relay issuer key for `hams.com` channels). `delta_format` is a one-byte tag so the format can change later: `0` = payload is the whole file (no delta), `1` = zstd patch-from (below); other values are reserved and a receiver that does not know the tag treats the message as a bare announcement and fetches the file. A message with an empty payload and format 0 is the **head**, about 190 bytes: "version N exists with this hash". The publisher sends format 0 with the whole file instead of a delta whenever the delta would not be smaller, and for every file once a week as the **whole-file broadcast fallback** (D9). In phase 1 (section 2.3) a whole file larger than one frame is announced by its head and fetched by HTTP; chunk push is phase 2.

**Subscriber.**
1. Check the envelope signature first. A forged message is dropped before any work is done on it.
2. Format 1 and it holds exactly N-1: apply the patch to its N-1 bytes. Anything else (a gap, a missing N-1, an unknown format): fetch the whole file with `GET /bcast/<channel>/<N>` from the publisher's HTTP source (`www.ham` for the CRL), or from an upstream cache.
3. `SHA-256(result)` must equal the announced hash, else fetch the whole file; a fetched file is checked against the same hash.
4. Content verification is separate and unchanged: the rebuilt CRL is verified against the pinned operating CA, with a number not lower than the one held. The envelope proves who sent the delta; the CA signature proves the CRL.
5. Replace the stored file atomically.

Deltas chain N-1 to N only. A node that missed some can fetch `GET /bcast/<channel>/delta/<N>` (a delta from its version to the current one, which `www.ham` composes from the 30 most recent versions it keeps), or the whole file. The daily "unchanged since" check is the head over HTTP: `GET /bcast/<channel>/head`, from `www.ham`, never the internet, so the path is exercised daily.

**Why this needs no canonical DER.** The CA's new signature (ECDSA is not deterministic) and the new header fields are just bytes that differ between versions N-1 and N, so they are part of the binary diff (about 100 bytes of it). The subscriber reconstructs the CA's exact file, and no one rebuilds a CRL from entries. The one condition is that entries are written in a stable order, so a new revocation is an insertion and not a reshuffle: the signer keeps one stable order (serial, or revocation time), a one-line rule in `lib.build_crl`, not a canonical encoding. I measured only the sorted case.

**Delta format (measured, 2026-12-04, this box).** I built real P-384 CRLs (100 and 2,000 revoked entries, DER, 41.5 bytes per entry, so the 40-byte estimate holds) and an operator-list JSON, then made the next version by a daily re-sign with no change, one added entry, five added, and ten pruned with three added. Sizes in bytes, delta from the previous version:

| case | whole file | zstd -19, whole | zstd patch-from | VCDIFF (xdelta3) | bsdiff |
|---|---|---|---|---|---|
| 100 entries, re-sign only | 4371 | 1633 | 141 | 146 | 319 |
| 100 entries, +1 | 4413 | 1643 | 164 | 170 | 366 |
| 100 entries, +5 | 4579 | 1691 | 224 | 239 | 460 |
| 100 entries, -10 +3 | 4083 | 1531 | 212 | 229 | 450 |
| 2,000 entries, re-sign only | 83194 | 24416 | 147 | 150 | 327 |
| 2,000 entries, +1 | 83234 | 24411 | 172 | 178 | 370 |
| 2,000 entries, +5 | 83401 | 24480 | 234 | 240 | 479 |
| 2,000 entries, -10 +3 | 82906 | 24331 | 242 | 258 | 471 |
| JSON list (5290 bytes), +1 entry | 5290 | 453 | 44 | 95 | 190 |

(Python `xdelta3` and `bsdiff4` wrappers and `zstd` 1.5.7 CLI, `--patch-from`, level 19; bsdiff here is bzip2-compressed as in the standard tool.) zstd patch-from and VCDIFF are within a few percent on DER and zstd is far better on text; bsdiff is about twice as large. Memory: all three need the old and new file in memory (bsdiff's diff step needs a suffix array, several times the file size, but that is done only by the publisher; bspatch needs the old file plus the patch); for files of 4 to 100 KB that is a few hundred kilobytes, no issue even on OpenWrt, and the subscriber's patch step is the cheap side in all three. For zstd patch-from the decoder needs a window as large as the file (the frame header says so, and the receiver caps it at 8 MiB: object size is capped at 64 KiB anyway). Availability: OpenWrt 24.10.5 (the version the AREDN release notes I read name; later AREDN releases may use a newer OpenWrt, recheck) packages `zstd` 1.5.7 and `libzstd`, and `bsdiff` 4.3, but I found no `xdelta3` in its x86_64 package index; Linux distributions all have zstd; Rust has the `zstd` crate (0.14.5, a binding to the C library, the one the relay would use) and `qbsdiff` (1.4.4); a Rust VCDIFF decoder (`vcdiff` 0.1.0) is barely used. RFC 3284 defines VCDIFF. **Pick: zstd patch-from, format tag 1**: smallest or equal everywhere, one library that also compresses a full file, packaged on the target OS. The wire bytes (channel ids, signing bytes, encoded head, whole-file and delta messages, the delta itself) are pinned by `docs/design/hams-net-bcast-vectors.json`, which the Rust crate (hams_open `daemons/hams_net_bcast`) and the Odoo module (hams_com `ham_net_bcast`) both test byte for byte. Before relying on it, a round-trip test between the `zstd` CLI (publisher side tooling) and the Rust crate must pass, since patch-from is the library's reference-prefix feature, not a separate format.

**Standard X.509 delta CRLs** (RFC 5280 section 5.2.4: critical DeltaCRLIndicator with BaseCRLNumber, FreshestCRL in the full CRL) were considered and are not used on the wire: they are a second CA-signed object that a verifier must merge with the base at validation time (OpenSSL only with `X509_V_FLAG_USE_DELTAS`), and a byte-level delta also works for every other file. Only the idea is kept.

**General pattern.** The same message serves any channel carrying a file: version, whole-file hash, binary delta, signed; whole-file broadcast weekly and on demand; the receiver verifies the content by whatever the file carries (CA signature for a CRL, a manifest signature, nothing extra for a plain list), the envelope signature covering the rest.

## 2. The general mechanism ("channels")

### 2.1 Channel identity

A channel is `(namespace, name)`, on the wire `channel_id = SHA-256("hams-bcast-v1\0" || namespace || 0x00 || name)[0..16]`.

- **Licensed publisher:** namespace is the callsign from the publisher's hams.com identity certificate (e.g. `K6BP/net-bulletin`). Each message is signed with a key whose certificate chains to the pinned Identity Root, is unrevoked per the cached CRL, and names that callsign. Nobody else can sign for `K6BP/...`, so no squatting or impersonation, and no registry. The certificate is not the namespace because certificates rotate (4-hour shared-computer, 24-hour and ten-year ones all exist); the callsign is stable and CA-certified. Callsign reassignment hands the channel names to the new holder, as the callsign itself passes.
- **Key-only publisher:** namespace is `key:` + SHA-256 of the public key. Same signing, no certificate, no identity claim. Decision D3 covers what may be done with these.
- **hams.com channels:** namespace `hams.com`; messages signed by the relay issuer key (P-256, HSM), which already signs operator lists and manifests. The CRL channels are `hams.com/crl-identity` and `hams.com/crl-relay`. The CRL object additionally carries the CA's own signature, and that is what the node trusts.

This departs slightly from "creator's key plus a name": for a callsign publisher the namespace is the certified callsign, so a key change does not orphan subscribers.

### 2.2 Messages

A message is the signed tuple of section 1.2 plus a certificate fingerprint, and its payload (a delta or one frame-sized piece) is at most 64 KiB, and a whole file fetched by HTTP at most 1 MiB (decision D4); the head carries the namespace and name in clear, and a receiver checks that they hash to `channel_id`. Replay protection is `seq`: a per-channel counter set by the publisher, strictly increasing; a message with `seq` not above the highest accepted is dropped (this is the duplicate suppression, one integer per channel per node). The certificate leaf (about 700 bytes) is sent only on request by fingerprint, since the intermediates are pinned in every node. **`seq` amendment (requested by the host-table note, section 2 rule 4).** The highest accepted `seq` is kept per channel *and per signing-certificate serial*, so a publisher whose certificate rotated (a new serial, `seq` restarting) is not locked out. A message from a different serial than the stored version's is accepted when its certificate's `notBefore` is later than the stored version's certificate's `notBefore` (it is the newer certificate of the same callsign); an older certificate's message is dropped. The stored version records the serial and `notBefore`. For `hams.com` channels the issuer key never changes serial, so nothing differs.

A message is verified against the certificate's validity at `issued_at`, with `issued_at` no more than 24 hours ahead of the receiver's clock; a certificate that appears in the cached CRL at all is refused (the check is at receipt, a revoked certificate's messages are not accepted whatever `issued_at` says). A CRL message is exempt from the `issued_at` clock check, since the CA's signature and the CRL number decide it; this lets a node with a slow clock recover.

Residual risk, accepted: a stolen key whose certificate has expired (and whose CRL entry is therefore pruned, section 1.1) could sign a back-dated `issued_at` with a higher `seq`. Two rules limit it. `www.ham` accepts a post only if the certificate is valid at `www.ham`'s own clock now and `issued_at` is within 24 hours of that clock, so nothing reaches the tree through the rendezvous; and a node accepts pushes and heads only from its configured upstream (the cookie in section 2.3), never from an arbitrary source. A node fetching from an untrusted upstream cache is exposed until the message is superseded.

**HTTP transfer encoding.** `GET /bcast/<channel>/<N>` and `.../delta/<N>` may be sent with HTTP `Content-Encoding` (zstd or gzip) when the client's `Accept-Encoding` allows; the announced SHA-256 and the 1 MiB cap are over the decoded bytes, and a decoder caps its output at the cap. The wire message and the delta of section 1.2 are unchanged.

Channel kind, a flag in the head: `latest_only` (a state: CRL, manifest, operator list; a node needs only the newest, a gap in `seq` is fine) or `log` (every message matters; a gap is fetched, section 2.5). Only `latest_only` ships first.

### 2.3 Distribution: subscriptions form a tree toward www.ham

`www.ham` is the rendezvous and archive for every channel: publishers post messages to it (HTTP `POST /bcast/<channel>`, verified there), and it keeps the last 30 versions of a `latest_only` channel (the deltas of section 1.2 need them), or the last 1 MiB / 30 days of a `log` channel (decision D4).

- A node (or a relay serving local apps) that wants a channel sends `SUB(channel_id, have_seq)` by UDP to its **upstream**: a relay operator's configured choice, default `www.ham`; configured upstreams form a tree rooted at `www.ham`, and a node refuses a `SUB` from its own upstream (no loops). Soft state: repeated every 10 minutes, dropped after 30. The upstream answers a `SUB` with an 8-byte cookie that the next refresh must echo (so a spoofed source address creates no state and no reflection), and keeps at most 64 channels per neighbour.
- A node with at least one downstream subscriber for a channel subscribes upstream itself; with none it sends nothing. A channel nobody subscribes to costs no airtime and no state. This is the control on "anyone may publish": traffic follows demand, with no gatekeeping.
- A delta that fits in one frame (1200 bytes, the usual case) is pushed whole and applied as in section 1.2; otherwise, a node on receiving a new head (a push of about 200 bytes from upstream) verifies it, drops duplicates, forwards the head to its downstream subscribers, and each subscriber then fetches the object by HTTP (`GET /bcast/<channel>/<seq>`), which the node serves from cache and fetches upstream once. Each link carries the object once per downstream child, not once per subscriber on the far side. This **HTTP cache tree** is phase 1.
- Islands: a mesh cut off from `www.ham` cannot reach the rendezvous. Later step: `SUB` for a channel nobody upstream knows is forwarded to all neighbours with a hop limit of 8 and dedup by nonce; the first node holding the channel (or the publisher's own relay) answers. Not shipped first.
- Discovery: `GET /bcast/` on www.ham lists the channels it holds. A publisher may be listed or unlisted; subscribing needs only the id. No further directory.

### 2.4 Phase 2 (not shipped first): chunk push with NACK repair

Where many subscribers share a link (a hub site's LAN, or our own shared RF segment), pushing the object once beats N fetches. Phase 2: the node sends the object as numbered 1000-byte chunks, to a link-scope multicast group (hop limit 1, `ff02::` or `224.0.0.x`) or unicast where the link has none. Receivers that miss chunks send a bitmap NACK after a random delay of 0 to 2 seconds, and drop the NACK if they hear the repair first (NORM's feedback suppression). After 3 rounds a receiver falls back to the HTTP fetch of phase 1, so there is one reliability backstop, not two protocols. No congestion control: each link has a fixed configured byte budget (section 5).

### 2.5 Catch-up

A node that was offline asks `GET /bcast/<channel>/head` (and for a `log` channel `GET .../since/<seq>`) from `www.ham` or its upstream cache, exactly the path it uses daily. Nothing else is needed. `have_seq` in `SUB` lets an upstream push a missed head at once.

### 2.6 Decentralized operation without www.ham (proposed, not decided)

Sections 2.3 to 2.5 assume a tree rooted at `www.ham`. The link-state routing proposal (hams_com `docs/proposals/IPV6_LINK_STATE_ROUTING.md`, awaiting Bruce) needs the same messages to travel with no `www.ham` and no hams.com in the path. The message, channel, signing and delta of sections 1.2 and 2.2 do not change. It relies on these additions, for routing channels only:

- **Neighbour flooding instead of the tree.** A router that accepts a new message (the existing `seq` rule) forwards it to every neighbour except the sender. `seq` is the duplicate suppression and the loop stop; there is no tree, so "loops cannot form because `www.ham` is the root" (4a) does not hold here, and `seq` is what holds. Link-scope traffic is sent at hop limit 1.
- **Catch-up between neighbours.** The periodic hello carries a SHA-256 over the sorted `(channel id, stored seq)` list. Equal hashes: nothing more. Different: the neighbours swap the lists and the one that is behind fetches. The comparison uses the **stored** `seq`, not the highest accepted one: `receive` records a `seq` as accepted before the file is stored, so a failed fetch must be retried from the comparison, not from a repeated head.
- **Any holder serves.** A router that holds a channel serves `GET /bcast/<channel>/head`, `/<seq>` and `/delta/<seq>` to its neighbours as `www.ham` does (current file and last message only; the delta only from exactly one version back). The requester checks the announced hash, so no neighbour is trusted for the bytes. `www.ham` is one more holder.
- **Discovery** by a signed list of the publishers that may publish (for routing, the hub list), from which channel ids are computed; no directory.
- **Max age and refresh.** The publisher re-issues daily; a receiver drops a publisher's state after 3 days without a higher `seq`, counted on the receiver's monotonic clock, not on `issued_at`.
- **Clock.** Such a channel is exempt from the 24-hour-ahead `issued_at` check, as the CRL is (section 2.2), so a slow clock never drops updates.
- **Airtime caps (section 5, D2).** The proposal assumes none, following Bruce's ruling against rate limits; section 5 and D2 should be dropped or made not to apply to these channels when he decides.

Not decided: whether routing is built this way at all.

## 3. What the existing protocols give (researched)

- **NORM, RFC 5740** (NACK-oriented reliable multicast): sender multicasts, receivers send NACKs with randomised backoff and suppression; feedback can be multicast or unicast to the sender, who then relays the feedback state to the group; it includes congestion control and GRTT estimation; FEC-based repair. Designed for IP multicast routing or unicast return paths ("generic IP multicast routing and forwarding services", abstract). Reused: the NACK suppression idea (phase 2). Not used: the protocol itself, its congestion control and its per-sender state are heavy for a 4 KB object and a few messages a day, and it assumes a multicast-capable path, which AREDN does not give (section 4). Source: https://www.rfc-editor.org/rfc/rfc5740.txt.
- **FLUTE, RFC 6726 / ALC**: unidirectional file delivery by a repeating "carousel" with a File Delivery Table (XML) and FEC; built for multicast and one-way links. Costs: the carousel transmits whether or not anyone is listening, so on RF it spends airtime constantly unless it is gated by subscriptions (which reduces it to what we do); the FDT must itself be authenticated (RFC 6726 section 7.3.2 says integrity and sender checks on FDT instances are RECOMMENDED), which our signed head already is. Not adopted. Source: https://www.rfc-editor.org/rfc/rfc6726.txt.
- **RaptorQ, RFC 6330**: systematic fountain code, source blocks of 1 to 56,403 symbols; decoding fails at most 1 in 100 with K' symbols received, 1 in 10,000 with K'+1, 1 in 1,000,000 with K'+2 (RFC 6330 section 5.8). It earns its place only on **one-way or very lossy links with many receivers**, where NACKs are impossible or storm. We have no such link now. A Rust implementation exists, crate `raptorq` 2.0.2 (Apache-2.0, https://crates.io/crates/raptorq, repository github.com/cberner/raptorq, checked 2026-12-04); adding repair symbols later fits the phase 2 chunk format. Decision D5.
- **Gossip in the relay (`daemons/hams_local_relay/src/multi_op_log.rs`)**: events signed by the origin (ed25519, domain-separated `signing_bytes`), deduplicated by `(node_id, sequence)` in `seen`, with a 1-hour/100,000-entry bound on unverified keys, capped at 1000 events. We reuse the pattern (origin signature, one monotonic sequence, bounded dedup memory). We do not reuse the transport: `events_to_gossip` resends all the relay's own `friends` and `public` events to its friended peers each round, and it is limited to friended relays over Noise, so it is wrong for a 4 KB-to-64 KB object and for anyone-may-subscribe.

## 4. Does AREDN forward multicast? (researched; no)

Checked against AREDN source (`github.com/aredn/aredn` and `aredn_packages`, shallow clones at `b28374b`, 2026-12-04):

- OLSR is gone: release notes for the 4.x line say "Babel only routing. OLSR is no longer available." (`RELEASE_NOTES.md`). OLSR had a Basic Multicast Forwarding plugin (`olsrd-mod-bmf`, `net/olsrd/Makefile` in aredn_packages); it went with OLSR.
- Babel (`net/babel/files/babel.conf`) is a unicast route distributor: it uses the link-local group `ff02::1:6` only for its own protocol messages on each link, and carries IPv4 `10.x` routes with `v4-via-v6 true`; it builds no multicast distribution trees.
- The AREDN build config sets `CONFIG_KERNEL_IP_MROUTE=n` (`configs/common.config`), so the kernel has no IPv4 multicast routing, and I found no `smcroute`, `pimd`, `mrouted` or IGMP-proxy package in either repo. I found no IPv6 multicast routing setup either. Conclusion: neither IPv4 nor IPv6 multicast crosses an AREDN hop. The `multicast_to_unicast` options in `node-setup` only change how multicast on a single WiFi segment is sent (release notes: kept on for point-to-point links, off for WiFi).
- The stock firewall (`files/etc/config/firewall`) accepts at the node itself from the mesh (`wifi` zone) only ping, TCP 2222, TCP 8080 and 80 and UDP 698; I did not read the forwarding rules, so how a mesh peer reaches a UDP port on a relay behind an AREDN node must be tested on a real node (to-do).

So: **relay-by-subscribers over routed unicast** (section 2.3). Link-scope multicast is used only on a single shared segment, never across hops, and AREDN is not assumed to forward it. Our relays are hosts behind AREDN nodes, so between nodes everything is routed unicast anyway.

## 4a. Do we tunnel through AREDN? (Bruce's question)

**Lead option, recommended: no tunnel.** The broadcast needs no IP multicast. Relays and subscribers send unicast UDP (and HTTP) to each other across AREDN: an application-level overlay that follows subscriptions (section 2.3). It runs over any IP path, AREDN included. Per-packet cost is only our own frame header (about 40 bytes); frames stay under 1200 bytes so there is no IP fragmentation on any hop (the HTTP fetch is TCP and sizes itself by path MTU discovery); loops cannot form because `www.ham` is the root, `SUB` goes strictly to one upstream per node, and heads are forwarded only down the subscription tree and dropped when `seq` is not new; when AREDN reroutes, nothing in the overlay changes, since we address relays by IP and let AREDN's Babel route the unicast (a soft-state `SUB` that is lost is simply repeated within 10 minutes).

**Generic overlay, only if some other hams.com traffic needs real multicast or L2 across AREDN.** Options, all unencrypted (RFC-defined, UDP-carried): GRE-in-UDP (RFC 8086), VXLAN (RFC 7348), Geneve (RFC 8926). Never WireGuard or IPsec ESP over RF: encrypted, and the amateur rules forbid obscuring the meaning (97.113(a)(4)); the boundary drops it. Costs, all from the RFCs' header formats: outer IPv4 20 + UDP 8 bytes, plus GRE 4 (8 with key), or VXLAN 8 and an inner Ethernet header 14, or Geneve 8 (plus options) and 14. About 32 bytes or more per packet (more with Geneve options), which is under 3 percent on a 1200-byte packet but 30 percent or more on a 100-byte one. MTU: the inner path MTU is the outer minus that overhead, and RFC 8086 section 4.1 has the ingress fragment when the inner packet does not fit; AREDN's WireGuard tunnels already default to an MTU of 1280 (release notes), so an overlay must set the inner MTU to about 1280 or lower and clamp TCP MSS. Loops: a point-to-multipoint overlay carrying multicast needs a loop-free tree or per-packet TTL/hop count and split horizon; VXLAN and Geneve carry Ethernet frames, which have no TTL, and rely on spanning tree or a hub topology, so we would run a hub-and-spoke overlay with `www.ham` or a regional relay as hub (a star has no loops) and still need duplicate suppression. Route changes: the outer packet is ordinary unicast IP, so AREDN rerouting is invisible to it except for reordering and a brief loss; the overlay needs a keepalive (about 30 seconds) to notice a dead endpoint.

**Authentication a generic tunnel would need.** None of those protocols authenticates anything. Anyone who can reach the UDP port can inject frames into the overlay, and that matters for traffic that is not signed. A per-packet MAC (a keyed hash, not encryption, which is permitted) would need a shared key per overlay: HMAC-SHA-256 truncated to 16 bytes plus an 8-byte counter, so another 24 bytes per packet and a key distribution scheme, which is the part we do not want. A cheaper rule: the overlay carries only traffic that is itself signed (our broadcast frames), and the tunnel gets only a source-address check. Decision D8.

**Recommendation:** the unicast application overlay, no tunnel. Reasons: it works today on every IP path; no extra header, no MTU trouble (frames are under 1200 bytes by construction); loops are impossible by the tree (single upstream, `seq` check); AREDN route changes are invisible; and it does not need the tunnel's missing authentication. A generic overlay is deferred until a concrete payload needs multicast that cannot be done as a subscription (none is known). If that appears, GRE-in-UDP in a hub-and-spoke is the smallest of the three (4-byte header, no inner Ethernet).

## 5. Airtime budget

Numbers are proposals, for Bruce to set (D2).

- A subscribed CRL costs: head 190 bytes per change or per week, plus the object on change (about 4 KB for 100 live entries; 1 change a day would be about 4 KB/day per tree link). A node with nothing changed costs one 190-byte head request a day.
- Default caps, enforced by each forwarding node per RF link (excess is not forwarded, no penalty beyond that): per publisher callsign **6 messages per hour and 256 KiB per day**; per link a **token bucket of 2 kbit/s average, 20 kbit/s burst** for all broadcast traffic together; message size at most 64 KiB. The hams.com channels (CRL and so on) are exempt from the per-publisher cap, not from the link bucket. Over the cap a message is simply held, then dropped after its expiry; the publisher can still post to `www.ham` and subscribers can still fetch there.
- Nothing is spent on a channel without subscribers (section 2.3). Subscription refresh is about 40 bytes every 10 minutes per channel per node.

## 6. Station identification (97.119)

Every frame (SUB, head, chunk, NACK) begins with the **sending station's callsign in clear** (the transmitting node's configured call, the club call for club stations, as decided for SSH), so every transmission identifies its sender, which also identifies repeated relays. The head additionally carries `pub_call` of the publisher in clear. HTTP fetches (TCP) carry no frame header; they are transmissions of the relay's station like any other traffic of that station and are identified under whatever station ID rule that relay or node already follows (the SSH note's), which this design does not change; confirming that on a real RF link is to-do 6. The 10-minute and end-of-communication ID rules are met because an identifying frame is itself every transmission; an idle link sends nothing and so needs no ID. The protocol is open and documented in this repository (97.309(a)(4) publicly documented code, 97.119(b)(3)). Nothing is encrypted, only signed, which is permitted. Content responsibility sits with the control operator of the forwarding station; an operator may decline a channel or callsign locally (a local blocklist), which is a station choice, not a network rule.

## 7. Unlicensed and anonymous publishers

RF transmission needs a licensed station. A `key:` publisher has no callsign. Recommendation (D3): `key:` channels exist only on the internet side (`www.ham` and relays on the internet); a forwarding node does not send them onto an RF link (the head carries the namespace in clear, section 2.2, so it can tell). Callsign channels go everywhere subject to the caps. Alternative if Bruce wants key-only channels on RF: allowed under the forwarding station's call, with the same caps.

## 8. Decisions for Bruce

- D1. Ship phase 1 only (head and delta push, HTTP cache tree for full files, daily head fetch) for the CRL; phase 2 (chunk push with NACK) later if measurement shows hub fan-out hurts. Recommended: yes.
- D2. Airtime caps (section 5): 6 messages/hour and 256 KiB/day per publisher callsign, 2 kbit/s average and 20 kbit/s burst per RF link, 64 KiB per message. These are the only restrictions on publishing; change or approve.
- D3. Key-only (no callsign) publishers: internet-side only (recommended) or also on RF under the forwarder's call.
- D4. www.ham retention: last 30 versions for `latest_only` (section 2.3), 1 MiB / 30 days per `log` channel; and a per-callsign storage cap (suggested 5 MiB).
- D5. FEC (RaptorQ): none now; add repair symbols only for a one-way link. Recommended: defer.
- D6. Channel namespace for callsign publishers is the certified callsign (not the raw key), so key rotation does not orphan subscribers (section 2.1).
- D7. Resolved, no decision needed: G01 shipped with no grace period (section 1.1).
- D8. Generic overlay (GRE-in-UDP, VXLAN, Geneve): none now (recommended); if one is ever built, carry only signed traffic and skip a per-packet MAC, or add an HMAC (24 bytes per packet plus key distribution).
- D9. Full-file CRL broadcast cadence: weekly (recommended; on demand always by fetch). Daily is 4 KB per tree link per day at 100 live entries.
- D10. Binary delta format: zstd patch-from, tag 1 (section 1.2). Recommended: yes; bsdiff or VCDIFF can be added under another tag.
- D11. Back-dated messages from an expired, stolen key (section 2.2, residual risk): accept the two limits there (recommended), or require every node to have a trustworthy clock and check validity at receipt.

## 9. Implementation to-dos (written to `hams_com/night_shift_todo/` with this review)

1. G01 CRL pruning: done (section 1.1).
2. `hams-net-bcast-wwwham-endpoints`: `www.ham` keeps the last 30 versions per file, builds the zstd patch-from delta (tag 1), serves `GET /bcast/<channel>/head`, `/<seq>`, `/delta/<seq>` (with `Content-Encoding`), `POST /bcast/<channel>` (verifies as section 2.2), CRL channels fed from the existing CRL fetch cron. First piece to implement.
3. `hams-net-bcast-shared-crate`: the message, canonical signing bytes, channel id, verify, delta apply and hash check, per-serial `seq` rule, in the shared crate used by the relay and node packages, with the CLI-to-Rust-crate zstd round-trip test; stable entry order in `lib.build_crl`.
4. `hams-net-bcast-relay-subscriber`: relay side (`hams_local_relay`): channel table, `SUB` soft state with cookie, head verify and dedup, HTTP cache serving, daily head fetch for the CRL, store-latest-CRL with the `thisUpdate`/number rule of the SSH note.
5. `hams-net-bcast-aredn-reachability` (needs a lab AREDN node): UDP and HTTP reachability between relays behind two nodes (firewall forwarding).
6. `hams-net-bcast-rf-station-id` (needs an RF link): confirm station identification of HTTP transfers (section 6) and the relay upstream configuration. Check also that `lib.build_crl` and the signer's document store keep `_publish_crl`'s record order.
7. Later, not written: island `SUB` flood, phase 2 chunks and NACK, user-channel publish tooling, root/CA/manifest channels.
