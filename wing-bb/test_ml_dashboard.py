"""Tests for Wing B's ML Monitoring Studio, removal of human signals,
PostgreSQL/SQLite DDL support, and headless Streamlit AppTest rendering
across all 6 dashboard entrypoints.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from sqlalchemy import inspect
from streamlit.testing.v1 import AppTest

from common.db import BASE_TABLE_DDL, engine, init_tables
from dashboard import ml_monitor


def test_human_signal_artifacts_removed():
    root = Path(__file__).resolve().parent
    assert not (root / "common" / "signal_bridge.py").exists()
    assert not (root / "wing_a_consumer_example.py").exists()
    assert not (root / "dashboard" / "pages" / "5_signal_publisher.py").exists()

    init_tables()
    tables = set(inspect(engine).get_table_names())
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


def test_sqlite_container_schema_and_views_execute_cleanly(tmp_path):
    ddl_joined = "\n".join(BASE_TABLE_DDL)
    assert "sector_id INTEGER PRIMARY KEY" in ddl_joined
    assert "analyst_signals" not in ddl_joined

    root = Path(__file__).resolve().parent
    schema_sql = (root / "db" / "schema.sql").read_text(encoding="utf-8")
    views_sql = (root / "common" / "views.sql").read_text(encoding="utf-8")
    assert "analyst_signals" not in schema_sql or "DROP TABLE IF EXISTS analyst_signals" in schema_sql
    assert (root / "docker" / "db.Dockerfile").exists()
    assert (root / "docker" / "sqlite-entrypoint.sh").exists()

    # Prove the exact SQL scripts executed by wing-b-db's sqlite-entrypoint.sh
    # initialize all 11 3NF tables and 5 views cleanly in a fresh SQLite DB.
    test_db = tmp_path / "container_init_test.db"
    conn = sqlite3.connect(str(test_db))
    try:
        conn.executescript(schema_sql)
        conn.executescript(views_sql)
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        views = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='view'")
        }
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
        assert "analyst_signals" not in tables
        assert {
            "v_macro_factors",
            "v_weekly_pit_panel",
            "v_training_dataset",
            "v_scoring_universe",
            "sector_fundamentals",
        }.issubset(views)
    finally:
        conn.close()


def test_ml_monitor_diagnostics_helpers():
    health = ml_monitor.get_pipeline_health()
    assert health["training_rows"] > 0
    assert health["scoring_rows"] > 0

    bundle, scored, _pipeline = ml_monitor.get_cached_bundle_and_scores()
    segments = ml_monitor.build_timeline_segments(bundle)
    assert not segments.empty
    assert "Holdout Test" in set(segments["stage"])

    funnel = ml_monitor.get_dataset_funnel_by_ticker()
    assert not funnel.empty
    assert {"pit_weeks", "train_weeks", "retention_pct"}.issubset(funnel.columns)

    train_df, score_df = ml_monitor.load_training_and_scoring_panels()
    drift = ml_monitor.compute_feature_health_and_drift(
        train_df, score_df, bundle["split_summary"]["test_start_date"]
    )
    assert not drift.empty
    assert {"feature", "drift_z", "drift_flag"}.issubset(drift.columns)

    fold_df = ml_monitor.expand_fold_maes(bundle["cv_results"], bundle["fold_windows"])
    assert not fold_df.empty

    holdout_df = ml_monitor.enrich_holdout_predictions(bundle["test_comparison_df"])
    assert {"log_pe", "predicted_log_pe", "abs_log_error"}.issubset(holdout_df.columns)

    sig_tbl = ml_monitor.build_signal_monitor_table(scored)
    assert len(sig_tbl) == len(scored)
    assert "gate_status" in sig_tbl.columns


def test_all_streamlit_ml_dashboard_pages_render_without_exception():
    dash_dir = Path(__file__).resolve().parent / "dashboard"
    entrypoints = [
        dash_dir / "app.py",
        dash_dir / "pages" / "1_training_data_and_features.py",
        dash_dir / "pages" / "2_model_selection_and_tuning.py",
        dash_dir / "pages" / "3_holdout_diagnostics.py",
        dash_dir / "pages" / "4_explainability_and_signals.py",
        dash_dir / "pages" / "5_run_history_and_sql_lab.py",
    ]
    for page_path in entrypoints:
        assert page_path.exists(), f"Missing page: {page_path}"
        at = AppTest.from_file(str(page_path), default_timeout=30)
        at.run()
        assert not at.exception, f"Page {page_path.name} raised exception: {at.exception}"
