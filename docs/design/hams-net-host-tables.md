# Host tables on the hams.com network: broadcast, merge, nearest-first (design note, draft)

Status: draft for review, 2026-12-04. To-do: `night_shift_todo/high/hams-net-host-tables-broadcast-nearest-first.md` (hams_com).
Builds on `docs/design/hams-net-reliable-broadcast.md` (hams_shared PR #1618, "the broadcast note"): the host table is one more channel on it. Section and decision numbers written `B2.3`, `B-D4` refer to that note.
Related: `openwrt/hams-node/README.md` (hams-node-dns, AREDN dnsmasq findings of 2026-11-23).

## Goal and scope

Bruce, 2026-12-04: DNS does not fit the over-air network. A gateway or relay should receive host tables by broadcast and serve them on the LAN, for example as a hosts file; names may have several addresses (IPv4 and IPv6) and all must work; the host should learn its own links and answer closest-first by hop count and speed; the table is used when the internet is down.

Ships first: the channel and merge rules (sections 1 and 2), dnsmasq rendering with nearest-first order, from Babel on an AREDN node and from the kernel routes elsewhere (sections 3 to 5), and the size limits (section 8). Not shipped: a resolver other than dnsmasq, active probing of link speed or RTT, sharding of the aggregate, anything that needs AREDN to change.

**What was run and what was only read.** Run: dnsmasq 2.94 (development tree, git `035eaa2`, built on this box, in an unprivileged `unshare -Urnm` namespace); glibc 2.41 `getaddrinfo`; zstd sizes and dnsmasq memory and reload times (section 8). Read only, not run: everything about AREDN's own build (sources `aredn/aredn` `b28374b`, `aredn/aredn_packages` `8233f54`, its babeld 1.13.1 with patches), babeld upstream `e61f383`, the route and neighbour line formats, musl's `lookup_name.c`, glibc's `nss/getaddrinfo.c` (master, 2026-12-04), the RFC texts, the dnsmasq man page and source, the SIGHUP lease-script behaviour. AREDN's own dnsmasq binary was not rebuilt; its earlier run on stock AREDN 4.26.10.0 is in `openwrt/hams-node/README.md`. No real AREDN node or RF link was used.

## 1. Format: hosts-file lines

**Pick: `/etc/hosts` format**, one address and one name per line (`ADDR NAME`); the channel payload is the file, UTF-8, LF.

- dnsmasq (AREDN and stock OpenWrt) reads it directly: `addn-hosts` (a file, or a directory read in alphabetical order) and `hostsdir` (section 3). Source: dnsmasq man page (https://thekelleys.org.uk/dnsmasq/docs/dnsmasq-man.html). AREDN already uses `hostsdir=/var/run/arednlink/hosts` for its own names (`aredn/files/etc/dnsmasq.conf`) and reads extra `*.conf` from `/tmp/dnsmasq.d` and `/etc/aredn_include/dnsmasq-user.conf`.
- RFC 1035 master (zone) files were rejected: I found no zone-file loader in the dnsmasq man page, so a zone file would need a converter on every gateway for no gain.
- **Our names live in our own separate file; we never touch the user's (Bruce, 2026-12-04).** On a gateway (OpenWrt, AREDN) the package never writes `/etc/hosts`, never edits the user's own dnsmasq configuration, and never adds, changes or removes the user's uci host entries (`dhcp` `host` sections, existing `addnhosts` entries, `domain` sections). dnsmasq reads our table from a separate file or directory of our own (`/var/run/hams/hosts.d` below, with the compressed copy in `/etc/hams/hosts/`), added to stock OpenWrt as one extra uci `addnhosts` list entry (Bruce wrote `addn_hosts`; the OpenWrt `dhcp` option is spelled `addnhosts`, to be checked on a real image) and on AREDN through the `/tmp/dnsmasq.d` snippet of section 3. The file holds only `.ham` names and /40 names (section 1 checks), and only our updater replaces it, atomically (a dotfile written beside it, then a rename). The package's uninstall removes only its own entry and file. dnsmasq's default read of `/etc/hosts` stays on (we do not set `--no-hosts`), so the user's hosts file keeps working beside ours; a name in both is answered from both, and the user's entry wins nothing special (dnsmasq merges them), which is noted in the runbook.
- Several addresses for a name are several lines with that name (IPv4 and IPv6 may be mixed). Aliases (several names on a line) are not allowed in the channel, so each name is checked on its own.

**Canonical form** (what is signed and diffed): lines `ADDR NAME`, one space, lower-case name, sorted by name, then IPv4 before IPv6, then by address value; no comments, no blank lines. Everyone gets the same bytes, so the zstd patch of B1.2 stays small (an address change touches one line). Ranking (section 4) happens on the receiver and never changes the broadcast file.

**Per-line checks at the receiver** (a failing line is dropped, the rest kept, with a counter and a log line): exactly two fields; the name is `[a-z0-9-]` labels of 1 to 63 bytes, at most 253 bytes, ends in `.ham`, and is owned by the channel's signer (section 2); the address parses as IPv4 or IPv6 and is not unspecified, loopback, link-local, multicast or IPv4-mapped (D8).

## 2. Distribution and ownership

**Channels** (carried unchanged by B2.3, phase 1):

- `<CALL>/hosts` and any other channel of namespace `<CALL>` whose name starts with `hosts` (for example `K6BP/hosts.gw2`): published by a licensed station under its own callsign (B2.1). One channel has one publisher key and one `seq`; an owner with two gateways publishes two channels. The file holds only names the callsign owns.
- `hams.com/hosts`: an aggregate that `www.ham` builds from the owner channels it holds, signed by the relay issuer key. It exists so that a gateway trusts one publisher instead of thousands and fetches one file. Phase 1 limit: 512 KiB raw (about 8,000 names with the section 8 mix); beyond that it needs sharding, sketched in section 8 and not shipped.
- The `key:` namespace (B2.1, B-D3) may not publish host tables: a name needs a callsign owner.

**Who owns a name.** A host name is `[<label>.]*<owner>.ham`; `<owner>` is the label immediately left of `.ham` and is a callsign: `gw.k6bp.ham` and `k6bp.ham` belong to K6BP, and so does `a.b.k6bp.ham`. An owner channel may carry a name only if its owner label equals the callsign in the signing certificate (B2.1: chains to the pinned Identity Root, not revoked per the cached CRL, names that callsign). Slashed calls (`K6BP/M`): the owner label is the base callsign (`k6bp`) (D2). Any first-level name that is not a callsign is reserved for `hams.com` and appears only in the aggregate.

**The aggregate is the one exception to the ownership check.** Its signer is the relay issuer key, which owns no callsign names. A subscriber accepts any `.ham` name from it, so it trusts `hams.com` to have checked ownership when `www.ham` rebuilt it. Threat: `hams.com` could assert any name, and owner signatures are not carried in the aggregate; only a subscriber of the owner's own channel can see a difference. That is the same trust a client already places in `hams.com` for the CRL and operator lists; end-to-end checking is what the owner channels are for.

**Conflict rules** (evaluated at the subscriber, from data it already holds):

1. In an owner channel, an entry whose name is not owned by the signer is dropped, so two callsigns never collide on a name.
2. **An owner's own channels are authoritative for that owner, including for absence.** If the subscriber trusts at least one channel of owner O, then every name of O comes only from O's channels (the union of their addresses, de-duplicated) and the aggregate's entries for O are ignored. A name O removed stays removed even if the aggregate is stale. For an owner whose channels the subscriber does not follow, the aggregate is used. The default trust list is `hams.com` alone, so by default the aggregate decides; an operator adds callsigns to get end-to-end checking.
3. An address is removed only by a newer version of the channel that carried it (B1.2). No expiry, and none when a channel goes quiet: the table has to work after weeks without internet; a dead host costs a failed connect, which the client's fallback handles.
4. **Callsign change and key rotation.** Entries stay tied to the callsign. A valid message from any unrevoked certificate naming the callsign replaces that channel's stored version, so a new holder takes over the names. Revocation stops new messages from that certificate; the stored entries stay until replaced, except when the CRL entry's reason is `keyCompromise`, which purges them (a rotation does not wipe a valid owner's names while they are offline). **This needs one amendment to the broadcast note:** B2.2 drops any message whose `seq` is not above the highest accepted, so a new holder (or a rotated key) starting at a low `seq` would be dropped for ever, and a stolen key that published a huge `seq` would jam the channel. Proposal for B2.2: keep the highest `seq` per `(channel, signing certificate serial)`, and accept a message from a certificate whose `notBefore` is later than that of the certificate of the stored version. Raise it in the review of #1618. Aggregate entries are removed when `www.ham` rebuilds the aggregate after it has applied the CRL.
5. More than 8 addresses of one family for a name: the renderer keeps the 8 nearest (section 4), so one bad entry cannot crowd out the answer or push a UDP reply past its size.

**Station identification.** The host-table frames identify the sending station exactly as B6 does (every frame begins with the sender's callsign in clear). Anything over about 1,200 bytes moves by HTTP and carries no frame header; whether that identifies is B6's open item (B to-do 6), and this design depends on its answer. A gateway's DNS answers to its own LAN are not RF transmissions.

## 3. What dnsmasq does with several addresses (researched, run)

Run against dnsmasq 2.94 built from git, with `--no-hosts --addn-hosts=<file>`, a hosts file holding one name with three IPv4 and three IPv6 addresses:

- **Round-robin is on by default and rotates hosts-file answers too.** Three queries returned `10.0.0.1 10.0.0.3 10.0.0.2`, then `10.0.0.3 10.0.0.2 10.0.0.1`, then `10.0.0.2 10.0.0.1 10.0.0.3` (file order `.3 .1 .2`). Man page: "Dnsmasq normally permutes the order of A or AAAA records for the same name on successive queries, for load-balancing" (`--no-round-robin`). Code (read): `src/cache.c` `cache_find_by_name` moves entries up the hash chain on each lookup ("this implements round-robin") unless `no_rr`.
- **With `--no-round-robin` the answer is the file order on every query**: `10.0.0.3 10.0.0.1 10.0.0.2`, and likewise for AAAA. The option is global; it also stops rotation of forwarded internet answers (they come in the upstream's order), a small cost since upstream resolvers rotate.
- **A and AAAA are separate answers**, each in file order. dnsmasq cannot order across families; that is the client's (section 5).
- **Several files in one directory are not ranked as one list.** (Reviewer run.) A name with `.5 .1` in file `a` and `.9 .2` in file `b` is answered `.5 .1 .9 .2`: file order, not a merged ranking. So the renderer writes **one merged file** with every name wholly in it.
- **Reload.** SIGHUP "clears its cache and then re-loads /etc/hosts ... --addn-hosts or --hostsdir"; it does not re-read the configuration file, and it calls the DHCP lease script for every lease (man page, NOTES; read). `hostsdir` re-reads a changed file by inotify without a signal; a dotfile written beside and renamed over the file works (dnsmasq ignores dotfiles, `~` and `#...#`, `src/inotify.c`), while a temporary file with an ordinary name in the directory is read as a hosts file too and gave the wrong order for the interval (run). **But the inotify path is slow on a big cache**: `src/inotify.c` calls `read_hostsfile(..., NULL, 0)` without the reverse-hash table that the SIGHUP path passes (`src/cache.c` `cache_reload`), so each line scans the cache (read). Measured (section 8): 3 s for a 16,922-line file, 114 s for 51,008 lines, over 300 s for 84,719, and **29 s to rewrite a 1,701-line file while 170,141 lines were loaded**, against about 0.5 s for a SIGHUP reload of 170,141 lines. So the table is rendered into `addn-hosts` and applied with SIGHUP, never `hostsdir`.
- **AREDN's own `hostsdir` is on the same slow path.** `hostsdir=/var/run/arednlink/hosts` is read by inotify, so every arednlink update pays for the whole cache, including our names. This sets a **name limit on an AREDN node**: until measured on hardware, at most 8,000 names (about 13,600 lines) in the table on a node, which is also the aggregate's phase 1 cap (D10).
- **Config.** `/tmp/dnsmasq.d/*.conf` is read at start only, so the package's init script writes its lines once (`addn-hosts=/var/run/hams/hosts.d`, `no-round-robin`, `local-ttl=60`, the `.ham` rule of D4) and restarts AREDN's dnsmasq once, the way `hams-node-dns` writes `server=/ham/ADDR` (README 2026-11-23). A rejected snippet stops AREDN's dnsmasq entirely (README), so only our lines go in the file and the init script checks them with `dnsmasq --test` first. On stock OpenWrt `/tmp/dnsmasq.d` is read only with `dhcp.@dnsmasq[0].confdir` set, as `hams-node-dns` already handles.
- **Zero TTL.** Hosts-file answers carry TTL 0 unless `--local-ttl` is set (run: `0`; `300` with `--local-ttl=300`). A long TTL pins an old order in client caches, so `local-ttl=60` (D6). The global option also applies to AREDN's DHCP names; the lease TTL has its own `--dhcp-ttl`.
- **`localise-queries`** (AREDN sets it): if a name has several IPv4 addresses and at least one is on the subnet of the interface the query came in on, only the addresses on that subnet are returned (man page; `src/rfc1035.c` does this for IPv4 only; read). That is a LAN-first rule for free, and it hides the fallback addresses while the LAN host is dead, which sits badly with "all addresses must work" (D5, test in section 10).
- **`filter-AAAA`** (AREDN sets it; AREDN's patch `703-disable-ipv6-dnsmasq.patch` builds dnsmasq with `-DNO_IPV6` and adds "Never forward AAAA" to the forwarder; read). The 2026-11-23 run in `openwrt/hams-node/README.md` found AREDN's dnsmasq drops every forwarded AAAA but answers a local `host-record` AAAA. With the upstream build and `--filter-AAAA`, a hosts-file AAAA was answered (run). Whether AREDN's own binary answers a hosts-file AAAA is not run here (section 10). **If it does not, an AREDN node has no IPv6 path for the table at all**: the existing `v6_addr` path is an nft DNAT to the remote hams.com resolver (README), it never reads the local table and fails without internet. The decision is then IPv4 table answers only on AREDN nodes (D5).

**Names the table has, for types the table does not.** With `server=/ham/ADDR` (what `hams-node-dns` writes) and a table name that has only A lines, `AAAA name` is forwarded, and with the resolver unreachable the client waits for its own timeout (run: timed out). With `filter-AAAA` (AREDN) the same AAAA returns an empty NOERROR at once (run). With `local=/ham/`, A, AAAA-for-an-A-only-name (empty NOERROR) and unknown names (NXDOMAIN) all came back at once with the resolver dead, and `local=/ham/` took precedence over `server=/ham/ADDR` (run).

**D4, `.ham` names that the table does not hold.** The to-do says ".ham names always come from the table".
- **A: table only** (`local=/ham/`): literally the to-do. Costs: no TXT, CNAME or PTR for `.ham` through this resolver (the README run says the forward served "service-ad CNAME targets, TXT, PTR"; TLSA goes straight to the resolver and does not pass dnsmasq per the proxy-CA settings in the README, to check); a name not in the table does not resolve. `www.ham` itself must resolve for a node with an empty table to fetch one, so A needs a **seed entry** (the node ships `www.ham`'s address in the package config; the table replaces it once received).
- **B: table first, forward the rest** (keep `server=/ham/ADDR`): names in the table are answered locally for A and AAAA; other names and types go to the resolver. Keeps the services above. Cost: the AAAA delay for an A-only name when the internet is down (not on AREDN, `filter-AAAA`); this does not meet the to-do's wording for names and types the table does not hold.
- Recommendation: **B**, one rule for all gateways (no per-gateway switch), flagged to Bruce as a deviation from the wording; A if he wants the wording.

## 4. Nearest first: what the routing daemon gives us

### 4.1 Babel on AREDN (researched, read)

- **Metric is a sum of link costs, not hop count and not speed.** RFC 8966 section 2.1: "the metric of the route is the sum of the costs of all the links along the route"; section 3.5.2 recommends the additive metric; infinity is FFFF hexadecimal (65535). Cost computation is local policy (section 3.4.3): Appendix A.2.1 (wired, the nominal cost) and A.2.2 (ETX, wireless, from the loss in both directions). https://www.rfc-editor.org/rfc/rfc8966.txt
- **AREDN's per-interface costs** (`aredn_packages/net/babel/files/babel.mesh` and `babeld_wrapper`): wired 96 (`rxcost`, no timestamps); wireless `br-wifi` 256, and `br-fast` **128** (`rxcostfast`); xlink 150; tunnel 206 (or the per-tunnel `network.<wg>.cost`; supernode tunnels `babel.supernode.rxcost`). In AREDN's babeld (`neighbour.c`) a lossy wireless link has its ETX cost doubled, and RTT adds `neighbour_rttcost`, linear between `rtt_min` and `rtt_max` up to `max_rtt_penalty`. Defaults: `rtt_min 10`, `rtt_max 50`, `max_rtt_penalty 4000` on the default stanza, which applies to every wireless interface (they run with timestamps), and `10`, `400`, `400` for tunnels. So an RF hop can cost anywhere from 128 to over 4,000, a tunnel 206 to about 600, a wired hop 96.
- **So metric order does not by itself give "LAN beats tunnel beats RF, all else equal":** a `br-fast` hop (128) beats a tunnel (206), and a loaded RF link costs more than a tunnel. The to-do's tie rule is met by a class tiebreak, not by the defaults (section 4.3).
- **Hop count and speed are not exposed.** A route has a metric, a refmetric and a next hop, no hop field; speed does not enter the metric (a clean 1 Mbit/s link and a clean 100 Mbit/s link have the same ETX). Phase 1 ranks by metric, which covers hops, loss and RTT, and not nominal bit rate (D7).
- **How to read it.** babeld's local interface: a Unix socket `/var/run/babel.sock` (`babel.conf`, `local-path-readwrite`), no TCP port. Upstream `dump` prints interfaces, neighbours, xroutes and routes once; `monitor` prints them and then streams `add`, `change`, `flush` lines (`configuration.c`, `local.c`). AREDN's babeld adds `dump-interfaces`, `dump-neighbors`, `dump-routable-neighbors` and `dump-installed-routes` (`aredn_packages/net/babel/files/configuration.c`), used by `aredn/files/usr/share/ucode/aredn/babel.uc` and by `socat` in `mgr/lqm.uc`. AREDN's route line (`aredn_packages/net/babel/files/local.c`): `add route <id> prefix <p/len> from <src> installed yes|no id <eui64> metric <m> refmetric <r> via <neigh> nexthop <nh> table <t> if <ifname>`; neighbour line: `add neighbour <id> address <ll> if <ifname> reach <hex> ureach <hex> rxcost <n> txcost <n> [rtt <ms> rttcost <n>] cost <n>`.
- **Which routes count.** Only `installed yes`, metric below 65535, in **table 20** (AREDN's `getInstalledRoutes(ROUTING_TABLE)`); tables 21 and 22 (supernode, default WAN) would give every internet address a metric. A destination's cost is that of the longest matching prefix (a node announces its `/32` and its LAN subnets).
- **Not readable from a LAN host.** No TCP port, and `reflect-kernel-metric false` with `kernel-priority 1` means the kernel table carries a constant. The ranker therefore runs **on the AREDN node** (a `hams-node-hosts` package beside `hams-node-dns`). A relay behind the node uses the node's DNS.
- **IPv6.** Babel on AREDN carries IPv4 `10.x` routes (`v4-via-v6 true`). IPv6 addresses (the hams.com /40 space) are reached over the internet tunnel and have no Babel route: they sort after every address with a cost and keep canonical order among themselves.

### 4.2 Relay or stock OpenWrt (kernel routes)

The relay (`daemons/hams_local_relay`) has no routing code (no route table, netlink or Babel use found). On a host that is not an AREDN node the only view is the kernel FIB (`ip route get ADDR`: interface, gateway, priority). Classes: 0 on-link on a LAN interface; 1 through a tunnel interface (WireGuard, `tun`, GRE, by interface type); 2 anything else; within a class the route priority. It does not see beyond the first hop and says so in the log. No probing (D7).

### 4.3 The ranking function

For each name with two or more addresses of one family, per family: `cost(addr)` is the Babel metric of the longest matching table-20 route, or 0 for an address configured on a local interface or in a directly connected subnet, or no value for no route or 65535.

- **Bands, so it is stable.** `band(cost) = floor(log(cost / 96) / log(1.25))` (about 25 percent wide; cost 0 is its own band below all, no value its own band above all). The sort key is `(band, class, canonical order)` with class LAN < tunnel < RF from the route's interface type (AREDN interface names: `wg*` tunnel, `wlan*`/`br-wifi`/`br-fast` RF, the rest LAN), so the tie rule holds inside a band and exact metrics never reorder anything. An address changes band only when its cost is more than 10 percent beyond the band's edge, kept per address. This is a pure function of the previous band and the current cost: no oscillation from a noisy metric, no comparator that is not transitive; new addresses and the first run compute their band fresh.
- **When.** One `dump-installed-routes` every 60 s (AREDN's own web page does the same). The merged file is rewritten and dnsmasq signalled only when a name's order or a channel changed, at most once a minute.
- **What is written.** One merged file in `/var/run/hams/hosts.d/` (dotfile, rename), names with their addresses in ranked order (at most 8 per family), then SIGHUP through the init script. A SIGHUP also flushes dnsmasq's DNS cache and runs the lease script (D5 notes the cost); at 60 s that is acceptable.
- **Unreachable addresses** are not removed: they sort last, so the table is complete while a link is down.
- **Failure.** If the Babel socket cannot be read, the last ranking stays; with none yet, canonical order.

## 5. What clients do to the order (RFC 6724, researched, run)

DNS gives an ordered list per family; the client's library then sorts it. Sources: RFC 6724 (https://www.rfc-editor.org/rfc/rfc6724.txt), RFC 8305 (https://www.rfc-editor.org/rfc/rfc8305.txt), glibc `nss/getaddrinfo.c` `rfc3484_sort`, musl `src/network/lookup_name.c`.

- **Destination selection sorts both families together** by ten rules in order; "Rule 10: Otherwise, leave the order unchanged" is the last tiebreak (RFC 6724 section 6). After rules 1 to 5 (usable, scope, deprecated, home, label), Rule 6 uses the policy table: `::/0` 40 (IPv6 global), `::ffff:0:0/96` 35 (IPv4), `2002::/16` 30, `2001::/32` 5, `fc00::/7` 3 (section 2.1). So a standard client with a usable IPv6 source puts a global IPv6 address before an IPv4 address whatever the DNS order, and a ULA after IPv4. DNS cannot change the order between families.
- **Rule 9 re-sorts within a family by longest common prefix with the client's source address**; "Rules 9 and 10 MAY be superseded if the implementation has other means of sorting destination addresses". Run on glibc 2.41: DNS (and `no-round-robin`) gave `2001:db8:ffff::1, 2001:db8:0:2::1, 2001:db8:0:1::9`; a client with source `2001:db8:0:1::5/64` got `2001:db8:0:1::9, 2001:db8:0:2::1, 2001:db8:ffff::1`, **the reverse**. For IPv6 a glibc client overrides nearest-first with "most similar address"; under our /40 plan (a /60 per member) that means same member first, then arbitrary, not network distance.
- **For IPv4, glibc applies Rule 9 only inside the client's subnet** ("Outside of subnets ... common address prefixes for IPv4 addresses make no sense", `nss/getaddrinfo.c`; read). Run: client `10.77.0.5/24`, DNS order `10.99.0.1, 10.77.0.9, 10.88.0.2`: `getaddrinfo` returned `10.77.0.9, 10.99.0.1, 10.88.0.2`: same-subnet first, the rest in DNS order. Same-subnet first agrees with nearest-first.
- **musl** (OpenWrt's libc; read, not run) returns an all-IPv4 list unsorted ("only IPv4 results", `lookup_name.c`) but sorts IPv6-only and mixed lists with a subset of the rules (3, 4 and 7 omitted), including the prefix rule. So our order survives on musl only for IPv4.
- **Happy Eyeballs (RFC 8305 section 4)**: sort per RFC 6724; "if the client is stateful and has a history of expected round-trip times ... it SHOULD add a Destination Address Selection rule between rules 8 and 9 that prefers addresses with lower RTTs"; then interleave families and try the next address after 250 ms (section 5). Such a client finds the near address by itself; our order is a hint. Windows, macOS, Android and browser-internal resolvers were not tested.

**Control, and no control.** Control: the order within a family for clients that keep it (first-record tools such as `dig`; IPv4 on glibc outside the local subnet; IPv4 on musl); that every address is present; the TTL; at most 8 addresses per family, the nearest. No control: IPv6 order on clients that apply Rule 9; the order between IPv4 and IPv6; clients that sort by their own RTT history. D9: document the limit and do nothing more (recommended). The test in section 10 records the client order so a change shows.

## 6. Fallback when the internet is down

- The table is local files; dnsmasq answers from it with no upstream. All table names resolve with the internet down (run: resolver dead, A answered at once). Internet names keep working through the normal upstream while it is up.
- `.ham` names not in the table: D4.
- Stored channel versions survive a restart: the node keeps them **compressed in persistent storage** (zstd, `/etc/hams/hosts/`, about 180 KB for 8,000 names at the section 8 ratio of 0.35), and re-renders the hosts file in `/var/run/hams/hosts.d` (tmpfs) at boot before any network. A gateway that never received a table serves nothing from it and behaves as before.

## 7. Airtime

Channel traffic follows B5 (per-publisher caps, the per-link bucket) and B6 (station ID). Daily cost of a subscribed channel: one head request (about 190 bytes) when nothing changed, a zstd patch when it did, the whole file only on first fetch and on the weekly fallback of B-D9. **The whole file is the dominant traffic.** B1.2 defines whole-file format 0 as the raw file; there is no compressed whole-file format in the broadcast note. A 512 KiB aggregate is 0.5 MB raw: 0.5 MB over the 2 kbit/s link average is about 35 minutes of the link, once a week per link if the weekly fallback is sent. Proposal for B: fetches by HTTP use `Content-Encoding` zstd (a first fetch of the 8,000-name aggregate is then about 180 KB), and the weekly whole-file broadcast is sent only for channels up to 64 KiB (D10). At 100,000 names the raw file is 6.5 MB, which is 7 hours of the link at 2 kbit/s and over the 1 MiB B2.2 limit: the reason sharding is needed before that size, and not before.

## 8. Size (synthetic tables, run)

Tables generated at random: one IPv4 address for 80 percent of names, two for 20 percent, one global IPv6 address for half of the names, callsign-style owners and short labels (`gw12.w1abc.ham`), in canonical form (section 1). A stand-in: real IPv6 addresses in one /40 share their first bytes and compress better. Next day: 1 percent of names re-addressed, 0.5 percent removed, 0.5 percent added (2 percent churn). Bytes, from `zstd -19` and `zstd -19 --patch-from` (the format B-D10 picks), both files canonical.

| names | lines | raw file | zstd whole | zstd delta, 2% day |
|---|---|---|---|---|
| 1,000 | 1,701 | 64,408 | 24,149 | 290 |
| 10,000 | 16,922 | 642,331 | 223,054 | 2,694 |
| 100,000 | 170,141 | 6,467,066 | 2,102,222 | 26,182 |

About 64 bytes of file per name (38 per line), about 0.35 of that compressed, and a delta of about 0.26 bytes per name in the table per day at 2 percent churn (about 13 bytes per changed name). A 100,000-name day is 26 KB: 0.12 percent of the 21.6 MB a day of the default link bucket (B5). An earlier draft of this table used files whose addresses within a name were in different orders, which inflated the delta 3.5 times; canonical form is what keeps it small, so the canonical sort is a requirement, not a nicety.

**dnsmasq memory** (run, VmHWM, x86_64): 2.7 MB with 1,701 lines, 4.9 MB with 16,922, 25.9 MB with 170,141; the marginal cost between 10,000 and 100,000 names is about 137 bytes per line and the fixed part about 2.5 MB. 32-bit MIPS and ARM nodes were not measured.

**Reload cost (run, dnsmasq 2.94 on this box, one rewrite of the whole file):**

| lines in the file | by | CPU time to apply a rewrite |
|---|---|---|
| 16,922 | `hostsdir` (inotify) | 3 s |
| 51,008 | `hostsdir` | 114 s |
| 84,719 | `hostsdir` | not finished after 300 s (stopped) |
| 1,701 (file) with 170,141 lines already loaded | `hostsdir` | 29 s |
| 170,141 | `addn-hosts` and SIGHUP | about 0.5 s (total CPU 1.3 s with the 0.8 s first load) |

The `hostsdir` path grows with the square of the cache and also pays for every other name loaded; a SIGHUP reload is linear (cause: section 3). x86_64 numbers; a MIPS node is slower by an unmeasured factor, which is why the AREDN name limit is conservative and to-do 6 measures on hardware.

**Limits from the broadcast note, and sharding (not shipped).** B2.2 caps a payload at 64 KiB and a whole file fetched by HTTP at 1 MiB, and B2.3 lets an upstream keep 64 channels per neighbour. So 10,000 names (642 KB) already passes the 512 KiB phase 1 cap of the aggregate, and 100,000 names (6.5 MB) cannot be one file. The later step: split the aggregate by `SHA-256(owner)` into K shards `hams.com/hosts/<i>` (K a power of two, listed in `hams.com/hosts/index`, an owner never split, one owner file capped at 256 KiB so the rule terminates), K doubled when a shard passes 512 KiB; with the synthetic mix K = 2 at 10,000 names and K = 16 at 100,000 (largest shard about 412 KB at 100,000, checked by the reviewer). A gateway subscribes to all K shards plus the index, which stays inside the 64-channel limit up to K = 32 together with the CRL channels. Per-owner channels are small (tens of names, a few KB), but 5,000 owners with a daily head each is about 1 MB of head traffic a day at the tree root and they cannot all be subscribed through one neighbour (64 channels): gateways follow the aggregate and a few owners.

## 9. Decisions for Bruce

- D1. Format: hosts-file lines `ADDR NAME`, no aliases, canonical sorted form (section 1). Recommended: yes.
- D2. Ownership: owner = the callsign label immediately left of `.ham`; slashed callsigns use the base call; other first-level names reserved for `hams.com` and aggregate only (section 2). Is the base-call rule right for `VE7/K6BP`-type calls and for club and event calls?
- D3. Callsign change and rotation: a valid message from any unrevoked certificate of the callsign replaces the stored version; only `keyCompromise` revocation purges; needs the B2.2 amendment on `seq` per certificate (section 2, rule 4). Recommended: yes.
- D4. Names and types not in the table: B (forward the rest, one rule for all gateways) or A (`local=/ham/`, the to-do's wording, with a `www.ham` seed). Recommended: B (section 3).
- D5. dnsmasq settings on gateways that enable the table: global `no-round-robin` (costs the rotation of internet answers); leave AREDN's `localise-queries` as it is (LAN-first, hides fallbacks while the LAN host is dead) or disable it for `.ham`; SIGHUP reload at most once a minute (flushes the DNS cache, runs the lease script). And IPv6 on AREDN: if AREDN's own dnsmasq does not answer hosts-file AAAA, AREDN nodes serve the table over IPv4 only (the existing `v6_addr` path does not read the table). Recommended: yes to the first and third, keep `localise-queries`.
- D6. `local-ttl=60` on those gateways. Recommended: yes.
- D7. Nearest = Babel metric (hops, loss, RTT; not strict hop count, not nominal bit rate), banded 25 percent with a 10 percent hysteresis and class tiebreak LAN < tunnel < RF; kernel classes on non-AREDN hosts; no probing; 60 s poll. Recommended: yes; say if hop count must dominate or if nominal link speed must count.
- D8. Address filter: drop unspecified, loopback, link-local, multicast, IPv4-mapped; no restriction to the mesh `10/8` or the /40. Recommended: yes.
- D9. Client re-sorting (RFC 6724 Rule 9 reverses our IPv6 order on glibc): document only. Recommended: yes.
- D10. Aggregate `hams.com/hosts` in phase 1 capped at 512 KiB (about 8,000 names), the AREDN node table capped at the same until measured on hardware; sharding later; whole-file fetch compressed and weekly whole-file broadcast only up to 64 KiB (section 7). Recommended: yes.
- D11. Does the relay need its own DNS server for its LAN, or only dnsmasq files for the host's resolver? This note covers dnsmasq; the relay's distribution is to-do 4.

## 10. Test that a resolver gets all addresses (to write with the implementation)

`openwrt/hams-node/tests` already runs a real dnsmasq in `unshare -Urnm` (README, "real dnsmasq with `hams-node-dns render`"). New `test_hams_node_hosts.py` in that style:
1. Render a merged table with names holding 3 IPv4 and 3 IPv6 addresses and start dnsmasq with the shipped lines (`addn-hosts` directory, `no-round-robin`, `local-ttl=60`, the D4 rule). `dig A` and `dig AAAA` must each return all three, ten times in a row, always in the same order (with round-robin on, query 2 differs; this run showed it).
2. Fake route source: a stub that prints AREDN `dump-installed-routes` lines with chosen metrics. The answer order must follow them after one SIGHUP; a change inside a band changes nothing and sends no signal; a change across a band edge gives one rewrite and the new order, no restart. Include the tie class (a tunnel and an RF route at equal cost) and the `br-fast` 128 case.
3. Two sources for one owner: owner channel wins over the aggregate and a removed name stays removed.
4. Resolver dead, name in table: A and AAAA answered at once; unknown `.ham` name per D4.
5. `localise-queries`: a name with a same-subnet address and a far one, from the LAN interface: only the LAN one is returned (the recorded behaviour, D5).
6. Client order record: `getaddrinfo` in the namespace for the three-IPv6 case and the three-IPv4 case, so the Rule 9 reversal is a recorded fact.
7. On a virtual AREDN node (QEMU image, as README 2026-11-23): `filter-AAAA` with a hosts-file AAAA; `addn-hosts` and `no-round-robin` from `/tmp/dnsmasq.d`; the SIGHUP reload with DHCP leases present; the reload time with the table at the node limit.

## 11. Implementation to-dos (written to `night_shift_todo/` after the review)

1. Channel and parser: canonical form, per-line checks, ownership and merge rules of section 2, in the shared crate used by the relay and the node packages, with property tests (owner spoofing, alias lines, address junk, deletion with a stale aggregate). Propose the B2.2 `seq` amendment in #1618.
2. `www.ham`: accept owner host channels, build `hams.com/hosts` (512 KiB cap, CRL applied at rebuild), compressed HTTP fetch.
3. `hams-node-hosts` (hams_open/openwrt): persistent compressed store, merged renderer into `/var/run/hams/hosts.d` (dotfile and rename, SIGHUP through the init script), the one-time dnsmasq conf lines checked with `dnsmasq --test`, the `www.ham` seed if D4 is A; Babel reader (poll `dump-installed-routes`, table 20), the band ranker, the kernel-FIB reader for non-AREDN hosts. The ranker as a library for the relay.
4. Relay: subscribe, merge, write the same files for the host's dnsmasq (D11).
5. The tests of section 10, including the real AREDN image run, which decides D5's IPv6 question.
6. Measure the SIGHUP reload and arednlink's `hostsdir` updates at the table limit on real node hardware; set the per-node name limit by the result.
