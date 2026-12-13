#!/bin/bash
# Usage: set_cors.sh "<origin1>,<origin2>,..."  - replaces the API's CORS allow-list.
set -euo pipefail
ENV_FILE=/etc/trading-api.env
sudo sed -i '/^CORS_ALLOWED_ORIGINS=/d' "$ENV_FILE"
echo "CORS_ALLOWED_ORIGINS=$1" | sudo tee -a "$ENV_FILE" >/dev/null
sudo systemctl restart trading-api
for i in $(seq 1 30); do curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1 && echo "backend up" && break; sleep 2; done
sudo grep '^CORS_ALLOWED_ORIGINS=' "$ENV_FILE"
