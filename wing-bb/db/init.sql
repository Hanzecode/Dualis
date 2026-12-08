-- wing-bb/db/init.sql
-- ─────────────────────────────────────────────────────────────────────────────
--  WING B DATABASE INITIALIZATION (PostgreSQL 16, Third Normal Form)
--  Executed automatically when the isolated `wing-b-db` container boots for
--  the first time. Mirrors `common/db.py` + `common/views.sql`.
-- ─────────────────────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS sectors (
    sector_id SERIAL PRIMARY KEY,
    sector_name VARCHAR(50) NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS securities (
    ticker VARCHAR(10) PRIMARY KEY,
    company_name VARCHAR(120),
    sector_id INTEGER REFERENCES sectors(sector_id)
);

CREATE TABLE IF NOT EXISTS macro_series (
    series_id VARCHAR(20) PRIMARY KEY,
    series_name VARCHAR(100) NOT NULL
);

CREATE TABLE IF NOT EXISTS sector_prices (
    trade_date DATE NOT NULL,
    ticker VARCHAR(10) NOT NULL REFERENCES securities(ticker),
    open DOUBLE PRECISION,
    high DOUBLE PRECISION,
    low DOUBLE PRECISION,
    close DOUBLE PRECISION,
    adj_close DOUBLE PRECISION,
    volume BIGINT,
    dividends DOUBLE PRECISION,
    stock_splits DOUBLE PRECISION,
    PRIMARY KEY (trade_date, ticker)
);

CREATE TABLE IF NOT EXISTS weekly_market (
    as_of_date DATE NOT NULL,
    week_ending DATE NOT NULL,
    ticker VARCHAR(10) NOT NULL REFERENCES securities(ticker),
    momentum_1m DOUBLE PRECISION,
    momentum_3m DOUBLE PRECISION,
    momentum_6m DOUBLE PRECISION,
    momentum_12m DOUBLE PRECISION,
    volatility_20d DOUBLE PRECISION,
    volatility_60d DOUBLE PRECISION,
    max_drawdown_60d DOUBLE PRECISION,
    log_avg_dollar_volume_20d DOUBLE PRECISION,
    volume_ratio_20d DOUBLE PRECISION,
    atr_pct_14d DOUBLE PRECISION,
    beta_252d DOUBLE PRECISION,
    relative_momentum_6m DOUBLE PRECISION,
    PRIMARY KEY (week_ending, ticker),
    UNIQUE (as_of_date, ticker),
    FOREIGN KEY (as_of_date, ticker) REFERENCES sector_prices(trade_date, ticker)
);

CREATE TABLE IF NOT EXISTS sec_fundamentals (
    ticker VARCHAR(10) NOT NULL REFERENCES securities(ticker),
    period_end DATE NOT NULL,
    available_date DATE,
    availability_method VARCHAR(64),
    net_income_q DOUBLE PRECISION,
    diluted_eps_q DOUBLE PRECISION,
    total_assets DOUBLE PRECISION,
    rev_growth DOUBLE PRECISION,
    margin DOUBLE PRECISION,
    ttm_eps DOUBLE PRECISION,
    PRIMARY KEY (ticker, period_end)
);

CREATE TABLE IF NOT EXISTS macro_indicators (
    obs_date DATE NOT NULL,
    available_date DATE,
    series_id VARCHAR(20) NOT NULL REFERENCES macro_series(series_id),
    value DOUBLE PRECISION,
    PRIMARY KEY (obs_date, series_id)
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
    baseline_cv_mae DOUBLE PRECISION,
    best_cv_mae DOUBLE PRECISION,
    tuned_cv_mae DOUBLE PRECISION,
    runner_up_model VARCHAR(64),
    runner_up_cv_mae DOUBLE PRECISION,
    test_mae_log DOUBLE PRECISION,
    test_rmse_log DOUBLE PRECISION,
    test_r2_log DOUBLE PRECISION,
    test_mae_pe DOUBLE PRECISION,
    test_rmse_pe DOUBLE PRECISION,
    cv_time_s DOUBLE PRECISION,
    tune_time_s DOUBLE PRECISION,
    total_time_s DOUBLE PRECISION
);

CREATE TABLE IF NOT EXISTS model_run_features (
    run_id VARCHAR(36) NOT NULL REFERENCES model_training_runs(run_id) ON DELETE CASCADE,
    feature_name VARCHAR(100) NOT NULL,
    feature_order INTEGER NOT NULL,
    PRIMARY KEY (run_id, feature_name),
    UNIQUE (run_id, feature_order)
);

CREATE TABLE IF NOT EXISTS model_run_parameters (
    run_id VARCHAR(36) NOT NULL REFERENCES model_training_runs(run_id) ON DELETE CASCADE,
    parameter_name VARCHAR(100) NOT NULL,
    parameter_value TEXT,
    value_type VARCHAR(20),
    PRIMARY KEY (run_id, parameter_name)
);

CREATE TABLE IF NOT EXISTS model_run_details (
    run_id VARCHAR(36) NOT NULL REFERENCES model_training_runs(run_id) ON DELETE CASCADE,
    detail_key VARCHAR(150) NOT NULL,
    detail_value TEXT,
    value_type VARCHAR(20),
    PRIMARY KEY (run_id, detail_key)
);

CREATE INDEX IF NOT EXISTS idx_wm_date_ticker
    ON weekly_market (as_of_date, ticker);

CREATE INDEX IF NOT EXISTS idx_wm_ticker_week
    ON weekly_market (ticker, week_ending);

CREATE INDEX IF NOT EXISTS idx_sec_ticker_available_period
    ON sec_fundamentals (ticker, available_date, period_end);

CREATE INDEX IF NOT EXISTS idx_macro_series_available_obs
    ON macro_indicators (series_id, available_date, obs_date);

-- Point-in-time transformation and serving views
CREATE OR REPLACE VIEW v_macro_factors AS
WITH cpi AS (
    SELECT
        mi.obs_date,
        mi.available_date,
        mi.series_id,
        mi.value / NULLIF(
            LAG(mi.value, 12) OVER (PARTITION BY mi.series_id ORDER BY mi.obs_date),
            0
        ) - 1.0 AS feature_value
    FROM macro_indicators mi
    JOIN macro_series ms ON ms.series_id = mi.series_id
    WHERE mi.series_id = 'CPIAUCSL'
      AND mi.available_date IS NOT NULL
),
other_macro AS (
    SELECT
        mi.obs_date,
        mi.available_date,
        mi.series_id,
        mi.value AS feature_value
    FROM macro_indicators mi
    JOIN macro_series ms ON ms.series_id = mi.series_id
    WHERE mi.series_id IN ('DGS10', 'UNRATE', 'VIXCLS')
      AND mi.available_date IS NOT NULL
)
SELECT obs_date, available_date, series_id, feature_value FROM cpi
UNION ALL
SELECT obs_date, available_date, series_id, feature_value FROM other_macro;

CREATE OR REPLACE VIEW v_weekly_pit_panel AS
WITH price_lags AS (
    SELECT
        p.*,
        LAG(COALESCE(p.adj_close, p.close)) OVER (
            PARTITION BY p.ticker ORDER BY p.trade_date
        ) AS previous_close,
        COALESCE(p.adj_close, p.close) AS return_price
    FROM sector_prices p
),
price_base AS (
    SELECT
        pl.*,
        CASE WHEN pl.previous_close > 0
             THEN pl.return_price / pl.previous_close - 1.0 END AS daily_return
    FROM price_lags pl
),
market_base AS (
    SELECT
        m.as_of_date,
        m.week_ending,
        m.ticker,
        sec.sector_name AS sector,
        p.open,
        p.high,
        p.low,
        p.close,
        p.adj_close,
        p.volume,
        p.dividends,
        p.stock_splits,
        p.daily_return,
        m.momentum_1m,
        m.momentum_3m,
        m.momentum_6m,
        m.momentum_12m,
        m.volatility_20d,
        m.volatility_60d,
        m.max_drawdown_60d,
        m.log_avg_dollar_volume_20d,
        m.volume_ratio_20d,
        m.atr_pct_14d,
        m.beta_252d,
        m.relative_momentum_6m
    FROM weekly_market m
    JOIN price_base p
      ON p.trade_date = m.as_of_date
     AND p.ticker = m.ticker
    JOIN securities s ON s.ticker = m.ticker
    LEFT JOIN sectors sec ON sec.sector_id = s.sector_id
    WHERE m.momentum_12m IS NOT NULL
      AND m.as_of_date >= DATE '2016-01-01'
),
distinct_dates AS (
    SELECT DISTINCT as_of_date FROM market_base
),
macro_asof AS (
    SELECT
        d.as_of_date,
        (
            SELECT mi.value
            FROM macro_indicators mi
            WHERE mi.series_id = 'DGS10'
              AND mi.available_date < d.as_of_date
              AND mi.value IS NOT NULL
            ORDER BY mi.available_date DESC, mi.obs_date DESC
            LIMIT 1
        ) AS dgs10,
        (
            SELECT mf.feature_value
            FROM v_macro_factors mf
            WHERE mf.series_id = 'CPIAUCSL'
              AND mf.available_date < d.as_of_date
              AND mf.feature_value IS NOT NULL
            ORDER BY mf.available_date DESC, mf.obs_date DESC
            LIMIT 1
        ) AS cpi_yoy,
        (
            SELECT mi.value
            FROM macro_indicators mi
            WHERE mi.series_id = 'UNRATE'
              AND mi.available_date < d.as_of_date
              AND mi.value IS NOT NULL
            ORDER BY mi.available_date DESC, mi.obs_date DESC
            LIMIT 1
        ) AS unrate,
        (
            SELECT mi.value
            FROM macro_indicators mi
            WHERE mi.series_id = 'VIXCLS'
              AND mi.available_date < d.as_of_date
              AND mi.value IS NOT NULL
            ORDER BY mi.available_date DESC, mi.obs_date DESC
            LIMIT 1
        ) AS vix
    FROM distinct_dates d
),
market_sec AS (
    SELECT
        m.*,
        f.period_end,
        f.available_date,
        f.availability_method,
        f.net_income_q,
        f.diluted_eps_q,
        f.total_assets,
        f.rev_growth,
        f.margin,
        f.ttm_eps
    FROM market_base m
    LEFT JOIN sec_fundamentals f
      ON f.ticker = m.ticker
     AND f.period_end = (
            SELECT f2.period_end
            FROM sec_fundamentals f2
            WHERE f2.ticker = m.ticker
              AND f2.available_date <= m.as_of_date
            ORDER BY f2.available_date DESC, f2.period_end DESC
            LIMIT 1
        )
),
pit_sec AS (
    SELECT
        ms.*,
        COALESCE(
            ms.rev_growth,
            (
                SELECT f2.rev_growth
                FROM sec_fundamentals f2
                WHERE f2.ticker = ms.ticker
                   AND f2.available_date <= ms.as_of_date
                   AND f2.rev_growth IS NOT NULL
                ORDER BY f2.available_date DESC, f2.period_end DESC
                LIMIT 1
            )
        ) AS rev_growth_asof,
        COALESCE(
            ms.margin,
            (
                SELECT f3.margin
                FROM sec_fundamentals f3
                WHERE f3.ticker = ms.ticker
                   AND f3.available_date <= ms.as_of_date
                   AND f3.margin IS NOT NULL
                ORDER BY f3.available_date DESC, f3.period_end DESC
                LIMIT 1
            )
        ) AS margin_asof
    FROM market_sec ms
)
SELECT
    p.week_ending,
    p.as_of_date,
    p.ticker,
    p.sector,
    p.open,
    p.high,
    p.low,
    p.close,
    p.adj_close,
    p.volume,
    p.dividends,
    p.stock_splits,
    p.daily_return,
    p.momentum_1m,
    p.momentum_3m,
    p.momentum_6m,
    p.momentum_12m,
    p.volatility_20d,
    p.volatility_20d AS volatility,
    p.volatility_60d,
    p.max_drawdown_60d,
    p.log_avg_dollar_volume_20d,
    p.volume_ratio_20d,
    p.atr_pct_14d,
    p.beta_252d,
    p.relative_momentum_6m,
    p.period_end,
    p.available_date,
    p.availability_method,
    p.net_income_q,
    p.diluted_eps_q,
    p.total_assets,
    p.rev_growth_asof AS rev_growth,
    p.margin_asof AS margin,
    p.ttm_eps,
    ma.dgs10,
    ma.cpi_yoy,
    ma.unrate,
    ma.vix,
    CASE WHEN p.close > 0 AND p.ttm_eps > 0
         THEN p.close / p.ttm_eps END AS pe_ratio,
    CASE WHEN p.close > 0 AND p.ttm_eps > 0
         THEN LN(p.close / p.ttm_eps) END AS log_pe
FROM pit_sec p
LEFT JOIN macro_asof ma ON ma.as_of_date = p.as_of_date;

CREATE OR REPLACE VIEW v_training_dataset AS
SELECT
    week_ending, as_of_date, ticker, sector,
    momentum_1m, momentum_3m, momentum_6m, momentum_12m,
    volatility_20d, volatility_60d, max_drawdown_60d,
    log_avg_dollar_volume_20d, volume_ratio_20d, atr_pct_14d,
    beta_252d, relative_momentum_6m,
    dgs10, cpi_yoy, unrate, vix,
    rev_growth, margin, pe_ratio, log_pe
FROM v_weekly_pit_panel
WHERE close > 0
  AND ttm_eps > 0
  AND pe_ratio IS NOT NULL
  AND log_pe IS NOT NULL;

CREATE OR REPLACE VIEW v_scoring_universe AS
WITH ranked AS (
    SELECT
        p.*,
        ROW_NUMBER() OVER (
            PARTITION BY p.ticker
            ORDER BY p.week_ending DESC, p.as_of_date DESC
        ) AS ticker_rn
    FROM v_weekly_pit_panel p
)
SELECT
    week_ending, as_of_date, ticker, sector,
    momentum_1m, momentum_3m, momentum_6m, momentum_12m,
    volatility_20d, volatility_60d, max_drawdown_60d,
    log_avg_dollar_volume_20d, volume_ratio_20d, atr_pct_14d,
    beta_252d, relative_momentum_6m,
    dgs10, cpi_yoy, unrate, vix,
    rev_growth, margin, ttm_eps, pe_ratio, log_pe
FROM ranked
WHERE ticker_rn = 1;

CREATE OR REPLACE VIEW sector_fundamentals AS
SELECT
    ticker,
    sector,
    pe_ratio,
    rev_growth,
    margin,
    momentum_6m,
    volatility_20d AS volatility,
    'sec+yfinance' AS data_source
FROM v_scoring_universe;
