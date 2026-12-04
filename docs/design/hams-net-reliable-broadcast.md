# Reliable broadcast on the hams.com network (design note, draft)

Status: draft for review, 2026-12-04. To-do: `night_shift_todo/high/hams-net-reliable-broadcast-crl-first.md` (hams_com).
Related: `docs/design/hams-ssh-unencrypted.md` (hams_shared PR #1617, the cached-CRL rule), `docs/explain/signing-keys-and-certificates.md` (hams_com PR #13105, gap G01).

## Goal and scope

Bruce's requirement: anyone can create a broadcast channel and anyone can subscribe. The revocation list (CRL) is the first channel, not a special case. A publisher sends once; subscribers on the hams.com network, including those behind AREDN RF hops, receive it reliably, with low overhead. Payloads are signed, so nothing that carries them is trusted. Nothing is encrypted.

Ships first: the CRL channel on the general mechanism, plus fixing the CRL's growth. Designed for but not shipped: root/CA updates, signed manifests, relay operator lists (all already signed by the relay issuer key), user channels.

## 1. The CRL itself (ships first)

### 1.1 Stop it growing (G01)

The identity and relay CRLs list every revocation ever recorded (`daemons/relay_ca/main.py` `_publish_crl`). RFC 5280 section 5.2.5 describes a complete CRL as listing all revoked *unexpired* certificates in its scope, so dropping expired entries is the standard behaviour. Rule: `_publish_crl` omits a revoked certificate whose `notAfter` is more than 30 days in the past. The 30 days cover nodes with a slow clock; a node also rejects an expired certificate by date, so a pruned entry loses nothing. The `issued` table already stores validity; the revoked record needs `not_after` copied in (or joined). Hard work belongs to the existing G01 to-do (`night_shift_todo/high/identity-crl-never-pruned-and-one-mib-reply-cap-stops-revocations-b3d5f1a7.md`); this note only requires that its fix is the pruning above, so the size is bounded by *live* revoked certificates, not by history.

Size (my estimate, unmeasured): a DER CRL entry for a 64-bit serial with a date and reason is about 40 bytes (the JSON the signer returns is about 73 per entry, measured in G01). 100 live entries is about 4 KB, 2,000 is about 80 KB. Pruning bounds the full file; the delta below keeps the usual broadcast to a few hundred bytes anyway.

### 1.2 The delta protocol (Bruce's design)

Three message kinds on the CRL channel; the CRL number N is the channel `seq`.

- **Head** (about 190 bytes, section 2.2): `{channel, seq, object_sha256, object_len, issued_at}` signed. Answers "unchanged since" with `GET /bcast/<channel>/head`, every day, from `www.ham`, never the internet.
- **Delta N to N+1**, broadcast whenever the CA signs a new CRL (including the daily re-sign, which has no entry change: header and signature only, about 250 bytes): `{base_number N, new_number N+1, added: [(serial, revoked_at, reason)], removed: [serial], thisUpdate, nextUpdate, new_sha256, ca_signature}`.
- **Full file**, the fallback if the delta system breaks: the whole DER CRL, broadcast **weekly** (staggered, one fixed hour) and always available on demand by `GET /bcast/<channel>/<seq>`. Cadence is decision D9.

**Subscriber algorithm.**
1. The delta message is wrapped in the channel envelope (section 2.2), signed by the publisher key (the relay issuer key for `hams.com` channels). Check that signature first and drop a forgery before doing anything else: cheap checks before costly ones.
2. If `base_number` is not exactly the number it holds, it has a gap: fetch the full file (or `GET /bcast/<channel>/delta/<N>`, a delta from its own N to current, composed by `www.ham` by diffing the stored CRLs; `www.ham` keeps the last 30). Deltas chain N to N+1 only; no skipping.
3. Apply `added` and `removed` to its entries, rebuild the CRL (below), check `SHA-256(rebuilt) == new_sha256` and the CA signature on the rebuilt CRL against the pinned operating CA. Any mismatch: discard the work and fetch the full file, which is itself verified the same way (CA signature, number not lower than held).
4. Only then replace the stored CRL, atomically.

**Rebuilding byte-identical.** ECDSA signatures are not deterministic, so entries alone cannot reproduce the CA's file. The delta therefore carries the new header fields (number, thisUpdate, nextUpdate) and the CA's new signature, and the CA's output must be **canonical DER**, so the subscriber's reconstruction of the to-be-signed part is byte-identical: entries sorted by serial (unsigned, ascending), one fixed entry encoding (reason-code extension always present, times encoded by the RFC 5280 UTCTime/GeneralizedTime rule), CRL extensions in a fixed order (CRL number, authority key identifier), a fixed signature algorithm. The CA already signs through `lib.build_crl`; the change is to sort and fix the encoding there, with a test that rebuilding from `(entries, header)` and attaching the signature gives the same bytes. A node that cannot rebuild (a consumer only reading a file) never has to: the rebuilt full file is written to disk and OpenSSL or PKIX-SSH read it as an ordinary CRL.

**Standard X.509 delta CRLs (RFC 5280 section 5.2.4: the critical DeltaCRLIndicator extension carrying BaseCRLNumber, with the full CRL naming it in FreshestCRL), as wire format or inspiration?** Inspiration only. Reasons: a standard delta is a second CA-signed object (one more HSM signature per change) listing changes since a base CRL, and the verifier must keep both the base and the delta and merge them at validation time (OpenSSL does this only when `X509_V_FLAG_USE_DELTAS` is set; I did not check PKIX-SSH); it has no way to express pruning (removal is for `removeFromCRL` after a hold, not for expiry); and our delta must be applied to produce one ordinary full file that every existing consumer reads unchanged. Our delta rides inside a channel envelope and is verified against the CA's signature on the *result*, which is the same trust anchor. If a relying party ever needs RFC 5280 deltas, the CA can publish them as a separate object later.

**General pattern.** The same trio applies to any channel carrying a file: **delta** (`base_seq`, `new_seq`, `new_sha256`, a patch), **checksum** of the whole result, **full file** as periodic broadcast and on-demand fetch. The patch type is per content type: `crl-entries` as above; for a JSON list (operator list, manifest) `added` and `removed` keys; any other file ships the full file only. A delta whose `base_seq` does not match, or whose result checksum fails, is always replaced by the full file. Authenticity always comes from the signature on the envelope and, where the file carries one itself (CRL, manifest), from that; the checksum only detects a bad application of the patch.

## 2. The general mechanism ("channels")

### 2.1 Channel identity

A channel is `(namespace, name)`, on the wire `channel_id = SHA-256("hams-bcast-v1\0" || namespace || 0x00 || name)[0..16]`.

- **Licensed publisher:** namespace is the callsign from the publisher's hams.com identity certificate (e.g. `K6BP/net-bulletin`). Each message is signed with a key whose certificate chains to the pinned Identity Root, is unrevoked per the cached CRL, and names that callsign. Nobody else can sign for `K6BP/...`, so no squatting or impersonation, and no registry. The certificate is not the namespace because certificates rotate (4-hour shared-computer, 24-hour and ten-year ones all exist); the callsign is stable and CA-certified. Callsign reassignment hands the channel names to the new holder, as the callsign itself passes.
- **Key-only publisher:** namespace is `key:` + SHA-256 of the public key. Same signing, no certificate, no identity claim. Decision D3 covers what may be done with these.
- **hams.com channels:** namespace `hams.com`; messages signed by the relay issuer key (P-256, HSM), which already signs operator lists and manifests. The CRL channels are `hams.com/crl-identity` and `hams.com/crl-relay`. The CRL object additionally carries the CA's own signature, and that is what the node trusts.

This departs slightly from "creator's key plus a name": for a callsign publisher the namespace is the certified callsign, so a key change does not orphan subscribers.

### 2.2 Messages

A message is a head (section 1.2 plus a certificate fingerprint and the signature) and an object of at most 64 KiB (decision D4). Replay protection is `seq`: a per-channel counter set by the publisher, strictly increasing; a message with `seq` not above the highest accepted is dropped (this is the duplicate suppression, one integer per channel per node). The certificate leaf (about 700 bytes) is sent only on request by fingerprint, since the intermediates are pinned in every node. A message is verified against the certificate's validity at `issued_at`, with `issued_at` no more than 24 hours ahead of the receiver's clock; a certificate revoked in the cached CRL at a time before `issued_at` is refused.

Channel kind, a flag in the head: `latest_only` (a state: CRL, manifest, operator list; a node needs only the newest, a gap in `seq` is fine) or `log` (every message matters; a gap is fetched, section 2.5). Only `latest_only` ships first.

### 2.3 Distribution: subscriptions form a tree toward www.ham

`www.ham` is the rendezvous and archive for every channel: publishers post messages to it (HTTP `POST /bcast/<channel>`, verified there), and it keeps the last message of a `latest_only` channel, or the last 1 MiB / 30 days of a `log` channel (decision D4).

- A node (or a relay serving local apps) that wants a channel sends `SUB(channel_id, have_seq)` by UDP to its **upstream**: the next relay toward `www.ham`, else `www.ham` itself. Soft state: repeated every 10 minutes, dropped after 30.
- A node with at least one downstream subscriber for a channel subscribes upstream itself; with none it sends nothing. A channel nobody subscribes to costs no airtime and no state. This is the control on "anyone may publish": traffic follows demand, with no gatekeeping.
- A delta that fits in one frame (1200 bytes, the usual case) is pushed whole and applied as in section 1.2; otherwise, and for any object, when a new head arrives (from upstream, a push of about 200 bytes), a node verifies it, drops duplicates, forwards the head to its downstream subscribers, and each subscriber then fetches the object by HTTP (`GET /bcast/<channel>/<seq>`), which the node serves from cache and fetches upstream once. Each link carries the object once per downstream child, not once per subscriber on the far side. This **HTTP cache tree** is phase 1.
- Islands: a mesh cut off from `www.ham` cannot reach the rendezvous. Later step: `SUB` for a channel nobody upstream knows is forwarded to all neighbours with a hop limit of 8 and dedup by nonce; the first node holding the channel (or the publisher's own relay) answers. Not shipped first.
- Discovery: `GET /bcast/` on www.ham lists the channels it holds. A publisher may be listed or unlisted; subscribing needs only the id. No further directory.

### 2.4 Phase 2 (not shipped first): chunk push with NACK repair

Where many subscribers share a link (a hub site's LAN, or our own shared RF segment), pushing the object once beats N fetches. Phase 2: the node sends the object as numbered 1000-byte chunks, to a link-scope multicast group (hop limit 1, `ff02::` or `224.0.0.x`) or unicast where the link has none. Receivers that miss chunks send a bitmap NACK after a random delay of 0 to 2 seconds, and drop the NACK if they hear the repair first (NORM's feedback suppression). After 3 rounds a receiver falls back to the HTTP fetch of phase 1, so there is one reliability backstop, not two protocols. No congestion control: each link has a fixed configured byte budget (section 5).

### 2.5 Catch-up

A node that was offline asks `GET /bcast/<channel>/head` (and for a `log` channel `GET .../since/<seq>`) from `www.ham` or its upstream cache, exactly the path it uses daily. Nothing else is needed. `have_seq` in `SUB` lets an upstream push a missed head at once.

## 3. What the existing protocols give (researched)

- **NORM, RFC 5740** (NACK-oriented reliable multicast): sender multicasts, receivers send NACKs with randomised backoff and suppression; feedback can be multicast or unicast to the sender, who then relays the feedback state to the group; it includes congestion control and GRTT estimation; FEC-based repair. Designed for IP multicast routing or unicast return paths ("generic IP multicast routing and forwarding services", abstract). Reused: the NACK suppression idea (phase 2). Not used: the protocol itself, its congestion control and its per-sender state are heavy for a 4 KB object and a few messages a day, and it assumes a multicast-capable path, which AREDN does not give (section 4). Source: https://www.rfc-editor.org/rfc/rfc5740.txt.
- **FLUTE, RFC 6726 / ALC**: unidirectional file delivery by a repeating "carousel" with a File Delivery Table (XML) and FEC; built for multicast and one-way links. Costs: the carousel transmits whether or not anyone is listening, so on RF it spends airtime constantly unless it is gated by subscriptions (which reduces it to what we do); the FDT must itself be authenticated (RFC 6726 section 7.3.2 says integrity and sender checks on FDT instances are RECOMMENDED), which our signed head already is. Not adopted. Source: https://www.rfc-editor.org/rfc/rfc6726.txt.
- **RaptorQ, RFC 6330**: systematic fountain code, source blocks of 1 to 56,403 symbols; decoding fails at most 1 in 100 with K' symbols received, 1 in 10,000 with K'+1, 1 in 1,000,000 with K'+2 (RFC 6330 section 5.8). It earns its place only on **one-way or very lossy links with many receivers**, where NACKs are impossible or storm. We have no such link now. A Rust implementation exists, crate `raptorq` 2.0.2 (Apache-2.0, https://crates.io/crates/raptorq, repository github.com/cberner/raptorq, checked 2026-12-04); adding repair symbols later fits the phase 2 chunk format. Decision D5.
- **Gossip in the relay (`daemons/hams_local_relay/src/multi_op_log.rs`)**: events signed by the origin (ed25519, domain-separated `signing_bytes`), deduplicated by `(node_id, sequence)` in `seen`, with a 1-hour/100,000-entry bound on unverified keys, capped at 1000 events. We reuse the pattern (origin signature, one monotonic sequence, bounded dedup memory). We do not reuse the transport: it resends the entire log to every friended peer every 30 seconds, and it is limited to friended relays over Noise, so it is wrong for a 4 KB-to-64 KB object and for anyone-may-subscribe.

## 4. Does AREDN forward multicast? (researched; no)

Checked against AREDN source (`github.com/aredn/aredn` and `aredn_packages`, shallow clones at `b28374b`, 2026-12-04):

- OLSR is gone: release notes for the 4.x line say "Babel only routing. OLSR is no longer available." (`RELEASE_NOTES.md`). OLSR had a Basic Multicast Forwarding plugin (`olsrd-mod-bmf`, `net/olsrd/Makefile` in aredn_packages); it went with OLSR.
- Babel (`net/babel/files/babel.conf`) is a unicast route distributor: it uses the link-local group `ff02::1:6` only for its own protocol messages on each link, and carries IPv4 `10.x` routes with `v4-via-v6 true`; it builds no multicast distribution trees.
- The AREDN build config sets `CONFIG_KERNEL_IP_MROUTE=n` (`configs/common.config`), so the kernel has no IPv4 multicast routing, and I found no `smcroute`, `pimd`, `mrouted` or IGMP-proxy package in either repo. I found no IPv6 multicast routing setup either. Conclusion: neither IPv4 nor IPv6 multicast crosses an AREDN hop. The `multicast_to_unicast` options in `node-setup` only change how multicast on a single WiFi segment is sent (release notes: kept on for point-to-point links, off for WiFi).
- The stock firewall (`files/etc/config/firewall`) accepts at the node itself only ping and TCP 2222 from the mesh; I did not read the forwarding rules, so how a mesh peer reaches a UDP port on a relay behind an AREDN node must be tested on a real node (to-do).

So: **relay-by-subscribers over routed unicast** (section 2.3). Link-scope multicast is used only on a single shared segment, never across hops, and AREDN is not assumed to forward it. Our relays are hosts behind AREDN nodes, so between nodes everything is routed unicast anyway.

## 4a. Do we tunnel through AREDN? (Bruce's question)

**Lead option, recommended: no tunnel.** The broadcast needs no IP multicast. Relays and subscribers send unicast UDP (and HTTP) to each other across AREDN: an application-level overlay that follows subscriptions (section 2.3). It runs over any IP path, AREDN included. Per-packet cost is only our own frame header (about 40 bytes); frames stay under 1200 bytes so there is no IP fragmentation on any hop (the HTTP fetch is TCP and sizes itself by path MTU discovery); loops cannot form because `www.ham` is the root, `SUB` goes strictly to one upstream per node, and heads are forwarded only down the subscription tree and dropped when `seq` is not new; when AREDN reroutes, nothing in the overlay changes, since we address relays by IP and let AREDN's Babel route the unicast (a soft-state `SUB` that is lost is simply repeated within 10 minutes).

**Generic overlay, only if some other hams.com traffic needs real multicast or L2 across AREDN.** Options, all unencrypted (RFC-defined, UDP-carried): GRE-in-UDP (RFC 8086), VXLAN (RFC 7348), Geneve (RFC 8926). Never WireGuard or IPsec ESP over RF: encrypted, and the amateur rules forbid obscuring the meaning (97.113(a)(4)); the boundary drops it. Costs, all from the RFCs' header formats: outer IPv4 20 + UDP 8 bytes, plus GRE 4 (8 with key), or VXLAN 8 and an inner Ethernet header 14, or Geneve 8 (plus options) and 14. About 36 to 50 bytes per packet, which is 3 to 4 percent on a 1200-byte packet but 40 percent or more on a 100-byte one. MTU: the inner path MTU is the outer minus that overhead, and RFC 8086 section 4.1 has the ingress fragment (or drop and signal) when the inner packet does not fit; AREDN tunnel links (the `vtun` package in aredn_packages) already have smaller MTUs, so an overlay must set the inner MTU to about 1280 or lower and clamp TCP MSS. Loops: a point-to-multipoint overlay carrying multicast needs a loop-free tree or per-packet TTL/hop count and split horizon; VXLAN and Geneve carry Ethernet frames, which have no TTL, and rely on spanning tree or a hub topology, so we would run a hub-and-spoke overlay with `www.ham` or a regional relay as hub (a star has no loops) and still need duplicate suppression. Route changes: the outer packet is ordinary unicast IP, so AREDN rerouting is invisible to it except for reordering and a brief loss; the overlay needs a keepalive (about 30 seconds) to notice a dead endpoint.

**Authentication a generic tunnel would need.** None of those protocols authenticates anything. Anyone who can reach the UDP port can inject frames into the overlay, and that matters for traffic that is not signed. A per-packet MAC (a keyed hash, not encryption, which is permitted) would need a shared key per overlay: HMAC-SHA-256 truncated to 16 bytes plus an 8-byte counter, so another 24 bytes per packet and a key distribution scheme, which is the part we do not want. A cheaper rule: the overlay carries only traffic that is itself signed (our broadcast frames), and the tunnel gets only a source-address check. Decision D8.

**Recommendation:** the unicast application overlay, no tunnel. Reasons: it works today on every IP path; no extra header, no MTU trouble (frames are under 1200 bytes by construction); loops are impossible by the tree (single upstream, `seq` check); AREDN route changes are invisible; and it does not need the tunnel's missing authentication. A generic overlay is deferred until a concrete payload needs multicast that cannot be done as a subscription (none is known). If that appears, GRE-in-UDP in a hub-and-spoke is the smallest of the three (4-byte header, no inner Ethernet).

## 5. Airtime budget

Numbers are proposals, for Bruce to set (D2).

- A subscribed CRL costs: head 190 bytes per change or per week, plus the object on change (about 4 KB for 100 live entries; 1 change a day would be about 4 KB/day per tree link). A node with nothing changed costs one 190-byte head request a day.
- Default caps, enforced by each forwarding node per RF link (excess is not forwarded, no penalty beyond that): per publisher callsign **6 messages per hour and 256 KiB per day**; per link a **token bucket of 2 kbit/s average, 20 kbit/s burst** for all broadcast traffic together; message size at most 64 KiB. The hams.com channels (CRL and so on) are exempt from the per-publisher cap, not from the link bucket. Over the cap a message is simply held, then dropped after its expiry; the publisher can still post to `www.ham` and subscribers can still fetch there.
- Nothing is spent on a channel without subscribers (section 2.3). Subscription refresh is about 40 bytes every 10 minutes per channel per node.

## 6. Station identification (97.119)

Every frame (SUB, head, chunk, NACK) begins with the **sending station's callsign in clear** (the transmitting node's configured call, the club call for club stations, as decided for SSH), so every transmission identifies its sender, which also identifies repeated relays. The head additionally carries `pub_call` of the publisher in clear. The 10-minute and end-of-communication ID rules are met because an identifying frame is itself every transmission; an idle link sends nothing and so needs no ID. The protocol is open and documented in this repository (97.309(a)(4) publicly documented code, 97.119(b)(3)). Nothing is encrypted, only signed, which is permitted. Content responsibility sits with the control operator of the forwarding station; an operator may decline a channel or callsign locally (a local blocklist), which is a station choice, not a network rule.

## 7. Unlicensed and anonymous publishers

RF transmission needs a licensed station. A `key:` publisher has no callsign. Recommendation (D3): `key:` channels exist only on the internet side (`www.ham` and relays on the internet); a forwarding node does not send them onto an RF link (it identifies the first-hop channel kind by the `key:` namespace). Callsign channels go everywhere subject to the caps. Alternative if Bruce wants key-only channels on RF: allowed under the forwarding station's call, with the same caps.

## 8. Decisions for Bruce

- D1. Ship phase 1 only (head and delta push, HTTP cache tree for full files, daily head fetch) for the CRL; phase 2 (chunk push with NACK) later if measurement shows hub fan-out hurts. Recommended: yes.
- D2. Airtime caps (section 5): 6 messages/hour and 256 KiB/day per publisher callsign, 2 kbit/s average and 20 kbit/s burst per RF link, 64 KiB per message. These are the only restrictions on publishing; change or approve.
- D3. Key-only (no callsign) publishers: internet-side only (recommended) or also on RF under the forwarder's call.
- D4. www.ham retention: last message for `latest_only`, 1 MiB / 30 days per `log` channel; and a per-callsign storage cap (suggested 5 MiB).
- D5. FEC (RaptorQ): none now; add repair symbols only for a one-way link. Recommended: defer.
- D6. Channel namespace for callsign publishers is the certified callsign (not the raw key), so key rotation does not orphan subscribers (section 2.1).
- D8. Generic overlay (GRE-in-UDP, VXLAN, Geneve): none now (recommended); if one is ever built, carry only signed traffic and skip a per-packet MAC, or add an HMAC (24 bytes per packet plus key distribution).
- D7. CRL pruning grace: 30 days after `notAfter`.
- D9. Full-file CRL broadcast cadence: weekly (recommended; on demand always by fetch). Daily is 4 KB per tree link per day at 100 live entries.
- D10. Our own delta format rather than RFC 5280 delta CRLs (section 1.2). Recommended: ours.

## 9. Implementation to-dos (written to `night_shift_todo/` after the review)

1. CRL pruning in `daemons/relay_ca` (belongs to the G01 to-do): drop entries 30 days past `notAfter`; test with a CRL that stays flat over expiry.
1b. Canonical DER in `lib.build_crl` (sorted serials, fixed encoding) with the rebuild-is-byte-identical test; delta builder in the signer (`added`/`removed` between consecutive CRLs) and the 30-CRL history on `www.ham`.
2. `www.ham` endpoints: `GET /bcast/<channel>/head`, `GET /bcast/<channel>/<seq>`, `POST /bcast/<channel>`; CRL channels fed from the existing CRL fetch cron.
3. Relay side (`hams_local_relay`): channel table, `SUB` soft state, head verify and dedup, HTTP cache serving, daily head fetch for the CRL, store-latest-CRL with the `thisUpdate`/number rule already required by the SSH note.
4. Test on a real AREDN node: UDP and HTTP reachability between relays behind two nodes (firewall forwarding).
5. Later: island `SUB` flood, phase 2 chunks and NACK, user-channel publish tooling, root/CA/manifest channels.
