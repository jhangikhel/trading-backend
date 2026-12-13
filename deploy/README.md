# Deploying the backend (AWS EC2)

Current production server:

| | |
|---|---|
| API | https://13-237-16-113.sslip.io |
| Server | EC2 `trading-api-prod`, t3.small, Ubuntu 24.04, ap-southeast-2 (Sydney) |
| Public IP | 13.237.16.113 (Elastic IP) |
| SSH | `ssh -i ~/.ssh/trading-api-aws.pem ubuntu@13.237.16.113` (only from the admin IP allowed in security group `trading-api-sg`) |
| App folder | `/home/ubuntu/app` (systemd unit `trading-api`, nginx in front) |

## Updating the code (normal case)

```powershell
powershell -File deploy\deploy_backend.ps1
```

Ships `*.py` + `requirements.txt`, installs any new requirements and
restarts the API. It never touches `trading_data/` (positions, trade
history, encrypted Delta credentials), the HTTPS certificate, the admin
token or the CORS list.

## Server scripts (`server/`)

Only needed when building a **new** server. Upload `backend.tgz` (a tar of
`*.py` + `requirements.txt`) and the script to the server's home folder,
then run them in order:

1. `1_setup_server.sh` - Python venv, systemd service, nginx (temporarily
   with HTTP Basic Auth).
2. `2_enable_https.sh [hostname]` - Let's Encrypt certificate + HTTP→HTTPS
   redirect. Default hostname is `13-237-16-113.sslip.io`; pass your own
   domain once its DNS A record points at the server.
3. `3_enable_token_auth.sh` - removes Basic Auth, generates the admin token
   (printed once, stored in root-only `/etc/trading-api.env`), sets CORS and
   rate-limits report/backtest generation.

The hostname and IP are hard-coded for the current server - change them in
the scripts for a different one.

Other:
- `set_cors.sh "<origin1>,<origin2>"` - replace the list of frontend
  origins allowed to call the API (e.g. when the dashboard gets a new
  domain), then restarts the API.
- `update_code.sh` - used by `deploy_backend.ps1`.

## Access model

- `GET` endpoints are public (status, positions, trades, charts, reports,
  backtests). Report/backtest generation is limited to 4 requests/minute
  per IP by nginx.
- Every `POST`/`DELETE` and `GET /logs` needs
  `Authorization: Bearer <ADMIN_TOKEN>`. The dashboard sends it after you
  use its "Unlock controls" button.
- Locally (`uvicorn api:app --reload`) `ADMIN_TOKEN` is unset, so nothing is
  protected and a warning is logged at startup.
