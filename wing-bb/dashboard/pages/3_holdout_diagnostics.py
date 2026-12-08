"""
3_holdout_diagnostics.py — Chronological Out-of-Sample Holdout Diagnostics.

Evaluates the tuned champion pipeline on the unseen 20% chronological holdout set:
  1. Predicted vs Actual calibration scatter & residual bias histogram
  2. Weekly out-of-sample error drift & single-stock Actual vs Fair P/E trajectory
  3. Per-sector and per-ticker error leaderboard
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import altair as alt
import numpy as np
import pandas as pd
import streamlit as st

from ml_monitor import (
    enrich_holdout_predictions,
    get_cached_bundle_and_scores,
    render_empty_data_guard,
    render_sidebar_controls,
)

st.set_page_config(page_title="Holdout Diagnostics — Wing B", layout="wide")
st.title("3. Out-of-Sample Holdout Diagnostics")

render_empty_data_guard()
bundle, _scored, _pipeline = get_cached_bundle_and_scores()
render_sidebar_controls(bundle)

split = bundle["split_summary"]
st.caption(
    f"Unseen chronological holdout window: **{split['test_start_date']} → {split['date_max']}** "
    f"({split['test_rows']:,} stock-weeks across {split['test_weeks']} weeks)."
)

holdout_df = enrich_holdout_predictions(bundle["test_comparison_df"])
all_sectors = sorted(holdout_df["sector"].dropna().unique().tolist())

# ── Interactive Top Filter Bar ───────────────────────────────────────────────
f1, f2, f3 = st.columns([1.2, 1.6, 1.0])
with f1:
    scale_mode = st.radio(
        "Evaluation scale",
        options=["log", "raw"],
        format_func=lambda s: "Log P/E (ln P/E — regression target)" if s == "log" else "Raw P/E (multiple space)",
        horizontal=True,
    )
with f2:
    selected_sectors = st.multiselect(
        "Filter by sector",
        options=all_sectors,
        default=all_sectors,
    )
with f3:
    raw_cap = st.slider(
        "Raw P/E scatter cap (raw mode)",
        min_value=50,
        max_value=500,
        value=200,
        step=25,
        disabled=(scale_mode == "log"),
    )

sub = holdout_df[holdout_df["sector"].isin(selected_sectors)].copy()
if sub.empty:
    st.warning("Select at least one sector to display holdout diagnostics.")
    st.stop()

# ── Subset KPIs ──────────────────────────────────────────────────────────────
mae_log = float(sub["abs_log_error"].mean())
rmse_log = float(np.sqrt((sub["log_error"] ** 2).mean()))
med_pe_ae = float(sub["absolute_error"].median())
mean_pe_ae = float(sub["absolute_error"].mean())
bias_log = float(sub["log_error"].mean())

m1, m2, m3, m4, m5 = st.columns(5)
m1.metric("Filtered Test Rows", f"{len(sub):,}")
m2.metric("Log P/E MAE", f"{mae_log:.4f}")
m3.metric("Log P/E RMSE", f"{rmse_log:.4f}")
m4.metric("Raw P/E Median AE", f"{med_pe_ae:.2f}x", delta=f"Mean {mean_pe_ae:.1f}x", delta_color="off")
m5.metric("Mean Log Bias (Act − Pred)", f"{bias_log:+.4f}")

tab_cal, tab_time, tab_leader = st.tabs(
    [
        "Calibration & Residuals",
        "Temporal Drift & Stock Trajectory",
        "Sector & Ticker Error Breakdown",
    ]
)

# ── Tab 1: Calibration & Residuals ───────────────────────────────────────────
with tab_cal:
    if scale_mode == "log":
        plot_df = sub.copy()
        x_col, y_col, err_col = "log_pe", "predicted_log_pe", "log_error"
        axis_label = "Log P/E"
    else:
        plot_df = sub[(sub["pe_ratio"] <= raw_cap) & (sub["predicted_pe"] <= raw_cap)].copy()
        x_col, y_col, err_col = "pe_ratio", "predicted_pe", "error"
        axis_label = f"P/E Ratio (≤ {raw_cap}x)"

    col_sc, col_res = st.columns(2)
    with col_sc:
        if plot_df.empty:
            st.info("No rows inside the selected raw P/E cap.")
        else:
            lo = float(min(plot_df[x_col].min(), plot_df[y_col].min()))
            hi = float(max(plot_df[x_col].max(), plot_df[y_col].max()))
            diag_df = pd.DataFrame({x_col: [lo, hi], y_col: [lo, hi]})

            pts = (
                alt.Chart(plot_df)
                .mark_circle(size=45, opacity=0.6)
                .encode(
                    x=alt.X(f"{x_col}:Q", scale=alt.Scale(zero=False), title=f"Actual {axis_label}"),
                    y=alt.Y(f"{y_col}:Q", scale=alt.Scale(zero=False), title=f"Predicted {axis_label}"),
                    color=alt.Color("sector:N", title="Sector"),
                    tooltip=[
                        "ticker:N",
                        "sector:N",
                        alt.Tooltip("week_ending:T", format="%Y-%m-%d"),
                        alt.Tooltip("pe_ratio:Q", format=".1f"),
                        alt.Tooltip("predicted_pe:Q", format=".1f"),
                        alt.Tooltip("abs_log_error:Q", format=".3f"),
                    ],
                )
            )
            ideal = (
                alt.Chart(diag_df)
                .mark_line(color="#333333", strokeDash=[5, 5])
                .encode(x=f"{x_col}:Q", y=f"{y_col}:Q")
            )
            st.altair_chart(
                (pts + ideal).properties(
                    title=f"Out-of-Sample Calibration ({axis_label}, dashed = perfect y=x)",
                    height=320,
                ),
                width="stretch",
            )

    with col_res:
        res_hist = (
            alt.Chart(plot_df)
            .mark_bar(opacity=0.85, color="#4c78a8")
            .encode(
                x=alt.X(f"{err_col}:Q", bin=alt.Bin(maxbins=35), title=f"Residual (Actual − Predicted {axis_label})"),
                y=alt.Y("count():Q", title="Observations"),
                tooltip=[alt.Tooltip("count():Q", title="Rows")],
            )
        )
        zero_rule = (
            alt.Chart(pd.DataFrame({"z": [0.0]}))
            .mark_rule(color="#e45756", strokeWidth=2)
            .encode(x="z:Q")
        )
        st.altair_chart(
            (res_hist + zero_rule).properties(
                title="Holdout Residual Distribution (red line = zero bias)",
                height=320,
            ),
            width="stretch",
        )

# ── Tab 2: Temporal Error Drift & Single-Stock Trajectory ────────────────────
with tab_time:
    err_metric = "abs_log_error" if scale_mode == "log" else "absolute_error"
    err_title = "Log-P/E Error" if scale_mode == "log" else "Raw P/E Error"

    weekly_err = (
        sub.groupby("week_ending")[err_metric]
        .agg(mean_ae="mean", median_ae="median")
        .reset_index()
        .melt(id_vars=["week_ending"], value_vars=["mean_ae", "median_ae"], var_name="stat", value_name="error_val")
    )
    weekly_err["stat"] = weekly_err["stat"].map(
        {"mean_ae": "Weekly Mean AE", "median_ae": "Weekly Median AE"}
    )

    drift_line = (
        alt.Chart(weekly_err)
        .mark_line(strokeWidth=2.2)
        .encode(
            x=alt.X("week_ending:T", title="Holdout Week Ending"),
            y=alt.Y("error_val:Q", title=err_title),
            color=alt.Color("stat:N", title="Statistic"),
            tooltip=[
                alt.Tooltip("week_ending:T", format="%Y-%m-%d"),
                "stat:N",
                alt.Tooltip("error_val:Q", format=".4f" if scale_mode == "log" else ".2f"),
            ],
        )
        .properties(title=f"Weekly Out-of-Sample {err_title} Over Time", height=250)
    )
    st.altair_chart(drift_line, width="stretch")

    st.divider()
    st.markdown("#### Single-Stock Out-of-Sample Trajectory (Actual vs Model Fair Value)")
    avail_tickers = sorted(sub["ticker"].unique().tolist())
    chosen_ticker = st.selectbox("Select ticker", options=avail_tickers, index=0)

    t_df = sub[sub["ticker"] == chosen_ticker].sort_values("week_ending")
    act_col = "log_pe" if scale_mode == "log" else "pe_ratio"
    pred_col = "predicted_log_pe" if scale_mode == "log" else "predicted_pe"

    traj_melt = t_df.melt(
        id_vars=["week_ending"],
        value_vars=[act_col, pred_col],
        var_name="series",
        value_name="val",
    )
    traj_melt["series"] = traj_melt["series"].map(
        {act_col: "Actual Market", pred_col: "Model Predicted Fair Value"}
    )
    traj_chart = (
        alt.Chart(traj_melt)
        .mark_line(point=True, strokeWidth=2.4)
        .encode(
            x=alt.X("week_ending:T", title="Holdout Week Ending"),
            y=alt.Y("val:Q", scale=alt.Scale(zero=False), title=axis_label if scale_mode == "log" else "P/E Ratio"),
            color=alt.Color(
                "series:N",
                scale=alt.Scale(
                    domain=["Actual Market", "Model Predicted Fair Value"],
                    range=["#1d3557", "#2a9d8f"],
                ),
            ),
            tooltip=[
                alt.Tooltip("week_ending:T", format="%Y-%m-%d"),
                "series:N",
                alt.Tooltip("val:Q", format=".3f" if scale_mode == "log" else ".2f"),
            ],
        )
        .properties(title=f"{chosen_ticker} — Unseen Holdout Trajectory", height=280)
    )
    st.altair_chart(traj_chart, width="stretch")

# ── Tab 3: Sector & Ticker Error Breakdown ───────────────────────────────────
with tab_leader:
    c_sec, c_tkr = st.columns([1.0, 1.35])
    with c_sec:
        st.markdown("#### Error by Sector")
        sec_err = (
            sub.groupby("sector")
            .agg(
                rows=("ticker", "count"),
                mae_log=("abs_log_error", "mean"),
                median_pe_ae=("absolute_error", "median"),
                mean_pe_ae=("absolute_error", "mean"),
                bias_log=("log_error", "mean"),
            )
            .sort_values("mae_log")
            .reset_index()
        )
        sec_bar = (
            alt.Chart(sec_err)
            .mark_bar(cornerRadiusEnd=3, color="#457b9d")
            .encode(
                x=alt.X("mae_log:Q", title="Holdout Log-P/E MAE"),
                y=alt.Y("sector:N", sort="x", title=None),
                tooltip=["sector:N", alt.Tooltip("mae_log:Q", format=".4f"), alt.Tooltip("median_pe_ae:Q", format=".2f")],
            )
            .properties(height=180)
        )
        st.altair_chart(sec_bar, width="stretch")
        st.dataframe(
            sec_err.style.format(
                {
                    "mae_log": "{:.4f}",
                    "median_pe_ae": "{:.2f}x",
                    "mean_pe_ae": "{:.2f}x",
                    "bias_log": "{:+.4f}",
                }
            ),
            width="stretch",
            hide_index=True,
        )

    with c_tkr:
        st.markdown("#### Error Leaderboard by Ticker")
        tkr_err = (
            sub.groupby(["ticker", "sector"])
            .agg(
                weeks=("week_ending", "count"),
                mae_log=("abs_log_error", "mean"),
                median_pe_ae=("absolute_error", "median"),
                mean_pe_ae=("absolute_error", "mean"),
                bias_log=("log_error", "mean"),
            )
            .sort_values("mae_log")
            .reset_index()
        )
        st.dataframe(
            tkr_err.style.format(
                {
                    "mae_log": "{:.4f}",
                    "median_pe_ae": "{:.2f}x",
                    "mean_pe_ae": "{:.2f}x",
                    "bias_log": "{:+.4f}",
                }
            ),
            width="stretch",
            hide_index=True,
        )
