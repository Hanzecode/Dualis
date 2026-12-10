"""CI/CD unit tests for Wing B's Polars/pandas ETL pipeline (`etl/pipeline.py` & `etl/data_sources.py`).

All tests are offline and deterministic — no live Yahoo Finance, SEC, or FRED calls.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from etl import data_sources
from etl.data_sources import (
    PRICE_COLUMNS,
    _normalise_yfinance_history,
    fetch_macro,
    fetch_prices,
    fetch_sec_quarterly_fundamentals,
)
from etl.pipeline import (
    _normalise_price_frame,
    _validate_macro_frame,
    _validate_weekly_price_links,
    build_business_fundamentals,
    build_market_behaviour,
    build_weekly_market,
    clean_and_feature,
)


class TestDataSourcesHelpers:

    def test_normalise_yfinance_history_requires_adj_close_and_strips_tz(self):
        idx = pd.date_range("2024-01-02", periods=3, freq="B", tz="America/New_York")
        hist = pd.DataFrame(
            {
                "Open": [180.0, 181.0, 182.0],
                "High": [182.0, 183.0, 184.0],
                "Low": [179.0, 180.0, 181.0],
                "Close": [181.5, 182.5, 183.5],
                "Adj Close": [181.0, 182.0, 183.0],
                "Volume": [10_000_000, 11_000_000, 12_000_000],
            },
            index=idx,
        )
        norm = _normalise_yfinance_history(hist, ticker="AAPL", sector="Technology")
        assert list(norm.columns) == PRICE_COLUMNS
        assert len(norm) == 3
        assert norm["trade_date"].dt.tz is None
        assert list(norm["adj_close"]) == [181.0, 182.0, 183.0]

        # Missing Adj Close must fail loudly instead of copying unadjusted Close
        missing_adj = hist.drop(columns=["Adj Close"])
        with pytest.raises(ValueError, match="Adj Close"):
            _normalise_yfinance_history(missing_adj, ticker="AAPL", sector="Technology")


class TestFailLoudDataSources:

    def test_fetch_macro_fails_loudly_without_fred_api_key(self, monkeypatch):
        monkeypatch.setattr(data_sources, "FRED_API_KEY", "")
        with pytest.raises(RuntimeError, match="FRED_API_KEY is required"):
            fetch_macro()

    def test_fetch_prices_fails_loudly_when_ticker_returns_empty(self):
        mock_ticker = MagicMock()
        mock_ticker.history.return_value = pd.DataFrame()
        with patch("yfinance.Ticker", return_value=mock_ticker):
            with pytest.raises(RuntimeError, match="failed to retrieve complete live price history"):
                fetch_prices()

    def test_fetch_sec_fundamentals_fails_loudly_when_cik_missing(self, monkeypatch):
        monkeypatch.setattr(data_sources, "_ticker_cik_map", lambda headers, cache_dir: {})
        with pytest.raises(RuntimeError, match="failed to retrieve complete SEC XBRL facts"):
            fetch_sec_quarterly_fundamentals()

    def test_validate_macro_frame_rejects_empty_or_incomplete_series(self):
        with pytest.raises(ValueError, match="No FRED/ALFRED macro observations"):
            _validate_macro_frame(pd.DataFrame())

        partial_macro = pd.DataFrame(
            [
                {
                    "obs_date": "2024-01-01",
                    "available_date": "2024-01-02",
                    "series_id": "DGS10",
                    "value": 4.1,
                }
            ]
        )
        with pytest.raises(ValueError, match="missing configured series"):
            _validate_macro_frame(partial_macro)


class TestETLPipelineTransformations:

    def test_normalise_price_frame_deduplicates_and_rejects_conflicts(self):
        df = pd.DataFrame(
            {
                "trade_date": ["2024-01-02", "2024-01-02", "2024-01-03"],
                "ticker": ["aapl", "AAPL", "AAPL"],
                "sector": ["Technology", "Technology", "Technology"],
                "close": [185.0, 185.0, -5.0],  # identical dup + invalid negative close
                "adj_close": [184.5, 184.5, -5.0],
                "volume": [1000, 1000, 1000],
            }
        )
        cleaned = _normalise_price_frame(df)
        assert len(cleaned) == 1
        assert cleaned.iloc[0]["ticker"] == "AAPL"

        # Missing adj_close must fail loudly rather than substituting close
        with pytest.raises(ValueError, match="adj_close"):
            _normalise_price_frame(df.drop(columns=["adj_close"]))

        # Conflicting close prices for same (ticker, trade_date) must fail loudly
        conflict_df = pd.DataFrame(
            {
                "trade_date": ["2024-01-02", "2024-01-02"],
                "ticker": ["AAPL", "AAPL"],
                "sector": ["Technology", "Technology"],
                "close": [185.0, 190.0],
                "adj_close": [184.5, 189.5],
                "volume": [1000, 1000],
            }
        )
        with pytest.raises(ValueError, match="Conflicting duplicate"):
            _normalise_price_frame(conflict_df)

    def test_clean_and_feature_excludes_spy_benchmark(self, ci_fixture_frames):
        pl_df = clean_and_feature(ci_fixture_frames["prices"])
        tickers = set(pl_df["ticker"].to_list())
        assert "SPY" not in tickers
        assert "AAPL" in tickers
        assert "daily_ret" in pl_df.columns

    def test_market_behaviour_and_weekly_resampling(self, ci_fixture_frames):
        prices = ci_fixture_frames["prices"]

        # Without SPY benchmark, beta/relative momentum calculation must fail loudly
        no_bench = prices[prices["ticker"] != "SPY"]
        with pytest.raises(ValueError, match="Benchmark SPY is absent"):
            build_market_behaviour(no_bench, benchmark_ticker="SPY")

        daily_mkt = build_market_behaviour(prices, benchmark_ticker="SPY")
        expected_features = {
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
        }
        assert expected_features.issubset(daily_mkt.columns)

        weekly = build_weekly_market(daily_mkt)
        assert not weekly.duplicated(["week_ending", "ticker"]).any()

        clean_px = clean_and_feature(prices).to_pandas()
        # Must not raise — every weekly row links to an actual daily trade_date
        _validate_weekly_price_links(clean_px, weekly)

    def test_fundamentals_reject_lookahead_available_date(self):
        bad_sec = pd.DataFrame(
            [
                {
                    "ticker": "AAPL",
                    "sector": "Technology",
                    "period_end": "2024-06-30",
                    "available_date": "2024-06-15",  # illegal: available BEFORE period_end!
                    "ttm_eps": 6.5,
                }
            ]
        )
        with pytest.raises(ValueError, match="before its fiscal period end"):
            build_business_fundamentals(bad_sec)

    def test_macro_validation_rejects_missing_available_date(self):
        bad_macro = pd.DataFrame(
            [
                {
                    "obs_date": "2024-01-01",
                    "available_date": None,
                    "series_id": "DGS10",
                    "value": 4.1,
                }
            ]
        )
        with pytest.raises(ValueError, match="without available_date"):
            _validate_macro_frame(bad_macro)
