"""CI/CD tests for AlpacaFeed WebSocket protocol handling and TWAP order slicing."""

from __future__ import annotations

import json
import sys
import time
from unittest.mock import MagicMock, patch

import pytest
import zmq

sys.path.insert(0, ".")

from config.settings import Settings
from db import TradeDatabase
from gateway.alpaca_feed import AlpacaFeed
from order_manager.manager import OrderManager, OrderState
from portfolio.constructor import Order


def _make_cfg() -> Settings:
    cfg = Settings()
    cfg.symbols = ["AAPL", "MSFT"]
    cfg.alpaca.api_key = "test-key"
    cfg.alpaca.api_secret = "test-secret"
    cfg.db.sqlite_path = ":memory:"
    return cfg


class TestAlpacaFeedProtocol:

    def _make_feed(self):
        quotes: list[tuple[str, float, float]] = []
        sent_zmq: list[dict] = []
        cfg = _make_cfg()

        with patch("zmq.Context.instance") as mock_ctx:
            mock_push = MagicMock()
            mock_push.send_string.side_effect = lambda msg, **kw: sent_zmq.append(json.loads(msg))
            mock_ctx.return_value.socket.return_value = mock_push
            feed = AlpacaFeed(on_quote=lambda s, b, a: quotes.append((s, b, a)), cfg=cfg)
        return feed, quotes, sent_zmq, mock_push

    def test_open_sends_auth_and_authenticated_sends_subscription(self):
        feed, _, _, _ = self._make_feed()
        ws = MagicMock()

        feed._on_open(ws)
        auth_payload = json.loads(ws.send.call_args[0][0])
        assert auth_payload == {
            "action": "auth",
            "key": "test-key",
            "secret": "test-secret",
        }

        ws.reset_mock()
        feed._on_message(ws, json.dumps([{"T": "success", "msg": "authenticated"}]))
        sub_payload = json.loads(ws.send.call_args[0][0])
        assert sub_payload == {"action": "subscribe", "quotes": ["AAPL", "MSFT"]}

    def test_valid_quote_emits_callback_and_bid_ask_market_depth(self):
        feed, quotes, sent_zmq, _ = self._make_feed()
        ws = MagicMock()

        raw = json.dumps([
            {"T": "q", "S": "AAPL", "bp": 189.50, "bs": 200, "ap": 189.55, "as": 150},
            {"T": "q", "S": "UNKNOWN", "bp": 50.0, "bs": 10, "ap": 50.1, "as": 10},
            {"T": "q", "S": "MSFT", "bp": 0.0, "bs": 10, "ap": 415.0, "as": 10},
        ])
        feed._on_message(ws, raw)

        # Only the valid AAPL quote should pass
        assert len(quotes) == 1
        assert quotes[0] == ("AAPL", 189.50, 189.55)

        assert len(sent_zmq) == 2
        assert sent_zmq[0] == {
            "type": "MARKET_DEPTH",
            "symbol": "AAPL",
            "side": "BID",
            "price_bps": 1_895_000,
            "qty": 200,
        }
        assert sent_zmq[1] == {
            "type": "MARKET_DEPTH",
            "symbol": "AAPL",
            "side": "ASK",
            "price_bps": 1_895_500,
            "qty": 150,
        }

    def test_malformed_json_and_zmq_backpressure_do_not_crash(self):
        feed, quotes, _, mock_push = self._make_feed()
        ws = MagicMock()

        feed._on_message(ws, "not-valid-json{{{")
        assert quotes == []

        mock_push.send_string.side_effect = zmq.Again()
        feed._on_message(
            ws,
            json.dumps([{"T": "q", "S": "AAPL", "bp": 189.0, "bs": 10, "ap": 189.1, "as": 10}]),
        )
        assert len(quotes) == 1

    def test_start_without_api_credentials_raises_runtime_error(self):
        cfg = _make_cfg()
        cfg.alpaca.api_key = ""
        cfg.alpaca.api_secret = ""
        with patch("zmq.Context.instance") as mock_ctx:
            mock_ctx.return_value.socket.return_value = MagicMock()
            feed = AlpacaFeed(on_quote=lambda s, b, a: None, cfg=cfg)
        with pytest.raises(RuntimeError, match="ALPACA_API_KEY"):
            feed.start()


class TestTWAPSlicingAndPersistence:

    def test_large_order_splits_via_twap_and_persists_all_slices_to_sqlite(self):
        cfg = _make_cfg()
        db = TradeDatabase(cfg)
        session = db.start_session(cfg)
        dispatched: list[dict] = []

        with patch("zmq.Context.instance") as mock_ctx:
            mock_socket = MagicMock()
            mock_socket.send_string.side_effect = lambda m, **kw: dispatched.append(json.loads(m))
            mock_ctx.return_value.socket.return_value = mock_socket

            mgr = OrderManager(on_fill=lambda f: None, cfg=cfg, db=db)
            mgr.TWAP_INTERVAL_S = 0.01  # Fast pacing for CI

            # 1250 shares > 500 TWAP_THRESHOLD -> 2 slices (625 + 625)
            mgr.on_order(Order("AAPL", "BUY", "LIMIT", 1250, 1_890_000))

            deadline = time.monotonic() + 2.0
            while len(dispatched) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)

            assert len(dispatched) == 2
            assert sum(d["quantity"] for d in dispatched) == 1250

            orders = db.orders.list_by_session(session.session_id)
            assert len(orders) == 1
            assert orders[0].execution_algo == "TWAP"
            assert orders[0].requested_qty == 1250

            slices = db.order_slices.list_for_order(orders[0].order_id)
            assert len(slices) == 2
            assert [s.slice_index for s in slices] == [0, 1]
            assert sum(s.quantity for s in slices) == 1250

            # First partial fill -> PARTIALLY_FILLED, second -> FILLED
            now_ms = int(time.time() * 1000)
            mgr.on_fill({"symbol": "AAPL", "quantity": 625, "price_bps": 1_890_000, "timestamp_ms": now_ms})
            assert db.orders.get(orders[0].order_id).status == OrderState.PARTIALLY_FILLED.name

            mgr.on_fill({"symbol": "AAPL", "quantity": 625, "price_bps": 1_890_000, "timestamp_ms": now_ms})
            assert db.orders.get(orders[0].order_id).status == OrderState.FILLED.name

        db.close()
