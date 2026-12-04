# Authenticated, integrity-protected, unencrypted remote shell (for amateur RF)

Status: design note, nothing implemented. Written 2026-12-04.

## Requirement

A remote shell between two hams.com stations over amateur RF where:

1. nothing is encrypted or obscured, including the authentication phase (47 CFR 97.113(a)(4): no messages encoded to obscure meaning; a signature or MAC is authentication, not obscuring, as I read it; the rule's text is "messages encoded for the purpose of obscuring their meaning", to be quoted exactly in the final note; that reading is Bruce's call, not counsel's);
2. both ends are authenticated and every packet is integrity-protected, so a station on the air cannot inject, replay or alter commands;
3. both ends hold keys that identify them: no trust on first use, no anonymous host keys; host and user each carry a certificate issued by hams.com, the principal being the callsign (or callsign plus node name); each side refuses a peer whose certificate does not verify against the hams.com CA;
4. the callsign in the certificate also serves station identification (97.119);
5. only standard primitives: Ed25519/ECDSA, X25519, HMAC.

## Recommendation (lead option): standard SSH with `cipher none` + MAC

RFC 4253 section 6.3 lets an implementation offer the cipher `none`. If the first key exchange negotiates `none` for both directions plus a MAC (`hmac-sha2-256`, or `-etm@openssh.com`), then everything after KEX, including user authentication and the channel data, is cleartext but each packet carries an HMAC (keyed from the KEX shared secret, sequence-numbered). Host authentication is the server certificate's signature over the exchange hash; user authentication is a `publickey` signature over the session id. Auth methods other than `publickey` (password, keyboard-interactive) must be disabled so no secret is ever sent in the clear; a public-key signature reveals no secret and is bound to the session id, so it cannot be replayed on another session.

What stays unencrypted-but-not-obscured: KEX public values, the host and user certificates, usernames, commands and output. The shared secret is used only as a MAC key, never to hide content. No new protocol, parser or crypto is invented: a new protocol is justified only if every implementation below fails. Result: one mode of the existing protocol, with one gap in each tool (below).

Settings needed on any implementation: ciphers `none` only; MACs `hmac-sha2-256` or `hmac-sha2-256-etm@openssh.com` only; KEX `curve25519-sha256`; compression off; host and user key types `x509v3-ecdsa-sha2-nistp256`/`-nistp384` (RFC 6187, see below); auth `publickey` only; no forwarding, agent or X11. Pin this algorithm list on both ends so a MITM cannot downgrade to a real cipher (a downgrade to encryption would only break legality, not security, but the endpoint must refuse it).

## Findings per implementation (read from upstream source on 2026-12-04; nothing was built or run)

**Dropbear (on AREDN and OpenWrt).** No usable `none` cipher. `src/common-algo.c` has `dropbear_nocipher` and `dropbear_mode_none` (void cipher), used only for the pre-KEX plaintext phase; the `sshciphers[]` negotiation table has no `none` entry, and there is no compile-time `DROPBEAR_NONE_CIPHER`-style option in `default_options.h`/`sysoptions.h`. MACs available: `hmac-sha1`, `hmac-sha1-96`, `hmac-sha2-256`, `hmac-sha2-512` (encrypt-and-MAC, no ETM variants; fine for `none`). Patch to add: one `sshciphers[]` entry `{"none", 0, &dropbear_nocipher, 1, &dropbear_mode_none}` under a new `DROPBEAR_NONE_CIPHER` option, plus checking that key derivation and the packet-length handling in `packet.c` accept key length 0 and the 8-byte block RFC 4253 gives `none` (`dropbear_nocipher` is declared with 16 and 8; verify against OpenSSH); small (tens of lines) but needs a test for MAC-on. **No OpenSSH or X.509 certificate support at all** (no certificate handling anywhere in the source). See the Dropbear section below for what X.509 would take. An OpenWrt package would be `dropbear` with a `Build/Patch` overlay and these options (`DROPBEAR_NONE_CIPHER=1`, ED25519, SHA2_256_HMAC, no password auth), replacing the stock package on the node.

**OpenSSH.** `cipher.c` has `{ "none", ... CFLAG_NONE }` and `CFLAG_INTERNAL` is defined as `CFLAG_NONE`, so `none` is hidden from `ciphers_alg_list()` (line ~123 skips internal ciphers) and refused in `cipher_by_name`-based negotiation (line ~224). The patch is to give `none` a separate flag so the list includes it, and to keep the pre-KEX use working; likely under 30 lines plus a config knob so it is never offered by default. It already has full certificate support: server `HostCertificate`, `TrustedUserCAKeys`, `AuthorizedPrincipalsFile`, `RevokedKeys` (KRL); client `CertificateFile` and `@cert-authority` in `known_hosts` (host principal pattern). Cost on a node is about 0.8 MB (docs/proposals/SSH_CERTIFICATES.md in hams_com, checked against the OpenWrt 24.10 feed). So the OpenSSH patch is small and certificates are free; Dropbear's gap is large.

**HPN-SSH NoneSwitch.** The `NoneEnabled`/`-oNoneSwitch` feature negotiates `none` in a cipher request made after authentication completes (the client sends a "none" rekey request once auth is done); everything before that, including userauth, is still encrypted. It fails requirement 1. (Its data MAC option, `-oNoneMacEnabled`, drops integrity as well.) Do not use.

**russh (Rust).** `russh/src/cipher/mod.rs` lists `NONE` (`"none"`) in `ALL_CIPHERS`, mapped to the `Clear` cipher. `Clear` is the pre-KEX cipher: its tag length is 0 and `seal`/`open` ignore the MAC, so selecting `none` via `Preferred` gives a cleartext stream with **no integrity**. It would need a wrapper that applies the negotiated MAC (a small amount of code, but it is a patch to a security library, and I did not run it). Not usable as is.

**asyncssh (Python).** `encryption.py` has no `none` cipher. Would need a custom cipher class added to its registry; not supported.

**paramiko (Python).** Its `none` entries are compression only; no `none` cipher.

**Prior amateur art.** I found no AREDN or other amateur project that ships a null-cipher SSH. I had no web search here, so this is "none known", not "none exists". HPN-SSH's NoneSwitch is the only common null-cipher SSH and fails requirement 1.

**Verdict.** Plain SSH can meet the requirement; a new protocol is not needed. The least work is a patched OpenSSH-family client and server on both ends; Dropbear lacks both the cipher and any certificate support, so it stays as the encrypted, internet-side fallback and is never used on RF.

## Mutual identification: the X.509 certificate itself, verified offline (RFC 6187)

Bruce's rules: no extra certificates to manage, no hams.com endpoint and no central step at connection time; nodes and browsers must work with hams.com and the internet down. So no OpenSSH certificates and no SSH CA. Each end presents the X.509 certificate it already has and the peer verifies it with material it holds locally.

**Mechanism.** RFC 6187 defines SSH public key algorithms `x509v3-ecdsa-sha2-nistp256` and `-nistp384` whose key blob is the X.509 certificate chain. The server's chain is sent in the KEX reply, the client's in the `publickey` request (the signature is by the certificate's private key over the session id, as usual). Each end verifies the chain against the hams.com roots it stores locally (Root A and Root B, plus the identity and relay operating CAs, the same pins the relay and Odoo already hold: `relay_ca` `identity_operating.pem`, `root_a.pem`) and reads the callsign from the certificate (CN and the custom callsign OID). Client keys are ECDSA P-256 (member device keys, `ham_member_certs`), node keys are what the relay CA issues (P-256/P-384); both are RFC 6187 algorithms, so existing certificates work unchanged. Nothing is fetched at connection time.

**Checks each end must make** (all offline): chain to a pinned root; validity dates against its own clock (see clocks below); key usage and EKU (member certs carry CLIENT_AUTH, relay certs SERVER_AUTH: a node acting as SSH server needs SERVER_AUTH, a user CLIENT_AUTH, and an end must reject a certificate of the wrong role); the callsign extracted from the certificate must be on the server's allow-list for login (the node owner's callsign by default) and, for the server's certificate, must equal the callsign the client expects (see Matching); CRL status (below). No password or keyboard-interactive method; no `authorized_keys` fallback in this mode.

**Matching.** OpenSSH's host check compares a name to the connection target. For RF there is no DNS: the client is told the expected callsign (`ssh user@KB1ABC-node` style alias mapped by a config line to the expected certificate callsign) and the check is "certificate callsign equals the expected one". The server side maps the client certificate's callsign to a local account by an `AllowedCallsigns` list.

### Implementations

**PKIX-SSH (Roumen Petrov, https://roumenpetrov.info/secsh/).** An OpenSSH fork that implements RFC 6187, including `x509v3-ecdsa-sha2-nistp256/384`, chain verification against a local CA file or directory (`CACertificateFile`, `CACertificatePath`), CRLs from a file or directory (`CARevocationFile`, `CARevocationPath`) and optional OCSP, and distinguished-name based user mapping. From memory, not checked here: it follows OpenSSH releases a few weeks behind, is built with OpenSSL and has no OpenWrt or Debian package, so we would carry our own OpenWrt package (the node already plans `openssh-server` at about 0.8 MB compressed from the 24.10 feed, `docs/proposals/SSH_CERTIFICATES.md` in hams_com; PKIX-SSH adds the X.509 code, expected to be a modest increase, unmeasured; it needs `libopenssl` which OpenWrt carries). Cipher `none`: it inherits OpenSSH's `cipher.c`, where `none` is marked `CFLAG_INTERNAL` and is not negotiable; I know of no PKIX-SSH change that offers it, so it needs the same patch as OpenSSH (give `none` a flag separate from the internal one so `ciphers_valid()` accepts it; likely small but untested, and `packet.c` rekey and block-size handling need checking). Conclusion: PKIX-SSH gives the whole certificate half without new crypto code; we add only the none-cipher patch and the station-ID message to one code base on both ends. Whether this exact tree builds for OpenWrt and what it weighs is the first thing to measure.

**Dropbear patch.** Needs two features Dropbear lacks: a negotiable `none` cipher (small, see above) and X.509 chain parsing and verification (RFC 6187 key blob, ASN.1 certificate parsing, chain building, CRL checking, signature verification with libtomcrypt which has no X.509 validator). Expect thousands of lines of new C in a security path, in a project that keeps a deliberately small feature set. Not recommended; use PKIX-SSH on nodes instead of Dropbear for this mode.

**russh, asyncssh, paramiko.** None implements RFC 6187; not candidates for either end.

### Revocation, offline: cached CRL

Each end keeps the identity CRL (members) and the relay CRL (nodes), signed by the operating CAs, refreshed when online (the node already receives the signed deprecation list; the CRL can ride the same refresh; a client refreshes when the member opens hams.com). Verification uses the cached CRL; a certificate whose serial is listed is refused.

When the cached CRL is stale (past its `nextUpdate`), the choices are: (a) fail closed, refuse every login until a fresh CRL arrives; (b) fail open for up to a grace period after `nextUpdate` and then closed; (c) fail open always, with a warning in the log and banner. Recommendation (b): the CRL is issued for the same period as the short certificate life; allow a grace period of N days (suggest 7) during which both ends proceed and print "CRL stale" in the banner and log, then fail closed. A node that has never had a CRL fails closed unless the owner sets an explicit override. **Decision for Bruce: N, and whether an emergency (RF-only, no internet for weeks) may override the closed state with a local administrator action.** Remember that revoked-and-stale means a compromised key works until the cache refreshes; the temporary browser/relay certificates (4 hours) already limit this for browsers.

**Clocks.** An offline node without a time source may have a wrong clock; certificate dates are checked against it. A node must refuse to treat a clock earlier than the build date (or the newest CRL `thisUpdate` it has seen) as valid, and say so in the log.

### Browsers (no TLS: TLS encrypts)

A browser cannot send an unencrypted TLS client certificate. Sketch: the node serves its page over plain HTTP; the page's JavaScript signs each request with the member's WebCrypto key (ECDSA P-256, the same key behind the member certificate; browser-held keys are non-extractable but can sign) and sends the request line, body hash, a node-supplied nonce and a counter, the signature, and the member's X.509 chain (cached in the page after the first request). The node checks the chain against its local roots, the CRL and the callsign allow-list, checks the signature over the request, the nonce and the counter (replay), and answers with a response MAC bound to the same nonce so the page can tell the node answered (the node proves itself the same way: it returns its own chain and a signature over the nonce, which the page verifies against the roots shipped with the page or an earlier cache). All of it is cleartext and signed, none is hidden. This is the standard HTTP request-signing pattern (HTTP Message Signatures, RFC 9421, with an X.509 `x5c`-style key reference). The page must be served by the node itself (not fetched from hams.com), so the roots come from the node's package. Details are a separate note.

### Why not the earlier designs

The OpenSSH certificate designs (an SSH CA, or a hams.com endpoint turning the X.509 certificate into a short-lived OpenSSH certificate, as step-ca does with its X5C provisioner) both need a second certificate and a step at or before the connection, which Bruce excluded. They stay as fallbacks only if PKIX-SSH cannot be built for OpenWrt: plain OpenSSH verifies OpenSSH certificates fully offline (a certificate fetched while online and valid for 24 h or more covers an RF-only gap), at the price of a CA purpose in the signer and a certificate per session window.

## Station identification (97.119)

The callsign is in the clear in the server's chain (KEX reply) and the client's chain (first `publickey` request), and every packet is authenticated, so both stations are identified at the start. The certificate is sent once, so that is not enough for "at the end of a communication and at least every ten minutes". Proposed, small, in the two patched binaries: each end sends `SSH_MSG_DEBUG` (text `DE CALL`) at least every 9 minutes, sent also when the link is idle or stalled (queue it ahead of data), and `CALL` in `SSH_MSG_DISCONNECT` on a clean close. A crash or link loss sends no disconnect; the node's session log records the end time. The DEBUG text sits inside binary SSH framing; whether a monitor reading it counts as a publicly documented digital code (97.309, 97.119(b)(3)) must be decided, and the protocol and the none mode must be published. The callsign in the certificate may not be the transmitting station's callsign when a club call, another licensee's station, a portable indicator or a relay in the path is involved: the allow-list model needs a rule for that. Existing `hams-station-id` logging records only forwarded flows, not sessions ending on the node itself, so it is not identification by itself. Other rules not analysed here: control operator and remote control of the node (97.105, 97.109), third-party traffic from the internet reaching RF (97.115), already-encrypted data piped through `exec`, stations outside the US. I read the rules this way; Bruce decides.

## Out of scope and risks

- Port forwarding, SFTP and agents: off; shell and `exec` only.
- Anything typed inside the session (`passwd`, `sudo`, Wi-Fi keys, tokens, `cat` of a private key) is on the air in clear. Disabling password authentication does not cover this; the node banner says so.
- `none` must never be offered on internet-facing links. `Ciphers`, `MACs` and `KexAlgorithms` cannot go in an sshd `Match` block, so run a separate `sshd` instance bound to the RF address and port, with its own config; the client uses a separate profile. Pin the algorithm list on both ends; an in-path downgrade is already blocked by the signed exchange hash covering both KEXINIT messages, the pin guards against a permissive peer.
- Terrapin (CVE-2023-48795): with no cipher state, require `kex-strict-c-v00@openssh.com` and `kex-strict-s-v00@openssh.com` on both ends and abort without them. Rekey well before 2^32 packets; test that rekey cannot renegotiate anything but `none`.
- Boundary: hams_open's `boundary.nft` and `ham_boundary.py` currently drop TCP 22 toward RF and permit only 80 and 8443; this shell needs its own port, an allow rule, and an inbound block on RF interfaces for the encrypted Dropbear on 22 and 2222 (replies with source port 22 slip past destination-port rules today). Dropbear stays an internet-side tool.
- Migration: `hams-node-ssh`, `hams-node-enroll` and the owner-key flow are built on Dropbear; PKIX-SSH would replace it on nodes in this mode.
- Alternative not taken: a shell over `ham_tls` integrity-only TLS (X.509 already). It avoids SSH patches but needs a new shell protocol on top and client-certificate verification added; SSH keeps the proven shell and auth state machine.
- Expiry and revocation do not end a live session; add a re-check at rekey.
- Cloud KMS and Ed25519 do not matter any more (no new signing key), since the existing X.509 keys are used.
- Nothing here is implemented. Facts about upstream projects are from source files read on 2026-12-04 (Dropbear, OpenSSH `cipher.c`, russh `cipher/mod.rs` and `cipher/clear.rs` from the then-current main) or from memory (PKIX-SSH, HPN-SSH), marked above; first step if approved is to build PKIX-SSH for OpenWrt and measure it, then the none patch with a loopback test that a MAC failure kills the session and that no other cipher is accepted.

## Decisions for Bruce

1. PKIX-SSH (RFC 6187, X.509 only, no second certificate) as the node and client SSH, replacing Dropbear in this mode.
2. Stale CRL policy: grace period N days (suggested 7) then closed, and whether a local override exists.
3. Whether the periodic in-band callsign message is required, or the certificates plus the existing process suffice; how club and shared calls map to certificates.
4. Browser authentication by signed requests over plain HTTP served by the node (separate design note).
5. If PKIX-SSH cannot build for OpenWrt: accept the OpenSSH-certificate fallback with its CA purpose and 24 h certificates fetched while online.
