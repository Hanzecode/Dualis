"""Shared data-access, diagnostics, and UI helpers for Wing B's ML Monitoring Studio.

Centralizes 3NF SQL queries, model-bundle caching, walk-forward fold expansion,
feature drift / completeness diagnostics, systematic signal gate previews, and
sidebar controls across all Streamlit pages.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import streamlit as st
from sqlalchemy import text

from analytics.valuation import (
    DEFAULT_SCORING_SQL,
    DEFAULT_TRAINING_SQL,
    FEATURE_SET_DESCRIPTIONS,
    FEATURE_SETS,
    FEATURES,
    _record_training_run,
    build_win_explanation,
    load_sql_dataset,
    load_training_runs,
    train_and_evaluate,
    train_and_score,
)
from common.config import MODEL_CACHE_DIR
from common.db import engine, init_tables
from common.signal_writer import LOCAL_SIGNAL_DIR
from scoring.scorer import BASE_QTY, MIN_CONFIDENCE, MIN_SIGNAL_ABS, _rank_upside, run as run_scorer

WING_A_STALENESS_LIMIT_S = 300


@st.cache_resource(show_spinner="Loading / training ML valuation bundle...")
def get_cached_bundle_and_scores() -> tuple[dict[str, Any], pd.DataFrame, Any]:
    """Load or train the active valuation bundle and score the latest universe."""
    init_tables()
    bundle = train_and_evaluate(force_retrain=False)
    scored, pipeline = train_and_score(force_retrain=False)

    # Ensure the active bundle is recorded in 3NF model_training_runs.
    runs = load_training_runs()
    if runs.empty or str(bundle.get("run_id")) not in set(runs["run_id"].astype(str)):
        _record_training_run(bundle)
    return bundle, scored, pipeline


def has_training_data() -> bool:
    """Return True if ETL price and training rows exist in the database."""
    init_tables()
    try:
        with engine.connect() as conn:
            n_prices = conn.execute(text("SELECT COUNT(*) FROM sector_prices")).scalar_one()
            if not n_prices:
                return False
            n_train = conn.execute(text("SELECT COUNT(*) FROM v_training_dataset")).scalar_one()
            return bool(n_train and n_train > 0)
    except Exception:
        return False


def render_empty_data_guard() -> None:
    """Stop page rendering with an actionable instruction if ETL has not run yet."""
    if not has_training_data():
        st.warning(
            "No point-in-time training data found in the Wing B database. "
            "Run the ETL pipeline first:\n\n"
            "```bash\ncd wing-bb\npython run_etl.py\n```"
        )
        st.stop()


def render_sidebar_controls(bundle: dict[str, Any] | None = None) -> None:
    """Render consistent ML pipeline status and interactive controls in the sidebar."""
    with st.sidebar:
        st.markdown("### ML Pipeline Controls")
        if bundle is not None:
            trained_at = bundle.get("trained_at")
            ts_str = (
                pd.Timestamp(trained_at).strftime("%Y-%m-%d %H:%M UTC")
                if trained_at is not None
                else "unknown"
            )
            st.caption(
                f"**Active Run:** `{bundle.get('run_id', '—')}`  \n"
                f"**Champion:** `{bundle.get('best_model_name', '—')}`  \n"
                f"**Feature Set:** `{bundle.get('best_experiment', '—')}`  \n"
                f"**Trained:** {ts_str}"
            )

        col_retrain, col_score = st.columns(2)
        with col_retrain:
            retrain_clicked = st.button(
                "Retrain ML",
                width="stretch",
                help="Force a fresh walk-forward CV + GridSearchCV training run and log it to SQLite.",
            )
        with col_score:
            score_clicked = st.button(
                "Emit Signals",
                width="stretch",
                help="Score latest universe and write fresh systematic JSON signals for Wing A.",
            )

        if retrain_clicked:
            with st.spinner("Running full walk-forward CV & tuning..."):
                train_and_evaluate(force_retrain=True)
                st.cache_resource.clear()
                st.cache_data.clear()
            st.success("Retrained & logged new run!")
            st.rerun()

        if score_clicked:
            with st.spinner("Scoring universe & writing signals..."):
                run_scorer()
                st.cache_data.clear()
            st.success("Fresh ML signals emitted!")
            st.rerun()


@st.cache_data(ttl=15)
def get_pipeline_health() -> dict[str, Any]:
    """Query 3NF source tables, serving views, cache file, and signal folder freshness."""
    init_tables()
    queries = {
        "prices_rows": "SELECT COUNT(*) FROM sector_prices",
        "prices_max_date": "SELECT MAX(trade_date) FROM sector_prices",
        "weekly_rows": "SELECT COUNT(*) FROM weekly_market",
        "weekly_max_date": "SELECT MAX(week_ending) FROM weekly_market",
        "sec_rows": "SELECT COUNT(*) FROM sec_fundamentals",
        "sec_max_date": "SELECT MAX(period_end) FROM sec_fundamentals",
        "macro_rows": "SELECT COUNT(*) FROM macro_indicators",
        "macro_max_date": "SELECT MAX(obs_date) FROM macro_indicators",
        "pit_panel_rows": "SELECT COUNT(*) FROM v_weekly_pit_panel",
        "training_rows": "SELECT COUNT(*) FROM v_training_dataset",
        "scoring_rows": "SELECT COUNT(*) FROM v_scoring_universe",
        "run_count": "SELECT COUNT(*) FROM model_training_runs",
    }
    stats: dict[str, Any] = {}
    with engine.connect() as conn:
        for key, sql in queries.items():
            try:
                stats[key] = conn.execute(text(sql)).scalar_one()
            except Exception:
                stats[key] = None

    bundle_path = Path(MODEL_CACHE_DIR) / "valuation_bundle.joblib"
    stats["bundle_exists"] = bundle_path.exists()
    stats["bundle_size_kb"] = (
        round(bundle_path.stat().st_size / 1024.0, 1) if bundle_path.exists() else 0.0
    )

    sig_files = inspect_recent_signal_files(limit=50)
    stats["signal_files_checked"] = len(sig_files)
    if not sig_files.empty:
        min_age = float(sig_files["age_s"].min())
        stats["latest_signal_age_s"] = round(min_age, 1)
        stats["signals_fresh"] = min_age <= WING_A_STALENESS_LIMIT_S
        stats["fresh_signal_count"] = int((sig_files["age_s"] <= WING_A_STALENESS_LIMIT_S).sum())
    else:
        stats["latest_signal_age_s"] = None
        stats["signals_fresh"] = False
        stats["fresh_signal_count"] = 0

    return stats


def build_timeline_segments(bundle: dict[str, Any]) -> pd.DataFrame:
    """Build chronological train / validation / holdout segments for Gantt visualization."""
    fold_windows: pd.DataFrame = bundle["fold_windows"]
    split = bundle["split_summary"]
    segments: list[dict[str, Any]] = []

    for _, row in fold_windows.iterrows():
        segments.append(
            {
                "stage": row["fold"],
                "segment": "Train (expanding)",
                "start_date": pd.to_datetime(row["train_start"]),
                "end_date": pd.to_datetime(row["train_end"]),
                "rows": int(row["train_rows"]),
            }
        )
        segments.append(
            {
                "stage": row["fold"],
                "segment": "Validation (walk-forward)",
                "start_date": pd.to_datetime(row["valid_start"]),
                "end_date": pd.to_datetime(row["valid_end"]),
                "rows": int(row["valid_rows"]),
            }
        )

    segments.append(
        {
            "stage": "Holdout Test",
            "segment": "Dev Fit (80%)",
            "start_date": pd.to_datetime(split["date_min"]),
            "end_date": pd.to_datetime(split["test_start_date"]),
            "rows": int(split["dev_rows"]),
        }
    )
    segments.append(
        {
            "stage": "Holdout Test",
            "segment": "Out-of-Sample Test (20%)",
            "start_date": pd.to_datetime(split["test_start_date"]),
            "end_date": pd.to_datetime(split["date_max"]),
            "rows": int(split["test_rows"]),
        }
    )
    return pd.DataFrame(segments)


@st.cache_data(ttl=60)
def get_dataset_funnel_by_ticker() -> pd.DataFrame:
    """Compare v_weekly_pit_panel vs v_training_dataset rows per ticker."""
    sql = """
    WITH pit AS (
        SELECT
            ticker,
            MAX(sector) AS sector,
            COUNT(*) AS pit_weeks,
            SUM(CASE WHEN ttm_eps IS NULL THEN 1 ELSE 0 END) AS missing_eps_weeks,
            SUM(CASE WHEN ttm_eps IS NOT NULL AND ttm_eps <= 0 THEN 1 ELSE 0 END) AS non_positive_eps_weeks,
            MIN(week_ending) AS first_week,
            MAX(week_ending) AS last_week
        FROM v_weekly_pit_panel
        GROUP BY ticker
    ),
    trn AS (
        SELECT
            ticker,
            COUNT(*) AS train_weeks,
            AVG(pe_ratio) AS mean_pe,
            AVG(log_pe) AS mean_log_pe
        FROM v_training_dataset
        GROUP BY ticker
    )
    SELECT
        pit.ticker,
        pit.sector,
        pit.pit_weeks,
        COALESCE(trn.train_weeks, 0) AS train_weeks,
        pit.pit_weeks - COALESCE(trn.train_weeks, 0) AS filtered_weeks,
        COALESCE(trn.train_weeks, 0) * 100.0 / NULLIF(pit.pit_weeks, 0) AS retention_pct,
        pit.missing_eps_weeks,
        pit.non_positive_eps_weeks,
        trn.mean_pe,
        trn.mean_log_pe,
        pit.first_week,
        pit.last_week
    FROM pit
    LEFT JOIN trn ON trn.ticker = pit.ticker
    ORDER BY retention_pct ASC, pit.ticker ASC
    """
    df = pd.read_sql(text(sql), engine)
    for col, digits in (("retention_pct", 1), ("mean_pe", 2), ("mean_log_pe", 3)):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").round(digits)
    return df


@st.cache_data(ttl=60)
def load_training_and_scoring_panels() -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load the full SQL training dataset and latest scoring universe."""
    train_df = load_sql_dataset(DEFAULT_TRAINING_SQL)
    score_df = load_sql_dataset(DEFAULT_SCORING_SQL)
    return train_df, score_df


def compute_feature_health_and_drift(
    train_df: pd.DataFrame,
    score_df: pd.DataFrame,
    test_start_date: str,
) -> pd.DataFrame:
    """Compute missingness % and dev-vs-holdout distribution shift across candidate features."""
    candidate_cols = [
        "momentum_1m",
        "momentum_3m",
        "momentum_6m",
        "momentum_12m",
        "volatility_20d",
        "volatility_60d",
        "max_drawdown_60d",
        "log_avg_dollar_volume_20d",
        "volume_ratio_20d",
        "atr_pct_14d",
        "beta_252d",
        "relative_momentum_6m",
        "dgs10",
        "cpi_yoy",
        "unrate",
        "vix",
        "rev_growth",
        "margin",
    ]
    available = [c for c in candidate_cols if c in train_df.columns]
    cutoff = pd.to_datetime(test_start_date, format="mixed")
    dev_df = train_df[train_df["week_ending"] < cutoff]
    test_df = train_df[train_df["week_ending"] >= cutoff]

    rows: list[dict[str, Any]] = []
    for col in available:
        dev_s = pd.to_numeric(dev_df[col], errors="coerce")
        test_s = pd.to_numeric(test_df[col], errors="coerce")
        score_s = (
            pd.to_numeric(score_df[col], errors="coerce")
            if col in score_df.columns
            else pd.Series(dtype=float)
        )

        dev_mean = float(dev_s.mean()) if dev_s.notna().any() else np.nan
        dev_std = float(dev_s.std()) if dev_s.notna().any() else np.nan
        test_mean = float(test_s.mean()) if test_s.notna().any() else np.nan
        std_shift = (
            abs(test_mean - dev_mean) / dev_std
            if np.isfinite(dev_std) and dev_std > 1e-9 and np.isfinite(test_mean)
            else 0.0
        )

        rows.append(
            {
                "feature": col,
                "in_active_grid": col in FEATURES,
                "dev_missing_pct": round(float(dev_s.isna().mean() * 100.0), 2),
                "test_missing_pct": round(float(test_s.isna().mean() * 100.0), 2),
                "live_missing_pct": round(
                    float(score_s.isna().mean() * 100.0) if len(score_s) else 100.0, 2
                ),
                "dev_mean": dev_mean,
                "dev_std": dev_std,
                "test_mean": test_mean,
                "drift_z": round(float(std_shift), 2),
                "drift_flag": (
                    "HIGH" if std_shift >= 1.0 else ("MODERATE" if std_shift >= 0.5 else "LOW")
                ),
            }
        )
    return pd.DataFrame(rows)


@st.cache_data(ttl=60)
def get_macro_history() -> pd.DataFrame:
    """Load macro series joined properly with macro_series (3NF-compliant)."""
    sql = """
    SELECT
        mi.obs_date,
        mi.available_date,
        mi.series_id,
        ms.series_name,
        mi.value
    FROM macro_indicators mi
    JOIN macro_series ms ON ms.series_id = mi.series_id
    WHERE mi.value IS NOT NULL
    ORDER BY mi.series_id, mi.obs_date
    """
    df = pd.read_sql(text(sql), engine)
    if not df.empty:
        df["obs_date"] = pd.to_datetime(df["obs_date"], format="mixed", errors="coerce")
    return df


def expand_fold_maes(cv_results: pd.DataFrame, fold_windows: pd.DataFrame) -> pd.DataFrame:
    """Unroll per-fold validation MAE lists into a tidy DataFrame for plotting."""
    rows: list[dict[str, Any]] = []
    fold_meta = fold_windows.set_index("fold").to_dict(orient="index")
    for _, row in cv_results.iterrows():
        fold_maes = row.get("fold_maes")
        if not isinstance(fold_maes, (list, tuple, np.ndarray)):
            continue
        for idx, mae in enumerate(fold_maes, start=1):
            fold_label = f"Fold {idx}"
            meta = fold_meta.get(fold_label, {})
            rows.append(
                {
                    "experiment": row["experiment"],
                    "model": row["model"],
                    "label": f"{row['model']} ({row['experiment']})",
                    "fold": fold_label,
                    "fold_num": idx,
                    "valid_window": f"{meta.get('valid_start', '')} → {meta.get('valid_end', '')}",
                    "fold_mae": float(mae),
                }
            )
    return pd.DataFrame(rows)


def enrich_holdout_predictions(test_comparison_df: pd.DataFrame) -> pd.DataFrame:
    """Add log-space predictions, residuals, and percentage errors for holdout analysis."""
    df = test_comparison_df.copy()
    df["week_ending"] = pd.to_datetime(df["week_ending"], format="mixed", errors="coerce")
    df["log_pe"] = np.log(pd.to_numeric(df["pe_ratio"], errors="coerce"))
    df["predicted_log_pe"] = np.log(pd.to_numeric(df["predicted_pe"], errors="coerce"))
    df["log_error"] = df["log_pe"] - df["predicted_log_pe"]
    df["abs_log_error"] = df["log_error"].abs()
    df["pct_error"] = df["predicted_pe"] / df["pe_ratio"] - 1.0
    return df


def build_signal_monitor_table(scored_df: pd.DataFrame) -> pd.DataFrame:
    """Replicate scoring/scorer.py ranking and gate status across every universe ticker."""
    df = scored_df.copy()
    upside = pd.to_numeric(df["upside"], errors="coerce")
    valid_mask = (
        df["ticker"].notna()
        & df["ticker"].astype(str).str.strip().ne("")
        & upside.notna()
        & np.isfinite(upside)
    )

    df["signal"] = np.nan
    df["confidence"] = np.nan
    df["target_qty"] = 0
    df["gate_status"] = "EXCLUDED: No positive TTM EPS"

    if valid_mask.any():
        ranked = _rank_upside(upside.loc[valid_mask].astype(float))
        conf = 0.30 + 0.65 * ranked.abs()
        qty = (ranked.abs() * BASE_QTY).round().clip(lower=1).astype(int)

        df.loc[valid_mask, "signal"] = ranked
        df.loc[valid_mask, "confidence"] = conf
        df.loc[valid_mask, "target_qty"] = qty

        for idx in df.index[valid_mask]:
            sig_val = float(df.loc[idx, "signal"])
            conf_val = float(df.loc[idx, "confidence"])
            if abs(sig_val) <= MIN_SIGNAL_ABS or conf_val < MIN_CONFIDENCE:
                df.loc[idx, "gate_status"] = "FILTERED: Below strength/confidence gate"
            elif sig_val > 0:
                df.loc[idx, "gate_status"] = "ACTIONABLE LONG"
            else:
                df.loc[idx, "gate_status"] = "ACTIONABLE SHORT"

    cols = [
        c
        for c in [
            "ticker",
            "sector",
            "week_ending",
            "pe_ratio",
            "fair_pe",
            "upside",
            "signal",
            "confidence",
            "target_qty",
            "gate_status",
        ]
        if c in df.columns
    ]
    return df[cols].sort_values("signal", ascending=False, na_position="last").reset_index(drop=True)


def _parse_signal_payload_row(name: str, raw_text: str, now: datetime) -> dict[str, Any]:
    payload = json.loads(raw_text)
    gen_str = str(payload.get("generated_at", ""))
    gen_dt = datetime.fromisoformat(gen_str.replace("Z", "+00:00"))
    age_s = max(0.0, (now - gen_dt).total_seconds())
    return {
        "file": name,
        "symbol": payload.get("symbol"),
        "signal": payload.get("signal"),
        "confidence": payload.get("confidence"),
        "target_qty": payload.get("target_qty"),
        "generated_at": gen_str,
        "age_s": round(age_s, 1),
        "wing_a_status": (
            "FRESH (≤300s)" if age_s <= WING_A_STALENESS_LIMIT_S else "STALE (>300s)"
        ),
    }


def inspect_recent_signal_files(limit: int = 25, *, s3_client: Any = None) -> pd.DataFrame:
    """Inspect recent JSON signals emitted by the ML scorer (from S3 or local disk)."""
    import os
    from common.signal_writer import _get_s3_client

    now = datetime.now(timezone.utc)
    bucket = os.getenv("SIGNALS_BUCKET", "").strip()
    prefix_root = os.getenv("SIGNALS_PREFIX", "signals").strip("/") or "signals"

    if bucket:
        client = s3_client if s3_client is not None else _get_s3_client()
        s3_prefix = f"{prefix_root}/model/"
        objects: list[dict[str, Any]] = []
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": s3_prefix}
            if token:
                kwargs["ContinuationToken"] = token
            resp = client.list_objects_v2(**kwargs)
            for obj in resp.get("Contents", []) or []:
                if str(obj.get("Key", "")).endswith(".json"):
                    objects.append(obj)
            if not resp.get("IsTruncated"):
                break
            token = resp.get("NextContinuationToken")

        objects.sort(key=lambda o: o["LastModified"], reverse=True)
        rows: list[dict[str, Any]] = []
        for obj in objects[:limit]:
            key = obj["Key"]
            body = client.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8")
            rows.append(_parse_signal_payload_row(Path(key).name, body, now))
        return pd.DataFrame(rows)

    local_root = os.getenv("LOCAL_SIGNAL_DIR", LOCAL_SIGNAL_DIR)
    model_dir = Path(local_root) / prefix_root / "model"
    if not model_dir.exists():
        return pd.DataFrame()

    files = sorted(model_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    rows = []
    for path in files:
        try:
            rows.append(_parse_signal_payload_row(path.name, path.read_text(encoding="utf-8"), now))
        except Exception:
            continue
    return pd.DataFrame(rows)


def get_run_child_records(run_id: str) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Fetch normalized 3NF child tables for a historical training run."""
    features_df = pd.read_sql(
        text(
            "SELECT feature_order, feature_name FROM model_run_features "
            "WHERE run_id = :run_id ORDER BY feature_order ASC"
        ),
        engine,
        params={"run_id": run_id},
    )
    params_df = pd.read_sql(
        text(
            "SELECT parameter_name, parameter_value, value_type FROM model_run_parameters "
            "WHERE run_id = :run_id ORDER BY parameter_name ASC"
        ),
        engine,
        params={"run_id": run_id},
    )
    details_df = pd.read_sql(
        text(
            "SELECT detail_key, detail_value, value_type FROM model_run_details "
            "WHERE run_id = :run_id ORDER BY detail_key ASC"
        ),
        engine,
        params={"run_id": run_id},
    )
    return features_df, params_df, details_df


__all__ = [
    "DEFAULT_SCORING_SQL",
    "DEFAULT_TRAINING_SQL",
    "FEATURE_SET_DESCRIPTIONS",
    "FEATURE_SETS",
    "FEATURES",
    "WING_A_STALENESS_LIMIT_S",
    "build_signal_monitor_table",
    "build_timeline_segments",
    "build_win_explanation",
    "compute_feature_health_and_drift",
    "enrich_holdout_predictions",
    "expand_fold_maes",
    "get_cached_bundle_and_scores",
    "get_dataset_funnel_by_ticker",
    "get_macro_history",
    "get_pipeline_health",
    "get_run_child_records",
    "has_training_data",
    "inspect_recent_signal_files",
    "load_training_and_scoring_panels",
    "load_training_runs",
    "render_empty_data_guard",
    "render_sidebar_controls",
]
