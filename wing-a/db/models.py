"""Typed 3NF table objects (row models) for Wing A's SQLite trade database.

Each dataclass mirrors one normalized SQLite table in ``wing-a/db/schema.sql``.
Prices and realised/unrealised PnL are stored canonically as integer basis
points (1 USD = 10,000 bps) to avoid floating-point rounding drift, while
convenience properties expose USD equivalents for analysis.
"""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from typing import Any, ClassVar, Optional, Type, TypeVar

BPS_PER_USD = 10_000.0

T = TypeVar("T", bound="BaseRecord")


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601."""
    return datetime.now(timezone.utc).isoformat()


def ms_to_utc_iso(timestamp_ms: int) -> str:
    """Convert Unix epoch milliseconds to a UTC ISO-8601 string."""
    return datetime.fromtimestamp(timestamp_ms / 1000.0, tz=timezone.utc).isoformat()


@dataclass(frozen=True)
class BaseRecord:
    """Common serialization and row-hydration helpers for table dataclasses."""

    TABLE_NAME: ClassVar[str] = ""
    AUTOINCREMENT_PK: ClassVar[Optional[str]] = None

    @classmethod
    def column_names(cls) -> tuple[str, ...]:
        """Return ordered database column names for this table object."""
        return tuple(f.name for f in fields(cls))

    @classmethod
    def from_row(cls: Type[T], row: sqlite3.Row) -> T:
        """Hydrate a table object from a ``sqlite3.Row``."""
        data = {col: row[col] for col in cls.column_names()}
        return cls(**data)

    def to_params(self, include_auto_pk: bool = False) -> dict[str, Any]:
        """Convert this record into a SQLite parameter dictionary."""
        params = asdict(self)
        auto_pk = self.AUTOINCREMENT_PK
        if not include_auto_pk and auto_pk and params.get(auto_pk) is None:
            params.pop(auto_pk, None)
        return params


@dataclass(frozen=True)
class Instrument(BaseRecord):
    """Reference dimension row in ``instruments``."""

    TABLE_NAME: ClassVar[str] = "instruments"

    symbol: str
    asset_class: str = "EQUITY"
    currency: str = "USD"
    is_active: int = 1
    created_at: str = ""


@dataclass(frozen=True)
class TradingSession(BaseRecord):
    """Execution run metadata row in ``trading_sessions``."""

    TABLE_NAME: ClassVar[str] = "trading_sessions"

    session_id: str
    mode: str
    starting_cash_usd: float
    max_daily_loss_usd: float
    max_total_notional_usd: float
    target_annual_vol: float
    started_at: str
    ended_at: Optional[str] = None


@dataclass(frozen=True)
class AlphaSignalRecord(BaseRecord):
    """Validated Wing B signal persisted in ``alpha_signals``."""

    TABLE_NAME: ClassVar[str] = "alpha_signals"

    signal_id: str
    session_id: str
    symbol: str
    signal_value: float
    confidence: float
    target_qty: int
    limit_price_bps: int
    generated_at: str
    ingested_at: str
    source_file: Optional[str] = None

    @property
    def limit_price_usd(self) -> float:
        return self.limit_price_bps / BPS_PER_USD


@dataclass(frozen=True)
class OrderRecord(BaseRecord):
    """Parent order intent and lifecycle status row in ``orders``."""

    TABLE_NAME: ClassVar[str] = "orders"

    order_id: str
    session_id: str
    symbol: str
    side: str
    order_type: str
    requested_qty: int
    limit_price_bps: int
    execution_algo: str
    status: str
    created_at: str
    updated_at: str
    signal_id: Optional[str] = None
    mid_price_bps: Optional[int] = None
    rejection_reason: Optional[str] = None

    @property
    def limit_price_usd(self) -> float:
        return self.limit_price_bps / BPS_PER_USD

    @property
    def mid_price_usd(self) -> Optional[float]:
        return (self.mid_price_bps / BPS_PER_USD) if self.mid_price_bps is not None else None


@dataclass(frozen=True)
class OrderSliceRecord(BaseRecord):
    """Child ZMQ dispatch slice row in ``order_slices``."""

    TABLE_NAME: ClassVar[str] = "order_slices"
    AUTOINCREMENT_PK: ClassVar[Optional[str]] = "slice_id"

    order_id: str
    slice_index: int
    quantity: int
    price_bps: int
    order_type: str
    dispatch_status: str
    retry_count: int
    sent_at: str
    slice_id: Optional[int] = None

    @property
    def price_usd(self) -> float:
        return self.price_bps / BPS_PER_USD


@dataclass(frozen=True)
class TradeRecord(BaseRecord):
    """Executed fill row in ``trades``."""

    TABLE_NAME: ClassVar[str] = "trades"
    AUTOINCREMENT_PK: ClassVar[Optional[str]] = "trade_pk"

    session_id: str
    symbol: str
    engine_trade_id: int
    our_side: str
    taker_side: str
    price_bps: int
    quantity: int
    executed_at: str
    recorded_at: str
    order_id: Optional[str] = None
    maker_order_id: Optional[int] = None
    taker_order_id: Optional[int] = None
    realised_pnl_bps: int = 0
    trade_pk: Optional[int] = None

    @property
    def price_usd(self) -> float:
        return self.price_bps / BPS_PER_USD

    @property
    def notional_usd(self) -> float:
        return self.quantity * self.price_usd

    @property
    def realised_pnl_usd(self) -> float:
        return self.realised_pnl_bps / BPS_PER_USD

    @property
    def signed_quantity(self) -> int:
        return self.quantity if self.our_side == "BUY" else -self.quantity

    @property
    def cash_delta_usd(self) -> float:
        return -self.notional_usd if self.our_side == "BUY" else self.notional_usd


@dataclass(frozen=True)
class PositionRecord(BaseRecord):
    """Net position and cost-basis row in ``positions``."""

    TABLE_NAME: ClassVar[str] = "positions"

    session_id: str
    symbol: str
    net_quantity: int
    avg_cost_bps: int
    realised_pnl_bps: int
    unrealised_pnl_bps: int
    last_price_bps: int
    updated_at: str

    @property
    def avg_cost_usd(self) -> float:
        return self.avg_cost_bps / BPS_PER_USD

    @property
    def last_price_usd(self) -> float:
        return self.last_price_bps / BPS_PER_USD

    @property
    def realised_pnl_usd(self) -> float:
        return self.realised_pnl_bps / BPS_PER_USD

    @property
    def unrealised_pnl_usd(self) -> float:
        return self.unrealised_pnl_bps / BPS_PER_USD

    @property
    def total_pnl_usd(self) -> float:
        return (self.realised_pnl_bps + self.unrealised_pnl_bps) / BPS_PER_USD

    @property
    def market_value_usd(self) -> float:
        mark_bps = self.last_price_bps or self.avg_cost_bps
        return self.net_quantity * (mark_bps / BPS_PER_USD)


@dataclass(frozen=True)
class PnLSnapshotRecord(BaseRecord):
    """Point-in-time PnL mark row in ``pnl_snapshots``."""

    TABLE_NAME: ClassVar[str] = "pnl_snapshots"
    AUTOINCREMENT_PK: ClassVar[Optional[str]] = "snapshot_id"

    session_id: str
    symbol: str
    net_quantity: int
    mid_price_bps: int
    realised_pnl_bps: int
    unrealised_pnl_bps: int
    snapshot_at: str
    snapshot_id: Optional[int] = None

    @property
    def mid_price_usd(self) -> float:
        return self.mid_price_bps / BPS_PER_USD

    @property
    def realised_pnl_usd(self) -> float:
        return self.realised_pnl_bps / BPS_PER_USD

    @property
    def unrealised_pnl_usd(self) -> float:
        return self.unrealised_pnl_bps / BPS_PER_USD

    @property
    def total_pnl_bps(self) -> int:
        return self.realised_pnl_bps + self.unrealised_pnl_bps

    @property
    def total_pnl_usd(self) -> float:
        return self.total_pnl_bps / BPS_PER_USD


@dataclass(frozen=True)
class CircuitBreakerEventRecord(BaseRecord):
    """Daily-loss halt record in ``circuit_breaker_events``."""

    TABLE_NAME: ClassVar[str] = "circuit_breaker_events"
    AUTOINCREMENT_PK: ClassVar[Optional[str]] = "event_id"

    session_id: str
    daily_pnl_usd: float
    loss_limit_usd: float
    market_open_minutes: int
    triggered_at: str
    postmortem_text: Optional[str] = None
    postmortem_at: Optional[str] = None
    event_id: Optional[int] = None
