#!/bin/bash
# Code-only update on an already-provisioned server: unpack ~/backend.tgz,
# install any new requirements, restart the API. Leaves nginx, HTTPS, the
# admin token, CORS and trading_data/ untouched.
set -euo pipefail
APP_DIR="/home/ubuntu/app"

tar -xzf ~/backend.tgz -C "$APP_DIR"
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
sudo systemctl restart trading-api
for i in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1; then
    echo "backend up"; exit 0
  fi
  sleep 2
done
echo "backend did NOT come back up - check: sudo journalctl -u trading-api -n 50" >&2
exit 1
