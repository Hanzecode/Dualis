"""
pipeline.py — Polars + domain-table ETL pipeline.

Architecture split (Database vs. Python):
- Python ETL extracts raw sources (yfinance, SEC Company Facts, FRED/ALFRED),
  cleans prices with Polars, computes rolling time-series window features
  (`weekly_market`), and loads clean, normalized domain tables into the DB:
    1. sector_prices     (daily cleaned prices for dashboard)
    2. weekly_market     (weekly equity momentum/volatility/drawdown/ATR/beta)
    3. sec_fundamentals  (quarterly SEC filings with point-in-time available_date)
    4. macro_indicators  (FRED/ALFRED macro series with first-release available_date)
- SQL Views (`common/views.sql`) handle all point-in-time joins, macro YoY
  calculations, target construction (`pe_ratio`, `log_pe`), filtering, and
  model/dashboard projections (`v_training_dataset`, `v_scoring_universe`,
  `sector_fundamentals`).
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import polars as pl

from common.config import BENCHMARK_TICKER, WARMUP_START
from common.db import drop_views, engine, init_tables, init_views
from etl.data_sources import (
    fetch_macro,
    fetch_prices,
    fetch_sec_quarterly_fundamentals,
)

MARKET_FEATURE_COLUMNS = [
    "momentum_1m",
    "momentum_3m",
    "momentum_6m",
    "momentum_12m",
    "volatility_20d",
    "volatility_60d",
    "max_drawdown_60d",
    "log_avg_dollar_volume_20d",
    "volume_ratio_20d",
    "atr_pct_14d",
    "beta_252d",
    "relative_momentum_6m",
]

BUSINESS_FEATURE_COLUMNS = [
    "revenue_growth_yoy",
    "gross_margin_ttm",
    "operating_margin_ttm",
    "net_margin_ttm",
    "fcf_margin_ttm",
    "debt_to_equity",
    "current_ratio",
    "rev_growth",
    "margin",
    "ttm_eps",
]


def clean_and_feature(prices_pd: pd.DataFrame) -> pl.DataFrame:
    """Clean raw equity prices and add daily_ret using Polars lazy execution."""
    prices_pd = prices_pd.copy()
    prices_pd["trade_date"] = pd.to_datetime(prices_pd["trade_date"])
    # Exclude SPY benchmark from the sector_prices dashboard table.
    prices_pd = prices_pd[prices_pd["ticker"] != BENCHMARK_TICKER]
    df = pl.from_pandas(prices_pd[["trade_date", "ticker", "sector", "close", "volume"]])

    df = (
        df.lazy()
        .filter(pl.col("close") > 0)
        .filter(pl.col("volume") >= 0)
        .unique(subset=["trade_date", "ticker"])
        .sort(["ticker", "trade_date"])
        .with_columns(
            (pl.col("close").pct_change().over("ticker")).alias("daily_ret")
        )
        .with_columns(pl.col("daily_ret").fill_null(0.0))
        .collect()
    )
    return df


# ─── Rolling market feature engineering ───────────────────────────────────────

def _rolling_max_drawdown(values: np.ndarray) -> float:
    """Maximum peak-to-trough percentage decline inside one rolling window."""
    if len(values) == 0 or np.any(~np.isfinite(values)):
        return np.nan
    running_peak = np.maximum.accumulate(values)
    drawdowns = values / running_peak - 1.0
    return float(np.min(drawdowns))


def _normalise_price_frame(prices: pd.DataFrame) -> pd.DataFrame:
    required = {"trade_date", "ticker", "sector", "close", "volume"}
    missing = required.difference(prices.columns)
    if missing:
        raise ValueError(f"Price data is missing required columns: {sorted(missing)}")

    out = prices.copy()
    out["trade_date"] = pd.to_datetime(out["trade_date"])
    if "adj_close" not in out:
        out["adj_close"] = out["close"]
    for col in ("open", "high", "low", "close", "adj_close", "volume"):
        if col not in out:
            out[col] = np.nan
        out[col] = pd.to_numeric(out[col], errors="coerce")
    out = out.replace([np.inf, -np.inf], np.nan)
    out = out.dropna(subset=["trade_date", "ticker", "close", "adj_close"])
    out = out[(out["close"] > 0) & (out["adj_close"] > 0)]
    out = out[out["volume"].isna() | (out["volume"] >= 0)]

    duplicate_mask = out.duplicated(["ticker", "trade_date"], keep=False)
    if duplicate_mask.any():
        conflicts = out.loc[duplicate_mask].groupby(["ticker", "trade_date"])["close"].nunique()
        conflicting_keys = conflicts[conflicts > 1]
        if not conflicting_keys.empty:
            raise ValueError(
                "Conflicting duplicate ticker/date price rows found. Resolve them before modelling. "
                f"Example keys: {list(conflicting_keys.index[:5])}"
            )
        out = out.drop_duplicates(["ticker", "trade_date"], keep="last")

    return out.sort_values(["ticker", "trade_date"]).reset_index(drop=True)


def build_market_behaviour(
    prices: pd.DataFrame, benchmark_ticker: str = BENCHMARK_TICKER
) -> pd.DataFrame:
    """Create daily momentum, volatility, drawdown, liquidity, ATR, and beta features."""
    data = _normalise_price_frame(prices)
    if benchmark_ticker not in set(data["ticker"]):
        raise ValueError(
            f"Benchmark {benchmark_ticker} is absent. Include it in fetch_prices() "
            "to calculate beta and relative momentum."
        )

    benchmark = data.loc[data["ticker"] == benchmark_ticker, ["trade_date", "adj_close"]].copy()
    benchmark = benchmark.sort_values("trade_date")
    benchmark["benchmark_return"] = benchmark["adj_close"].pct_change()
    benchmark["benchmark_momentum_6m"] = benchmark["adj_close"].pct_change(126)

    equities = data.loc[data["ticker"] != benchmark_ticker].copy()
    output: list[pd.DataFrame] = []

    benchmark_lookup = benchmark.set_index("trade_date")[
        ["benchmark_return", "benchmark_momentum_6m"]
    ]

    for ticker, group in equities.groupby("ticker", sort=False):
        g = group.sort_values("trade_date").copy().set_index("trade_date")

        g["daily_return"] = g["close"].pct_change()
        g["momentum_1m"] = g["close"].pct_change(21)
        g["momentum_3m"] = g["close"].pct_change(63)
        g["momentum_6m"] = g["close"].pct_change(126)
        g["momentum_12m"] = g["close"].pct_change(252)
        g["volatility_20d"] = g["daily_return"].rolling(20, min_periods=20).std()
        g["volatility_60d"] = g["daily_return"].rolling(60, min_periods=60).std()
        g["max_drawdown_60d"] = g["close"].rolling(60, min_periods=60).apply(
            _rolling_max_drawdown, raw=True
        )

        dollar_volume = g["close"] * g["volume"]
        avg_dollar_volume = dollar_volume.rolling(20, min_periods=20).mean()
        g["log_avg_dollar_volume_20d"] = np.log1p(avg_dollar_volume.clip(lower=0))
        avg_share_volume = g["volume"].rolling(20, min_periods=20).mean()
        g["volume_ratio_20d"] = g["volume"] / avg_share_volume.replace(0, np.nan)

        if {"high", "low"}.issubset(g.columns):
            previous_close = g["close"].shift(1)
            tr_components = pd.concat(
                [
                    g["high"] - g["low"],
                    (g["high"] - previous_close).abs(),
                    (g["low"] - previous_close).abs(),
                ],
                axis=1,
            )
            true_range = tr_components.max(axis=1)
            g["atr_pct_14d"] = true_range.rolling(14, min_periods=14).mean() / g["close"]
        else:
            g["atr_pct_14d"] = np.nan

        aligned = g[["daily_return", "momentum_6m"]].join(benchmark_lookup, how="left")
        covariance = aligned["daily_return"].rolling(252, min_periods=126).cov(
            aligned["benchmark_return"]
        )
        benchmark_variance = aligned["benchmark_return"].rolling(252, min_periods=126).var()
        g["beta_252d"] = covariance / benchmark_variance.replace(0, np.nan)
        g["relative_momentum_6m"] = (
            aligned["momentum_6m"] - aligned["benchmark_momentum_6m"]
        )

        g = g.reset_index()
        g["ticker"] = ticker
        g["sector"] = group["sector"].iloc[0]
        output.append(g)

    if not output:
        raise ValueError("No equity market features could be calculated.")
    result = pd.concat(output, ignore_index=True)
    return result.sort_values(["ticker", "trade_date"]).reset_index(drop=True)


def build_weekly_market(market_daily: pd.DataFrame) -> pd.DataFrame:
    """Sample each ticker's last trading observation per W-FRI market week."""
    data = market_daily.copy()
    data["trade_date"] = pd.to_datetime(data["trade_date"])
    data["week_ending"] = (
        data["trade_date"].dt.to_period("W-FRI").dt.end_time.dt.normalize()
    )
    indices = data.groupby(["ticker", "week_ending"], sort=False)["trade_date"].idxmax()
    weekly = data.loc[indices].copy()
    return (
        weekly.rename(columns={"trade_date": "as_of_date"})
        .sort_values(["ticker", "week_ending"])
        .reset_index(drop=True)
    )


def build_business_fundamentals(raw_fundamentals: pd.DataFrame) -> pd.DataFrame:
    """Validate and clean SEC point-in-time fundamental rows."""
    if raw_fundamentals is None or raw_fundamentals.empty:
        raise ValueError("Quarterly fundamentals dataset is empty.")
    required = {"ticker", "sector", "period_end", "available_date", "ttm_eps"}
    missing = required.difference(raw_fundamentals.columns)
    if missing:
        raise ValueError(f"Fundamentals are missing required columns: {sorted(missing)}")

    out = raw_fundamentals.copy()
    out["period_end"] = pd.to_datetime(out["period_end"])
    out["available_date"] = pd.to_datetime(out["available_date"])
    if (out["available_date"] < out["period_end"]).any():
        raise ValueError(
            "A fundamental observation cannot be available before its fiscal period end."
        )

    numeric_cols = [c for c in BUSINESS_FEATURE_COLUMNS if c in out.columns]
    out[numeric_cols] = out[numeric_cols].apply(pd.to_numeric, errors="coerce")
    out[numeric_cols] = out[numeric_cols].replace([np.inf, -np.inf], np.nan)
    return out.sort_values(["ticker", "available_date"]).reset_index(drop=True)


# ─── Database Loaders ─────────────────────────────────────────────────────────

def load_to_db(
    prices: pl.DataFrame,
    weekly_market: pd.DataFrame,
    sec_fundamentals: pd.DataFrame,
) -> None:
    """Load clean domain tables and refresh SQL views + indexes."""
    init_tables()
    drop_views()

    prices.to_pandas().to_sql(
        "sector_prices",
        engine,
        if_exists="replace",
        index=False,
    )
    weekly_market.to_sql(
        "weekly_market",
        engine,
        if_exists="replace",
        index=False,
    )
    sec_fundamentals.to_sql(
        "sec_fundamentals",
        engine,
        if_exists="replace",
        index=False,
    )

    init_views()


def load_macro(macro: pd.DataFrame) -> None:
    """Write FRED/ALFRED macro series to macro_indicators and refresh views."""
    init_tables()
    if macro is None or macro.empty:
        return
    drop_views()
    out = macro.copy()
    if "observation_date" in out.columns and "obs_date" not in out.columns:
        out = out.rename(columns={"observation_date": "obs_date"})
    out.to_sql("macro_indicators", engine, if_exists="replace", index=False)
    init_views()


# ─── Orchestrator ─────────────────────────────────────────────────────────────

def run() -> None:
    """Extract sources, build weekly market table, and load domain tables for SQL."""
    print("[etl] extracting daily prices (universe + SPY)...")
    raw_prices = fetch_prices(include_benchmark=True)

    print(f"[etl] cleaning {len(raw_prices):,} price rows with Polars...")
    clean_prices = clean_and_feature(raw_prices)

    print("[etl] computing rolling market features...")
    market_daily = build_market_behaviour(raw_prices, benchmark_ticker=BENCHMARK_TICKER)
    weekly_market = build_weekly_market(market_daily)

    print("[etl] extracting SEC Company Facts quarterly fundamentals...")
    sec_raw = fetch_sec_quarterly_fundamentals()
    sec_clean = build_business_fundamentals(sec_raw)

    print("[etl] extracting FRED/ALFRED macro indicators...")
    macro_raw = fetch_macro(start_date=WARMUP_START)

    print("[etl] loading domain tables and refreshing SQL views...")
    load_to_db(clean_prices, weekly_market, sec_clean)
    load_macro(macro_raw)

    training_rows = pd.read_sql("SELECT COUNT(*) AS n FROM v_training_dataset", engine)["n"][0]
    print(
        f"[etl] done — {clean_prices.height:,} sector_prices, "
        f"{len(weekly_market):,} weekly_market, "
        f"{len(sec_clean):,} sec_fundamentals, "
        f"{len(macro_raw):,} macro_indicators; "
        f"v_training_dataset exposes {int(training_rows):,} rows."
    )
