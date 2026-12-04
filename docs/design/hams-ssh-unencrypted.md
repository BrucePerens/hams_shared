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

**Dropbear (on AREDN and OpenWrt).** Dropbear removed its `none` cipher in release 2018.76 (commit 4b021ae), and even before that it applied only after authentication, so it never met the requirement. Today `src/common-algo.c` keeps only `dropbear_nocipher`/`dropbear_mode_none` for the pre-KEX plaintext phase; the `sshciphers[]` negotiation table has no `none` entry. MACs available: `hmac-sha1`, `hmac-sha1-96`, `hmac-sha2-256`, `hmac-sha2-512` (encrypt-and-MAC, no ETM; fine for `none`). Re-adding a negotiable `none` from the first KEX with the MAC kept is a small patch (one table entry, key length 0, the 8-byte block RFC 4253 gives `none`; needs a MAC-on test). **No OpenSSH or X.509 certificate code at all.** An OpenWrt build is the stock `dropbear` package with a patch overlay.

**OpenSSH.** `cipher.c` has `{ "none", ... CFLAG_NONE }` and `CFLAG_INTERNAL` is defined as `CFLAG_NONE`, so `none` is hidden from `ciphers_alg_list()` (line ~123 skips internal ciphers) and refused in `cipher_by_name`-based negotiation (line ~224). The patch is to give `none` a separate flag so the list includes it, and to keep the pre-KEX use working; likely under 30 lines plus a config knob so it is never offered by default. It already has full certificate support: server `HostCertificate`, `TrustedUserCAKeys`, `AuthorizedPrincipalsFile`, `RevokedKeys` (KRL); client `CertificateFile` and `@cert-authority` in `known_hosts` (host principal pattern). Cost on a node is about 0.8 MB (docs/proposals/SSH_CERTIFICATES.md in hams_com, checked against the OpenWrt 24.10 feed). So the OpenSSH patch is small and certificates are free; Dropbear's gap is large.

**HPN-SSH NoneSwitch.** The `NoneEnabled`/`-oNoneSwitch` feature negotiates `none` in a cipher request made after authentication completes (the client sends a "none" rekey request once auth is done); everything before that, including userauth, is still encrypted. It fails requirement 1. (Its data MAC option, `-oNoneMacEnabled`, drops integrity as well.) Do not use.

**russh (Rust).** `russh/src/cipher/mod.rs` lists `NONE` (`"none"`) in `ALL_CIPHERS`, mapped to the `Clear` cipher. `Clear` is the pre-KEX cipher: its tag length is 0 and `seal`/`open` ignore the MAC, so selecting `none` via `Preferred` gives a cleartext stream with **no integrity**. It would need a wrapper that applies the negotiated MAC (a small amount of code, but it is a patch to a security library, and I did not run it). Not usable as is.

**asyncssh (Python).** `encryption.py` has no `none` cipher. Would need a custom cipher class added to its registry; not supported.

**paramiko (Python).** Its `none` entries are compression only; no `none` cipher.

**Prior amateur art (reuse it).** (1) HamWAN patches OpenSSH 6.6p1 with a null cipher active from the start, including authentication, so nothing is encrypted at any point: https://hamwan.org/Standards/Network%20Engineering/Authentication/SSH%20Without%20Encryption.html. Reuse its approach (offer `none` as a negotiable cipher from the first KEX, keep the MAC) for the patch here, and read their patch before writing ours. (2) MikroTik RouterOS has a "null" SSH cipher. No AREDN null-cipher SSH is known.

**Verdict.** Plain SSH meets the requirement and HamWAN has done the none-cipher part before, so no new protocol is needed. Lead option: patch Dropbear (already on AREDN and OpenWrt nodes) to negotiate `none` from the first KEX with the MAC kept, and add a small RFC 6187 X.509 verifier (below), interoperating with PKIX-SSH clients on Linux. Second option, where flash allows: PKIX-SSH plus the `none` patch on the node too.

## Mutual identification: the X.509 certificate itself, verified offline (RFC 6187)

Bruce's rules: no extra certificates to manage, no hams.com endpoint and no central step at connection time; nodes and browsers must work with hams.com and the internet down. So no OpenSSH certificates and no SSH CA. Each end presents the X.509 certificate it already has and the peer verifies it with material it holds locally.

**Mechanism.** RFC 6187 defines SSH public key algorithms `x509v3-ecdsa-sha2-nistp256` and `-nistp384` whose key blob is the X.509 certificate chain. The server's chain is sent in the KEX reply, the client's in the `publickey` request (the signature is by the certificate's private key over the session id, as usual). Each end verifies the chain against the hams.com roots it stores locally (Root A and Root B, plus the identity and relay operating CAs, the same pins the relay and Odoo already hold: `relay_ca` `identity_operating.pem`, `root_a.pem`) and reads the callsign from the certificate (CN and the custom callsign OID). Client keys are ECDSA P-256 (member device keys, `ham_member_certs`), node keys are what the relay CA issues (P-256/P-384); both are RFC 6187 algorithms, so existing certificates work unchanged. Nothing is fetched at connection time.

**Checks each end must make** (all offline): chain to a pinned root; validity dates against its own clock (see clocks below); key usage and EKU (member certs carry CLIENT_AUTH, relay certs SERVER_AUTH: a node acting as SSH server needs SERVER_AUTH, a user CLIENT_AUTH, and an end must reject a certificate of the wrong role); the callsign extracted from the certificate must be on the server's allow-list for login (the node owner's callsign by default) and, for the server's certificate, must equal the callsign the client expects (see Matching); CRL status (below). No password or keyboard-interactive method; no `authorized_keys` fallback in this mode.

**Matching.** OpenSSH's host check compares a name to the connection target. For RF there is no DNS: the client is told the expected callsign (`ssh user@KB1ABC-node` style alias mapped by a config line to the expected certificate callsign) and the check is "certificate callsign equals the expected one". The server side maps the client certificate's callsign to a local account by an `AllowedCallsigns` list.

### Implementations

**PKIX-SSH (Roumen Petrov, https://roumenpetrov.info/secsh/), second option and the Linux client.** An OpenSSH fork implementing RFC 6187 with all the `x509v3-ecdsa-sha2-*` key types, an OpenSSL CA and CRL store (`CACertificateFile`/`CACertificatePath`, `CARevocationFile`/`CARevocationPath`, optional OCSP) and `AllowedCertPurpose sslclient|sslserver`. Its `none` cipher is `CFLAG_INTERNAL` (not negotiable), so it needs the same patch as OpenSSH, ideally HamWAN-style. It has no OpenWrt package, and with OpenSSL it comes to about 2 to 2.5 MB compressed, which is heavy on 8 MB nodes; use it on nodes only where flash allows, and as the Linux client everywhere (client builds are not flash-limited). It fails hard on a CRL past `nextUpdate` (see Revocation).

**Dropbear patch (lead option).** Needs the `none` cipher (small) and an RFC 6187 verifier: parse the `x509v3-ecdsa-sha2-nistp256/384` key blob (a certificate chain), check the chain to the local hams.com roots with libtomcrypt (ASN.1 DER decode, ECDSA verify; it has no X.509 validator), validity dates, EKU (`sslclient`/`sslserver` as PKIX-SSH `AllowedCertPurpose`), the CRL, and extract the callsign. Keep it deliberately narrow: ECDSA P-256/P-384 only, chains of at most 3, no name constraints beyond what our CAs use, no OCSP. Estimated 1500 to 3000 lines of C in a security path (unmeasured), in `signkey.c`, `svr-authpubkey.c`, `cli-authpubkey.c` and the KEX reply code, with fuzzing of the DER parser. It stays small on flash, which is why it leads. Its client side is `dbclient`; Linux users use PKIX-SSH clients (below), which speak the same RFC 6187 wire format.

**russh, asyncssh, paramiko.** None implements RFC 6187; not candidates for either end.

### Option: convert X.509 to SSH format at load time

Idea: patch the code that loads a certificate so it turns the X.509 file into an OpenSSH certificate in memory. It cannot work alone: the CA's signature covers the DER `TBSCertificate`, and an OpenSSH certificate blob has a different signed structure (and a different CA key format), so a converted certificate carries no signature the verifier can check. Whatever is converted, the verifier still has to receive the original DER, check the CA signature over it and walk the chain. The "hack" is therefore two patches: the presenter loads and sends the X.509 chain, and the verifier replaces its certificate check with an X.509 chain check. That is exactly RFC 6187, so the recommendation is to put the X.509 on the wire in RFC 6187 format (`x509v3-ecdsa-sha2-nistp256/384`, key blob = the chain) and not a private wrapper: PKIX-SSH then interoperates with our patched ends for free and nobody has to maintain a private format.

Estimated size (my estimate, unmeasured): OpenSSH, about 400 to 800 lines of C: a new key type in `sshkey.c` (blob encode and decode, sign and verify using the existing OpenSSL ECDSA path), load of a PEM chain in `authfile.c`, a chain check (OpenSSL `X509_verify_cert` with the local roots, CRL and purpose) in `auth2-pubkey.c` and `sshconnect2.c`, callsign-to-account mapping. This is what PKIX-SSH already is, so start from it rather than re-doing it. Dropbear, about 1500 to 3000 lines: it has no OpenSSL; libtomcrypt has ASN.1 DER decoding but no X.509 validator, so chain building, validity, name and purpose checks, and CRL parsing are written by hand, in `signkey.c`, `svr-authpubkey.c`, `cli-authpubkey.c` and the KEX reply code, plus the `none` cipher. Hence Dropbear is the lead option only if the narrow verifier is accepted; otherwise PKIX-SSH where flash allows.

### Revocation, offline: cached CRL

Each end keeps the identity CRL (members) and the relay CRL (nodes), signed by the operating CAs, refreshed when online (the node already receives the signed deprecation list; the CRL can ride the same refresh; a client refreshes when the member opens hams.com). Verification uses the cached CRL; a certificate whose serial is listed is refused.

**Decided by Bruce: a node that cannot get a current CRL keeps using the old one. A stale CRL never locks out a certificate that is not on it** (no fail-closed, no grace timer, no override needed). PKIX-SSH refuses everything once the CRL is past its `nextUpdate`, so on PKIX-SSH the node needs a patch (or a config trick) that accepts an expired CRL as the last known list, and our Dropbear verifier simply ignores `nextUpdate` for the revocation decision (it still logs and shows the CRL age, so an operator can see it is old). A node that has never held any CRL has no list to apply and accepts certificates that chain to the roots; the package ships the CRL current at build time. Residual risk, accepted: a key revoked after the node's last refresh keeps working on that node until the node next gets a CRL.

**CRL distribution (decided).** Nodes always fetch the CRL from `www.ham` over the unencrypted hams.com network, which may be carried over RF, and never from the internet. Reliable broadcast of the CRL over that network is a separate design: to-do `hams-net-reliable-broadcast-crl-first` (hams_com `night_shift_todo/`). This note only requires that the node stores the latest CRL it has received and a clock-safe `thisUpdate` check (an older CRL never replaces a newer one).

**Clocks.** An offline node without a time source may have a wrong clock; certificate dates are checked against it. A node must refuse to treat a clock earlier than the build date (or the newest CRL `thisUpdate` it has seen) as valid, and say so in the log.

### Browsers (belongs to the web-over-RF to-do)

The browser path is owned by the web-over-RF to-do (hams_com `night_shift_todo/`); this section is only the sketch it can start from.

A browser cannot send an unencrypted TLS client certificate. Sketch: the node serves its page over plain HTTP; the page's JavaScript signs each request with the member's WebCrypto key (ECDSA P-256, the same key behind the member certificate; browser-held keys are non-extractable but can sign) and sends the request line, body hash, a node-supplied nonce and a counter, the signature, and the member's X.509 chain (cached in the page after the first request). The node checks the chain against its local roots, the CRL and the callsign allow-list, checks the signature over the request, the nonce and the counter (replay), and answers with a response MAC bound to the same nonce so the page can tell the node answered (the node proves itself the same way: it returns its own chain and a signature over the nonce, which the page verifies against the roots shipped with the page or an earlier cache). All of it is cleartext and signed, none is hidden. This is the standard HTTP request-signing pattern (HTTP Message Signatures, RFC 9421, with an X.509 `x5c`-style key reference). The page must be served by the node itself (not fetched from hams.com), so the roots come from the node's package. Details are a separate note.

**Browser keys outside the browser.** A WebCrypto key generated extractable can be exported as PKCS#8 and then used by `ssh`; a non-extractable key cannot leave the browser, and `ssh` or Dropbear could use it only through PKCS#11 or the operating system key store (a browser or native-messaging bridge would have to expose it). So a member who wants a shell from a terminal needs an extractable key, or an exported device certificate (the existing "Advanced" export in `ham_member_certs`); the in-browser console uses the signed-request path above.

### Why not the earlier designs

Rejected: the OpenSSH-certificate designs (an SSH CA, or a hams.com endpoint turning the X.509 certificate into a short-lived OpenSSH certificate, as step-ca does with its X5C provisioner). They need a second certificate and a fetch at or before the connection, and Bruce requires full offline operation, so there is no online-fetch fallback.

## Station identification (97.119)

The callsign is in the clear in the server's chain (KEX reply) and the client's chain (first `publickey` request), and every packet is authenticated, so both stations are identified at the start. The certificate is sent once, so that is not enough for "at the end of a communication and at least every ten minutes". Required (47 CFR 97.119(a): identify every 10 minutes and at the end of the communication; not optional), small, in the two patched binaries: each end sends `SSH_MSG_DEBUG` (text `DE CALL`) at least every 9 minutes, sent also when the link is idle or stalled (queue it ahead of data), and `CALL` in `SSH_MSG_DISCONNECT` on a clean close. A crash or link loss sends no disconnect; the node's session log records the end time. The DEBUG text sits inside binary SSH framing; whether a monitor reading it counts as a publicly documented digital code (97.309, 97.119(b)(3)) must be decided, and the protocol and the none mode must be published. The callsign in the certificate may not be the transmitting station's callsign when a club call, another licensee's station, a portable indicator or a relay in the path is involved: the allow-list model needs a rule for that. Existing `hams-station-id` logging records only forwarded flows, not sessions ending on the node itself, so it is not identification by itself. Other rules not analysed here: control operator and remote control of the node (97.105, 97.109), third-party traffic from the internet reaching RF (97.115), already-encrypted data piped through `exec`, stations outside the US. I read the rules this way; Bruce decides.

**Club and shared calls (decided).** The operator logs in with their own certificate; the station identifies with the configured club call (the callsign the node is licensed under), and the operator callsign from the certificate is written to the session log. So the periodic and closing identification messages carry the station's configured call, not the user certificate's.

## Out of scope and risks

- Port forwarding, SFTP and agents: off; shell and `exec` only.
- Anything typed inside the session (`passwd`, `sudo`, Wi-Fi keys, tokens, `cat` of a private key) is on the air in clear. Disabling password authentication does not cover this; the node banner says so.
- `none` must never be offered on internet-facing links. `Ciphers`, `MACs` and `KexAlgorithms` cannot go in an sshd `Match` block, so run a separate `sshd` instance bound to the RF address and port, with its own config; the client uses a separate profile. Pin the algorithm list on both ends; an in-path downgrade is already blocked by the signed exchange hash covering both KEXINIT messages, the pin guards against a permissive peer.
- Terrapin (CVE-2023-48795): with no cipher state, require `kex-strict-c-v00@openssh.com` and `kex-strict-s-v00@openssh.com` on both ends and abort without them. Rekey well before 2^32 packets; test that rekey cannot renegotiate anything but `none`.
- Boundary: hams_open's `boundary.nft` and `ham_boundary.py` currently drop TCP 22 toward RF and permit only 80 and 8443; this shell needs its own port and an allow rule, and the ordinary encrypted Dropbear on 22 and 2222 needs an inbound block on RF interfaces (replies with source port 22 slip past destination-port rules today). The `none` build must run as a separate instance on its own port bound to the RF address, so a normal encrypted Dropbear can never negotiate `none` and the `none` one can never be reached from the internet.
- Migration: `hams-node-ssh`, `hams-node-enroll` and the owner-key flow are built on Dropbear; the lead option keeps Dropbear and adds the verifier; the PKIX-SSH option replaces it.
- Alternative not taken: a shell over `ham_tls` integrity-only TLS (X.509 already). It avoids SSH patches but needs a new shell protocol on top and client-certificate verification added; SSH keeps the proven shell and auth state machine.
- Expiry and revocation do not end a live session; add a re-check at rekey.
- Cloud KMS and Ed25519 do not matter any more (no new signing key), since the existing X.509 keys are used.
- Nothing here is implemented. Facts about Dropbear, OpenSSH `cipher.c`, russh and the HamWAN and PKIX-SSH findings come from source files and pages read on 2026-12-04 or reported by the coordinator's research (marked above); first step if approved is to read HamWAN's patch, then the Dropbear `none` patch with a loopback test that a MAC failure kills the session and no other cipher is accepted, then the narrow verifier with a DER fuzzer.

## Decisions

Decided by Bruce: stale CRL keeps being used and never locks out (above); club and shared calls (operator logs in with own certificate, station identifies with the club call, operator call logged); CRL fetched from `www.ham` over the hams.com network, never the internet (reliable broadcast is `hams-net-reliable-broadcast-crl-first`); browser path belongs to the web-over-RF to-do; the Dropbear lead (patched `none` from the first KEX plus a narrow RFC 6187 verifier, interoperating with PKIX-SSH clients; second option PKIX-SSH plus a `none` patch where flash allows) is the coordinator's default unless Bruce objects.

Still open for Bruce:

1. Objection to the Dropbear lead, if any (PKIX-SSH needs 2 to 2.5 MB compressed on nodes).
2. The 97.113(a)(4) reading (a signature or MAC is authentication, not obscuring).
