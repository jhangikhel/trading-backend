# Nightly backup to Google Drive

Every day at **23:00 IST** the API server backs up:

| Google Drive folder | File | What is inside |
|---|---|---|
| `TradingBackups/database` | `trading-db_<date>_<time>_IST.sql.gpg` | full `mysqldump` of the RDS database |
| `TradingBackups/code` | `trading-code_<date>_<time>_IST.tar.gpg` | `/home/ubuntu/app` with every folder (no `venv` / `__pycache__`) + `/etc/trading-api.env`, nginx site, systemd units |

- Only the newest **4** of each are kept. Older ones are deleted for good, not moved to the Drive trash.
- Every file is encrypted (gpg, AES-256) with the **backup password**. Without it nothing can be restored.
- If a backup fails, an email goes to the alert address and nothing is deleted from Drive.
- Trading is not affected: `--single-transaction` reads a snapshot of the InnoDB tables without locking them, the job runs at the lowest CPU and disk priority, and the API is never restarted.

## Files

| File | Where it runs | Purpose |
|---|---|---|
| `backup.py` | server, as root (`/usr/local/lib/trading-backup/`) | the nightly job |
| `install_backup.sh` | server | installs mysqldump, rclone, the job and the `trading-backup.timer` |
| `setup_backup.ps1` | your PC | one-time setup: asks for the passwords, installs, sends a test email, runs the first backup, tests a restore |
| `restore_test.ps1` | your PC | decrypts a database backup and loads it into a throwaway local MySQL (port 3399) |

Settings on the server (root only): `/etc/trading-backup/backup.env` (password, email) and
`/etc/trading-backup/rclone.conf` (Google Drive sign-in, limited to files the backup creates).
To change the password or the email, sign in to Google again and re-run `setup_backup.ps1`.
Files that already exist keep the old password.

## Checking on it (on the server)

```bash
systemctl list-timers trading-backup.timer          # next run
sudo journalctl -u trading-backup -n 50             # last runs
sudo python3 /usr/local/lib/trading-backup/backup.py --list
sudo systemctl start trading-backup.service         # back up now
```

## Restoring

Decrypt (Linux, or Git Bash on Windows). gpg asks for the backup password:

```bash
gpg --decrypt trading-db_2026-12-22_2300_IST.sql.gpg > trading.sql
gpg --decrypt trading-code_2026-12-22_2300_IST.tar.gpg | tar -x     # makes home/ubuntu/app and etc/...
```

**Database back into RDS.** On the server, because RDS is reachable only from there. This **replaces** the tables in the live database, so stop the API first:

```bash
sudo systemctl stop trading-api
mysql -h <rds-host> -u trading_app -p --ssl-mode=REQUIRED trading < trading.sql
sudo systemctl start trading-api
```

**New server.** Unpack the code archive, copy `home/ubuntu/app` and `etc/*` to the same paths, recreate the
venv (`python3 -m venv venv && venv/bin/pip install -r requirements.txt`), then run `deploy/server/*` as in `deploy/README.md`.
