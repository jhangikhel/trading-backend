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
| Database | Amazon RDS MySQL 8.4 `trading-db` (db.t4g.micro, encrypted, private, 7-day backups, deletion protection) |
| DB endpoint | `trading-db.c7eo8eowwui7.ap-south-1.rds.amazonaws.com:3306`, database `trading` |
| DB access | security group `trading-db-sg`: port 3306 only from `trading-api-sg`; TLS required (parameter group `trading-mysql84`: `require_secure_transport=1`), the app verifies the server certificate (`DB_SSL_CA`) |
| DB logs | slow queries (> 1 s) and errors → CloudWatch Logs `/aws/rds/instance/trading-db/{slowquery,error}` |
| DB users | `trading_app` (app, privileges on `trading.*` only; password in `/etc/trading-api.env`) · `dbadmin` (master; password in Secrets Manager `trading/rds-master`) |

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

A deploy never touches the database, the HTTPS certificate,
`/etc/trading-api.env` (DB URL, JWT secret, credentials key, CORS list).
New tables are created automatically when the API starts.

## Manual deploy from your PC

```powershell
powershell -File deploy\deploy_backend.ps1
```

Same steps as the workflow, using the AWS CLI profile `trading-mumbai`.

## Users and sign-in

The dashboard and API use username/password sign-in with JWTs (see the
backend README, section 6.6). Manage users from a Session Manager shell:

```bash
cd ~/app && sudo bash -c 'set -a; . /etc/trading-api.env; set +a; sudo -E -u ubuntu ./venv/bin/python manage_users.py list'
# same pattern for: create <name> --role admin|viewer, set-password <name>, disable <name>
```

`/etc/trading-api.env` (root-only, on the encrypted EBS volume; same
variables as [`.env.example`](../.env.example)) holds
`DATABASE_URL`, `DB_SSL_CA`, `JWT_SECRET`, `CREDENTIALS_KEY` and
`CORS_ALLOWED_ORIGINS`. Changing `JWT_SECRET` signs everyone out.

## Sensitive data

| What | How it is protected |
|---|---|
| Delta API key + secret | encrypted in the app (Fernet: AES-128-CBC + HMAC-SHA256) before it reaches the database; the key (`CREDENTIALS_KEY`) is not in the database |
| Login passwords | bcrypt hashes (cost 12) - one-way, never decryptable |
| Database at rest, backups, snapshots | RDS storage encryption (AWS KMS) |
| Database in transit | TLS 1.2+ required by the server, certificate verified by the app |
| Server disk (env file, charts, PDFs) | encrypted EBS volume |
| DB master password | AWS Secrets Manager `trading/rds-master` (rotated after setup) |

**Rotating the credentials key** (no need to re-enter the Delta keys):

```bash
cd ~/app && sudo -u ubuntu ./venv/bin/python credential_store.py newkey   # prints NEW
# edit /etc/trading-api.env:  CREDENTIALS_KEY=NEW,OLD   then: sudo systemctl restart trading-api
sudo bash -c 'set -a; . /etc/trading-api.env; set +a; sudo -E -u ubuntu ./venv/bin/python credential_store.py rotate'
# edit /etc/trading-api.env:  CREDENTIALS_KEY=NEW   then: sudo systemctl restart trading-api
```

## Server scripts (`server/`)

Only needed when building a **new** server (they were run once through
SSM for the current one):

1. `1_setup_server.sh` - Python venv, systemd service, nginx (temporarily
   with HTTP Basic Auth).
2. `2_enable_https.sh [hostname]` - Let's Encrypt certificate + HTTP→HTTPS
   redirect. Default hostname is `15-206-50-15.sslip.io`; pass your own
   domain once its DNS A record points at the server.
3. `3_enable_token_auth.sh [hostname]` - removes Basic Auth, sets CORS and
   rate-limits report/backtest generation (the admin token it creates is
   removed again by step 4).
4. `4_enable_mysql_jwt.sh` - with `DB_HOST`, `DB_MASTER_USER`,
   `DB_MASTER_PASSWORD` set: creates database `trading` and user
   `trading_app`, generates `JWT_SECRET` and `CREDENTIALS_KEY`, adds the
   nginx rate limit for `/auth/login` (10/min per IP).
5. Deploy the code, then `migrate_to_db.py` (imports old files, if any) and
   `manage_users.py create admin --role admin`.

Other:
- `set_cors.sh "<origin1>,<origin2>"` - replace the list of frontend
  origins allowed to call the API (e.g. when the dashboard gets a new
  domain), then restarts the API.
- `update_code.sh` - used by every deploy.

## Access model

- Public: `GET /health` and `POST /auth/login` only.
- Every other endpoint needs `Authorization: Bearer <JWT>` from
  `POST /auth/login`. Tokens last 8 hours; changing a password revokes
  that user's older tokens.
- Role `viewer`: all reads. Role `admin`: also every `POST`/`DELETE`
  (credentials, mode, risk config, scheduler, kill switch, chart
  regeneration) and `GET /logs`.
- Report/backtest generation is limited to 4 requests/minute per IP and
  sign-in attempts to 10/minute per IP by nginx; 5 wrong passwords lock an
  account for 15 minutes.
- Locally (`uvicorn api:app --reload`) without `DATABASE_URL`/`JWT_SECRET`
  the API uses SQLite and a per-process JWT secret; create a user with
  `python manage_users.py create admin --role admin`.
