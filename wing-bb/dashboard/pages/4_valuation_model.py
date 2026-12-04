"""
4_valuation_model.py — the ML fair-value estimate, with CV metrics & SHAP receipts.

WHAT THE ANALYST SEES:
- Winning model & feature experiment from date-grouped TimeSeriesSplit CV
- Holdout test performance (log-P/E and original P/E scale)
- Every stock ranked by 'upside' vs. model fair P/E
- Per-stock SHAP feature breakdown + global permutation importance
"""

import sys
from pathlib import Path
sys.path.append(str(Path(__file__).resolve().parents[2]))

import streamlit as st

from analytics.valuation import (
    shap_explanation,
    train_and_evaluate,
    train_and_score,
)

st.title("Valuation model")


@st.cache_resource
def get_model():
    bundle = train_and_evaluate()
    scored, model = train_and_score()
    return bundle, scored, model


bundle, scored, model = get_model()

# ── Model selection & holdout summary ──────────────────────────────
st.subheader("Model selection & holdout evaluation")
m1, m2, m3, m4 = st.columns(4)
test_metrics = bundle["test_metrics"]
with m1:
    st.metric("Winning model", bundle["best_model_name"])
with m2:
    st.metric("Feature set", bundle["best_experiment"])
with m3:
    st.metric("Test Log MAE", f"{test_metrics['mae_log']:.4f}")
with m4:
    st.metric("Test P/E MAE", f"{test_metrics['mae_pe']:.2f}")

st.caption(
    f"Selected features: {', '.join(bundle['best_features'])} | "
    f"CV MAE (log P/E): {bundle['best_cv_mae']:.4f} | "
    f"Holdout Log RMSE: {test_metrics['rmse_log']:.4f}, Log R²: {test_metrics['r2_log']:.4f}"
)

st.divider()

# ── The ranking table ──────────────────────────────────────────────
st.subheader("Upside vs model fair value")
st.dataframe(
    scored[["ticker", "sector", "pe_ratio", "fair_pe", "upside"]]
        .style.format({
            "pe_ratio": "{:.1f}",
            "fair_pe":  "{:.1f}",
            "upside":   "{:+.1%}",
        })
        .bar(subset=["upside"], align="zero", color=["#c33", "#2a7"]),
    use_container_width=True,
)

st.caption(
    "upside = fair_pe / actual_pe − 1. Positive means the stock trades "
    "BELOW what its fundamentals/market regime justify according to the model."
)

st.divider()

# ── SHAP: explain one stock ────────────────────────────────────────
st.subheader("Why? — SHAP breakdown for one stock")
ticker = st.selectbox("Pick a stock", scored["ticker"].tolist())

try:
    shap_df = shap_explanation(model, scored, ticker)
    st.bar_chart(shap_df.set_index("feature")["shap_value"])
    st.caption(
        "Positive bars pushed this stock's log fair P/E ABOVE the average "
        "stock's; negative bars pulled it below."
    )
except ImportError:
    st.info("Install the 'shap' package to see per-stock explanations: pip install shap")

# ── Diagnostics expander (CV grid & permutation importance) ────────
with st.expander("Cross-validation comparison & permutation importance"):
    col_cv, col_imp = st.columns(2)
    with col_cv:
        st.markdown("**Walk-forward CV results (log P/E MAE)**")
        st.dataframe(
            bundle["cv_results"][["experiment", "model", "mean_cv_mae", "std_cv_mae"]]
            .style.format({"mean_cv_mae": "{:.4f}", "std_cv_mae": "{:.4f}"}),
            use_container_width=True,
        )
    with col_imp:
        st.markdown("**Holdout permutation importance**")
        st.bar_chart(bundle["importance_df"].set_index("feature")["importance"])
