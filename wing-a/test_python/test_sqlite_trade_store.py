"""Tests for Wing A's mandatory 3NF SQLite database, table objects, and views."""

from __future__ import annotations

import sqlite3
import sys
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, ".")

from config.settings import Settings
from db import (
    AlphaSignalRecord,
    CircuitBreakerEventRecord,
    OrderRecord,
    OrderSliceRecord,
    PositionRecord,
    TradeDatabase,
    TradeRecord,
)
from order_manager.manager import OrderManager
from pnl.tracker import PnLTracker
from portfolio.constructor import Order, PortfolioConstructor
from risk.gate import RiskGate
from signal_ingestion.ingestor import AlphaSignal


def make_cfg(db_path: str = ":memory:") -> Settings:
    cfg = Settings()
    cfg.symbols = ["AAPL", "MSFT"]
    cfg.db.sqlite_path = db_path
    cfg.db.pnl_snapshot_interval_s = 60.0
    cfg.risk.max_order_size = 1000
    cfg.risk.max_position_per_symbol = 5000
    cfg.risk.max_total_notional_usd = 100_000.0
    cfg.risk.max_daily_loss_usd = 500.0
    return cfg


class TestMandatorySQLiteDatabase:

    def test_schema_and_views_initialized(self, tmp_path):
        db_file = tmp_path / "wing_a_trades.db"
        cfg = make_cfg(str(db_file))
        db = TradeDatabase(cfg)
        session = db.start_session(cfg)

        tables = {
            row["name"]
            for row in db.query("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {
            "instruments",
            "trading_sessions",
            "alpha_signals",
            "orders",
            "order_slices",
            "trades",
            "positions",
            "pnl_snapshots",
            "circuit_breaker_events",
        }.issubset(tables)

        views = {
            row["name"]
            for row in db.query("SELECT name FROM sqlite_master WHERE type='view'")
        }
        assert {
            "v_trade_history",
            "v_order_execution_summary",
            "v_symbol_performance",
            "v_pnl_history",
            "v_current_positions",
            "v_session_summary",
        }.issubset(views)

        assert len(db.instruments.list_all()) == 2
        assert db.sessions.get(session.session_id) is not None
        db.end_session(session.session_id)
        assert db.sessions.get(session.session_id).ended_at is not None
        db.close()

        # Re-open in read-only mode for offline analysis
        ro = TradeDatabase.open_readonly(db_file)
        assert len(ro.session_summary()) == 1
        ro.close()

    def test_mandatory_db_fails_loudly_when_path_unwritable(self, tmp_path):
        # Point sqlite_path at a path whose parent is an existing regular file
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("x")
        cfg = make_cfg(str(blocker / "trades.db"))

        with pytest.raises(Exception):
            PnLTracker(
                on_position_update=lambda s, q, c: None,
                on_pnl_update=lambda s, r, u: None,
                cfg=cfg,
            )

    def test_foreign_keys_enforced(self):
        cfg = make_cfg(":memory:")
        db = TradeDatabase(cfg)
        session = db.start_session(cfg)

        # Unknown symbol violates FK -> instruments(symbol)
        with pytest.raises(sqlite3.IntegrityError):
            db.trades.insert(
                TradeRecord(
                    session_id=session.session_id,
                    symbol="UNKNOWN",
                    engine_trade_id=1,
                    our_side="BUY",
                    taker_side="SELL",
                    price_bps=1_000_000,
                    quantity=10,
                    executed_at="2026-12-08T12:00:00+00:00",
                    recorded_at="2026-12-08T12:00:00+00:00",
                ),
                ignore_duplicates=False,
            )

        # Unknown order_id violates FK -> orders(order_id)
        with pytest.raises(sqlite3.IntegrityError):
            db.order_slices.insert(
                OrderSliceRecord(
                    order_id="missing-order",
                    slice_index=0,
                    quantity=10,
                    price_bps=1_000_000,
                    order_type="LIMIT",
                    dispatch_status="SENT",
                    retry_count=0,
                    sent_at="2026-12-08T12:00:00+00:00",
                )
            )
        db.close()


class TestTableObjectsAndPnLPersistence:

    def test_fills_across_symbols_and_sessions_persist_with_table_objects(self, tmp_path):
        db_file = tmp_path / "trades.db"
        cfg = make_cfg(str(db_file))

        # Session 1: AAPL trade_id=1 and MSFT trade_id=1 (both start at 1 in C++ per-book)
        tracker1 = PnLTracker(
            on_position_update=lambda s, q, c: None,
            on_pnl_update=lambda s, r, u: None,
            cfg=cfg,
        )
        now_ms = int(time.time() * 1000)
        tracker1.on_fill({
            "trade_id": 1, "symbol": "AAPL", "price_bps": 1_890_000,
            "quantity": 100, "maker_order_id": 10, "taker_order_id": 11,
            "our_side": "BUY", "taker_side": "SELL", "timestamp_ms": now_ms,
        })
        tracker1.on_fill({
            "trade_id": 1, "symbol": "MSFT", "price_bps": 4_150_000,
            "quantity": 50, "maker_order_id": 12, "taker_order_id": 13,
            "our_side": "BUY", "taker_side": "SELL", "timestamp_ms": now_ms + 50,
        })
        # Close half of AAPL at a profit ($191.00)
        tracker1.on_fill({
            "trade_id": 2, "symbol": "AAPL", "price_bps": 1_910_000,
            "quantity": 40, "maker_order_id": 14, "taker_order_id": 15,
            "our_side": "SELL", "taker_side": "BUY", "timestamp_ms": now_ms + 100,
        })

        db1 = tracker1.db
        assert db1.trades.count(tracker1.session_id) == 3

        aapl_trades = db1.trades.list_by_symbol("AAPL")
        assert len(aapl_trades) == 2
        # Most recent first
        sell_trade = aapl_trades[0]
        assert sell_trade.our_side == "SELL"
        assert sell_trade.price_usd == pytest.approx(191.0)
        assert sell_trade.realised_pnl_usd == pytest.approx(80.0)   # 40 * ($191 - $189)
        assert sell_trade.notional_usd == pytest.approx(7640.0)
        assert sell_trade.signed_quantity == -40

        pos_aapl = db1.positions.get(tracker1.session_id, "AAPL")
        assert isinstance(pos_aapl, PositionRecord)
        assert pos_aapl.net_quantity == 60
        assert pos_aapl.avg_cost_usd == pytest.approx(189.0)
        assert pos_aapl.realised_pnl_usd == pytest.approx(80.0)

        perf = {r["symbol"]: r for r in db1.symbol_performance(tracker1.session_id)}
        assert perf["AAPL"]["trade_count"] == 2
        assert perf["AAPL"]["winning_fills"] == 1
        assert perf["AAPL"]["realised_pnl_usd"] == pytest.approx(80.0)
        assert perf["MSFT"]["trade_count"] == 1

        db1.end_session(tracker1.session_id)
        db1.close()

        # Session 2 on same DB: engine restarts and emits AAPL trade_id=1 again
        tracker2 = PnLTracker(
            on_position_update=lambda s, q, c: None,
            on_pnl_update=lambda s, r, u: None,
            cfg=cfg,
        )
        tracker2.on_fill({
            "trade_id": 1, "symbol": "AAPL", "price_bps": 1_920_000,
            "quantity": 10, "maker_order_id": 1, "taker_order_id": 2,
            "our_side": "BUY", "taker_side": "SELL", "timestamp_ms": now_ms + 2000,
        })
        assert tracker2.db.trades.count(tracker2.session_id) == 1
        assert tracker2.db.trades.count() == 4
        assert len(tracker2.db.session_summary()) == 2
        tracker2.db.close()

    def test_full_pipeline_lineage_signal_order_slice_trade_and_halt(self, tmp_path):
        cfg = make_cfg(str(tmp_path / "pipeline.db"))
        db = TradeDatabase(cfg)
        session = db.start_session(cfg)

        with patch("zmq.Context.instance") as mock_ctx:
            mock_socket = MagicMock()
            mock_ctx.return_value.socket.return_value = mock_socket

            pnl_tracker = PnLTracker(
                on_position_update=lambda s, q, c: None,
                on_pnl_update=lambda s, r, u: None,
                cfg=cfg,
                db=db,
            )
            order_mgr = OrderManager(
                on_fill=lambda f: None,
                cfg=cfg,
                db=db,
            )
            rejected_records: list[Order] = []

            def on_rejected(order, reason, msg):
                rejected_records.append(order)
                db.orders.insert(
                    OrderRecord(
                        order_id="rej-1",
                        session_id=session.session_id,
                        signal_id=order.signal_id,
                        symbol=order.symbol,
                        side=order.side,
                        order_type=order.order_type,
                        requested_qty=order.quantity,
                        limit_price_bps=order.price_bps,
                        mid_price_bps=order.mid_price_bps,
                        execution_algo="SINGLE",
                        status="REJECTED",
                        rejection_reason=f"{reason.name}: {msg}",
                        created_at="2026-12-08T12:00:00+00:00",
                        updated_at="2026-12-08T12:00:00+00:00",
                    )
                )

            risk_gate = RiskGate(
                on_approved=order_mgr.on_order,
                cfg=cfg,
                on_rejected=on_rejected,
            )
            portfolio = PortfolioConstructor(on_order=risk_gate.on_order, cfg=cfg)
            portfolio.update_mid_price("AAPL", 1_890_000)
            risk_gate.update_mid_price("AAPL", 189.0)

            sig = AlphaSignal(
                symbol="AAPL",
                signal=0.8,
                confidence=0.9,
                target_qty=100,
                limit_price_bps=1_890_000,
                generated_at=datetime.now(timezone.utc),
                source_file="AAPL.json",
            )
            db.signals.insert(
                AlphaSignalRecord(
                    signal_id=sig.signal_id,
                    session_id=session.session_id,
                    symbol=sig.symbol,
                    signal_value=sig.signal,
                    confidence=sig.confidence,
                    target_qty=sig.target_qty,
                    limit_price_bps=sig.limit_price_bps,
                    source_file=sig.source_file,
                    generated_at=sig.generated_at.isoformat(),
                    ingested_at=sig.generated_at.isoformat(),
                )
            )
            portfolio.on_signal(sig)

            orders = db.orders.list_by_session(session.session_id)
            assert len(orders) == 1
            assert orders[0].signal_id == sig.signal_id
            assert orders[0].mid_price_bps == 1_890_000
            assert orders[0].status == "SENT"

            slices = db.order_slices.list_for_order(orders[0].order_id)
            assert len(slices) == 1
            assert slices[0].dispatch_status == "SENT"

            # Simulate fill arriving from C++ engine
            fill = {
                "trade_id": 1,
                "symbol": "AAPL",
                "price_bps": 1_889_000,
                "quantity": orders[0].requested_qty,
                "maker_order_id": 100,
                "taker_order_id": 101,
                "our_side": "BUY",
                "taker_side": "SELL",
                "timestamp_ms": int(time.time() * 1000),
            }
            matched_order_id = order_mgr.on_fill(fill)
            assert matched_order_id == orders[0].order_id
            pnl_tracker.on_fill(fill, order_id=matched_order_id)

            exec_summary = db.order_execution_summary(session.session_id)
            assert exec_summary[0]["status"] == "FILLED"
            assert exec_summary[0]["fill_rate"] == pytest.approx(1.0)
            assert exec_summary[0]["slice_count"] == 1

            history = db.trade_history(session.session_id)
            assert len(history) == 1
            assert history[0]["order_id"] == orders[0].order_id
            assert history[0]["signal_id"] == sig.signal_id
            assert history[0]["slippage_bps"] == -1000   # bought 1000 bps cheaper than mid

            # Trigger oversized rejection & circuit breaker event
            risk_gate.on_order(Order("AAPL", "BUY", "LIMIT", 5000, 1_890_000))
            assert len(rejected_records) == 1

            event_id = db.circuit_breakers.insert(
                CircuitBreakerEventRecord(
                    session_id=session.session_id,
                    daily_pnl_usd=-550.0,
                    loss_limit_usd=500.0,
                    market_open_minutes=15,
                    triggered_at="2026-12-08T12:15:00+00:00",
                )
            )
            db.circuit_breakers.attach_postmortem(event_id, "Post-mortem report")
            events = db.circuit_breakers.list_for_session(session.session_id)
            assert len(events) == 1
            assert events[0].postmortem_text == "Post-mortem report"

        db.close()

    def test_wing_a_orchestrator_persists_session_signals_orders_fills_and_stop(self, tmp_path, monkeypatch):
        import config.settings as cfg_mod
        import main as main_mod

        db_file = tmp_path / "wing_a_main.db"
        monkeypatch.setattr(cfg_mod.settings.db, "sqlite_path", str(db_file))

        with patch("zmq.Context.instance") as mock_ctx:
            mock_socket = MagicMock()
            mock_ctx.return_value.socket.return_value = mock_socket

            wing = main_mod.WingA()
            session_id = wing.session.session_id

            wing._on_quote("AAPL", 188.95, 189.05)
            sig = AlphaSignal(
                symbol="AAPL",
                signal=0.8,
                confidence=0.9,
                target_qty=50,
                limit_price_bps=1_890_000,
                generated_at=datetime.now(timezone.utc),
                source_file="AAPL_test.json",
            )
            wing._on_signal(sig)

            orders = wing.db.orders.list_by_session(session_id)
            assert len(orders) == 1
            assert orders[0].status == "SENT"

            wing._on_fill_from_engine({
                "trade_id": 1,
                "symbol": "AAPL",
                "price_bps": 1_890_000,
                "quantity": orders[0].requested_qty,
                "maker_order_id": 10,
                "taker_order_id": 11,
                "our_side": "BUY",
                "taker_side": "SELL",
                "timestamp_ms": int(time.time() * 1000),
            })

            assert wing.db.trades.count(session_id) == 1
            assert len(wing.db.signals.list_by_session(session_id)) == 1
            assert wing.db.orders.get(orders[0].order_id).status == "FILLED"

            wing.stop()

        ro = TradeDatabase.open_readonly(db_file)
        sessions = ro.sessions.list_all()
        assert len(sessions) == 1
        assert sessions[0].ended_at is not None
        assert len(ro.trade_history(session_id)) == 1
        ro.close()
