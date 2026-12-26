-- Generated from db.py (python db.py schema). MySQL 8.x, utf8mb4.
-- The app also creates these tables itself on first start.
CREATE DATABASE IF NOT EXISTS trading CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
USE trading;

CREATE TABLE IF NOT EXISTS ai_trades (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	underlying VARCHAR(8) NOT NULL, 
	mode VARCHAR(10) NOT NULL, 
	status VARCHAR(12) NOT NULL, 
	structure VARCHAR(16) NOT NULL, 
	expiry DATETIME(6) NOT NULL, 
	lots INTEGER NOT NULL, 
	legs LONGTEXT NOT NULL, 
	credit FLOAT(53), 
	width FLOAT(53), 
	max_profit_usd FLOAT(53), 
	max_loss_usd FLOAT(53), 
	sl_above FLOAT(53), 
	sl_below FLOAT(53), 
	tp_above FLOAT(53), 
	tp_below FLOAT(53), 
	spot FLOAT(53), 
	fees_usd FLOAT(53), 
	pnl_usd FLOAT(53), 
	note TEXT, 
	asked_at VARCHAR(40), 
	created_by VARCHAR(64), 
	opened_at DATETIME(6) NOT NULL, 
	closed_at DATETIME(6), 
	capital_usd FLOAT(53), 
	margin_usd FLOAT(53), 
	margin_src VARCHAR(8), 
	margin_at DATETIME(6), 
	plock BOOL, 
	plock_best FLOAT, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_ai_trades_status ON ai_trades (status);

CREATE TABLE IF NOT EXISTS app_logs (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	ts DATETIME(6) NOT NULL, 
	level VARCHAR(10) NOT NULL, 
	source VARCHAR(50) NOT NULL, 
	message TEXT NOT NULL, 
	details LONGTEXT, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_app_logs_level_id ON app_logs (level, id);
CREATE INDEX ix_app_logs_source_id ON app_logs (source, id);
CREATE INDEX ix_app_logs_ts ON app_logs (ts);

CREATE TABLE IF NOT EXISTS app_settings (
	name VARCHAR(40) NOT NULL, 
	value LONGTEXT, 
	secret TEXT, 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS backtest_runs (
	run_id VARCHAR(80) NOT NULL, 
	from_date VARCHAR(10) NOT NULL, 
	to_date VARCHAR(10) NOT NULL, 
	total_trades INTEGER, 
	win_rate_pct FLOAT(53), 
	total_return_pct FLOAT(53), 
	final_equity FLOAT(53), 
	max_drawdown_pct FLOAT(53), 
	summary_json LONGTEXT NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_backtest_runs_created_at ON backtest_runs (created_at);

CREATE TABLE IF NOT EXISTS broker_credentials (
	id SMALLINT NOT NULL, 
	environment VARCHAR(16) NOT NULL, 
	ciphertext BLOB NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_broker_credentials_singleton CHECK (id = 1), 
	CONSTRAINT ck_broker_credentials_env CHECK (environment IN ('testnet', 'production'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS daily_pnl (
	trade_date DATE NOT NULL, 
	start_equity FLOAT(53) NOT NULL, 
	realized_pnl FLOAT(53) NOT NULL DEFAULT '0', 
	breaker_tripped BOOL NOT NULL DEFAULT '0', 
	live_start_equity FLOAT(53), 
	PRIMARY KEY (trade_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS decisions (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	ts DATETIME(6) NOT NULL, 
	symbol VARCHAR(20) NOT NULL, 
	action VARCHAR(32) NOT NULL, 
	reason TEXT NOT NULL, 
	details LONGTEXT, 
	strategy VARCHAR(32), 
	bar_time VARCHAR(40), 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_decisions_symbol ON decisions (symbol);
CREATE INDEX ix_decisions_symbol_bar ON decisions (symbol, bar_time);
CREATE INDEX ix_decisions_ts ON decisions (ts);

CREATE TABLE IF NOT EXISTS dp_settings (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	settings LONGTEXT NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS dp_trades (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	underlying VARCHAR(8) NOT NULL, 
	trade_day VARCHAR(10) NOT NULL, 
	entry_hour INTEGER, 
	mode VARCHAR(10) NOT NULL, 
	status VARCHAR(12) NOT NULL, 
	expiry DATETIME(6), 
	lots INTEGER, 
	spot FLOAT(53), 
	expected_move FLOAT(53), 
	legs LONGTEXT, 
	credit FLOAT(53), 
	max_loss_usd FLOAT(53), 
	max_profit_usd FLOAT(53), 
	fees_usd FLOAT(53), 
	pnl_usd FLOAT(53), 
	note TEXT, 
	opened_at DATETIME(6) NOT NULL, 
	closed_at DATETIME(6), 
	strategy VARCHAR(16), 
	entry_minute INTEGER, 
	capital_usd FLOAT(53), 
	margin_usd FLOAT(53), 
	margin_src VARCHAR(8), 
	margin_at DATETIME(6), 
	plock BOOL, 
	plock_best FLOAT, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_dp_trades_day ON dp_trades (underlying, trade_day, mode);
CREATE INDEX ix_dp_trades_status ON dp_trades (status);

CREATE TABLE IF NOT EXISTS entry_now_requests (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	strategy VARCHAR(12) NOT NULL, 
	underlying VARCHAR(8) NOT NULL, 
	entry DATETIME(6) NOT NULL, 
	mode VARCHAR(10) NOT NULL, 
	status VARCHAR(12) NOT NULL, 
	message TEXT, 
	trade_ids LONGTEXT, 
	requested_by VARCHAR(64), 
	requested_at DATETIME(6) NOT NULL, 
	done_at DATETIME(6), 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_entry_now_entry ON entry_now_requests (strategy, underlying, entry);
CREATE INDEX ix_entry_now_status ON entry_now_requests (status);

CREATE TABLE IF NOT EXISTS gc_settings (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	settings LONGTEXT NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS gc_trades (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	underlying VARCHAR(8) NOT NULL, 
	trade_day VARCHAR(10) NOT NULL, 
	entry_hour INTEGER, 
	structure VARCHAR(8), 
	mode VARCHAR(10) NOT NULL, 
	status VARCHAR(12) NOT NULL, 
	expiry DATETIME(6), 
	lots INTEGER, 
	spot FLOAT(53), 
	expected_move FLOAT(53), 
	legs LONGTEXT, 
	credit FLOAT(53), 
	max_loss_usd FLOAT(53), 
	max_profit_usd FLOAT(53), 
	fees_usd FLOAT(53), 
	pnl_usd FLOAT(53), 
	adjustments INTEGER, 
	note TEXT, 
	opened_at DATETIME(6) NOT NULL, 
	closed_at DATETIME(6), 
	capital_usd FLOAT(53), 
	margin_usd FLOAT(53), 
	margin_src VARCHAR(8), 
	margin_at DATETIME(6), 
	plock BOOL, 
	plock_best FLOAT, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_gc_trades_day ON gc_trades (underlying, trade_day);
CREATE INDEX ix_gc_trades_status ON gc_trades (status);

CREATE TABLE IF NOT EXISTS ic_settings (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	settings LONGTEXT NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS ic_trades (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	underlying VARCHAR(8) NOT NULL, 
	trade_day VARCHAR(10) NOT NULL, 
	entry_hour INTEGER, 
	structure VARCHAR(8), 
	mode VARCHAR(10) NOT NULL, 
	status VARCHAR(12) NOT NULL, 
	expiry DATETIME(6), 
	lots INTEGER, 
	spot FLOAT(53), 
	expected_move FLOAT(53), 
	legs LONGTEXT, 
	credit FLOAT(53), 
	max_loss_usd FLOAT(53), 
	max_profit_usd FLOAT(53), 
	fees_usd FLOAT(53), 
	pnl_usd FLOAT(53), 
	adjustments INTEGER, 
	note TEXT, 
	opened_at DATETIME(6) NOT NULL, 
	closed_at DATETIME(6), 
	capital_usd FLOAT(53), 
	margin_usd FLOAT(53), 
	margin_src VARCHAR(8), 
	margin_at DATETIME(6), 
	plock BOOL, 
	plock_best FLOAT, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_ic_trades_day ON ic_trades (underlying, trade_day);
CREATE INDEX ix_ic_trades_status ON ic_trades (status);

CREATE TABLE IF NOT EXISTS iron_condors (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	batch_id VARCHAR(32) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	symbol VARCHAR(20) NOT NULL, 
	underlying VARCHAR(20), 
	expiry VARCHAR(40), 
	net_credit FLOAT(53), 
	max_profit FLOAT(53), 
	max_loss FLOAT(53), 
	condor_json LONGTEXT, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_iron_condors_batch_id_id ON iron_condors (batch_id, id);

CREATE TABLE IF NOT EXISTS journal_entries (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	user_id BIGINT NOT NULL, 
	section VARCHAR(8) NOT NULL, 
	day VARCHAR(10) NOT NULL, 
	followed_plan VARCHAR(8), 
	discipline SMALLINT, 
	emotions LONGTEXT, 
	mistakes LONGTEXT, 
	went_well TEXT, 
	went_wrong TEXT, 
	lessons TEXT, 
	notes TEXT, 
	ai LONGTEXT, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE UNIQUE INDEX ux_journal_entries_day ON journal_entries (user_id, section, day);

CREATE TABLE IF NOT EXISTS journal_reviews (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	user_id BIGINT NOT NULL, 
	section VARCHAR(8) NOT NULL, 
	start_day VARCHAR(10) NOT NULL, 
	end_day VARCHAR(10) NOT NULL, 
	ai LONGTEXT NOT NULL, 
	stats LONGTEXT, 
	created_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_journal_reviews_user ON journal_reviews (user_id, section, created_at);

CREATE TABLE IF NOT EXISTS journal_trade_notes (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	user_id BIGINT NOT NULL, 
	trade_key VARCHAR(80) NOT NULL, 
	section VARCHAR(8) NOT NULL, 
	day VARCHAR(10) NOT NULL, 
	note TEXT, 
	mistakes LONGTEXT, 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_journal_trade_notes_day ON journal_trade_notes (user_id, day);
CREATE UNIQUE INDEX ux_journal_trade_notes_key ON journal_trade_notes (user_id, trade_key);

CREATE TABLE IF NOT EXISTS market_tickers (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	batch_id VARCHAR(32) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	symbol VARCHAR(20) NOT NULL, 
	mark_price FLOAT(53), 
	ticker_json LONGTEXT, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_market_tickers_batch_id_id ON market_tickers (batch_id, id);

CREATE TABLE IF NOT EXISTS option_chain_snapshots (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	batch_id VARCHAR(32) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	symbol VARCHAR(20) NOT NULL, 
	snapshot_json LONGTEXT, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_option_chain_snapshots_batch_id_id ON option_chain_snapshots (batch_id, id);

CREATE TABLE IF NOT EXISTS option_condor_events (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	condor_id BIGINT NOT NULL, 
	ts DATETIME(6) NOT NULL, 
	action VARCHAR(20) NOT NULL, 
	side VARCHAR(4), 
	status VARCHAR(10) NOT NULL DEFAULT 'pending', 
	reason TEXT NOT NULL, 
	plan LONGTEXT, 
	result TEXT, 
	decided_at DATETIME(6), 
	decided_by VARCHAR(64), 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_option_condor_events_condor ON option_condor_events (condor_id, status);

CREATE TABLE IF NOT EXISTS option_condors (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	mode VARCHAR(10) NOT NULL, 
	underlying VARCHAR(10) NOT NULL, 
	watch_symbol VARCHAR(20) NOT NULL, 
	expiry DATETIME(6) NOT NULL, 
	lots INTEGER NOT NULL, 
	contract_value FLOAT(53) NOT NULL, 
	legs LONGTEXT NOT NULL, 
	position_ids LONGTEXT NOT NULL, 
	credit_per_coin FLOAT(53) NOT NULL, 
	credit_usd_total FLOAT(53) NOT NULL, 
	spot_at_open FLOAT(53) NOT NULL, 
	rolled LONGTEXT, 
	status VARCHAR(10) NOT NULL DEFAULT 'open', 
	note TEXT, 
	created_at DATETIME(6) NOT NULL, 
	closed_at DATETIME(6), 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_option_condors_status ON option_condors (status, id);

CREATE TABLE IF NOT EXISTS option_exit_plans (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	trigger_id BIGINT, 
	position_id BIGINT, 
	mode VARCHAR(10) NOT NULL, 
	underlying VARCHAR(10) NOT NULL, 
	watch_symbol VARCHAR(20) NOT NULL, 
	direction VARCHAR(4) NOT NULL, 
	entry_level FLOAT(53) NOT NULL, 
	stop_loss FLOAT(53) NOT NULL, 
	t1 FLOAT(53) NOT NULL, 
	t2 FLOAT(53) NOT NULL, 
	t3 FLOAT(53) NOT NULL, 
	current_stop FLOAT(53) NOT NULL, 
	targets_hit INTEGER NOT NULL DEFAULT '0', 
	initial_contracts INTEGER, 
	status VARCHAR(10) NOT NULL DEFAULT 'pending', 
	note TEXT, 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_option_exit_plans_direction CHECK (direction IN ('buy', 'sell')), 
	CONSTRAINT ck_option_exit_plans_status CHECK (status IN ('pending', 'active', 'done', 'cancelled')), 
	UNIQUE (trigger_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_option_exit_plans_position ON option_exit_plans (position_id);
CREATE INDEX ix_option_exit_plans_status ON option_exit_plans (status, id);

CREATE TABLE IF NOT EXISTS option_positions (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	mode VARCHAR(10) NOT NULL, 
	status VARCHAR(10) NOT NULL DEFAULT 'open', 
	product_id INTEGER, 
	product_symbol VARCHAR(40) NOT NULL, 
	underlying VARCHAR(10) NOT NULL, 
	option_type VARCHAR(4) NOT NULL, 
	strike FLOAT(53) NOT NULL, 
	expiry DATETIME(6) NOT NULL, 
	side VARCHAR(5) NOT NULL, 
	contracts INTEGER NOT NULL, 
	contract_value FLOAT(53) NOT NULL, 
	entry_price FLOAT(53) NOT NULL, 
	realized_pnl FLOAT(53) NOT NULL DEFAULT '0', 
	fees FLOAT(53) NOT NULL DEFAULT '0', 
	exit_price FLOAT(53), 
	opened_at DATETIME(6) NOT NULL, 
	closed_at DATETIME(6), 
	source VARCHAR(20) NOT NULL DEFAULT 'manual', 
	note VARCHAR(200), 
	margin_usd FLOAT(53), 
	margin_src VARCHAR(8), 
	margin_at DATETIME(6), 
	PRIMARY KEY (id), 
	CONSTRAINT ck_option_positions_type CHECK (option_type IN ('call', 'put')), 
	CONSTRAINT ck_option_positions_side CHECK (side IN ('long', 'short')), 
	CONSTRAINT ck_option_positions_status CHECK (status IN ('open', 'closed', 'expired'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_option_positions_status_mode ON option_positions (status, mode, product_symbol);

CREATE TABLE IF NOT EXISTS option_triggers (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	underlying VARCHAR(10) NOT NULL, 
	watch_symbol VARCHAR(20) NOT NULL, 
	direction VARCHAR(5) NOT NULL, 
	trigger_price FLOAT(53) NOT NULL, 
	product_symbol VARCHAR(40) NOT NULL, 
	option_type VARCHAR(4) NOT NULL, 
	strike FLOAT(53) NOT NULL, 
	expiry DATETIME(6) NOT NULL, 
	side VARCHAR(4) NOT NULL, 
	contracts INTEGER NOT NULL, 
	max_slippage_pct FLOAT(53) NOT NULL, 
	mode VARCHAR(10) NOT NULL, 
	note VARCHAR(200), 
	status VARCHAR(12) NOT NULL DEFAULT 'active', 
	created_at DATETIME(6) NOT NULL, 
	created_by VARCHAR(64), 
	price_at_creation FLOAT(53), 
	triggered_at DATETIME(6), 
	fired_price FLOAT(53), 
	position_id BIGINT, 
	result TEXT, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_option_triggers_direction CHECK (direction IN ('above', 'below')), 
	CONSTRAINT ck_option_triggers_side CHECK (side IN ('buy', 'sell')), 
	CONSTRAINT ck_option_triggers_status CHECK (status IN ('active', 'executing', 'triggered', 'failed', 'cancelled', 'expired'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_option_triggers_status ON option_triggers (status, id);

CREATE TABLE IF NOT EXISTS options_plans (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	batch_id VARCHAR(32) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	symbol VARCHAR(20) NOT NULL, 
	spot FLOAT(53), 
	bias VARCHAR(32), 
	chain_json LONGTEXT, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_options_plans_batch_id_id ON options_plans (batch_id, id);

CREATE TABLE IF NOT EXISTS options_summaries (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	batch_id VARCHAR(32) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	seq INTEGER NOT NULL, 
	symbol VARCHAR(20) NOT NULL, 
	horizon VARCHAR(10), 
	expiry VARCHAR(40), 
	spot FLOAT(53), 
	call_strike FLOAT(53), 
	put_strike FLOAT(53), 
	row_json LONGTEXT NOT NULL, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_options_summaries_batch_id_id ON options_summaries (batch_id, id);

CREATE TABLE IF NOT EXISTS positions (
	symbol VARCHAR(20) NOT NULL, 
	side VARCHAR(4) NOT NULL, 
	entry_price FLOAT(53) NOT NULL, 
	stop_loss FLOAT(53) NOT NULL, 
	take_profit FLOAT(53) NOT NULL, 
	size FLOAT(53) NOT NULL, 
	opened_at DATETIME(6) NOT NULL, 
	order_ids LONGTEXT, 
	take_profit_2 FLOAT(53), 
	take_profit_3 FLOAT(53), 
	initial_size FLOAT(53), 
	initial_stop_loss FLOAT(53), 
	targets_hit INTEGER, 
	strategy VARCHAR(20), 
	leverage FLOAT(53), 
	lock_trigger_r FLOAT(53), 
	lock_r FLOAT(53), 
	margin_usd FLOAT(53), 
	margin_at DATETIME(6), 
	entry_fee FLOAT(53), 
	fee_src VARCHAR(8), 
	funding_since DATETIME(6), 
	trail_atr FLOAT(53), 
	trail_tf VARCHAR(4), 
	trail_at DATETIME(6), 
	trail_stop FLOAT(53), 
	PRIMARY KEY (symbol)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS price_triggers (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	symbol VARCHAR(20) NOT NULL, 
	direction VARCHAR(5) NOT NULL, 
	trigger_price FLOAT(53) NOT NULL, 
	side VARCHAR(4) NOT NULL, 
	stop_loss FLOAT(53) NOT NULL, 
	take_profit FLOAT(53) NOT NULL, 
	take_profit_2 FLOAT(53), 
	take_profit_3 FLOAT(53), 
	mode VARCHAR(10) NOT NULL, 
	note VARCHAR(200), 
	status VARCHAR(12) NOT NULL DEFAULT 'active', 
	created_at DATETIME(6) NOT NULL, 
	created_by VARCHAR(64), 
	price_at_creation FLOAT(53), 
	triggered_at DATETIME(6), 
	fired_price FLOAT(53), 
	result TEXT, 
	source VARCHAR(20), 
	PRIMARY KEY (id), 
	CONSTRAINT ck_price_triggers_direction CHECK (direction IN ('above', 'below')), 
	CONSTRAINT ck_price_triggers_side CHECK (side IN ('buy', 'sell')), 
	CONSTRAINT ck_price_triggers_status CHECK (status IN ('active', 'executing', 'triggered', 'failed', 'cancelled'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_price_triggers_status ON price_triggers (status);

CREATE TABLE IF NOT EXISTS risk_config (
	config_key VARCHAR(64) NOT NULL, 
	config_value LONGTEXT NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (config_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS scheduler_state (
	id SMALLINT NOT NULL, 
	running BOOL NOT NULL DEFAULT '0', 
	interval_minutes INTEGER, 
	next_run VARCHAR(64), 
	last_run LONGTEXT, 
	symbols LONGTEXT, 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_scheduler_state_singleton CHECK (id = 1)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS trade_controls (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	kind VARCHAR(4) NOT NULL, 
	trade_id BIGINT NOT NULL, 
	rules LONGTEXT, 
	ai LONGTEXT, 
	loss_alert_at DATETIME(6), 
	triggered VARCHAR(200), 
	updated_at DATETIME(6) NOT NULL, 
	leg_levels LONGTEXT, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE UNIQUE INDEX ux_trade_controls_trade ON trade_controls (kind, trade_id);

CREATE TABLE IF NOT EXISTS trade_plans (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	batch_id VARCHAR(32) NOT NULL, 
	created_at DATETIME(6) NOT NULL, 
	symbol VARCHAR(20) NOT NULL, 
	bias VARCHAR(32), 
	confluence VARCHAR(64), 
	current_price FLOAT(53), 
	buy_entry FLOAT(53), 
	buy_sl FLOAT(53), 
	buy_t1 FLOAT(53), 
	buy_t2 FLOAT(53), 
	sell_entry FLOAT(53), 
	sell_sl FLOAT(53), 
	sell_t1 FLOAT(53), 
	sell_t2 FLOAT(53), 
	h4_json LONGTEXT, 
	h1_json LONGTEXT, 
	m15_json LONGTEXT, 
	plan_json LONGTEXT, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_trade_plans_batch_id_id ON trade_plans (batch_id, id);
CREATE INDEX ix_trade_plans_symbol ON trade_plans (symbol);

CREATE TABLE IF NOT EXISTS trades (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	symbol VARCHAR(20) NOT NULL, 
	side VARCHAR(4) NOT NULL, 
	entry_price FLOAT(53) NOT NULL, 
	stop_loss FLOAT(53) NOT NULL, 
	take_profit FLOAT(53) NOT NULL, 
	size FLOAT(53) NOT NULL, 
	exit_price FLOAT(53), 
	exit_reason VARCHAR(32), 
	pnl FLOAT(53), 
	opened_at DATETIME(6) NOT NULL, 
	closed_at DATETIME(6), 
	is_paper BOOL NOT NULL, 
	strategy VARCHAR(20), 
	fees FLOAT(53), 
	margin_usd FLOAT(53), 
	margin_src VARCHAR(8), 
	funding_usd FLOAT(53), 
	fee_src VARCHAR(8), 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_trades_closed_at ON trades (closed_at);
CREATE INDEX ix_trades_paper_pnl ON trades (is_paper, pnl);
CREATE INDEX ix_trades_symbol ON trades (symbol);

CREATE TABLE IF NOT EXISTS trading_mode (
	id SMALLINT NOT NULL, 
	mode VARCHAR(10) NOT NULL DEFAULT 'paper', 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_trading_mode_singleton CHECK (id = 1), 
	CONSTRAINT ck_trading_mode_mode CHECK (mode IN ('paper', 'live'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS ts_settings (
	id INTEGER NOT NULL AUTO_INCREMENT, 
	settings LONGTEXT NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS ts_trades (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	underlying VARCHAR(8) NOT NULL, 
	trade_day VARCHAR(10) NOT NULL, 
	rule VARCHAR(8) NOT NULL, 
	side VARCHAR(4), 
	mode VARCHAR(10) NOT NULL, 
	status VARCHAR(12) NOT NULL, 
	entry_hour INTEGER, 
	expiry DATETIME(6), 
	lots INTEGER, 
	spot FLOAT(53), 
	expected_move FLOAT(53), 
	iv_rv FLOAT, 
	legs LONGTEXT, 
	credit FLOAT(53), 
	max_loss_usd FLOAT(53), 
	max_profit_usd FLOAT(53), 
	fees_usd FLOAT(53), 
	pnl_usd FLOAT(53), 
	capital_usd FLOAT(53), 
	risk_usd FLOAT(53), 
	margin_usd FLOAT(53), 
	margin_src VARCHAR(8), 
	margin_at DATETIME(6), 
	settle_price FLOAT(53), 
	note TEXT, 
	details LONGTEXT, 
	opened_at DATETIME(6) NOT NULL, 
	closed_at DATETIME(6), 
	PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_ts_trades_day ON ts_trades (underlying, trade_day);
CREATE INDEX ix_ts_trades_status ON ts_trades (status);

CREATE TABLE IF NOT EXISTS users (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	username VARCHAR(64) NOT NULL, 
	password_hash VARCHAR(255) NOT NULL, 
	`role` VARCHAR(20) NOT NULL DEFAULT 'viewer', 
	is_active BOOL NOT NULL DEFAULT '1', 
	token_version INTEGER NOT NULL DEFAULT '0', 
	failed_login_count INTEGER NOT NULL DEFAULT '0', 
	locked_until DATETIME(6), 
	last_login_at DATETIME(6), 
	created_at DATETIME(6) NOT NULL, 
	updated_at DATETIME(6) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_users_role CHECK (role IN ('admin', 'viewer')), 
	UNIQUE (username)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS backtest_decisions (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	run_id VARCHAR(80) NOT NULL, 
	seq INTEGER NOT NULL, 
	ts DATETIME(6) NOT NULL, 
	bar_time VARCHAR(40) NOT NULL, 
	symbol VARCHAR(20) NOT NULL, 
	strategy VARCHAR(32) NOT NULL, 
	action VARCHAR(32) NOT NULL, 
	side VARCHAR(8), 
	price FLOAT(53), 
	reason TEXT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(run_id) REFERENCES backtest_runs (run_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_backtest_decisions_run_key ON backtest_decisions (run_id, symbol, bar_time);
CREATE INDEX ix_backtest_decisions_run_ts ON backtest_decisions (run_id, ts);

CREATE TABLE IF NOT EXISTS backtest_equity_points (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	run_id VARCHAR(80) NOT NULL, 
	seq INTEGER NOT NULL, 
	point_time VARCHAR(40), 
	equity FLOAT(53), 
	PRIMARY KEY (id), 
	FOREIGN KEY(run_id) REFERENCES backtest_runs (run_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_backtest_equity_run_seq ON backtest_equity_points (run_id, seq);

CREATE TABLE IF NOT EXISTS backtest_trades (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	run_id VARCHAR(80) NOT NULL, 
	seq INTEGER NOT NULL, 
	symbol VARCHAR(20), 
	side VARCHAR(8), 
	entry_time VARCHAR(40), 
	exit_time VARCHAR(40), 
	exit_reason VARCHAR(16), 
	pnl FLOAT(53), 
	trade_json LONGTEXT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(run_id) REFERENCES backtest_runs (run_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_backtest_trades_run_seq ON backtest_trades (run_id, seq);

CREATE TABLE IF NOT EXISTS option_fills (
	id BIGINT NOT NULL AUTO_INCREMENT, 
	position_id BIGINT NOT NULL, 
	ts DATETIME(6) NOT NULL, 
	action VARCHAR(8) NOT NULL, 
	contracts INTEGER NOT NULL, 
	price FLOAT(53) NOT NULL, 
	realized_pnl FLOAT(53) NOT NULL DEFAULT '0', 
	fee FLOAT(53) NOT NULL DEFAULT '0', 
	mode VARCHAR(10) NOT NULL, 
	order_json LONGTEXT, 
	PRIMARY KEY (id), 
	FOREIGN KEY(position_id) REFERENCES option_positions (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE INDEX ix_option_fills_position ON option_fills (position_id, id);

