"""scoring/scorer.py — convert valuation-model outputs into Wing A signals.

The valuation model estimates a fair P/E and calculates cross-sectional
upside. This module converts finite upside observations into signed signals
in [-1, 1], then passes them to the shared signal-writer contract.

Flow: valuation model -> rank valid upside -> contract dict -> signal writer.
The destination (local storage or S3) is controlled by common.signal_writer.
"""
from __future__ import annotations

import logging
from typing import Any

import numpy as np
import pandas as pd

from analytics.valuation import train_and_score
from common.signal_writer import build_signal_dict, write_signals

logger = logging.getLogger(__name__)

# Base position size when the cross-sectional signal has full strength.
BASE_QTY = 500

# Match the execution engine's signal acceptance rules: signals with absolute
# strength <= 0.1 or confidence < 0.5 are ignored by the engine, so do not
# write them as actionable orders.
MIN_SIGNAL_ABS = 0.1
MIN_CONFIDENCE = 0.5


def _rank_upside(upside: pd.Series) -> pd.Series:
    """Map valid upside values to a centred cross-sectional signal [-1, 1].

    Larger model-implied upside receives a more positive signal. The lowest
    value maps to -1 and the highest to +1. A single observation (or a set of
    tied observations) maps to zero because there is no relative ranking edge.
    """
    ranks = upside.rank(method="average", ascending=True)
    count = int(upside.notna().sum())

    if count <= 1:
        return pd.Series(0.0, index=upside.index, dtype=float)

    signals = 2.0 * (ranks - 1.0) / (count - 1.0) - 1.0
    return signals.clip(-1.0, 1.0).astype(float)


def score_universe() -> list[dict[str, Any]]:
    """Run the valuation model and create valid contract-format signals.

    Stocks with missing/non-finite upside are excluded. The 3NF scoring view
    deliberately includes stocks whose EPS is zero, negative or unavailable;
    the valuation layer leaves their upside undefined, so they must not be
    converted into buy/sell signals.
    """
    scored, _model = train_and_score()

    if scored is None or scored.empty:
        logger.warning("Valuation model returned no scoring rows; no signals created.")
        return []

    required = {"ticker", "upside"}
    missing = required.difference(scored.columns)
    if missing:
        raise ValueError(
            f"Valuation output is missing required columns: {sorted(missing)}"
        )

    # Convert to numeric and keep only valid stock/upside observations.
    upside = pd.to_numeric(scored["upside"], errors="coerce")
    valid_mask = (
        scored["ticker"].notna()
        & scored["ticker"].astype(str).str.strip().ne("")
        & upside.notna()
        & np.isfinite(upside)
    )

    valid = scored.loc[valid_mask, ["ticker"]].copy()
    valid["upside"] = upside.loc[valid_mask].astype(float)

    excluded = len(scored) - len(valid)
    if excluded:
        logger.info(
            "Excluded %d of %d stocks with missing/invalid ticker or upside.",
            excluded,
            len(scored),
        )

    if valid.empty:
        logger.warning("No stocks have a valid positive market P/E and finite upside.")
        return []

    # Centre the percentile ranking so the weakest relative valuation is
    # negative and the strongest relative valuation is positive.
    valid["signal"] = _rank_upside(valid["upside"])

    signals: list[dict[str, Any]] = []
    rejected = 0

    for row in valid.itertuples(index=False):
        signal = float(row.signal)

        # Higher absolute rank distance from the universe median means higher
        # confidence, bounded to the signal contract's [0, 1] range.
        confidence = float(0.30 + 0.65 * abs(signal))

        # Avoid publishing signals that the C++ execution engine will ignore.
        if abs(signal) <= MIN_SIGNAL_ABS or confidence < MIN_CONFIDENCE:
            rejected += 1
            continue

        target_qty = max(1, int(round(abs(signal) * BASE_QTY)))

        signals.append(
            build_signal_dict(
                symbol=str(row.ticker).strip().upper(),
                signal=signal,
                confidence=confidence,
                target_qty=target_qty,
                limit_price_bps=0,  # 0 means market order in the existing contract.
            )
        )

    if rejected:
        logger.info(
            "Skipped %d low-strength signals (|signal| <= %.2f or confidence < %.2f).",
            rejected,
            MIN_SIGNAL_ABS,
            MIN_CONFIDENCE,
        )

    return signals


def run() -> None:
    """Score the universe and write model signals through the shared writer."""
    print("[scorer] running valuation model...")
    signals = score_universe()

    if not signals:
        print("[scorer] no actionable signals to write.")
        return

    print(f"[scorer] writing {len(signals)} model signals...")
    paths = write_signals(signals, source="model")

    print(f"[scorer] done — {len(paths)} signals written.")
    for path in paths[:3]:
        print(f"  e.g. {path}")

