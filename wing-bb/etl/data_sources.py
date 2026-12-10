"""
data_sources.py — fetches raw market, SEC fundamental, and macro data.

Upgraded from the point-in-time feature pipeline:
- Prices: yfinance daily OHLCV + corporate actions (auto_adjust=False)
  for SECTOR_UNIVERSE plus SPY benchmark.
- Fundamentals: SEC EDGAR Company Facts XBRL API with filing-date
  availability (available_date = filed + 1 day), Q4 derivation from
  annual filings, and gap-safe rolling TTM metrics.
- Macro: FRED / ALFRED first-release vintage dates for revised series
  (CPIAUCSL, UNRATE) and next-business-day availability for daily
  market series (DGS10, VIXCLS).
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

from common.config import (
    BENCHMARK_TICKER,
    FRED_API_KEY,
    FRED_SERIES,
    HISTORY_PERIOD,
    SEC_CACHE_DIR,
    SEC_USER_AGENT,
    SECTOR_UNIVERSE,
    WARMUP_START,
)

logger = logging.getLogger(__name__)

# ─── Prices (yfinance) ────────────────────────────────────────────────────────

PRICE_COLUMNS = [
    "trade_date",
    "ticker",
    "sector",
    "open",
    "high",
    "low",
    "close",
    "adj_close",
    "volume",
    "dividends",
    "stock_splits",
]


def _normalise_yfinance_history(
    hist: pd.DataFrame, ticker: str, sector: str
) -> pd.DataFrame:
    """Convert one yfinance history response into a consistent long-format frame."""
    if hist is None or hist.empty:
        return pd.DataFrame()

    out = hist.copy()
    idx = pd.to_datetime(out.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    out["trade_date"] = idx.normalize()
    out = out.reset_index(drop=True)

    rename = {
        "Open": "open",
        "High": "high",
        "Low": "low",
        "Close": "close",
        "Adj Close": "adj_close",
        "Volume": "volume",
        "Dividends": "dividends",
        "Stock Splits": "stock_splits",
    }
    out = out.rename(columns=rename)

    missing_price_cols = {"close", "adj_close"}.difference(out.columns)
    if missing_price_cols:
        raise ValueError(
            f"yfinance response for {ticker} is missing required columns {sorted(missing_price_cols)}; "
            "refusing to substitute unadjusted Close for Adj Close."
        )

    for col in ("open", "high", "low", "close", "adj_close", "volume", "dividends", "stock_splits"):
        if col not in out.columns:
            out[col] = np.nan

    out["ticker"] = ticker
    out["sector"] = sector
    return out[PRICE_COLUMNS]


def fetch_prices(
    period: str | None = None,
    include_benchmark: bool = True,
) -> pd.DataFrame:
    """Download daily OHLCV/action data for the configured universe and SPY.

    ``auto_adjust=False`` deliberately retains both Close and Adj Close:
    - Close is used for price-based P/E construction.
    - Adj Close is used for benchmark total-return features.
    - OHLC is used for ATR.
    """
    try:
        import yfinance as yf
    except ImportError as exc:
        raise ImportError(
            "Install yfinance to download price data: pip install yfinance"
        ) from exc

    selected_period = period or HISTORY_PERIOD or "10y"
    frames: list[pd.DataFrame] = []
    failed_tickers: list[str] = []

    universe: list[tuple[str, str]] = [
        (ticker, sector)
        for sector, symbols in SECTOR_UNIVERSE.items()
        for ticker in symbols
    ]
    if include_benchmark and all(t != BENCHMARK_TICKER for t, _ in universe):
        universe.append((BENCHMARK_TICKER, "Benchmark"))

    for ticker, sector in universe:
        try:
            hist = yf.Ticker(ticker).history(
                period=selected_period,
                interval="1d",
                auto_adjust=False,
                actions=True,
                repair=True,
            )
            frame = _normalise_yfinance_history(hist, ticker, sector)
            if frame.empty:
                failed_tickers.append(f"{ticker} (empty history)")
                continue
            frames.append(frame)
        except Exception as exc:
            failed_tickers.append(f"{ticker} ({exc})")

    if failed_tickers or not frames:
        raise RuntimeError(
            "fetch_prices(): failed to retrieve complete live price history; "
            f"problem tickers: {failed_tickers}"
        )

    prices = pd.concat(frames, ignore_index=True)
    prices = prices.sort_values(["ticker", "trade_date"]).reset_index(drop=True)
    return prices


# ─── SEC EDGAR Quarterly Fundamentals ─────────────────────────────────────────

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"

FLOW_TAGS: dict[str, tuple[str, ...]] = {
    "revenue_q": (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
    ),
    "net_income_q": (
        "NetIncomeLoss",
        "ProfitLoss",
    ),
    "diluted_eps_q": (
        "EarningsPerShareDiluted",
    ),
}

INSTANT_TAGS: dict[str, tuple[str, ...]] = {
    "total_assets": ("Assets",),
}

SEC_OUTPUT_COLUMNS = [
    "ticker",
    "sector",
    "period_end",
    "available_date",
    "availability_method",
    "net_income_q",
    "diluted_eps_q",
    "total_assets",
    "rev_growth",
    "margin",
    "ttm_eps",
]


def _sec_headers() -> dict[str, str]:
    """Create SEC-compliant request headers."""
    return {
        "User-Agent": SEC_USER_AGENT.strip(),
        "Accept-Encoding": "gzip, deflate",
    }


def _get_json(
    url: str,
    headers: dict[str, str],
    cache_path: Path | None = None,
    cache_ttl_hours: int = 24,
) -> dict[str, Any]:
    """Get JSON from SEC, using a short-lived local cache when available."""
    if cache_path is not None and cache_path.exists():
        cache_age_hours = (time.time() - cache_path.stat().st_mtime) / 3600.0
        if cache_age_hours <= cache_ttl_hours:
            with cache_path.open("r", encoding="utf-8") as handle:
                return json.load(handle)

    response = requests.get(url, headers=headers, timeout=45)
    response.raise_for_status()
    payload = response.json()

    if cache_path is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with cache_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle)

    return payload


def _ticker_cik_map(headers: dict[str, str], cache_dir: Path) -> dict[str, str]:
    """Return a mapping from ticker symbol to zero-padded SEC CIK."""
    payload = _get_json(
        SEC_TICKERS_URL,
        headers=headers,
        cache_path=cache_dir / "company_tickers.json",
    )

    mapping: dict[str, str] = {}
    values = payload.values() if isinstance(payload, dict) else payload

    for item in values:
        ticker = str(item.get("ticker", "")).upper()
        cik = item.get("cik_str")
        if ticker and cik is not None:
            mapping[ticker] = f"{int(cik):010d}"

    return mapping


def _unit_records(
    companyfacts: dict[str, Any],
    tags: tuple[str, ...],
    preferred_units: tuple[str, ...],
) -> pd.DataFrame:
    """Collect records for all supported US-GAAP tags."""
    us_gaap = companyfacts.get("facts", {}).get("us-gaap", {})
    frames: list[pd.DataFrame] = []

    for tag in tags:
        concept = us_gaap.get(tag)
        if not concept:
            continue

        units = concept.get("units", {})
        selected_unit = next(
            (unit for unit in preferred_units if unit in units),
            None,
        )
        if selected_unit is None:
            continue

        frame = pd.DataFrame(units[selected_unit])
        if not frame.empty:
            frame["selected_tag"] = tag
            frames.append(frame)

    if not frames:
        return pd.DataFrame()

    return pd.concat(frames, ignore_index=True)


def _prepare_fact_rows(frame: pd.DataFrame, duration: bool) -> pd.DataFrame:
    """Convert SEC fact rows into clean dates and numeric values."""
    if frame.empty:
        return frame.copy()

    out = frame.copy()

    for column in ("filed", "end"):
        if column not in out.columns:
            return pd.DataFrame()
        out[column] = pd.to_datetime(out[column], errors="coerce")

    if duration:
        if "start" not in out.columns:
            return pd.DataFrame()
        out["start"] = pd.to_datetime(out["start"], errors="coerce")
        out["duration_days"] = (out["end"] - out["start"]).dt.days
    else:
        out["duration_days"] = np.nan

    out["val"] = pd.to_numeric(out.get("val"), errors="coerce")
    out = out.dropna(subset=["filed", "end", "val"])

    if "form" in out.columns:
        out = out[out["form"].isin(["10-Q", "10-K"])].copy()

    return out


def _derive_q4_from_annual(
    quarterly: pd.DataFrame,
    all_rows: pd.DataFrame,
) -> pd.DataFrame:
    """Derive Q4 = annual FY value - standalone Q1, Q2, and Q3 values."""
    required = {"fp", "fy", "duration_days"}
    if all_rows.empty or not required.issubset(all_rows.columns):
        return quarterly

    annual = all_rows.loc[
        all_rows["duration_days"].between(320, 400)
        & (all_rows["fp"] == "FY")
    ].copy()

    if annual.empty:
        return quarterly

    qrows = quarterly.copy()

    annual_keys = annual[["fy", "end"]].drop_duplicates()
    for _, annual_key in annual_keys.iterrows():
        match = (qrows["fy"] == annual_key["fy"]) & (qrows["end"] == annual_key["end"])
        qrows.loc[match, "fp"] = "Q4"

    derived: list[dict[str, Any]] = []
    for _, annual_row in annual.sort_values("filed").iterrows():
        fiscal_year = annual_row.get("fy")

        already_has_q4 = (
            (qrows["fy"] == fiscal_year) & (qrows["fp"] == "Q4")
        ).any()
        if already_has_q4:
            continue

        q_for_year = qrows.loc[
            (qrows["fy"] == fiscal_year) & qrows["fp"].isin(["Q1", "Q2", "Q3"])
        ]
        if q_for_year["fp"].nunique() < 3:
            continue

        quarterly_sum = float(q_for_year["value"].sum())
        annual_value = float(annual_row["val"])

        derived.append(
            {
                "period_end": annual_row["end"],
                "available_date": annual_row["filed"],
                "value": annual_value - quarterly_sum,
                "fy": fiscal_year,
                "fp": "Q4",
            }
        )

    if derived:
        qrows = pd.concat([qrows, pd.DataFrame(derived)], ignore_index=True)

    return qrows


def _extract_quarter_flow(
    companyfacts: dict[str, Any],
    tags: tuple[str, ...],
    per_share: bool = False,
) -> pd.DataFrame:
    """Extract standalone quarterly duration values and derive Q4 if possible."""
    units = (
        ("USD/shares", "USD / shares", "USD per shares", "USD-per-shares")
        if per_share
        else ("USD",)
    )

    raw = _unit_records(companyfacts, tags, units)
    rows = _prepare_fact_rows(raw, duration=True)

    if rows.empty:
        return pd.DataFrame(columns=["period_end", "available_date", "value"])

    quarterly = rows.loc[rows["duration_days"].between(70, 110)].copy()
    if quarterly.empty:
        return pd.DataFrame(columns=["period_end", "available_date", "value"])

    if "fp" in quarterly.columns:
        quarterly = quarterly[
            quarterly["fp"].isin(["Q1", "Q2", "Q3", "Q4"]) | quarterly["fp"].isna()
        ].copy()

    keys = [col for col in ("fy", "fp", "end") if col in quarterly.columns] or ["end"]

    quarterly = quarterly.sort_values("filed").drop_duplicates(keys, keep="first")
    quarterly = quarterly.rename(columns={"val": "value"})
    quarterly["period_end"] = quarterly["end"]
    quarterly["available_date"] = quarterly["filed"]

    combined = _derive_q4_from_annual(quarterly, rows)
    combined = combined.sort_values("available_date").drop_duplicates(
        ["period_end"], keep="first"
    )
    return combined[["period_end", "available_date", "value"]]


def _extract_instant(
    companyfacts: dict[str, Any],
    tags: tuple[str, ...],
) -> pd.DataFrame:
    """Extract balance-sheet values measured at a point in time."""
    raw = _unit_records(companyfacts, tags, ("USD",))
    rows = _prepare_fact_rows(raw, duration=False)

    if rows.empty:
        return pd.DataFrame(columns=["period_end", "available_date", "value"])

    rows = rows.sort_values("filed").drop_duplicates(["end"], keep="first")
    rows["available_date"] = rows["filed"]
    rows["period_end"] = rows["end"]
    return rows[["period_end", "available_date", "val"]].rename(columns={"val": "value"})


def _build_one_company(
    ticker: str,
    sector: str,
    companyfacts: dict[str, Any],
) -> pd.DataFrame:
    """Build the compact point-in-time fundamentals table for one company."""
    base_columns = ["period_end", "available_date", "value"]
    frames: list[pd.DataFrame] = []

    for output_name, tags in FLOW_TAGS.items():
        frame = _extract_quarter_flow(
            companyfacts,
            tags,
            per_share=(output_name == "diluted_eps_q"),
        )
        if not frame.empty:
            frames.append(
                frame[base_columns].rename(
                    columns={
                        "value": output_name,
                        "available_date": f"available_{output_name}",
                    }
                )
            )

    for output_name, tags in INSTANT_TAGS.items():
        frame = _extract_instant(companyfacts, tags)
        if not frame.empty:
            frames.append(
                frame[base_columns].rename(
                    columns={
                        "value": output_name,
                        "available_date": f"available_{output_name}",
                    }
                )
            )

    if not frames:
        return pd.DataFrame(columns=SEC_OUTPUT_COLUMNS)

    result = frames[0]
    for frame in frames[1:]:
        result = result.merge(frame, on="period_end", how="outer")

    availability_columns = [
        col for col in result.columns if col.startswith("available_")
    ]
    result["available_date"] = result[availability_columns].max(axis=1) + pd.Timedelta(days=1)

    result["period_end"] = pd.to_datetime(result["period_end"])
    result["available_date"] = pd.to_datetime(result["available_date"])
    result["ticker"] = ticker.upper()
    result["sector"] = sector

    result = result.sort_values("period_end").reset_index(drop=True)

    # Split at gaps so rolling TTM never spans non-consecutive quarters.
    quarter_gap = result["period_end"].diff().dt.days
    consecutive_quarter = quarter_gap.between(70, 110)
    quarter_segment = (~consecutive_quarter).cumsum()

    for column in ("revenue_q", "net_income_q", "diluted_eps_q"):
        ttm_column = column.replace("_q", "_ttm")
        if column in result.columns:
            result[ttm_column] = result.groupby(quarter_segment)[column].transform(
                lambda values: values.rolling(window=4, min_periods=4).sum()
            )
        else:
            result[ttm_column] = np.nan

    result["revenue_growth_yoy"] = result.groupby(quarter_segment)["revenue_ttm"].transform(
        lambda values: values / values.shift(4) - 1.0
    )
    result["net_margin_ttm"] = result["net_income_ttm"] / result["revenue_ttm"]

    result["rev_growth"] = result["revenue_growth_yoy"]
    result["margin"] = result["net_margin_ttm"]
    result["ttm_eps"] = result["diluted_eps_ttm"]
    result["availability_method"] = "SEC_companyfacts_filed_date_plus_1_day"

    for column in SEC_OUTPUT_COLUMNS:
        if column not in result.columns:
            result[column] = np.nan

    return result[SEC_OUTPUT_COLUMNS].replace([np.inf, -np.inf], np.nan)


def fetch_sec_quarterly_fundamentals(
    universe: dict[str, list[str]] | None = None,
    cache_dir: str | Path | None = None,
) -> pd.DataFrame:
    """Fetch point-in-time SEC Company Facts for the sector/ticker universe."""
    target_universe = universe or SECTOR_UNIVERSE
    cache_path = Path(cache_dir or SEC_CACHE_DIR)
    headers = _sec_headers()

    try:
        ticker_map = _ticker_cik_map(headers, cache_path)
    except Exception as exc:
        raise RuntimeError(
            f"fetch_sec_quarterly_fundamentals(): failed to load SEC ticker map ({exc})"
        ) from exc

    results: list[pd.DataFrame] = []
    failed_tickers: list[str] = []
    for sector, tickers in target_universe.items():
        for raw_ticker in tickers:
            ticker = raw_ticker.upper()
            cik = ticker_map.get(ticker)
            if not cik:
                failed_tickers.append(f"{ticker} (missing SEC CIK)")
                continue

            company_url = SEC_FACTS_URL.format(cik=cik)
            company_cache = cache_path / f"CIK{cik}.json"

            try:
                companyfacts = _get_json(
                    company_url,
                    headers=headers,
                    cache_path=company_cache,
                )
                company_frame = _build_one_company(
                    ticker=ticker,
                    sector=sector,
                    companyfacts=companyfacts,
                )
                if not company_frame.empty:
                    results.append(company_frame)
                else:
                    failed_tickers.append(f"{ticker} (no supported US-GAAP XBRL facts)")
            except Exception as exc:
                failed_tickers.append(f"{ticker} ({exc})")

            time.sleep(0.15)  # Conservative SEC request pacing.

    if failed_tickers or not results:
        raise RuntimeError(
            "fetch_sec_quarterly_fundamentals(): failed to retrieve complete SEC XBRL facts; "
            f"problem tickers: {failed_tickers}"
        )

    output = pd.concat(results, ignore_index=True)
    output = output.sort_values(["ticker", "available_date"]).reset_index(drop=True)
    return output[SEC_OUTPUT_COLUMNS]


# ─── Macroeconomic Data (FRED / ALFRED) ───────────────────────────────────────

FRED_DAILY_SERIES = {"DGS10", "VIXCLS"}
_MACRO_EMPTY_COLS = ["series_id", "series_name", "observation_date", "available_date", "value"]


def _fetch_daily(fred: Any, series_id: str, name: str, start: pd.Timestamp) -> pd.DataFrame:
    s = fred.get_series(series_id, observation_start=start).dropna()
    if s.empty:
        return pd.DataFrame(columns=_MACRO_EMPTY_COLS)
    obs = pd.to_datetime(s.index)
    return pd.DataFrame(
        {
            "series_id": series_id,
            "series_name": name,
            "observation_date": obs,
            "available_date": obs + pd.offsets.BDay(1),
            "value": s.astype(float).to_numpy(),
        }
    )


def _fetch_first_release(fred: Any, series_id: str, name: str, start: pd.Timestamp) -> pd.DataFrame:
    df = fred.get_series_all_releases(series_id)
    if df is None or df.empty:
        return pd.DataFrame(columns=_MACRO_EMPTY_COLS)

    df = df.copy()
    df["date"] = pd.to_datetime(df["date"])
    df["realtime_start"] = pd.to_datetime(df["realtime_start"])
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df.dropna(subset=["value"])
    df = df[df["date"] >= start]
    if df.empty:
        return pd.DataFrame(columns=_MACRO_EMPTY_COLS)

    first = (
        df.sort_values(["date", "realtime_start"])
        .groupby("date", as_index=False)
        .first()
    )
    return pd.DataFrame(
        {
            "series_id": series_id,
            "series_name": name,
            "observation_date": first["date"],
            "available_date": first["realtime_start"],
            "value": first["value"].astype(float),
        }
    )


def fetch_macro(start_date: str | None = None) -> pd.DataFrame:
    """Fetch macro series with a point-in-time ``available_date`` for each observation.

    - Daily market series (DGS10, VIXCLS): available next business day.
    - Released series (CPIAUCSL, UNRATE): first-release vintage via ALFRED.
    """
    if not FRED_API_KEY or not FRED_API_KEY.strip():
        raise RuntimeError(
            "fetch_macro(): FRED_API_KEY is required in wing-bb/.env or environment; "
            "refusing to run with empty or fabricated macro indicators."
        )

    try:
        from fredapi import Fred
    except ImportError as exc:
        raise ImportError(
            "Install fredapi to download FRED/ALFRED macro data: pip install fredapi"
        ) from exc

    start = pd.to_datetime(start_date or WARMUP_START or "2014-01-01")
    fred = Fred(api_key=FRED_API_KEY.strip())

    frames: list[pd.DataFrame] = []
    failed_series: list[str] = []
    for series_id, series_name in FRED_SERIES.items():
        try:
            if series_id in FRED_DAILY_SERIES:
                out = _fetch_daily(fred, series_id, series_name, start)
            else:
                out = _fetch_first_release(fred, series_id, series_name, start)
        except Exception as exc:
            failed_series.append(f"{series_id} ({exc})")
            continue
        if out.empty:
            failed_series.append(f"{series_id} (empty series)")
            continue
        frames.append(out)

    if failed_series or not frames:
        raise RuntimeError(
            f"fetch_macro(): failed to retrieve complete FRED/ALFRED macro data: {failed_series}"
        )

    return (
        pd.concat(frames, ignore_index=True)
        .sort_values(["series_id", "available_date"])
        .reset_index(drop=True)
    )
