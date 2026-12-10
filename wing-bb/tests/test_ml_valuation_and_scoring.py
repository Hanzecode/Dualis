"""CI/CD tests for Wing B's ML training pipeline (`analytics/valuation.py`),
systematic scorer (`scoring/scorer.py`), and Wing A signal-ingestor contract.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from analytics.valuation import (
    DEFAULT_TRAINING_SQL,
    build_win_explanation,
    describe_folds,
    load_sql_dataset,
    load_training_runs,
    make_date_folds,
    shap_explanation,
    split_train_test,
    train_and_evaluate,
    train_and_score,
)
from common.config import SECTOR_UNIVERSE
from common.db import engine
from common.signal_writer import write_signals
from scoring.scorer import _rank_upside, score_universe

UNIVERSE = {t for ts in SECTOR_UNIVERSE.values() for t in ts}


def _validate_wing_a_contract(data: dict) -> tuple[bool, str]:
    """Exact contract validation mirror of `wing-a/signal_ingestion/ingestor.py`."""
    required = {
        "symbol",
        "signal",
        "confidence",
        "target_qty",
        "limit_price_bps",
        "generated_at",
    }
    missing = required - data.keys()
    if missing:
        return False, f"missing fields: {missing}"
    symbol = str(data["symbol"]).upper()
    signal = float(data["signal"])
    confidence = float(data["confidence"])
    target_qty = int(data["target_qty"])
    limit_bps = int(data["limit_price_bps"])
    generated_at = datetime.fromisoformat(data["generated_at"].replace("Z", "+00:00"))

    if not (-1.0 <= signal <= 1.0):
        return False, f"signal out of range: {signal}"
    if not (0.0 <= confidence <= 1.0):
        return False, f"confidence out of range: {confidence}"
    if target_qty <= 0:
        return False, "target_qty <= 0"
    if limit_bps < 0:
        return False, "limit_price_bps < 0"
    if symbol not in UNIVERSE:
        return False, f"{symbol} not in universe"
    age_s = (datetime.now(timezone.utc) - generated_at).total_seconds()
    if age_s > 300:
        return False, f"stale: {age_s:.1f}s > 300s"
    if abs(signal) <= 0.10 or confidence < 0.50:
        return False, f"below engine thresholds: signal={signal}, conf={confidence}"
    return True, "OK"


class TestWalkForwardSplitsAndModelTraining:

    def test_chronological_split_and_date_grouped_folds_have_zero_leakage(self, seeded_wing_b_db):
        model_df = load_sql_dataset(DEFAULT_TRAINING_SQL)
        dev_df, test_df = split_train_test(model_df, train_ratio=0.80)

        # Strict temporal boundary between Dev and Holdout
        assert dev_df["week_ending"].max() < test_df["week_ending"].min()

        folds = make_date_folds(dev_df, n_splits=5, validation_weeks=12)
        assert len(folds) >= 2
        for train_idx, valid_idx in folds:
            tr_dates = set(dev_df.iloc[train_idx]["week_ending"])
            va_dates = set(dev_df.iloc[valid_idx]["week_ending"])
            # Cross-sectional stock-weeks must NEVER straddle train & validation
            assert tr_dates.isdisjoint(va_dates)
            assert max(tr_dates) < min(va_dates)

        fold_summary = describe_folds(dev_df, folds)
        assert len(fold_summary) == len(folds)

    def test_train_and_evaluate_logs_3nf_run_and_caches_bundle(self, seeded_wing_b_db):
        bundle = seeded_wing_b_db["bundle"]
        assert bundle["best_model_name"] in {"Baseline", "Ridge", "Random Forest", "Gradient Boosting"}
        assert np.isfinite(bundle["test_metrics"]["mae_log"])

        # Subsequent call without force_retrain hits cache with identical run_id
        cached_bundle = train_and_evaluate(force_retrain=False)
        assert cached_bundle["run_id"] == bundle["run_id"]

        why = build_win_explanation(bundle)
        assert why["best_model"] == bundle["best_model_name"]

        # Verify 3NF model_training_runs + child tables were populated
        runs = load_training_runs()
        assert not runs.empty
        run_id = str(bundle["run_id"])
        assert run_id in set(runs["run_id"].astype(str))

        feats = pd.read_sql(
            "SELECT * FROM model_run_features WHERE run_id = :rid ORDER BY feature_order",
            engine,
            params={"rid": run_id},
        )
        details = pd.read_sql(
            "SELECT * FROM model_run_details WHERE run_id = :rid",
            engine,
            params={"rid": run_id},
        )
        assert list(feats["feature_name"]) == bundle["best_features"]
        assert not details.empty

    def test_train_and_score_and_shap_explanation(self, seeded_wing_b_db):
        scored, pipeline = train_and_score(force_retrain=False)
        assert len(scored) == 8
        assert {"ticker", "fair_pe", "pe_ratio", "upside"}.issubset(scored.columns)

        # PFE has negative recent TTM EPS in fixture -> fair_pe computed, upside is NaN
        pfe_row = scored[scored["ticker"] == "PFE"].iloc[0]
        assert np.isfinite(pfe_row["fair_pe"])
        assert pd.isna(pfe_row["upside"])

        shap_df = shap_explanation(pipeline, scored, "AAPL")
        assert set(shap_df["feature"]) == set(seeded_wing_b_db["bundle"]["best_features"])
        assert shap_df["shap_value"].notna().all()


class TestSystematicScorerAndWingAContract:

    def test_rank_upside_edge_cases(self):
        single = _rank_upside(pd.Series([0.25]))
        assert list(single) == [0.0]

        ranked = _rank_upside(pd.Series([-0.20, 0.05, 0.40]))
        assert ranked.iloc[0] == pytest.approx(-1.0)
        assert ranked.iloc[1] == pytest.approx(0.0)
        assert ranked.iloc[2] == pytest.approx(1.0)

    def test_score_universe_excludes_negative_eps_and_emits_valid_contract_files(self, seeded_wing_b_db):
        signals = score_universe()
        assert len(signals) > 0

        emitted_symbols = {s["symbol"] for s in signals}
        assert "PFE" not in emitted_symbols  # Negative EPS must never become an order

        paths = write_signals(signals, source="model")
        assert len(paths) == len(signals)

        for p in paths:
            file_path = Path(p)
            assert file_path.exists()
            payload = json.loads(file_path.read_text(encoding="utf-8"))
            ok, reason = _validate_wing_a_contract(payload)
            assert ok, f"Emitted signal {file_path.name} failed Wing A contract: {reason}"

    def test_s3_signal_writer_and_dashboard_inspector(self, monkeypatch):
        """When SIGNALS_BUCKET is configured, write_signals uploads to S3 and ML monitor reads from S3."""
        import io
        from common.signal_writer import build_signal_dict
        from dashboard.ml_monitor import inspect_recent_signal_files

        s3_store: dict[str, tuple[bytes, datetime]] = {}

        class FakeS3Client:
            def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str):
                assert Bucket == "dualis-signals-prod"
                assert ContentType == "application/json"
                s3_store[Key] = (Body, datetime.now(timezone.utc))

            def list_objects_v2(self, *, Bucket: str, Prefix: str, **kwargs):
                assert Bucket == "dualis-signals-prod"
                contents = [
                    {"Key": k, "LastModified": ts}
                    for k, (_b, ts) in s3_store.items()
                    if k.startswith(Prefix)
                ]
                return {"IsTruncated": False, "Contents": contents}

            def get_object(self, *, Bucket: str, Key: str):
                assert Bucket == "dualis-signals-prod"
                return {"Body": io.BytesIO(s3_store[Key][0])}

        monkeypatch.setenv("SIGNALS_BUCKET", "dualis-signals-prod")
        fake_s3 = FakeS3Client()

        sig = build_signal_dict("AAPL", signal=0.82, confidence=0.91, target_qty=350)
        uris = write_signals([sig], source="model", s3_client=fake_s3)
        assert len(uris) == 1
        assert uris[0].startswith("s3://dualis-signals-prod/signals/model/AAPL_")

        df = inspect_recent_signal_files(limit=10, s3_client=fake_s3)
        assert len(df) == 1
        assert df.iloc[0]["symbol"] == "AAPL"
        assert df.iloc[0]["wing_a_status"] == "FRESH (≤300s)"
