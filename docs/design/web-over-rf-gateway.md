# Web over RF: HTTPS-to-unencrypted gateway at every LAN-to-RF edge, and integrity-only HTTPS

Status: design note, nothing implemented. Written 2026-12-04 for the hams_com to-do `night_shift_todo/high/web-over-rf-https-gateway-and-integrity-only-tls.md`. Companion to the draft ssh note (hams_shared PR #1617, `docs/design/hams-ssh-unencrypted.md`), which defers the browser path to this note.

## Requirement (Bruce, 2026-12-04)

- No encryption on the hams.com network or over RF (47 CFR 97.113(a)(4); authentication and integrity are not obscuring, as I read it, and that reading is Bruce's call).
- Browsers on the member's LAN speak ordinary HTTPS (encryption on the LAN is legal); the node turns that into an authenticated, unencrypted request on the RF leg.
- Everything works offline, against cached hams.com roots and cached CRLs. A stale CRL is still used and never locks anyone out (as decided for the ssh note). The CRL is fetched from `www.ham` over the hams.com network, never the internet; reliable broadcast of it is the separate to-do `hams-net-reliable-broadcast-crl-first`.
- The callsign is visible in every transmission (97.119).

## What already exists (read from origin/main on 2026-12-04)

The to-do was written as if the gateway were new. Most of option (a) exists in hams_open as a prototype (the README calls the proxy "not a finished proxy"; tests exist, I did not run them); this note decides what is left. The review (section 8) found the gaps marked below.

- `daemons/ham_proxy` (Rust, `openssl` crate): the ham side offers only RFC 9150 `TLS_SHA256_SHA256` / `TLS_SHA384_SHA384` and TLS 1.2 `NULL-SHA256` (`ham_proxy_null_only`, `ham_proxy_require_integrity_only`: a negotiated encrypting suite is refused). `--lan` (`src/lan.rs`) is the LAN listener for browsers: it terminates `CONNECT` with a leaf minted from the per-node, name-constrained CA (`hams-node-proxyca`, PAC/WPAD, CA install guide) and upgrades plain `http://`; upstream is integrity-only TLS only, to a `.ham` server (DANE) or through a site gateway (`--gateway`, signed whitelist) for allow-listed Internet sites. Password fields are blocked on the ham link; `/.ham/login` proves possession of a member certificate key by signing a nonce (checked offline in `src/member_local.rs` against cached certificates and the signed deprecation list, with a date grace so a dead clock locks nobody out); a session MAC (`X-Ham-Session`, `X-Ham-Ts`, `X-Ham-Nonce`, `X-Ham-Mac`, "RFC 9421 in spirit, fixed headers") authenticates later requests.
- The boundary (`ham_boundary:render_ruleset`, `boundary.nft`) already drops every encrypted port toward RF and allows only TCP 80, TCP 8443 (integrity-only TLS) and UDP 53, logging each new flow for station ID (`docs/explain/hams-node-aredn-rf-boundary.md` sections 4.2 and 6).
- The library survey is done: `hams_com/docs/runbooks/INTEGRITY_ONLY_TLS_LIBRARIES.md` (2026-11-23, with handshakes captured on the wire).
- Not built or wrong today:
  1. The user's identity does not cross RF: the proxy sends no client certificate (`ham_acceptor` requests none), strips every client `X-Ham-*` header, and the station-ID log names only the node owner. The `--lan` listener has no `/.ham/login`, no client-certificate request and no session check: those exist only on the ham-side listener.
  2. Nothing sends an identification at the end of, or every ten minutes within, a flow (explain gap E12).
  3. `.ham` servers are verified by DANE only (`dane.rs` sets `SslVerifyMode::NONE`); there is no chain check, no CRL check on any leg, and `ham_connector` uses `SslConnector::builder` plus `set_ca_file`, which as I understand the crate keeps the system roots as well.
  4. Stale CRLs are the opposite of Bruce's rule: `member_local.rs` (`crl_revoked`) uses a CRL "only while its nextUpdate is in the future", so a stale CRL is ignored and a revoked certificate passes; `hams-node-mtls` and its `sso/cgi-bin/verify` do the same, and the CRL fetch rejects an expired CRL and defaults to `https://hams.com`, not `www.ham`.
  5. `--lan` defaults a `.ham` upstream to port 443 (`parse_target`, `connect_upstream`; `http://` is rewritten from 80 to 443), and `boundary.nft` drops TCP 443 toward RF, so direct `.ham` access cannot cross RF until the upstream port is 8443 (including the TLSA name `_8443._tcp`).
  6. The proxy forwards `Cookie`, `Authorization` and POST bodies (`upstream_head`); password blocking only looks at HTML responses.
  7. The `X-Ham-*` session MAC is home-grown framing; the relay's built-in router and member gateways have no placement plan; no browser speaks integrity-only TLS.

## 1. The RF leg: recommendation is (a), TLS 1.3 integrity-only, with RFC 9421 reserved for end-to-end signing

### (a) TLS 1.3 integrity-only suites, RFC 9150

RFC 9150 (Informational, not IETF consensus; https://www.rfc-editor.org/rfc/rfc9150) defines `TLS_SHA256_SHA256` {0xC0,0xB4} and `TLS_SHA384_SHA384` {0xC0,0xB5}: the record payload is `TLSInnerPlaintext || HMAC(write_key, nonce || additional_data || TLSInnerPlaintext)`, keys and IVs are hash-length, the key schedule is RFC 8446's. Authentication is unchanged (X.509, PSK). Section 9: the handshake is not encrypted either, so server and client certificates travel in the clear, integrity-protected (this is what we want: the certificate carries the callsign); the suites "MUST NOT be enabled by default" and are marked Recommended=N; HTTP assumptions of confidentiality (bearer tokens, cookies) are invalid. Record sequence numbers in the MAC input give replay and reorder detection.

Library support, read from source on 2026-12-04 (the older survey of 2026-11-23 agrees):

| Library | RFC 9150 | Evidence | OpenWrt |
|---|---|---|---|
| OpenSSL | Yes since 3.4.0; on by default at build, `no-integrity-only-ciphers` removes it; suites are not in the default list (select by name, `@SECLEVEL=0` in practice) | `doc/man1/openssl-ciphers.pod.in` "added in OpenSSL 3.4"; `ssl/s3_lib.c` `OPENSSL_NO_INTEGRITY_ONLY_CIPHERS`; `INSTALL.md`; commit b6a5e80 (2023-12-01, +423/-137 lines, about 22 files) | `main` ships 3.5.9, so it works; the 24.10 branch ships 3.0.22, so it does not (the AREDN target is 25.12). 1.8 to 2.6 MB compressed. |
| wolfSSL | Yes, since 4.2.0 (2019 ChangeLog "TLS_SHA256_SHA256 and TLS_SHA384_SHA384 ... null ciphers"); DTLS 1.3 variant since 5.6.2; needs `--enable-nullcipher` (`HAVE_NULL_CIPHER`); not in the default list unless named (`TLS13-SHA256-SHA256`) or `eNULL` | `wolfssl/internal.h` `BUILD_TLS_SHA256_SHA256`, `src/internal.c` ("RFC 9150 integrity-only ... NOT advertised in the default cipher preference list") | `main` ships 5.9.4; the package would need the configure flag. About 0.65 MB; GPL-3.0 (commercial licence exists). |
| rustls | No: `TLS_SHA256_SHA256 => 0xc0b4` exists only in the `CipherSuite` enum so the value can be parsed | `rustls/src/crypto/enums.rs`; nothing implements it | A Rust program needs the `openssl` crate or wolfSSL. The relay uses rustls (ring), so its router must link OpenSSL (the manifest already has an optional `openssl` feature). |
| mbedTLS | No: `ssl_ciphersuites.c` lists five TLS 1.3 suites, all AEAD; TLS 1.2 NULL suites only behind `MBEDTLS_SSL_NULL_CIPHERSUITES` | `library/ssl_ciphersuites.c` | main ships 3.6.8 |
| BoringSSL, NSS | No (`tls1.h` has three `TLS1_3_CK_*`; `sslproto.h` and `ssl3con.c` have no 0xC0B4 or SHA256_SHA256) | read from the Chromium and Firefox trees | n/a |
| GnuTLS, Go, LibreSSL | No (survey) | | |

So the proxy stays on OpenSSL; wolfSSL is the flash fallback, which would need a wolfSSL port of `ham_proxy` that does not exist.

**Drop the TLS 1.2 `NULL-SHA256` fallback.** It uses RSA key exchange: the ClientKeyExchange carries an RSA-encrypted premaster secret, so an encrypted value is on the air and the record MAC keys depend on it staying secret. RFC 9150 section 4 says its suites "MUST NOT be used with authentication and key exchange methods that rely on confidentiality" for the same reason. That is the only encryption in the design and Bruce should decide it (decision 3). If a TLS 1.2 fallback is wanted, the candidate is an ECDHE NULL suite (`ECDHE-ECDSA-NULL-SHA`, HMAC-SHA1 record MAC; ECDHE sends public values only); I have not tested that OpenSSL 3.5 offers it at `@SECLEVEL=0`.

Why (a) over (b) and (c):
- It is already built and tested, and the far end can be any ordinary HTTP server behind a node-side reverse proxy: nothing on the server changes.
- It authenticates the connection (X.509 chain to the cached hams.com roots, offline) and every record, with the replay and reorder protection of the record layer. (b) protects only the components it covers, has no server authentication unless responses are signed too, and needs its own nonce store against replay.
- (c) puts a general shell-protocol tunnel under a web request: more code, the ssh note's patches as a hard dependency, no browser path.

### (b) HTTP Message Signatures, RFC 9421

RFC 9421 (https://www.rfc-editor.org/rfc/rfc9421) signs chosen components of a request or response: derived components (`@method`, `@target-uri`, `@authority`, `@path`, `@query`, `@status`), header fields, and the `@signature-params` line carrying `created`, `expires`, `nonce`, `alg`, `keyid`, `tag`. The signature goes in `Signature` / `Signature-Input`; a response can bind to its request with the `;req` parameter; a verifier can ask for a fresh signature with `Accept-Signature` and a nonce. Registered algorithms include `ecdsa-p256-sha256`, `ecdsa-p384-sha384`, `ed25519`, `hmac-sha256` (section 3.3), so a member P-256 key signs natively. Limits that matter here:
- It does not cover the body by itself; it needs `Content-Digest` (RFC 9530) in the covered set (section 7.2.8).
- It has no certificate binding: `keyid` is an opaque string. The X.509 chain has to be sent in a header or cached by serial, and verified separately against the roots.
- Replay protection is the application's: `created`/`expires` windows and a `nonce` store (section 7.2.2). Section 7.1.2 says it does not replace TLS and is no confidentiality; here that is the point, not a flaw.
- Anything not covered can be changed in flight (section 7.2.1), so a gateway that rewrites headers invalidates it.

Use of (b): not as the RF transport but as the end-to-end layer inside the TLS (section 2, option B), replacing the proxy's fixed `X-Ham-Mac` headers with the standard so ordinary libraries verify it.

## 2. Whose identity crosses RF (decision for Bruce)

The node holds its own key. The user's browser does not hold a TLS client key the node can see (see "Key facts" below), so the two real options are:

**A. The node asserts the user (recommended first).** The RF leg is mutual integrity-only TLS: the node is TLS client with its relay certificate, so the far side learns and verifies the node's callsign from the handshake (clear, signed). The node adds the user's callsign (the existing `X-Ham-Callsign` name, so no second header) and the far side accepts it only because the node is authenticated and the header sits under the record MAC. Work this needs: `ham_acceptor` must request a client certificate; the gateway must stop stripping the header from authenticated nodes (it still strips it from every client); the relay CA must issue node certificates with `clientAuth` (the ssh note says relay certificates carry `serverAuth`; I did not check what certificate a hams-node holds, so the first to-do verifies it).

The LAN-side binding is not built and is the hard part. The browser sends nothing per request that identifies the member, so the node needs one of:
1. LAN client certificate: the listener asks for one in LAN TLS (the exported "Advanced" certificate from `ham_member_certs`, checked against the cached roots and the CRL). Works for `CONNECT` (TLS terminated by the node) but not for plain `http://`, which has no TLS on the LAN leg; the node would have to refuse plain `http://` or treat it as "household user". The default browser key is not in the certificate store (section 7), so this needs the member to export and install a certificate once.
2. Proxy authentication per LAN client: the node issues a short-lived LAN token after a `/.ham/login`-style possession proof served on the node's LAN HTTPS origin (secure context, WebCrypto available) and the browser presents it as proxy credentials or a node cookie. The key enrolment problem of section 7 applies (the key has to exist for the node's origin), and a login page has to be reachable before any proxied site loads.
3. No per-user binding: the node asserts only its own callsign and the owner (control operator) as the user. Simplest; correct for the common case of a household or club station where the node licensee is accountable for the traffic anyway.

How the member certificate reaches the node offline: `member_local.rs` uses certificates cached by an earlier online login (`FallbackVerifier` asks hams.com first over encrypting TLS, which is fine on the internet side but not on the RF/hams.com network). Offline, the possession proof must carry the member's chain, which the node verifies against the cached roots and CRL, so a first login needs no hams.com contact.

Costs of A: trust in the node (a node can claim any callsign, so the far side accepts an asserted callsign only from a node whose own call is the same or is on an allowed-nodes list; that list has no defined source yet: it should be a signed list refreshed from `www.ham` like the CRL and kept when stale); no end-to-end proof for a third party; with binding 3 no user identity at all, only the node's.

**B. The user signs each request (RFC 9421, end to end).** An extension in the browser signs `@method`, `@target-uri`, `@authority`, `content-digest`, `created`, `nonce`, `keyid`, `tag="ham-web"` with the member's P-256 key, with the member's certificate chain attached once; the far side verifies the chain against the roots and CRL, recomputes the body digest, checks the signature, and answers with a response signed by the server's certificate key bound by `;req`. True end-to-end, evidence a third party can check, and the node cannot lie about the user. Costs: the node cannot forward "unchanged", because `upstream_head` rewrites the request line, `Host`, `Accept-Encoding` and `Connection`, so the signed components must be ones the node leaves alone (or the node must be changed to preserve them); response signing conflicts with the HTML banner injection (`Content-Digest` breaks), so signed responses would skip the banner; and it needs code in the browser: a far site's page does not sign, so a `WebExtension` is the only general way; Firefox's blocking `webRequest.onBeforeSendHeaders` can add headers but as far as I know Chrome's Manifest V3 cannot compute a per-request header (declarative rules only), and a signature over the body needs the body read first. The member's current device key lives in IndexedDB of the `www.hams.com` origin, so another origin or an extension cannot use it (per-origin storage); B needs a key enrolled in the extension (its own certificate, which needs one online enrolment with hams.com before it works offline; a new member cannot start offline). It does nothing for plain sites that expect no signature, so every request would also need A as fallback. A page on `http://localhost` is a secure context, so the relay (which runs on the member's machine) could host such a page; a node on the LAN cannot.

Recommendation: build A now (it completes what `ham_proxy --lan` started and serves every browser); keep the session MAC for the `/.ham/login` flow but move it to RFC 9421 field names when B is built (no compatibility needed, nothing is deployed); do B only if Bruce wants third-party-verifiable authorship. Both can coexist: A's assertion header is simply absent when a valid B signature is present.

### Secrets in the clear (new section from review; decision 7)

RFC 9150 section 9 says data requiring confidentiality MUST NOT be sent with these suites and that HTTP's confidentiality assumptions are void (bearer tokens are named). Today the proxy forwards `Cookie`, `Authorization` and POST bodies, and the browser shows a padlock (it sees the LAN leg). Proposal: on the RF leg the node refuses requests carrying `Authorization`, refuses `Set-Cookie`/`Cookie` with a session meaning unless the site is a `.ham` or allow-listed site that has declared itself integrity-only (the signed whitelist gets a flag), blocks `application/x-www-form-urlencoded` POSTs to a page that had a password field, and serves its own "signed, not encrypted" interstitial page once per site (the injected banner is HTML-only and cannot cover non-HTML). Exceptions are Bruce's to name (a logger site's own session cookie, for instance, is not a secret in the same sense as a password but still lets anyone on the air act as the member).

## 3. Station identification

- Handshake: the node's certificate is in the clear in every RF connection and carries the callsign (CN and the callsign extension). The far gateway's certificate does the same for its side. A `.ham` server reached by DANE alone presents a certificate that need not carry a callsign; the to-do for server verification requires one for any server that transmits on RF.
- Disable TLS session resumption and tickets on the RF leg: a resumed handshake sends no certificate, so it would carry no callsign.
- Every request and response head on the RF leg carries `X-Ham-Station: CALL`, set by the transmitting gateway (the node's configured call, or the club call, as decided for the ssh note) and stripped from anything a LAN client sends. The user's callsign is the existing `X-Ham-Callsign`.
- A header precedes the body, so it is the start of a message, not the end of the communication, and a gateway streaming a body does not know which message is last. The note's rule, therefore: (1) every RF-leg connection lives at most 9 minutes and is then closed (a long body is cut and the client resumes with `Range` where the server supports it; for dynamic responses and uploads that fail on `Range`, the transfer is refused as too long for the air); (2) an idle connection closes after 5 minutes (today's default is about 60 seconds with one request per connection, so this changes only what a keep-alive may do); (3) before closing, the gateway sends a closing identification: an HTTP/1.1 trailer or, on a response with a known length, the next request's header; the simplest correct form is to close each connection with a final empty exchange that carries `X-Ham-Station`. Which of these Bruce wants is decision 5; the mechanism is small and I have not designed the trailer case in detail.
- AREDN relay stations that carry the packets transmit for themselves and identify under their own rules; this note covers only the endpoints that originate or terminate the TLS.
- Nothing here changes explain gap E12: today the node only logs flows. Whether a callsign in HTTP headers is a code 97.119(b) accepts (the specified-digital-code wording of 97.119(b)(3)) and whether the protocol must be published (97.309) is the ssh note's open question and Bruce's call. I cited it loosely in an earlier draft; Bruce decides.

## 4. Browsers and the integrity-only suites

Build flags (to-do item 4): neither NSS nor BoringSSL has a build flag or option for these suites; the code does not exist, unlike OpenSSL's `no-integrity-only-ciphers` and wolfSSL's `--enable-nullcipher`.

Does any browser speak them? None found. Chromium's BoringSSL and Firefox's NSS have no 0xC0B4/0xC0B5 (sources above); Mozilla Bugzilla has no bug mentioning `TLS_SHA256_SHA256` or RFC 9150 (REST query, 2026-12-04); Chromium's tracker needs a login and was not searched. I know of no fork or flag.

A WebExtension cannot enable them. The extension APIs do not expose suite selection: Firefox's `privacy.network` has `networkPredictionEnabled`, `peerConnectionEnabled`, `webRTCIPHandlingPolicy`, `httpsOnlyMode`, `globalPrivacyControl` and no TLS property; `webRequest.getSecurityInfo` only reads the negotiated suite. Firefox's `security.ssl3.*` prefs switch suites that NSS already has, not new ones; I did not find a Chromium switch that adds a suite.

Patch sketch (my estimate, low confidence, unmeasured; the yardstick is OpenSSL commit b6a5e80: 560 lines changed in about 22 files, about 426 changed lines in `ssl/` plus tests and docs; the 32- and 48-byte IVs of these suites may also collide with 12-byte nonce assumptions in either stack, which would add work):
- NSS (Firefox): entries in the `cipher_suites` table in `ssl3con.c` (the TLS 1.3 rows like `{ TLS_AES_128_GCM_SHA256, cipher_aes_128_gcm, ssl_mac_aead, kea_tls13_any, ssl_hash_sha256 }`), a null bulk cipher with HMAC as the record "AEAD" in `tls13con.c`/`ssl3con.c`'s record protect and unprotect, key and IV lengths equal to the hash length, a policy and pref entry (RFC 9150 says they must not be on by default), tests. Roughly 400 to 700 lines, if NSS's record layer is as separable as OpenSSL's.
- BoringSSL (Chromium): a new `SSL_CIPHER` row, an HMAC record AEAD, key-schedule lengths, plus Chromium's `net/` name tables and cipher allow-lists. Size not estimated (not read closely enough); a Chromium rebuild takes hours and the patch needs a rebase on each release (Chrome's release cadence is a few weeks).
- The larger work is outside the TLS stack: the security UI must show the origin as "signed, not encrypted" and never as a secure lock; the browser must treat such an origin as its own class, not send `Secure` cookies, saved passwords or credentials to it, and refuse mixed content from it (RFC 9150 section 9: HTTP's confidentiality assumptions are void); the member's trust store needs the cached hams.com roots. A fork has to follow every upstream security release.
- What it buys: the browser talks directly to the far server (true end-to-end, the user's TLS client certificate would reach it, and no node CA is installed in the browser). What it costs: a fork nobody else maintains, and nothing for phones or locked-down machines.

Recommendation: do not patch a browser now. The proxy path covers every browser today; a patched Firefox can wait until after A is shipped, and is then a separate project with its own note.

## 5. Offline verification

- Roots: Root A, Root B and the operating CAs are pinned in the package (hams-node, relay) as for `ham_member_certs`. The verifier must use only these: build the client with an empty store plus the pinned roots (not `SslConnector::builder`'s system roots). A `.ham` server is checked by chain to these roots (validity, `serverAuth`) and by name: the certificate's callsign or `.ham` name must match what the client asked for (SAN), because a chain alone would let any relay-certificate holder impersonate any other `.ham` server. DANE stays as the path for servers that run their own certificates, and needs a validating resolver, which a partition does not provide, so DANE alone is not enough for the offline rule.
- CRL: the rule is Bruce's: a stale CRL is used, never a lock-out. Today's code does the opposite (section "What already exists", item 4), so three places change: `member_local.rs`, `hams-node-mtls` with its `sso/cgi-bin/verify`, and the CRL fetch, which must accept a CRL past its `nextUpdate` as the last known list and fetch from `www.ham` (hams.com Net, integrity-only transport; the CRL is signed, so its transport needs no secrecy) rather than `https://hams.com`. A newly fetched CRL replaces the held one only if its signature verifies and its `crlNumber` (else `thisUpdate`) is not older. Both the identity and the relay CRLs.
- OpenSSL recipe, to be tested case by case: set `X509_V_FLAG_CRL_CHECK_ALL` (`CRL_CHECK` alone covers only the leaf; intermediates need `_ALL`); keep the held CRLs in the `X509_STORE` and pick the newest in application code before verification (a verify callback cannot decide "newest"); in the verify callback pass `X509_V_ERR_CRL_HAS_EXPIRED` and `X509_V_ERR_CRL_NOT_YET_VALID` when the CRL signature verifies; pass `X509_V_ERR_UNABLE_TO_GET_CRL` when no CRL was ever held (as in the ssh note). Certificate dates are a separate question: with a dead clock `CERT_HAS_EXPIRED` and `CERT_NOT_YET_VALID` fail the handshake. `member_local.rs` gives a 30-day grace either side, which still locks out beyond 30 days, so "a dead clock locks nobody out" is an overclaim even there. Decision 4 asks Bruce for the expiry rule (no date check against the node's own clock, or a floor from the newest `thisUpdate` seen plus the build date); the floor is not in `member_local.rs` today. Each case gets a test: stale CRL listing the certificate (refused), stale CRL not listing it (accepted), no CRL, revoked, expired certificate with a stale clock.
- Nothing contacts hams.com at connection time. The LAN-side CA and leaf certificates are made on the node. The signed site whitelist expiring offline reduces access to Internet sites through the gateway (they are refused, `.ham` stays allowed), which matches the proxy's existing rule; a gateway with no whitelist is not an offline concern for `.ham`.

## 6. Placement and configuration footprint

| Edge | What runs | Footprint |
|---|---|---|
| hams-node (OpenWrt, AREDN) | `ham_proxy --lan` as the browser listener, plus the RF-facing client | one Rust binary plus `libopenssl3` (1.8 to 2.6 MB compressed, by architecture; a wolfSSL build at about 0.65 MB needs a port that does not exist), the `openssl-util` package (`member_local.rs` shells out to `openssl`, `hams-node-proxyca` depends on it), nginx for the mTLS gate where it is used, the per-node CA, PAC file, whitelist, node certificate and key, cached roots and CRLs; uci: LAN bind address, `ham_tls_port` 8443 (already in `boundary.nft`), upstream gateway, callsign, list of LAN users allowed to assert |
| Relay's built-in router (desktop) | the same LAN listener as a library, using `hams_net_core` for the policy | link OpenSSL (the relay otherwise uses rustls, which cannot do RFC 9150); the relay's own certificate; the browser listener must bind loopback or the LAN only, never RF; the relay stays under the release hold |
| Member and club gateways (far side) | `ham_proxy --gateway` for allow-listed Internet sites, and a node-side reverse proxy for `.ham` servers | routable /48; signed whitelist; a certificate with the callsign; accepts `X-Ham-User` only from a node certificate allowed for it |

Known proxy limits that matter on any edge: one request per connection (no keep-alive reuse), no WebSocket or HTTP/2 through `CONNECT`, bodies capped at 1 MiB; web apps that need them do not work over RF until the proxy grows them (separate to-do if wanted).

On every edge, the browser leg is ordinary TLS on the LAN and must never be carried over RF; the boundary's ban on encrypted ports toward RF is the safety net, and `require_integrity_only` the check inside the proxy.

## 7. Key facts that shaped this note

- WebCrypto (`crypto.subtle`) exists only in secure contexts (MDN, Crypto.subtle: https://developer.mozilla.org/en-US/docs/Web/API/Crypto/subtle). A page served as plain `http://` over RF is not one, so the ssh note's sketch (node serves plain HTTP, page JS signs with WebCrypto) cannot work as written; the signing page must be loaded from the node's LAN HTTPS origin (or be an extension). PR #1617 should be corrected.
- `http://localhost` is also a secure context, which matters for the relay (it runs on the member's machine) but not for a node on the LAN.
- The member's device key is a non-extractable WebCrypto key in the IndexedDB of `www.hams.com` (`ham_member_certs/static/src/js/device_keys.js`). A browser TLS stack cannot use it as a client certificate (it is not in the OS or browser certificate store), and another origin cannot reach it. So LAN-side "verified by the browser's client certificate" works only for a certificate the member exported and installed; otherwise the in-page possession proof is the path.
- Integrity-only TLS leaves the certificate and the callsign in the clear on purpose.

## 8. Review

A separate agent reviewed the first draft against the sources on 2026-12-04. Folded in: the stale-CRL rule is the reverse of current code (section 5); `.ham` over `--lan` uses port 443 which the boundary drops; option A's LAN-side binding is unbuilt and the "works with every unmodified browser" claim was too strong; secrets cross RF behind a padlock (new section); the TLS 1.2 `NULL-SHA256` fallback sends an RSA-encrypted premaster secret; the station-ID rule lacked an end-of-communication ID and resumption handling; the OpenSSL CRL recipe was incomplete; B's "forward unchanged" was wrong; to-do coverage and several numbers were corrected. Not checked by the reviewer: Chrome's release cadence, MDN and WebExtension API pages, and Bugzilla (I checked the last three myself); nothing in this note was run.

## Decisions for Bruce

1. Identity across RF: A (node asserts the LAN user; recommended, builds on the proxy) with which LAN binding (client certificate, a node-issued LAN token, or no per-user binding), or B (user signs, RFC 9421, extension needed), or A now and B later.
2. Build a patched browser? Recommendation: no, not now; the proxy covers all browsers.
3. Drop the TLS 1.2 `NULL-SHA256` fallback (recommended: it puts an RSA-encrypted premaster secret on the air), keep it, or replace it with an ECDHE NULL suite after a test.
4. The expiry rule when the node's clock cannot be trusted (no check against the local clock, or a floor from the newest `thisUpdate` seen and the build date, as proposed), and confirm the stale-CRL rule reaches the three code paths listed in section 5.
5. Station identification: the 9- and 5-minute connection caps, the `X-Ham-Station` header and a closing exchange; the 97.119(b) reading (shared with the ssh note).
6. Server identity offline: chain to the cached roots plus name binding first, DANE as the second path (recommended), or DANE only as built.
7. Secrets on the RF leg: refuse `Authorization` and unmarked cookies and password posts (recommended), and which exceptions.
8. Rename the proxy's `X-Ham-*` MAC to RFC 9421 now or only when B is built (recommended: when B is built).

## Implementation to-dos (to be written once this note is accepted; each its own PR)

1. Stale-CRL rule in all three verifiers (`member_local.rs`, `hams-node-mtls` and its verify script, the CRL fetch) and the CRL fetch from `www.ham` with a monotonic replace rule; tests for each case in section 5.
2. `.ham` upstream on port 8443 in `--lan` (and TLSA `_8443._tcp`), with a test through the rendered ruleset.
3. Drop or replace the TLS 1.2 `NULL-SHA256` fallback, per decision 3.
4. Node certificate as TLS client on the RF leg: check what a hams-node holds, issue `clientAuth` from the relay CA, request it in `ham_acceptor`, verify against cached roots and CRL, and the allowed-nodes signed list (source, refresh, stale rule).
5. Server verification by chain to the pinned roots only (empty store plus pinned roots) with name binding, next to DANE; callsign in the certificate of any RF-transmitting server.
6. The LAN-side user binding chosen in decision 1, with `http://` handled explicitly.
7. Station identification: `X-Ham-Station`, no resumption on the RF leg, connection caps, closing exchange; tests.
8. Secrets policy (decision 7): header and cookie refusals, interstitial, whitelist flag.
9. Relay built-in router: link OpenSSL, same listener, loopback or LAN bind only.
10. Only if chosen: wolfSSL port of the proxy (low-flash nodes); RFC 9421 extension with `Content-Digest`, response signatures with `;req` and per-extension key enrolment.
11. Correct the browser sketch in the ssh note (PR #1617): plain-HTTP page and WebCrypto, and the stale-CRL wording if it relied on `member_local.rs`.

## Sources

- RFC 9150, TLS 1.3 Authentication and Integrity-Only Cipher Suites: https://www.rfc-editor.org/rfc/rfc9150
- RFC 9421, HTTP Message Signatures; RFC 9530, Digest Fields: https://www.rfc-editor.org/rfc/rfc9421, https://www.rfc-editor.org/rfc/rfc9530
- OpenSSL: `doc/man1/openssl-ciphers.pod.in`, `INSTALL.md`, `ssl/s3_lib.c`, `CHANGES.md`, commit b6a5e801679663c13875cf6e18f475f8700d72a9 (https://github.com/openssl/openssl)
- wolfSSL: `wolfssl/internal.h`, `src/internal.c`, `ChangeLog.md` (https://github.com/wolfSSL/wolfssl); rustls `rustls/src/crypto/enums.rs`; Mbed-TLS `library/ssl_ciphersuites.c`; BoringSSL `include/openssl/tls1.h`; Firefox `security/nss/lib/ssl/{sslproto.h,ssl3con.c,tls13con.c}`
- OpenWrt package versions: `package/libs/{openssl,wolfssl,mbedtls}/Makefile` on `main` and `openwrt-24.10`
- MDN: `Crypto.subtle` (secure context), WebExtensions `privacy.network`
- In-repo: `hams_com/docs/runbooks/INTEGRITY_ONLY_TLS_LIBRARIES.md`, `hams_open/daemons/ham_proxy/` (README, `docs/stories/ham_proxy.md`, `src/lan.rs`, `src/member_local.rs`), `hams_com/docs/explain/hams-node-aredn-rf-boundary.md`, `hams_com/docs/proposals/IPV6_MEMBER_NETWORK.md` ("The ham-legal SSL proxy")
