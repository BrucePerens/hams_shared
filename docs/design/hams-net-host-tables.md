# Host tables on the hams.com network: broadcast, merge, nearest-first (design note, draft)

Status: draft for review, 2026-12-04. To-do: `night_shift_todo/high/hams-net-host-tables-broadcast-nearest-first.md` (hams_com).
Builds on `docs/design/hams-net-reliable-broadcast.md` (hams_shared PR #1618, "the broadcast note"): the host table is one more channel on it. Section and decision numbers written `B2.3`, `B-D4` refer to that note.
Related: `openwrt/hams-node/README.md` (hams-node-dns, AREDN dnsmasq findings of 2026-11-23), `docs/design/hams-ssh-unencrypted.md`.

## Goal and scope

Bruce, 2026-12-04: DNS does not fit the over-air network. A gateway or relay should receive host tables by broadcast and serve them on the LAN, for example as a hosts file; names may have several addresses (IPv4 and IPv6) and all must work; the host should learn its own links and answer closest-first by hop count and speed; the table is used when the internet is down.

Ships first: the channel and merge rules (sections 1 and 2), the dnsmasq rendering with nearest-first order for AREDN (Babel) and for a relay or stock OpenWrt gateway (kernel routes) (sections 3 to 5), and the size limits (section 8). Not shipped: a resolver other than dnsmasq, active probing of link speed, anything that needs AREDN to change.

What was measured, and where: dnsmasq 2.94 (development tree, git `035eaa2`, built on this box, run in an unprivileged `unshare -Urnm` namespace), glibc 2.41 `getaddrinfo`, AREDN sources `aredn/aredn` `b28374b` and `aredn/aredn_packages` `8233f54` (AREDN's babeld is 1.13.1 with its own patches), babeld upstream `e61f383`, musl `lookup_name.c` and glibc `nss/getaddrinfo.c` (master, 2026-12-04). Findings that are only read from source and not run are marked "read, not run". AREDN's own dnsmasq binary was not rebuilt here; the earlier run on stock AREDN 4.26.10.0 is in `openwrt/hams-node/README.md`.

## 1. Format: hosts-file lines

**Pick: `/etc/hosts` format**, one address and one name per line (`ADDR NAME`), channel payload is the file, UTF-8, LF.

- dnsmasq (AREDN and stock OpenWrt) reads it directly: `addn-hosts` (a file, or a directory read in alphabetical order) and `hostsdir` (a directory whose new, changed and deleted files are re-read automatically). Source: dnsmasq man page, `--addn-hosts`, `--hostsdir` (https://thekelleys.org.uk/dnsmasq/docs/dnsmasq-man.html). AREDN already uses `hostsdir=/var/run/arednlink/hosts` for its own names (`aredn/files/etc/dnsmasq.conf`), and its dnsmasq reads extra `*.conf` from `/tmp/dnsmasq.d` and `/etc/aredn_include/dnsmasq-user.conf`.
- RFC 1035 master (zone) files were rejected: I found no zone-file loader in the dnsmasq man page (its only authoritative-zone feature builds answers from its own hosts data), so a zone file would need a converter on every gateway for no gain. A relay that runs another resolver gets a renderer from the same canonical file (not in phase 1).
- Multiple addresses per name are several lines with the same name (and IPv4 and IPv6 may be mixed). Aliases (several names on one line) are not allowed in the channel, so that each name is checked on its own (section 2).

**Canonical form** (what is signed and diffed): lines `ADDR NAME`, one space, lower-case name, sorted by name and then by address bytes, no comments, no blank lines. The order is the same for everyone, so the zstd patch of broadcast note section 1.2 stays small (an address change touches one line). Ranking (section 4) happens on the receiver and never changes the broadcast file.

**Per-line checks at the receiver** (a line that fails is dropped, the rest kept, a counter and a log line are kept): exactly two fields; the name is `[a-z0-9-]` labels, each 1 to 63 bytes, at most 253 bytes, ends in `.ham`, and is owned by the channel's signer (section 2); the address parses as IPv4 or IPv6 and is not unspecified, loopback, link-local, multicast or IPv4-mapped (proposal D8); at most 8 addresses per name and family (section 5).

## 2. Distribution and ownership

**Channels.** Phase 1 (broadcast note B2.3, HTTP cache tree and head push) carries them unchanged:

- `<CALL>/hosts`: published by a licensed station under its own callsign (B2.1). The file holds only names that station owns.
- `hams.com/hosts` (optional, recommended once there are more than a few hundred names): an aggregate that `www.ham` builds from the verified `<CALL>/hosts` channels it holds, signed by the relay issuer key. It exists so that a gateway trusts one publisher instead of thousands, and so that one fetch gets the whole table. It is split into shards when it would pass 512 KiB (section 8).
- The `key:` namespace (B2.1, B-D3) is not allowed to publish host tables: a name needs a callsign owner.

**Who owns a name.** A host name is `[<label>.]*<owner>.ham` where `<owner>` is the label immediately left of `.ham` and is a callsign: `gw.k6bp.ham` and `k6bp.ham` belong to K6BP; `a.b.k6bp.ham` too. A publisher may publish a name only if its owner label equals the callsign in the signing certificate (B2.1: the envelope is signed with a key whose certificate chains to the pinned Identity Root, is unrevoked per the cached CRL, and names that callsign). Slashed calls (`K6BP/M`): the owner label is the base callsign without prefix or suffix (`k6bp`); proposal in D2, since a prefixed call (`VE7/K6BP`) is a different licence in a different country and Bruce may prefer a different rule. Other first-level shapes (`something.ham` where `something` is not a callsign) are reserved for `hams.com` and published only on `hams.com/hosts`.

**Conflict rules** (all evaluated at the subscriber, from data it already has):

1. An entry whose name is not owned by the channel's signer is dropped. Two different callsigns can therefore never collide on a name; the only conflicts are one owner in several channels, or a callsign that changed hands.
2. One owner, several channels (the owner's own `<CALL>/hosts`, other relays publishing for that owner under the owner's certificate, the aggregate): for a name, if any trusted channel signed by the owner holds it, use the union of the addresses from those channels and ignore the aggregate's entries for that name; otherwise use the aggregate's. The most specific, owner-signed source wins. The union is deliberate, so that a club's two gateways can each publish their own address under one name and both are served.
3. An address is removed only by a newer version of the channel that carried it (a channel is the whole file, B1.2). There is no per-entry expiry and no expiry when a channel goes quiet: the table must still work after weeks without internet, and a dead host costs a failed connect, which the client's own fallback handles.
4. Callsign reassigned or certificate revoked: the cached CRL refuses messages signed by the old certificate (B2.2); entries already stored from that certificate are removed at the next CRL update. The new holder publishes under the same callsign; names do not carry over except by being published again. (This is stricter than the DNS rule of Bruce's 2026-11-24 note that old call DNS names stay a year for redirects; that rule is about the hams.com-run DNS, not the broadcast table. Decision D3.)
5. More than 8 addresses of one family for one name: keep the 8 nearest at the receiver (section 5), so a bad or huge entry cannot crowd out the answer.
6. Trust: the subscriber's own list of publishers it accepts. Default: the `hams.com` namespace. An operator adds callsigns or the club's own channels. Nothing is merged from an unlisted publisher.

**Station identification.** Nothing new is transmitted. The broadcast frames identify the sending station as in B6 (every frame begins with the sender's callsign in clear). A gateway's DNS answers to its own LAN are not RF transmissions.

## 3. What dnsmasq does with several addresses (researched, run)

Facts below were run against dnsmasq 2.94 built from git, with `--no-hosts --addn-hosts=<file>` and a hosts file holding the same name three times in IPv4 and three times in IPv6:

- **Round-robin is on by default and rotates hosts-file answers too.** Three queries returned `10.0.0.1 10.0.0.3 10.0.0.2`, then `10.0.0.3 10.0.0.2 10.0.0.1`, then `10.0.0.2 10.0.0.1 10.0.0.3` (the file order was `.3 .1 .2`). Man page: "Dnsmasq normally permutes the order of A or AAAA records for the same name on successive queries, for load-balancing" (`--no-round-robin`). Code: `src/cache.c` `cache_find_by_name` moves entries up the hash chain on each lookup ("Move all but the first entry up the hash chain this implements round-robin"); it is skipped when `no_rr` is set, and the rotation applies to `F_HOSTS` entries (read, then confirmed by the run).
- **With `--no-round-robin` the answer is the file order**, on every query: `10.0.0.3 10.0.0.1 10.0.0.2`, and likewise for AAAA (run). The option is global, not per name; it also stops rotation of forwarded answers for internet names (they then come in the upstream's order). That is the price, and it is small: upstream resolvers rotate their own answers.
- **A and AAAA are separate answers**, each in its own file order (run). dnsmasq cannot order across families; that is for the client (section 6).
- **Reload.** Two ways, and they differ by orders of magnitude on a big table (section 8):
  - SIGHUP "clears its cache and then re-loads /etc/hosts ... --addn-hosts or --hostsdir"; it does not re-read the configuration file, and it calls the DHCP lease script for every lease (man page, NOTES). On a 170,141-line file it took about half a second (run, section 8). The file is replaced by writing a dotfile and renaming it over the old one, so dnsmasq never reads half a file.
  - `hostsdir` re-reads the changed file by inotify, with no signal; the new file order was served (run, with the dotfile-and-rename write: dnsmasq ignores dotfiles, `~` and `#...#` names, `src/inotify.c`; a temporary file with an ordinary name in the directory is read as a hosts file too and gave the wrong order for the interval, run). But the cost grows with the whole cache, not the file: 3 s CPU for a 16,922-line file, 114 s for a 51,008-line one (section 8), and 29 s to rewrite a 1,701-line file while 170,141 lines were loaded. **So `hostsdir` is only for small tables; the design uses `addn-hosts` and SIGHUP.**
- **Config.** `/tmp/dnsmasq.d/*.conf` is read at start only, so the package's init script writes its lines (`addn-hosts=/var/run/hams/hosts.d`, `no-round-robin`, `local-ttl=60`, the `.ham` rule) there once and restarts AREDN's dnsmasq once, the way `hams-node-dns` writes `server=/ham/ADDR` (README 2026-11-23). AREDN's own `hostsdir=/var/run/arednlink/hosts` stays as it is. A rejected snippet stops AREDN's dnsmasq entirely (README, same section), so only our own lines go in the file and the init script checks them with `dnsmasq --test` first.
- **Zero TTL.** Hosts-file answers carry TTL 0 unless `--local-ttl` is set (run: `0` in the first test, `300` with `--local-ttl=300`). With nearest-first a long TTL pins an old order in client caches, so: `local-ttl=60` (decision D6). AREDN's stock config does not set it.
- **`localise-queries`** (AREDN sets it): if a name has several IPv4 addresses and at least one is on the subnet of the interface the query came in on, only the addresses on that subnet are returned (man page; `src/rfc1035.c` applies it to IPv4 only). This is a LAN-first rule for free, and it also hides the fallback addresses when the LAN host is down; the ranker's output is still what is served otherwise.
- **`filter-AAAA`** (AREDN sets it, and AREDN's patch `703-disable-ipv6-dnsmasq.patch`, which builds dnsmasq with `-DNO_IPV6` and adds "Never forward AAAA" to the forwarder): the 2026-11-23 run in `openwrt/hams-node/README.md` found that AREDN's dnsmasq drops every forwarded AAAA but answers a local `host-record` AAAA. The same holds for a hosts-file AAAA in the upstream build: with `--filter-AAAA`, `AAAA w.t.ham` from a hosts file returned the address (run). Whether AREDN's own binary does the same for hosts-file data is not run here (D5 test, section 10); until then IPv6 addresses on an AREDN node's own DNS are unconfirmed, and the existing second IPv6 resolver path (`v6_addr`, README) remains the way to give IPv6 clients AAAA.

**Names the table has, for types the table does not.** With `server=/ham/ADDR` (what `hams-node-dns` writes) and a table name that has only A lines, `AAAA name` is forwarded to the resolver, and when the resolver is unreachable the client waits for its own timeout (run: the query timed out). With AREDN's `filter-AAAA` the same AAAA returns an empty NOERROR at once (run, upstream build). With `local=/ham/` every query for a `.ham` name is answered from local data only: A, AAAA-for-A-only-name (empty NOERROR) and unknown names (NXDOMAIN) all came back immediately with the resolver dead, and `local=/ham/` took precedence over `server=/ham/ADDR` (run). But then TXT, TLSA (the proxy CA path) and CNAME for `.ham` names stop working, since the table has none.

Decision D4 (Bruce): which one.
- **A: table-only `.ham`** (`local=/ham/`): `.ham` always comes from the table, nothing is forwarded, the answer is instant with or without internet. Costs: no TLSA/TXT/CNAME for `.ham` through this resolver; a name that is not in the table does not resolve at all.
- **B: table first, forward the rest** (keep `server=/ham/ADDR`): names in the table are answered locally for A and AAAA; other names and other types go to the hams.com Net resolver. Costs: the AAAA-of-A-only-name delay when the internet is down (not on AREDN, which has `filter-AAAA`).
- Recommendation: **B** on AREDN nodes (`filter-AAAA` removes the hang; TLSA and TXT keep working), **A** on a relay or OpenWrt gateway that has no use for TLSA, and a per-gateway setting `unknown_ham = forward | nxdomain`.

## 4. Nearest first: what the routing daemon gives us

### 4.1 Babel on AREDN (researched)

- **Metric is a sum of link costs, not hop count and not speed.** RFC 8966 section 2.1: "the metric of the route is the sum of the costs of all the links along the route"; section 3.5.2 recommends the additive metric; infinity is FFFF hexadecimal (65535). Cost computation is a local policy (section 3.4.3): Appendix A.2.1 (k-out-of-j, wired, cost = the configured nominal cost) and A.2.2 (ETX, wireless, from the loss in both directions). Source: https://www.rfc-editor.org/rfc/rfc8966.txt.
- **AREDN's per-link base costs** (`aredn_packages/net/babel/files/babel.mesh`): `rxcost` wired 96, wireless 256, tunnel 206 (hello 10 s, RTT penalty from 10 ms up to 400 ms adds at most 400), xlink 150, lan radio 256, supernode 206. In AREDN's babeld (`neighbour.c`), a lossy wireless link has its cost doubled on top of ETX, and RTT adds `neighbour_rttcost` (linear between `rtt_min` and `rtt_max` up to `max_rtt_penalty`). So, with equal hop counts, LAN (96) < tunnel (206) < RF (256) holds in the defaults, which is the requested tie rule, and it needs no extra classes. It is not strict: three wired hops (288) lose to one RF hop (256), and a poor RF link (ETX 2 means 512, with the doubling more) loses to a tunnel.
- **Hop count is not exposed.** There is no hop field in `dump` output; only the metric. Speed is not exposed either (only loss and RTT enter the metric). The AREDN link-quality manager (`mgr/lqm.uc`) keeps per-neighbour link quality, costs and RTT from the same socket, nothing more. Phase 1 therefore ranks by Babel metric, which is cost: it covers hops and quality; it does not see the nominal bit rate (a clean 1 Mbit/s link and a clean 100 Mbit/s link have the same ETX). Decision D7: accept that, or add a per-interface speed from `iw station dump` later.
- **How to read it.** babeld has a local interface (Unix socket `/var/run/babel.sock` in AREDN's `babel.conf`, `local-path-readwrite`; babeld man page, `local-port` / `local-path`). Upstream commands `dump` and `monitor` (`configuration.c`, `local.c`): `dump` prints interfaces, neighbours, xroutes and routes once; `monitor` prints them and then streams `add`, `change`, `flush` lines as they happen. AREDN's babeld adds `dump-interfaces`, `dump-neighbors`, `dump-routable-neighbors` and `dump-installed-routes` (`aredn_packages/net/babel/files/configuration.c`), which AREDN's own scripts use through the socket (`aredn/files/usr/share/ucode/aredn/babel.uc`, `socat` in `mgr/lqm.uc`). Line formats (upstream `local.c`):
  - route: `add route <id> prefix <p/len> from <src> installed yes|no id <eui64> metric <m> refmetric <r> via <nexthop> if <ifname>`
  - neighbour: `add neighbour <id> address <ll> if <ifname> reach <hex> ureach <hex> rxcost <n> txcost <n> [rtt <ms> rttcost <n>] cost <n>`
  AREDN's own code treats metric 65535 as unreachable and keeps only installed routes in table 20 (`babel.uc` `getInstalledRoutes`). A destination's metric is that of the longest matching installed prefix (a node announces its `/32` and its LAN subnets).
- **Not readable from a LAN host.** `babel.conf` sets a Unix socket, no TCP port, and `reflect-kernel-metric false` (the kernel route priority is a constant 1, `kernel-priority 1`), so the kernel routing table on the node does not carry the metric either. The ranker therefore runs **on the AREDN node** (a `hams-node-hosts` package next to `hams-node-dns`). A relay or computer behind the node that serves its own DNS cannot read Babel metrics without a node-side helper (none planned: such a relay uses the node's DNS, or the kernel view below).
- **IPv6 on AREDN.** Babel on AREDN carries IPv4 `10.x` routes (`v4-via-v6 true`). IPv6 addresses (the hams.com /40 space) are not in Babel; they are reached over the internet tunnel. The ranker has no metric for them: they sort after every address with a metric and keep the canonical order among themselves.

### 4.2 Relay or stock OpenWrt (kernel routes)

The relay (`daemons/hams_local_relay`) has no routing code today (no route table, netlink or Babel use found in the crate). On a host that is not an AREDN node the only local view is the kernel FIB: `RTM_GETROUTE` (`ip route get ADDR`) gives the output interface, gateway and the route priority. Classes in this order, then canonical order: (0) the address is on-link on a LAN interface; (1) reached through a LAN gateway; (2) reached through a tunnel interface (WireGuard, `tun`, GRE: by interface type); (3) anything else. The route priority is used within a class. This does not see beyond the first hop; it is cruder than Babel and says so in the log. No active probing (no ping or RTT measurements) in phase 1 (decision D7).

### 4.3 The ranking function

For every name with at least two addresses of one family, per family, the receiver computes `cost(addr)`: the Babel metric of the longest matching installed route; 0 for an address configured on a local interface or in a directly connected subnet; no value (sorts last) for no route or metric 65535. Order by `cost`, ties by canonical order.

- **Stability.** Metrics change with every hello. A new order is committed only if it differs from the current one by more than a margin: two neighbours in the order swap only when the later one is cheaper by more than `max(16, 10 percent)` (insertion from the previous order, so the result is deterministic and a flapping metric causes no rewrite). The ranker looks at the routes every 60 s (one `dump-installed-routes`, as AREDN's own web page does), and writes at most once a minute. A `monitor` stream could replace the poll; not needed for 60 s.
- **What is written.** One file per source in `/var/run/hams/hosts.d` (dotfile, rename), names with their addresses in ranked order, then SIGHUP, so at most one reload a minute however often metrics move. Only a name with two or more addresses of one family can change order, so the renderer rewrites and signals only when such a name's order changed or a channel changed. dnsmasq's `no-round-robin` keeps the file order in the answer.
- **Unreachable addresses** are not removed: they stay at the end, so a table remains complete when a link is down for a moment.
- Failure: if the Babel socket cannot be read, the last ranking stays; with no ranking yet, canonical order.

## 5. What clients do to the order (RFC 6724, researched, run)

DNS gives an ordered list per family; the client's library then sorts it. Sources: RFC 6724 (https://www.rfc-editor.org/rfc/rfc6724.txt), RFC 8305 (https://www.rfc-editor.org/rfc/rfc8305.txt), glibc `nss/getaddrinfo.c` `rfc3484_sort`, musl `src/network/lookup_name.c` (both read, plus the glibc run below).

- **Destination address selection sorts both families together** by ten rules in order, and "Rule 10: Otherwise, leave the order unchanged" is the tiebreak (RFC 6724 section 6). Rule 6 uses the policy table: `::/0` 40 (IPv6 global), `::ffff:0:0/96` 35 (IPv4), `2002::/16` 30, `2001::/32` 5, `fc00::/7` 3 (section 2.1). So a standard client puts a global IPv6 address before an IPv4 address **whatever the DNS order**, and a ULA after IPv4. The DNS cannot change the order between families; it can only order within one.
- **Rule 9 re-sorts within a family by longest common prefix with the client's own source address.** "Rules 9 and 10 MAY be superseded if the implementation has other means of sorting destination addresses" (section 6). Run on glibc 2.41, hosts file `2001:db8:ffff::1, 2001:db8:0:2::1, 2001:db8:0:1::9` (that order, served unchanged by dnsmasq with `no-round-robin`), client with source `2001:db8:0:1::5/64`: `getaddrinfo` returned `2001:db8:0:1::9, 2001:db8:0:2::1, 2001:db8:ffff::1`, **the reverse of the DNS order**. So for IPv6, a glibc client overrides nearest-first with "most similar address", which for our /40 plan (a /60 per member) is "same member first, then arbitrary", not network distance.
- **For IPv4, glibc applies Rule 9 only inside the client's subnet.** Its code gives a non-zero common prefix only when source and destination are in the same subnet (`nss/getaddrinfo.c`: "Outside of subnets ... common address prefixes for IPv4 addresses make no sense"). Run: client `10.77.0.5/24`, DNS order `10.99.0.1, 10.77.0.9, 10.88.0.2`; `getaddrinfo` returned `10.77.0.9, 10.99.0.1, 10.88.0.2`: the same-subnet address first, the rest in DNS order. Same-subnet first agrees with nearest-first, and the rest keeps our order.
- **musl** (OpenWrt's C library) returns an all-IPv4 list unsorted ("No further processing is needed if ... there are only IPv4 results", `lookup_name.c`) and applies only a subset of the rules (rules 3, 4 and 7 omitted) when both families are present. Read, not run.
- **Happy Eyeballs (RFC 8305 section 4)**: the client sorts per RFC 6724, "if the client is stateful and has a history of expected round-trip times ... it SHOULD add a Destination Address Selection rule between rules 8 and 9 that prefers addresses with lower RTTs", then interleaves families and tries the next address after 250 ms (section 5). A browser that does this finds the near address by itself and our order is only a hint. Windows, macOS, Android and browser-internal resolvers were not tested.

**What we control, and what we do not.** Control: the order within a family for clients that keep it (musl, the first-record clients such as `dig`, most simple tools, IPv4 on glibc outside the local subnet); that every address is present (a client that is not first-fit still has fallbacks); the TTL; that a name is answered with at most 8 addresses per family, the nearest ones. No control: IPv6 order on a client that applies Rule 9; the order between IPv4 and IPv6; clients that sort by their own RTT history. Mitigations, to decide (D9): (a) none, document the limit; (b) for AAAA, return only the nearest address when the gateway can rank (names with several far IPv6 addresses then lose failover); (c) later, RFC 7078 policy distribution to set the client's table, not relied on. Recommendation: (a) now. The test (section 10) records the client order, so a regression in the claim is visible.

## 6. Fallback when the internet is down

- The table is local files; dnsmasq answers from it with no upstream. All table names resolve with the internet down (run: resolver dead, A answered at once).
- Internet names keep working through the normal upstream while it is up. Nothing about the table changes them, except that `no-round-robin` is global (section 3).
- `.ham` names: from the table first (D4 above for what happens to names and types not in the table).
- A gateway that has never received a table serves nothing from it and behaves as before.
- Stored channel versions survive a restart (broadcast note B1.2 step 5 replaces the stored file atomically); the renderer re-renders from them at boot, before any network.

## 7. Station identification and airtime

Frames follow B6 and the airtime rules B5 (per-publisher caps and the per-link bucket). A host-table channel is `latest_only`, so a gap in `seq` costs nothing. Daily traffic for a subscribed channel: one head request (about 190 bytes) when nothing changed, a zstd patch when it did (section 8).

## 8. Size (synthetic tables, run)

Tables were generated at random: one IPv4 address for 80 percent of names, two for 20 percent, one global IPv6 address for half of the names, callsign-style owners and short host labels (`gw12.w1abc.ham`), canonical form. This is a synthetic stand-in; real addresses compress better (IPv6 addresses in one /40 share their first bytes) and real names are shorter or longer. Next day: 1 percent of names re-addressed, 0.5 percent removed, 0.5 percent added (2 percent churn). Sizes in bytes from `zstd -19` and `zstd -19 --patch-from` (the delta format B-D10 picks).

| names | lines | raw file | zstd whole | zstd delta of a 2% day |
|---|---|---|---|---|
| 1,000 | 1,701 | 64,408 | 24,130 | 894 |
| 10,000 | 16,922 | 642,331 | 223,002 | 9,419 |
| 100,000 | 170,141 | 6,467,066 | 2,101,842 | 97,654 |

About 64 bytes of file per name, 38 per line, and 0.9 to 1 bytes of delta per name per day at 2 percent churn (the delta is roughly 48 bytes per changed name). dnsmasq memory (run, VmHWM, x86_64): about 2.7 MB (1,000), 4.9 MB (10,000), 25.9 MB (100,000) including a base of about 2.7 MB, so about 137 bytes per line; 32-bit MIPS and ARM nodes were not measured.

**Limits from the broadcast note.** B2.2 caps a message payload at 64 KiB and a whole file fetched by HTTP at 1 MiB (B-D4). So a table of 10,000 names (642 KB) is one channel, 100,000 names (6.5 MB) is not. Rule: no host-table channel may exceed 512 KiB raw; the aggregate is split by `SHA-256(owner)` into K shards `hams.com/hosts/<i>` with K a power of two published in `hams.com/hosts/index`, an owner never split across shards, K doubled when any shard passes 512 KiB (about 8,000 names per 512 KiB with this synthetic mix, so K = 2 at 10,000 names and K = 16 at 100,000 names). A gateway subscribes to all shards. At 100,000 names the delta of a 2 percent day is about 98 KB across 16 shards, about 6 KB per shard (under the 64 KiB message cap), and 98 KB a day is 0.9 percent of one day of the default 2 kbit/s link bucket (B5, 21.6 MB/day).
Per-owner channels are small (tens of names, a few KB); 5,000 owners with a daily head each is about 1 MB of head traffic a day at the tree root, which is the reason the aggregate exists.

**Reload cost (run, dnsmasq 2.94 on this box, one rewrite of the whole file):**

| lines in the file | by | CPU time to apply a rewrite |
|---|---|---|
| 16,922 | `hostsdir` (inotify) | 3 s |
| 51,008 | `hostsdir` | 114 s |
| 84,719 | `hostsdir` | not finished after 300 s (stopped) |
| 1,701 (file) with 170,141 lines already loaded | `hostsdir` | 29 s |
| 170,141 | `addn-hosts` and SIGHUP | about 0.5 s (total CPU 1.3 s with the 0.8 s first load) |

The `hostsdir` path grows with the square of the cache, and also pays for every other name loaded, while a SIGHUP full reload is linear and fast. Hence the rule of section 3: `addn-hosts` and SIGHUP, never `hostsdir`, for tables of more than a few thousand names. Cause not investigated (read of `src/inotify.c` and `src/cache.c` would show it; a finding for the dnsmasq upstream list is Bruce's call, see CLAUDE.md on outside reports). x86_64 numbers; a MIPS node is slower by an unmeasured factor, which is why section 11 item 6 measures on hardware.

## 9. Decisions for Bruce

- D1. Format: hosts-file lines `ADDR NAME`, no aliases, canonical sorted form (section 1). Recommended: yes.
- D2. Ownership: owner = the callsign label immediately left of `.ham`; slashed callsigns use the base call; other first-level names reserved for `hams.com` (section 2). Is the base-call rule right for `VE7/K6BP`-type calls and for club and event calls?
- D3. Callsign change: entries from a revoked or reassigned certificate leave at the next CRL; no one-year grace on the broadcast table (section 2, rule 4). Recommended: yes.
- D4. `.ham` for names and types not in the table: B (forward the rest) on AREDN and A (table-only, `local=/ham/`) on relays and OpenWrt, per-gateway setting (section 3). Or one rule for all.
- D5. Global `no-round-robin` on gateways that enable the table (costs the rotation of internet answers). Recommended: yes. Plus: AREDN's `filter-AAAA` may hide IPv6 table answers; confirm by test, then say whether IPv6 table names are served by the node (if the test passes) or only by the existing `v6_addr` resolver path.
- D6. `local-ttl=60` on those gateways. Recommended: yes.
- D7. Nearest = Babel metric (cost: hops and loss and RTT), not strict hop count and not nominal speed; kernel classes on non-AREDN hosts; no active probing. Hysteresis `max(16, 10%)`, 60 s poll and write. Recommended: yes; say if the hop count must dominate.
- D8. Address filter on received lines: drop unspecified, loopback, link-local, multicast, IPv4-mapped; at most 8 addresses per name and family. Do we also restrict addresses to the mesh `10/8` and our IPv6 /40 plus the publisher's own public ranges? Recommended: no, the owner answers for the name.
- D9. Client re-sorting (RFC 6724 Rule 9 reverses our IPv6 order on glibc): document only, or return the nearest AAAA only. Recommended: document only.
- D10. Aggregate `hams.com/hosts`: build it (sharded at 512 KiB) in phase 1, or only per-owner channels first. Recommended: per-owner channels and the aggregate together, since a gateway should not have to list thousands of callsigns.

## 10. Test that a resolver gets all addresses (to write with the implementation)

`openwrt/hams-node/tests` already runs a real dnsmasq in `unshare -Urnm` (README, "real dnsmasq with `hams-node-dns render`"). The new test, `test_hams_node_hosts.py`, in the same style:
1. Render a table with names holding 3 IPv4 and 3 IPv6 addresses each and start dnsmasq with the shipped config (`no-round-robin`, `local-ttl=60`, the hostsdir). `dig A` and `dig AAAA` must each return all three, 10 times in a row, always in the same order (the round-robin fail is a different order on query 2; this run showed it).
2. Fake the route source: a stub that prints the AREDN `dump-installed-routes` lines with chosen metrics; the answer order must follow them; change the metrics (within the margin: no rewrite; beyond it: one rewrite and the new order, with no restart).
3. Resolver dead, name in table: A and AAAA answered at once; unknown `.ham` name: forward or NXDOMAIN per D4.
4. Client order record: `getaddrinfo` in the namespace for the three-IPv6 case, so the Rule 9 reversal is a recorded fact.
5. On a real or virtual AREDN node (QEMU image, as README 2026-11-23): `filter-AAAA` with hosts-file AAAA data; `addn-hosts` and `no-round-robin` from `/tmp/dnsmasq.d`; the SIGHUP reload with the node's DHCP leases present.

## 11. Implementation to-dos (written to `night_shift_todo/` after the review)

1. Channel and parser: canonical form, per-line checks, ownership and merge rules of section 2, in the shared crate used by the relay and the node packages, with property tests (owner spoofing, alias lines, address junk).
2. `www.ham`: accept `<CALL>/hosts`, build `hams.com/hosts` and its shards and index (B-to-do 3).
3. `hams-node-hosts` (hams_open/openwrt): renderer into `/var/run/hams/hosts.d` (dotfile plus rename, then SIGHUP through the init script), the one-time dnsmasq conf lines, `no-round-robin`, `local-ttl`, `local=/ham/` per D4; Babel reader (poll `dump-installed-routes`), ranker with hysteresis, the kernel-FIB reader for non-AREDN hosts. Same ranker as a library for the relay.
4. Relay: subscribe to the channels, merge, write the same files for the host's dnsmasq; find out whether the relay serves DNS itself.
5. The tests of section 10, including the real AREDN image run (that run decides D5's IPv6 question).
6. Measure the SIGHUP reload of a big table on a real AREDN node (the section 8 table is x86_64 only) and set the per-gateway name limit by the result.
