"""Polars + domain-table ETL pipeline for Dualis.

Python extracts and cleans yfinance, SEC Company Facts, and FRED/ALFRED data;
calculates weekly market features; and loads the four domain datasets through
``common.db.load_domain_frames``. SQL views handle point-in-time joins,
macroeconomic transformations, P/E target construction, and model/dashboard
projections.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import polars as pl

from common.config import BENCHMARK_TICKER, FRED_SERIES, WARMUP_START
from common.db import engine, load_domain_frames
from etl.data_sources import (
    fetch_macro,
    fetch_prices,
    fetch_sec_quarterly_fundamentals,
)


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


def _normalise_price_frame(prices: pd.DataFrame) -> pd.DataFrame:
    """Validate, standardise, and deduplicate raw daily prices.

    Missing volume is retained as null because the price row is still valid;
    volume-derived features for that observation will remain null. The daily
    price and weekly-feature pipelines both call this function so their keys
    stay consistent for the weekly_market -> sector_prices foreign key.
    """
    if prices is None or prices.empty:
        raise ValueError("Price dataset is empty.")

    required = {"trade_date", "ticker", "sector", "close", "adj_close", "volume"}
    missing = required.difference(prices.columns)
    if missing:
        raise ValueError(
            f"Price data is missing required columns: {sorted(missing)}"
        )

    out = prices.copy()
    out["trade_date"] = pd.to_datetime(out["trade_date"], errors="coerce")
    out["ticker"] = out["ticker"].astype("string").str.strip().str.upper()
    out = out[out["ticker"].notna() & out["ticker"].ne("")]

    numeric_columns = (
        "open", "high", "low", "close", "adj_close", "volume",
        "dividends", "stock_splits",
    )
    for column in numeric_columns:
        if column not in out.columns:
            out[column] = np.nan
        out[column] = pd.to_numeric(out[column], errors="coerce")

    out = out.replace([np.inf, -np.inf], np.nan)
    out = out.dropna(subset=["trade_date", "ticker", "close", "adj_close"])
    out = out[(out["close"] > 0) & (out["adj_close"] > 0)]
    out = out[out["volume"].isna() | (out["volume"] >= 0)]

    duplicate_mask = out.duplicated(["ticker", "trade_date"], keep=False)
    if duplicate_mask.any():
        conflicts = (
            out.loc[duplicate_mask]
            .groupby(["ticker", "trade_date"])["close"]
            .nunique(dropna=True)
        )
        conflicting_keys = conflicts[conflicts > 1]
        if not conflicting_keys.empty:
            raise ValueError(
                "Conflicting duplicate ticker/date price rows found. Resolve "
                "them before modelling. Example keys: "
                f"{list(conflicting_keys.index[:5])}"
            )
        out = out.drop_duplicates(["ticker", "trade_date"], keep="last")

    if out.empty:
        raise ValueError("No valid price rows remain after cleaning.")

    return out.sort_values(["ticker", "trade_date"]).reset_index(drop=True)


def clean_and_feature(prices_pd: pd.DataFrame) -> pl.DataFrame:
    """Clean daily equity prices with Polars and add a daily return column.

    The benchmark is excluded from sector_prices but is retained separately
    during market-feature calculation for beta and relative momentum.
    """
    prices = _normalise_price_frame(prices_pd)
    prices = prices.loc[prices["ticker"] != BENCHMARK_TICKER].copy()

    if prices.empty:
        raise ValueError("No equity price rows remain after excluding the benchmark.")

    df = pl.from_pandas(prices)
    df = (
        df.lazy()
        .sort(["ticker", "trade_date"])
        .with_columns(
            pl.col("adj_close")
            .pct_change()
            .over("ticker")
            .alias("daily_ret")
        )
        .with_columns(pl.col("daily_ret").fill_null(0.0))
        .collect()
    )
    return df


def _rolling_max_drawdown(values: np.ndarray) -> float:
    """Return the maximum peak-to-trough percentage decline in a window."""
    if len(values) == 0 or np.any(~np.isfinite(values)):
        return np.nan
    running_peak = np.maximum.accumulate(values)
    drawdowns = values / running_peak - 1.0
    return float(np.min(drawdowns))


def build_market_behaviour(
    prices: pd.DataFrame,
    benchmark_ticker: str = BENCHMARK_TICKER,
) -> pd.DataFrame:
    """Calculate daily momentum, volatility, drawdown, liquidity, ATR and beta."""
    data = _normalise_price_frame(prices)
    if benchmark_ticker not in set(data["ticker"]):
        raise ValueError(
            f"Benchmark {benchmark_ticker} is absent. Include it in "
            "fetch_prices() to calculate beta and relative momentum."
        )

    benchmark = data.loc[
        data["ticker"] == benchmark_ticker,
        ["trade_date", "adj_close"],
    ].copy()
    benchmark = benchmark.sort_values("trade_date")
    benchmark["benchmark_return"] = benchmark["adj_close"].pct_change()
    benchmark["benchmark_momentum_6m"] = benchmark["adj_close"].pct_change(126)

    equities = data.loc[data["ticker"] != benchmark_ticker].copy()
    output: list[pd.DataFrame] = []
    benchmark_lookup = benchmark.set_index("trade_date")[[
        "benchmark_return", "benchmark_momentum_6m"
    ]]

    for ticker, group in equities.groupby("ticker", sort=False):
        g = group.sort_values("trade_date").copy().set_index("trade_date")
        adjusted_price = g["adj_close"]

        # Adjusted prices account for splits and distributions when measuring
        # historical returns and price momentum.
        g["daily_return"] = adjusted_price.pct_change()
        g["momentum_1m"] = adjusted_price.pct_change(21)
        g["momentum_3m"] = adjusted_price.pct_change(63)
        g["momentum_6m"] = adjusted_price.pct_change(126)
        g["momentum_12m"] = adjusted_price.pct_change(252)
        g["volatility_20d"] = g["daily_return"].rolling(
            20, min_periods=20
        ).std()
        g["volatility_60d"] = g["daily_return"].rolling(
            60, min_periods=60
        ).std()
        g["max_drawdown_60d"] = adjusted_price.rolling(
            60, min_periods=60
        ).apply(_rolling_max_drawdown, raw=True)

        # Use the quoted close for dollar turnover; retain missing volume as
        # missing rather than inventing a zero-volume observation.
        dollar_volume = g["close"] * g["volume"]
        avg_dollar_volume = dollar_volume.rolling(20, min_periods=20).mean()
        g["log_avg_dollar_volume_20d"] = np.log1p(
            avg_dollar_volume.clip(lower=0)
        )
        avg_share_volume = g["volume"].rolling(20, min_periods=20).mean()
        g["volume_ratio_20d"] = g["volume"] / avg_share_volume.replace(
            0, np.nan
        )

        # ATR uses the raw OHLC price range. It is left null when high/low
        # values are not available rather than manufacturing a range.
        if g["high"].notna().any() and g["low"].notna().any():
            previous_close = g["close"].shift(1)
            tr_components = pd.concat(
                [
                    g["high"] - g["low"],
                    (g["high"] - previous_close).abs(),
                    (g["low"] - previous_close).abs(),
                ],
                axis=1,
            )
            true_range = tr_components.max(axis=1, skipna=False)
            g["atr_pct_14d"] = (
                true_range.rolling(14, min_periods=14).mean() / g["close"]
            )
        else:
            g["atr_pct_14d"] = np.nan

        aligned = g[["daily_return", "momentum_6m"]].join(
            benchmark_lookup, how="left"
        )
        covariance = aligned["daily_return"].rolling(
            252, min_periods=126
        ).cov(aligned["benchmark_return"])
        benchmark_variance = aligned["benchmark_return"].rolling(
            252, min_periods=126
        ).var()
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
    """Select each ticker's last trading observation in each W-FRI week."""
    if market_daily is None or market_daily.empty:
        raise ValueError("Daily market-feature dataset is empty.")

    data = market_daily.copy()
    data["trade_date"] = pd.to_datetime(data["trade_date"])
    data["week_ending"] = (
        data["trade_date"].dt.to_period("W-FRI").dt.end_time.dt.normalize()
    )
    indices = data.groupby(
        ["ticker", "week_ending"], sort=False
    )["trade_date"].idxmax()
    weekly = data.loc[indices].copy()

    return (
        weekly.rename(columns={"trade_date": "as_of_date"})
        .sort_values(["ticker", "week_ending"])
        .reset_index(drop=True)
    )


def build_business_fundamentals(
    raw_fundamentals: pd.DataFrame,
) -> pd.DataFrame:
    """Validate and clean SEC point-in-time quarterly fundamental rows."""
    if raw_fundamentals is None or raw_fundamentals.empty:
        raise ValueError("Quarterly fundamentals dataset is empty.")

    required = {
        "ticker", "sector", "period_end", "available_date", "ttm_eps"
    }
    missing = required.difference(raw_fundamentals.columns)
    if missing:
        raise ValueError(
            f"Fundamentals are missing required columns: {sorted(missing)}"
        )

    out = raw_fundamentals.copy()
    out["ticker"] = out["ticker"].astype("string").str.strip().str.upper()
    out["period_end"] = pd.to_datetime(out["period_end"], errors="coerce")
    out["available_date"] = pd.to_datetime(
        out["available_date"], errors="coerce"
    )

    if out[["ticker", "period_end", "available_date"]].isna().any().any():
        raise ValueError(
            "SEC fundamentals contain missing ticker, period_end, or available_date."
        )
    if (out["available_date"] < out["period_end"]).any():
        raise ValueError(
            "A fundamental observation cannot be available before its fiscal period end."
        )

    numeric_columns = [
        column for column in BUSINESS_FEATURE_COLUMNS if column in out.columns
    ]
    out[numeric_columns] = out[numeric_columns].apply(
        pd.to_numeric, errors="coerce"
    )
    out[numeric_columns] = out[numeric_columns].replace(
        [np.inf, -np.inf], np.nan
    )

    return out.sort_values(
        ["ticker", "available_date", "period_end"]
    ).reset_index(drop=True)


def _validate_weekly_price_links(
    clean_prices: pd.DataFrame,
    weekly_market: pd.DataFrame,
) -> None:
    """Ensure every weekly row references a daily price row that will be loaded."""
    required_price = {"trade_date", "ticker"}
    required_weekly = {"as_of_date", "ticker", "week_ending"}
    missing_price = required_price.difference(clean_prices.columns)
    missing_weekly = required_weekly.difference(weekly_market.columns)
    if missing_price or missing_weekly:
        raise ValueError(
            "Cannot validate weekly-to-daily price keys. "
            f"Missing price columns: {sorted(missing_price)}; "
            f"missing weekly columns: {sorted(missing_weekly)}"
        )

    daily_dates = pd.to_datetime(clean_prices["trade_date"]).dt.strftime("%Y-%m-%d")
    weekly_dates = pd.to_datetime(weekly_market["as_of_date"]).dt.strftime("%Y-%m-%d")
    daily_keys = set(zip(daily_dates, clean_prices["ticker"].astype(str).str.upper()))
    weekly_keys = set(zip(weekly_dates, weekly_market["ticker"].astype(str).str.upper()))
    missing_keys = weekly_keys.difference(daily_keys)
    if missing_keys:
        examples = list(missing_keys)[:5]
        raise ValueError(
            "Some weekly_market rows do not have a matching sector_prices "
            f"row (as_of_date, ticker). Examples: {examples}"
        )

    if weekly_market.duplicated(["week_ending", "ticker"]).any():
        raise ValueError("Duplicate (week_ending, ticker) keys found in weekly_market.")


def _validate_macro_frame(macro: pd.DataFrame) -> None:
    """Check the FRED/ALFRED columns and series completeness needed by the 3NF database loader."""
    if macro is None or macro.empty:
        raise ValueError("No FRED/ALFRED macro observations to load.")

    required = {"series_id", "available_date", "value"}
    date_columns = {"obs_date", "observation_date"}
    missing = required.difference(macro.columns)
    if not (date_columns & set(macro.columns)):
        missing.add("obs_date or observation_date")
    if missing:
        raise ValueError(
            f"FRED/ALFRED data is missing required columns: {sorted(missing)}"
        )

    if macro["available_date"].isna().any():
        raise ValueError(
            "FRED/ALFRED contains observations without available_date; "
            "point-in-time joins would be unreliable."
        )

    present_series = set(macro["series_id"].dropna().astype(str).str.upper())
    missing_series = set(FRED_SERIES.keys()).difference(present_series)
    if missing_series:
        raise ValueError(
            f"FRED/ALFRED macro data is missing configured series: {sorted(missing_series)}"
        )


def load_to_db(
    clean_prices: pl.DataFrame | pd.DataFrame,
    weekly_market: pd.DataFrame,
    sec_clean: pd.DataFrame,
    macro_raw: pd.DataFrame,
) -> None:
    """Load all four ETL outputs through the normalised database layer."""
    if isinstance(clean_prices, pl.DataFrame):
        clean_prices = clean_prices.to_pandas()

    if clean_prices is None or clean_prices.empty:
        raise ValueError("No cleaned daily prices to load.")
    if weekly_market is None or weekly_market.empty:
        raise ValueError("No weekly market features to load.")
    if sec_clean is None or sec_clean.empty:
        raise ValueError("No SEC fundamentals to load.")

    _validate_weekly_price_links(clean_prices, weekly_market)
    _validate_macro_frame(macro_raw)

    load_domain_frames(
        prices_frame=clean_prices,
        weekly_frame=weekly_market,
        sec_frame=sec_clean,
        macro_frame=macro_raw,
    )


def run() -> None:
    """Extract sources, build weekly market features, and load domain tables."""
    print("[etl] extracting daily prices (universe + benchmark)...")
    raw_prices = fetch_prices(include_benchmark=True)
    if raw_prices is None or raw_prices.empty:
        raise ValueError("Price extraction returned no rows.")

    print(f"[etl] cleaning {len(raw_prices):,} price rows with Polars...")
    clean_prices = clean_and_feature(raw_prices)

    print("[etl] computing rolling market features...")
    market_daily = build_market_behaviour(
        raw_prices,
        benchmark_ticker=BENCHMARK_TICKER,
    )
    weekly_market = build_weekly_market(market_daily)

    print("[etl] extracting SEC Company Facts quarterly fundamentals...")
    sec_raw = fetch_sec_quarterly_fundamentals()
    sec_clean = build_business_fundamentals(sec_raw)

    print("[etl] extracting FRED/ALFRED macro indicators...")
    macro_raw = fetch_macro(start_date=WARMUP_START)

    print("[etl] loading domain tables and refreshing SQL views...")
    load_to_db(
        clean_prices=clean_prices,
        weekly_market=weekly_market,
        sec_clean=sec_clean,
        macro_raw=macro_raw,
    )

    training_rows = pd.read_sql(
        "SELECT COUNT(*) AS n FROM v_training_dataset",
        engine,
    )["n"].iloc[0]

    macro_count = 0 if macro_raw is None else len(macro_raw)
    print(
        f"[etl] done — {clean_prices.height:,} sector_prices, "
        f"{len(weekly_market):,} weekly_market, "
        f"{len(sec_clean):,} sec_fundamentals, "
        f"{macro_count:,} macro_indicators; "
        f"v_training_dataset exposes {int(training_rows):,} rows."
    )


if __name__ == "__main__":
    run()
