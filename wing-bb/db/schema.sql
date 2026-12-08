-- wing-bb/db/schema.sql
-- ─────────────────────────────────────────────────────────────────────────────
--  WING B DATABASE SCHEMA (SQLite, Third Normal Form)
--
--  Mirrors `wing-bb/common/db.py` (BASE_TABLE_DDL + INDEX_DDL).
--  Applied automatically by the isolated `wing-b-db` SQLite container on
--  startup (followed by `common/views.sql`), and idempotent on existing DBs.
-- ─────────────────────────────────────────────────────────────────────────────

PRAGMA foreign_keys = ON;

DROP INDEX IF EXISTS idx_signals_ticker_created;
DROP TABLE IF EXISTS analyst_signals;

CREATE TABLE IF NOT EXISTS sectors (
    sector_id INTEGER PRIMARY KEY,
    sector_name VARCHAR(50) NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS securities (
    ticker VARCHAR(10) PRIMARY KEY,
    company_name VARCHAR(120),
    sector_id INTEGER,
    FOREIGN KEY (sector_id) REFERENCES sectors(sector_id)
);

CREATE TABLE IF NOT EXISTS macro_series (
    series_id VARCHAR(20) PRIMARY KEY,
    series_name VARCHAR(100) NOT NULL
);

CREATE TABLE IF NOT EXISTS sector_prices (
    trade_date DATE NOT NULL,
    ticker VARCHAR(10) NOT NULL,
    open FLOAT,
    high FLOAT,
    low FLOAT,
    close FLOAT,
    adj_close FLOAT,
    volume BIGINT,
    dividends FLOAT,
    stock_splits FLOAT,
    PRIMARY KEY (trade_date, ticker),
    FOREIGN KEY (ticker) REFERENCES securities(ticker)
);

CREATE TABLE IF NOT EXISTS weekly_market (
    as_of_date DATE NOT NULL,
    week_ending DATE NOT NULL,
    ticker VARCHAR(10) NOT NULL,
    momentum_1m FLOAT,
    momentum_3m FLOAT,
    momentum_6m FLOAT,
    momentum_12m FLOAT,
    volatility_20d FLOAT,
    volatility_60d FLOAT,
    max_drawdown_60d FLOAT,
    log_avg_dollar_volume_20d FLOAT,
    volume_ratio_20d FLOAT,
    atr_pct_14d FLOAT,
    beta_252d FLOAT,
    relative_momentum_6m FLOAT,
    PRIMARY KEY (week_ending, ticker),
    UNIQUE (as_of_date, ticker),
    FOREIGN KEY (ticker) REFERENCES securities(ticker),
    FOREIGN KEY (as_of_date, ticker) REFERENCES sector_prices(trade_date, ticker)
);

CREATE TABLE IF NOT EXISTS sec_fundamentals (
    ticker VARCHAR(10) NOT NULL,
    period_end DATE NOT NULL,
    available_date DATE,
    availability_method VARCHAR(64),
    net_income_q FLOAT,
    diluted_eps_q FLOAT,
    total_assets FLOAT,
    rev_growth FLOAT,
    margin FLOAT,
    ttm_eps FLOAT,
    PRIMARY KEY (ticker, period_end),
    FOREIGN KEY (ticker) REFERENCES securities(ticker)
);

CREATE TABLE IF NOT EXISTS macro_indicators (
    obs_date DATE NOT NULL,
    available_date DATE,
    series_id VARCHAR(20) NOT NULL,
    value FLOAT,
    PRIMARY KEY (obs_date, series_id),
    FOREIGN KEY (series_id) REFERENCES macro_series(series_id)
);

CREATE TABLE IF NOT EXISTS model_training_runs (
    run_id VARCHAR(36) PRIMARY KEY,
    trained_at TIMESTAMP,
    training_sql TEXT,
    training_rows INTEGER,
    dev_rows INTEGER,
    test_rows INTEGER,
    n_weeks INTEGER,
    date_min DATE,
    date_max DATE,
    best_experiment VARCHAR(64),
    best_model_name VARCHAR(64),
    baseline_cv_mae FLOAT,
    best_cv_mae FLOAT,
    tuned_cv_mae FLOAT,
    runner_up_model VARCHAR(64),
    runner_up_cv_mae FLOAT,
    test_mae_log FLOAT,
    test_rmse_log FLOAT,
    test_r2_log FLOAT,
    test_mae_pe FLOAT,
    test_rmse_pe FLOAT,
    cv_time_s FLOAT,
    tune_time_s FLOAT,
    total_time_s FLOAT
);

CREATE TABLE IF NOT EXISTS model_run_features (
    run_id VARCHAR(36) NOT NULL,
    feature_name VARCHAR(100) NOT NULL,
    feature_order INTEGER NOT NULL,
    PRIMARY KEY (run_id, feature_name),
    UNIQUE (run_id, feature_order),
    FOREIGN KEY (run_id) REFERENCES model_training_runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS model_run_parameters (
    run_id VARCHAR(36) NOT NULL,
    parameter_name VARCHAR(100) NOT NULL,
    parameter_value TEXT,
    value_type VARCHAR(20),
    PRIMARY KEY (run_id, parameter_name),
    FOREIGN KEY (run_id) REFERENCES model_training_runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS model_run_details (
    run_id VARCHAR(36) NOT NULL,
    detail_key VARCHAR(150) NOT NULL,
    detail_value TEXT,
    value_type VARCHAR(20),
    PRIMARY KEY (run_id, detail_key),
    FOREIGN KEY (run_id) REFERENCES model_training_runs(run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_wm_date_ticker
    ON weekly_market (as_of_date, ticker);

CREATE INDEX IF NOT EXISTS idx_wm_ticker_week
    ON weekly_market (ticker, week_ending);

CREATE INDEX IF NOT EXISTS idx_sec_ticker_available_period
    ON sec_fundamentals (ticker, available_date, period_end);

CREATE INDEX IF NOT EXISTS idx_macro_series_available_obs
    ON macro_indicators (series_id, available_date, obs_date);
