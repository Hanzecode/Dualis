-- views.sql — Point-in-time SQL transformation & ML serving views for Wing B.
--
-- Compatible with both SQLite (>= 3.35) and PostgreSQL.
-- Edit these views to adjust point-in-time join rules, target filters
-- (e.g. P/E caps, date windows, ticker exclusions), or derived features
-- directly in SQL without modifying Python ETL or training code.

DROP VIEW IF EXISTS sector_fundamentals;
DROP VIEW IF EXISTS v_scoring_universe;
DROP VIEW IF EXISTS v_training_dataset;
DROP VIEW IF EXISTS v_weekly_pit_panel;
DROP VIEW IF EXISTS v_macro_factors;

-- 1. Macro series with CPI YoY computed in SQL across 12 monthly observations.
CREATE VIEW v_macro_factors AS
WITH cpi AS (
    SELECT
        obs_date,
        available_date,
        series_id,
        value / NULLIF(
            LAG(value, 12) OVER (PARTITION BY series_id ORDER BY obs_date),
            0
        ) - 1.0 AS feature_value
    FROM macro_indicators
    WHERE series_id = 'CPIAUCSL'
),
other_macro AS (
    SELECT
        obs_date,
        available_date,
        series_id,
        value AS feature_value
    FROM macro_indicators
    WHERE series_id IN ('DGS10', 'UNRATE', 'VIXCLS')
)
SELECT obs_date, available_date, series_id, feature_value FROM cpi
UNION ALL
SELECT obs_date, available_date, series_id, feature_value FROM other_macro;


-- 2. Weekly point-in-time panel joining market features, SEC filings, and FRED/ALFRED macro.
--    Uses conservative availability guards:
--      - SEC filings:  sec.available_date <= market.as_of_date
--      - Macro series: macro.available_date < market.as_of_date (+1 day conservative lag)
CREATE VIEW v_weekly_pit_panel AS
WITH distinct_dates AS (
    SELECT DISTINCT as_of_date
    FROM weekly_market
    WHERE momentum_12m IS NOT NULL
      AND as_of_date >= '2016-01-01'
),
macro_dates AS (
    SELECT
        d.as_of_date,
        (SELECT MAX(m1.available_date) FROM macro_indicators m1 WHERE m1.series_id = 'DGS10'    AND m1.available_date < d.as_of_date) AS dgs10_dt,
        (SELECT MAX(m2.available_date) FROM macro_indicators m2 WHERE m2.series_id = 'CPIAUCSL' AND m2.available_date < d.as_of_date) AS cpi_dt,
        (SELECT MAX(m3.available_date) FROM macro_indicators m3 WHERE m3.series_id = 'UNRATE'   AND m3.available_date < d.as_of_date) AS unrate_dt,
        (SELECT MAX(m4.available_date) FROM macro_indicators m4 WHERE m4.series_id = 'VIXCLS'   AND m4.available_date < d.as_of_date) AS vix_dt
    FROM distinct_dates d
),
cpi_series AS (
    SELECT
        available_date,
        value / NULLIF(LAG(value, 12) OVER (ORDER BY obs_date), 0) - 1.0 AS cpi_yoy
    FROM macro_indicators
    WHERE series_id = 'CPIAUCSL'
),
macro_asof AS (
    SELECT
        md.as_of_date,
        (SELECT value   FROM macro_indicators WHERE series_id = 'DGS10'  AND available_date = md.dgs10_dt  ORDER BY obs_date DESC LIMIT 1) AS dgs10,
        (SELECT cpi_yoy FROM cpi_series       WHERE available_date = md.cpi_dt    LIMIT 1) AS cpi_yoy,
        (SELECT value   FROM macro_indicators WHERE series_id = 'UNRATE' AND available_date = md.unrate_dt ORDER BY obs_date DESC LIMIT 1) AS unrate,
        (SELECT value   FROM macro_indicators WHERE series_id = 'VIXCLS' AND available_date = md.vix_dt    ORDER BY obs_date DESC LIMIT 1) AS vix
    FROM macro_dates md
),
pit_sec AS (
    SELECT
        m.week_ending,
        m.as_of_date,
        m.ticker,
        m.sector,
        m.open,
        m.high,
        m.low,
        m.close,
        m.adj_close,
        m.volume,
        m.dividends,
        m.daily_return,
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
        m.relative_momentum_6m,
        f.period_end,
        f.available_date,
        f.net_income_q,
        f.diluted_eps_q,
        f.total_assets,
        COALESCE(
            f.rev_growth,
            (
                SELECT f2.rev_growth
                FROM sec_fundamentals f2
                WHERE f2.ticker = m.ticker
                  AND f2.available_date <= m.as_of_date
                  AND f2.rev_growth IS NOT NULL
                ORDER BY f2.available_date DESC, f2.period_end DESC
                LIMIT 1
            )
        ) AS rev_growth,
        COALESCE(
            f.margin,
            (
                SELECT f3.margin
                FROM sec_fundamentals f3
                WHERE f3.ticker = m.ticker
                  AND f3.available_date <= m.as_of_date
                  AND f3.margin IS NOT NULL
                ORDER BY f3.available_date DESC, f3.period_end DESC
                LIMIT 1
            )
        ) AS margin,
        f.ttm_eps,
        ROW_NUMBER() OVER (
            PARTITION BY m.ticker, m.week_ending
            ORDER BY f.available_date DESC, f.period_end DESC
        ) AS rn
    FROM weekly_market m
    LEFT JOIN sec_fundamentals f
      ON f.ticker = m.ticker
     AND f.available_date <= m.as_of_date
    WHERE m.momentum_12m IS NOT NULL
      AND m.as_of_date >= '2016-01-01'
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
    p.net_income_q,
    p.diluted_eps_q,
    p.total_assets,
    p.rev_growth,
    p.margin,
    p.ttm_eps,
    ma.dgs10,
    ma.cpi_yoy,
    ma.unrate,
    ma.vix,
    (p.close / p.ttm_eps) AS pe_ratio,
    LN(p.close / p.ttm_eps) AS log_pe
FROM pit_sec p
LEFT JOIN macro_asof ma
  ON ma.as_of_date = p.as_of_date
WHERE p.rn = 1
  AND p.ttm_eps > 0
  AND p.close > 0;


-- 3. Clean ML training dataset pulled directly by analytics/valuation.py.
CREATE VIEW v_training_dataset AS
SELECT
    week_ending,
    as_of_date,
    ticker,
    sector,
    momentum_1m,
    momentum_3m,
    momentum_6m,
    momentum_12m,
    volatility_20d,
    volatility_60d,
    max_drawdown_60d,
    log_avg_dollar_volume_20d,
    volume_ratio_20d,
    atr_pct_14d,
    beta_252d,
    relative_momentum_6m,
    dgs10,
    cpi_yoy,
    unrate,
    vix,
    rev_growth,
    margin,
    pe_ratio,
    log_pe
FROM v_weekly_pit_panel;


-- 4. Latest point-in-time observation per ticker for live scoring.
CREATE VIEW v_scoring_universe AS
WITH ranked AS (
    SELECT
        *,
        ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY week_ending DESC) AS ticker_rn
    FROM v_training_dataset
)
SELECT
    week_ending,
    as_of_date,
    ticker,
    sector,
    momentum_1m,
    momentum_3m,
    momentum_6m,
    momentum_12m,
    volatility_20d,
    volatility_60d,
    max_drawdown_60d,
    log_avg_dollar_volume_20d,
    volume_ratio_20d,
    atr_pct_14d,
    beta_252d,
    relative_momentum_6m,
    dgs10,
    cpi_yoy,
    unrate,
    vix,
    rev_growth,
    margin,
    pe_ratio,
    log_pe
FROM ranked
WHERE ticker_rn = 1;


-- 5. Latest fundamentals view consumed by the Streamlit screener and signal publisher.
CREATE VIEW sector_fundamentals AS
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
