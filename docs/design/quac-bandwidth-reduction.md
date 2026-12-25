# Proposal: using QUAC to save bandwidth, on ham and private networks

2026-12-25. Proposal only; nothing here is built or decided. For Bruce, who asked for it: "All of these are useful for hams too in one way or another. I think this merits a proposal first."

QUAC is our transport for fetching web pages with few changes of direction on a radio link. It is specified in HAM-0029 (`ham_rfc/rfcs/HAM-0029-quac-transport.md` in hams_com). "s. 12.9" below means section 12.9 of that document.

## Summary

QUAC does not hide ordinary content, so any machine on the way may keep a copy and hand it to the next reader. That is where the savings come from. The same property could serve a company network where most traffic does not need to be secret.

Two facts limit what can be promised:

1. **Most of QUAC is not built.** The crate `daemons/ham_quac` in hams_open does the opening exchange, certificate cache and resumption on a simulated radio band. It has no network socket, no acknowledgements or retransmission (s. 7), no lists of a page's files, and no caching by other machines (s. 12). Everything below comes after that work.
2. **As specified, QUAC is slow on fast networks.** It takes turns, which suits a radio that cannot send and receive at once, but not Ethernet or Wi-Fi with an internet-style protocol on top. Feature 1 must be solved before any company would use it.

Recommended order: measure how much traffic repeats; finish the base protocol; add compression and file caching; then delta transfer, broadcast repair, fast links, private-organisation use, and group content, in that order.

Airtime figures below are arithmetic (bytes divided by link speed, ignoring packet overhead of about 1%) unless marked "estimate". Sizes marked "measured" were compressed on 2026-12-25 from files in our repositories. They describe those files only, not typical traffic. Effort is S (hundreds of lines of code), M (one to three thousand) or L (more), all estimates. The existing crate is about 2,600 lines.

## Does this overlap reliable broadcast?

Partly, mostly in one-to-many. Our reliable broadcast (HAM-0006, design note `hams-net-reliable-broadcast.md`) already sends signed, versioned files to many stations. HAM-0029 leaves the small must-hold files on it (s. 12.5, 12.11 point 4). Keep that split:

| | Reliable broadcast (HAM-0006) | QUAC (HAM-0029) |
|---|---|---|
| Job | **push** what must arrive | **pull** what someone wants; broadcast cacheable content when convenient |
| Examples | revocation lists, host table, routing and grant lists | web pages, files, maps, software |
| Who gets it | stations that subscribed, plus flooding between routers | whoever asks, or happens to hear |
| If missed | catch-up: compare version numbers, fetch | ask again if still wanted |

**This proposal adds no second push or subscription mechanism.** Where something below must reach every cache (a block list, a group's member list), it is a HAM-0006 channel. A mirror set is an operator's choice of what to fetch; its new versions are announced over HAM-0006 (s. 12.11 point 5).

**Shared pieces, each specified once:**
- **Deltas:** HAM-0006 s. 4 format 1, a zstd "patch-from" patch (feature 3).
- **Loss repair:** one design for large one-to-many transfers, used by both (feature 4).

**What could be merged, and the cost.**

| Merge | Gain | Cost | Advice |
|---|---|---|---|
| Fetch HAM-0006's whole files over QUAC instead of plain HTTP | fewer turnarounds; caches help | small once QUAC works; no change to signed messages; HTTP stays until then | yes, later |
| One chunk and repair format | one thing to build and test | small now, because neither is built | yes |
| One signed format: a HAM-0006 head and a QUAC object header say nearly the same thing (name, version, hash, signer, signature) | one verification path; any cache could serve channel files | large: HAM-0006 messages are built in Rust and Python, with a router program, OpenWrt package and test vectors. The two differ in signature encoding, fingerprint and version sizes, naming, and expiry | not now |

HAM-0006 is itself only partly built: its chunked sending with repair is planned, not written.

## 1. Fast-link mode

**Exists.** One end sends a "flight" of at most 16 packets of 1,200 bytes, then waits for an answer (s. 7). Halving the flight after a loss is the only congestion control. There is no flow control, meaning a receiver cannot say "slow down".

**Missing.** Sending in both directions at once, a send window that grows with the link's capacity, and flow control. HAM-0029 leaves this open (question 5).

**The problem in numbers** (computed): each turn moves at most 19,200 bytes.

| Link | Round trip | Best possible rate |
|---|---|---|
| 9600 bit/s radio | 1 to 3 s | about 84 to 94% of the link: no problem |
| 50 Mbit/s amateur microwave | 5 ms | about 19 Mbit/s |
| 100 Mbit/s office or long-distance | 20 ms | about 7 Mbit/s |
| 1 Gbit/s | 100 ms | about 1.5 Mbit/s |

**Ham use:** bulk file and map distribution over microwave and internet links (the mirror sets of s. 12.11). **Company use:** everything.

**Options.**
- (a) Raise the 16-packet limit on fast links. Small, but still stops and waits, and needs congestion control anyway.
- (b) A fast mode using the published QUIC methods: acknowledgements while data flows, congestion control (RFC 9002, checked: it specifies loss detection and congestion control for QUIC) and QUIC's flow control frames (RFC 9000).
- (c) Keep QUAC for radio only and carry the same signed objects over ordinary HTTP/3 on fast links.

**Recommendation:** (b), chosen by link type as class 3 already is (s. 11.3), with turn-taking kept for half-duplex radio. QUAC negotiates nothing, so both ends must be told the link type the same way, or the client hello must carry one flag; define this before coding. Weigh (c) seriously first for companies: it gets feature 7 and most of the savings with far less work, at the price of two transports.

**Bandwidth effect:** saves none; it removes idle time. **Effort:** L. Getting congestion control right is the hard part. **Depends on:** the base s. 7 work.

## 2. Compression

**Exists.** None; headers and bodies are sent as they are (s. 8.1; open question 3).

**Measured.**

| File | Plain | gzip | zstd | Brotli | Airtime at 9600 bit/s, plain / Brotli |
|---|---|---|---|---|---|
| a console script (`azimuth_map.js`) | 27,107 | 7,859 | 7,567 | 6,800 | 23 s / 6 s |
| the text of HAM-0029 | 129,542 | 43,129 | 38,090 | 35,445 | 108 s / 30 s |

At 1,200 bit/s multiply the times by eight. Pictures, audio and installers are usually compressed already and gain little.

**Ham use:** pages and forms over HF and VHF. It is allowed because the method is published and anyone can undo it; it hides nothing. **Company use:** slow branch-office and satellite links.

**The risk.** If a secret and text chosen by an attacker are compressed together, the size of the result leaks the secret a little at a time (RFC 9842 s. 9.2, checked, which cites RFC 7457 s. 2.6; the known web attacks are CRIME and BREACH). Class 3, the encrypted class, is exactly where this matters.

**Options.** (a) One fixed method for public (class 1) content only, compressed once by the origin. (b) Also compress per-user pages (class 2). (c) Also compress class 3.

**Recommendation:** (a), with one fixed method (no negotiation). Choose zstd if we want feature 3 to use the same code; Brotli is a little smaller on these two files. Never compress class 3 by default. Class 2 has no secrets on the clear channels, but allowing it invites the habit; leave it out. The hash in a page's file list stays the hash of the *uncompressed* file, and the receiver stops at the listed size, which defeats "decompression bombs".

**Effort:** S. **Depends on:** file lists and hash-named files (s. 8.2, 12.9), and a change to the signed object format.

## 3. Delta transfer (send only what changed)

**Exists.** Unchanged files are not resent (s. 8.2 and 12.9), and an unchanged page costs only a new signature (s. 12.3 rule 4). HAM-0006 s. 4 defines a patch format, zstd patch-from (format 1), and its receiving code is built. A page or file that changed *slightly* is sent whole.

**Measured**, using zstd with the old version as its reference: an edit of about 500 changed lines in the 27,107-byte script sent 4,854 bytes instead of 7,567. A six-line edit to the RFC sent 834 bytes instead of 38,090 (at 9600 bit/s, under 1 s instead of 32 s).

**Ham use:** bulletins, callsign data, forms and software updates that change a little each week. **Company use:** frequently rebuilt web applications and reports.

**Options.** (a) The reader names the version it holds, and the sender computes a delta. (b) The origin prepares deltas from its last few versions and signs them, so any cache can serve them. (c) Split files into content-defined chunks and fetch only new chunks.

**Reuse of HAM-0006.** Use its format 1 unchanged, so there is one patch decoder. It suits the files measured here. Its limits (1 MiB result, 64 KiB per message, 8 MiB window) belong to broadcast messages; QUAC needs its own. For files larger than about 8 MiB, such as installers, I have not verified that it suits: the decoder's memory grows with the window, which matters on small routers. Measure before promising large-file deltas. One difference: HAM-0006 patches from the previous version number, while QUAC would name the old file by its hash.

**Recommendation:** (b). The reader rebuilds the file and checks the full hash, so a wrong delta cannot get through. It works over broadcast, costs caches no computing, and the 4-byte "what I saw last" hint already identifies the old page (s. 4.1). Chunking adds lists of hashes that cost airtime. Related work: RFC 9842 (checked, September 2025) does this for ordinary HTTP, naming the dictionary by SHA-256 and restricting it to the same site; we should copy that restriction. RFC 3229 (checked) is an older delta scheme for HTTP.

**Effort:** M. **Depends on:** 2.

## 4. One-to-many with loss repair

**Exists on paper, twice.** A QUAC station may broadcast a signed object or file; listeners check it and fetch missing bytes one at a time (s. 12.5). HAM-0006's design note (s. 2.4) plans numbered 1,000-byte chunks, to a local multicast group where there is one; listeners report gaps after a random delay, stay quiet if they hear the repair first, and fall back to HTTP after three rounds. Neither is built.

**Missing.** One shared repair design, and a multicast specification for QUAC.

**Effect.** A 100,000-byte file to 20 readers at 9600 bit/s is about 28 minutes sent one by one and 83 seconds broadcast once with no loss. If each listener independently loses 10% of packets, about 88% of the packets are missed by *someone* (computed), so repeating the gaps brings it to roughly 160 seconds or somewhat more. With error-correcting parts that any listener can use for any gap, I estimate about 100 seconds.

**Ham use:** nets, emergency bulletins and map sets to everyone listening. **Company use:** software updates and video files to many machines or screens.

**Options.** (a) Listeners report gaps and the sender repeats them. (b) Send extra error-correcting parts (forward error correction) so that any sufficient set rebuilds the file. (c) Both.

**Recommendation:** write the repair design once, starting from HAM-0006's planned chunk and gap-report scheme (a), and use it for both: the chunks carry either a HAM-0006 file or a QUAC object, named by hash. Each keeps its own signature or hash check, so a bad sender can waste time but cannot forge content. Reserve a chunk type for error-correcting parts and add them, making (c), when measurement shows many listeners with losses; this matches the note's deferral (decision D5). Settle one difference then: HAM-0006's design puts the sender's callsign in every frame, QUAC only in the first part of a transmission. Prior work: FLUTE (RFC 6726, checked: one-way file delivery) and NORM (RFC 5740, checked: multicast repair by negative acknowledgement, with error correction); borrow their repair ideas, not their packet formats. RaptorQ (RFC 6330) is one error-correcting code, already considered in the note; check its patent declarations before use (unchecked).

**Effort:** M, once for both. **Depends on:** s. 12.5; HAM-0006 phase 2.

## 5. Finding and steering to caches

**Exists on paper.** A machine that is *on the path* may answer a request itself (s. 12.1), and nodes announce what they hold (s. 12.5).

**Missing.** A way to use a cache that is not on the path. On ordinary IP networks, being on the path means reconfiguring routers.

**Ham use:** a club node holds files for members' stations. **Company use:** one cache for each branch office.

**Options.** (a) The reader is configured with a cache's name and asks it for full addresses (s. 12.1, open question 20). (b) Discovery by local multicast. (c) Discovery through DNS. (d) Interception at the router.

**Recommendation:** (a), keeping on-path answering and radio announcements. Add (c) later if configuring by hand becomes a burden. A cache need not be trusted to tell the truth, because readers check signatures, but it does learn who asks for what.

**Effect:** none by itself; it decides how often a cache is actually used. **Effort:** S. **Depends on:** s. 12.

## 6. Identity for private organisations

**Exists.** Every end is identified by a callsign certificate under hams.com's trusted authorities, and every first packet begins with a callsign (s. 4, 11; HAM-0008).

**Missing.** A company has names, not callsigns, has its own certificate authority, and needs no station identification.

**The requirement:** the two kinds of traffic must not be able to mix on amateur radio.

**Options.** (a) One protocol with a setting that selects the identity rules. (b) A separate *profile* with its own version number and port. (c) A separate protocol.

**Recommendation:** (b).
- Its own version number. Both signatures already cover the version (s. 4.1, 4.2), so a signature from one profile is useless in the other, and ham nodes drop the packets. The packet inspector's planned rule (s. 10) then blocks them at the radio boundary.
- Its own trusted authorities. An amateur build never trusts an organisation's authority, and the reverse.
- The organisation build has no "amateur radio" link type and refuses to start on one. It may run on ordinary Wi-Fi.
- The amateur profile is unchanged: callsigns, station identification, nothing encrypted (Part 97).

**Limit, stated plainly:** software cannot stop someone deliberately carrying organisation packets through their own tunnel over a ham transmitter. That person is breaking the rules, as they could with any protocol.

**Effect:** none on bandwidth. **Effort:** M. **Depends on:** base protocol; 1.

A clear class in a company means anyone on the network path can read it (s. 11.4). Where that is unwelcome across a wide-area link, run QUAC inside the company's VPN and put the caches inside it too.

## 7. Content shared by a group behind a login

**Exists.** Only content that is the same for *every* reader may be cached. Anything behind a login travels once per reader (s. 12.7).

**Ham use:** club newsletters and members' files. **Company use:** staff-only documents, which may well be most of the repeat traffic (unmeasured).

**Signatures give no read control.** A signature proves who published something and that it was not changed. It does not stop anyone from reading it. Restriction has to come from somewhere else.

**Options.**
- (a) Leave it uncached (today).
- (b) Trusted caches check membership. The origin signs the content with a group name and signs the group's member list. A cache serves it only to a reader whose certificate is on the current list. The reader's signed hello already proves who is asking.
- (c) Encrypt the file once with a group key; anyone may cache it, and only members can open it. The key is delivered over the encrypted class. Never on radio.

**Recommendation:** (b) first; (c) only if a company needs caches it does not trust. With (b), every such cache is trusted with the content, anyone on the path of a clear link can still read it, removal from the group takes effect only when the cache has the new list, and it is never broadcast. The member list travels as a HAM-0006 channel, which anyone can read, so it shows who is in the group. **On ham radio nothing restricts reading**: (b) only controls who can cause a transmission. A club must treat such content as public once it has been on the air.

**Effect:** for a group of N readers behind one cache, the upstream link carries the file once instead of N times. **Effort:** M. **Depends on:** 5; a change to s. 12.7.

## 8. Operations

**Exists on paper.** Cache size and eviction, push rules, flight limits and mirror choices are operator settings (s. 12.10). A publisher withdraws an object with a newer signed version (s. 12.4). Certificate revocation lists end the validity of everything a certificate signed (s. 12.4; HAM-0007).

**Missing,** and needed before anyone runs a cache for others:

| Need | Recommendation |
|---|---|
| Limits | Disk quota, per-reader rate and largest cacheable file. |
| Purge | A local "remove this address or hash now" command. A network-wide block list for hashes stays open (question 14); if adopted, carry it as a HAM-0006 channel. |
| Hit rates | Count bytes from cache, bytes from origin, and repair bytes. Without these nobody can tell whether it pays. |
| Logs | Totals by default. Per-reader address logs only if the operator turns them on, with a short life; they record who read what. Keep whatever station-identification log amateur rules require (HAM-0003). |
| Revocation | As specified. In QUAC, holding no list means "not revoked", so a radio network works without internet. An organisation may want the opposite; make it a setting of the organisation profile only. |

**Effort:** M.

## Compared with a TLS-inspecting caching proxy

Many companies save bandwidth, and inspect traffic, with a proxy that decrypts everyone's HTTPS using a certificate authority installed on every machine.

| | Inspecting proxy | QUAC caching |
|---|---|---|
| Works with existing web sites | yes | no: the publisher must sign content, or a gateway must |
| Trust | the proxy can read and alter everything | a cache cannot alter signed content and need not be trusted for public files |
| Privacy | broken for everything it inspects | public content is readable on the path; secrets use the encrypted class on wired links |
| One-to-many, delta | usually neither | features 3 and 4 |
| Maturity | available products | mostly unbuilt |

For general internet traffic QUAC saves nothing on its own. A gateway could fetch outside pages and sign them under its own name (compare HAM-0005), but readers would then be trusting the gateway as they trust the proxy. QUAC's case in a company is its own content, updates and files. Where ordinary HTTP caching with long lifetimes and versioned file names already works (RFC 9111), use that.

## Other existing work

Named-object networks, where data is fetched by name from whoever has it, are the closest ideas: CCNx (RFC 8569, abstract checked; a research-group document) and Named Data Networking (unchecked). QUAC is smaller: it keeps web addresses and adds caching for signed public content. FLUTE, NORM, RFC 9842 and RFC 3229 are discussed above.

## Measure before building

The worth of features 2, 3, 4 and 7 depends on what traffic actually repeats, and we do not know.

1. Pick a sample: hams.com's own public pages and files; a relay's or home network's web traffic with the owner's consent; for a company, its proxy.
2. For each response record only size, a hash of the body, a hash of the address, public or behind login, and time. No bodies, no user names.
3. From a week or more, compute by bytes: exact repeats (same hash); same address with changed content (run a delta on a sample); compressible bytes; repeats among different readers behind one point; and how much is behind a login.
4. Separately, list what hams would send over radio and compute the airtime of each.

Encrypted traffic cannot be measured this way without inspecting it, so use server-side logs or an existing proxy. This is S. Go on only with the features whose bytes show up.

## Staged order

| Stage | Work | Why there |
|---|---|---|
| 0 | Measure | cheap, may remove later stages |
| 1 | Finish the base: s. 7, real sockets, file lists, s. 8 | needed by all |
| 2 | Compression; hash-named files and caches; configured cache; counters and purge (2, 5, 8) | largest likely gain for least work |
| 3 | Delta (3) | builds on stage 2 |
| 4 | One repair design for HAM-0006 and QUAC broadcast (4) | the main ham gain; earlier if HAM-0006 needs it first |
| 5 | Fast links (1) | large; needed for company use |
| 6 | Organisation profile (6), then group content (7) | only if there is a user |

## Open decisions for Bruce

1. **Compression:** one fixed method for public content only? (Recommended: yes. This answers HAM-0029 question 3.)
2. **Companies:** design for them now, or ham first and only keep the door open? (Recommended: ham first; reserve the second version number.)
3. **Fast links:** add a second sending mode to QUAC, or carry signed objects over HTTP/3 there? (Recommended: decide after stage 0.)
4. **Group content:** may trusted caches hold login-only content, knowing it is readable on a clear link? (Recommended: yes, never broadcast.)
5. **Licence:** hams_open is AGPL, which some companies avoid. Keep it, or license the protocol library differently? (Recommended: keep it until someone asks.)
