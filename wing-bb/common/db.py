"""
db.py — the shared database layer and SQL-first serving interface.

Base domain tables are populated by ETL:
  - sector_prices     (daily cleaned equity prices for dashboard)
  - weekly_market     (weekly market, liquidity, drawdown, ATR & beta features)
  - sec_fundamentals  (quarterly SEC Company Facts with point-in-time available_date)
  - macro_indicators  (FRED / ALFRED series with first-release available_date)
  - analyst_signals   (human trade ideas shared with Wing A)

SQL transformation & serving views (defined in common/views.sql):
  - v_macro_factors
  - v_weekly_pit_panel
  - v_training_dataset
  - v_scoring_universe
  - sector_fundamentals
"""

from pathlib import Path

from sqlalchemy import create_engine, inspect, text

from common.config import DATABASE_URL

engine = create_engine(DATABASE_URL, future=True)
VIEWS_SQL_PATH = Path(__file__).resolve().with_name("views.sql")


def init_tables() -> None:
    """Create base domain tables if they do not exist, then refresh SQL views."""
    with engine.begin() as conn:
        # Table 1: cleaned daily prices, written by the Polars ETL step.
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS sector_prices (
                trade_date  DATE,
                ticker      VARCHAR(10),
                sector      VARCHAR(30),
                close       FLOAT,
                volume      BIGINT,
                daily_ret   FLOAT,
                PRIMARY KEY (trade_date, ticker)
            )
        """))

        # Table 2: weekly equity market behaviour features (input to PIT SQL joins).
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS weekly_market (
                as_of_date                DATE,
                week_ending               DATE,
                ticker                    VARCHAR(10),
                sector                    VARCHAR(30),
                open                      FLOAT,
                high                      FLOAT,
                low                       FLOAT,
                close                     FLOAT,
                adj_close                 FLOAT,
                volume                    BIGINT,
                dividends                 FLOAT,
                stock_splits              FLOAT,
                daily_return              FLOAT,
                momentum_1m               FLOAT,
                momentum_3m               FLOAT,
                momentum_6m               FLOAT,
                momentum_12m              FLOAT,
                volatility_20d            FLOAT,
                volatility_60d            FLOAT,
                max_drawdown_60d          FLOAT,
                log_avg_dollar_volume_20d FLOAT,
                volume_ratio_20d          FLOAT,
                atr_pct_14d               FLOAT,
                beta_252d                 FLOAT,
                relative_momentum_6m      FLOAT,
                PRIMARY KEY (week_ending, ticker)
            )
        """))

        # Table 3: SEC quarterly point-in-time fundamentals.
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS sec_fundamentals (
                ticker              VARCHAR(10),
                sector              VARCHAR(30),
                period_end          DATE,
                available_date      DATE,
                availability_method VARCHAR(64),
                net_income_q        FLOAT,
                diluted_eps_q       FLOAT,
                total_assets        FLOAT,
                rev_growth          FLOAT,
                margin              FLOAT,
                ttm_eps             FLOAT,
                PRIMARY KEY (ticker, period_end)
            )
        """))

        # Table 4: macroeconomic indicators from FRED / ALFRED.
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS macro_indicators (
                obs_date       DATE,
                available_date DATE,
                series_id      VARCHAR(20),
                series_name    VARCHAR(60),
                value          FLOAT,
                PRIMARY KEY (obs_date, series_id)
            )
        """))

        # Table 5: THE BRIDGE TO WING A.
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS analyst_signals (
                id          INTEGER PRIMARY KEY,
                created_at  TIMESTAMP,
                ticker      VARCHAR(10),
                direction   VARCHAR(5),
                conviction  INTEGER,
                thesis      TEXT,
                expires_at  TIMESTAMP
            )
        """))

        # Table 6: Model training run log (tracks performance & timings across runs).
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS model_training_runs (
                run_id            VARCHAR(36) PRIMARY KEY,
                trained_at        TIMESTAMP,
                training_sql      TEXT,
                training_rows     INTEGER,
                dev_rows          INTEGER,
                test_rows         INTEGER,
                n_weeks           INTEGER,
                date_min          VARCHAR(32),
                date_max          VARCHAR(32),
                best_experiment   VARCHAR(64),
                best_model_name   VARCHAR(64),
                best_features_json TEXT,
                best_params_json  TEXT,
                baseline_cv_mae   FLOAT,
                best_cv_mae       FLOAT,
                tuned_cv_mae      FLOAT,
                runner_up_model   VARCHAR(64),
                runner_up_cv_mae  FLOAT,
                test_mae_log      FLOAT,
                test_rmse_log     FLOAT,
                test_r2_log       FLOAT,
                test_mae_pe       FLOAT,
                test_rmse_pe      FLOAT,
                cv_time_s         FLOAT,
                tune_time_s       FLOAT,
                total_time_s      FLOAT,
                details_json      TEXT
            )
        """))

    # Migrate legacy macro_indicators table if it predates `available_date`.
    insp = inspect(engine)
    if "macro_indicators" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("macro_indicators")}
        if "available_date" not in cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE macro_indicators ADD COLUMN available_date DATE"))

    init_views()


def ensure_indexes() -> None:
    """Create indexes used by point-in-time SQL views (idempotent)."""
    ddl = [
        "CREATE INDEX IF NOT EXISTS idx_wm_date_ticker ON weekly_market (as_of_date, ticker)",
        "CREATE INDEX IF NOT EXISTS idx_wm_ticker_week ON weekly_market (ticker, week_ending)",
        "CREATE INDEX IF NOT EXISTS idx_sec_ticker_avail ON sec_fundamentals (ticker, available_date)",
        "CREATE INDEX IF NOT EXISTS idx_macro_sid_avail ON macro_indicators (series_id, available_date)",
    ]
    with engine.begin() as conn:
        for stmt in ddl:
            conn.execute(text(stmt))


def drop_views() -> None:
    """Drop managed SQL views before replacing base tables (PostgreSQL safe)."""
    with engine.begin() as conn:
        for view in (
            "sector_fundamentals",
            "v_scoring_universe",
            "v_training_dataset",
            "v_weekly_pit_panel",
            "v_macro_factors",
        ):
            conn.execute(text(f"DROP VIEW IF EXISTS {view}"))


def init_views() -> None:
    """Apply SQL view definitions from common/views.sql and ensure indexes."""
    # If upgrading an existing DB where sector_fundamentals was a legacy TABLE,
    # drop the table so the sector_fundamentals VIEW can replace it cleanly.
    insp = inspect(engine)
    if "sector_fundamentals" in insp.get_table_names():
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS sector_fundamentals"))

    # Drop unused legacy weekly_features table if present from earlier iterations.
    if "weekly_features" in insp.get_table_names():
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS weekly_features"))

    ensure_indexes()

    sql_text = VIEWS_SQL_PATH.read_text(encoding="utf-8")
    statements = [
        s.strip()
        for s in sql_text.split(";")
        if any(line.strip() and not line.strip().startswith("--") for line in s.splitlines())
    ]
    with engine.begin() as conn:
        for stmt in statements:
            conn.execute(text(stmt))
