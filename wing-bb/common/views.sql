-- Point-in-time transformation and serving views for Dualis.
-- Base tables are normalised: sector and macro-series descriptions are joined
-- from their reference tables rather than repeated in observation tables.

-- 1. Macro features in long format. CPI YoY is calculated once here.
CREATE VIEW v_macro_factors AS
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

-- 2. Complete weekly point-in-time panel. It retains all stocks, including
--    those with zero, negative, or unavailable EPS. Sector is joined from the
--    securities/sectors reference tables, not duplicated in weekly_market.
CREATE VIEW v_weekly_pit_panel AS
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
      AND m.as_of_date >= '2016-01-01'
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

-- 3. Historical supervised-learning dataset: only observations with a valid
--    positive P/E target belong in the regression training set.
CREATE VIEW v_training_dataset AS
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

-- 4. Latest observation per security for scoring. Unlike the training view,
--    this does not require positive EPS or a non-null P/E target.
CREATE VIEW v_scoring_universe AS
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

-- 5. Latest company snapshot for the Streamlit screener.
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
