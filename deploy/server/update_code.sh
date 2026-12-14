#!/bin/bash
# Code-only update on an already-provisioned server: unpack ~/backend.tgz,
# install any new requirements, restart the API. Leaves HTTPS, the admin
# token, CORS and trading_data/ untouched; nginx only gets the idempotent
# rate-limit v2 fix below.
set -euo pipefail
APP_DIR="/home/ubuntu/app"

tar -xzf ~/backend.tgz -C "$APP_DIR"

# --- nginx: rate-limit only the CPU-heavy endpoints (v2, idempotent) -------
# v1 throttled every /backtest/... path at 4 requests/min, including the cheap
# result grids (/backtest/runs/<id>/...) and CORS preflights, so the Backtest
# page got 429s - without CORS headers, which browsers report as CORS errors.
# v2: limit only report/backtest generation (not OPTIONS) and answer 429 with
# JSON + CORS headers. Backs up the live files, tests, restores on failure, and
# never fails the deploy. Keeps the /auth/login limit (4_enable_mysql_jwt.sh).
fix_nginx_ratelimit() {
  local SITE=/etc/nginx/sites-available/trading-api
  local RL=/etc/nginx/conf.d/trading-ratelimit.conf
  if ! sudo test -f "$SITE"; then echo "nginx: $SITE not found - skipping rate-limit v2"; return 0; fi
  if sudo grep -q "@too_many_requests" "$SITE" && sudo grep -q "ratelimit-v2" "$RL" 2>/dev/null; then
    echo "nginx: rate-limit v2 already in place"; return 0
  fi
  local TS; TS=$(date +%Y%m%d%H%M%S)
  sudo cp "$SITE" "$SITE.bak-$TS"
  if sudo test -f "$RL"; then sudo cp "$RL" "$RL.bak-$TS"; fi

  # Origins allowed to read the 429 body = the API's CORS_ALLOWED_ORIGINS.
  local ORIGINS MAPLINES="" o
  ORIGINS=$(sudo grep '^CORS_ALLOWED_ORIGINS=' /etc/trading-api.env 2>/dev/null | cut -d= -f2- || true)
  for o in ${ORIGINS//,/ }; do MAPLINES="${MAPLINES}    \"${o}\" \$http_origin;"$'\n'; done

  sudo tee "$RL" >/dev/null <<EOF
# ratelimit-v2 (deploy/server/update_code.sh)
# Per-IP limit for report / backtest GENERATION only; CORS preflights (OPTIONS)
# get an empty key, which limit_req never counts.
map \$request_method \$heavy_limit_key {
    OPTIONS "";
    default \$binary_remote_addr;
}
limit_req_zone \$heavy_limit_key zone=heavy2:10m rate=4r/m;
limit_req_status 429;

# Echo the Origin back on 429s only when it is an allowed dashboard origin.
map \$http_origin \$cors_ok_origin {
    default "";
${MAPLINES}}
EOF

  sudo python3 - "$SITE" <<'PY'
import re, sys
p = sys.argv[1]
s = open(p).read()
s, n = re.subn(r"location ~ \^/\(report/latest\|backtest\)\(/\|\\?\$\) \{\s*\n(\s*)limit_req zone=heavy burst=3 nodelay;",
               r"location ~ ^/(report/latest|backtest|backtest/data|smc/backtest/data)$ {\n\1limit_req zone=heavy2 burst=3 nodelay;", s, count=1)
if n == 0 and "zone=heavy2" not in s:
    sys.exit("heavy location block not found - leaving the site file as it is")
if "@too_many_requests" not in s:
    block = (
        "    # 429 from limit_req: readable JSON + CORS headers (else browsers show a CORS error)\n"
        "    error_page 429 = @too_many_requests;\n"
        "    location @too_many_requests {\n"
        "        default_type application/json;\n"
        "        add_header Access-Control-Allow-Origin $cors_ok_origin always;\n"
        "        add_header Access-Control-Allow-Credentials true always;\n"
        "        add_header Vary Origin always;\n"
        "        add_header Retry-After 60 always;\n"
        "        return 429 '{\"detail\":\"Too many requests - wait a minute and try again.\"}';\n"
        "    }\n\n"
    )
    i = s.index("    location ")          # first location = the HTTPS (443) server block
    c = s.rfind("\n    # Report / backtest generation", 0, i)
    if c != -1:
        i = c + 1                         # keep that comment next to its location
    s = s[:i] + block + s[i:]
open(p, "w").write(s)
PY
  if [ $? -ne 0 ] || ! sudo nginx -t 2>&1; then
    echo "nginx: rate-limit v2 failed the config test - restoring the backup" >&2
    sudo cp "$SITE.bak-$TS" "$SITE"
    if sudo test -f "$RL.bak-$TS"; then sudo cp "$RL.bak-$TS" "$RL"; else sudo rm -f "$RL"; fi
    sudo nginx -t >/dev/null 2>&1 && sudo systemctl reload nginx || true
    return 0
  fi
  sudo systemctl reload nginx
  echo "nginx: rate-limit v2 applied (backup: $SITE.bak-$TS)"
}
fix_nginx_ratelimit || echo "WARNING: nginx rate-limit v2 step failed - nginx left as it was" >&2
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
