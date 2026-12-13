# Deploying to Google Cloud Platform (GCP)

This guide walks through deploying the full stack (FastAPI backend + React
dashboard) to a single GCP Compute Engine VM — the simplest reliable option
given the app's design: a long-running background scheduler (APScheduler),
a local SQLite database, and Fernet-encrypted credential files on disk.
These all assume a persistent, always-on process, which is why a VM is
recommended over a stateless/serverless option like Cloud Run (see
[§8](#8-why-not-cloud-run) for details on that tradeoff).

> ⚠️ This app can place **real orders with real money** once switched to
> live mode (see the main [README.md](README.md#6-automated-trading-paper--live--delta-exchange-india)).
> Deploying it to the cloud does not change that risk — if anything,
> treat a publicly reachable deployment with *more* caution (strong
> firewall rules, HTTPS, and anyone who can log in should be trusted).

## Architecture overview

![Architecture overview](docs/images/architecture_overview.png)

The React dashboard talks to the FastAPI backend over HTTP/JSON. The
backend signs requests to Delta Exchange India with HMAC-SHA256, pulls
public market news from CoinDesk's RSS feed, and persists all state
(risk config, positions, trade history, decision log, encrypted API
credentials) under `trading_data/` on local disk.

## GCP deployment topology

![GCP deployment topology](docs/images/gcp_deployment_topology.png)

---

## 1. Prerequisites

- A GCP project with billing enabled.
- The [`gcloud` CLI](https://cloud.google.com/sdk/docs/install) installed
  and authenticated locally (`gcloud init`), **or** use the Cloud Console
  web UI for the equivalent manual steps.
- Your Delta Exchange India API key/secret ready (optional — only needed
  if/when you plan to use live mode; not required to deploy or run in
  paper mode).

## 2. Create the Compute Engine VM

```bash
gcloud compute instances create trading-dashboard-vm \
  --project=YOUR_PROJECT_ID \
  --zone=asia-south1-a \
  --machine-type=e2-small \
  --image-family=ubuntu-2204-lts \
  --image-project=ubuntu-os-cloud \
  --boot-disk-size=20GB \
  --tags=http-server,https-server
```

- `e2-small` (2 vCPU burst, 2GB RAM) is enough for this workload (one
  Python process + nginx); upgrade to `e2-medium` if you add more symbols
  or heavier analysis later.
- Pick a `--zone` close to you / close to Delta Exchange's servers (India
  region, e.g. `asia-south1-a`) to minimize API latency.

## 3. Open the firewall

```bash
gcloud compute firewall-rules create allow-trading-dashboard \
  --allow=tcp:80,tcp:443 \
  --target-tags=http-server,https-server \
  --direction=INGRESS
```

Only open **80/443** (served by nginx). Do **not** expose port 8000
(the raw FastAPI backend) to the public internet — nginx should be the
only public entry point, reverse-proxying `/api/*` to `127.0.0.1:8000`
internally (see §6).

## 4. SSH in and install prerequisites

```bash
gcloud compute ssh trading-dashboard-vm --zone=asia-south1-a
```

Once connected:

```bash
sudo apt update
sudo apt install -y python3.11 python3.11-venv python3-pip nginx git
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
sudo apt install -y nodejs
```

## 5. Get the code onto the VM

```bash
# Option A: git clone (if you have a repo)
git clone <your-repo-url> app
cd app/pa_analysis

# Option B: upload from your local machine instead of git
#   (run this from your LOCAL machine, not the VM)
#   gcloud compute scp --recurse ./pa_analysis trading-dashboard-vm:~/app --zone=asia-south1-a
```

## 6. Set up and run the backend

```bash
cd ~/app/pa_analysis   # adjust path to wherever you placed it
python3.11 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python -c "import api; print('OK')"   # sanity check
```

Create a systemd service so the backend survives reboots and crashes —
**this also means the scheduler's "was running before restart" auto-resume
feature (see README.md §6.1) works correctly across VM reboots**:

```ini
# /etc/systemd/system/trading-api.service
[Unit]
Description=Delta Exchange Trading Dashboard - FastAPI backend
After=network.target

[Service]
Type=simple
User=YOUR_LINUX_USER
WorkingDirectory=/home/YOUR_LINUX_USER/app/pa_analysis
Environment="CORS_ALLOWED_ORIGINS=https://yourdomain.com,http://YOUR_VM_EXTERNAL_IP"
ExecStart=/home/YOUR_LINUX_USER/app/pa_analysis/venv/bin/uvicorn api:app --host 127.0.0.1 --port 8000
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now trading-api
sudo systemctl status trading-api   # verify it's running
curl http://127.0.0.1:8000/health   # should return {"status":"ok",...}
```

The `CORS_ALLOWED_ORIGINS` environment variable controls which frontend
origin(s) are allowed to call the API from the browser (added specifically
to support this kind of deployment — see `api.py`). Set it to your actual
domain/IP, comma-separated if you have more than one.

## 7. Build and serve the frontend

Build the React app with the production API URL baked in:

```bash
cd ~/app/pa_analysis/frontend
npm install
VITE_API_BASE_URL=https://yourdomain.com/api npm run build
```

(If you don't have a domain yet, you can instead point this directly at
the backend port, e.g. `VITE_API_BASE_URL=http://YOUR_VM_EXTERNAL_IP:8000`
— but then you must also open port 8000 in the firewall and add that
same origin to `CORS_ALLOWED_ORIGINS` above. The nginx reverse-proxy path
below avoids needing to expose port 8000 at all, which is the safer
option.)

Configure nginx to serve the build and reverse-proxy `/api/*`:

```nginx
# /etc/nginx/sites-available/trading-dashboard
server {
    listen 80;
    server_name yourdomain.com;   # or _ to match any hostname/IP

    root /home/YOUR_LINUX_USER/app/pa_analysis/frontend/dist;
    index index.html;

    location /api/ {
        proxy_pass http://127.0.0.1:8000/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }

    location / {
        try_files $uri /index.html;
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/trading-dashboard /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx
```

Visit `http://YOUR_VM_EXTERNAL_IP` (or your domain) — you should see the
dashboard, defaulting to **paper mode**.

### HTTPS (recommended before using live mode)

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d yourdomain.com
```

This gets you a free Let's Encrypt certificate and auto-configures nginx
for HTTPS + HTTP→HTTPS redirect. Requires a real domain pointed at the
VM's external IP (an A record) — it won't work against a bare IP address.

## 8. Why not Cloud Run?

Cloud Run (or similar serverless/container platforms) is tempting for its
simplicity and auto-scaling, but doesn't fit this app well without extra
work:
- **The scheduler is an in-process background thread** (APScheduler). A
  Cloud Run instance can be scaled to zero or recycled between requests,
  which would silently stop the 10-minute trading loop. You'd need
  `--min-instances=1` (always-on, so you lose the cost benefit of scale-
  to-zero anyway) and even then, instance restarts/redeploys interrupt
  the scheduler the same way a VM reboot would.
- **SQLite + encrypted credential files live on local disk.** Cloud Run's
  filesystem is ephemeral per-instance — you'd need to mount a Cloud
  Filestore (NFS) volume or migrate to Cloud SQL + Secret Manager, adding
  real complexity for a single-user local-style app.

If you still prefer serverless, the straightforward path is: migrate
`risk_manager.py` to Cloud SQL (Postgres), move `credential_store.py` to
Secret Manager, and run the scheduler as a separate always-on Cloud Run
service with `min-instances=1` (or a Cloud Scheduler-triggered Cloud
Function every 10 minutes, calling `/trading/scheduler/run-once`) instead
of an in-process thread. That's a larger refactor outside the scope of
this guide — the Compute Engine VM approach above works with the code
exactly as-is.

## 9. Backups

`trading_data/` is the only folder with real state (SQLite DB + Fernet
key + encrypted credentials). Back it up periodically:

```bash
# One-off backup to a Cloud Storage bucket
gsutil mb gs://YOUR_UNIQUE_BUCKET_NAME
gsutil -m rsync -r ~/app/pa_analysis/trading_data gs://YOUR_UNIQUE_BUCKET_NAME/trading_data

# Or schedule it with cron, e.g. daily at 2am:
# crontab -e
# 0 2 * * * gsutil -m rsync -r /home/YOUR_LINUX_USER/app/pa_analysis/trading_data gs://YOUR_UNIQUE_BUCKET_NAME/trading_data
```

Alternatively, take a [persistent disk snapshot](https://cloud.google.com/compute/docs/disks/create-snapshots)
of the whole VM on a schedule via GCP's built-in Snapshot Schedule feature
(Console → Compute Engine → Disks → your disk → Create snapshot schedule).

## 10. Cost estimate (rough, India region, on-demand pricing)

| Resource | Approx. monthly cost |
|---|---|
| `e2-small` VM, running 24/7 | ~$13-15 |
| 20GB standard persistent disk | ~$1-2 |
| Firewall rules, static IP (optional) | free / ~$3 if reserved static IP |
| Cloud Storage backups (a few MB/day) | negligible |

Use a [Committed Use Discount](https://cloud.google.com/compute/docs/instances/committed-use-discounts-overview)
or the [Always Free tier](https://cloud.google.com/free) (`e2-micro` in
specific US regions) if cost is a bigger concern than the India-region
latency advantage.

## 11. Troubleshooting

- **`502 Bad Gateway` from nginx** — the backend isn't running or isn't
  listening on 127.0.0.1:8000. Check `sudo systemctl status trading-api`
  and `sudo journalctl -u trading-api -n 50`.
- **Dashboard loads but shows "Cannot reach the trading API"** — the
  built frontend's `VITE_API_BASE_URL` doesn't match how it's actually
  being served; rebuild with the correct value (§7) and make sure
  `CORS_ALLOWED_ORIGINS` on the backend includes that exact origin.
- **Scheduler doesn't resume after a VM reboot** — confirm the systemd
  service is `enabled` (not just `started`): `sudo systemctl is-enabled trading-api`
  should print `enabled`.
- **Certbot fails with a domain validation error** — your domain's DNS A
  record must point at the VM's external IP *before* running certbot, and
  port 80 must be reachable from the internet (check the firewall rule).
