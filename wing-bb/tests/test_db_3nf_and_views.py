"""CI/CD tests for Wing B's 3NF SQLite schema, container bootstrap scripts,
foreign-key integrity, and point-in-time SQL views (`common/views.sql`).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine, event, inspect, text

from common.db import BASE_TABLE_DDL, MANAGED_VIEWS, sync_reference_data

WING_B_ROOT = Path(__file__).resolve().parents[1]


class TestWingB3NFSchemaAndContainerSQL:

    def test_human_signal_files_and_table_are_absent(self, seeded_wing_b_db):
        assert not (WING_B_ROOT / "common" / "signal_bridge.py").exists()
        assert not (WING_B_ROOT / "wing_a_consumer_example.py").exists()
        assert not (WING_B_ROOT / "dashboard" / "pages" / "5_signal_publisher.py").exists()

        insp = inspect(seeded_wing_b_db["engine"])
        tables = set(insp.get_table_names())
        views = set(insp.get_view_names())

        assert "analyst_signals" not in tables
        assert {
            "sectors",
            "securities",
            "macro_series",
            "sector_prices",
            "weekly_market",
            "sec_fundamentals",
            "macro_indicators",
            "model_training_runs",
            "model_run_features",
            "model_run_parameters",
            "model_run_details",
        }.issubset(tables)
        assert set(MANAGED_VIEWS).issubset(views)

    def test_container_schema_and_views_sql_bootstrap_clean_sqlite(self, tmp_path):
        """Prove wing-b-db's Docker entrypoint SQL scripts initialize cleanly."""
        ddl_joined = "\n".join(BASE_TABLE_DDL)
        assert "sector_id INTEGER PRIMARY KEY" in ddl_joined
        assert "analyst_signals" not in ddl_joined

        schema_sql = (WING_B_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
        views_sql = (WING_B_ROOT / "common" / "views.sql").read_text(encoding="utf-8")

        db_file = tmp_path / "wing_b_container_test.db"
        conn = sqlite3.connect(str(db_file))
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(schema_sql)
            conn.executescript(views_sql)

            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            views = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='view'")
            }
            assert len(tables) == 11
            assert "analyst_signals" not in tables
            assert set(MANAGED_VIEWS) == views

            # Verify FK enforcement rejects orphan price row for unknown ticker
            conn.execute("PRAGMA foreign_keys = ON")
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO sector_prices (trade_date, ticker, close) VALUES ('2025-01-02', 'MISSING', 10.0)"
                )
        finally:
            conn.close()

    def test_conflicting_ticker_sector_raises_value_error(self, seeded_wing_b_db):
        with pytest.raises(ValueError, match="conflicting sector"):
            sync_reference_data(
                securities_data=[
                    {"ticker": "AAPL", "sector": "Technology"},
                    {"ticker": "AAPL", "sector": "Energy"},
                ]
            )


class TestPointInTimeViewsNoLookahead:

    def test_views_prevent_fundamental_lookahead_and_filter_negative_eps(self, tmp_path):
        """Verify `sec.available_date <= m.as_of_date` prevents future-filing leakage."""
        test_db = tmp_path / "pit_check.db"
        eng = create_engine(f"sqlite:///{test_db}", future=True)

        @event.listens_for(eng, "connect")
        def _cfg(dbapi_conn, _rec):
            import math
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            dbapi_conn.create_function(
                "LN", 1, lambda v: math.log(v) if v is not None and v > 0 else None, deterministic=True
            )
            cur.close()

        schema_sql = (WING_B_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
        views_sql = (WING_B_ROOT / "common" / "views.sql").read_text(encoding="utf-8")
        raw_conn = sqlite3.connect(str(test_db))
        raw_conn.executescript(schema_sql)
        raw_conn.executescript(views_sql)
        raw_conn.close()

        with eng.begin() as conn:
            conn.execute(text("INSERT INTO sectors (sector_id, sector_name) VALUES (1, 'Technology')"))
            conn.execute(text("INSERT INTO securities (ticker, sector_id) VALUES ('AAPL', 1), ('LOSS', 1)"))
            conn.execute(
                text(
                    "INSERT INTO sector_prices (trade_date, ticker, close, adj_close, volume) VALUES "
                    "('2024-05-03', 'AAPL', 200.0, 200.0, 1000), "
                    "('2024-05-17', 'AAPL', 200.0, 200.0, 1000), "
                    "('2024-05-17', 'LOSS', 50.0, 50.0, 1000)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO weekly_market (as_of_date, week_ending, ticker, momentum_12m) VALUES "
                    "('2024-05-03', '2024-05-03', 'AAPL', 0.15), "
                    "('2024-05-17', '2024-05-17', 'AAPL', 0.18), "
                    "('2024-05-17', '2024-05-17', 'LOSS', -0.20)"
                )
            )
            # Q1 ended 2024-03-31 (ttm_eps = 10.0 -> P/E = 20.0), filed and available on 2024-05-10!
            # Prior filing (2023-12-31) had ttm_eps = 5.0 (P/E = 40.0), available 2024-02-15.
            conn.execute(
                text(
                    "INSERT INTO sec_fundamentals (ticker, period_end, available_date, ttm_eps) VALUES "
                    "('AAPL', '2023-12-31', '2024-02-15', 5.0), "
                    "('AAPL', '2024-03-31', '2024-05-10', 10.0), "
                    "('LOSS', '2024-03-31', '2024-05-01', -2.0)"
                )
            )

        pit = pd.read_sql("SELECT as_of_date, ticker, ttm_eps, pe_ratio FROM v_weekly_pit_panel ORDER BY ticker, as_of_date", eng)
        aapl_may3 = pit[(pit["ticker"] == "AAPL") & (pit["as_of_date"] == "2024-05-03")].iloc[0]
        aapl_may17 = pit[(pit["ticker"] == "AAPL") & (pit["as_of_date"] == "2024-05-17")].iloc[0]

        # On 2024-05-03, the 2024-03-31 filing (available 2024-05-10) MUST NOT leak!
        assert aapl_may3["ttm_eps"] == pytest.approx(5.0)
        assert aapl_may3["pe_ratio"] == pytest.approx(40.0)

        # By 2024-05-17, the 2024-03-31 filing IS available -> ttm_eps = 10.0, P/E = 20.0
        assert aapl_may17["ttm_eps"] == pytest.approx(10.0)
        assert aapl_may17["pe_ratio"] == pytest.approx(20.0)

        # Negative EPS stock stays in v_weekly_pit_panel and v_scoring_universe with NULL pe_ratio,
        # but is excluded from v_training_dataset!
        trn = pd.read_sql("SELECT ticker FROM v_training_dataset", eng)
        scr = pd.read_sql("SELECT ticker, pe_ratio FROM v_scoring_universe ORDER BY ticker", eng)
        assert "LOSS" not in set(trn["ticker"])
        assert set(scr["ticker"]) == {"AAPL", "LOSS"}
        assert pd.isna(scr[scr["ticker"] == "LOSS"]["pe_ratio"].iloc[0])
        eng.dispose()
