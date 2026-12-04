# Web over RF: HTTPS-to-unencrypted gateway at every LAN-to-RF edge, and integrity-only HTTPS

Status: design note, nothing implemented. Written 2026-12-04 for the hams_com to-do `night_shift_todo/high/web-over-rf-https-gateway-and-integrity-only-tls.md`. Companion to the draft ssh note (hams_shared PR #1617, `docs/design/hams-ssh-unencrypted.md`), which defers the browser path to this note.

## Requirement (Bruce, 2026-12-04)

- No encryption on the hams.com network or over RF (47 CFR 97.113(a)(4); authentication and integrity are not obscuring, as I read it, and that reading is Bruce's call).
- Browsers on the member's LAN speak ordinary HTTPS (encryption on the LAN is legal); the node turns that into an authenticated, unencrypted request on the RF leg.
- Everything works offline, against cached hams.com roots and cached CRLs. A stale CRL is still used and never locks anyone out (as decided for the ssh note). The CRL is fetched from `www.ham` over the hams.com network, never the internet; reliable broadcast of it is the separate to-do `hams-net-reliable-broadcast-crl-first`.
- The callsign is visible in every transmission (97.119).

## What already exists (read from origin/main on 2026-12-04)

The to-do was written as if the gateway were new. Most of option (a) exists in hams_open as a prototype (the README calls the proxy "not a finished proxy"; tests exist, I did not run them); this note decides what is left. The review (section 8) found the gaps marked below.

- `daemons/ham_proxy` (Rust, `openssl` crate): the ham side offers only RFC 9150 `TLS_SHA256_SHA256` / `TLS_SHA384_SHA384` and, today, TLS 1.2 `NULL-SHA256` (`ham_proxy_null_only`, `ham_proxy_require_integrity_only`: a negotiated encrypting suite is refused). `--lan` (`src/lan.rs`) is the LAN listener for browsers: it terminates `CONNECT` with a leaf minted from the per-node, name-constrained CA (`hams-node-proxyca`, PAC/WPAD, CA install guide) and upgrades plain `http://`; upstream is integrity-only TLS only, to a `.ham` server (DANE) or through a site gateway (`--gateway`, signed whitelist) for allow-listed Internet sites. Password fields are blocked on the ham link; `/.ham/login` proves possession of a member certificate key by signing a nonce (checked offline in `src/member_local.rs` against cached certificates and the signed deprecation list, with a date grace so a dead clock locks nobody out); a session MAC (`X-Ham-Session`, `X-Ham-Ts`, `X-Ham-Nonce`, `X-Ham-Mac`, "RFC 9421 in spirit, fixed headers") authenticates later requests.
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

## 1. The RF leg: recommendation is (a), TLS 1.3 integrity-only with mutual certificates; RFC 9421 only where TLS does not reach end to end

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

**TLS 1.2 `NULL-SHA256` is dropped (Bruce's decision).** It used RSA key exchange: the ClientKeyExchange carries an RSA-encrypted premaster secret, so an encrypted value was on the air, and RFC 9150 section 4 forbids such key exchange for its own suites. The RF leg is TLS 1.3 only; `ham_proxy` has to remove the suite (to-do 3). Whether a TLS 1.2 ECDHE NULL suite is wanted later is not decided and not planned.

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

Use of (b): not as the RF transport and not per request; only where TLS does not reach end to end or evidence is needed (section 2.5). The proxy's fixed `X-Ham-Mac` session headers are replaced by the certificate-bound session of section 2.4.

## 2. Architecture, identity and sessions

Decided by Bruce (2026-12-04), in order: the browser signs, no node vouching; then "an authenticated but not encrypted HTTPS" that the extension uses; then the helper goes into the **LAN-to-RF gateway** (our relays and gateways) so phones and similar devices run no executable, with the per-machine helper kept as an option. The note follows the last instruction: gateway primary, helper optional, patched browser long term. An extension cannot run its own TLS for page loads (the browser's network stack does TLS and has no suite switch), so any design must put the integrity-only TLS client outside the browser.

### 2.1 Primary: the gateway terminates LAN HTTPS and speaks RFC 9150 on the RF leg

```
browser/phone --(normal HTTPS, LAN only)--> gateway --(integrity-only TLS 1.3, mutual certificates)--> far server
```

- **LAN leg.** Ordinary HTTPS to the gateway; encrypted, legal because it never leaves the LAN (the boundary and `require_integrity_only` keep it off RF). Pages are secure contexts, so WebCrypto, `Secure` cookies and service workers work; each site keeps its own `https://name.ham` origin (same-origin preserved).
- **How names reach the gateway.** (1) For `.ham` names the gateway's DNS answers with the gateway's own LAN address (the AREDN gateway already does this, `ham_proxy` README), the browser connects to port 443 and the gateway reads the name from SNI: no proxy setting on the phone at all, only the CA below. (2) For allow-listed Internet sites and anything else on the whitelist: forward-proxy by PAC/WPAD, DHCP option 252, or a manual proxy; `hams-node-proxyca` already serves the PAC file. Phones mostly do not honour option 252; they take a PAC URL in the Wi-Fi settings.
- **Local CA.** A per-gateway CA, name-constrained to `.ham` and the whitelist (as `hams-node-proxyca` makes it), installed once on each device; the key never leaves the gateway. How phone systems treat a user-installed CA (from my knowledge, not checked in this session): Android needs a screen lock to install it, shows a "network may be monitored" notice, and Chrome trusts user CAs while apps targeting Android 7 and later do not unless they opt in (Firefox for Android needs a setting); iOS needs the profile installed and then "full trust" switched on in the certificate trust settings, and Safari then honours it. Name-constraint enforcement differs by system and has to be tested per OS. This is the one per-device step, and an install guide per system is a to-do.
- **Alternative: a real certificate for the names the gateway serves.** No public CA issues for `.ham`. It works only for names under a public domain the gateway really serves, and a wildcard private key on every gateway would be a key-distribution hole, so this is limited to the gateway's own names and is not a general design.
- **LAN user identity.** Either the browser's native TLS client certificate (every browser and phone supports it without an extension, once the member has exported the certificate from `ham_member_certs` and installed it; the default device key is a non-extractable WebCrypto key in IndexedDB that no TLS stack can use), or a gateway login (a gateway-local account, LAN only, so a password on the encrypted LAN leg never reaches RF). The gateway verifies a client certificate offline against the cached roots and CRL (stale CRL used).
- **RF leg.** Integrity-only TLS 1.3 (RFC 9150) with mutual certificates; everything after the handshake is MACed, nothing is encrypted, both certificates are in the clear. TLS 1.2 `NULL-SHA256` is dropped (section 1).

### 2.2 Whose certificate the RF leg presents (decision for Bruce)

- **The gateway's owner: end to end.** The relay already holds the owner's identity key, so it presents the owner's own member certificate on the RF leg; the far server authenticates the owner directly and no one vouches. (For hams-node I did not check which keys the router holds: today it holds a node certificate from the relay CA, and the owner's member key would have to be enrolled on the router first.)
- **Other LAN users (a club station, a household): vouching.** The gateway can present only its own station certificate. It adds a signed assertion of the LAN user's callsign (the user it verified in section 2.1) and the far server accepts it because the station is authenticated. That is node-vouching, which Bruce earlier rejected in favour of browser-only signing, so it is his decision: under Part 97 the station licensee or control operator is responsible for the traffic anyway, and without this mode a non-owner on a shared gateway has no identity on RF, only the station's. The assertion is an RFC 9421 signature by the gateway key over the user's callsign, the request target, `Content-Digest` and `created`, so a third party can check it later (section 2.5), not just an `X-Ham-Callsign` header. Anything vouched is marked as such on the far side's log and pages.
- The per-machine helper (section 2.3) gives any member true end-to-end identity without vouching; the gateway-only path gives it to the owner only.

### 2.3 Option: a per-machine helper (end to end for any member)

For a member who can run an executable, the same code runs on the member's machine with the member's own key, so the key never leaves the member. Form: the relay itself where the member runs one, or a native-messaging host installed with the browser extension. The extension (Firefox `browser.proxy.onRequest`, Chrome `chrome.proxy`) sends the hams.com-network names to the helper as a forward proxy; the browser sees normal HTTPS on loopback from a per-machine local CA (loopback encryption is legal; secure contexts as above). The extension is thin: proxy configuration, certificate enrolment (the helper makes the key and CSR locally; the extension carries the CSR to the existing enrolment endpoint over the member's signed-in session) and the "signed, not encrypted" indicator. A native-messaging host is launched by the browser per session, so a long-lived proxy is a separate service the stub controls. Needs OpenSSL 3.4 or newer, or wolfSSL with null ciphers, linked into the helper (section 6).

### 2.4 Sessions: certificate-bound cookies (a future "Ham-clean cookies" HAM- RFC)

A certificate identifies the user, not a session; and a cookie is a bearer secret that is readable on the air. The scheme: the server binds each session to the certificate presented on the RF TLS connection (its SHA-256 thumbprint; the same idea as RFC 8705 `cnf` with `x5t#S256`, certificate-bound tokens, https://www.rfc-editor.org/rfc/rfc8705) and rejects the cookie on any connection presenting a different certificate. A listener can read the cookie but cannot use it, because a handshake needs the certificate's private key. No password ever crosses RF; the certificate handshake is the login. Details:
- The cookie value is a random handle with no secret meaning; the server table maps handle -> (certificate thumbprint, callsign, expiry). Lifetime follows the existing 8 hours; logout, expiry or revocation (CRL re-check at refresh, stale CRL used) deletes the binding.
- **Vouched sessions (section 2.2):** the binding is (station certificate thumbprint, asserted user callsign); a cookie arriving with a different asserted user, or no assertion, is rejected, so one LAN user cannot use another's cookie on a shared gateway.
- Disable TLS session resumption and tickets on the RF leg, so every connection presents its certificate (also needed for station ID, section 3).
- The gateway must pass `Set-Cookie`/`Cookie` through only for sites that declared the binding (response header `Ham-Session-Binding: client-cert`, recorded in the signed whitelist for Internet sites); everything else follows section 2.6.
- Compared with DPoP (RFC 9449, https://www.rfc-editor.org/rfc/rfc9449): DPoP binds a token to a client-held key with a per-request signed JWT proof (`htm`, `htu`, `iat`, `jti`, `ath`, server `nonce`) and `cnf.jkt`. We reuse the confirmation-by-thumbprint idea (RFC 8705's `x5t#S256` rather than DPoP's JWK thumbprint, because the key is already in an X.509 certificate presented in TLS) and the server-nonce and `jti`/`iat` replay discipline only where a per-request signature is used (section 2.5). Per-request proofs are not needed on the TLS leg, because the MAC and the connection's certificate already bind every request.

### 2.5 Where RFC 9421 stays

TLS integrity authenticates a connection, hop by hop. RFC 9421 (section 1) is kept only where TLS does not reach end to end or where a third party must be able to check:
1. **Vouching** (section 2.2): the gateway's signed assertion of the LAN user.
2. **Evidence:** TLS MACs use a shared key, so they prove nothing to a third party. For acts that need evidence (a log upload, a net check-in, a signed form), the member's helper or the gateway signs the request body and target with RFC 9421 and `Content-Digest`, and the server stores the signature.
3. **A reverse proxy that ends the TLS before the application** (the far node's nginx or `ham_proxy` in front of Odoo): the verified certificate is forwarded as a signed header set, or the 9421 signature is passed to the application to check.
4. **The site gateway to an Internet site:** the Internet site speaks ordinary TLS and knows nothing of our certificates; the site gateway verifies the member's certificate on the RF leg and asserts the callsign to the site as `X-Ham-Callsign` (the existing header), which is vouching by the gateway.
5. **Response caching or relaying** by an intermediate: a signed response (server key, `;req`) survives it; TLS does not.

### 2.6 Legacy cookies and `Authorization` on the RF leg

RFC 9150 section 9: data requiring confidentiality MUST NOT be sent. The gateway therefore, on the RF leg:
- strips and refuses any request carrying `Authorization`, or a `Cookie` for a site that has not declared certificate binding (section 2.4); likewise any response `Set-Cookie` from such a site and `WWW-Authenticate` credential challenges;
- refuses a form POST to a page that had a password field;
- answers each refusal with its own explanation page ("signed, not encrypted: this site wants a password or cookie that must not cross the air; sign in with your member certificate") instead of a bare error.

### 2.7 Fallback without a client certificate: anonymous browsing

A member with no certificate installed, or a guest on the LAN, gets the gateway as in section 2.1 but without user identity: the RF leg carries the station certificate only, the far side sees "anonymous via station CALL", and sites that need a member identity refuse. The existing `ham_proxy --lan` mode with no vouching is exactly this. Whether to offer it at all, or to require a certificate (or vouching) for every LAN user, is a decision for Bruce.

### 2.8 Long term: a patched browser

A browser that speaks RFC 9150 natively removes the gateway and the helper for identity: it presents the member's certificate directly (section 4). It is the long-term option, not part of the first build.

## 3. Station identification

- Handshake: the client certificate (the owner's, or the gateway's station certificate, or the helper member's) is in the clear in every RF connection and carries the callsign (CN and the callsign extension). The far gateway's certificate does the same for its side. A `.ham` server reached by DANE alone presents a certificate that need not carry a callsign; the to-do for server verification requires one for any server that transmits on RF.
- Disable TLS session resumption and tickets on the RF leg: a resumed handshake sends no certificate, so it would carry no callsign.
- Every request and response head on the RF leg carries `X-Ham-Station: CALL`, set by the transmitting endpoint (the gateway's configured call, or the club call, as decided for the ssh note; with the per-machine helper, the member's own call) and stripped from anything a LAN client sends. The user's callsign is the existing `X-Ham-Callsign`.
- A header precedes the body, so it is the start of a message, not the end of the communication, and a gateway streaming a body does not know which message is last. The note's rule, therefore: (1) every RF-leg connection lives at most 9 minutes and is then closed (a long body is cut and the client resumes with `Range` where the server supports it; for dynamic responses and uploads that fail on `Range`, the transfer is refused as too long for the air); (2) an idle connection closes after 5 minutes (today's default is about 60 seconds with one request per connection, so this changes only what a keep-alive may do); (3) before closing, the gateway sends a closing identification: an HTTP/1.1 trailer or, on a response with a known length, the next request's header; the simplest correct form is to close each connection with a final empty exchange that carries `X-Ham-Station`. Which of these Bruce wants is open decision 6; the mechanism is small and I have not designed the trailer case in detail.
- AREDN relay stations that carry the packets transmit for themselves and identify under their own rules; this note covers only the endpoints that originate or terminate the TLS.
- Nothing here changes explain gap E12: today the node only logs flows. Whether a callsign in HTTP headers is a code 97.119(b) accepts (the specified-digital-code wording of 97.119(b)(3)) and whether the protocol must be published (97.309) is the ssh note's open question and Bruce's call. I cited it loosely in an earlier draft; Bruce decides.

## 4. Browsers and the integrity-only suites

Build flags (to-do item 4): neither NSS nor BoringSSL has a build flag or option for these suites; the code does not exist, unlike OpenSSL's `no-integrity-only-ciphers` and wolfSSL's `--enable-nullcipher`.

Does any browser speak them? None found. Chromium's BoringSSL and Firefox's NSS have no 0xC0B4/0xC0B5 (sources above); Mozilla Bugzilla has no bug mentioning `TLS_SHA256_SHA256` or RFC 9150 (REST query, 2026-12-04); Chromium's tracker needs a login and was not searched. I know of no fork or flag.

A WebExtension cannot enable them or run its own TLS for page loads. The extension APIs do not expose suite selection: Firefox's `privacy.network` has `networkPredictionEnabled`, `peerConnectionEnabled`, `webRTCIPHandlingPolicy`, `httpsOnlyMode`, `globalPrivacyControl` and no TLS property; `webRequest.getSecurityInfo` only reads the negotiated suite. Firefox's `security.ssl3.*` prefs switch suites that NSS already has, not new ones; I did not find a Chromium switch that adds a suite.

Patch sketch (my estimate, low confidence, unmeasured; the yardstick is OpenSSL commit b6a5e80: 560 lines changed in about 22 files, about 426 changed lines in `ssl/` plus tests and docs; the 32- and 48-byte IVs of these suites may also collide with 12-byte nonce assumptions in either stack, which would add work):
- NSS (Firefox): entries in the `cipher_suites` table in `ssl3con.c` (the TLS 1.3 rows like `{ TLS_AES_128_GCM_SHA256, cipher_aes_128_gcm, ssl_mac_aead, kea_tls13_any, ssl_hash_sha256 }`), a null bulk cipher with HMAC as the record "AEAD" in `tls13con.c`/`ssl3con.c`'s record protect and unprotect, key and IV lengths equal to the hash length, a policy and pref entry (RFC 9150 says they must not be on by default), tests. Roughly 400 to 700 lines, if NSS's record layer is as separable as OpenSSL's.
- BoringSSL (Chromium): a new `SSL_CIPHER` row, an HMAC record AEAD, key-schedule lengths, plus Chromium's `net/` name tables and cipher allow-lists. Size not estimated (not read closely enough); a Chromium rebuild takes hours and the patch needs a rebase on each release (Chrome's release cadence is a few weeks).
- The larger work is outside the TLS stack: the security UI must show the origin as "signed, not encrypted" and never as a secure lock; the browser must treat such an origin as its own class, not send `Secure` cookies, saved passwords or credentials to it, and refuse mixed content from it (RFC 9150 section 9: HTTP's confidentiality assumptions are void); the member's trust store needs the cached hams.com roots. A fork has to follow every upstream security release.
- What it buys: the browser talks directly to the far server (true end-to-end, the user's TLS client certificate would reach it, and no node CA is installed in the browser). What it costs: a fork nobody else maintains, and nothing for phones or locked-down machines.

Recommendation: do not patch a browser now. The gateway covers every browser and phone today; a patched Firefox is the long-term option (decided: it would make the helper unnecessary) and a separate project with its own note.

## 5. Offline verification

- Roots: Root A, Root B and the operating CAs are pinned in the package (hams-node, relay) as for `ham_member_certs`. The verifier must use only these: build the client with an empty store plus the pinned roots (not `SslConnector::builder`'s system roots). A `.ham` server is checked by chain to these roots (validity, `serverAuth`) and by name: the certificate's callsign or `.ham` name must match what the client asked for (SAN), because a chain alone would let any relay-certificate holder impersonate any other `.ham` server. DANE stays as the path for servers that run their own certificates, and needs a validating resolver, which a partition does not provide, so DANE alone is not enough for the offline rule.
- CRL: the rule is Bruce's: a stale CRL is used, never a lock-out. Today's code does the opposite (section "What already exists", item 4), so three places change: `member_local.rs`, `hams-node-mtls` with its `sso/cgi-bin/verify`, and the CRL fetch, which must accept a CRL past its `nextUpdate` as the last known list and fetch from `www.ham` (hams.com Net, integrity-only transport; the CRL is signed, so its transport needs no secrecy) rather than `https://hams.com`. A newly fetched CRL replaces the held one only if its signature verifies and its `crlNumber` (else `thisUpdate`) is not older. Both the identity and the relay CRLs.
- OpenSSL recipe, to be tested case by case: set `X509_V_FLAG_CRL_CHECK_ALL` (`CRL_CHECK` alone covers only the leaf; intermediates need `_ALL`); keep the held CRLs in the `X509_STORE` and pick the newest in application code before verification (a verify callback cannot decide "newest"); in the verify callback pass `X509_V_ERR_CRL_HAS_EXPIRED` and `X509_V_ERR_CRL_NOT_YET_VALID` when the CRL signature verifies; pass `X509_V_ERR_UNABLE_TO_GET_CRL` when no CRL was ever held (as in the ssh note). Certificate dates are a separate question: with a dead clock `CERT_HAS_EXPIRED` and `CERT_NOT_YET_VALID` fail the handshake. `member_local.rs` gives a 30-day grace either side, which still locks out beyond 30 days, so "a dead clock locks nobody out" is an overclaim even there. Open decision 5 asks Bruce for the expiry rule (no date check against the node's own clock, or a floor from the newest `thisUpdate` seen plus the build date); the floor is not in `member_local.rs` today. Each case gets a test: stale CRL listing the certificate (refused), stale CRL not listing it (accepted), no CRL, revoked, expired certificate with a stale clock.
- Nothing contacts hams.com at connection time. The LAN-side CA and leaf certificates are made on the node. The signed site whitelist expiring offline reduces access to Internet sites through the gateway (they are refused, `.ham` stays allowed), which matches the proxy's existing rule; a gateway with no whitelist is not an offline concern for `.ham`.

## 6. Placement and configuration footprint

| Edge | What runs | Footprint |
|---|---|---|
| hams-node (OpenWrt, AREDN) | the gateway (`ham_proxy --lan`, extended per section 2): LAN HTTPS, SNI for `.ham`, PAC, RF-leg client | one Rust binary plus `libopenssl3` (1.8 to 2.6 MB compressed, by architecture), the `openssl-util` package (`member_local.rs` shells out to `openssl`, `hams-node-proxyca` depends on it), nginx for the mTLS gate where it is used, the per-node CA, PAC file, whitelist, station certificate and key, cached roots and CRLs; uci: LAN bind address, port 8443 toward RF (already in `boundary.nft`), upstream gateway, callsign. A wolfSSL build (about 0.65 MB) needs a port that does not exist. |
| Relay (desktop, built-in router) | the gateway as a separate process the relay starts and supervises (recommended), or linked in | see "Relay and OpenSSL" below; holds the owner's identity key, so the owner's certificate goes on the RF leg; LAN listener binds loopback or the LAN only, never RF; the relay stays under the release hold |
| Per-machine helper (option) | the same binary as a service plus a native-messaging stub, or the relay | Linux, macOS, Windows below |
| Member and club far-side gateways | `ham_proxy --gateway` for allow-listed Internet sites, and a node-side reverse proxy for `.ham` servers | routable /48; signed whitelist; a certificate with the callsign; checks the client certificate against cached roots and CRL, binds sessions to it (section 2.4), checks vouching signatures |

**hams-node and OpenWrt versions.** OpenSSL 3.4 or newer is the requirement for RFC 9150. OpenWrt's `openwrt-25.12` branch and `main` ship 3.5.9; `openwrt-24.10` ships 3.0.22 and cannot do it (Makefiles read 2026-12-04). AREDN 4.26.x images are on 25.12 per the explain doc, so they qualify; any AREDN or OpenWrt image on 24.10 or older would need a newer OpenSSL package backported or built, or would not get the feature. The nodes' flash cost is the 1.8 to 2.6 MB above.

**Relay and OpenSSL.** The relay uses rustls (ring), which has no RFC 9150, and its manifest deliberately keeps OpenSSL out of the default build (cross-compiling `openssl-sys` for armv7 needs armhf headers; there is an optional vendored `openssl` feature for that reason). Options: (1) link OpenSSL 3.4+ into the relay (system OpenSSL on most Linux today is not new enough, so vendored; cross-build cost on every target); (2) the relay starts and supervises a separate gateway process built from `ham_proxy` (own OpenSSL, own failure domain, no change to the relay's TLS stack). Recommendation: (2); the relay's built-in router stays a router and drives the gateway through config. This costs one extra binary in the relay package.

**Per-machine helper footprint (option).** The helper must carry its own OpenSSL 3.4+ (vendored, statically linked), or wolfSSL with `--enable-nullcipher`:
- Linux: distribution OpenSSL is often older (Debian here has 3.5.9; I did not check other distributions), so ship it static; a native-messaging manifest and a user service; trust store for the local CA: system store (admin) plus Firefox's own store.
- macOS: the system library is LibreSSL, which has no RFC 9150 (survey), so bundle OpenSSL; a launch agent; the local CA goes in the keychain (user consent) and Firefox's store; a signed and notarised binary is needed to run without warnings.
- Windows: no system OpenSSL; bundle it; a per-user service or scheduled task; the CA goes in the certificate store; a build with the `openssl` crate's vendored feature needs Perl and a C toolchain on the build host (I did not test this); a code-signing certificate is needed for the installer.
- Size of a static desktop binary: not measured (OpenWrt's 1.8 to 2.6 MB compressed library is the only number I have). wolfSSL would be about a quarter of that, GPL-3.0-or-later (its commercial licence exists), and needs a Rust binding chosen or written.

Known proxy limits that matter on any edge: one request per connection (no keep-alive reuse), no WebSocket or HTTP/2 through `CONNECT`, bodies capped at 1 MiB; web apps that need them do not work over RF until the proxy grows them (separate to-do if wanted).

On every edge, the browser leg is ordinary TLS on the LAN (or loopback for the helper) and must never be carried over RF; the boundary's ban on encrypted ports toward RF is the safety net, and `require_integrity_only` the check inside the proxy.

## 7. Key facts that shaped this note

- WebCrypto (`crypto.subtle`) exists only in secure contexts (MDN, Crypto.subtle: https://developer.mozilla.org/en-US/docs/Web/API/Crypto/subtle). A page served as plain `http://` over RF is not one, so the ssh note's sketch (node serves plain HTTP, page JS signs with WebCrypto) cannot work as written. Under this note the pages come from the gateway's LAN HTTPS (or the helper's loopback HTTPS), which are secure contexts. PR #1617 should be corrected.
- `http://localhost` is also a secure context, which matters for the relay (it runs on the member's machine); a LAN node is reached over HTTPS from its local CA instead.
- The member's device key is a non-extractable WebCrypto key in the IndexedDB of `www.hams.com` (`ham_member_certs/static/src/js/device_keys.js`). A browser TLS stack cannot use it as a client certificate (it is not in the OS or browser certificate store), and another origin cannot reach it. So LAN-side "verified by the browser's client certificate" works only for a certificate the member exported and installed; otherwise the in-page possession proof is the path.
- Integrity-only TLS leaves the certificate and the callsign in the clear on purpose.

## 8. Review

A separate agent reviewed the first draft (before Bruce's decisions of the same day, which replaced the identity options, the secrets section, the session scheme and the TLS 1.2 fallback with the gateway design of section 2; the rest of its findings stand; the new section 2 has not been reviewed again) against the sources on 2026-12-04. Folded in: the stale-CRL rule is the reverse of current code (section 5); `.ham` over `--lan` uses port 443 which the boundary drops; option A's LAN-side binding is unbuilt and the "works with every unmodified browser" claim was too strong; secrets cross RF behind a padlock (new section); the TLS 1.2 `NULL-SHA256` fallback sends an RSA-encrypted premaster secret; the station-ID rule lacked an end-of-communication ID and resumption handling; the OpenSSL CRL recipe was incomplete; B's "forward unchanged" was wrong; to-do coverage and several numbers were corrected. Not checked by the reviewer: Chrome's release cadence, MDN and WebExtension API pages, and Bugzilla (I checked the last three myself); nothing in this note was run.

## Decided by Bruce (2026-12-04, on PR #1619)

1. The RF leg is integrity-only TLS 1.3 (RFC 9150) with mutual certificates; TLS 1.2 `NULL-SHA256` is dropped.
2. The integrity-only TLS client lives in the LAN-to-RF gateway (our relays and gateways) so phones run no executable; the per-machine helper is an option; a patched browser is the long-term option.
3. Sessions are bound to the certificate on the RF TLS connection (Ham-clean cookies, a future HAM- RFC); passwords never cross RF.
4. Legacy cookies and `Authorization` are stripped and refused on the RF leg with an explanation page.

## Still open for Bruce

1. **Vouching for non-owner LAN users** (section 2.2): allow the gateway to present its station certificate plus a signed assertion of the LAN user (needed for a club station or household; the licensee is responsible under Part 97 anyway), or refuse it and give non-owners no identity on RF (anonymous only, or they run the helper). He rejected vouching earlier; this is the exception the gateway design needs.
2. Anonymous browsing through the gateway for LAN users without a certificate (section 2.7): offer it, or require a certificate or vouching.
3. Relay: separate supervised gateway process (recommended) or link OpenSSL into the relay (section 6).
4. AREDN or OpenWrt images older than 25.12: backport OpenSSL 3.4+ or leave them without the feature.
5. Offline expiry rule when the node's clock cannot be trusted (none, or a floor from the newest `thisUpdate` and the build date, as proposed), and confirm the stale-CRL rule reaches the three code paths in section 5.
6. Station identification: the 9- and 5-minute connection caps, `X-Ham-Station`, a closing exchange, and the 97.119(b) reading (shared with the ssh note).
7. Server identity offline: chain to the cached roots plus name binding first, DANE second (recommended), or DANE only as built.
8. Whether the per-machine helper is built in the first release or after the gateway.

## Implementation to-dos (to be written once this note is accepted; each its own PR)

1. Stale-CRL rule in all three verifiers (`member_local.rs`, `hams-node-mtls` and its verify script, the CRL fetch) and the CRL fetch from `www.ham` with a monotonic replace rule; tests for each case in section 5.
2. `.ham` upstream on port 8443 in `--lan` (and TLSA `_8443._tcp`), with a test through the rendered ruleset.
3. Remove TLS 1.2 `NULL-SHA256` from `ham_proxy` (`ham_proxy_null_only`, acceptor, connectors, `require_integrity_only` list, tests, the `ham_tls` Python module and its story, README and the library runbook); TLS 1.3 only; a test that a client offering only NULL-SHA256 is refused.
4. RF leg with mutual certificates: the gateway presents a client certificate (owner's on the relay; station certificate on hams-node, after checking what a hams-node holds and issuing `clientAuth` from the relay CA), `ham_acceptor` requests and verifies one against the pinned roots (empty store plus pinned roots), cached CRL (stale used) and name binding; callsign in the certificate of any RF-transmitting server; DANE stays as the second path; no TLS resumption.
5. Gateway LAN side: HTTPS on port 443 with SNI for `.ham` names (gateway DNS answering its own LAN address), PAC for the rest, per-gateway name-constrained CA, install guides for Android, iOS, Windows, macOS, Linux and Firefox with a test of name-constraint enforcement on each.
6. LAN user identity: browser client certificate on the LAN listener (verified offline) and a gateway-local login; plain `http://` handled explicitly.
7. Certificate-bound sessions (Ham-clean cookies): write the HAM- RFC draft; server-side binding table keyed on certificate thumbprint (and asserted user for vouched sessions); `Ham-Session-Binding` declaration and whitelist flag; replace `X-Ham-Session`/`X-Ham-Mac`; tests for a stolen cookie, a different certificate, a different asserted user, expiry, revocation.
8. Legacy cookie and `Authorization` refusal with the explanation page and password-POST refusal; tests.
9. If decision 1 allows vouching: the gateway's RFC 9421 assertion (callsign, target, `Content-Digest`, `created`), verification on the far gateway, marking on the far side; and RFC 9421 evidence signatures for the acts in section 2.5.
10. Station identification: `X-Ham-Station`, connection caps, closing exchange; tests.
11. Relay: build the gateway as a separate supervised process (or link OpenSSL, per decision 3), owner certificate on the RF leg, loopback or LAN bind only.
12. Per-machine helper (option): service plus native-messaging stub, extension (proxy API, enrolment, indicator; Firefox and Chrome), local CA per machine, Linux/macOS/Windows packaging with vendored OpenSSL.
13. Optional wolfSSL port of the proxy for low-flash nodes.
14. Correct the browser sketch in the ssh note (PR #1617): plain-HTTP page and WebCrypto, and the stale-CRL wording if it relied on `member_local.rs`.

## Sources

- RFC 9150, TLS 1.3 Authentication and Integrity-Only Cipher Suites: https://www.rfc-editor.org/rfc/rfc9150
- RFC 9421, HTTP Message Signatures; RFC 9449, DPoP; RFC 8705, certificate-bound tokens; RFC 9530, Digest Fields: https://www.rfc-editor.org/rfc/rfc9421, https://www.rfc-editor.org/rfc/rfc9530
- OpenSSL: `doc/man1/openssl-ciphers.pod.in`, `INSTALL.md`, `ssl/s3_lib.c`, `CHANGES.md`, commit b6a5e801679663c13875cf6e18f475f8700d72a9 (https://github.com/openssl/openssl)
- wolfSSL: `wolfssl/internal.h`, `src/internal.c`, `ChangeLog.md` (https://github.com/wolfSSL/wolfssl); rustls `rustls/src/crypto/enums.rs`; Mbed-TLS `library/ssl_ciphersuites.c`; BoringSSL `include/openssl/tls1.h`; Firefox `security/nss/lib/ssl/{sslproto.h,ssl3con.c,tls13con.c}`
- OpenWrt package versions: `package/libs/{openssl,wolfssl,mbedtls}/Makefile` on `main` and `openwrt-24.10`
- MDN: `Crypto.subtle` (secure context), WebExtensions `privacy.network`
- In-repo: `hams_com/docs/runbooks/INTEGRITY_ONLY_TLS_LIBRARIES.md`, `hams_open/daemons/ham_proxy/` (README, `docs/stories/ham_proxy.md`, `src/lan.rs`, `src/member_local.rs`), `hams_com/docs/explain/hams-node-aredn-rf-boundary.md`, `hams_com/docs/proposals/IPV6_MEMBER_NETWORK.md` ("The ham-legal SSL proxy")
