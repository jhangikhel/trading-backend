#!/usr/bin/env python3
"""Nightly backup of the trading database and app folder to Google Drive.

Runs on the API server as root, started by trading-backup.timer every day at
23:00 IST. Each run makes two password-encrypted files (gpg, AES-256):

    trading-db_<YYYY-MM-DD_HHMM>_IST.sql.gpg     full mysqldump of the database
    trading-code_<YYYY-MM-DD_HHMM>_IST.tar.gpg   /home/ubuntu/app with every folder
                                                  (minus venv / __pycache__) plus the
                                                  server settings: /etc/trading-api.env,
                                                  nginx site, systemd units

checks that each one decrypts with the passphrase, uploads it to Google Drive
(TradingBackups/database, TradingBackups/code) and then keeps only the newest
KEEP (4) of each kind there - older ones are deleted for good (not to the Drive
trash). Any failure sends an email and exits non-zero; nothing is deleted from
Drive unless today's file uploaded and verified.

No impact on trading:
  * mysqldump --single-transaction reads one consistent InnoDB snapshot with no
    table locks (every table is InnoDB), and --set-gtid-purged=OFF keeps it from
    taking FLUSH TABLES WITH READ LOCK. Trades keep writing during the dump.
  * The systemd service runs at nice 19 with idle disk priority; the trading API
    is never stopped or restarted.

Settings  /etc/trading-backup/backup.env  (root only, written by setup_backup.ps1)
    BACKUP_PASSPHRASE_B64  base64 of the passphrase that encrypts every file
    ALERT_EMAIL_TO         where failure emails go
    SMTP_USER              Gmail address that sends them
    SMTP_PASSWORD          Gmail app password of SMTP_USER
    SMTP_HOST / SMTP_PORT  optional, default smtp.gmail.com / 587
    GDRIVE_FOLDER          optional, default TradingBackups
    KEEP                   optional, default 4
Google Drive: rclone remote "gdrive" in /etc/trading-backup/rclone.conf
Database: DATABASE_URL / DB_SSL_CA from /etc/trading-api.env, same as the API.

    backup.py               make a backup now
    backup.py --list        list the backups in Google Drive
    backup.py --test-email  send a test alert email
"""
import argparse
import base64
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import smtplib
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import traceback
from email.message import EmailMessage
from urllib.parse import unquote, urlsplit

CONF_DIR = "/etc/trading-backup"
BACKUP_ENV = f"{CONF_DIR}/backup.env"
RCLONE_CONF = f"{CONF_DIR}/rclone.conf"
API_ENV = "/etc/trading-api.env"
APP_DIR = "/home/ubuntu/app"
WORK_ROOT = "/var/tmp/trading-backup"
LOCK_FILE = "/run/trading-backup.lock"
REMOTE = "gdrive"
MIN_FREE_GB = 2

# Server settings that go into the code archive next to the app folder (when present).
EXTRA_FILES = [
    "/etc/trading-api.env",
    "/etc/nginx/sites-available/trading-api",
    "/etc/nginx/conf.d/trading-ratelimit.conf",
    "/etc/systemd/system/trading-api.service",
    "/etc/systemd/system/trading-backup.service",
    "/etc/systemd/system/trading-backup.timer",
    "/usr/local/lib/trading-backup/backup.py",
]
CODE_EXCLUDES = ["home/ubuntu/app/venv", "__pycache__", "*.pyc"]

KINDS = {   # Drive subfolder -> (file name prefix, extension)
    "database": ("trading-db", ".sql.gpg"),
    "code": ("trading-code", ".tar.gpg"),
}
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
_log_lines = []


class Fail(Exception):
    """A failed step; `step` names it in the alert email."""

    def __init__(self, step, msg):
        super().__init__(msg)
        self.step = step


def log(msg):
    line = f"{dt.datetime.now(IST):%Y-%m-%d %H:%M:%S} {msg}"
    _log_lines.append(line)
    print(line, flush=True)


def mb(n):
    return f"{n / 1048576:,.1f} MB"


def read_env(path):
    """KEY=value lines (the systemd EnvironmentFile format)."""
    env = {}
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:]
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            env[k.strip()] = v
    return env


def load_config():
    try:
        cfg = read_env(BACKUP_ENV)
    except OSError as e:
        raise Fail("settings", f"cannot read {BACKUP_ENV}: {e}")
    try:
        cfg["PASSPHRASE"] = base64.b64decode(cfg.get("BACKUP_PASSPHRASE_B64", "")).decode("utf-8")
    except ValueError:
        raise Fail("settings", "BACKUP_PASSPHRASE_B64 is not valid base64")
    if len(cfg["PASSPHRASE"]) < 8:
        raise Fail("settings", "backup passphrase missing or shorter than 8 characters")
    for k in ("ALERT_EMAIL_TO", "SMTP_USER", "SMTP_PASSWORD"):
        if not cfg.get(k):
            raise Fail("settings", f"{k} missing in {BACKUP_ENV}")
    cfg["KEEP"] = max(1, int(cfg.get("KEEP") or 4))
    cfg["FOLDER"] = (cfg.get("GDRIVE_FOLDER") or "TradingBackups").strip("/")
    return cfg


# ------------------------------------------------------------------ email
def send_email(cfg, subject, body):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["SMTP_USER"]
    msg["To"] = cfg["ALERT_EMAIL_TO"]
    msg.set_content(body)
    host, port = cfg.get("SMTP_HOST") or "smtp.gmail.com", int(cfg.get("SMTP_PORT") or 587)
    with smtplib.SMTP(host, port, timeout=30) as s:
        s.starttls(context=ssl.create_default_context())
        s.login(cfg["SMTP_USER"], cfg["SMTP_PASSWORD"].replace(" ", ""))
        s.send_message(msg)


def alert_failure(cfg, step, err):
    when = dt.datetime.now(IST).strftime("%d %b %Y %H:%M IST")
    body = (f"The nightly trading backup FAILED at step: {step}\n\n"
            f"Error: {err}\n\nServer: {socket.gethostname()}\nTime: {when}\n\n"
            "Nothing was deleted from Google Drive, so the earlier backups are still there.\n"
            "Full log on the server: sudo journalctl -u trading-backup -n 200\n\n"
            "--- log of this run ---\n" + "\n".join(_log_lines[-60:]))
    try:
        send_email(cfg, f"Trading backup FAILED ({step}) - {when}", body)
        log(f"alert email sent to {cfg['ALERT_EMAIL_TO']}")
    except Exception as e:  # noqa: BLE001 - the failure itself is already logged
        log(f"could not send the alert email: {e}")


# ------------------------------------------------------------------ helpers
def run(cmd, step, env=None, ok=(0,), capture=True):
    p = subprocess.run(cmd, env=env, capture_output=capture, text=True)
    if p.returncode not in ok:
        err = (p.stderr or p.stdout or "").strip()[-1500:]
        raise Fail(step, f"{os.path.basename(cmd[0])} exited {p.returncode}: {err}")
    return p.stdout


def rclone(*args, step="google drive"):
    return run(["rclone", "--config", RCLONE_CONF, "--retries", "3", "--low-level-retries", "10",
                "--stats", "0", *args], step)


def gpg_cmd(passfile, *args):
    return ["gpg", "--batch", "--yes", "--quiet", "--no-symkey-cache", "--pinentry-mode", "loopback",
            "--passphrase-file", passfile, *args]


def encrypt_stream(producer, out_path, passfile, env, step, producer_ok=(0,), tail_marker=None):
    """producer stdout -> gpg (zlib + AES-256) -> out_path. Returns bytes read from the producer."""
    gpg = gpg_cmd(passfile, "--symmetric", "--cipher-algo", "AES256", "--s2k-digest-algo", "SHA512",
                  "--compress-algo", "ZLIB", "--compress-level", "6", "--output", out_path)
    with tempfile.TemporaryFile() as perr, tempfile.TemporaryFile() as gerr:
        p1 = subprocess.Popen(producer, stdout=subprocess.PIPE, stderr=perr, env=env)
        p2 = subprocess.Popen(gpg, stdin=subprocess.PIPE, stderr=gerr, env=env)
        total, tail = 0, b""
        try:
            while True:
                chunk = p1.stdout.read(1 << 20)
                if not chunk:
                    break
                p2.stdin.write(chunk)
                total += len(chunk)
                tail = (tail + chunk)[-512:]
        except BrokenPipeError:     # gpg died: stop the producer instead of leaving it blocked
            p1.kill()
        finally:
            try:
                p2.stdin.close()
            except BrokenPipeError:
                pass
            p1.stdout.close()
            rc1, rc2 = p1.wait(), p2.wait()
        if rc2 != 0:    # first: when gpg dies, the producer was only killed because of it
            gerr.seek(0)
            raise Fail(step, f"gpg exited {rc2}: {gerr.read().decode(errors='replace').strip()[-1500:]}")
        if rc1 not in producer_ok:
            perr.seek(0)
            raise Fail(step, f"{os.path.basename(producer[0])} exited {rc1}: "
                             f"{perr.read().decode(errors='replace').strip()[-1500:]}")
    if tail_marker and tail_marker not in tail:
        raise Fail(step, "the dump did not finish (no '-- Dump completed' line at the end)")
    return total


def verify_decrypts(path, passfile, env, step):
    """Full decrypt to nowhere: checks the passphrase, the integrity code and the compression."""
    run(gpg_cmd(passfile, "--decrypt", "--output", os.devnull, path), step, env=env)


def write_secret(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def mysql_option_value(v):
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


# ------------------------------------------------------------------ steps
def dump_database(work, stamp, passfile, env):
    step = "database dump"
    try:
        api = read_env(API_ENV)
    except OSError as e:
        raise Fail(step, f"cannot read {API_ENV}: {e}")
    url = api.get("DATABASE_URL", "")
    if not url.startswith("mysql"):
        raise Fail(step, f"DATABASE_URL in {API_ENV} is not a MySQL URL")
    u = urlsplit(url)
    db = u.path.lstrip("/")
    opts = ["[client]", f"user={mysql_option_value(unquote(u.username or ''))}",
            f"password={mysql_option_value(unquote(u.password or ''))}",
            f"host={u.hostname}", f"port={u.port or 3306}", "default-character-set=utf8mb4"]
    ca = api.get("DB_SSL_CA", "")
    opts += [f"ssl-ca={ca}", "ssl-mode=VERIFY_IDENTITY"] if ca else ["ssl-mode=REQUIRED"]
    cnf = os.path.join(work, "mysql.cnf")
    write_secret(cnf, "\n".join(opts) + "\n")

    out = os.path.join(work, f"{KINDS['database'][0]}_{stamp}_IST{KINDS['database'][1]}")
    t0 = time.time()
    raw = encrypt_stream(
        ["mysqldump", f"--defaults-extra-file={cnf}", "--single-transaction", "--quick",
         "--no-tablespaces", "--set-gtid-purged=OFF", "--hex-blob", "--skip-lock-tables", db],
        out, passfile, env, step, tail_marker=b"-- Dump completed")
    os.remove(cnf)
    log(f"database '{db}' dumped: {mb(raw)} of SQL -> {mb(os.path.getsize(out))} encrypted "
        f"in {time.time() - t0:.0f}s")
    verify_decrypts(out, passfile, env, step)
    log("database file decrypts OK")
    return out


def archive_code(work, stamp, passfile, env):
    step = "code archive"
    if not os.path.isdir(APP_DIR):
        raise Fail(step, f"{APP_DIR} not found")
    members = [APP_DIR.lstrip("/")] + [p.lstrip("/") for p in EXTRA_FILES if os.path.exists(p)]
    tar = ["tar", "--create", "--file=-", "--directory=/", "--warning=no-file-changed",
           "--ignore-failed-read"] + [f"--exclude={x}" for x in CODE_EXCLUDES] + members
    out = os.path.join(work, f"{KINDS['code'][0]}_{stamp}_IST{KINDS['code'][1]}")
    t0 = time.time()
    # tar exit 1 = a file changed while it was read (e.g. a log being written): still a good archive.
    raw = encrypt_stream(tar, out, passfile, env, step, producer_ok=(0, 1))
    log(f"code archived ({len(members)} paths): {mb(raw)} tar -> {mb(os.path.getsize(out))} encrypted "
        f"in {time.time() - t0:.0f}s")
    verify_decrypts(out, passfile, env, step)
    log("code file decrypts OK")
    return out


def list_remote(cfg, kind):
    prefix, ext = KINDS[kind]
    pattern = re.compile(re.escape(prefix) + r"_\d{4}-\d{2}-\d{2}_\d{4}_IST" + re.escape(ext))
    try:
        items = json.loads(rclone("lsjson", "--files-only", f"{REMOTE}:{cfg['FOLDER']}/{kind}") or "[]")
    except Fail as e:
        if "directory not found" in str(e).lower():
            return []
        raise
    return sorted((i for i in items if pattern.fullmatch(i["Name"])), key=lambda i: i["Name"], reverse=True)


def upload_and_prune(cfg, kind, path):
    name = os.path.basename(path)
    dest = f"{REMOTE}:{cfg['FOLDER']}/{kind}"
    t0 = time.time()
    # rclone compares size and MD5 with Google Drive after the upload.
    rclone("copyto", path, f"{dest}/{name}", step=f"upload {kind}")
    files = list_remote(cfg, kind)
    up = next((f for f in files if f["Name"] == name), None)
    if not up or up["Size"] != os.path.getsize(path):
        raise Fail(f"upload {kind}", f"{name} is not in Google Drive with the right size after the upload")
    log(f"uploaded {name} to {cfg['FOLDER']}/{kind} in {time.time() - t0:.0f}s")
    for old in files[cfg["KEEP"]:]:
        rclone("deletefile", "--drive-use-trash=false", f"{dest}/{old['Name']}", step=f"prune {kind}")
        log(f"deleted old {old['Name']}")
    log(f"{kind}: {min(len(files), cfg['KEEP'])} backup(s) kept in Google Drive")


def run_backup(cfg):
    os.makedirs(WORK_ROOT, mode=0o700, exist_ok=True)
    for old in os.listdir(WORK_ROOT):       # leftovers of a crashed run (we hold the lock)
        shutil.rmtree(os.path.join(WORK_ROOT, old), ignore_errors=True)
    free = shutil.disk_usage(WORK_ROOT).free
    if free < MIN_FREE_GB * 1024 ** 3:
        raise Fail("disk space", f"only {mb(free)} free in {WORK_ROOT}")
    for tool in ("mysqldump", "gpg", "tar", "rclone"):
        if not shutil.which(tool):
            raise Fail("tools", f"{tool} is not installed")

    work = tempfile.mkdtemp(prefix="run-", dir=WORK_ROOT)
    env = dict(os.environ, GNUPGHOME=os.path.join(work, "gnupg"), LC_ALL="C")
    os.mkdir(env["GNUPGHOME"], 0o700)
    try:
        passfile = os.path.join(work, "pass")
        write_secret(passfile, cfg["PASSPHRASE"])
        stamp = dt.datetime.now(IST).strftime("%Y-%m-%d_%H%M")
        t0 = time.time()
        db_file = dump_database(work, stamp, passfile, env)
        code_file = archive_code(work, stamp, passfile, env)
        upload_and_prune(cfg, "database", db_file)
        upload_and_prune(cfg, "code", code_file)
        log(f"backup finished in {time.time() - t0:.0f}s")
    finally:
        subprocess.run(["gpgconf", "--kill", "all"], env=env, capture_output=True)
        shutil.rmtree(work, ignore_errors=True)


def show_list(cfg):
    for kind in KINDS:
        files = list_remote(cfg, kind)
        print(f"{cfg['FOLDER']}/{kind}: {len(files)} file(s)")
        for f in files:
            print(f"  {f['Name']}  {mb(f['Size'])}")


def main():
    ap = argparse.ArgumentParser(description="Trading database + code backup to Google Drive")
    ap.add_argument("--list", action="store_true", help="list the backups in Google Drive")
    ap.add_argument("--test-email", action="store_true", help="send a test alert email")
    args = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit("run as root (sudo)")

    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another backup run is still going - not starting a second one")
        return 1

    cfg = None
    try:
        cfg = load_config()
        if args.test_email:
            send_email(cfg, "Trading backup - test email",
                       f"Alert emails from the trading backup on {socket.gethostname()} reach this inbox.\n"
                       "You will get one only when a nightly backup fails.")
            print(f"test email sent to {cfg['ALERT_EMAIL_TO']}")
            return 0
        if args.list:
            show_list(cfg)
            return 0
        log("backup started")
        run_backup(cfg)
        return 0
    except Exception as e:  # noqa: BLE001 - every failure must reach the alert email
        step = getattr(e, "step", "unexpected error")
        log(f"FAILED at {step}: {e}")
        if not isinstance(e, Fail):
            log(traceback.format_exc())
        if cfg and not args.test_email:
            alert_failure(cfg, step, e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
