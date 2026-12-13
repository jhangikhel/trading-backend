# Deploying the backend (AWS EC2, Mumbai)

Current production server:

| | |
|---|---|
| API | https://15-206-50-15.sslip.io |
| AWS account | 641127253711 (AWS CLI profile `trading-mumbai`) |
| Region | ap-south-1 (Mumbai) - Indian public IP |
| Server | EC2 `trading-api-prod` (`i-00c96266f50cb8f7e`), t3.small, Ubuntu 24.04, 2 GB swap |
| Public IP | 15.206.50.15 (Elastic IP) |
| Firewall | security group `trading-api-sg`: 80 + 443 only, **no SSH** |
| Shell access | AWS console → EC2 → instance → Connect → **Session Manager** |
| App folder | `/home/ubuntu/app` (systemd unit `trading-api`, nginx in front) |
| Release bucket | `trading-backend-deploy-641127253711-aps1` (`releases/`, auto-deleted after 30 days) |

## Updating the code (normal case): push to `main`

Every push to `main` on GitHub runs `.github/workflows/deploy.yml`:

1. **check** - installs `requirements.txt` and imports `api` (a broken
   import never reaches the server).
2. **deploy** - signs in to AWS with GitHub OIDC (role
   `github-trading-deploy`, usable only by `jhangikhel/trading-backend` on
   `main`; no AWS keys are stored in GitHub), uploads `*.py` +
   `requirements.txt` to the release bucket, then tells the server via
   SSM Run Command to download it and run `server/update_code.sh`.
3. **health check** - `GET /health` on the public URL.

The workflow reads these repository variables (GitHub → Settings →
Secrets and variables → Actions → Variables):

| Variable | Value |
|---|---|
| `AWS_REGION` | `ap-south-1` |
| `AWS_ROLE_ARN` | `arn:aws:iam::641127253711:role/github-trading-deploy` |
| `DEPLOY_BUCKET` | `trading-backend-deploy-641127253711-aps1` |
| `INSTANCE_ID` | `i-00c96266f50cb8f7e` |
| `API_URL` | `https://15-206-50-15.sslip.io` |

You can also re-run it from the Actions tab ("Run workflow").

A deploy never touches `trading_data/` (positions, trade history,
encrypted Delta credentials), the HTTPS certificate, the admin token or the
CORS list.

## Manual deploy from your PC

```powershell
powershell -File deploy\deploy_backend.ps1
```

Same steps as the workflow, using the AWS CLI profile `trading-mumbai`.

## Admin token

Generated once on the server; never printed in deploy logs. To read it,
open a Session Manager shell on the instance and run:

```bash
sudo grep ADMIN_TOKEN /etc/trading-api.env
```

## Server scripts (`server/`)

Only needed when building a **new** server (they were run once through
SSM for the current one):

1. `1_setup_server.sh` - Python venv, systemd service, nginx (temporarily
   with HTTP Basic Auth).
2. `2_enable_https.sh [hostname]` - Let's Encrypt certificate + HTTP→HTTPS
   redirect. Default hostname is `15-206-50-15.sslip.io`; pass your own
   domain once its DNS A record points at the server.
3. `3_enable_token_auth.sh [hostname]` - removes Basic Auth, generates the
   admin token (stored in root-only `/etc/trading-api.env`), sets CORS and
   rate-limits report/backtest generation.

Other:
- `set_cors.sh "<origin1>,<origin2>"` - replace the list of frontend
  origins allowed to call the API (e.g. when the dashboard gets a new
  domain), then restarts the API.
- `update_code.sh` - used by every deploy.

## Access model

- `GET` endpoints are public (status, positions, trades, charts, reports,
  backtests). Report/backtest generation is limited to 4 requests/minute
  per IP by nginx.
- Every `POST`/`DELETE` and `GET /logs` needs
  `Authorization: Bearer <ADMIN_TOKEN>`. The dashboard sends it after you
  use its "Unlock controls" button.
- Locally (`uvicorn api:app --reload`) `ADMIN_TOKEN` is unset, so nothing is
  protected and a warning is logged at startup.
