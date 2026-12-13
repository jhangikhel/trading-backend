#!/bin/bash
# Switch the API to MySQL (Amazon RDS) + JWT login. Safe to re-run.
#
#   DB_HOST=<rds-endpoint> DB_MASTER_USER=dbadmin DB_MASTER_PASSWORD=... bash 4_enable_mysql_jwt.sh
#
# - creates database `trading` and a least-privilege user `trading_app`
#   (password generated here, stored only in /etc/trading-api.env)
# - generates JWT_SECRET and CREDENTIALS_KEY once (kept on re-runs); an
#   existing trading_data/.keyfile becomes CREDENTIALS_KEY so already-saved
#   Delta credentials stay decryptable
# - installs the RDS CA bundle and sets DB_SSL_CA, so the app connects over
#   verified TLS (the RDS parameter group trading-mysql84 refuses plain TCP)
# - removes the old ADMIN_TOKEN, adds an nginx rate limit for /auth/login
# The master password is only used for the CREATE USER/GRANT statements.
set -euo pipefail
APP_DIR="/home/ubuntu/app"
ENV_FILE=/etc/trading-api.env
PY="$APP_DIR/venv/bin/python"
: "${DB_HOST:?set DB_HOST}" "${DB_MASTER_USER:?set DB_MASTER_USER}" "${DB_MASTER_PASSWORD:?set DB_MASTER_PASSWORD}"

"$APP_DIR/venv/bin/pip" install -q "PyMySQL==1.1.3" "cryptography"
CA=/etc/ssl/certs/rds-global-bundle.pem
sudo curl -fsSL -o "$CA" https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
sudo chmod 644 "$CA"

sudo touch "$ENV_FILE"
getv() { sudo sed -n "s/^$1=//p" "$ENV_FILE" | head -1; }
setv() { sudo sed -i "/^$1=/d" "$ENV_FILE"; echo "$1=$2" | sudo tee -a "$ENV_FILE" >/dev/null; }

# 1. App DB user (password kept if already set)
URL="$(getv DATABASE_URL)"
if [ -n "$URL" ]; then
  APP_PW="$(printf '%s' "$URL" | sed -E 's#^[^:]+://[^:]+:([^@]+)@.*#\1#')"
else
  APP_PW="$(openssl rand -hex 24)"
fi
DB_HOST="$DB_HOST" APP_PW="$APP_PW" "$PY" - <<'EOF'
import os, pymysql
c = pymysql.connect(host=os.environ["DB_HOST"], user=os.environ["DB_MASTER_USER"],
                    password=os.environ["DB_MASTER_PASSWORD"], connect_timeout=15, autocommit=True,
                    ssl={"ca": "/etc/ssl/certs/rds-global-bundle.pem", "check_hostname": True})
pw = os.environ["APP_PW"]
with c.cursor() as cur:
    cur.execute("CREATE DATABASE IF NOT EXISTS trading CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci")
    cur.execute("CREATE USER IF NOT EXISTS 'trading_app'@'%%' IDENTIFIED BY %s", (pw,))
    cur.execute("ALTER USER 'trading_app'@'%%' IDENTIFIED BY %s", (pw,))
    cur.execute("GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, REFERENCES ON trading.* TO 'trading_app'@'%'")
    cur.execute("SELECT VERSION()")
    print("MySQL", cur.fetchone()[0], "- database `trading` and user `trading_app` ready")
EOF
setv DATABASE_URL "mysql+pymysql://trading_app:${APP_PW}@${DB_HOST}:3306/trading?charset=utf8mb4"
setv DB_SSL_CA "$CA"

# 2. Secrets generated once
[ -n "$(getv JWT_SECRET)" ] || setv JWT_SECRET "$(openssl rand -base64 48 | tr -d '\n')"
if [ -z "$(getv CREDENTIALS_KEY)" ]; then
  if [ -s "$APP_DIR/trading_data/.keyfile" ]; then
    setv CREDENTIALS_KEY "$(tr -d '\n' < "$APP_DIR/trading_data/.keyfile")"
    echo "CREDENTIALS_KEY taken from the existing trading_data/.keyfile"
  else
    setv CREDENTIALS_KEY "$("$PY" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
  fi
fi
sudo sed -i '/^ADMIN_TOKEN=/d' "$ENV_FILE"
sudo chown root:root "$ENV_FILE"; sudo chmod 600 "$ENV_FILE"
echo "env keys: $(sudo sed -E 's/=.*//' "$ENV_FILE" | tr '\n' ' ')"

# 3. nginx: brute-force protection for the login endpoint (10/min per IP)
sudo tee /etc/nginx/conf.d/trading-login-ratelimit.conf >/dev/null <<'EOF'
limit_req_zone $binary_remote_addr zone=login:10m rate=10r/m;
EOF
CONF=/etc/nginx/sites-available/trading-api
if ! grep -q 'zone=login' "$CONF"; then
  sudo sed -i '0,/    location \/ {/s##    location = /auth/login {\n        limit_req zone=login burst=5 nodelay;\n        proxy_pass http://127.0.0.1:8000;\n    }\n\n    location / {#' "$CONF"
fi
sudo nginx -t
sudo systemctl reload nginx
echo "done"
