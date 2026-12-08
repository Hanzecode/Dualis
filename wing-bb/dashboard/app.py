"""
app.py — Wing B ML Training & Diagnostics Studio (Home).

Provides an executive overview of the systematic ML valuation pipeline:
  - Active champion model, walk-forward CV gain, and out-of-sample holdout metrics
  - Quantitative "Why This Model Won" decision receipt & stage compute breakdown
  - Chronological walk-forward fold & holdout split timeline (zero-lookahead audit)
  - 3NF database source freshness & systematic signal output health

Run from repo root or wing-bb/:
    streamlit run wing-bb/dashboard/app.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import altair as alt
import pandas as pd
import streamlit as st

from ml_monitor import (
    FEATURE_SET_DESCRIPTIONS,
    WING_A_STALENESS_LIMIT_S,
    build_timeline_segments,
    build_win_explanation,
    get_cached_bundle_and_scores,
    get_pipeline_health,
    render_empty_data_guard,
    render_sidebar_controls,
)

st.set_page_config(
    page_title="Wing B — ML Training Studio",
    layout="wide",
)

st.title("Wing B — ML Training & Monitoring Studio")
st.caption(
    "Systematic point-in-time valuation pipeline: 3NF SQL feature store → "
    "date-grouped walk-forward CV → hyperparameter tuning → out-of-sample holdout & SHAP."
)

render_empty_data_guard()
bundle, scored, _pipeline = get_cached_bundle_and_scores()
render_sidebar_controls(bundle)

health = get_pipeline_health()
why = build_win_explanation(bundle)
split = bundle["split_summary"]
tm = bundle["test_metrics"]

# ── Row 1: Executive KPI Banner ──────────────────────────────────────────────
k1, k2, k3, k4, k5 = st.columns(5)
with k1:
    st.metric(
        "Champion Architecture",
        bundle["best_model_name"],
        delta=bundle["best_experiment"],
        delta_color="off",
    )
with k2:
    st.metric(
        "Tuned CV Log-MAE",
        f"{bundle['best_cv_mae']:.4f}",
        delta=f"{why['gain_vs_baseline_pct']:+.1f}% vs Baseline",
    )
with k3:
    st.metric(
        "Holdout Test Log-MAE",
        f"{tm['mae_log']:.4f}",
        delta=f"Log RMSE {tm['rmse_log']:.3f} | R² {tm['r2_log']:+.2f}",
        delta_color="off",
    )
with k4:
    st.metric(
        "Training Panel",
        f"{split['total_rows']:,} rows",
        delta=f"{split['total_weeks']} wks · {split['n_tickers']} stocks",
        delta_color="off",
    )
with k5:
    age_s = health.get("latest_signal_age_s")
    if age_s is None:
        sig_val, sig_delta = "No files", "Click 'Emit Signals'"
    elif health["signals_fresh"]:
        sig_val = f"{health['fresh_signal_count']} fresh"
        sig_delta = f"Latest {age_s:.0f}s ago (≤{WING_A_STALENESS_LIMIT_S}s)"
    else:
        sig_val = "Stale"
        sig_delta = f"Latest {age_s:.0f}s ago (>{WING_A_STALENESS_LIMIT_S}s)"
    st.metric("Signal Stream (→ Wing A)", sig_val, delta=sig_delta, delta_color="off")

st.divider()

# ── Row 2: Decision Receipt & Compute Breakdown ──────────────────────────────
col_why, col_time = st.columns([1.35, 1.0])

with col_why:
    st.subheader("Why This Model Won")
    exp_desc = FEATURE_SET_DESCRIPTIONS.get(bundle["best_experiment"], "")
    clean_params = {
        k.replace("model__", ""): v for k, v in bundle.get("best_params", {}).items()
    }
    params_text = (
        ", ".join(f"`{k}={v}`" for k, v in sorted(clean_params.items()))
        if clean_params
        else "`default parameters`"
    )

    st.markdown(
        f"- **Selected Pipeline:** `{bundle['best_model_name']}` on `{bundle['best_experiment']}` "
        f"(*{exp_desc}*)\n"
        f"- **Edge over Median Baseline:** reduced walk-forward CV Log-MAE from "
        f"`{why['baseline_mae']:.4f}` to `{why['pre_tune_cv_mae']:.4f}` "
        f"(**{why['gain_vs_baseline_pct']:.1f}% error reduction**)\n"
        f"- **Margin over Runner-Up (`{why['runner_up_model']}`):** "
        f"`{why['margin_vs_runner_up']:+.4f}` Log-MAE (`{why['runner_up_mae']:.4f}` vs `{why['pre_tune_cv_mae']:.4f}`)\n"
        f"- **Feature Ablation Gain (`A_baseline` → `{bundle['best_experiment']}`):** "
        f"**{why['ablation_gain_pct']:+.2f}%** CV improvement for `{bundle['best_model_name']}`\n"
        f"- **GridSearchCV Hyperparameters:** {params_text} "
        f"(tuning Δ = `{why['tune_gain']:+.4f}` Log-MAE)\n"
        f"- **Top Holdout Driver:** `{why['top_feature']}` "
        f"(permutation ΔMAE = `{why['top_importance']:.4f}`)"
    )

with col_time:
    st.subheader("Training Stage Timings & Artifact")
    cv_t = float(bundle.get("cv_time_s", 0.0))
    tune_t = float(bundle.get("tune_time_s", 0.0))
    total_t = float(bundle.get("total_time_s", 0.0))
    eval_t = max(0.0, total_t - cv_t - tune_t)

    timing_df = pd.DataFrame(
        [
            {"stage": "1. Walk-Forward CV Grid (20 pipelines)", "seconds": round(cv_t, 2)},
            {"stage": "2. GridSearchCV Hyperparameter Tuning", "seconds": round(tune_t, 2)},
            {"stage": "3. Holdout Eval & Permutation Importance", "seconds": round(eval_t, 2)},
        ]
    )
    timing_chart = (
        alt.Chart(timing_df)
        .mark_bar(cornerRadiusEnd=4)
        .encode(
            x=alt.X("seconds:Q", title="Wall-clock time (seconds)"),
            y=alt.Y("stage:N", sort=None, title=None),
            color=alt.Color("stage:N", legend=None, scale=alt.Scale(scheme="tealblues")),
            tooltip=["stage:N", alt.Tooltip("seconds:Q", format=".2f")],
        )
        .properties(height=150)
    )
    st.altair_chart(timing_chart, width="stretch")
    st.caption(
        f"Total training wall time: **{total_t:.2f}s** | "
        f"Cached bundle: `{health['bundle_size_kb']} KB` | "
        f"Logged runs in SQLite: **{health['run_count']}**"
    )

st.divider()

# ── Row 3: Chronological Walk-Forward & Holdout Split Timeline ───────────────
st.subheader("Walk-Forward Validation & Holdout Split Timeline")
st.caption(
    "Every stock-week is grouped by `week_ending` so cross-sectional peers never straddle "
    "train and validation sets. Validation folds slide forward chronologically before the "
    "final 20% unseen holdout test window."
)

timeline_df = build_timeline_segments(bundle)
stage_order = list(bundle["fold_windows"]["fold"]) + ["Holdout Test"]

timeline_chart = (
    alt.Chart(timeline_df)
    .mark_bar(height=18, cornerRadius=3)
    .encode(
        x=alt.X("start_date:T", title="Timeline (week_ending)"),
        x2="end_date:T",
        y=alt.Y("stage:N", sort=stage_order, title=None),
        color=alt.Color(
            "segment:N",
            title="Window Role",
            scale=alt.Scale(
                domain=[
                    "Train (expanding)",
                    "Validation (walk-forward)",
                    "Dev Fit (80%)",
                    "Out-of-Sample Test (20%)",
                ],
                range=["#4c78a8", "#f58518", "#72b7b2", "#e45756"],
            ),
        ),
        tooltip=[
            alt.Tooltip("stage:N", title="Split"),
            alt.Tooltip("segment:N", title="Role"),
            alt.Tooltip("start_date:T", title="Start", format="%Y-%m-%d"),
            alt.Tooltip("end_date:T", title="End", format="%Y-%m-%d"),
            alt.Tooltip("rows:Q", title="Stock-Weeks", format=","),
        ],
    )
    .properties(height=240)
)
st.altair_chart(timeline_chart, width="stretch")

st.divider()

# ── Row 4: 3NF Data Store & Serving View Health ──────────────────────────────
st.subheader("3NF SQL Feature Store & Serving Layer Status")
d1, d2, d3, d4 = st.columns(4)
with d1:
    st.metric(
        "Daily Prices (`sector_prices`)",
        f"{health['prices_rows'] or 0:,}",
        delta=f"Latest: {health['prices_max_date'] or '—'}",
        delta_color="off",
    )
with d2:
    st.metric(
        "Weekly Factors (`weekly_market`)",
        f"{health['weekly_rows'] or 0:,}",
        delta=f"Latest: {health['weekly_max_date'] or '—'}",
        delta_color="off",
    )
with d3:
    st.metric(
        "SEC Filings (`sec_fundamentals`)",
        f"{health['sec_rows'] or 0:,}",
        delta=f"Latest period: {health['sec_max_date'] or '—'}",
        delta_color="off",
    )
with d4:
    st.metric(
        "Macro Vintages (`macro_indicators`)",
        f"{health['macro_rows'] or 0:,}",
        delta=f"Latest obs: {health['macro_max_date'] or '—'}",
        delta_color="off",
    )

st.info(
    "**Explore the specialized pages in the left sidebar:**  \n"
    "1. **Training Data & Features** — point-in-time EPS filtering funnel, `pe_ratio` vs `log_pe` target skew, feature missingness & covariate drift, macro regimes.  \n"
    "2. **Model Selection & Tuning** — 4×5 model/ablation CV heatmap, fold-by-fold stability across regimes, compute vs accuracy Pareto, `GridSearchCV` leaderboard.  \n"
    "3. **Holdout Diagnostics** — out-of-sample calibration, residuals, weekly error drift, sector/ticker error breakdown, single-stock trajectory.  \n"
    "4. **Explainability & Signals** — holdout permutation importance, interactive per-stock SHAP breakdown, and live systematic Wing A signal monitor.  \n"
    "5. **Run History & SQL Lab** — 3NF `model_training_runs` registry, child feature/parameter inspection, and custom SQL training sandbox."
)
