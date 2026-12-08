"""
1_training_data_and_features.py — Point-in-Time Training Data, Target Skew & Feature Drift.

Monitors the SQL-to-ML input layer (`v_weekly_pit_panel` -> `v_training_dataset` /
`v_scoring_universe`):
  1. Point-in-time row retention & negative/missing EPS filtering funnel per ticker
  2. Target distribution (`pe_ratio` right-skew vs `log_pe` regression target)
  3. Feature completeness (% missing) and Dev-vs-Holdout covariate drift Z-scores
  4. Interactive feature-vs-target & macro regime explorer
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
    FEATURES,
    compute_feature_health_and_drift,
    get_cached_bundle_and_scores,
    get_dataset_funnel_by_ticker,
    get_macro_history,
    load_training_and_scoring_panels,
    render_empty_data_guard,
    render_sidebar_controls,
)

st.set_page_config(page_title="Training Data & Features — Wing B", layout="wide")
st.title("1. Training Data & Feature Health")
st.caption(
    "Audit point-in-time dataset construction (`common/views.sql`), target skewness, "
    "missing-value rates before median imputation, and feature drift between Dev and Holdout."
)

render_empty_data_guard()
bundle, _scored, _pipeline = get_cached_bundle_and_scores()
render_sidebar_controls(bundle)

train_df, score_df = load_training_and_scoring_panels()
funnel_df = get_dataset_funnel_by_ticker()
split = bundle["split_summary"]

tab_funnel, tab_target, tab_drift, tab_explore = st.tabs(
    [
        "Point-in-Time Funnel",
        "Target Distribution (P/E vs Log P/E)",
        "Feature Completeness & Drift",
        "Feature & Macro Explorer",
    ]
)

# ── Tab 1: Point-in-Time Filtering Funnel ────────────────────────────────────
with tab_funnel:
    total_pit = int(funnel_df["pit_weeks"].sum())
    total_trn = int(funnel_df["train_weeks"].sum())
    total_missing_eps = int(funnel_df["missing_eps_weeks"].sum())
    total_neg_eps = int(funnel_df["non_positive_eps_weeks"].sum())
    overall_ret = (total_trn / total_pit * 100.0) if total_pit else 0.0

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("PIT Panel Rows (`v_weekly_pit_panel`)", f"{total_pit:,}")
    c2.metric(
        "Supervised Rows (`v_training_dataset`)",
        f"{total_trn:,}",
        delta=f"{overall_ret:.1f}% retained",
        delta_color="off",
    )
    c3.metric("Excluded: Missing TTM EPS", f"{total_missing_eps:,}")
    c4.metric("Excluded: TTM EPS ≤ 0", f"{total_neg_eps:,}")

    st.markdown("#### Per-Ticker Training Coverage & Exclusion Reasons")
    melt_df = funnel_df.melt(
        id_vars=["ticker", "sector"],
        value_vars=["train_weeks", "non_positive_eps_weeks", "missing_eps_weeks"],
        var_name="status",
        value_name="weeks",
    )
    status_labels = {
        "train_weeks": "Retained (Valid Positive P/E)",
        "non_positive_eps_weeks": "Filtered: TTM EPS ≤ 0",
        "missing_eps_weeks": "Filtered: TTM EPS Unavailable",
    }
    melt_df["status"] = melt_df["status"].map(status_labels)

    funnel_chart = (
        alt.Chart(melt_df)
        .mark_bar()
        .encode(
            x=alt.X("ticker:N", sort=funnel_df["ticker"].tolist(), title="Ticker (sorted by retention %)"),
            y=alt.Y("weeks:Q", title="Weekly Observations"),
            color=alt.Color(
                "status:N",
                title="Row Disposition",
                scale=alt.Scale(
                    domain=list(status_labels.values()),
                    range=["#2a9d8f", "#e76f51", "#e9c46a"],
                ),
            ),
            tooltip=["ticker:N", "sector:N", "status:N", "weeks:Q"],
        )
        .properties(height=300)
    )
    st.altair_chart(funnel_chart, width="stretch")

    st.dataframe(
        funnel_df.style.format(
            {
                "retention_pct": "{:.1f}%",
                "mean_pe": "{:.1f}",
                "mean_log_pe": "{:.3f}",
            }
        ),
        width="stretch",
    )

# ── Tab 2: Target Distribution (P/E vs Log P/E) ──────────────────────────────
with tab_target:
    st.markdown(
        "Raw `pe_ratio = close / ttm_eps` explodes when trailing earnings approach zero "
        f"(dataset median `{split['pe_median']:.1f}x`, 95th percentile `{split['pe_p95']:.1f}x`, "
        f"max `{split['pe_max']:,.1f}x`). Modeling `log_pe = ln(pe_ratio)` stabilizes variance "
        "and prevents single near-zero-EPS quarters from dominating tree/linear splits."
    )

    ctrl1, ctrl2 = st.columns([2, 1])
    sectors_all = sorted(train_df["sector"].dropna().unique().tolist())
    with ctrl1:
        sel_sectors = st.multiselect(
            "Filter target histograms by sector",
            options=sectors_all,
            default=sectors_all,
        )
    with ctrl2:
        pe_cap = st.slider(
            "Raw P/E histogram display cap",
            min_value=50,
            max_value=500,
            value=200,
            step=25,
            help="Caps the raw P/E x-axis for visual readability while reporting clipped tail rows.",
        )

    sub_target = train_df[train_df["sector"].isin(sel_sectors)].copy()
    clipped_n = int((sub_target["pe_ratio"] > pe_cap).sum())

    col_raw, col_log = st.columns(2)
    with col_raw:
        raw_plot_df = sub_target[sub_target["pe_ratio"] <= pe_cap][["pe_ratio", "sector"]]
        raw_hist = (
            alt.Chart(raw_plot_df)
            .mark_bar(opacity=0.85, color="#e45756")
            .encode(
                x=alt.X("pe_ratio:Q", bin=alt.Bin(maxbins=40), title=f"Raw P/E Ratio (≤ {pe_cap}x)"),
                y=alt.Y("count():Q", title="Observations"),
                tooltip=[alt.Tooltip("count():Q", title="Rows")],
            )
            .properties(title=f"Raw P/E Distribution ({clipped_n:,} tail rows > {pe_cap}x omitted)", height=280)
        )
        st.altair_chart(raw_hist, width="stretch")

    with col_log:
        log_hist = (
            alt.Chart(sub_target[["log_pe", "sector"]])
            .mark_bar(opacity=0.85, color="#4c78a8")
            .encode(
                x=alt.X("log_pe:Q", bin=alt.Bin(maxbins=40), title="Log P/E = ln(P/E) (All Rows Included)"),
                y=alt.Y("count():Q", title="Observations"),
                tooltip=[alt.Tooltip("count():Q", title="Rows")],
            )
            .properties(title="Transformed Log P/E Regression Target", height=280)
        )
        st.altair_chart(log_hist, width="stretch")

    sector_stats = (
        sub_target.groupby("sector")
        .agg(
            rows=("pe_ratio", "count"),
            median_pe=("pe_ratio", "median"),
            p90_pe=("pe_ratio", lambda s: s.quantile(0.90)),
            max_pe=("pe_ratio", "max"),
            mean_log_pe=("log_pe", "mean"),
            std_log_pe=("log_pe", "std"),
        )
        .reset_index()
    )
    st.dataframe(
        sector_stats.style.format(
            {
                "median_pe": "{:.1f}x",
                "p90_pe": "{:.1f}x",
                "max_pe": "{:,.1f}x",
                "mean_log_pe": "{:.3f}",
                "std_log_pe": "{:.3f}",
            }
        ),
        width="stretch",
    )

# ── Tab 3: Feature Completeness & Covariate Drift ────────────────────────────
with tab_drift:
    only_grid = st.checkbox(
        "Show only active CV ablation grid features",
        value=False,
        help="Toggle between the 6 numerical features in FEATURE_SETS and all 18 numeric features in v_training_dataset.",
    )
    drift_df = compute_feature_health_and_drift(
        train_df, score_df, test_start_date=split["test_start_date"]
    )
    if only_grid:
        drift_df = drift_df[drift_df["in_active_grid"]].reset_index(drop=True)

    st.markdown(
        f"#### Dev (`< {split['test_start_date']}`) vs Holdout (`≥ {split['test_start_date']}`) Feature Shift"
    )
    drift_chart = (
        alt.Chart(drift_df)
        .mark_bar(cornerRadiusEnd=3)
        .encode(
            x=alt.X("drift_z:Q", title="Standardized Mean Shift |μ_test − μ_dev| / σ_dev"),
            y=alt.Y("feature:N", sort="-x", title=None),
            color=alt.Color(
                "drift_flag:N",
                title="Shift Severity",
                scale=alt.Scale(
                    domain=["LOW", "MODERATE", "HIGH"],
                    range=["#2a9d8f", "#f4a261", "#e63946"],
                ),
            ),
            tooltip=[
                "feature:N",
                alt.Tooltip("dev_mean:Q", format=".4f"),
                alt.Tooltip("test_mean:Q", format=".4f"),
                alt.Tooltip("drift_z:Q", format=".2f"),
                "drift_flag:N",
            ],
        )
        .properties(height=max(220, len(drift_df) * 22))
    )
    st.altair_chart(drift_chart, width="stretch")

    st.dataframe(
        drift_df.style.format(
            {
                "dev_missing_pct": "{:.2f}%",
                "test_missing_pct": "{:.2f}%",
                "live_missing_pct": "{:.2f}%",
                "dev_mean": "{:.4f}",
                "dev_std": "{:.4f}",
                "test_mean": "{:.4f}",
                "drift_z": "{:.2f}",
            }
        ),
        width="stretch",
    )

# ── Tab 4: Interactive Feature & Macro Explorer ──────────────────────────────
with tab_explore:
    numeric_candidates = [
        c
        for c in [
            "log_avg_dollar_volume_20d",
            "momentum_6m",
            "relative_momentum_6m",
            "volatility_60d",
            "max_drawdown_60d",
            "dgs10",
            "cpi_yoy",
            "unrate",
            "vix",
            "rev_growth",
            "margin",
            "beta_252d",
        ]
        if c in train_df.columns
    ]
    e1, e2 = st.columns([1.5, 2.0])
    with e1:
        chosen_feat = st.selectbox(
            "Select feature to inspect against Log P/E",
            options=numeric_candidates,
            index=0,
        )
    with e2:
        explore_sectors = st.multiselect(
            "Sectors",
            options=sectors_all,
            default=sectors_all,
            key="explore_sectors",
        )

    exp_sub = train_df[
        train_df["sector"].isin(explore_sectors) & train_df[chosen_feat].notna()
    ][["week_ending", "ticker", "sector", chosen_feat, "log_pe", "pe_ratio"]].copy()

    col_sc, col_ts = st.columns(2)
    with col_sc:
        sample_df = (
            exp_sub.sample(n=2000, random_state=42) if len(exp_sub) > 2000 else exp_sub
        )
        scatter = (
            alt.Chart(sample_df)
            .mark_circle(size=35, opacity=0.55)
            .encode(
                x=alt.X(f"{chosen_feat}:Q", title=chosen_feat),
                y=alt.Y("log_pe:Q", title="Target: log_pe"),
                color=alt.Color("sector:N", title="Sector"),
                tooltip=[
                    "ticker:N",
                    "sector:N",
                    alt.Tooltip("week_ending:T", format="%Y-%m-%d"),
                    alt.Tooltip(f"{chosen_feat}:Q", format=".4f"),
                    alt.Tooltip("log_pe:Q", format=".3f"),
                    alt.Tooltip("pe_ratio:Q", format=".1f"),
                ],
            )
            .properties(
                title=f"{chosen_feat} vs log_pe ({'active model feature' if chosen_feat in FEATURES else 'panel feature'})",
                height=300,
            )
        )
        st.altair_chart(scatter, width="stretch")

    with col_ts:
        weekly_band = (
            exp_sub.groupby("week_ending")[chosen_feat]
            .agg(
                p25=lambda s: s.quantile(0.25),
                median="median",
                p75=lambda s: s.quantile(0.75),
            )
            .reset_index()
        )
        band = (
            alt.Chart(weekly_band)
            .mark_area(opacity=0.25, color="#4c78a8")
            .encode(
                x=alt.X("week_ending:T", title="Week Ending"),
                y=alt.Y("p25:Q", title=chosen_feat),
                y2="p75:Q",
            )
        )
        med_line = (
            alt.Chart(weekly_band)
            .mark_line(color="#4c78a8", strokeWidth=2)
            .encode(
                x="week_ending:T",
                y="median:Q",
                tooltip=[
                    alt.Tooltip("week_ending:T", format="%Y-%m-%d"),
                    alt.Tooltip("median:Q", format=".4f"),
                    alt.Tooltip("p25:Q", format=".4f"),
                    alt.Tooltip("p75:Q", format=".4f"),
                ],
            )
        )
        cutoff_rule = (
            alt.Chart(pd.DataFrame({"cutoff": [pd.to_datetime(split["test_start_date"])]}))
            .mark_rule(color="#e45756", strokeDash=[5, 4], strokeWidth=2)
            .encode(x="cutoff:T")
        )
        st.altair_chart(
            (band + med_line + cutoff_rule).properties(
                title=f"Cross-Sectional Median & IQR Over Time (red dashed = Holdout start {split['test_start_date']})",
                height=300,
            ),
            width="stretch",
        )

    st.divider()
    st.markdown("#### Point-in-Time Macro Series (`macro_indicators` ⋈ `macro_series`)")
    macro_df = get_macro_history()
    if not macro_df.empty:
        series_ids = sorted(macro_df["series_id"].unique().tolist())
        m_cols = st.columns(len(series_ids))
        for col, sid in zip(m_cols, series_ids):
            grp = macro_df[macro_df["series_id"] == sid].sort_values("obs_date")
            latest_val = float(grp["value"].iloc[-1])
            prev_val = float(grp["value"].iloc[-21]) if len(grp) > 21 else float(grp["value"].iloc[0])
            col.metric(
                f"{grp['series_name'].iloc[0]} ({sid})",
                f"{latest_val:,.2f}",
                delta=f"{latest_val - prev_val:+,.2f} vs 21 obs ago",
                delta_color="off",
            )
