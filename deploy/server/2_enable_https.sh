#!/bin/bash
# Issue a Let's Encrypt cert for the API host and force HTTPS. Safe to re-run.
set -euo pipefail
H="${1:-13-237-16-113.sslip.io}"
CONF=/etc/nginx/sites-available/trading-api

sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y -q certbot python3-certbot-nginx >/dev/null
sudo sed -i -E "s/server_name [^;]+;/server_name ${H};/" "$CONF"
sudo nginx -t
sudo systemctl reload nginx

sudo certbot --nginx -d "$H" --non-interactive --agree-tos \
  --register-unsafely-without-email --redirect --keep-until-expiring

echo "--- renewal dry run"
sudo certbot renew --dry-run 2>&1 | grep -iE 'success|fail' | head -3
echo "certbot.timer: $(systemctl is-active certbot.timer)"
sudo certbot certificates 2>/dev/null | grep -E 'Domains|Expiry'
