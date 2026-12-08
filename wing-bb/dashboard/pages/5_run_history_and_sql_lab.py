"""
5_run_history_and_sql_lab.py — 3NF Training Run Registry & Custom SQL Training Lab.

Surfaces the normalized 3NF run-tracking tables (`model_training_runs`,
`model_run_features`, `model_run_parameters`, `model_run_details`) and provides
an interactive SQL sandbox to test custom training panel filters.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import altair as alt
import pandas as pd
import streamlit as st

from analytics.valuation import load_sql_dataset, train_and_evaluate
from ml_monitor import (
    DEFAULT_TRAINING_SQL,
    get_cached_bundle_and_scores,
    get_run_child_records,
    load_training_runs,
    render_empty_data_guard,
    render_sidebar_controls,
)

st.set_page_config(page_title="Run History & SQL Lab — Wing B", layout="wide")
st.title("5. Training Run Registry & SQL Experiment Lab")
st.caption(
    "Audit every logged training run in the 3NF SQLite/PostgreSQL registry "
    "(`model_training_runs` + child feature/parameter/detail tables) or test custom SQL slices."
)

render_empty_data_guard()
bundle, _scored, _pipeline = get_cached_bundle_and_scores()
render_sidebar_controls(bundle)

runs_df = load_training_runs()

tab_reg, tab_lab = st.tabs(
    [
        "3NF Training Run Registry",
        "Interactive SQL Training Sandbox",
    ]
)

# ── Tab 1: 3NF Training Run Registry ─────────────────────────────────────────
with tab_reg:
    if runs_df.empty:
        st.info("No training runs recorded in `model_training_runs` yet.")
    else:
        r1, r2, r3, r4 = st.columns(4)
        r1.metric("Total Logged Runs", len(runs_df))
        r2.metric("Best Recorded CV Log-MAE", f"{runs_df['tuned_cv_mae'].min():.4f}")
        r3.metric("Best Recorded Holdout Log-MAE", f"{runs_df['test_mae_log'].min():.4f}")
        r4.metric("Latest Champion", str(runs_df.iloc[0]["best_model_name"]))

        if len(runs_df) >= 2:
            hist_plot = runs_df.sort_values("trained_at").copy()
            hist_plot["run_label"] = [
                f"{r.run_id[:6]} ({pd.Timestamp(r.trained_at).strftime('%m-%d %H:%M')})"
                for r in hist_plot.itertuples()
            ]
            hist_melt = hist_plot.melt(
                id_vars=["run_label", "best_model_name", "best_experiment"],
                value_vars=["tuned_cv_mae", "test_mae_log"],
                var_name="metric",
                value_name="mae",
            )
            hist_melt["metric"] = hist_melt["metric"].map(
                {"tuned_cv_mae": "Tuned Walk-Forward CV Log-MAE", "test_mae_log": "Holdout Test Log-MAE"}
            )
            trend_chart = (
                alt.Chart(hist_melt)
                .mark_line(point=True, strokeWidth=2.4)
                .encode(
                    x=alt.X("run_label:N", sort=hist_plot["run_label"].tolist(), title="Training Run"),
                    y=alt.Y("mae:Q", scale=alt.Scale(zero=False), title="Log-P/E MAE"),
                    color=alt.Color("metric:N", title="Metric"),
                    tooltip=["run_label:N", "best_model_name:N", "best_experiment:N", "metric:N", alt.Tooltip("mae:Q", format=".4f")],
                )
                .properties(title="CV & Holdout Error Across Logged Runs", height=250)
            )
            st.altair_chart(trend_chart, width="stretch")

        st.markdown("#### `model_training_runs` Table")
        display_cols = [
            c
            for c in [
                "run_id",
                "trained_at",
                "best_model_name",
                "best_experiment",
                "training_rows",
                "n_weeks",
                "baseline_cv_mae",
                "best_cv_mae",
                "tuned_cv_mae",
                "test_mae_log",
                "test_r2_log",
                "test_mae_pe",
                "total_time_s",
            ]
            if c in runs_df.columns
        ]
        st.dataframe(
            runs_df[display_cols].style.format(
                {
                    "baseline_cv_mae": "{:.4f}",
                    "best_cv_mae": "{:.4f}",
                    "tuned_cv_mae": "{:.4f}",
                    "test_mae_log": "{:.4f}",
                    "test_r2_log": "{:+.3f}",
                    "test_mae_pe": "{:.2f}",
                    "total_time_s": "{:.2f}s",
                },
                na_rep="—",
            ),
            width="stretch",
            hide_index=True,
        )

        st.divider()
        st.markdown("#### Inspect 3NF Child Records for a Run")
        run_options = [
            f"{r.run_id} — {r.best_model_name} ({r.best_experiment}) @ {pd.Timestamp(r.trained_at).strftime('%Y-%m-%d %H:%M:%S')}"
            for r in runs_df.itertuples()
        ]
        chosen_idx = st.selectbox(
            "Select run",
            options=list(range(len(run_options))),
            format_func=lambda i: run_options[i],
        )
        selected_run = runs_df.iloc[chosen_idx]
        run_id = str(selected_run["run_id"])
        feats_df, params_df, details_df = get_run_child_records(run_id)

        st.code(str(selected_run.get("training_sql", DEFAULT_TRAINING_SQL)), language="sql")

        c_f, c_p = st.columns(2)
        with c_f:
            st.markdown("**`model_run_features`**")
            st.dataframe(feats_df, width="stretch", hide_index=True)
        with c_p:
            st.markdown("**`model_run_parameters`**")
            st.dataframe(params_df, width="stretch", hide_index=True)

        with st.expander(f"Browse normalized `model_run_details` ({len(details_df)} key-value rows)"):
            key_filter = st.text_input(
                "Filter detail_key prefix (e.g. `win_explanation`, `split_summary`, `cv_results`)",
                value="",
            )
            filtered_details = (
                details_df[details_df["detail_key"].str.contains(key_filter, case=False, na=False)]
                if key_filter.strip()
                else details_df
            )
            st.dataframe(filtered_details, width="stretch", hide_index=True)

# ── Tab 2: Interactive SQL Training Sandbox ──────────────────────────────────
with tab_lab:
    st.markdown(
        "Because `analytics/valuation.py` pulls its training panel via SQL (`v_training_dataset`), "
        "you can test universe exclusions, date windows, or outlier P/E filters without modifying "
        "Python ETL code."
    )

    preset = st.selectbox(
        "Load a SQL preset",
        options=[
            "Default full training panel",
            "Trim extreme P/E outliers (pe_ratio <= 250)",
            "Post-2020 regime only (week_ending >= '2020-01-01')",
            "Exclude Energy sector",
        ],
    )
    preset_sql_map = {
        "Default full training panel": DEFAULT_TRAINING_SQL,
        "Trim extreme P/E outliers (pe_ratio <= 250)": (
            "SELECT * FROM v_training_dataset WHERE pe_ratio <= 250 ORDER BY week_ending, ticker"
        ),
        "Post-2020 regime only (week_ending >= '2020-01-01')": (
            "SELECT * FROM v_training_dataset WHERE week_ending >= '2020-01-01' ORDER BY week_ending, ticker"
        ),
        "Exclude Energy sector": (
            "SELECT * FROM v_training_dataset WHERE sector != 'Energy' ORDER BY week_ending, ticker"
        ),
    }

    custom_sql = st.text_area(
        "Training SQL Query (must select `week_ending`, `ticker`, `pe_ratio`/`log_pe`, and model features)",
        value=preset_sql_map[preset],
        height=110,
    )

    b_prev, b_train = st.columns(2)
    with b_prev:
        preview_btn = st.button("1. Preview SQL Dataset", width="stretch")
    with b_train:
        train_btn = st.button("2. Train & Log Custom SQL Experiment", type="primary", width="stretch")

    if preview_btn:
        try:
            preview_df = load_sql_dataset(custom_sql)
            p1, p2, p3, p4 = st.columns(4)
            p1.metric("Rows", f"{len(preview_df):,}")
            p2.metric("Distinct Weeks", f"{preview_df['week_ending'].nunique():,}")
            p3.metric("Tickers", f"{preview_df['ticker'].nunique():,}")
            p4.metric("Median P/E", f"{preview_df['pe_ratio'].median():.1f}x")
            st.dataframe(preview_df.head(15), width="stretch")
        except Exception as exc:
            st.error(f"SQL preview failed: {exc}")

    if train_btn:
        try:
            with st.spinner("Running walk-forward CV + GridSearchCV on custom SQL query..."):
                exp_bundle = train_and_evaluate(force_retrain=True, training_sql=custom_sql)
                st.cache_data.clear()
                st.cache_resource.clear()

            st.success(
                f"Logged Run `{exp_bundle['run_id']}` — Winner: "
                f"`{exp_bundle['best_model_name']}` (`{exp_bundle['best_experiment']}`)"
            )
            e_tm = exp_bundle["test_metrics"]
            base_tm = bundle["test_metrics"]
            c1, c2, c3, c4 = st.columns(4)
            c1.metric(
                "Tuned CV Log-MAE",
                f"{exp_bundle['best_cv_mae']:.4f}",
                delta=f"{exp_bundle['best_cv_mae'] - bundle['best_cv_mae']:+.4f} vs previous",
                delta_color="inverse",
            )
            c2.metric(
                "Holdout Log-MAE",
                f"{e_tm['mae_log']:.4f}",
                delta=f"{e_tm['mae_log'] - base_tm['mae_log']:+.4f} vs previous",
                delta_color="inverse",
            )
            c3.metric(
                "Holdout P/E MAE",
                f"{e_tm['mae_pe']:.2f}x",
                delta=f"{e_tm['mae_pe'] - base_tm['mae_pe']:+.2f}x vs previous",
                delta_color="inverse",
            )
            c4.metric("Holdout Log R²", f"{e_tm['r2_log']:+.3f}")
        except Exception as exc:
            st.error(f"Custom SQL training failed: {exc}")
