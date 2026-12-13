#!/bin/bash
# Switch from nginx Basic Auth to app-level admin token (public reads, locked writes).
# Safe to re-run: keeps an existing token, rewrites nginx + systemd config.
set -euo pipefail
H="${1:-15-206-50-15.sslip.io}"
APP_DIR="/home/ubuntu/app"
ENV_FILE=/etc/trading-api.env
ORIGINS="${CORS_ORIGINS:-https://d2p625685hr7ab.cloudfront.net,http://localhost:5173,http://127.0.0.1:5173}"

# 1. Updated backend code
tar -xzf ~/backend.tgz -C "$APP_DIR"

# 2. Admin token (generated once, root-only file read by systemd)
if ! sudo grep -q '^ADMIN_TOKEN=' "$ENV_FILE" 2>/dev/null; then
  TOKEN="$(openssl rand -hex 24)"
  echo "ADMIN_TOKEN=$TOKEN" | sudo tee "$ENV_FILE" >/dev/null
  echo "GENERATED_ADMIN_TOKEN=$TOKEN"
fi
sudo sed -i '/^CORS_ALLOWED_ORIGINS=/d' "$ENV_FILE"
echo "CORS_ALLOWED_ORIGINS=$ORIGINS" | sudo tee -a "$ENV_FILE" >/dev/null
sudo chown root:root "$ENV_FILE"; sudo chmod 600 "$ENV_FILE"

sudo mkdir -p /etc/systemd/system/trading-api.service.d
sudo tee /etc/systemd/system/trading-api.service.d/env.conf >/dev/null <<EOF
[Service]
EnvironmentFile=$ENV_FILE
EOF

# 3. nginx: no Basic Auth; rate-limit the CPU-heavy generation endpoints per IP
sudo tee /etc/nginx/conf.d/trading-ratelimit.conf >/dev/null <<'EOF'
limit_req_zone $binary_remote_addr zone=heavy:10m rate=4r/m;
limit_req_status 429;
EOF

sudo tee /etc/nginx/sites-available/trading-api >/dev/null <<EOF
server {
    listen 443 ssl;
    server_name $H;

    ssl_certificate /etc/letsencrypt/live/$H/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/$H/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;

    client_max_body_size 10m;

    proxy_set_header Host \$host;
    proxy_set_header X-Real-IP \$remote_addr;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;
    proxy_read_timeout 600s;
    proxy_send_timeout 600s;

    # Report / backtest generation: 30-90s+ of CPU each - throttle per IP
    location ~ ^/(report/latest|backtest)(/|\$) {
        limit_req zone=heavy burst=3 nodelay;
        proxy_pass http://127.0.0.1:8000;
    }

    location / {
        proxy_pass http://127.0.0.1:8000;
    }
}

server {
    listen 80;
    server_name $H;
    return 301 https://\$host\$request_uri;
}

server {
    listen 80 default_server;
    server_name _;
    return 404;
}
EOF
sudo nginx -t

sudo systemctl daemon-reload
sudo systemctl restart trading-api
sudo systemctl reload nginx
for i in $(seq 1 30); do curl -fsS http://127.0.0.1:8000/health >/dev/null && echo "backend up" && break; sleep 2; done
sudo certbot renew --dry-run 2>&1 | grep -iE 'success|fail' | head -2
