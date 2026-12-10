"""Hermetic CI/CD fixtures for Wing B (`wing-bb/tests/`).

Why this exists:
In CI/CD (GitHub Actions, GitLab CI, fresh containers), git-ignored local
artifacts (`wing_b_local.db`, `data/models/valuation_bundle.joblib`, `.env`,
`signals_out/`) do NOT exist, and deterministic tests must not hit live external
APIs (Yahoo Finance, SEC EDGAR, FRED).

`pytest_configure` points `DATABASE_URL`, `MODEL_CACHE_DIR`, and
`LOCAL_SIGNAL_DIR` at an isolated temporary directory BEFORE any `wing-bb`
module imports `common.config` or `common.db`. This guarantees:
  1. Tests pass on a brand-new, empty CI checkout with zero network calls.
  2. Running `pytest` locally never modifies the developer's `wing_b_local.db`
     or cached `valuation_bundle.joblib`.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

WING_B_ROOT = Path(__file__).resolve().parents[1]
if str(WING_B_ROOT) not in sys.path:
    sys.path.insert(0, str(WING_B_ROOT))

_CI_TEMP_ROOT: Path | None = None


def pytest_configure(config: pytest.Config) -> None:
    """Redirect DB, model cache, and signal output paths before imports run."""
    global _CI_TEMP_ROOT
    _CI_TEMP_ROOT = Path(tempfile.mkdtemp(prefix="wing_b_ci_"))
    db_file = _CI_TEMP_ROOT / "wing_b_ci.db"
    model_dir = _CI_TEMP_ROOT / "models"
    signal_dir = _CI_TEMP_ROOT / "signals_out"
    model_dir.mkdir(parents=True, exist_ok=True)
    signal_dir.mkdir(parents=True, exist_ok=True)

    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ["MODEL_CACHE_DIR"] = str(model_dir)
    os.environ["LOCAL_SIGNAL_DIR"] = str(signal_dir)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Clean up temporary CI artifacts when the test session exits."""
    global _CI_TEMP_ROOT
    if _CI_TEMP_ROOT is not None and _CI_TEMP_ROOT.exists():
        shutil.rmtree(_CI_TEMP_ROOT, ignore_errors=True)
        _CI_TEMP_ROOT = None


def build_ci_fixture_inputs() -> dict[str, pd.DataFrame]:
    """Generate deterministic multi-year CI fixture prices, SEC filings, and macro series.

    Covers 8 equities across 4 sectors plus SPY benchmark over ~4.5 years
    (~1,170 business days -> ~180 post-warmup weekly panel dates), with one
    recent negative-EPS ticker (`PFE`) to test negative-EPS filtering in
    `v_training_dataset` and `scoring/scorer.py`.
    """
    rng = np.random.default_rng(20261209)
    dates = pd.bdate_range("2021-01-04", "2025-06-27")
    n_days = len(dates)

    universe = [
        ("AAPL", "Technology", 145.0, 6.2),
        ("MSFT", "Technology", 260.0, 9.8),
        ("JNJ", "Healthcare", 160.0, 8.5),
        ("PFE", "Healthcare", 42.0, 2.4),
        ("JPM", "Financials", 140.0, 12.0),
        ("BAC", "Financials", 36.0, 3.1),
        ("XOM", "Energy", 78.0, 7.4),
        ("CVX", "Energy", 130.0, 10.5),
        ("SPY", "Benchmark", 390.0, 0.0),
    ]

    # Shared market factor so beta_252d and relative_momentum_6m are realistic
    market_rets = rng.normal(0.00035, 0.009, size=n_days)

    price_frames: list[pd.DataFrame] = []
    for ticker, sector, start_px, _base_eps in universe:
        if ticker == "SPY":
            rets = market_rets
        else:
            beta = rng.uniform(0.75, 1.35)
            idio = rng.normal(0.0001, 0.011, size=n_days)
            rets = beta * market_rets + idio

        close = start_px * np.cumprod(1.0 + rets)
        high = close * (1.0 + np.abs(rng.normal(0.0, 0.006, size=n_days)))
        low = close * (1.0 - np.abs(rng.normal(0.0, 0.006, size=n_days)))
        open_px = (high + low) / 2.0
        vol = rng.integers(5_000_000, 45_000_000, size=n_days)

        price_frames.append(
            pd.DataFrame(
                {
                    "trade_date": dates,
                    "ticker": ticker,
                    "sector": sector,
                    "open": np.round(open_px, 4),
                    "high": np.round(high, 4),
                    "low": np.round(low, 4),
                    "close": np.round(close, 4),
                    "adj_close": np.round(close, 4),
                    "volume": vol,
                    "dividends": 0.0,
                    "stock_splits": 0.0,
                }
            )
        )
    raw_prices = pd.concat(price_frames, ignore_index=True)

    # Quarterly SEC fundamentals with realistic 35-day filing lag (available_date > period_end)
    q_ends = pd.date_range("2020-03-31", "2025-03-31", freq="QE")
    sec_rows: list[dict[str, Any]] = []
    for ticker, sector, _px, base_eps in universe:
        if ticker == "SPY":
            continue
        for q_idx, p_end in enumerate(q_ends):
            growth = 0.04 + 0.03 * np.sin(q_idx / 2.0) + float(rng.normal(0.0, 0.015))
            margin = 0.18 + float(rng.normal(0.0, 0.02))
            ttm_eps = base_eps * (1.0 + 0.02 * q_idx + float(rng.normal(0.0, 0.04)))
            # Make PFE's latest two quarters negative EPS to test exclusion rules
            if ticker == "PFE" and q_idx >= len(q_ends) - 2:
                ttm_eps = -1.25

            sec_rows.append(
                {
                    "ticker": ticker,
                    "sector": sector,
                    "period_end": p_end,
                    "available_date": p_end + pd.Timedelta(days=35),
                    "availability_method": "sec_filing_date_plus_1d",
                    "net_income_q": round(ttm_eps * 250_000_000, 2),
                    "diluted_eps_q": round(ttm_eps / 4.0, 4),
                    "total_assets": 150_000_000_000.0,
                    "rev_growth": round(growth, 4),
                    "margin": round(margin, 4),
                    "ttm_eps": round(ttm_eps, 4),
                }
            )
    raw_sec = pd.DataFrame(sec_rows)

    # Monthly FRED/ALFRED macro observations (2019-06 -> 2025-06 for 12m CPI lag)
    m_dates = pd.date_range("2019-06-01", "2025-06-01", freq="MS")
    macro_rows: list[dict[str, Any]] = []
    for m_idx, obs_dt in enumerate(m_dates):
        avail_dt = obs_dt + pd.Timedelta(days=14)
        macro_rows.extend(
            [
                {
                    "obs_date": obs_dt,
                    "available_date": obs_dt + pd.Timedelta(days=1),
                    "series_id": "DGS10",
                    "series_name": "10Y Treasury yield (%)",
                    "value": round(1.8 + 0.035 * m_idx + 0.15 * np.sin(m_idx / 4.0), 4),
                },
                {
                    "obs_date": obs_dt,
                    "available_date": avail_dt,
                    "series_id": "CPIAUCSL",
                    "series_name": "CPI (index)",
                    "value": round(255.0 * ((1.0 + 0.0025) ** m_idx), 4),
                },
                {
                    "obs_date": obs_dt,
                    "available_date": avail_dt,
                    "series_id": "UNRATE",
                    "series_name": "Unemployment rate (%)",
                    "value": round(3.7 + 0.4 * np.cos(m_idx / 6.0), 4),
                },
                {
                    "obs_date": obs_dt,
                    "available_date": obs_dt + pd.Timedelta(days=1),
                    "series_id": "VIXCLS",
                    "series_name": "VIX (volatility index)",
                    "value": round(18.0 + 4.0 * np.sin(m_idx / 3.0), 4),
                },
            ]
        )
    raw_macro = pd.DataFrame(macro_rows)

    return {"prices": raw_prices, "sec": raw_sec, "macro": raw_macro}


@pytest.fixture(scope="session")
def ci_fixture_frames() -> dict[str, pd.DataFrame]:
    return build_ci_fixture_inputs()


@pytest.fixture(scope="session")
def seeded_wing_b_db(ci_fixture_frames: dict[str, pd.DataFrame]) -> dict[str, Any]:
    """Populate the isolated CI SQLite DB via the real Wing B ETL pipeline once per session."""
    from analytics.valuation import train_and_evaluate
    from common.db import engine
    from etl.pipeline import (
        build_business_fundamentals,
        build_market_behaviour,
        build_weekly_market,
        clean_and_feature,
        load_to_db,
    )

    clean_prices = clean_and_feature(ci_fixture_frames["prices"])
    market_daily = build_market_behaviour(ci_fixture_frames["prices"], benchmark_ticker="SPY")
    weekly_market = build_weekly_market(market_daily)
    sec_clean = build_business_fundamentals(ci_fixture_frames["sec"])

    load_to_db(
        clean_prices=clean_prices,
        weekly_market=weekly_market,
        sec_clean=sec_clean,
        macro_raw=ci_fixture_frames["macro"],
    )

    bundle = train_and_evaluate(force_retrain=True)
    return {"engine": engine, "bundle": bundle}
