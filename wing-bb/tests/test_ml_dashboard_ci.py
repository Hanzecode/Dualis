"""CI/CD tests for Wing B's ML Monitoring Studio (`dashboard/ml_monitor.py` + Streamlit pages).

Runs completely against the hermetic CI SQLite fixture database (`seeded_wing_b_db`).
"""

from __future__ import annotations

from pathlib import Path

from streamlit.testing.v1 import AppTest

from dashboard import ml_monitor
from scoring.scorer import run as run_scorer

WING_B_ROOT = Path(__file__).resolve().parents[1]


class TestMLMonitorDiagnosticsAndPages:

    def test_ml_monitor_helpers_against_ci_database(self, seeded_wing_b_db):
        run_scorer()  # Emit fresh signals into temporary LOCAL_SIGNAL_DIR

        health = ml_monitor.get_pipeline_health()
        assert health["training_rows"] > 0
        assert health["scoring_rows"] == 8
        assert health["run_count"] >= 1
        assert health["signals_fresh"] is True

        bundle, scored, _pipeline = ml_monitor.get_cached_bundle_and_scores()
        segments = ml_monitor.build_timeline_segments(bundle)
        assert "Holdout Test" in set(segments["stage"])

        funnel = ml_monitor.get_dataset_funnel_by_ticker()
        assert len(funnel) == 8
        # PFE had 2 negative-EPS quarters -> non_positive_eps_weeks > 0
        pfe_funnel = funnel[funnel["ticker"] == "PFE"].iloc[0]
        assert pfe_funnel["non_positive_eps_weeks"] > 0

        train_df, score_df = ml_monitor.load_training_and_scoring_panels()
        drift = ml_monitor.compute_feature_health_and_drift(
            train_df, score_df, bundle["split_summary"]["test_start_date"]
        )
        assert {"feature", "drift_z", "drift_flag"}.issubset(drift.columns)

        macro_df = ml_monitor.get_macro_history()
        assert set(macro_df["series_id"]) == {"DGS10", "CPIAUCSL", "UNRATE", "VIXCLS"}

        fold_df = ml_monitor.expand_fold_maes(bundle["cv_results"], bundle["fold_windows"])
        assert not fold_df.empty

        holdout_df = ml_monitor.enrich_holdout_predictions(bundle["test_comparison_df"])
        assert {"log_pe", "predicted_log_pe", "abs_log_error"}.issubset(holdout_df.columns)

        sig_tbl = ml_monitor.build_signal_monitor_table(scored)
        assert len(sig_tbl) == 8
        assert (sig_tbl.loc[sig_tbl["ticker"] == "PFE", "gate_status"] == "EXCLUDED: No positive TTM EPS").all()

        feats_df, _params_df, details_df = ml_monitor.get_run_child_records(str(bundle["run_id"]))
        assert not feats_df.empty
        assert not details_df.empty

    def test_all_streamlit_ml_pages_render_headlessly_in_ci(self, seeded_wing_b_db):
        dash_dir = WING_B_ROOT / "dashboard"
        entrypoints = [
            dash_dir / "app.py",
            dash_dir / "pages" / "1_training_data_and_features.py",
            dash_dir / "pages" / "2_model_selection_and_tuning.py",
            dash_dir / "pages" / "3_holdout_diagnostics.py",
            dash_dir / "pages" / "4_explainability_and_signals.py",
            dash_dir / "pages" / "5_run_history_and_sql_lab.py",
        ]
        for page_path in entrypoints:
            assert page_path.exists(), f"Missing dashboard page: {page_path}"
            at = AppTest.from_file(str(page_path), default_timeout=30)
            at.run()
            assert not at.exception, f"Page {page_path.name} raised exception: {at.exception}"
