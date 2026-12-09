#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Encrypted, deduplicated, versioned off-site backup of hams1's files and database dumps to
Backblaze B2, using kopia over B2's S3-compatible API.

[@ANCHOR: b2_backup:tool]

What goes up (all of it encrypted on this host before it leaves, so B2 only ever holds ciphertext):
  * hams.com's Odoo filestore (the attachments pgBackRest cannot see);
  * the tenants of ADR 0106 (perens.com, postopen.org, parking) live INSIDE hams_prod: their pages,
    posts and attachments are rows of the hams_prod database and files of the hams_prod filestore,
    so the hams_prod filestore and database sources below already cover them. Nothing here is per
    tenant any more;
  * the RETIRED separate tenant instances (stopped, not yet removed): each spec still in the tenant
    spec directory gets its filestore and a dump of its own database, found at run time, until
    `tenant_ctl.py delete` removes the spec (devbox_tools/tenants_in_odoo_remove_instances.sh). That
    loop is a no-op once the specs are gone;
  * /opt/hams/backups/tenants (optional path source): the per-tenant pg_dump and filestore archives,
    including the final one `tenant_ctl.py delete` takes before it removes an instance, which stays on
    disk and would otherwise exist nowhere else;
  * the static file tree of perens.com (optional path source), the origin of https://perens.com/static/;
  * a logical dump of hams_prod (encrypted pgBackRest remains the primary database backup, the local plaintext
    dump timer is gone; this one is the extra copy that lives outside the PostgreSQL cluster format);
  * /var/lib/hams/qso_recordings (optional path source, hams1 only): the Simulated Band QSO recordings
    (Ogg/Opus plus a .json sidecar each). Bruce's rule: data kept forever is backed up. Only finalised files go up
    (*.tmp in-progress files are ignored), and this source alone is kept FOREVER: its kopia policy keeps every
    snapshot, so nothing in the repository's history of the recordings ever expires;
  * /var/lib/powerdns/pdns.sqlite3 (a "sqlite" source, hams1 only): the DNSSEC keys. `sqlite3 -readonly .dump` goes on a pipe
    into kopia (no staging copy); the restore test loads the stored dump into an empty in-memory database.
  * /var/lib/odoo/hams_crypto.secret (a "files" source, hams1 only): the key zero_sudo uses for encrypted fields in
    hams_prod. Without it a restored database has unreadable encrypted fields. It is read by root and uploaded
    on stdin like a database dump (no copy is staged on disk); `restore-test` brings it back and compares
    its sha256 with the live file. The directory around it (the Odoo home, with the filestore) is NOT a source;
  * the system configuration set (config.json "config_set": true; kind "config", source name system_config): one tar of
    odoo.conf, postgresql, the pgBackRest config, nginx, sudoers, cron, ssh daemon config, systemd units, package list and the
    other config the MANIFEST does not carry (CONFIG_SET_PATHS), with key and credential files left out and secret values
    redacted (CONFIG_SET_EXCLUDE, CONFIG_SET_SECRET_RE). `restore-test` restores it and fails if a secret value is in it;
  * /opt/hams/etc (daemon keys, signer public material, host configuration), with the repository
    password and B2 key file itself excluded: backing up the key to the lock it opens protects nothing.

Subcommands (every one honours --plan, which prints what it would do and runs nothing):
  gen-password  dev box: create the repository password file (refuses to overwrite one)
  init          once: create the repository, apply retention policy, record the password fingerprint
  backup        nightly (--only SOURCE: just that source, for a manual refresh): dump the databases, snapshot every source, apply retention, record status
  restore-test  weekly: verify a sample of stored data, restore random files, the newest few QSO recordings and
                every database dump to a scratch database, compare (recordings: sha256 against the live file), and drop it again
  restore-tenant-archives --dest DIR
                download the newest off-box copy of /opt/hams/backups/tenants into DIR and verify every
                archive set against its MANIFEST.json sha256 (then `tenant_ctl.py restore-test --all
                --backup-root DIR` restores the dump into a scratch database)
  check         daily: fail when the last good backup or restore test is too old (catches a timer
                that never fired, which a failed-unit alert cannot)

Alerting is the existing path: any failure exits non-zero, the systemd unit goes `failed`, and the
pager_duty "Systemd Failed Services Tracker" check turns that into an operator alert.

KEY CUSTODY (see docs/runbooks/b2_backup.md in hams_com): kopia is symmetric, so the host that
writes backups must hold the repository password; that is unavoidable for incremental deduplicated
backup. The password is generated on the dev box, kept in ~/.secrets, printed on paper, and put on
hams1 in a root-only file. This tool never generates, rotates or changes a password on its own: init
records its SHA-256 fingerprint, and every later run refuses to start if the file no longer matches.
"""

import argparse
import dataclasses
import datetime
import fcntl
import fnmatch
import hashlib
import io
import json
import os
import random  # audit-ignore-weak-random: picks which files to spot-check; unpredictability is not a security property
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile

DEFAULT_CONFIG = "/opt/hams/etc/b2_backup/config.json"

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}\Z")
SHA1_NAME_RE = re.compile(r"^[0-9a-f]{40}\Z")
REQUIRED_SECRETS = ("KOPIA_PASSWORD",)
S3_SECRETS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
# Seconds. A nightly job that has not succeeded for 36 hours, or a weekly test for 9 days, has missed a run.
BACKUP_MAX_AGE = 36 * 3600
RESTORE_MAX_AGE = 9 * 24 * 3600
# The per-tenant pg_dump + filestore archives `tenant_ctl.py backup` writes under /opt/hams/backups/tenants/<name>/<stamp>/.
TENANT_ARCHIVES_SOURCE = "tenant_archives"
ARCHIVE_SET_RE = re.compile(r"^\d{8}T\d{6}Z\Z")
# The Simulated Band QSO recordings (hams_shared MANIFEST creates /var/lib/hams/qso_recordings, odoo:odoo 0750). Retained
# forever, written once and renamed from *.tmp when finished, so a finalised file never changes.
RECORDINGS_SOURCE = "qso_recordings"
# kopia's "keep" counts are numbers of snapshots; this is far more snapshots than there will ever be nights.
KEEP_EVERYTHING = 100000
DEFAULT_RECORDINGS_SAMPLE_FILES = 6

# The system configuration set (config.json "config_set": true): one tar stream of the files the MANIFEST does not carry,
# so a rebuilt host does not depend on the local /storage copy. Paths are relative to /. A path missing on a host is
# skipped. /opt/hams/etc (its own source) and the Odoo field-key file (its own source) are NOT repeated here.
# [@ANCHOR: b2_backup:config_set]
CONFIG_SET_SOURCE = "system_config"
CONFIG_SET_PATHS = (
    "opt/hams/systemd", "etc/odoo", "etc/pgbackrest", "etc/postgresql", "etc/nginx", "etc/systemd/system", "etc/hams",
    "etc/letsencrypt/renewal", "etc/redis", "etc/rabbitmq", "etc/wireguard", "etc/ssh/sshd_config", "etc/ssh/sshd_config.d",
    "etc/sudoers", "etc/sudoers.d", "etc/cron.d", "etc/crontab", "var/spool/cron/crontabs", "etc/fstab", "etc/hosts",
    "etc/nftables.conf", "etc/logrotate.d", "usr/local/sbin", "etc/passwd", "etc/group", "etc/subuid", "etc/subgid",
    "var/lib/dpkg/status", "etc/apt/sources.list", "etc/apt/sources.list.d", "opt/hams/src/DEPLOYED_COMMITS",
)
# Never in the set, whatever directory they sit in: key and credential files (matched against the path or the file name).
# etc/shadow, ssh host keys, etc/cloudflared (tunnel credentials), etc/pagerduty (integration key) and the Let's Encrypt
# live/archive keys are simply not in CONFIG_SET_PATHS. The B2 key in the postgresql environment file is excluded here.
CONFIG_SET_EXCLUDE = (
    "etc/postgresql/*/*/environment", "*.key", "*.pem", "*.p12", "*.pfx", "*.keytab", "*.env", "*.password", "*.secret",
    "*.token", "*credentials*", "id_*",
)
# A secret VALUE inside an otherwise wanted config file (odoo.conf admin_passwd/db_password, the pgBackRest
# config repository passphrase and S3 key, WireGuard PrivateKey, redis requirepass) is replaced by <redacted>; the key name stays.
CONFIG_SET_SECRET_RE = re.compile(
    r"^(?![ \t]*password_encryption)([ \t]*[\w.-]*(?:pass|secret|token|s3-key|api_?key|private_?key|preshared_?key)[\w.-]*[ \t]*[=:][ \t]*|"
    r"[ \t]*(?:requirepass|masterauth)[ \t]+)(\S.*)$", re.IGNORECASE | re.MULTILINE)


# [@ANCHOR: b2_backup:b2_backup_config_error_class]
class ConfigError(ValueError):
    pass


# [@ANCHOR: b2_backup:b2_backup_backup_error_class]
class BackupError(RuntimeError):
    pass


# --------------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------------

# [@ANCHOR: b2_backup:b2_backup_config_class]
@dataclasses.dataclass
class Config:
    backend: dict
    env_file: str
    state_dir: str
    kopia: str
    max_upload_bytes_per_sec: int
    max_download_bytes_per_sec: int
    retention: dict
    paths: list            # [{"name":..., "path":..., "exclude":[...], "content_addressed": bool, "optional": bool}]
    files: list            # [{"name":..., "path":..., "optional": bool}]: single files, snapshotted from stdin
    tenant_spec_dir: str
    tenant_data_root: str
    databases: list        # ["hams_prod"]
    pg_prefix: list        # e.g. ["runuser", "-u", "postgres", "--"]; [] when the caller is the DB role
    restore_sample_files: int
    restore_verify_percent: int
    restore_database: bool
    restore_recordings_files: int
    config_set: bool = False   # also snapshot the system configuration set (CONFIG_SET_PATHS) as one tar stream
    config_root: str = "/"     # where the set is read from; only tests change it
    sqlite: list = dataclasses.field(default_factory=list)  # [{"name":..., "path":..., "optional": bool}]: live sqlite files, dumped on a pipe

    @property
    def lock_path(self):
        return os.path.join(self.state_dir, "lock")

    @property
    def fingerprint_path(self):
        return os.path.join(self.state_dir, "password.sha256")

    @property
    def status_path(self):
        return os.path.join(self.state_dir, "backup_status.json")

    @property
    def restore_status_path(self):
        return os.path.join(self.state_dir, "restore_test_status.json")

    @property
    def staging_dir(self):
        return os.path.join(self.state_dir, "staging")

    @property
    def scratch_dir(self):
        return os.path.join(self.state_dir, "restore-scratch")

    @property
    def kopia_config(self):
        return os.path.join(self.state_dir, "repository.config")


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:  # audit-ignore-path
        raw = json.load(f)
    backend = raw.get("backend") or {}
    kind = backend.get("type")
    if kind == "s3":
        for field in ("bucket", "endpoint"):
            if not backend.get(field):
                raise ConfigError(f"backend.{field} is required for an s3 backend")
        if not backend["endpoint"].endswith("backblazeb2.com"):
            raise ConfigError("backend.endpoint must be a Backblaze B2 S3 endpoint (*.backblazeb2.com)")
        # The bucket may be shared with pgBackRest (hams-com-prod-backups: /hams_prod and /hams_prod_enc), so
        # kopia must live under its own prefix and never touch those.
        prefix = backend.get("prefix", "")
        if not prefix or not prefix.endswith("/") or prefix.startswith("/"):
            raise ConfigError("backend.prefix is required for an s3 backend (e.g. 'files/'): it keeps kopia's blobs "
                              "apart from anything else in the bucket")
        if prefix.startswith("hams_prod"):
            raise ConfigError(f"backend.prefix {prefix!r} collides with pgBackRest's repository prefixes")
    elif kind == "filesystem":
        if not backend.get("path"):
            raise ConfigError("backend.path is required for a filesystem backend")
    else:
        raise ConfigError("backend.type must be 's3' or 'filesystem'")
    retention = {"daily": 14, "weekly": 8, "monthly": 12}
    retention.update(raw.get("retention") or {})
    databases = list(raw.get("databases", ["hams_prod"]))
    for name in databases:
        if not NAME_RE.match(name):
            raise ConfigError(f"unsafe database name {name!r}")
    paths = []
    seen = set()
    for item in raw.get("paths", []):
        if not NAME_RE.match(item.get("name", "")) or not os.path.isabs(item.get("path", "")):
            raise ConfigError(f"path source needs a lower-case name and an absolute path: {item!r}")
        if item["name"] in seen:
            raise ConfigError(f"duplicate source name {item['name']}")
        seen.add(item["name"])
        paths.append({"name": item["name"], "path": item["path"],
                      "exclude": list(item.get("exclude", [])),
                      "content_addressed": bool(item.get("content_addressed", False)),
                      "optional": bool(item.get("optional", False)),
                      "keep_forever": bool(item.get("keep_forever", False))})
    files = []
    for item in raw.get("files", []):
        if not NAME_RE.match(item.get("name", "")) or not os.path.isabs(item.get("path", "")):
            raise ConfigError(f"file source needs a lower-case name and an absolute path: {item!r}")
        if item["name"] in seen:
            raise ConfigError(f"duplicate source name {item['name']}")
        seen.add(item["name"])
        files.append({"name": item["name"], "path": item["path"], "optional": bool(item.get("optional", False))})
    sqlite = []
    for item in raw.get("sqlite", []):
        if not NAME_RE.match(item.get("name", "")) or not os.path.isabs(item.get("path", "")):
            raise ConfigError(f"sqlite source needs a lower-case name and an absolute path: {item!r}")
        if item["name"] in seen:
            raise ConfigError(f"duplicate source name {item['name']}")
        seen.add(item["name"])
        sqlite.append({"name": item["name"], "path": item["path"], "optional": bool(item.get("optional", False))})
    restore = raw.get("restore_test", {})
    return Config(
        backend=backend,
        env_file=raw.get("env_file", "/opt/hams/etc/b2_backup/b2_backup.env"),
        state_dir=raw.get("state_dir", "/var/lib/hams-b2-backup"),
        kopia=raw.get("kopia", "kopia"),
        max_upload_bytes_per_sec=int(raw.get("max_upload_bytes_per_sec", 5_000_000)),
        max_download_bytes_per_sec=int(raw.get("max_download_bytes_per_sec", 10_000_000)),
        retention=retention,
        paths=paths,
        files=files,
        sqlite=sqlite,
        tenant_spec_dir=raw.get("tenant_spec_dir", "/opt/hams/etc/tenants.d"),
        tenant_data_root=raw.get("tenant_data_root", "/var/lib/hams-tenants"),
        databases=databases,
        pg_prefix=list(raw.get("pg_prefix", [])),
        restore_sample_files=int(restore.get("sample_files", 20)),
        restore_verify_percent=int(restore.get("verify_percent", 1)),
        restore_database=bool(restore.get("database", True)),
        restore_recordings_files=int(restore.get("recordings_files", DEFAULT_RECORDINGS_SAMPLE_FILES)),
        config_set=bool(raw.get("config_set", False)),
        config_root=raw.get("config_root", "/"),
    )


def load_env_file(path):
    """KEY=VALUE lines (what systemd's EnvironmentFile accepts). The values are secrets and are only
    ever passed to kopia through its environment, never on a command line."""
    values = {}
    with open(path, "r", encoding="utf-8") as f:  # audit-ignore-path
        for line in f.read().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.partition("=")
            if not sep:
                raise ConfigError(f"{path}: line without '='")
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def required_secret_names(cfg):
    return REQUIRED_SECRETS + (S3_SECRETS if cfg.backend["type"] == "s3" else ())


def fingerprint(password):
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------------------------
# Sources
# --------------------------------------------------------------------------------------------

# [@ANCHOR: b2_backup:b2_backup_source_class]
@dataclasses.dataclass(frozen=True)
class Source:
    name: str          # stable key; the snapshot's virtual path derives from it
    kind: str          # "path", "file", "config" (the system configuration set as a tar stream), "sqlite" or "db"
    path: str = ""     # for "path", "file" and "sqlite"
    database: str = ""  # for "db"
    exclude: tuple = ()
    content_addressed: bool = False

    @property
    def snapshot_path(self):
        """Where kopia records this source. A database dump has no real directory, so it gets a
        stable virtual one; the same name every night is what makes it a versioned series."""
        if self.kind == "path":
            return self.path
        if self.kind == "file":
            return f"/hams-b2-virtual/file/{self.name}"
        if self.kind == "config":
            return f"/hams-b2-virtual/config/{self.name}"
        if self.kind == "sqlite":
            return f"/hams-b2-virtual/sqlite/{self.name}"
        return f"/hams-b2-virtual/db/{self.database}"


def discover_tenants(cfg):
    """Names from every *.json spec in the tenant spec directory: the retired separate tenant
    instances (ADR 0106 moved the tenants into hams_prod, whose own sources cover them). A missing
    directory means none are left; a spec that cannot be read is an error, never a silent gap."""
    try:
        entries = sorted(os.listdir(cfg.tenant_spec_dir))
    except FileNotFoundError:
        return []
    names = []
    for entry in entries:
        if not entry.endswith(".json"):
            continue
        with open(os.path.join(cfg.tenant_spec_dir, entry), "r", encoding="utf-8") as f:  # audit-ignore-path
            name = json.load(f).get("name", "")
        if not NAME_RE.match(name):
            raise ConfigError(f"tenant spec {entry} has no valid name")
        names.append(name)
    return names


def build_sources(cfg):
    sources = []
    for item in cfg.paths:
        # "optional": a directory that exists on some hosts only (the retired instances' archives, the static
        # tree). Absent means skipped with a notice. A directory that is not optional and is missing still
        # fails the night's backup, which is how a silent gap is avoided.
        if item["optional"] and not os.path.isdir(item["path"]):
            print(f"note: optional source {item['name']} skipped, {item['path']} does not exist", file=sys.stderr)
            continue
        sources.append(Source(name=item["name"], kind="path", path=item["path"],
                              exclude=tuple(item["exclude"]),
                              content_addressed=item["content_addressed"]))
    for item in cfg.files:
        if item["optional"] and not os.path.isfile(item["path"]):
            print(f"note: optional source {item['name']} skipped, {item['path']} does not exist", file=sys.stderr)
            continue
        sources.append(Source(name=item["name"], kind="file", path=item["path"]))
    for item in cfg.sqlite:
        if item["optional"] and not os.path.isfile(item["path"]):
            print(f"note: optional source {item['name']} skipped, {item['path']} does not exist", file=sys.stderr)
            continue
        sources.append(Source(name=item["name"], kind="sqlite", path=item["path"]))
    if cfg.config_set:
        sources.append(Source(name=CONFIG_SET_SOURCE, kind="config", path=cfg.config_root))
    for name in discover_tenants(cfg):
        sources.append(Source(
            name=f"tenant_{name}_filestore", kind="path",
            path=os.path.join(cfg.tenant_data_root, name, "filestore", name),
            content_addressed=True))
        sources.append(Source(name=f"db_{name}", kind="db", database=name))
    for name in cfg.databases:
        sources.append(Source(name=f"db_{name}", kind="db", database=name))
    names = [s.name for s in sources]
    duplicates = {n for n in names if names.count(n) > 1}
    if duplicates:
        raise ConfigError(f"duplicate sources: {sorted(duplicates)}")
    return sources


# --------------------------------------------------------------------------------------------
# Running things
# --------------------------------------------------------------------------------------------

# [@ANCHOR: b2_backup:b2_backup_runner_class]
class Runner:
    """Runs commands, or in plan mode only announces them. Nothing is a stand-in: the plan prints the
    exact argv the real run would execute (no secret is ever on an argv)."""

    def __init__(self, plan=False, out=None):
        self.plan = plan
        self.out = out or sys.stdout

    def say(self, text):
        print(text, file=self.out, flush=True)

    def run(self, argv, env=None, stdout=None, stdin=None, capture=False, check=True):
        if self.plan:
            self.say("PLAN run: " + " ".join(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")
        proc = subprocess.run(argv, env=env, stdout=stdout if stdout is not None else (
            subprocess.PIPE if capture else None), stdin=stdin, stderr=subprocess.PIPE if capture else None,
            text=bool(capture) and stdout is None, check=False)
        if check and proc.returncode != 0:
            detail = (proc.stderr or "").strip()[-400:] if capture else ""
            raise BackupError(f"{' '.join(argv[:3])} failed with exit code {proc.returncode} {detail}".strip())
        return proc


def kopia_env(cfg, secrets_map):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "HOME", "TMPDIR")}
    env.update(secrets_map)
    env.update({
        "KOPIA_CONFIG_PATH": cfg.kopia_config,
        "KOPIA_CACHE_DIRECTORY": os.path.join(cfg.state_dir, "cache"),
        "KOPIA_LOG_DIR": os.path.join(cfg.state_dir, "logs"),
        "KOPIA_CHECK_FOR_UPDATES": "false",
        "KOPIA_PERSIST_CREDENTIALS_ON_CONNECT": "false",
        # Two cores at most for the Go runtime, on top of the unit's CPU quota.
        "GOMAXPROCS": "2",
    })
    return env


def backend_args(cfg):
    b = cfg.backend
    if b["type"] == "s3":
        args = ["s3", f"--bucket={b['bucket']}", f"--endpoint={b['endpoint']}"]
        if b.get("region"):
            args.append(f"--region={b['region']}")
        if b.get("prefix"):
            args.append(f"--prefix={b['prefix']}")
        return args
    return ["filesystem", f"--path={b['path']}"]


def repo_create_argv(cfg):
    args = [cfg.kopia, "repository", "create"] + backend_args(cfg) + ["--no-persist-credentials"]
    return args + retention_lock_args(cfg)


def retention_lock_args(cfg):
    """Optional B2 Object Lock on the repository blobs. Only for a bucket created with Object Lock
    enabled; kopia then needs the lock period at create time and extends it during maintenance."""
    lock = cfg.backend.get("object_lock")
    if not lock:
        return []
    return [f"--retention-mode={lock['mode']}", f"--retention-period={lock['period']}"]


def repo_connect_argv(cfg, readonly=False):
    args = [cfg.kopia, "repository", "connect"] + backend_args(cfg) + [
        "--no-persist-credentials",
        f"--max-upload-speed={cfg.max_upload_bytes_per_sec}",
        f"--max-download-speed={cfg.max_download_bytes_per_sec}",
    ]
    if readonly:
        args.append("--readonly")
    return args


def global_policy_argv(cfg):
    r = cfg.retention
    return [cfg.kopia, "policy", "set", "--global",
            f"--keep-daily={r['daily']}", f"--keep-weekly={r['weekly']}", f"--keep-monthly={r['monthly']}",
            "--keep-annual=0", "--keep-hourly=0", "--keep-latest=1",
            "--compression=zstd"]


def keep_forever_policy_argv(cfg, path):
    """A per-source policy that expires nothing. The global policy (14 daily, 8 weekly, 12 monthly) would drop old
    snapshots, which for a source that is never deleted from disk loses nothing UNLESS a file is later removed or
    damaged on the host: then its only surviving copy would age out of history. A source kept forever sets every keep
    count so high that no snapshot is ever a candidate for expiry. Nothing here deletes anything."""
    n = str(KEEP_EVERYTHING)
    return [cfg.kopia, "policy", "set", path,
            f"--keep-latest={n}", f"--keep-hourly={n}", f"--keep-daily={n}",
            f"--keep-weekly={n}", f"--keep-monthly={n}", f"--keep-annual={n}"]


def snapshot_argv(cfg, source, stdin_file=None):
    args = [cfg.kopia, "snapshot", "create", "--parallel=1", "--no-send-snapshot-report"]
    if stdin_file:
        args.append(f"--stdin-file={stdin_file}")
    return args + [source.snapshot_path]


# --------------------------------------------------------------------------------------------
# Shared plumbing
# --------------------------------------------------------------------------------------------

def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def ensure_dirs(cfg, runner):
    for path in (cfg.state_dir, os.path.join(cfg.state_dir, "cache"), os.path.join(cfg.state_dir, "logs")):
        if runner.plan:
            runner.say(f"PLAN mkdir -m 700 {path}")
        else:
            os.makedirs(path, mode=0o700, exist_ok=True)


# [@ANCHOR: b2_backup:b2_backup__lock_class]
class _Lock:
    def __init__(self, cfg, runner):
        self.cfg, self.runner, self.handle = cfg, runner, None

    def __enter__(self):
        if self.runner.plan:
            return self
        self.handle = open(self.cfg.lock_path, "w", encoding="utf-8")  # audit-ignore-path
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.handle.close()
            raise BackupError("another b2_backup run holds the lock; a backup is still in progress") from None
        return self

    def __exit__(self, *exc):
        if self.handle:
            self.handle.close()


def load_secrets(cfg, runner):
    if runner.plan and not os.path.exists(cfg.env_file):
        runner.say(f"PLAN read secrets from {cfg.env_file} (not present on this host; "
                   f"needs {', '.join(required_secret_names(cfg))})")
        return {name: "" for name in required_secret_names(cfg)}
    values = load_env_file(cfg.env_file)
    missing = [n for n in required_secret_names(cfg) if not values.get(n)]
    if missing:
        raise ConfigError(f"{cfg.env_file} lacks {', '.join(missing)}")
    return {n: values[n] for n in required_secret_names(cfg)}


# [@ANCHOR: b2_backup:password_fingerprint]
def check_fingerprint(cfg, secrets_map, runner):
    """The repository password is never rotated silently: a file that differs from the one init
    recorded stops every run until a human has looked."""
    if runner.plan:
        runner.say(f"PLAN compare sha256(KOPIA_PASSWORD) with {cfg.fingerprint_path}")
        return
    try:
        with open(cfg.fingerprint_path, "r", encoding="utf-8") as f:  # audit-ignore-path
            recorded = f.read().strip()
    except FileNotFoundError:
        raise BackupError(f"{cfg.fingerprint_path} is missing: run `b2_backup.py init` first") from None
    if recorded != fingerprint(secrets_map["KOPIA_PASSWORD"]):
        raise BackupError(
            "the repository password in the environment file differs from the one recorded at init "
            f"({cfg.fingerprint_path}). Refusing to run: restore the original password from the "
            "printed copy; do not rotate it by editing this file")


def connect(cfg, env, runner):
    runner.run(repo_connect_argv(cfg), env=env, capture=True)


def apply_policies(cfg, env, runner):
    runner.run(global_policy_argv(cfg), env=env, capture=True)
    for item in cfg.paths:
        if item["keep_forever"]:
            runner.run(keep_forever_policy_argv(cfg, item["path"]), env=env, capture=True)
        for pattern in item["exclude"]:
            runner.run([cfg.kopia, "policy", "set", item["path"], f"--add-ignore={pattern}"], env=env, capture=True)


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:  # audit-ignore-path
        json.dump(data, f, indent=2, sort_keys=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def read_json(path):
    with open(path, "r", encoding="utf-8") as f:  # audit-ignore-path
        return json.load(f)


# --------------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------------

def cmd_gen_password(args, runner):
    out = os.path.expanduser(args.out)
    if runner.plan:
        runner.say(f"PLAN write a new 48-byte random password to {out} (mode 0600; refuses if it exists)")
        return 0
    if os.path.exists(out):
        raise BackupError(f"{out} exists. This tool never replaces a repository password.")
    password = secrets.token_urlsafe(48)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(password + "\n")
    print(f"wrote {out}; fingerprint {fingerprint(password)[:12]}. Print it and store the copies; "
          "the value is not shown here.")
    return 0


# [@ANCHOR: b2_backup:init]
def cmd_init(cfg, runner):
    ensure_dirs(cfg, runner)
    secrets_map = load_secrets(cfg, runner)
    env = kopia_env(cfg, secrets_map)
    with _Lock(cfg, runner):
        if not runner.plan and os.path.exists(cfg.fingerprint_path):
            raise BackupError(f"{cfg.fingerprint_path} exists: already initialised (never re-run init to rotate)")
        runner.run(repo_create_argv(cfg), env=env, capture=True)
        connect(cfg, env, runner)
        apply_policies(cfg, env, runner)
        if runner.plan:
            runner.say(f"PLAN record sha256(KOPIA_PASSWORD) in {cfg.fingerprint_path}")
        else:
            with open(cfg.fingerprint_path, "w", encoding="utf-8") as f:  # audit-ignore-path
                f.write(fingerprint(secrets_map["KOPIA_PASSWORD"]) + "\n")
            os.chmod(cfg.fingerprint_path, 0o600)
    return 0


def dump_database(cfg, source, runner):
    """pg_dump -Fc -Z0 into a root-only staging file (uncompressed custom format, so kopia can
    deduplicate and compress it), then `pg_restore --list` proves the file is readable before it is
    uploaded. Returns the staging directory, which holds exactly one file."""
    directory = os.path.join(cfg.staging_dir, source.name)
    target = os.path.join(directory, f"{source.database}.dump")
    dump_argv = cfg.pg_prefix + ["pg_dump", "-Fc", "-Z", "0", source.database]
    if runner.plan:
        runner.say(f"PLAN {' '.join(dump_argv)} > {target}; pg_restore --list {target}")
        return directory
    shutil.rmtree(directory, ignore_errors=True)
    os.makedirs(directory, mode=0o700)
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            runner.run(dump_argv, stdout=f)
        with open(target, "rb") as f:  # audit-ignore-path
            runner.run(["pg_restore", "--list"], stdin=f, stdout=subprocess.DEVNULL)
    except (BackupError, OSError):
        shutil.rmtree(directory, ignore_errors=True)  # snapshot_source's cleanup only runs once this returns
        raise
    return directory


def _config_excluded(rel):
    return any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(rel), pat) for pat in CONFIG_SET_EXCLUDE)


def redact_secrets(text):
    """The text with the value of every secret-looking setting replaced by <redacted>."""
    return CONFIG_SET_SECRET_RE.sub(lambda m: m.group(1) + "<redacted>", text)


# [@ANCHOR: b2_backup:config_set_tar]
def write_config_tar(out, root="/", paths=CONFIG_SET_PATHS):
    """Writes the system configuration set under `root` to the open binary file `out` as a tar; returns the member names.
    Files matching CONFIG_SET_EXCLUDE are left out and secret values inside the others are redacted, so no key,
    passphrase or credential reaches the repository. Only plain files, directories and symlinks are stored."""
    names = []
    with tarfile.open(fileobj=out, mode="w") as tar:
        def add(rel):
            if _config_excluded(rel):
                return
            full = os.path.join(root, rel)
            info = tar.gettarinfo(full, arcname=rel)
            if info is None:
                return
            if info.isreg():
                with open(full, "rb") as f:  # audit-ignore-path
                    data = f.read()
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    text = None  # not text: stored as is
                if text is not None:
                    data = redact_secrets(text).encode("utf-8")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            elif info.isdir() or info.issym():
                tar.addfile(info)
                if info.isdir():
                    for child in sorted(os.listdir(full)):
                        add(os.path.join(rel, child))
            else:
                return
            names.append(rel)
        for rel in paths:
            if os.path.lexists(os.path.join(root, rel)):
                add(rel)
    return names


def snapshot_source(cfg, env, source, runner):
    """One kopia snapshot of one source. Returns the snapshot id, or None in plan mode."""
    if source.kind == "path":
        if not runner.plan and not os.path.isdir(source.path):
            raise BackupError(f"source directory {source.path} does not exist")
        runner.run(snapshot_argv(cfg, source), env=env, capture=True)
    elif source.kind == "file":
        # The file goes to kopia on stdin: no copy of a secret is ever staged on disk.
        name = os.path.basename(source.path)
        if runner.plan:
            runner.say(f"PLAN {' '.join(snapshot_argv(cfg, source, stdin_file=name))} < {source.path}")
        else:
            try:
                handle = open(source.path, "rb")  # audit-ignore-path
            except OSError as exc:
                raise BackupError(f"source file {source.path} cannot be read: {exc}") from None
            with handle as f:
                runner.run(snapshot_argv(cfg, source, stdin_file=name), env=env, stdin=f, capture=True)
    elif source.kind == "sqlite":
        # The live file is dumped as SQL on a pipe straight into kopia: no staging copy of the keys it holds.
        argv = snapshot_argv(cfg, source, stdin_file=source.name + ".sql")
        dump = ["sqlite3", "-readonly", source.path, ".dump"]
        if runner.plan:
            runner.say(f"PLAN {' '.join(dump)} | {' '.join(argv)}")
        else:
            with subprocess.Popen(dump, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:  # audit-ignore-path
                try:
                    runner.run(argv, env=env, stdin=proc.stdout, capture=True)
                finally:
                    proc.stdout.close()
                    err = proc.stderr.read()
            if proc.returncode != 0:
                raise BackupError(f"sqlite3 .dump of {source.name} failed with exit code {proc.returncode} "
                                  f"{err.decode(errors='replace').strip()[-400:]}")
    elif source.kind == "config":
        # One redacted tar of the configuration set on stdin, from an anonymous temporary file (never a named copy on disk).
        argv = snapshot_argv(cfg, source, stdin_file=CONFIG_SET_SOURCE + ".tar")
        if runner.plan:
            runner.say(f"PLAN {' '.join(argv)} < tar of {len(CONFIG_SET_PATHS)} configuration paths under {source.path}")
        else:
            with tempfile.TemporaryFile(dir=cfg.state_dir) as tmp:
                write_config_tar(tmp, root=source.path)
                tmp.seek(0)
                runner.run(argv, env=env, stdin=tmp, capture=True)
    else:
        directory = dump_database(cfg, source, runner)
        try:
            dump_file = os.path.join(directory, f"{source.database}.dump")
            if runner.plan:
                runner.say(f"PLAN {' '.join(snapshot_argv(cfg, source, stdin_file=source.database + '.dump'))} "
                           f"< {dump_file}")
            else:
                with open(dump_file, "rb") as f:  # audit-ignore-path
                    runner.run(snapshot_argv(cfg, source, stdin_file=f"{source.database}.dump"),
                               env=env, stdin=f, capture=True)
        finally:
            if not runner.plan:
                shutil.rmtree(directory, ignore_errors=True)
    if runner.plan:
        return None
    return latest_snapshot(cfg, env, source, runner)


def list_snapshots(cfg, env, source, runner):
    proc = runner.run([cfg.kopia, "snapshot", "list", source.snapshot_path, "--json"], env=env, capture=True)
    return json.loads(proc.stdout or "[]")


def latest_snapshot(cfg, env, source, runner):
    snaps = list_snapshots(cfg, env, source, runner)
    if not snaps:
        raise BackupError(f"no snapshot exists for {source.name} after the backup")
    return sorted(snaps, key=lambda s: s["startTime"])[-1]


def newest_archive_set(root):
    """The newest `<UTC stamp>` directory under root/<tenant>/ , or None when there is none (or no root)."""
    newest = None
    try:
        tenants = sorted(os.listdir(root))
    except OSError:
        return None
    for tenant in tenants:
        try:
            names = os.listdir(os.path.join(root, tenant))
        except OSError:
            continue
        for name in names:
            if ARCHIVE_SET_RE.match(name) and (newest is None or name > newest):
                newest = name
    return newest


def archive_stamp_age_hours(stamp, now):
    when = datetime.datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=datetime.timezone.utc)
    return (now - when).total_seconds() / 3600


def verify_archive_sets(root):
    """Checks every archive set under root against the sha256 values in its own MANIFEST.json (the format
    tenant_lib.backup_tenant writes). Returns (sets_checked, files_checked, problems)."""
    sets = files = 0
    problems = []
    for tenant in sorted(os.listdir(root)):
        for stamp in sorted(os.listdir(os.path.join(root, tenant))):
            directory = os.path.join(root, tenant, stamp)
            if not ARCHIVE_SET_RE.match(stamp) or not os.path.isdir(directory):
                continue
            sets += 1
            try:
                with open(os.path.join(directory, "MANIFEST.json"), "r", encoding="utf-8") as f:  # audit-ignore-path
                    manifest = json.load(f)
            except (OSError, ValueError) as exc:
                problems.append(f"{tenant}/{stamp}: MANIFEST.json unreadable ({exc})")
                continue
            if not manifest.get("files"):
                problems.append(f"{tenant}/{stamp}: MANIFEST.json lists no files")
            for filename, info in manifest.get("files", {}).items():
                path = os.path.join(directory, filename)
                if not os.path.isfile(path):
                    problems.append(f"{tenant}/{stamp}/{filename}: missing")
                elif sha256_file(path) != info.get("sha256"):
                    problems.append(f"{tenant}/{stamp}/{filename}: checksum mismatch")
                else:
                    files += 1
    return sets, files, problems


def restore_tenant_archives(cfg, env, source, snap, runner, dest):
    """Restores the whole tenant_archives snapshot from the off-box repository into `dest` (which must
    not exist) and checks every archive set against its own checksums. This is the download + checksum
    half of the proof that the off-site copy is usable; `tenant_ctl.py restore-test --backup-root DEST`
    is the other half (it restores the dump into a scratch database)."""
    if runner.plan:
        runner.say(f"PLAN kopia restore <latest {source.name} snapshot> {dest}; check every MANIFEST.json sha256")
        return {"source": source.name, "sets": 0, "files": 0}
    if os.path.exists(dest):
        raise BackupError(f"{dest} already exists; restore into a new directory")
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    runner.run([cfg.kopia, "restore", snap["rootEntry"]["obj"], dest], env=env, capture=True)
    sets, files, problems = verify_archive_sets(dest)
    if sets == 0:
        problems.append("the snapshot holds no archive set")
    if problems:
        raise BackupError(f"{source.name}: restored copy is bad: " + "; ".join(problems[:5]))
    newest = newest_archive_set(dest)
    return {"source": source.name, "sets": sets, "files": files, "newest_set": newest}


# [@ANCHOR: b2_backup:backup]
def cmd_backup(cfg, runner, only=None):
    ensure_dirs(cfg, runner)
    secrets_map = load_secrets(cfg, runner)
    env = kopia_env(cfg, secrets_map)
    started = now_utc()
    results = []
    with _Lock(cfg, runner):
        check_fingerprint(cfg, secrets_map, runner)
        connect(cfg, env, runner)
        apply_policies(cfg, env, runner)
        sources = build_sources(cfg)
        if only:
            sources = [s for s in sources if s.name in only]
            if not sources:
                raise BackupError(f"--only names no configured source: {', '.join(only)}")
        for source in sources:
            entry = {"source": source.name, "ok": False}
            try:
                if source.name == TENANT_ARCHIVES_SOURCE:
                    # Recorded BEFORE the snapshot, so the snapshot is guaranteed to hold at least this set:
                    # `check` and the readiness check compare it with what is on disk now.
                    entry["newest_archive_set"] = newest_archive_set(source.path)
                snap = snapshot_source(cfg, env, source, runner)
                entry["ok"] = True
                if snap:
                    entry["snapshot_id"] = snap["id"]
                    entry["snapshot_time"] = snap.get("startTime")
                    entry["bytes"] = snap.get("stats", {}).get("totalSize", 0)
                    entry["errors"] = snap.get("stats", {}).get("errorCount", 0)
                    if entry["errors"]:
                        entry["ok"] = False
                        entry["error"] = f"{entry['errors']} file errors in the snapshot"
            except (BackupError, OSError, ConfigError, ValueError) as exc:  # ValueError: kopia's `snapshot list --json` was not JSON
                entry["error"] = str(exc)
            entry["finished"] = now_utc().isoformat()
            results.append(entry)
        if runner.plan:
            runner.say(f"PLAN write {cfg.status_path}; exit non-zero if any of {len(sources)} sources failed")
            return 0
    failed = [r for r in results if not r["ok"]]
    status = {"started": started.isoformat(), "finished": now_utc().isoformat(),
              "ok": not failed, "sources": results}
    if only:
        # A partial run (e.g. `backup --only tenant_archives` after a manual tenant backup) refreshes just those
        # sources' entries. It never advances the top-level "finished"/"ok" that `check` trusts for the whole night.
        try:
            previous = read_json(cfg.status_path)
        except (FileNotFoundError, ValueError):
            previous = None
        if previous is None:
            status["ok"] = False
            status["partial"] = True
        else:
            kept = [r for r in previous.get("sources", []) if r["source"] not in only]
            status = dict(previous, sources=kept + results,
                          ok=previous.get("ok", False) and not failed)
    write_json(cfg.status_path, status)
    for r in results:
        print(f"{'ok  ' if r['ok'] else 'FAIL'} {r['source']} {r.get('snapshot_id', '')} {r.get('error', '')}".rstrip())
    if failed:
        raise BackupError(f"{len(failed)} of {len(results)} sources failed: {', '.join(r['source'] for r in failed)}")
    return 0


def _relative_files(cfg, env, root_object, runner):
    proc = runner.run([cfg.kopia, "ls", "-r", root_object], env=env, capture=True)
    files = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line and not line.endswith("/") and line.startswith(root_object + "/"):
            files.append(line[len(root_object) + 1:])
    return files


def sha1_file(path):
    # burn-ignore-legacy-protocol-hash: Odoo's filestore format names every object by the SHA-1 of its
    # content; this reproduces that existing format to check a restored file, it is not our own choice.
    h = hashlib.sha1()  # burn-ignore-legacy-protocol-hash
    with open(path, "rb") as f:  # audit-ignore-path
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:  # audit-ignore-path
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def restore_sample(cfg, env, source, snap, rng, runner, scratch):
    """Restores up to restore_sample_files random files of one snapshot and checks each. A
    content-addressed store (Odoo's filestore) names every file by the SHA-1 of its content, so the
    check needs no live copy. Other sources are compared with the live file when it has not
    changed since the snapshot; files that changed legitimately are counted, not failed."""
    root = snap["rootEntry"]["obj"]
    files = _relative_files(cfg, env, root, runner)
    if not files:
        raise BackupError(f"{source.name}: the snapshot lists no files")
    if source.content_addressed:
        # Odoo's filestore/checklist/ holds garbage-collection bookkeeping named after an attachment's SHA-1 but
        # not containing it, so it cannot be checked by name. Sample only the real content-addressed objects.
        objects = [f for f in files if SHA1_NAME_RE.match(os.path.basename(f)) and not f.startswith("checklist/")]
        files = objects or files
    picks =rng.sample(files, min(cfg.restore_sample_files, len(files)))
    checked = changed = 0
    for index, rel in enumerate(picks):
        target = os.path.join(scratch, f"{source.name}-{index}")
        runner.run([cfg.kopia, "restore", f"{root}/{rel}", target], env=env, capture=True)
        if os.path.islink(target):
            # kopia restores a symlink as a symlink (e.g. letsencrypt's live/privkey.pem); it has no content of
            # its own to compare, so it is neither verified nor a failure.
            os.unlink(target)
            continue
        if not os.path.isfile(target):
            raise BackupError(f"{source.name}: {rel} did not restore as a file")
        if source.content_addressed:
            if SHA1_NAME_RE.match(os.path.basename(rel)):
                if sha1_file(target) != os.path.basename(rel):
                    raise BackupError(f"{source.name}: {rel} restored with the wrong content")
                checked += 1
                continue
        live = os.path.join(source.path, rel)
        if os.path.isfile(live) and os.path.getsize(live) == os.path.getsize(target):
            if sha256_file(live) != sha256_file(target):
                changed += 1
            else:
                checked += 1
        else:
            changed += 1
    if checked == 0:
        raise BackupError(f"{source.name}: none of {len(picks)} sampled files could be verified")
    return {"source": source.name, "sampled": len(picks), "verified": checked, "changed_since": changed}


# [@ANCHOR: b2_backup:restore_recordings]
def restore_recordings(cfg, env, source, snap, runner, scratch):
    """Restores the NEWEST few finalised recordings of the latest snapshot into scratch and compares their sha256 with
    the live files. Recordings are written once and never change, so a differing checksum is a real failure, not drift.
    A file removed from the live directory since the snapshot is counted (the backup is the surviving copy) and one
    modified after the snapshot started is counted too. Only checksums are compared and reported: no recording is
    opened, decoded or played, and no content or name beyond a count reaches the output. An empty recordings directory
    is not a failure (recording may not have produced a file yet)."""
    root = snap["rootEntry"]["obj"]
    files = [f for f in _relative_files(cfg, env, root, runner) if not f.endswith(".tmp")]
    if not files:
        return {"source": source.name, "sampled": 0, "verified": 0, "missing_live": 0, "changed_since": 0}

    def live_mtime(rel):
        try:
            return os.path.getmtime(os.path.join(source.path, rel))
        except OSError:
            return float("inf")  # gone from the live directory: always sampled, so it is counted
    newest = sorted(files, key=live_mtime, reverse=True)[:max(cfg.restore_recordings_files, 0)]
    started = datetime.datetime.fromisoformat(snap["startTime"].replace("Z", "+00:00")).timestamp()
    verified = missing = changed = 0
    for index, rel in enumerate(newest):
        live = os.path.join(source.path, rel)
        if not os.path.isfile(live):
            missing += 1
            continue
        target = os.path.join(scratch, f"{source.name}-{index}")
        runner.run([cfg.kopia, "restore", f"{root}/{rel}", target], env=env, capture=True)
        if not os.path.isfile(target):
            raise BackupError(f"{source.name}: a sampled recording did not restore as a file")
        if os.path.getmtime(live) > started:
            changed += 1
        elif sha256_file(live) != sha256_file(target):
            raise BackupError(f"{source.name}: a restored recording differs from the live file (sha256 mismatch)")
        else:
            verified += 1
        os.unlink(target)
    if verified == 0 and missing + changed < len(newest):
        raise BackupError(f"{source.name}: none of {len(newest)} sampled recordings could be verified")
    return {"source": source.name, "sampled": len(newest), "verified": verified,
            "missing_live": missing, "changed_since": changed}


def restore_database_test(cfg, env, source, snap, runner, scratch):
    """Restores the newest dump of one database into a scratch database, counts its tables, drops it."""
    root = snap["rootEntry"]["obj"]
    target = os.path.join(scratch, f"{source.database}.dump")
    runner.run([cfg.kopia, "restore", f"{root}/{source.database}.dump", target], env=env, capture=True)
    scratch_db = f"b2restoretest_{source.database}"[:60]
    pg = cfg.pg_prefix
    runner.run(pg + ["dropdb", "--if-exists", scratch_db])
    runner.run(pg + ["createdb", "-T", "template0", scratch_db])
    try:
        with open(target, "rb") as f:  # audit-ignore-path
            runner.run(pg + ["pg_restore", "--no-owner", "--no-privileges", "--exit-on-error", "-d", scratch_db],
                       stdin=f)
        proc = runner.run(pg + ["psql", "-At", "-d", scratch_db, "-c",
                                "select count(*) from information_schema.tables where table_schema='public'"],
                          capture=True)
        tables = int(proc.stdout.strip() or 0)
        if tables == 0:
            raise BackupError(f"{source.database}: the restored dump has no tables")
        return {"database": source.database, "tables": tables}
    finally:
        runner.run(pg + ["dropdb", "--if-exists", scratch_db], check=False)


# [@ANCHOR: b2_backup:restore_file]
def restore_file_test(cfg, env, source, snap, runner, scratch):
    """Restores the newest copy of a single-file source and compares its sha256 with the live file. The file
    is deleted with the scratch directory; its content never reaches a log or the status file (only the name)."""
    name = os.path.basename(source.path)
    target = os.path.join(scratch, f"file_{source.name}")
    runner.run([cfg.kopia, "restore", f"{snap['rootEntry']['obj']}/{name}", target], env=env, capture=True)

    def digest(path):
        h = hashlib.sha256()
        with open(path, "rb") as f:  # audit-ignore-path
            for block in iter(lambda: f.read(1 << 16), b""):
                h.update(block)
        return h.hexdigest()

    try:
        restored = digest(target)
    except OSError:
        raise BackupError(f"{source.name}: the restore did not produce the file") from None
    try:
        live = digest(source.path)
    except OSError:
        return {"file": source.name, "compared": False}
    if restored != live:
        raise BackupError(f"{source.name}: the restored copy differs from the live file")
    return {"file": source.name, "compared": True}


def restore_sqlite_test(cfg, env, source, snap, runner, scratch):
    """Restores the newest dump of a sqlite source and loads it into an empty in-memory database. Only the name
    and the table count are reported; the dump (it holds keys) is deleted with the scratch directory."""
    target = os.path.join(scratch, f"sqlite_{source.name}.sql")
    runner.run([cfg.kopia, "restore", f"{snap['rootEntry']['obj']}/{source.name}.sql", target], env=env, capture=True)
    db = sqlite3.connect(":memory:")
    try:
        with open(target, "r", encoding="utf-8") as f:  # audit-ignore-path
            db.executescript(f.read())
        tables = db.execute("SELECT count(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0]
    except (OSError, sqlite3.Error, UnicodeDecodeError):
        raise BackupError(f"{source.name}: the restored dump does not load into an empty database") from None
    finally:
        db.close()
    if tables == 0:
        raise BackupError(f"{source.name}: the restored dump holds no tables")
    return {"file": source.name, "tables": tables}


# [@ANCHOR: b2_backup:restore_config_set]
def restore_config_test(cfg, env, source, snap, runner, scratch):
    """Restores the newest configuration tar, checks it lists members and holds no unredacted secret value.
    Names and counts only are reported."""
    target = os.path.join(scratch, f"config_{source.name}")
    runner.run([cfg.kopia, "restore", f"{snap['rootEntry']['obj']}/{CONFIG_SET_SOURCE}.tar", target], env=env, capture=True)
    members = leaks = 0
    try:
        with tarfile.open(target) as tar:
            for member in tar:
                members += 1
                if member.isreg():
                    text = tar.extractfile(member).read().decode("utf-8", "replace")
                    leaks += sum(1 for m in CONFIG_SET_SECRET_RE.finditer(text) if m.group(2) != "<redacted>")
    except (OSError, tarfile.TarError):
        raise BackupError(f"{source.name}: the restore did not produce a readable tar") from None
    if not members:
        raise BackupError(f"{source.name}: the restored configuration tar is empty")
    if leaks:
        raise BackupError(f"{source.name}: {leaks} unredacted secret setting(s) in the snapshot")
    return {"config": source.name, "members": members}


# [@ANCHOR: b2_backup:restore_test]
def cmd_restore_test(cfg, runner, seed=None):
    ensure_dirs(cfg, runner)
    secrets_map = load_secrets(cfg, runner)
    env = kopia_env(cfg, secrets_map)
    rng = random.Random(seed)  # audit-ignore-weak-random: spot-check sampling
    started = now_utc()
    problems, report = [], {"samples": [], "database": None, "tenant_archives": None, "recordings": None,
                            "files": []}
    with _Lock(cfg, runner):
        check_fingerprint(cfg, secrets_map, runner)
        connect(cfg, env, runner)
        sources = build_sources(cfg)
        scratch = cfg.scratch_dir
        if runner.plan:
            runner.say(f"PLAN kopia snapshot verify --verify-files-percent={cfg.restore_verify_percent}")
        else:
            shutil.rmtree(scratch, ignore_errors=True)
            os.makedirs(scratch, mode=0o700)
        try:
            if not runner.plan:
                runner.run([cfg.kopia, "snapshot", "verify",
                            f"--verify-files-percent={cfg.restore_verify_percent}",
                            "--parallel=1", "--file-parallelism=1"], env=env, capture=True)
            snaps = {}
            for source in sources:
                if runner.plan:
                    runner.say(f"PLAN restore {cfg.restore_sample_files} random files of the latest "
                               f"snapshot of {source.name} to {scratch}, check, delete")
                    continue
                try:
                    snaps[source.name] = latest_snapshot(cfg, env, source, runner)
                except BackupError as exc:
                    problems.append(str(exc))
            for source in sources:
                if source.name == RECORDINGS_SOURCE and source.name in snaps:
                    try:
                        report["recordings"] = restore_recordings(cfg, env, source, snaps[source.name], runner, scratch)
                    except BackupError as exc:
                        problems.append(str(exc))
                elif source.kind == "path" and source.name in snaps and cfg.restore_sample_files > 0:
                    try:
                        report["samples"].append(
                            restore_sample(cfg, env, source, snaps[source.name], rng, runner, scratch))
                    except BackupError as exc:
                        problems.append(str(exc))
            for source in sources:
                if source.name == TENANT_ARCHIVES_SOURCE and source.name in snaps:
                    # The whole off-box copy of the tenant archives, downloaded and checked against the
                    # sha256 values recorded when each archive was made.
                    try:
                        report["tenant_archives"] = restore_tenant_archives(
                            cfg, env, source, snaps[source.name], runner,
                            os.path.join(scratch, "tenant_archives_restore"))
                    except BackupError as exc:
                        problems.append(str(exc))
            for source in sources:
                if source.kind == "file" and source.name in snaps:
                    try:
                        report["files"].append(restore_file_test(cfg, env, source, snaps[source.name], runner, scratch))
                    except BackupError as exc:
                        problems.append(str(exc))
            for source in sources:
                if source.kind == "sqlite" and source.name in snaps:
                    try:
                        report["files"].append(restore_sqlite_test(cfg, env, source, snaps[source.name], runner, scratch))
                    except BackupError as exc:
                        problems.append(str(exc))
            for source in sources:
                if source.kind == "config" and source.name in snaps:
                    try:
                        report["files"].append(restore_config_test(cfg, env, source, snaps[source.name], runner, scratch))
                    except BackupError as exc:
                        problems.append(str(exc))
            db_sources = [s for s in sources if s.kind == "db"]
            if cfg.restore_database and db_sources:
                # Every database dump is restored every week. Rotating one per ISO week left the primary database (the
                # last source) restored only one week in four, while the freshness check only looks for any restore.
                report["databases"] = []
                for chosen in db_sources:
                    if runner.plan:
                        runner.say(f"PLAN restore the latest dump of {chosen.database} into scratch database "
                                   f"b2restoretest_{chosen.database}, count tables, drop it")
                    elif chosen.name in snaps:
                        try:
                            report["databases"].append(restore_database_test(cfg, env, chosen, snaps[chosen.name],
                                                                             runner, scratch))
                        except BackupError as exc:
                            problems.append(str(exc))
                report["database"] = report["databases"][-1] if report["databases"] else None  # the primary, listed last
        except BackupError as exc:
            problems.append(str(exc))
        finally:
            if not runner.plan:
                shutil.rmtree(scratch, ignore_errors=True)
    if runner.plan:
        return 0
    report.update({"started": started.isoformat(), "finished": now_utc().isoformat(),
                   "ok": not problems, "problems": problems})
    write_json(cfg.restore_status_path, report)
    if problems:
        raise BackupError("restore test failed: " + "; ".join(problems))
    print(f"restore test ok: {json.dumps(report['samples'])} database={json.dumps(report['database'])} "
          f"recordings={json.dumps(report['recordings'])}")
    return 0


# [@ANCHOR: b2_backup:restore_tenant_archives]
def cmd_restore_tenant_archives(cfg, runner, dest):
    ensure_dirs(cfg, runner)
    secrets_map = load_secrets(cfg, runner)
    env = kopia_env(cfg, secrets_map)
    with _Lock(cfg, runner):
        check_fingerprint(cfg, secrets_map, runner)
        connect(cfg, env, runner)
        source = next((s for s in build_sources(cfg) if s.name == TENANT_ARCHIVES_SOURCE), None)
        if source is None:
            raise BackupError(f"no {TENANT_ARCHIVES_SOURCE} source is configured or present on this host")
        snap = None if runner.plan else latest_snapshot(cfg, env, source, runner)
        result = restore_tenant_archives(cfg, env, source, snap, runner, dest)
    if not runner.plan:
        print(f"restored {result['sets']} archive sets ({result['files']} files, all checksums match), "
              f"newest {result['newest_set']}, into {dest}")
        print(f"next: tenant_ctl.py restore-test --all --backup-root {dest}")
    return 0


# [@ANCHOR: b2_backup:check]
def cmd_check(cfg, runner, now=None):
    now = now or now_utc()
    problems = []
    for label, path, limit in (("backup", cfg.status_path, BACKUP_MAX_AGE),
                               ("restore test", cfg.restore_status_path, RESTORE_MAX_AGE)):
        if runner.plan:
            runner.say(f"PLAN require a successful {label} recorded in {path} within {limit // 3600} hours")
            continue
        try:
            status = read_json(path)
        except FileNotFoundError:
            problems.append(f"no {label} has ever been recorded ({path})")
            continue
        finished = datetime.datetime.fromisoformat(status["finished"])
        age = (now - finished).total_seconds()
        if not status.get("ok"):
            problems.append(f"the last {label} failed ({finished.isoformat()})")
        elif age > limit:
            problems.append(f"the last good {label} is {age / 3600:.0f} hours old (limit {limit // 3600})")
    problems.extend(tenant_archive_problems(cfg, runner, now))
    if problems:
        raise BackupError("; ".join(problems))
    return 0


# [@ANCHOR: b2_backup:tenant_archive_freshness]
def tenant_archive_problems(cfg, runner, now):
    """Is the newest tenant archive set already off-box? The nightly tenant backup (03:10) writes a set, the
    nightly kopia run (03:45) uploads it. A set still missing from the repository 36 hours after it was made
    means the upload did not happen, which a green "last backup" cannot show when the tenant_archives
    source was skipped or failed."""
    items = [i for i in cfg.paths if i["name"] == TENANT_ARCHIVES_SOURCE]
    if not items or runner.plan:
        return []
    local = newest_archive_set(items[0]["path"])
    if local is None:
        return []  # nothing to protect on this host
    try:
        status = read_json(cfg.status_path)
    except (FileNotFoundError, ValueError):
        return []  # the "no backup recorded" problem is already reported
    entry = next((r for r in status.get("sources", []) if r["source"] == TENANT_ARCHIVES_SOURCE), None)
    if entry is None or not entry.get("ok"):
        age = archive_stamp_age_hours(local, now)
        if age > BACKUP_MAX_AGE / 3600:
            return [f"tenant archive set {local} is {age:.0f} hours old and the last backup holds no good "
                    f"{TENANT_ARCHIVES_SOURCE} snapshot"]
        return []
    uploaded = entry.get("newest_archive_set") or ""
    if local > uploaded:
        age = archive_stamp_age_hours(local, now)
        if age > BACKUP_MAX_AGE / 3600:
            return [f"tenant archive set {local} is {age:.0f} hours old and not off-box (newest uploaded: "
                    f"{uploaded or 'unknown'})"]
    return []


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--plan", action="store_true", help="print what would be done; run nothing")
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("gen-password")
    gen.add_argument("--out", required=True)
    for name in ("init", "restore-test", "check"):
        sub.add_parser(name)
    backup = sub.add_parser("backup")
    backup.add_argument("--only", action="append", metavar="SOURCE",
                        help="snapshot just this source (repeatable); the nightly timer never uses it")
    rta = sub.add_parser("restore-tenant-archives",
                         help="download the latest off-box copy of the tenant archives and verify its checksums")
    rta.add_argument("--dest", required=True, help="a directory that does not exist yet")
    args = parser.parse_args(argv)
    runner = Runner(plan=args.plan)
    try:
        if args.command == "gen-password":
            return cmd_gen_password(args, runner)
        cfg = load_config(args.config)
        if args.command == "init":
            return cmd_init(cfg, runner)
        if args.command == "backup":
            return cmd_backup(cfg, runner, only=args.only)
        if args.command == "restore-tenant-archives":
            return cmd_restore_tenant_archives(cfg, runner, args.dest)
        if args.command == "restore-test":
            return cmd_restore_test(cfg, runner)
        return cmd_check(cfg, runner)
    except (BackupError, ConfigError, OSError, ValueError) as exc:
        print(f"b2_backup: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
