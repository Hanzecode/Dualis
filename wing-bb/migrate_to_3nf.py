"""One-time, backup-first SQLite migration to the Dualis 3NF schema.

Run from the project root:
    python -m common.migrate_to_3nf

This migration preserves legacy tables that are no longer part of the active
schema by renaming them with a ``_legacy_backup`` suffix. It also copies the
relevant sector and FRED series descriptions into reference tables.
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

from common.config import DATABASE_URL


URL = make_url(DATABASE_URL)
if URL.get_backend_name() != "sqlite":
    raise RuntimeError("migrate_to_3nf.py currently supports SQLite databases only.")
if not URL.database or URL.database == ":memory:":
    raise RuntimeError("A file-backed SQLite database is required for backup/migration.")

DB_PATH = Path(URL.database).expanduser().resolve()


TABLE_DDL: dict[str, str] = {
    "sectors": """CREATE TABLE sectors (
        sector_id INTEGER PRIMARY KEY,
        sector_name VARCHAR(50) NOT NULL UNIQUE
    )""",
    "securities": """CREATE TABLE securities (
        ticker VARCHAR(10) PRIMARY KEY,
        company_name VARCHAR(120),
        sector_id INTEGER,
        FOREIGN KEY (sector_id) REFERENCES sectors(sector_id)
    )""",
    "macro_series": """CREATE TABLE macro_series (
        series_id VARCHAR(20) PRIMARY KEY,
        series_name VARCHAR(100) NOT NULL
    )""",
    "sector_prices": """CREATE TABLE {table} (
        trade_date DATE NOT NULL,
        ticker VARCHAR(10) NOT NULL,
        open FLOAT, high FLOAT, low FLOAT, close FLOAT, adj_close FLOAT,
        volume BIGINT, dividends FLOAT, stock_splits FLOAT,
        PRIMARY KEY (trade_date, ticker),
        FOREIGN KEY (ticker) REFERENCES securities(ticker)
    )""",
    "weekly_market": """CREATE TABLE {table} (
        as_of_date DATE NOT NULL,
        week_ending DATE NOT NULL,
        ticker VARCHAR(10) NOT NULL,
        momentum_1m FLOAT, momentum_3m FLOAT, momentum_6m FLOAT,
        momentum_12m FLOAT, volatility_20d FLOAT, volatility_60d FLOAT,
        max_drawdown_60d FLOAT, log_avg_dollar_volume_20d FLOAT,
        volume_ratio_20d FLOAT, atr_pct_14d FLOAT, beta_252d FLOAT,
        relative_momentum_6m FLOAT,
        PRIMARY KEY (week_ending, ticker),
        UNIQUE (as_of_date, ticker),
        FOREIGN KEY (ticker) REFERENCES securities(ticker),
        FOREIGN KEY (as_of_date, ticker) REFERENCES sector_prices(trade_date, ticker)
    )""",
    "sec_fundamentals": """CREATE TABLE {table} (
        ticker VARCHAR(10) NOT NULL,
        period_end DATE NOT NULL,
        available_date DATE,
        availability_method VARCHAR(64),
        net_income_q FLOAT, diluted_eps_q FLOAT, total_assets FLOAT,
        rev_growth FLOAT, margin FLOAT, ttm_eps FLOAT,
        PRIMARY KEY (ticker, period_end),
        FOREIGN KEY (ticker) REFERENCES securities(ticker)
    )""",
    "macro_indicators": """CREATE TABLE {table} (
        obs_date DATE NOT NULL,
        available_date DATE,
        series_id VARCHAR(20) NOT NULL,
        value FLOAT,
        PRIMARY KEY (obs_date, series_id),
        FOREIGN KEY (series_id) REFERENCES macro_series(series_id)
    )""",
    "analyst_signals": """CREATE TABLE {table} (
        id INTEGER PRIMARY KEY,
        created_at TIMESTAMP,
        ticker VARCHAR(10) NOT NULL,
        direction VARCHAR(5) CHECK (direction IN ('long', 'short')),
        conviction INTEGER CHECK (conviction BETWEEN 1 AND 5),
        thesis TEXT,
        expires_at TIMESTAMP,
        FOREIGN KEY (ticker) REFERENCES securities(ticker)
    )""",
    "model_training_runs": """CREATE TABLE {table} (
        run_id VARCHAR(36) PRIMARY KEY,
        trained_at TIMESTAMP,
        training_sql TEXT,
        training_rows INTEGER, dev_rows INTEGER, test_rows INTEGER,
        n_weeks INTEGER, date_min DATE, date_max DATE,
        best_experiment VARCHAR(64), best_model_name VARCHAR(64),
        baseline_cv_mae FLOAT, best_cv_mae FLOAT, tuned_cv_mae FLOAT,
        runner_up_model VARCHAR(64), runner_up_cv_mae FLOAT,
        test_mae_log FLOAT, test_rmse_log FLOAT, test_r2_log FLOAT,
        test_mae_pe FLOAT, test_rmse_pe FLOAT,
        cv_time_s FLOAT, tune_time_s FLOAT, total_time_s FLOAT
    )""",
    "model_run_features": """CREATE TABLE model_run_features (
        run_id VARCHAR(36) NOT NULL,
        feature_name VARCHAR(100) NOT NULL,
        feature_order INTEGER NOT NULL,
        PRIMARY KEY (run_id, feature_name),
        UNIQUE (run_id, feature_order),
        FOREIGN KEY (run_id) REFERENCES model_training_runs(run_id) ON DELETE CASCADE
    )""",
    "model_run_parameters": """CREATE TABLE model_run_parameters (
        run_id VARCHAR(36) NOT NULL,
        parameter_name VARCHAR(100) NOT NULL,
        parameter_value TEXT,
        value_type VARCHAR(20),
        PRIMARY KEY (run_id, parameter_name),
        FOREIGN KEY (run_id) REFERENCES model_training_runs(run_id) ON DELETE CASCADE
    )""",
    "model_run_details": """CREATE TABLE model_run_details (
        run_id VARCHAR(36) NOT NULL,
        detail_key VARCHAR(150) NOT NULL,
        detail_value TEXT,
        value_type VARCHAR(20),
        PRIMARY KEY (run_id, detail_key),
        FOREIGN KEY (run_id) REFERENCES model_training_runs(run_id) ON DELETE CASCADE
    )""",
}


def _table_exists(conn, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _view_exists(conn, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='view' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _columns(conn, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _rows(conn, table: str) -> list[dict[str, Any]]:
    if not _table_exists(conn, table):
        return []
    cursor = conn.execute(f'SELECT * FROM "{table}"')
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _archive_name(conn, base: str) -> str:
    candidate = f"{base}_legacy_backup"
    if not _table_exists(conn, candidate):
        return candidate
    return f"{base}_legacy_backup_{datetime.now():%Y%m%d%H%M%S}"


def _create_dimensions(conn) -> None:
    for name in ("sectors", "securities", "macro_series"):
        if not _table_exists(conn, name):
            conn.execute(TABLE_DDL[name])


def _populate_dimensions(conn) -> None:
    """Extract the current ticker-sector mapping and FRED series labels."""
    # Prefer the most recent weekly mapping, then daily prices, then SEC rows.
    sector_sources = [
        ("weekly_market", "as_of_date"),
        ("sector_prices", "trade_date"),
        ("sec_fundamentals", "available_date"),
    ]
    ticker_sector: dict[str, str] = {}
    all_tickers: set[str] = set()
    for table, date_col in sector_sources:
        if not _table_exists(conn, table):
            continue
        cols = _columns(conn, table)
        if "ticker" not in cols:
            continue
        for (ticker,) in conn.execute(
            f'SELECT DISTINCT ticker FROM "{table}" WHERE ticker IS NOT NULL'
        ):
            all_tickers.add(str(ticker).strip().upper())
        if "sector" not in cols:
            continue
        order = f' ORDER BY "{date_col}" DESC' if date_col in cols else ""
        for row in conn.execute(
            f'SELECT ticker, sector FROM "{table}" WHERE ticker IS NOT NULL AND sector IS NOT NULL{order}'
        ):
            ticker = str(row[0]).strip().upper()
            sector = str(row[1]).strip()
            if ticker and sector:
                ticker_sector.setdefault(ticker, sector)

    # Retain tickers that may only appear in analyst_signals.
    if _table_exists(conn, "analyst_signals") and "ticker" in _columns(conn, "analyst_signals"):
        for (ticker,) in conn.execute("SELECT DISTINCT ticker FROM analyst_signals WHERE ticker IS NOT NULL"):
            all_tickers.add(str(ticker).strip().upper())
    for ticker in all_tickers:
        ticker_sector.setdefault(ticker, "")

    for ticker, sector_name in ticker_sector.items():
        sector_id = None
        if sector_name:
            conn.execute(
                "INSERT OR IGNORE INTO sectors (sector_name) VALUES (?)", (sector_name,)
            )
            sector_id = conn.execute(
                "SELECT sector_id FROM sectors WHERE sector_name=?", (sector_name,)
            ).fetchone()[0]
        conn.execute(
            """INSERT INTO securities (ticker, sector_id) VALUES (?, ?)
               ON CONFLICT(ticker) DO UPDATE SET
               sector_id=COALESCE(excluded.sector_id, securities.sector_id)""",
            (ticker, sector_id),
        )

    if _table_exists(conn, "macro_indicators"):
        cols = _columns(conn, "macro_indicators")
        if "series_id" in cols:
            name_expr = "series_name" if "series_name" in cols else "series_id"
            for series_id, series_name in conn.execute(
                f'SELECT DISTINCT series_id, {name_expr} FROM macro_indicators WHERE series_id IS NOT NULL'
            ):
                conn.execute(
                    """INSERT INTO macro_series (series_id, series_name) VALUES (?, ?)
                       ON CONFLICT(series_id) DO UPDATE SET series_name=excluded.series_name""",
                    (str(series_id).strip().upper(), str(series_name or series_id)),
                )


def _rebuild_table(conn, table: str, columns: list[str], aliases: dict[str, str] | None = None) -> None:
    """Rebuild a legacy table to remove redundant attributes and add new fields."""
    aliases = aliases or {}
    if not _table_exists(conn, table):
        conn.execute(TABLE_DDL[table].format(table=table) if "{table}" in TABLE_DDL[table] else TABLE_DDL[table])
        return

    old_columns = _columns(conn, table)
    temp = f"{table}__3nf_new"
    if _table_exists(conn, temp):
        conn.execute(f'DROP TABLE "{temp}"')
    conn.execute(TABLE_DDL[table].format(table=temp))

    select_exprs: list[str] = []
    for column in columns:
        source = column if column in old_columns else aliases.get(column)
        if source and source in old_columns:
            select_exprs.append(f'"{source}"')
        else:
            select_exprs.append("NULL")
    col_sql = ", ".join(f'"{col}"' for col in columns)
    expr_sql = ", ".join(select_exprs)
    conn.execute(
        f'INSERT OR REPLACE INTO "{temp}" ({col_sql}) SELECT {expr_sql} FROM "{table}"'
    )
    conn.execute(f'DROP TABLE "{table}"')
    conn.execute(f'ALTER TABLE "{temp}" RENAME TO "{table}"')


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, (dict, list)):
        return "json"
    return "string"


def _flatten(value: Any, prefix: str = "") -> list[tuple[str, Any]]:
    result: list[tuple[str, Any]] = []
    if isinstance(value, dict):
        for key, child in value.items():
            key_name = f"{prefix}.{key}" if prefix else str(key)
            result.extend(_flatten(child, key_name))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            key_name = f"{prefix}[{index}]"
            result.extend(_flatten(child, key_name))
    else:
        result.append((prefix or "value", value))
    return result


def _migrate_model_metadata(conn, legacy_run_rows: list[dict[str, Any]]) -> None:
    for row in legacy_run_rows:
        run_id = row.get("run_id")
        if not run_id:
            continue
        raw_features = row.get("best_features_json")
        if raw_features:
            try:
                features = json.loads(raw_features) if isinstance(raw_features, str) else raw_features
                for index, feature in enumerate(features or []):
                    conn.execute(
                        "INSERT OR IGNORE INTO model_run_features VALUES (?, ?, ?)",
                        (run_id, str(feature), index),
                    )
            except (ValueError, TypeError):
                conn.execute(
                    "INSERT OR IGNORE INTO model_run_details VALUES (?, ?, ?, ?)",
                    (run_id, "legacy_best_features_json", str(raw_features), "string"),
                )

        raw_params = row.get("best_params_json")
        if raw_params:
            try:
                params = json.loads(raw_params) if isinstance(raw_params, str) else raw_params
                if isinstance(params, dict):
                    for key, value in params.items():
                        conn.execute(
                            "INSERT OR REPLACE INTO model_run_parameters VALUES (?, ?, ?, ?)",
                            (run_id, str(key), json.dumps(value) if isinstance(value, (dict, list)) else (None if value is None else str(value)), _json_type(value)),
                        )
            except (ValueError, TypeError):
                conn.execute(
                    "INSERT OR IGNORE INTO model_run_details VALUES (?, ?, ?, ?)",
                    (run_id, "legacy_best_params_json", str(raw_params), "string"),
                )

        raw_details = row.get("details_json")
        if raw_details:
            try:
                details = json.loads(raw_details) if isinstance(raw_details, str) else raw_details
                for key, value in _flatten(details):
                    conn.execute(
                        "INSERT OR REPLACE INTO model_run_details VALUES (?, ?, ?, ?)",
                        (run_id, key[:150], json.dumps(value) if isinstance(value, (dict, list)) else (None if value is None else str(value)), _json_type(value)),
                    )
            except (ValueError, TypeError):
                conn.execute(
                    "INSERT OR IGNORE INTO model_run_details VALUES (?, ?, ?, ?)",
                    (run_id, "legacy_details_json", str(raw_details), "string"),
                )


def migrate() -> Path:
    if not DB_PATH.exists():
        raise FileNotFoundError(f"Database file does not exist: {DB_PATH}")

    backup_path = DB_PATH.with_name(
        f"{DB_PATH.stem}_before_3nf_{datetime.now():%Y%m%d_%H%M%S}{DB_PATH.suffix}"
    )
    shutil.copy2(DB_PATH, backup_path)

    import sqlite3
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")

        # Preserve old physical tables that are replaced by views or new designs.
        if _table_exists(conn, "sector_fundamentals"):
            archive = _archive_name(conn, "sector_fundamentals")
            conn.execute(f'ALTER TABLE sector_fundamentals RENAME TO "{archive}"')
        if _table_exists(conn, "weekly_features"):
            archive = _archive_name(conn, "weekly_features")
            conn.execute(f'ALTER TABLE weekly_features RENAME TO "{archive}"')

        # Remove old managed views before rebuilding their dependencies.
        for view in (
            "sector_fundamentals", "v_scoring_universe", "v_training_dataset",
            "v_weekly_pit_panel", "v_macro_factors",
        ):
            if _view_exists(conn, view):
                conn.execute(f'DROP VIEW "{view}"')

        _create_dimensions(conn)
        _populate_dimensions(conn)

        old_run_rows = _rows(conn, "model_training_runs")

        _rebuild_table(
            conn, "sector_prices",
            ["trade_date", "ticker", "open", "high", "low", "close", "adj_close", "volume", "dividends", "stock_splits"],
        )

        # Recover weekly OHLC/action snapshots into their correct daily-price
        # relation when an older schema stored them only in weekly_market.
        if _table_exists(conn, "weekly_market"):
            weekly_cols = _columns(conn, "weekly_market")
            price_cols = _columns(conn, "sector_prices")
            recover_fields = [
                field for field in ("open", "high", "low", "close", "adj_close", "volume", "dividends", "stock_splits")
                if field in weekly_cols and field in price_cols
            ]
            if {"as_of_date", "ticker"}.issubset(weekly_cols) and recover_fields:
                insert_cols = ["trade_date", "ticker", *recover_fields]
                select_cols = ["as_of_date", "ticker", *recover_fields]
                conn.execute(
                    f'''INSERT OR IGNORE INTO sector_prices ({', '.join(insert_cols)})
                        SELECT {', '.join(select_cols)} FROM weekly_market
                        WHERE as_of_date IS NOT NULL AND ticker IS NOT NULL'''
                )
            for field in ("open", "high", "low", "close", "adj_close", "volume", "dividends", "stock_splits"):
                if field in weekly_cols and field in price_cols:
                    conn.execute(
                        f'''UPDATE sector_prices AS p
                            SET "{field}" = COALESCE(p."{field}", (
                                SELECT w."{field}" FROM weekly_market w
                                WHERE w.ticker = p.ticker AND w.as_of_date = p.trade_date
                            ))
                            WHERE EXISTS (
                                SELECT 1 FROM weekly_market w
                                WHERE w.ticker = p.ticker AND w.as_of_date = p.trade_date
                                  AND w."{field}" IS NOT NULL
                            )'''
                    )

        _rebuild_table(
            conn, "weekly_market",
            ["as_of_date", "week_ending", "ticker", "momentum_1m", "momentum_3m", "momentum_6m", "momentum_12m", "volatility_20d", "volatility_60d", "max_drawdown_60d", "log_avg_dollar_volume_20d", "volume_ratio_20d", "atr_pct_14d", "beta_252d", "relative_momentum_6m"],
        )
        _rebuild_table(
            conn, "sec_fundamentals",
            ["ticker", "period_end", "available_date", "availability_method", "net_income_q", "diluted_eps_q", "total_assets", "rev_growth", "margin", "ttm_eps"],
        )
        _rebuild_table(
            conn, "macro_indicators",
            ["obs_date", "available_date", "series_id", "value"],
        )
        _rebuild_table(
            conn, "analyst_signals",
            ["id", "created_at", "ticker", "direction", "conviction", "thesis", "expires_at"],
        )
        _rebuild_table(
            conn, "model_training_runs",
            ["run_id", "trained_at", "training_sql", "training_rows", "dev_rows", "test_rows", "n_weeks", "date_min", "date_max", "best_experiment", "best_model_name", "baseline_cv_mae", "best_cv_mae", "tuned_cv_mae", "runner_up_model", "runner_up_cv_mae", "test_mae_log", "test_rmse_log", "test_r2_log", "test_mae_pe", "test_rmse_pe", "cv_time_s", "tune_time_s", "total_time_s"],
        )

        for name in ("model_run_features", "model_run_parameters", "model_run_details"):
            if not _table_exists(conn, name):
                conn.execute(TABLE_DDL[name])
        _migrate_model_metadata(conn, old_run_rows)

        # Recreate indexes after the legacy tables have been rebuilt.
        index_sql = [
            "CREATE INDEX IF NOT EXISTS idx_wm_date_ticker ON weekly_market (as_of_date, ticker)",
            "CREATE INDEX IF NOT EXISTS idx_wm_ticker_week ON weekly_market (ticker, week_ending)",
            "CREATE INDEX IF NOT EXISTS idx_sec_ticker_available_period ON sec_fundamentals (ticker, available_date, period_end)",
            "CREATE INDEX IF NOT EXISTS idx_macro_series_available_obs ON macro_indicators (series_id, available_date, obs_date)",
            "CREATE INDEX IF NOT EXISTS idx_signals_ticker_created ON analyst_signals (ticker, created_at)",
        ]
        for statement in index_sql:
            conn.execute(statement)

        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(f"Foreign-key violations after migration: {violations[:10]}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return backup_path


if __name__ == "__main__":
    backup = migrate()
    print(f"3NF migration completed. Backup: {backup}")
    print("Next: run the ETL after updating it to sync reference rows before fact rows.")
