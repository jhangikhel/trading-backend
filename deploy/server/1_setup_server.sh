#!/bin/bash
# Backend-only deploy: FastAPI behind nginx with HTTP Basic Auth.
set -euo pipefail
APP_USER="$(whoami)"
APP_DIR="/home/$APP_USER/app"

sudo apt-get update -y
sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y python3-venv python3-pip nginx apache2-utils

mkdir -p "$APP_DIR"
tar -xzf ~/backend.tgz -C "$APP_DIR"
cd "$APP_DIR"
[ -d venv ] || python3 -m venv venv
./venv/bin/pip install --upgrade pip -q
./venv/bin/pip install -r requirements.txt -q
MPLBACKEND=Agg ./venv/bin/python -c "import api; print('import OK')"

sudo tee /etc/systemd/system/trading-api.service >/dev/null <<EOF
[Unit]
Description=Delta Exchange Trading - FastAPI backend
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$APP_USER
WorkingDirectory=$APP_DIR
Environment="MPLBACKEND=Agg"
ExecStart=$APP_DIR/venv/bin/uvicorn api:app --host 127.0.0.1 --port 8000 --workers 1 --proxy-headers
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

if [ ! -f /etc/nginx/.htpasswd ]; then
  PASS="$(openssl rand -base64 18 | tr -d '/+=' | cut -c1-20)"
  sudo htpasswd -cb /etc/nginx/.htpasswd admin "$PASS"
  echo "GENERATED_PASSWORD=$PASS"
fi

sudo tee /etc/nginx/sites-available/trading-api >/dev/null <<'EOF'
server {
    listen 80 default_server;
    server_name _;

    auth_basic "Trading API";
    auth_basic_user_file /etc/nginx/.htpasswd;
    client_max_body_size 10m;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
    }
}
EOF
sudo ln -sf /etc/nginx/sites-available/trading-api /etc/nginx/sites-enabled/trading-api
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t

sudo systemctl daemon-reload
sudo systemctl enable trading-api
sudo systemctl restart trading-api
sudo systemctl reload nginx
for i in $(seq 1 30); do
  curl -fsS http://127.0.0.1:8000/health && echo && break
  sleep 2
done
systemctl is-enabled trading-api
systemctl is-active trading-api
