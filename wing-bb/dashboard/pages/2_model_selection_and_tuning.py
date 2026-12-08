"""
2_model_selection_and_tuning.py — Walk-Forward CV Ablation, Fold Stability & GridSearchCV.

Monitors how candidate architectures and progressive feature sets perform across
date-grouped walk-forward folds before hyperparameter tuning:
  1. 4×5 Model × Feature Ablation heatmap & progressive ablation curves
  2. Fold-by-fold validation MAE stability across market regimes
  3. Compute vs accuracy trade-off & GridSearchCV hyperparameter leaderboard
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import altair as alt
import pandas as pd
import streamlit as st

from ml_monitor import (
    FEATURE_SET_DESCRIPTIONS,
    FEATURE_SETS,
    expand_fold_maes,
    get_cached_bundle_and_scores,
    render_empty_data_guard,
    render_sidebar_controls,
)

st.set_page_config(page_title="Model Selection & Tuning — Wing B", layout="wide")
st.title("2. Model Selection & Hyperparameter Tuning")
st.caption(
    "Benchmark 4 candidate model families across 5 progressive feature experiments "
    "using date-grouped `TimeSeriesSplit` folds, then inspect `GridSearchCV` tuning."
)

render_empty_data_guard()
bundle, _scored, _pipeline = get_cached_bundle_and_scores()
render_sidebar_controls(bundle)

cv_results: pd.DataFrame = bundle["cv_results"].copy()
cv_clean = cv_results.drop(columns=["fold_maes"], errors="ignore")
fold_windows: pd.DataFrame = bundle["fold_windows"]
tuning_df: pd.DataFrame = bundle.get("tuning_df", pd.DataFrame())
exp_order = list(FEATURE_SETS.keys())

tab_grid, tab_folds, tab_tuning = st.tabs(
    [
        "Model × Feature Ablation Grid",
        "Fold-by-Fold Regime Stability",
        "Compute vs Accuracy & GridSearchCV",
    ]
)

# ── Tab 1: Model × Feature Ablation Heatmap & Curve ──────────────────────────
with tab_grid:
    metric_choice = st.radio(
        "Heatmap metric",
        options=["mean_cv_mae", "std_cv_mae", "total_fit_time_s"],
        format_func=lambda m: {
            "mean_cv_mae": "Mean Walk-Forward CV Log-MAE (lower is better)",
            "std_cv_mae": "Across-Fold Std Dev of Log-MAE (stability)",
            "total_fit_time_s": "Total CV Fit Time (seconds)",
        }[m],
        horizontal=True,
    )

    col_heat, col_line = st.columns([1.15, 1.0])
    with col_heat:
        base_hm = alt.Chart(cv_clean).encode(
            x=alt.X("experiment:N", sort=exp_order, title="Progressive Feature Experiment"),
            y=alt.Y("model:N", title="Candidate Architecture"),
        )
        rects = base_hm.mark_rect(cornerRadius=3).encode(
            color=alt.Color(
                f"{metric_choice}:Q",
                title=metric_choice,
                scale=alt.Scale(scheme="viridis", reverse=True),
            ),
            tooltip=[
                "model:N",
                "experiment:N",
                alt.Tooltip("mean_cv_mae:Q", format=".4f"),
                alt.Tooltip("std_cv_mae:Q", format=".4f"),
                alt.Tooltip("total_fit_time_s:Q", format=".2f"),
            ],
        )
        labels = base_hm.mark_text(fontWeight="bold").encode(
            text=alt.Text(f"{metric_choice}:Q", format=".4f" if "mae" in metric_choice else ".2f"),
            color=alt.value("#ffffff"),
        )
        st.altair_chart(
            (rects + labels).properties(title="Candidate × Feature Experiment Matrix", height=270),
            width="stretch",
        )

    with col_line:
        ablation_line = (
            alt.Chart(cv_clean)
            .mark_line(point=alt.OverlayMarkDef(size=65), strokeWidth=2.5)
            .encode(
                x=alt.X("experiment:N", sort=exp_order, title="Progressive Feature Set"),
                y=alt.Y("mean_cv_mae:Q", scale=alt.Scale(zero=False), title="Mean CV Log-MAE"),
                color=alt.Color("model:N", title="Model"),
                tooltip=[
                    "model:N",
                    "experiment:N",
                    alt.Tooltip("mean_cv_mae:Q", format=".4f"),
                    alt.Tooltip("std_cv_mae:Q", format=".4f"),
                ],
            )
            .properties(title="Feature Ablation Progression Curve", height=270)
        )
        st.altair_chart(ablation_line, width="stretch")

    desc_rows = [
        {
            "experiment": exp,
            "added_hypothesis": FEATURE_SET_DESCRIPTIONS.get(exp, ""),
            "features": ", ".join(feats),
        }
        for exp, feats in FEATURE_SETS.items()
    ]
    c_desc, c_tbl = st.columns([1.0, 1.3])
    with c_desc:
        st.markdown("#### Progressive Feature Definitions")
        st.dataframe(pd.DataFrame(desc_rows), width="stretch", hide_index=True)
    with c_tbl:
        st.markdown("#### Full 20-Pipeline CV Leaderboard")
        st.dataframe(
            cv_clean[["experiment", "model", "mean_cv_mae", "std_cv_mae", "total_fit_time_s"]]
            .style.format(
                {
                    "mean_cv_mae": "{:.4f}",
                    "std_cv_mae": "{:.4f}",
                    "total_fit_time_s": "{:.2f}s",
                }
            ),
            width="stretch",
            hide_index=True,
        )

# ── Tab 2: Fold-by-Fold Regime Stability ─────────────────────────────────────
with tab_folds:
    fold_df = expand_fold_maes(cv_results, fold_windows)
    f_col1, f_col2 = st.columns([1, 2])
    with f_col1:
        default_exp_idx = (
            exp_order.index(bundle["best_experiment"])
            if bundle["best_experiment"] in exp_order
            else 0
        )
        chosen_exp = st.selectbox(
            "Feature experiment to compare across folds",
            options=exp_order,
            index=default_exp_idx,
        )
    with f_col2:
        models_avail = sorted(fold_df["model"].unique().tolist())
        chosen_models = st.multiselect(
            "Models",
            options=models_avail,
            default=models_avail,
        )

    sub_folds = fold_df[
        (fold_df["experiment"] == chosen_exp) & (fold_df["model"].isin(chosen_models))
    ]
    fold_chart = (
        alt.Chart(sub_folds)
        .mark_line(point=alt.OverlayMarkDef(size=70), strokeWidth=2.5)
        .encode(
            x=alt.X(
                "fold:N",
                sort=fold_windows["fold"].tolist(),
                title="Chronological Walk-Forward Fold",
            ),
            y=alt.Y("fold_mae:Q", scale=alt.Scale(zero=False), title="Validation Log-MAE"),
            color=alt.Color("model:N", title="Model"),
            tooltip=[
                "fold:N",
                "valid_window:N",
                "model:N",
                alt.Tooltip("fold_mae:Q", format=".4f"),
            ],
        )
        .properties(
            title=f"Per-Fold Validation Error on {chosen_exp} (hover points for validation date window)",
            height=300,
        )
    )
    st.altair_chart(fold_chart, width="stretch")

    st.markdown("#### Walk-Forward Fold Date Boundaries & Sample Sizes")
    st.dataframe(fold_windows, width="stretch", hide_index=True)

# ── Tab 3: Compute vs Accuracy & GridSearchCV ────────────────────────────────
with tab_tuning:
    col_pareto, col_grid = st.columns([1.0, 1.25])

    with col_pareto:
        st.markdown("#### Accuracy vs Compute Trade-Off")
        pareto = (
            alt.Chart(cv_clean)
            .mark_point(filled=True, size=110)
            .encode(
                x=alt.X("total_fit_time_s:Q", title="Total 5-Fold Fit Time (s)"),
                y=alt.Y("mean_cv_mae:Q", scale=alt.Scale(zero=False), title="Mean CV Log-MAE"),
                color=alt.Color("model:N", title="Model"),
                shape=alt.Shape("experiment:N", sort=exp_order, title="Feature Set"),
                tooltip=[
                    "model:N",
                    "experiment:N",
                    alt.Tooltip("mean_cv_mae:Q", format=".4f"),
                    alt.Tooltip("total_fit_time_s:Q", format=".2f"),
                ],
            )
            .properties(height=300)
        )
        st.altair_chart(pareto, width="stretch")

    with col_grid:
        st.markdown(
            f"#### `GridSearchCV` Tuning for `{bundle['best_model_name']}` (`{bundle['best_experiment']}`)"
        )
        if tuning_df is None or tuning_df.empty:
            st.info("Winning model has no hyperparameter search grid (e.g., Baseline).")
        else:
            top_n = tuning_df.head(12).copy()
            top_n["label"] = [f"#{r.rank}: {r.params}" for r in top_n.itertuples()]
            tune_chart = (
                alt.Chart(top_n)
                .mark_bar(cornerRadiusEnd=3, color="#2a9d8f")
                .encode(
                    x=alt.X(
                        "cv_mae:Q",
                        scale=alt.Scale(zero=False),
                        title="Walk-Forward CV Log-MAE",
                    ),
                    y=alt.Y("label:N", sort=top_n["label"].tolist(), title=None),
                    tooltip=[
                        "rank:Q",
                        "params:N",
                        alt.Tooltip("cv_mae:Q", format=".4f"),
                        alt.Tooltip("std_cv_mae:Q", format=".4f"),
                        alt.Tooltip("mean_fit_time_s:Q", format=".3f"),
                    ],
                )
                .properties(height=300)
            )
            st.altair_chart(tune_chart, width="stretch")

    if tuning_df is not None and not tuning_df.empty:
        st.markdown("#### Complete Hyperparameter Grid Results")
        st.dataframe(
            tuning_df.style.format(
                {
                    "cv_mae": "{:.4f}",
                    "std_cv_mae": "{:.4f}",
                    "mean_fit_time_s": "{:.3f}s",
                }
            ),
            width="stretch",
            hide_index=True,
        )
