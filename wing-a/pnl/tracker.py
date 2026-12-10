# wing_a/pnl/tracker.py
# ─────────────────────────────────────────────────────────────────────────────
#  PNL TRACKER
#  Receives fills from FillSubscriber.
#  Maintains running positions and PnL (realised + unrealised).
#  Persists every fill, position update, and PnL snapshot to Wing A's
#  mandatory SQLite 3NF database.
#  Notifies RiskGate and PortfolioConstructor of position changes.
# ─────────────────────────────────────────────────────────────────────────────

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional

from config.settings import Settings, settings as default_settings
from db.models import (
    PnLSnapshotRecord,
    PositionRecord,
    TradeRecord,
    ms_to_utc_iso,
    utc_now_iso,
)
from db.store import TradeDatabase

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
#  POSITION + PNL STATE
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class PositionState:
    symbol:            str
    net_quantity:      int    = 0
    avg_cost_bps:      int    = 0      # VWAP cost basis
    realised_pnl_bps:  int    = 0      # From closed trades (locked in)
    unrealised_pnl_bps: int   = 0      # Mark-to-market on open position
    last_price_bps:    int    = 0      # Latest mid-price for MTM

    @property
    def total_pnl_usd(self) -> float:
        total_bps = self.realised_pnl_bps + self.unrealised_pnl_bps
        return total_bps / 10_000.0

    def mark_to_market(self, mid_bps: int) -> None:
        """Recompute unrealised PnL at current market price."""
        self.last_price_bps = mid_bps
        self.unrealised_pnl_bps = (
            self.net_quantity * (mid_bps - self.avg_cost_bps)
        )

    def apply_fill(self, side: str, qty: int, fill_price_bps: int) -> int:
        """
        Update position and cost basis from a fill.
        Returns realised PnL in bps for this fill (0 if adding to position).
        """
        delta = qty if side == "BUY" else -qty
        realised = 0

        if self.net_quantity == 0:
            # Opening new position
            self.avg_cost_bps = fill_price_bps
        elif (self.net_quantity > 0 and delta > 0) or (self.net_quantity < 0 and delta < 0):
            # Adding to existing position — update VWAP cost
            total_qty = self.net_quantity + delta
            if total_qty != 0:
                self.avg_cost_bps = (
                    (self.net_quantity * self.avg_cost_bps + delta * fill_price_bps)
                    // total_qty
                )
        else:
            # Reducing or flipping position — realise PnL
            closed_qty = min(abs(self.net_quantity), abs(delta))
            pnl_per_share = fill_price_bps - self.avg_cost_bps
            sign = 1 if self.net_quantity > 0 else -1
            realised = closed_qty * pnl_per_share * sign
            self.realised_pnl_bps += realised

        self.net_quantity += delta
        return realised


# ─────────────────────────────────────────────────────────────────────────────
#  PNL TRACKER
# ─────────────────────────────────────────────────────────────────────────────

class PnLTracker:
    """
    Stateful position and PnL book backed by mandatory SQLite persistence.
    """

    def __init__(
        self,
        on_position_update: Callable[[str, int, int], None],  # (symbol, net_qty, avg_cost_bps)
        on_pnl_update: Callable[[str, float, float], None],   # (symbol, realised_usd, unrealised_usd)
        cfg: Settings = default_settings,
        db: Optional[TradeDatabase] = None,
    ):
        self._on_position_update = on_position_update   # → PortfolioConstructor + RiskGate
        self._on_pnl_update = on_pnl_update             # → Dashboard
        self._cfg = cfg

        # Mandatory SQLite persistence — fail loudly if DB initialization fails.
        self._db: TradeDatabase = db if db is not None else TradeDatabase(cfg)
        self._session_id: str = self._db.ensure_session(cfg)

        self._positions: Dict[str, PositionState] = {
            sym: PositionState(symbol=sym) for sym in cfg.symbols
        }
        self._last_snapshot_ts: Dict[str, float] = {}

        # Paper-trading cash ledger — starts at cfg.starting_cash_usd and moves
        # only in on_fill(): a BUY fill debits qty × price, a SELL fill credits
        # it. This is the "wallet" half of the accounting; PositionState above
        # is the "holdings" half.
        self._cash_usd: float = cfg.starting_cash_usd

    @property
    def db(self) -> TradeDatabase:
        return self._db

    @property
    def session_id(self) -> str:
        return self._session_id

    def on_fill(self, fill: dict, order_id: Optional[str] = None) -> float:
        """
        Called by FillSubscriber for every confirmed fill from C++ engine.
        Updates position, computes PnL, persists atomically to SQLite,
        notifies downstream callbacks, and returns realised PnL in USD.
        """
        symbol         = fill["symbol"]
        qty            = int(fill["quantity"])
        fill_price_bps = int(fill["price_bps"])
        trade_id       = int(fill["trade_id"])
        timestamp_ms   = int(fill["timestamp_ms"])
        maker_order_id = fill.get("maker_order_id")
        taker_order_id = fill.get("taker_order_id")

        # our_side (execution_engine.hpp::trade_to_json) is the side of OUR
        # position change. Require explicit valid sides rather than silently
        # defaulting to BUY when a payload is malformed.
        if "our_side" not in fill or "taker_side" not in fill:
            raise ValueError(
                f"Fill payload missing required 'our_side'/'taker_side': keys={sorted(fill.keys())}"
            )
        side = fill["our_side"]
        taker_side = fill["taker_side"]
        if side not in ("BUY", "SELL") or taker_side not in ("BUY", "SELL"):
            raise ValueError(
                f"Invalid fill sides: our_side={side!r}, taker_side={taker_side!r}"
            )

        if symbol not in self._positions:
            logger.warning("Fill for unknown symbol %s — skipping", symbol)
            return 0.0

        pos = self._positions[symbol]

        realised_bps = pos.apply_fill(side, qty, fill_price_bps)
        realised_usd = realised_bps / 10_000.0
        unrealised_usd = pos.unrealised_pnl_bps / 10_000.0

        # Cash ledger: a BUY spends cash, a SELL raises it.
        fill_notional_usd = qty * (fill_price_bps / 10_000.0)
        self._cash_usd += -fill_notional_usd if side == "BUY" else fill_notional_usd

        logger.info(
            "[%s] Fill: side=%s qty=%d price=$%.2f realised=$%.2f pos=%d cash=$%.2f",
            symbol, side, qty, fill_price_bps / 10_000,
            realised_usd, pos.net_quantity, self._cash_usd
        )

        # Persist trade, updated position, and PnL snapshot atomically to SQLite
        now_iso = utc_now_iso()
        executed_iso = ms_to_utc_iso(timestamp_ms)
        trade_record = TradeRecord(
            session_id=self._session_id,
            order_id=order_id,
            symbol=symbol,
            engine_trade_id=trade_id,
            maker_order_id=int(maker_order_id) if maker_order_id is not None else None,
            taker_order_id=int(taker_order_id) if taker_order_id is not None else None,
            our_side=side,
            taker_side=taker_side,
            price_bps=fill_price_bps,
            quantity=qty,
            realised_pnl_bps=realised_bps,
            executed_at=executed_iso,
            recorded_at=now_iso,
        )
        pos_record = self._to_position_record(pos, now_iso)
        snapshot_record = PnLSnapshotRecord(
            session_id=self._session_id,
            symbol=symbol,
            net_quantity=pos.net_quantity,
            mid_price_bps=pos.last_price_bps or fill_price_bps,
            realised_pnl_bps=pos.realised_pnl_bps,
            unrealised_pnl_bps=pos.unrealised_pnl_bps,
            snapshot_at=now_iso,
        )
        self._db.record_fill_and_position(trade_record, pos_record, snapshot_record)
        self._last_snapshot_ts[symbol] = time.monotonic()

        # Notify downstream
        self._on_position_update(symbol, pos.net_quantity, pos.avg_cost_bps)
        self._on_pnl_update(symbol, realised_usd, unrealised_usd)
        return realised_usd

    def on_market_price(self, symbol: str, mid_bps: int) -> None:
        """Mark-to-market all positions at current price and periodically snapshot."""
        if symbol not in self._positions:
            return
        pos = self._positions[symbol]
        pos.mark_to_market(mid_bps)
        self._on_pnl_update(
            symbol,
            pos.realised_pnl_bps / 10_000.0,
            pos.unrealised_pnl_bps / 10_000.0,
        )

        interval = self._cfg.db.pnl_snapshot_interval_s
        now_mono = time.monotonic()
        last_ts = self._last_snapshot_ts.get(symbol, 0.0)
        if (
            interval > 0
            and (now_mono - last_ts) >= interval
            and (pos.net_quantity != 0 or pos.realised_pnl_bps != 0)
        ):
            now_iso = utc_now_iso()
            self._db.positions.upsert(self._to_position_record(pos, now_iso))
            self._db.pnl_snapshots.insert(
                PnLSnapshotRecord(
                    session_id=self._session_id,
                    symbol=symbol,
                    net_quantity=pos.net_quantity,
                    mid_price_bps=mid_bps,
                    realised_pnl_bps=pos.realised_pnl_bps,
                    unrealised_pnl_bps=pos.unrealised_pnl_bps,
                    snapshot_at=now_iso,
                )
            )
            self._last_snapshot_ts[symbol] = now_mono

    def total_pnl_usd(self) -> float:
        return sum(p.total_pnl_usd for p in self._positions.values())

    def get_position(self, symbol: str) -> Optional[PositionState]:
        return self._positions.get(symbol)

    @property
    def cash_usd(self) -> float:
        """Remaining paper-trading cash — starts at cfg.starting_cash_usd."""
        return self._cash_usd

    def equity_usd(self) -> float:
        """
        Cash still sitting there + the mark-to-market value of every
        holding. Should always equal starting_cash_usd + total_pnl_usd() —
        that identity is the sanity check that the cash ledger and the
        mark-to-market ledger agree with each other.
        """
        market_value = sum(
            p.net_quantity * (p.last_price_bps or p.avg_cost_bps) / 10_000.0
            for p in self._positions.values()
        )
        return self._cash_usd + market_value

    def _to_position_record(self, pos: PositionState, updated_at: str) -> PositionRecord:
        return PositionRecord(
            session_id=self._session_id,
            symbol=pos.symbol,
            net_quantity=pos.net_quantity,
            avg_cost_bps=pos.avg_cost_bps,
            realised_pnl_bps=pos.realised_pnl_bps,
            unrealised_pnl_bps=pos.unrealised_pnl_bps,
            last_price_bps=pos.last_price_bps,
            updated_at=updated_at,
        )
