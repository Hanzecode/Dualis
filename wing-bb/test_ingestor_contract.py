"""
test_ingestor_contract.py — proves the systematic ML scorer emits signals that
PASS Wing A's ingestor validation.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from common.config import SECTOR_UNIVERSE
from scoring.scorer import score_universe

UNIVERSE = {t for ts in SECTOR_UNIVERSE.values() for t in ts}
MIN_SIGNAL_STRENGTH = 0.05
MIN_CONFIDENCE = 0.25
MAX_AGE_S = 3600


def validate(data: dict) -> tuple[bool, str]:
    """Mirror of ingestor._validate — returns (ok, reason)."""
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
    try:
        symbol = str(data["symbol"]).upper()
        signal = float(data["signal"])
        confidence = float(data["confidence"])
        target_qty = int(data["target_qty"])
        int(data["limit_price_bps"])
        generated_at = datetime.fromisoformat(
            data["generated_at"].replace("Z", "+00:00")
        )
    except (ValueError, TypeError) as e:
        return False, f"type error: {e}"
    if not (-1.0 <= signal <= 1.0):
        return False, f"signal out of range: {signal}"
    if not (0.0 <= confidence <= 1.0):
        return False, f"confidence out of range: {confidence}"
    if target_qty <= 0:
        return False, "target_qty <= 0"
    if symbol not in UNIVERSE:
        return False, f"{symbol} not in universe"
    age = (datetime.now(timezone.utc) - generated_at).total_seconds()
    if age > MAX_AGE_S:
        return False, f"stale: {age:.0f}s"
    if abs(signal) < MIN_SIGNAL_STRENGTH:
        return False, f"too weak: {signal}"
    if confidence < MIN_CONFIDENCE:
        return False, f"low confidence: {confidence}"
    return True, "OK"


def test_ml_model_signals_pass_ingestor_contract():
    model_signals = score_universe()
    assert len(model_signals) > 0, "Expected at least one actionable ML signal"
    for s in model_signals:
        ok, reason = validate(s)
        assert ok, f"Signal for {s.get('symbol')} failed contract: {reason}"


if __name__ == "__main__":
    print("=" * 60)
    print("CONTRACT CHECK — Systematic ML model signals")
    print("=" * 60)
    signals = score_universe()
    passed = 0
    for sig in signals:
        ok, reason = validate(sig)
        flag = "PASS" if ok else f"FAIL ({reason})"
        if ok:
            passed += 1
        print(
            f"  {sig['symbol']:6} signal={sig['signal']:+.3f} "
            f"conf={sig['confidence']:.2f} qty={sig['target_qty']:3d}  {flag}"
        )
    print(f"\n  {passed}/{len(signals)} model signals passed validation")
    if signals:
        print("\nSample JSON:")
        print(json.dumps(signals[0], indent=2))
