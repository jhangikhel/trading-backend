#!/bin/bash
# Install / update the nightly Google Drive backup on the API server (run as root,
# with backup.py next to this script). Safe to re-run.
#   sudo bash install_backup.sh
# Installs mysqldump (mysql-client) and rclone if missing, puts backup.py in
# /usr/local/lib/trading-backup, and enables trading-backup.timer (23:00 IST daily).
# Never stops or restarts the trading API: apt's needrestart only lists services.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }

python3 -c "import ast, sys; ast.parse(open(sys.argv[1]).read())" "$HERE/backup.py"

export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1
need=()
command -v mysqldump >/dev/null || need+=(mysql-client)
command -v rclone    >/dev/null || need+=(rclone)
command -v gpg       >/dev/null || need+=(gnupg)
if [ ${#need[@]} -gt 0 ]; then
  echo "installing: ${need[*]}"
  apt-get -o DPkg::Lock::Timeout=300 update -q >/dev/null
  apt-get -o DPkg::Lock::Timeout=300 install -y -q --no-install-recommends "${need[@]}" >/dev/null
fi

install -d -m 755 /usr/local/lib/trading-backup
install -m 755 "$HERE/backup.py" /usr/local/lib/trading-backup/backup.py
install -d -m 700 /etc/trading-backup /var/tmp/trading-backup

cat > /etc/systemd/system/trading-backup.service <<'EOF'
[Unit]
Description=Trading database + code backup to Google Drive
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /usr/local/lib/trading-backup/backup.py
# Lowest priority: the trading API always gets the CPU and disk first.
Nice=19
CPUSchedulingPolicy=batch
IOSchedulingClass=idle
TimeoutStartSec=2h
EOF

cat > /etc/systemd/system/trading-backup.timer <<'EOF'
[Unit]
Description=Trading backup every day at 23:00 IST

[Timer]
OnCalendar=*-*-* 23:00:00 Asia/Kolkata
AccuracySec=1min
# A run missed while the server was off is skipped, not started at boot.
Persistent=false

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now trading-backup.timer >/dev/null 2>&1

echo "mysqldump: $(mysqldump --version)"
echo "rclone:    $(rclone version | head -1)"
echo "gpg:       $(gpg --version | head -1)"
echo "next run:  $(systemctl show trading-backup.timer -p NextElapseUSecRealtime --value) (server clock is UTC; 17:30 UTC = 23:00 IST)"
[ -f /etc/trading-backup/backup.env ] && [ -f /etc/trading-backup/rclone.conf ] \
  || echo "NOTE: settings not in place yet (/etc/trading-backup/backup.env, rclone.conf)"
echo "install OK"
