"""Shared SQL database layer for Dualis.

The base relational tables are designed around 3NF:
- sectors / securities hold company and sector reference data;
- macro_series holds FRED series definitions;
- fact tables contain observations keyed by their natural business keys;
- model-run feature/parameter/detail values are stored as child rows, not JSON arrays.

The ETL must call ``sync_reference_data`` before inserting fact rows so ticker
and macro-series foreign keys already exist.
"""
from __future__ import annotations

import math
import re
from datetime import datetime

import pandas as pd
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event, inspect, text

from common.config import DATABASE_URL

if DATABASE_URL.startswith("sqlite") and DATABASE_URL != "sqlite:///:memory:":
    _raw_sqlite_path = DATABASE_URL.replace("sqlite:///", "", 1)
    if _raw_sqlite_path and _raw_sqlite_path != ":memory:":
        Path(_raw_sqlite_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

_connect_args = {"timeout": 30} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, future=True, connect_args=_connect_args)
VIEWS_SQL_PATH = Path(__file__).resolve().with_name("views.sql")


# SQLite requires per-connection foreign_keys enforcement and benefits from WAL
# journaling when shared across ETL/scorer and the Streamlit monitoring studio.
if engine.dialect.name == "sqlite":
    @event.listens_for(engine, "connect")
    def _configure_sqlite_connection(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=30000")
        if engine.url.database and engine.url.database != ":memory:":
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
        # Make LN() available even in SQLite builds without SQLITE_ENABLE_MATH_FUNCTIONS.
        dbapi_connection.create_function(
            "LN", 1,
            lambda value: math.log(value) if value is not None and value > 0 else None,
            deterministic=True,
        )
        cursor.close()


BASE_TABLE_DDL = [
    """
    CREATE TABLE IF NOT EXISTS sectors (
        sector_id INTEGER PRIMARY KEY,
        sector_name VARCHAR(50) NOT NULL UNIQUE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS securities (
        ticker VARCHAR(10) PRIMARY KEY,
        company_name VARCHAR(120),
        sector_id INTEGER,
        FOREIGN KEY (sector_id) REFERENCES sectors(sector_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS macro_series (
        series_id VARCHAR(20) PRIMARY KEY,
        series_name VARCHAR(100) NOT NULL
    )
    """,
    """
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
    )
    """,
    """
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
    )
    """,
    """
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
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS macro_indicators (
        obs_date DATE NOT NULL,
        available_date DATE,
        series_id VARCHAR(20) NOT NULL,
        value FLOAT,
        PRIMARY KEY (obs_date, series_id),
        FOREIGN KEY (series_id) REFERENCES macro_series(series_id)
    )
    """,
    """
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
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS model_run_features (
        run_id VARCHAR(36) NOT NULL,
        feature_name VARCHAR(100) NOT NULL,
        feature_order INTEGER NOT NULL,
        PRIMARY KEY (run_id, feature_name),
        UNIQUE (run_id, feature_order),
        FOREIGN KEY (run_id) REFERENCES model_training_runs(run_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS model_run_parameters (
        run_id VARCHAR(36) NOT NULL,
        parameter_name VARCHAR(100) NOT NULL,
        parameter_value TEXT,
        value_type VARCHAR(20),
        PRIMARY KEY (run_id, parameter_name),
        FOREIGN KEY (run_id) REFERENCES model_training_runs(run_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS model_run_details (
        run_id VARCHAR(36) NOT NULL,
        detail_key VARCHAR(150) NOT NULL,
        detail_value TEXT,
        value_type VARCHAR(20),
        PRIMARY KEY (run_id, detail_key),
        FOREIGN KEY (run_id) REFERENCES model_training_runs(run_id) ON DELETE CASCADE
    )
    """,
]

INDEX_DDL = [
    "CREATE INDEX IF NOT EXISTS idx_wm_date_ticker ON weekly_market (as_of_date, ticker)",
    "CREATE INDEX IF NOT EXISTS idx_wm_ticker_week ON weekly_market (ticker, week_ending)",
    "CREATE INDEX IF NOT EXISTS idx_sec_ticker_available_period ON sec_fundamentals (ticker, available_date, period_end)",
    "CREATE INDEX IF NOT EXISTS idx_macro_series_available_obs ON macro_indicators (series_id, available_date, obs_date)",
]

MANAGED_VIEWS = (
    "sector_fundamentals",
    "v_scoring_universe",
    "v_training_dataset",
    "v_weekly_pit_panel",
    "v_macro_factors",
)


def _records(data: Any) -> list[dict[str, Any]]:
    """Accept a pandas DataFrame, iterable of mappings, or None."""
    if data is None:
        return []
    if hasattr(data, "to_dict"):
        try:
            return list(data.to_dict(orient="records"))
        except TypeError:
            pass
    return [dict(row) for row in data]


def sync_reference_data(
    securities_data: Any = None,
    macro_series_data: Any = None,
) -> None:
    """Upsert dimension rows before loading fact tables.

    ``securities_data`` should contain ``ticker`` and ``sector`` columns (and
    optionally ``company_name``). ``macro_series_data`` should contain
    ``series_id`` and ``series_name`` columns.
    """
    security_rows = _records(securities_data)
    macro_rows = _records(macro_series_data)

    # A ticker must map to one sector in this current-sector dimension model.
    ticker_sectors: dict[str, str] = {}
    for row in security_rows:
        ticker = str(row.get("ticker", "")).strip().upper()
        sector = str(row.get("sector") or "").strip()
        if not ticker or not sector:
            continue
        previous = ticker_sectors.setdefault(ticker, sector)
        if previous != sector:
            raise ValueError(
                f"Ticker {ticker} has conflicting sector values: {previous!r} and {sector!r}."
            )

    with engine.begin() as conn:
        for row in security_rows:
            ticker = str(row.get("ticker", "")).strip().upper()
            if not ticker:
                continue
            sector_name = row.get("sector")
            sector_id = None
            if sector_name is not None and str(sector_name).strip():
                sector_name = str(sector_name).strip()
                conn.execute(
                    text("INSERT INTO sectors (sector_name) VALUES (:name) ON CONFLICT (sector_name) DO NOTHING"),
                    {"name": sector_name},
                )
                sector_id = conn.execute(
                    text("SELECT sector_id FROM sectors WHERE sector_name = :name"),
                    {"name": sector_name},
                ).scalar_one()
            conn.execute(
                text("""
                    INSERT INTO securities (ticker, company_name, sector_id)
                    VALUES (:ticker, :company_name, :sector_id)
                    ON CONFLICT (ticker) DO UPDATE SET
                        company_name = COALESCE(excluded.company_name, securities.company_name),
                        sector_id = COALESCE(excluded.sector_id, securities.sector_id)
                """),
                {
                    "ticker": ticker,
                    "company_name": row.get("company_name"),
                    "sector_id": sector_id,
                },
            )

        for row in macro_rows:
            series_id = str(row.get("series_id", "")).strip().upper()
            if not series_id:
                continue
            series_name = str(row.get("series_name") or series_id).strip()
            conn.execute(
                text("""
                    INSERT INTO macro_series (series_id, series_name)
                    VALUES (:series_id, :series_name)
                    ON CONFLICT (series_id) DO UPDATE SET
                        series_name = excluded.series_name
                """),
                {"series_id": series_id, "series_name": series_name},
            )


def prepare_fact_frame(table_name: str, frame: Any) -> Any:
    """Drop denormalised reference attributes and align ETL frames to a fact table.

    Examples:
      - sector_prices / weekly_market / sec_fundamentals: drop ``sector``;
      - macro_indicators: map ``observation_date`` to ``obs_date`` and drop
        ``series_name``.

    The returned object remains a DataFrame when a pandas DataFrame is passed.
    """
    if frame is None:
        return frame
    output = frame.copy()
    if table_name == "macro_indicators":
        if "obs_date" not in output.columns and "observation_date" in output.columns:
            output = output.rename(columns={"observation_date": "obs_date"})
        output = output.drop(columns=["series_name"], errors="ignore")
    elif table_name in {"sector_prices", "weekly_market", "sec_fundamentals"}:
        output = output.drop(columns=["sector"], errors="ignore")
    allowed = table_columns(table_name)
    output = output[[column for column in output.columns if column in allowed]]
    return output


# These columns are SQL DATE fields in the normalized schema. Pandas Timestamp
# objects are not directly supported by sqlite3 when executing raw text SQL,
# so convert them to native Python date objects before binding parameters.
SQL_DATE_COLUMNS = {
    "trade_date",
    "as_of_date",
    "week_ending",
    "period_end",
    "available_date",
    "obs_date",
}


def _normalise_sql_value(column_name: str, value: Any) -> Any:
    """Convert pandas/numpy scalar values into DB-API-compatible Python values."""
    # Handles None, NaN, NaT and pandas nullable scalar values.
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        # Non-scalar values are not expected in the domain fact tables; leave
        # them unchanged so the database reports a useful binding error.
        pass

    if isinstance(value, pd.Timestamp):
        if column_name in SQL_DATE_COLUMNS:
            return value.date()
        return value.to_pydatetime()

    if isinstance(value, datetime) and column_name in SQL_DATE_COLUMNS:
        return value.date()

    # Convert NumPy scalar types (for example int64/float64/bool_) to native
    # Python values supported by sqlite3.
    item = getattr(value, "item", None)
    if callable(item):
        try:
            value = item()
        except (TypeError, ValueError):
            pass

    # numpy.datetime64.item() can itself return a Python datetime.
    if isinstance(value, datetime) and column_name in SQL_DATE_COLUMNS:
        return value.date()

    return value


def _records_for_database(frame: Any) -> list[dict[str, Any]]:
    """Return records with values adapted for SQLite/SQLAlchemy parameter binding."""
    raw_records = frame.to_dict(orient="records")
    return [
        {column: _normalise_sql_value(column, value) for column, value in record.items()}
        for record in raw_records
    ]


def bulk_upsert_frame(table_name: str, frame: Any, conflict_columns: list[str]) -> None:
    """Upsert a DataFrame into a normalised fact table.

    The frame is automatically stripped of denormalised ``sector`` or
    ``series_name`` attributes. Call in FK order: sector_prices before
    weekly_market; reference dimensions before all fact tables.
    """
    allowed_tables = {
        "sector_prices", "weekly_market", "sec_fundamentals", "macro_indicators"
    }
    if table_name not in allowed_tables:
        raise ValueError(f"Unsupported fact table: {table_name}")
    data = prepare_fact_frame(table_name, frame)
    if data is None or data.empty:
        return

    columns = list(data.columns)
    missing_keys = set(conflict_columns) - set(columns)
    if missing_keys:
        raise ValueError(f"Missing conflict columns for {table_name}: {sorted(missing_keys)}")
    update_columns = [column for column in columns if column not in conflict_columns]
    quoted_columns = ", ".join(f'"{column}"' for column in columns)
    placeholders = ", ".join(f":{column}" for column in columns)
    conflict_sql = ", ".join(f'"{column}"' for column in conflict_columns)
    if update_columns:
        update_sql = ", ".join(
            f'"{column}" = excluded."{column}"' for column in update_columns
        )
        conflict_action = f"DO UPDATE SET {update_sql}"
    else:
        conflict_action = "DO NOTHING"
    statement = text(
        f'INSERT INTO "{table_name}" ({quoted_columns}) VALUES ({placeholders}) '
        f'ON CONFLICT ({conflict_sql}) {conflict_action}'
    )
    with engine.begin() as conn:
        conn.execute(statement, _records_for_database(data))


def load_domain_frames(
    prices_frame: Any,
    weekly_frame: Any,
    sec_frame: Any,
    macro_frame: Any,
) -> None:
    """Load the four ETL outputs into the normalised tables in FK-safe order.

    This is the intended entry point for ``etl/pipeline.py``. It creates the
    schema/views, upserts ticker and macro dimensions, then upserts daily prices
    before the weekly feature rows that reference them.
    """
    init_tables()

    security_rows: dict[str, dict[str, Any]] = {}
    for frame in (prices_frame, weekly_frame, sec_frame):
        for row in _records(frame):
            ticker = str(row.get("ticker", "")).strip().upper()
            if not ticker:
                continue
            sector = row.get("sector")
            if sector is None or (isinstance(sector, float) and math.isnan(sector)):
                sector = None
            else:
                sector = str(sector).strip() or None
            candidate = {"ticker": ticker, "sector": sector, "company_name": row.get("company_name")}
            previous = security_rows.get(ticker)
            if previous and previous.get("sector") and sector and previous["sector"] != sector:
                raise ValueError(
                    f"Ticker {ticker} has conflicting sector values: "
                    f"{previous['sector']!r} and {sector!r}."
                )
            if previous is None or (not previous.get("sector") and sector):
                security_rows[ticker] = candidate

    macro_series: dict[str, dict[str, Any]] = {}
    for row in _records(macro_frame):
        series_id = str(row.get("series_id", "")).strip().upper()
        if series_id:
            macro_series[series_id] = {
                "series_id": series_id,
                "series_name": row.get("series_name") or series_id,
            }

    sync_reference_data(
        securities_data=list(security_rows.values()),
        macro_series_data=list(macro_series.values()),
    )

    # The weekly row has a composite FK to the actual daily price observation.
    bulk_upsert_frame("sector_prices", prices_frame, ["trade_date", "ticker"])
    bulk_upsert_frame("weekly_market", weekly_frame, ["week_ending", "ticker"])
    bulk_upsert_frame("sec_fundamentals", sec_frame, ["ticker", "period_end"])
    bulk_upsert_frame("macro_indicators", macro_frame, ["obs_date", "series_id"])


def init_tables() -> None:
    """Create the 3NF base tables, indexes and managed SQL views.

    For an existing pre-3NF database, run ``migrate_to_3nf.py`` first. This
    function intentionally does not drop or silently rebuild populated tables.
    """
    existing_tables = set(inspect(engine).get_table_names())
    if "sector_fundamentals" in existing_tables:
        raise RuntimeError(
            "sector_fundamentals is still a physical legacy table. "
            "Back up the database and run migrate_to_3nf.py before init_tables()."
        )

    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS idx_signals_ticker_created"))
        conn.execute(text("DROP TABLE IF EXISTS analyst_signals"))
        for ddl in BASE_TABLE_DDL:
            conn.execute(text(ddl))
        for ddl in INDEX_DDL:
            conn.execute(text(ddl))

    init_views()


def _strip_full_line_sql_comments(sql_text: str) -> str:
    """Remove full-line -- comments before semicolon-based statement splitting."""
    return re.sub(r"(?m)^\s*--[^\n]*(?:\n|$)", "", sql_text)


def _split_sql_statements(sql_text: str) -> list[str]:
    """Split the project's simple DDL script after stripping full-line comments.

    The views file deliberately contains no semicolons inside quoted literals.
    """
    cleaned = _strip_full_line_sql_comments(sql_text)
    return [part.strip() for part in cleaned.split(";") if part.strip()]


def drop_views() -> None:
    """Drop managed views, preserving any physical tables with the same names."""
    insp = inspect(engine)
    existing_views = set(insp.get_view_names())
    with engine.begin() as conn:
        for view_name in MANAGED_VIEWS:
            if view_name in existing_views:
                conn.execute(text(f"DROP VIEW IF EXISTS {view_name}"))


def init_views() -> None:
    """Create or replace managed point-in-time serving views."""
    existing_tables = set(inspect(engine).get_table_names())
    if "sector_fundamentals" in existing_tables:
        raise RuntimeError(
            "Cannot create sector_fundamentals view while a table with that name exists. "
            "Run migrate_to_3nf.py to archive the legacy table first."
        )

    drop_views()
    sql_text = VIEWS_SQL_PATH.read_text(encoding="utf-8")
    statements = _split_sql_statements(sql_text)
    with engine.begin() as conn:
        for statement in statements:
            conn.execute(text(statement))


def table_columns(table_name: str) -> set[str]:
    """Return column names for a table; useful for ETL schema checks."""
    return {column["name"] for column in inspect(engine).get_columns(table_name)}
