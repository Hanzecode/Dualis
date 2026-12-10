"""CI/CD test suite for Wing A's FastAPI dashboard backend (`dashboard/api.py`).

Exercises every REST endpoint via Starlette/FastAPI TestClient against real
in-memory SQLite-backed `PnLTracker`, `RiskGate`, and `OrderManager` components.
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, ".")

from config.settings import Settings
from dashboard import api as dashboard_api
from order_manager.manager import OrderManager
from pnl.tracker import PnLTracker
from portfolio.constructor import Order
from risk.gate import RiskGate
from signal_ingestion.ingestor import AlphaSignal


def _make_cfg() -> Settings:
    cfg = Settings()
    cfg.symbols = ["AAPL", "MSFT"]
    cfg.starting_cash_usd = 50_000.0
    cfg.db.sqlite_path = ":memory:"
    cfg.risk.max_daily_loss_usd = 500.0
    cfg.risk.max_total_notional_usd = 50_000.0
    cfg.risk.max_position_per_symbol = 1_000
    return cfg


@pytest.fixture(autouse=True)
def reset_dashboard_state():
    """Ensure clean module-level state before and after every API test."""
    dashboard_api._latest_fills.clear()
    dashboard_api._latest_positions.clear()
    dashboard_api._latest_quotes.clear()
    dashboard_api._latest_signals.clear()
    dashboard_api._pnl_history.clear()
    dashboard_api._latest_postmortem = None
    dashboard_api._latest_halt_status = None
    dashboard_api._messages_recv = 0
    dashboard_api.register_components()
    yield
    dashboard_api.register_components()


class TestDashboardFastAPI:

    def test_health_endpoint(self):
        client = TestClient(dashboard_api.app)
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert "ts" in body

    def test_snapshot_reflects_live_quotes_signals_orders_fills_and_pnl(self):
        cfg = _make_cfg()
        client = TestClient(dashboard_api.app)

        with patch("zmq.Context.instance") as mock_ctx:
            mock_ctx.return_value.socket.return_value = MagicMock()

            order_mgr = OrderManager(on_fill=lambda f: None, cfg=cfg)
            pnl_tracker = PnLTracker(
                on_position_update=lambda s, q, c: None,
                on_pnl_update=lambda s, r, u: dashboard_api.update_position(
                    symbol=s,
                    net_quantity=pnl_tracker.get_position(s).net_quantity,
                    avg_cost_bps=pnl_tracker.get_position(s).avg_cost_bps,
                    realised_pnl_usd=r,
                    unrealised_pnl_usd=u,
                ),
                cfg=cfg,
            )
            risk_gate = RiskGate(on_approved=order_mgr.on_order, cfg=cfg)

            dashboard_api.register_components(
                risk_gate=risk_gate,
                pnl_tracker=pnl_tracker,
                order_manager=order_mgr,
            )

            # 1. Push quote + signal + open order
            dashboard_api.update_quote("AAPL", 188.90, 189.10)
            risk_gate.update_mid_price("AAPL", 189.00)
            dashboard_api.update_signal(
                AlphaSignal(
                    symbol="AAPL",
                    signal=0.75,
                    confidence=0.88,
                    target_qty=100,
                    limit_price_bps=1_890_000,
                    generated_at=datetime.now(timezone.utc),
                )
            )
            risk_gate.on_order(Order("AAPL", "BUY", "LIMIT", 100, 1_890_000))

            snap1 = client.get("/api/snapshot").json()
            assert snap1["engine_status"] == "running"
            assert snap1["mode"] == "PAPER"
            assert snap1["open_orders"] == 1
            assert snap1["order_book"]["ticker"] == "AAPL"
            assert snap1["order_book"]["mid"] == pytest.approx(189.0)
            assert snap1["order_book"]["spread"] == pytest.approx(0.20)
            assert snap1["gateway"]["connected"] is True
            assert len(snap1["zmq"]["signals"]) == 1

            # 2. Push fill (our_side=BUY while taker_side=SELL)
            fill = {
                "trade_id": 1,
                "symbol": "AAPL",
                "price_bps": 1_890_000,
                "quantity": 100,
                "our_side": "BUY",
                "taker_side": "SELL",
                "timestamp_ms": int(time.time() * 1000),
            }
            order_mgr.on_fill(fill)
            pnl_tracker.on_fill(fill)
            dashboard_api.update_fill(fill)

            # Mark higher @ $191.00 -> +$200 unrealised PnL, equity = $50,200
            pnl_tracker.on_market_price("AAPL", 1_910_000)

            snap2 = client.get("/api/snapshot").json()
            assert snap2["open_orders"] == 0
            assert snap2["fills"][0]["side"] == "buy"
            assert snap2["fills"][0]["qty"] == 100
            assert snap2["pnl"]["cash"] == pytest.approx(31_100.0)
            assert snap2["pnl"]["unrealised"] == pytest.approx(200.0)
            assert snap2["pnl"]["equity"] == pytest.approx(50_200.0)
            pnl_tracker.db.close()

    def test_targeted_endpoints_and_circuit_breaker_breach_state(self):
        cfg = _make_cfg()
        client = TestClient(dashboard_api.app)
        risk_gate = RiskGate(on_approved=lambda o: None, cfg=cfg)
        dashboard_api.register_components(risk_gate=risk_gate)

        # Missing ticker quote returns zeroed top-of-book safely
        ob = client.get("/api/orderbook", params={"ticker": "MSFT"})
        assert ob.status_code == 200
        assert ob.json()["bids"] == []

        # Trip circuit breaker
        risk_gate.on_fill("AAPL", "SELL", 100, 180.0, realised_pnl_usd=-600.0)
        assert risk_gate.is_halted

        risk_resp = client.get("/api/risk").json()
        assert risk_resp["overall"] == "BREACH"

        cb_resp = client.get("/api/circuit_breakers").json()
        assert len(cb_resp) == 1
        assert cb_resp[0]["state"] == "tripped"

        snap = client.get("/api/snapshot").json()
        assert snap["engine_status"] == "paused"

        for endpoint in ("/api/pnl", "/api/fills?limit=5", "/api/zmq", "/api/gateway"):
            r = client.get(endpoint)
            assert r.status_code == 200
