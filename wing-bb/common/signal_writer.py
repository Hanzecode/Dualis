"""
common/signal_writer.py — publishes systematic ML signals in the EXACT JSON
contract Wing A's ingestor.py expects.

Supports two deployment topologies:
  1. Cloud / split-EC2 mode (`SIGNALS_BUCKET` set): uploads each signal object
     to `s3://<SIGNALS_BUCKET>/signals/<source>/<SYMBOL>_<STAMP>_<UUID>.json`
     using the EC2 instance IAM role via boto3 (no long-lived AWS keys).
     Fails loudly if the S3 upload fails — never falls back silently to disk.
  2. Local / single-machine mode (`SIGNALS_BUCKET` unset): writes to
     `<LOCAL_SIGNAL_DIR>/signals/<source>/<SYMBOL>_<STAMP>_<UUID>.json`.

CONTRACT (must match ingestor.py exactly):
  {
    "symbol":          "AAPL",      # uppercase, must be in universe
    "signal":          0.73,        # float in [-1.0, +1.0]
    "confidence":      0.85,        # float in [0.0, 1.0]
    "target_qty":      500,         # int > 0
    "limit_price_bps": 0,           # int, 0 = market order
    "generated_at":    "2024-01-15T09:30:00Z"  # UTC ISO8601 with Z
  }
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# Default directory where signals are stored on local disk when SIGNALS_BUCKET is unset.
LOCAL_SIGNAL_DIR = os.getenv("LOCAL_SIGNAL_DIR", "signals_out")

_S3_CLIENT: Any = None


def _get_s3_client() -> Any:
    """Lazy-initialize a boto3 S3 client using the standard IAM credential chain."""
    global _S3_CLIENT
    if _S3_CLIENT is None:
        try:
            import boto3
        except ImportError as exc:
            raise ImportError(
                "SIGNALS_BUCKET is set, but boto3 is not installed. "
                "Install it with: pip install boto3"
            ) from exc
        region = (os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "").strip() or None
        _S3_CLIENT = boto3.client("s3", region_name=region)
    return _S3_CLIENT


def _iso_utc(dt: datetime | None = None) -> str:
    """Return a UTC ISO8601 string with the 'Z' suffix the ingestor
    parses. The ingestor does .replace('Z', '+00:00'), so 'Z' is
    exactly what it expects."""
    dt = dt or datetime.now(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def build_signal_dict(
    symbol: str,
    signal: float,
    confidence: float,
    target_qty: int,
    limit_price_bps: int = 0,
    generated_at: datetime | None = None,
) -> dict:
    """Assemble ONE signal dict in the ingestor's contract.

    Kept separate from the writing so it can be unit-tested and reused
    without touching disk or S3.
    """
    return {
        "symbol":          str(symbol).upper(),
        "signal":          round(float(signal), 4),
        "confidence":      round(float(confidence), 4),
        "target_qty":      int(target_qty),
        "limit_price_bps": int(limit_price_bps),
        "generated_at":    _iso_utc(generated_at),
    }


def write_signal(
    signal_dict: dict,
    source: str = "model",
    *,
    s3_client: Any = None,
) -> str:
    """Publish ONE signal to S3 (when SIGNALS_BUCKET is set) or local disk.

    source (default 'model') is encoded in the key/folder path, not
    the JSON body — the body must stay strictly on contract.

    Returns the S3 URI (`s3://bucket/key`) or local file path written.
    """
    symbol = signal_dict["symbol"]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    unique = uuid.uuid4().hex[:8]
    prefix = os.getenv("SIGNALS_PREFIX", "signals").strip("/") or "signals"
    file_rel = f"{prefix}/{source}/{symbol}_{stamp}_{unique}.json"

    body = json.dumps(signal_dict, indent=2)

    bucket = os.getenv("SIGNALS_BUCKET", "").strip()
    if bucket:
        client = s3_client if s3_client is not None else _get_s3_client()
        client.put_object(
            Bucket=bucket,
            Key=file_rel,
            Body=body.encode("utf-8"),
            ContentType="application/json",
        )
        return f"s3://{bucket}/{file_rel}"

    local_dir = os.getenv("LOCAL_SIGNAL_DIR", LOCAL_SIGNAL_DIR)
    local_path = Path(local_dir) / file_rel
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_text(body, encoding="utf-8")
    return str(local_path)


def write_signals(
    signal_dicts: list[dict],
    source: str = "model",
    *,
    s3_client: Any = None,
) -> list[str]:
    """Publish many signals at once. Returns the list of S3 URIs or local paths."""
    return [write_signal(s, source=source, s3_client=s3_client) for s in signal_dicts]
