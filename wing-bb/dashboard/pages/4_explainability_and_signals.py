"""
4_explainability_and_signals.py — Global Importance, Per-Stock SHAP & Systematic Signals.

Connects trained model mechanics directly to live cross-sectional outputs:
  1. Holdout permutation importance + interactive per-stock SHAP feature attributions
  2. Systematic signal ranking (`fair_pe / pe_ratio - 1`), gating status, and disk audit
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

from analytics.valuation import shap_explanation
from ml_monitor import (
    build_signal_monitor_table,
    get_cached_bundle_and_scores,
    inspect_recent_signal_files,
    render_empty_data_guard,
    render_sidebar_controls,
)

st.set_page_config(page_title="Explainability & Signals — Wing B", layout="wide")
st.title("4. Explainability (SHAP) & Systematic Signals")
st.caption(
    "Inspect global holdout feature importance, local SHAP attributions for any ticker, "
    "and how fair-value upside translates into systematic JSON signals for Wing A."
)

render_empty_data_guard()
bundle, scored, pipeline = get_cached_bundle_and_scores()
render_sidebar_controls(bundle)

sig_table = build_signal_monitor_table(scored)

tab_shap, tab_signals = st.tabs(
    [
        "Feature Importance & Per-Stock SHAP",
        "Systematic Signal Gate & Output Files",
    ]
)

# ── Tab 1: Global Permutation Importance & Local SHAP ────────────────────────
with tab_shap:
    col_glob, col_loc = st.columns([1.0, 1.35])

    with col_glob:
        st.markdown("#### Global Holdout Permutation Importance")
        st.caption(
            "Increase in holdout Log-P/E MAE when a feature is randomly shuffled "
            "(10 repeats on unseen test weeks)."
        )
        imp_df: pd.DataFrame = bundle["importance_df"].copy()
        imp_df["direction"] = np.where(imp_df["importance"] >= 0, "Helpful", "Noise / ≤0")
        imp_chart = (
            alt.Chart(imp_df)
            .mark_bar(cornerRadiusEnd=3)
            .encode(
                x=alt.X("importance:Q", title="Δ Holdout Log-P/E MAE when shuffled"),
                y=alt.Y("feature:N", sort="-x", title=None),
                color=alt.Color(
                    "direction:N",
                    legend=None,
                    scale=alt.Scale(domain=["Helpful", "Noise / ≤0"], range=["#2a9d8f", "#adb5bd"]),
                ),
                tooltip=["feature:N", alt.Tooltip("importance:Q", format=".4f")],
            )
            .properties(height=280)
        )
        st.altair_chart(imp_chart, width="stretch")

    with col_loc:
        st.markdown("#### Per-Stock SHAP Fair-Value Attribution")
        tickers_sorted = scored["ticker"].tolist()
        picked = st.selectbox("Select stock to explain", options=tickers_sorted, index=0)

        row_sig = sig_table[sig_table["ticker"] == picked].iloc[0]
        s1, s2, s3, s4 = st.columns(4)
        mkt_pe = row_sig.get("pe_ratio")
        fair_pe = row_sig.get("fair_pe")
        upside = row_sig.get("upside")
        sig_val = row_sig.get("signal")

        s1.metric("Market P/E", f"{mkt_pe:.1f}x" if pd.notna(mkt_pe) else "N/A (EPS ≤ 0)")
        s2.metric("Model Fair P/E", f"{fair_pe:.1f}x" if pd.notna(fair_pe) else "—")
        s3.metric("Implied Upside", f"{upside:+.1%}" if pd.notna(upside) else "Undefined")
        s4.metric("Ranked Signal", f"{sig_val:+.3f}" if pd.notna(sig_val) else "Excluded")

        try:
            shap_df = shap_explanation(pipeline, scored, picked)
            shap_df["impact"] = np.where(
                shap_df["shap_value"] >= 0, "Raises Fair Log-P/E", "Lowers Fair Log-P/E"
            )
            shap_chart = (
                alt.Chart(shap_df)
                .mark_bar(cornerRadiusEnd=3)
                .encode(
                    x=alt.X("shap_value:Q", title="SHAP Contribution to Predicted Log Fair P/E"),
                    y=alt.Y("feature:N", sort=shap_df["feature"].tolist(), title=None),
                    color=alt.Color(
                        "impact:N",
                        title="Effect",
                        scale=alt.Scale(
                            domain=["Raises Fair Log-P/E", "Lowers Fair Log-P/E"],
                            range=["#2a9d8f", "#e76f51"],
                        ),
                    ),
                    tooltip=["feature:N", alt.Tooltip("shap_value:Q", format="+.4f")],
                )
                .properties(height=230)
            )
            st.altair_chart(shap_chart, width="stretch")
        except ImportError:
            st.info("Install `shap` to render local SHAP attributions.")

    # Show raw feature values for the picked ticker vs universe median
    st.markdown(f"#### `{picked}` Input Feature Values vs Current Universe Median")
    best_feats: list[str] = bundle["best_features"]
    stock_row = scored[scored["ticker"] == picked].iloc[0]
    comp_rows = []
    for feat in best_feats:
        val = stock_row.get(feat)
        if feat == "sector":
            comp_rows.append(
                {"feature": feat, "stock_value": str(val), "universe_median": "categorical (one-hot)"}
            )
        else:
            med = pd.to_numeric(scored[feat], errors="coerce").median()
            comp_rows.append(
                {
                    "feature": feat,
                    "stock_value": f"{float(val):.4f}" if pd.notna(val) else "NULL (median-imputed)",
                    "universe_median": f"{float(med):.4f}" if pd.notna(med) else "—",
                }
            )
    st.dataframe(pd.DataFrame(comp_rows), width="stretch", hide_index=True)

# ── Tab 2: Systematic Signal Gate & Disk Audit ───────────────────────────────
with tab_signals:
    n_long = int((sig_table["gate_status"] == "ACTIONABLE LONG").sum())
    n_short = int((sig_table["gate_status"] == "ACTIONABLE SHORT").sum())
    n_filt = int(sig_table["gate_status"].str.startswith("FILTERED").sum())
    n_excl = int(sig_table["gate_status"].str.startswith("EXCLUDED").sum())

    g1, g2, g3, g4 = st.columns(4)
    g1.metric("Actionable Longs", n_long)
    g2.metric("Actionable Shorts", n_short)
    g3.metric("Filtered (Weak / Low Conf)", n_filt)
    g4.metric("Excluded (No Positive EPS)", n_excl)

    valid_plot = sig_table[sig_table["signal"].notna()].copy()
    if not valid_plot.empty:
        sig_chart = (
            alt.Chart(valid_plot)
            .mark_bar(cornerRadiusEnd=3)
            .encode(
                x=alt.X("signal:Q", scale=alt.Scale(domain=[-1.0, 1.0]), title="Cross-Sectional Signal [-1, +1]"),
                y=alt.Y("ticker:N", sort="-x", title=None),
                color=alt.Color(
                    "gate_status:N",
                    title="Gate Outcome",
                    scale=alt.Scale(
                        domain=[
                            "ACTIONABLE LONG",
                            "ACTIONABLE SHORT",
                            "FILTERED: Below strength/confidence gate",
                        ],
                        range=["#2a9d8f", "#e76f51", "#adb5bd"],
                    ),
                ),
                tooltip=[
                    "ticker:N",
                    "sector:N",
                    alt.Tooltip("pe_ratio:Q", format=".1f"),
                    alt.Tooltip("fair_pe:Q", format=".1f"),
                    alt.Tooltip("upside:Q", format="+.1%"),
                    alt.Tooltip("signal:Q", format="+.3f"),
                    alt.Tooltip("confidence:Q", format=".2f"),
                    "target_qty:Q",
                    "gate_status:N",
                ],
            )
            .properties(title="Cross-Sectional Systematic Signal Ranking", height=320)
        )
        st.altair_chart(sig_chart, width="stretch")

    st.markdown("#### Full 16-Stock Scoring & Gate Table")
    st.dataframe(
        sig_table.style.format(
            {
                "pe_ratio": "{:.1f}",
                "fair_pe": "{:.1f}",
                "upside": "{:+.1%}",
                "signal": "{:+.3f}",
                "confidence": "{:.2f}",
            },
            na_rep="—",
        ),
        width="stretch",
        hide_index=True,
    )

    st.divider()
    st.markdown("#### Emitted JSON Signal Files on Disk (`signals/model/*.json`)")
    recent_files = inspect_recent_signal_files(limit=25)
    if recent_files.empty:
        st.info(
            "No signal JSON files found in `LOCAL_SIGNAL_DIR/signals/model/` yet. "
            "Click **Emit Signals** in the left sidebar or run `python run_score.py`."
        )
    else:
        st.dataframe(
            recent_files.style.format(
                {"signal": "{:+.4f}", "confidence": "{:.4f}", "age_s": "{:.1f}s"}
            ),
            width="stretch",
            hide_index=True,
        )
