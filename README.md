# Price Action Trade Plan & Backtest API

This project generates multi-timeframe (4H / 1H / 15M) price-action trade
plans, Iron Condor option structures, and a walk-forward strategy backtester
for **BTC, ETH, Gold (XAUT), Silver (SLVON), and SOL** on Delta Exchange —
delivered as PDF reports, either by running the scripts directly or by
calling a FastAPI web service.

> **This is the backend project.** The React dashboard lives in its own
> project, `trading-frontend` (a sibling folder / separate repository).
>
> **Related guides:** [deploy/README.md](deploy/README.md) for the current
> AWS deployment and how to push updates,
> [RUNNING_ON_ANOTHER_MACHINE.md](RUNNING_ON_ANOTHER_MACHINE.md) for setting
> it up on a new computer, and [GCP_DEPLOYMENT.md](GCP_DEPLOYMENT.md) (older,
> single-VM GCP guide with architecture diagrams).

---

## 1. Prerequisites

- **Python 3.10+** (tested on Python 3.14)
- Internet access (the scripts pull live market data from Delta Exchange's
  public API — no API key required for any feature in this project)
- Windows, macOS, or Linux — all commands below are PowerShell, use the
  POSIX equivalents (`source`, `/`) on macOS/Linux

---

## 2. Installation

Run these commands from inside this folder (`trading-backend/`).

### Step 1 — Create a virtual environment (recommended)

```powershell
python -m venv venv
venv\Scripts\activate        # Windows
# source venv/bin/activate   # macOS / Linux
```

### Step 2 — Install the dependencies

```powershell
pip install -r requirements.txt
```

This installs: `fastapi`, `uvicorn`, `pandas`, `numpy`, `matplotlib`,
`mplfinance`, `reportlab`, `requests`, `cryptography`, `APScheduler` —
pinned versions, validated to install cleanly on a fresh machine. The last
two (`cryptography`, `APScheduler`) are only used by the optional
automated-trading feature described in section 6.

### Step 3 — Verify the install

```powershell
python -c "import api; print('OK')"
```

If this prints `OK`, everything is installed correctly.

---

## 3. Running the FastAPI Web Service (recommended way to use this project)

Start the server:

```powershell
uvicorn api:app --reload --port 8000
```

Once running, open your browser to:

| URL | What it is |
|---|---|
| `http://127.0.0.1:8000/docs` | **Swagger UI** — interactive API docs, click "Try it out" to call endpoints from the browser |
| `http://127.0.0.1:8000/redoc` | ReDoc — alternative read-only API docs |
| `http://127.0.0.1:8000/openapi.json` | Raw OpenAPI schema |

### Available endpoints

**`GET /report/latest`** — no parameters needed.
Pulls fresh live data, re-runs the full price-action + options + Iron
Condor analysis, and returns a brand-new PDF trade plan. Takes ~30-90
seconds.

```powershell
curl http://127.0.0.1:8000/report/latest -o Live_Report.pdf
```

**`GET /backtest?from_date=YYYY-MM-DD&to_date=YYYY-MM-DD`**
Runs the strategy backtest over the given date range ($1,000 starting
capital, 5% risk per trade, compounding) and returns a PDF report. Max
range is 180 days per request.

```powershell
curl "http://127.0.0.1:8000/backtest?from_date=2026-08-07&to_date=2026-10-06" -o Backtest_Report.pdf
```

**`GET /backtest/data?from_date=YYYY-MM-DD&to_date=YYYY-MM-DD`**
Same backtest engine, but returns structured JSON (summary, by-symbol/
by-tier breakdown, full trade log, equity curve) instead of a PDF - used
by the dashboard's Backtest page, faster since it skips PDF rendering.

**`GET /health`** — simple health check, returns server status/time.

**`GET /charts/list`** / **`POST /charts/regenerate`** — list or
regenerate the annotated candlestick chart images (served statically at
`/static/charts/...`) that power the dashboard's Charts page.

**`GET /logs`** / **`DELETE /logs`** — read (with optional `level`,
`source`, `search`, `limit` filters) or clear the centralized application
log (see `app_logger.py`) that powers the dashboard's Logs page. Every
unhandled exception anywhere in the API is automatically captured here
with a full traceback.

Every call writes its own uniquely-named, timestamped PDF into
`reports/live/` or `reports/backtest/` — nothing is ever overwritten.

---

## 4. Running the Pipeline Manually (without the API)

If you prefer to run the steps yourself instead of through the API:

### Live trade-plan PDF
```powershell
python fetch_data.py        # pull live 4H/1H/15M candles for all 5 assets
python analyze.py           # run the MTF-TASR price-action analysis
python chart_gen.py         # render annotated candlestick charts
python options_fetch.py     # pull live BTC/ETH/Gold option chains
python options_summary.py   # summarize option strikes/premiums
python iron_condor.py       # construct Iron Condor structures
python condor_chart.py      # render Iron Condor payoff diagrams
python build_pdf.py         # compile everything into the final PDF
```
Output: `reports/live/Price_Action_Report_<timestamp>.pdf`

### Backtest PDF
```powershell
python backtest.py 2026-08-07 2026-10-06        # from_date to_date
python build_backtest_pdf.py <run_id>           # run_id is printed by backtest.py
```
Output: `reports/backtest/Backtest_Report_<from>_to_<to>_<timestamp>.pdf`

### Live option-chain inspector (utility)
```powershell
python today_chain_fetch.py   # pulls today's full BTC/ETH option chain -> data/today_chain.json
```

---

## 5. Project Structure

```
trading-backend/
├── api.py                      # FastAPI app (the web service)
├── trading_api.py               # trading-automation REST endpoints (mounted into api.py)
├── trading_scheduler.py         # 10-minute APScheduler job (signal detection + execution)
├── risk_manager.py              # position sizing, daily-loss breaker, trade/decision log
├── credential_store.py          # Fernet-encrypted Delta Exchange API credential storage
├── delta_broker.py               # HMAC-signed Delta Exchange India REST client
├── news.py                      # free/keyless market-news ticker feed (CoinDesk RSS)
├── app_logger.py                # centralized application log (app_logs table, filterable)
├── db.py                        # database layer: MySQL (prod) / SQLite (local), full schema
├── analysis_store.py            # saves/loads pipeline + backtest results in the database
├── auth.py                      # login (OAuth2 password flow), JWT, roles, bcrypt
├── manage_users.py              # CLI: create users, set passwords, enable/disable
├── migrate_to_db.py             # one-time import of the old JSON/SQLite files
├── db/schema.sql                # MySQL DDL generated from db.py
├── requirements.txt             # pinned Python dependencies
│
├── fetch_data.py             # live candle fetcher (recent window)
├── fetch_data_range.py       # historical candle fetcher (date range, for backtesting)
├── analyze.py                 # core price-action engine (swings, trend, S/R, targets, indicators)
├── chart_gen.py               # candlestick chart renderer
├── options_fetch.py           # live options chain fetcher (BTC/ETH/Gold)
├── options_summary.py         # options summary table builder
├── iron_condor.py             # Iron Condor structure builder
├── condor_chart.py            # Iron Condor payoff diagram renderer
├── build_pdf.py                # live trade-plan PDF compiler
│
├── backtest.py                 # walk-forward strategy backtest engine
├── build_backtest_pdf.py       # backtest PDF compiler
├── today_chain_fetch.py        # utility: pull today's full option chain
│
├── deploy/                   # AWS deploy script + server provisioning scripts (see deploy/README.md)
├── docs/images/               # architecture diagrams referenced by GCP_DEPLOYMENT.md
├── docs/samples/              # example generated PDF reports
│
├── data/                     # live pipeline's candle CSV cache
├── data_backtest/            # per-run candle CSVs + equity chart (results are in the database)
├── charts/                   # generated chart PNGs (served to signed-in users)
├── trading_data/             # local dev only: SQLite dev database + credentials key file (never commit)
└── reports/
    ├── live/                 # generated live trade-plan PDFs
    └── backtest/             # generated backtest PDFs
```

See also: [RUNNING_ON_ANOTHER_MACHINE.md](RUNNING_ON_ANOTHER_MACHINE.md)
and [GCP_DEPLOYMENT.md](GCP_DEPLOYMENT.md).

---

## 6. Automated Trading (Paper & Live) — Delta Exchange India

This project includes an **optional, opt-in** automated trading system on
top of the same price-action engine used by the PDF reports: a React
dashboard + a 10-minute scheduler that can simulate trades (paper mode,
the default) or place **real orders with real money** on Delta Exchange
India (live mode, which requires explicit confirmation to ever enable).

> ⚠️ **FINANCIAL RISK DISCLAIMER**: Live mode places real orders on a real
> exchange with real money. Trading carries substantial risk of loss. This
> system includes safety controls (mandatory stop-loss on every trade,
> position-size limits, a daily-loss circuit breaker, a kill switch) but
> **no automated trading system can guarantee profit or eliminate risk**.
> Use live mode entirely at your own risk, start with small size, and
> monitor it closely. Paper mode is the default and is strongly
> recommended until you fully understand and trust the system's behavior.

### 6.1 Architecture

| Component | File | Purpose |
|---|---|---|
| Credential storage | `credential_store.py` | Fernet-encrypted-at-rest storage of your Delta API key/secret. Never logs or returns the secret — only a masked preview. |
| Broker client | `delta_broker.py` | HMAC-signed REST client for Delta Exchange India (balances, positions, orders, bracket entries with mandatory SL). |
| Risk manager | `risk_manager.py` | Database-backed state: risk config, paper/live mode, open positions, trade history, decision log, daily P&L / circuit breaker. |
| Scheduler | `trading_scheduler.py` | APScheduler job (every 10 minutes) that scans all 5 symbols using the same MTF-TASR signal logic as the backtester, and opens/closes positions through the risk manager. State (running flag, timing, per-symbol snapshot) is mirrored to the `scheduler_state` table and auto-resumes on backend restart. |
| API | `trading_api.py` (mounted into `api.py`) | REST endpoints for credentials, mode, config, scheduler control, decisions/trades/positions, and the kill switch. |
| News feed | `news.py` | Free, keyless crypto market news (CoinDesk RSS) powering the dashboard's header ticker. |
| Frontend | separate `trading-frontend` project (React + Vite + React Router) | Multi-page dashboard — see 6.3 below for the page layout. |

### 6.2 Safety defaults (live mode)

- **Paper mode by default** — no real order is ever placed unless you
  explicitly switch to live mode.
- **Switching to live requires**: (1) valid credentials already saved, (2)
  those credentials passing a live `test_connection()` call, **and** (3)
  sending the exact confirmation phrase
  `I UNDERSTAND THE RISK AND WANT TO TRADE LIVE` — there is no accidental
  path into live mode.
- **Every live entry has a mandatory stop-loss.** If stop-loss placement
  ever fails after the entry fills, the code immediately attempts an
  emergency market-close of the position rather than leaving it unprotected.
- **Position-sizing** is fixed-fractional: `risk_amount = equity × risk_per_trade_pct`,
  capped at 10% per trade (hard limit enforced by the API).
- **Max concurrent positions** (default 3) and a **daily loss circuit
  breaker** (default 8% of equity) block all new entries once tripped.
- **Kill switch** — one click/call stops the scheduler and flattens every
  open position (cancels resting orders, market-closes any live exposure).

### 6.3 Running it

**Backend** (from `trading-backend/`, same server as the PDF API):
```powershell
uvicorn api:app --reload --port 8000
```
New trading endpoints are mounted under `/trading/*` (see `/docs` for the
full interactive list) — credentials, mode, config, scheduler start/stop/
run-once, status, positions, trades, decisions, and kill-switch. A
`/news/latest` endpoint also serves the header news ticker.

**Frontend** (separate terminal, from the `trading-frontend` project folder):
```powershell
npm install     # first time only
npm run dev
```
Then open `http://localhost:5173`. The dashboard polls the backend every
8 seconds and talks to it at `http://127.0.0.1:8000` (CORS is already
configured in `api.py` for `localhost:5173`).

**Pages** (via the hamburger menu ☰ in the top app bar, which toggles the
left sidebar):
- **Dashboard** (`/`) — credentials, paper/live mode toggle, and open
  positions.
- **Scheduler** (`/scheduler`) — start/stop/run-once controls, scheduler
  timing (status, next run, last run, daily loss breaker), and a live
  "Tracked Symbols" table (current bias/price/last action/reason per
  symbol, refreshed every scan cycle).
- **Decision Log** (`/decisions`) — the full decision audit trail,
  filterable by rows-to-fetch, symbol, action type, a reason-text search,
  and a from/to date-time range, with a "showing X of Y" summary.
- **Risk Management** (`/risk-config`) — risk per trade %, max concurrent
  positions, daily loss breaker %, and paper starting equity, on its own
  dedicated page.
- **Trade History** (`/trades`) — the closed-trade log with rows-to-fetch
  and symbol filters, plus a win/loss/total-P&L summary card.
- **Kill Switch** (`/kill-switch`) — the emergency stop-and-flatten-all
  control, on its own dedicated page.
- **Charts** (`/charts`) — annotated candlestick charts (symbol/timeframe
  selector) reusing the exact same chart images the PDF reports embed, a
  "Regenerate All Charts" button to refresh them from live data on demand,
  and a cumulative-P&L equity curve built from closed trades.
- **Backtest** (`/backtest`) — pick a from/to date range and run the
  walk-forward MTF-TASR backtest directly from the dashboard: summary
  stats, an equity curve, by-symbol and by-confluence-tier breakdowns,
  the full trade log, and a "Download PDF Report" button for the same
  PDF the `GET /backtest` endpoint produces.
- **Live Report** (`/live-report`) — every annotated chart embedded in
  the live PDF (4H/1H/15M candlesticks + Iron Condor payoff diagrams, for
  every symbol), grouped by symbol, plus a "Generate & Download Latest
  Report" button that regenerates everything from fresh data, downloads
  the resulting PDF with its real filename, and refreshes the charts
  shown on the page to match.
- **Logs** (`/logs`) — the centralized application error/info log (every
  unhandled exception app-wide, plus report/backtest/chart generation and
  scheduler/credential/mode lifecycle events), filterable by level,
  source, and free-text search, with expandable per-entry details
  (tracebacks, request params) and a "Clear All Logs" action.

The header also shows a scrolling **market news ticker** (free, keyless
CoinDesk RSS feed — a live Twitter/X feed would require developer API
credentials, which were intentionally not requested; see `news.py`'s
docstring for details).

### 6.4 Typical workflow

1. Start the backend and frontend as above. Dashboard opens in **paper
   mode** by default — nothing real happens yet.
2. (Optional, only for live trading) On the **Dashboard** page, enter your
   Delta Exchange India API key/secret in the Credentials card and save —
   they're encrypted at rest under `trading_data/`. Click "Test Connection"
   to verify they work.
3. Adjust risk settings if desired (risk per trade %, max concurrent
   positions, daily loss breaker %) on the dedicated **Risk Management**
   page.
4. Go to the **Scheduler** page and click **Start Scheduler** — it will
   scan all 5 symbols every 10 minutes using the exact same confirmed-
   signal logic validated by the backtester, and log every decision
   (trade or skip, with reasoning) to the Decision Log. The same page's
   "Tracked Symbols" table shows each symbol's current bias/price/last
   action in real time. In paper mode, qualifying signals open simulated
   positions with simulated P&L.
5. Visit the **Decision Log** page any time for the full, filterable audit
   trail of every decision the scheduler has made, and the **Trade
   History** page for a filterable closed-trade log with a win/loss/P&L
   summary.
6. Only once you're comfortable with the paper-mode behavior, consider
   switching to live mode on the Dashboard page (requires the confirmation
   phrase above). Keep the dashboard open and monitor the Positions table,
   Trade History, and Decision Log.
7. Use the **Kill Switch** page at any time to immediately stop the
   scheduler and flatten all open positions.

### 6.4a Configuration (`.env`)

Every setting (database URL, TLS CA, JWT secret and lifetime, credentials
key, CORS origins) is listed and explained in [`.env.example`](.env.example).
Copy it to `.env` for local development - the app loads it automatically.
On the server the same variables live in `/etc/trading-api.env`, and real
environment variables always take precedence over `.env`. Never commit
`.env` (it's git-ignored); the template must never hold real secrets.

### 6.5 Data location (database)

All state lives in one database (see `db.py`; MySQL DDL in `db/schema.sql`):

| Area | Tables |
|---|---|
| Users / login | `users` (bcrypt password hash, role, lockout, token version) |
| Trading | `risk_config`, `trading_mode`, `positions`, `trades`, `decisions`, `daily_pnl`, `scheduler_state`, `broker_credentials` |
| Logging | `app_logs` (the Logs page) |
| Live report pipeline | `market_tickers`, `trade_plans`, `options_plans`, `options_summaries`, `iron_condors`, `option_chain_snapshots` |
| Backtests | `backtest_runs`, `backtest_trades`, `backtest_equity_points` |

- **Production:** MySQL 8.4 on Amazon RDS (see `deploy/README.md`), set
  through `DATABASE_URL`. Tables are created automatically on startup.
- **Local development:** with no `DATABASE_URL`, a SQLite file
  `trading_data/local_dev.db` is used - nothing to install.
- Delta credentials are stored encrypted (Fernet) in `broker_credentials`;
  the key comes from `CREDENTIALS_KEY` (server; several comma-separated
  keys allow rotation, see `deploy/README.md`) or `trading_data/.keyfile`
  (local), never from the database. Passwords are bcrypt hashes. In
  production the database connection is TLS-only and the storage is
  KMS-encrypted.
- Indexes match the app's queries (e.g. Logs page filters, newest analysis
  batch, paper P&L sum); indexes added later are created on startup for
  existing tables.
- Candle CSVs (`data/`, `data_backtest/`), chart PNGs and PDFs stay on disk.

The scheduler's running state is durable across restarts: if the API stops
while the scheduler was running, the next start reads `scheduler_state` and
resumes it. The dashboard's "Tracked Symbols" table reads the same row's
per-symbol snapshot.

### 6.4b Minimum reward: T1 at least 1.5x the stop distance

T1 must be at least 1.5x as far from the entry as the stop-loss
(`trade_rules.enforce_min_reward`, `MIN_T1_R = 1.5`). A closer T1 is moved
out to exactly 1.5R; the stop-loss stays where the structure puts it. T2/T3
keep their levels when already beyond the new T1, otherwise they are pushed
out (T2 = T1 + 0.5R, T3 = T2 + 0.5R). Example: BUY @100, SL 90 -> T1 at
least 115. Applies to the price-action and SMC plans (so live trading,
backtests, Charts levels and the PDF) and to Price Trigger rules; live and
paper entries re-apply it at the actual fill price. It replaced the earlier
"stop-loss at most 2x the T1 distance" cap. Plans list changes in
`plan["target_adjustments"]`.

### 6.4d Strategies: one engine for backtests and live trading

`strategy_core.py` runs every strategy the same way in the backtest and in
the live/paper scheduler (verified bar-by-bar: identical entries, stops and
targets):

- A 1H bar is tested against the plan built from the 300 CLOSED 1H bars
  before it and the 4H bars closed by then; swings/EMAs/RSI are computed on
  that window only (no look-ahead). Live, each strategy is evaluated once per
  newly closed 1H bar and fills at market; the backtest fills at the level.
- Exits: three targets + trailing stop (6.4c) and a 72-hour time exit.
- Strategies: `strategy_pa.py` (price action, MTF-TASR) and `smc.py`
  (Smart Money Concepts: first retest of a fresh 1H order block or fair
  value gap in the 4H trend direction; targets at swing liquidity / 4H
  levels). The scheduler trades both (price action first; one position per
  symbol, tagged with its `strategy`).
- Charts levels, the Price Triggers prefill and the PDF report use the
  price-action plan for the next 1H bar from the same engine.
- Backtests: `backtest.py` (price action, `/backtest`, `/backtest/data`) and
  `smc_backtest.py` (`/smc/backtest/data`, run ids prefixed `smc_`); symbols
  run in parallel processes. `/smc/setups` shows the live SMC plan per symbol.

### 6.4e Strategy settings chosen by backtest

Optional confirmations live in the strategies as switches (`smc.FILTERS`,
`strategy_pa.OPTIONS`); the defaults were chosen by walk-forward studies -
pick on 120 days (2026-07-17..11-13), confirm on the next 30 unseen days
(11-14..12-13), keep a switch only if the profit factor goes up without a
higher max drawdown. Re-run with `python research/smc_filters.py` and
`python research/pa_indicators.py` (options: `--base`, `--candidates`, dates).

| Strategy | Switched on | Profit factor (tune / unseen) | Max drawdown (tune / unseen) |
|---|---|---|---|
| SMC, before | - | 1.42 / 1.11 | 53% / 62% |
| SMC, now | `rejection` (touching bar closes back out of the zone as a rejection) + `htf` (1H zone overlaps a 4H OB/FVG or sits at a 4H level) | 2.67 / 1.82 | 21% / 19% |
| Price action, before | - | 6.52 / 7.46 | 23% / 5% |
| Price action, now | `adx` (trend setups only when 4H ADX(14) > 20) | 6.51 / 9.60 | 14% / 5% |

Tested and left off: SMC `pd`, `rsi_ema`, `sweep`, `volume`, `ltf` (15m
structure shift), `cooldown`; price action `ema200`, `atr_stop`.

### 6.4c Three targets and trailing stop

Every futures position (strategy and Price Trigger rules, paper and live)
exits in three parts (`trade_rules.py`, `exit_manager.py`):

| Event | Exit | Stop moves to |
|---|---|---|
| T1 reached | 65% of the original size | entry (breakeven) |
| T2 reached | 25% | T1 |
| T3 reached | the rest (10%) | - |

- Levels: T1/T2 from the strategy (or the rule), T3 = the next 4H level
  beyond T2, else T2 + (T2 - T1). Rules default T2 = T1 + (T1 - entry).
- Positions keep `take_profit` (T1), `take_profit_2/3`, `initial_size`,
  `initial_stop_loss`, `targets_hit`; `stop_loss` is the current (trailing)
  stop. Each partial exit is its own trade row (T1, T2, T3, SL, BE_STOP,
  T1_STOP).
- Paper: checked every 15 s by the price monitor and on every strategy
  cycle (compare-and-set on `targets_hit`, so never double-booked).
- Live: entry + reduce-only stop + three reduce-only limit take-profits
  (contracts split 65/25/10, rounded, earlier targets first: 1 -> 1/0/0,
  2 -> 1/1/0, 10 -> 7/2/1). When a target fills the stop order is replaced
  at the new level; if that fails the rest is closed at market.
- Backtests simulate the same exits (stop checked first within a bar); a
  trade's `exit_price` is the size-weighted average, `exit_reason` the
  furthest target reached, `exits` lists each part.

### 6.5a Options (Price Triggers -> Options tab)

`options_market.py` (public Delta data: chain, quotes, IV/greeks, candles),
`options_trading.py` (orders, positions, triggers, expiry) and
`options_api.py` (`/options/*`). BTC, ETH and XAUT options; prices are per
1 coin, one contract = `contract_value` coins.

- Buy or sell any call/put now, or when the underlying crosses a price
  (option triggers, checked by the price-trigger monitor every 15 s).
- Positions net per option and mode (`option_positions`); every fill,
  realized P&L and fee is in `option_fills`. Realized P&L counts toward the
  daily loss breaker and paper equity.
- Paper fills at the live bid/ask (limit orders only if marketable). Live
  orders are always immediate-or-cancel limit orders ("market" = ask/bid
  plus max slippage), recording only what filled.
- Safety: `max_option_contracts` per position (Risk Management), live orders
  need confirmation, opening a short needs the phrase `SELL OPTIONS`,
  triggers keep their mode, the kill switch closes option positions too,
  expired positions are settled at intrinsic value (approximate settlement
  price for the record; Delta settles live accounts itself).

### 6.6 Sign-in and users

Every endpoint except `GET /health` and `POST /auth/login` needs a JWT
(`Authorization: Bearer <token>`), obtained from `POST /auth/login`
(OAuth2 password flow). `admin` users can change anything; `viewer` users
can only read. Admins manage users on the dashboard's **Users** page
(backed by the admin-only `/users` API in `users_api.py`), or on the
server with:

```bash
python manage_users.py create alice --role viewer   # prompts for the password
python manage_users.py set-password admin           # signs out all its sessions
python manage_users.py list
```

Locally, without `JWT_SECRET`, a random secret is used per process (you're
signed out whenever the API restarts) - fine for development.

## 7. Troubleshooting

- **`[Errno 10048] ... only one usage of each socket address`** — port 8000
  is already in use (e.g. a previous server still running). Either stop
  that process or start on a different port: `uvicorn api:app --port 8001`.
- **`findfont: Failed to find font weight ...` warnings** — harmless
  matplotlib font-substitution warnings, safe to ignore.
- **Backtest/report request times out in a plain browser tab** — large
  date ranges or first-time runs can take 30-90+ seconds; this is normal
  for fresh data fetches. Use the Swagger UI or `curl`/`Invoke-WebRequest`
  with no client-side timeout, or increase your HTTP client's timeout.
- **Date range validation errors on `/backtest`** — `to_date` must be after
  `from_date`, cannot be in the future, and the range cannot exceed 180 days.
