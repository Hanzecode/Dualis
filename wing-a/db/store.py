"""Mandatory SQLite persistence layer and table gateway objects for Wing A.

Usage in production:
    db = TradeDatabase(settings)
    session = db.start_session(settings)

Usage in later analysis (notebooks / scripts):
    from db import TradeDatabase
    db = TradeDatabase.open_readonly("data/wing_a_trades.db")
    fills = db.trades.list_by_symbol("AAPL")
    summary = db.trade_history(session_id=session.session_id)
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any, Generic, Iterable, Optional, Type, TypeVar
from uuid import uuid4

from config.settings import Settings, settings as default_settings
from db.models import (
    AlphaSignalRecord,
    BaseRecord,
    CircuitBreakerEventRecord,
    Instrument,
    OrderRecord,
    OrderSliceRecord,
    PnLSnapshotRecord,
    PositionRecord,
    TradeRecord,
    TradingSession,
    utc_now_iso,
)

logger = logging.getLogger(__name__)

SCHEMA_SQL_PATH = Path(__file__).resolve().with_name("schema.sql")
VIEWS_SQL_PATH = Path(__file__).resolve().with_name("views.sql")

T = TypeVar("T", bound=BaseRecord)


class BaseTable(Generic[T]):
    """Generic SQLite table gateway providing typed inserts and queries."""

    model: Type[T]

    def __init__(self, db: "TradeDatabase"):
        self._db = db

    def _insert_sql(self, params: dict[str, Any], or_ignore: bool = False) -> str:
        cols = list(params.keys())
        col_sql = ", ".join(cols)
        val_sql = ", ".join(f":{col}" for col in cols)
        verb = "INSERT OR IGNORE" if or_ignore else "INSERT"
        return f"{verb} INTO {self.model.TABLE_NAME} ({col_sql}) VALUES ({val_sql})"

    def _insert(self, record: T, or_ignore: bool = False) -> int:
        params = record.to_params()
        sql = self._insert_sql(params, or_ignore=or_ignore)
        with self._db._lock, self._db._conn:
            cur = self._db._conn.execute(sql, params)
            return int(cur.lastrowid or 0)

    def _select_many(
        self,
        where: str = "",
        params: tuple[Any, ...] = (),
        order_by: str = "",
        limit: Optional[int] = None,
    ) -> list[T]:
        sql = f"SELECT * FROM {self.model.TABLE_NAME}"
        if where:
            sql += f" WHERE {where}"
        if order_by:
            sql += f" ORDER BY {order_by}"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        with self._db._lock:
            rows = self._db._conn.execute(sql, params).fetchall()
        return [self.model.from_row(row) for row in rows]

    def _select_one(self, where: str, params: tuple[Any, ...]) -> Optional[T]:
        rows = self._select_many(where=where, params=params, limit=1)
        return rows[0] if rows else None


class InstrumentTable(BaseTable[Instrument]):
    model = Instrument

    def upsert(
        self,
        symbol: str,
        asset_class: str = "EQUITY",
        currency: str = "USD",
        is_active: int = 1,
    ) -> Instrument:
        clean = symbol.strip().upper()
        if not clean:
            raise ValueError("Instrument symbol must not be empty")
        record = Instrument(
            symbol=clean,
            asset_class=asset_class,
            currency=currency,
            is_active=is_active,
            created_at=utc_now_iso(),
        )
        with self._db._lock, self._db._conn:
            self._db._conn.execute(
                """
                INSERT INTO instruments (symbol, asset_class, currency, is_active, created_at)
                VALUES (:symbol, :asset_class, :currency, :is_active, :created_at)
                ON CONFLICT(symbol) DO UPDATE SET
                    asset_class = excluded.asset_class,
                    currency    = excluded.currency,
                    is_active   = excluded.is_active
                """,
                record.to_params(),
            )
        return record

    def upsert_many(self, symbols: Iterable[str]) -> None:
        now = utc_now_iso()
        records = [
            {
                "symbol": s.strip().upper(),
                "asset_class": "EQUITY",
                "currency": "USD",
                "is_active": 1,
                "created_at": now,
            }
            for s in symbols
            if s and s.strip()
        ]
        if not records:
            return
        with self._db._lock, self._db._conn:
            self._db._conn.executemany(
                """
                INSERT INTO instruments (symbol, asset_class, currency, is_active, created_at)
                VALUES (:symbol, :asset_class, :currency, :is_active, :created_at)
                ON CONFLICT(symbol) DO UPDATE SET
                    is_active = excluded.is_active
                """,
                records,
            )

    def get(self, symbol: str) -> Optional[Instrument]:
        return self._select_one("symbol = ?", (symbol.strip().upper(),))

    def list_all(self) -> list[Instrument]:
        return self._select_many(order_by="symbol ASC")


class TradingSessionTable(BaseTable[TradingSession]):
    model = TradingSession

    def insert(self, session: TradingSession) -> TradingSession:
        self._insert(session)
        return session

    def end(self, session_id: str, ended_at: Optional[str] = None) -> None:
        ts = ended_at or utc_now_iso()
        with self._db._lock, self._db._conn:
            self._db._conn.execute(
                "UPDATE trading_sessions SET ended_at = ? WHERE session_id = ?",
                (ts, session_id),
            )

    def get(self, session_id: str) -> Optional[TradingSession]:
        return self._select_one("session_id = ?", (session_id,))

    def latest(self) -> Optional[TradingSession]:
        rows = self._select_many(order_by="started_at DESC, rowid DESC", limit=1)
        return rows[0] if rows else None

    def list_all(self) -> list[TradingSession]:
        return self._select_many(order_by="started_at DESC, rowid DESC")


class AlphaSignalTable(BaseTable[AlphaSignalRecord]):
    model = AlphaSignalRecord

    def insert(self, record: AlphaSignalRecord) -> AlphaSignalRecord:
        self._insert(record)
        return record

    def get(self, signal_id: str) -> Optional[AlphaSignalRecord]:
        return self._select_one("signal_id = ?", (signal_id,))

    def list_by_session(self, session_id: str) -> list[AlphaSignalRecord]:
        return self._select_many(
            where="session_id = ?",
            params=(session_id,),
            order_by="ingested_at ASC",
        )

    def list_by_symbol(
        self, symbol: str, limit: Optional[int] = None
    ) -> list[AlphaSignalRecord]:
        return self._select_many(
            where="symbol = ?",
            params=(symbol.upper(),),
            order_by="ingested_at DESC",
            limit=limit,
        )


class OrderTable(BaseTable[OrderRecord]):
    model = OrderRecord

    def insert(self, record: OrderRecord) -> OrderRecord:
        self._insert(record)
        return record

    def update_status(
        self,
        order_id: str,
        status: str,
        rejection_reason: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        with self._db._lock, self._db._conn:
            self._db._conn.execute(
                """
                UPDATE orders
                SET status = ?,
                    rejection_reason = COALESCE(?, rejection_reason),
                    updated_at = ?
                WHERE order_id = ?
                """,
                (status, rejection_reason, now, order_id),
            )

    def get(self, order_id: str) -> Optional[OrderRecord]:
        return self._select_one("order_id = ?", (order_id,))

    def list_by_session(self, session_id: str) -> list[OrderRecord]:
        return self._select_many(
            where="session_id = ?",
            params=(session_id,),
            order_by="created_at ASC",
        )


class OrderSliceTable(BaseTable[OrderSliceRecord]):
    model = OrderSliceRecord

    def insert(self, record: OrderSliceRecord) -> int:
        return self._insert(record)

    def list_for_order(self, order_id: str) -> list[OrderSliceRecord]:
        return self._select_many(
            where="order_id = ?",
            params=(order_id,),
            order_by="slice_index ASC",
        )


class TradeTable(BaseTable[TradeRecord]):
    model = TradeRecord

    def insert(self, record: TradeRecord, ignore_duplicates: bool = True) -> int:
        return self._insert(record, or_ignore=ignore_duplicates)

    def get(self, trade_pk: int) -> Optional[TradeRecord]:
        return self._select_one("trade_pk = ?", (trade_pk,))

    def list_by_session(self, session_id: str) -> list[TradeRecord]:
        return self._select_many(
            where="session_id = ?",
            params=(session_id,),
            order_by="executed_at ASC, trade_pk ASC",
        )

    def list_by_symbol(
        self, symbol: str, limit: Optional[int] = None
    ) -> list[TradeRecord]:
        return self._select_many(
            where="symbol = ?",
            params=(symbol.upper(),),
            order_by="executed_at DESC, trade_pk DESC",
            limit=limit,
        )

    def list_recent(self, limit: int = 100) -> list[TradeRecord]:
        return self._select_many(
            order_by="executed_at DESC, trade_pk DESC",
            limit=limit,
        )

    def count(self, session_id: Optional[str] = None) -> int:
        sql = "SELECT COUNT(*) FROM trades"
        params: tuple[Any, ...] = ()
        if session_id is not None:
            sql += " WHERE session_id = ?"
            params = (session_id,)
        with self._db._lock:
            row = self._db._conn.execute(sql, params).fetchone()
        return int(row[0]) if row else 0


class PositionTable(BaseTable[PositionRecord]):
    model = PositionRecord

    def upsert(self, record: PositionRecord) -> PositionRecord:
        with self._db._lock, self._db._conn:
            self._db._conn.execute(self._UPSERT_SQL, record.to_params())
        return record

    _UPSERT_SQL = """
        INSERT INTO positions (
            session_id, symbol, net_quantity, avg_cost_bps,
            realised_pnl_bps, unrealised_pnl_bps, last_price_bps, updated_at
        ) VALUES (
            :session_id, :symbol, :net_quantity, :avg_cost_bps,
            :realised_pnl_bps, :unrealised_pnl_bps, :last_price_bps, :updated_at
        )
        ON CONFLICT (session_id, symbol) DO UPDATE SET
            net_quantity       = excluded.net_quantity,
            avg_cost_bps       = excluded.avg_cost_bps,
            realised_pnl_bps   = excluded.realised_pnl_bps,
            unrealised_pnl_bps = excluded.unrealised_pnl_bps,
            last_price_bps     = excluded.last_price_bps,
            updated_at         = excluded.updated_at
    """

    def get(self, session_id: str, symbol: str) -> Optional[PositionRecord]:
        return self._select_one(
            "session_id = ? AND symbol = ?", (session_id, symbol.upper())
        )

    def list_for_session(self, session_id: str) -> list[PositionRecord]:
        return self._select_many(
            where="session_id = ?",
            params=(session_id,),
            order_by="symbol ASC",
        )


class PnLSnapshotTable(BaseTable[PnLSnapshotRecord]):
    model = PnLSnapshotRecord

    def insert(self, record: PnLSnapshotRecord) -> int:
        return self._insert(record)

    def list_for_session(
        self, session_id: str, symbol: Optional[str] = None
    ) -> list[PnLSnapshotRecord]:
        if symbol is not None:
            return self._select_many(
                where="session_id = ? AND symbol = ?",
                params=(session_id, symbol.upper()),
                order_by="snapshot_at ASC, snapshot_id ASC",
            )
        return self._select_many(
            where="session_id = ?",
            params=(session_id,),
            order_by="snapshot_at ASC, snapshot_id ASC",
        )


class CircuitBreakerEventTable(BaseTable[CircuitBreakerEventRecord]):
    model = CircuitBreakerEventRecord

    def insert(self, record: CircuitBreakerEventRecord) -> int:
        return self._insert(record)

    def attach_postmortem(
        self,
        event_id: int,
        postmortem_text: str,
        postmortem_at: Optional[str] = None,
    ) -> None:
        ts = postmortem_at or utc_now_iso()
        with self._db._lock, self._db._conn:
            self._db._conn.execute(
                """
                UPDATE circuit_breaker_events
                SET postmortem_text = ?, postmortem_at = ?
                WHERE event_id = ?
                """,
                (postmortem_text, ts, event_id),
            )

    def list_for_session(self, session_id: str) -> list[CircuitBreakerEventRecord]:
        return self._select_many(
            where="session_id = ?",
            params=(session_id,),
            order_by="triggered_at ASC, event_id ASC",
        )


class TradeDatabase:
    """Mandatory SQLite persistence manager for Wing A.

    Owns the SQLite connection, enforces foreign keys and WAL journaling,
    initializes the 3NF schema and analytical views on startup, and exposes
    one typed table object per relation.
    """

    def __init__(
        self,
        cfg: Settings = default_settings,
        db_path: Optional[str | Path] = None,
        readonly: bool = False,
    ):
        self._cfg = cfg
        raw_path = str(db_path if db_path is not None else cfg.db.sqlite_path)
        self._is_memory = raw_path == ":memory:" or raw_path.startswith("file::memory:")
        self._db_path = raw_path
        self._readonly = readonly
        self._lock = threading.RLock()
        self._active_session_id: Optional[str] = None

        self._conn = self._open_connection()

        # Table gateway objects
        self.instruments = InstrumentTable(self)
        self.sessions = TradingSessionTable(self)
        self.signals = AlphaSignalTable(self)
        self.orders = OrderTable(self)
        self.order_slices = OrderSliceTable(self)
        self.trades = TradeTable(self)
        self.positions = PositionTable(self)
        self.pnl_snapshots = PnLSnapshotTable(self)
        self.circuit_breakers = CircuitBreakerEventTable(self)

        if not readonly:
            self.init_schema()

        logger.info("Wing A SQLite database ready: path=%s", self._db_path)

    @classmethod
    def open_readonly(cls, db_path: str | Path) -> "TradeDatabase":
        """Open an existing Wing A SQLite database in read-only mode for analysis."""
        path = Path(db_path).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"Wing A SQLite database not found: {path}")
        return cls(db_path=str(path), readonly=True)

    @property
    def db_path(self) -> str:
        return self._db_path

    @property
    def active_session_id(self) -> Optional[str]:
        return self._active_session_id

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def _open_connection(self) -> sqlite3.Connection:
        if self._readonly:
            uri = f"file:{self._db_path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        else:
            if not self._is_memory:
                Path(self._db_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._db_path, check_same_thread=False)

        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        if not self._readonly and not self._is_memory:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def init_schema(self) -> None:
        """Apply 3NF base tables, indexes, and analytical SQL views."""
        schema_sql = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
        views_sql = VIEWS_SQL_PATH.read_text(encoding="utf-8")
        with self._lock:
            self._conn.executescript(schema_sql)
            self._conn.executescript(views_sql)
            # executescript issues an implicit COMMIT; re-assert foreign_keys on connection
            self._conn.execute("PRAGMA foreign_keys = ON")

    def start_session(
        self,
        cfg: Optional[Settings] = None,
        mode: str = "PAPER",
        session_id: Optional[str] = None,
    ) -> TradingSession:
        """Sync reference instruments and open a new trading_sessions row."""
        active_cfg = cfg or self._cfg
        sid = session_id or str(uuid4())
        now = utc_now_iso()

        self.instruments.upsert_many(active_cfg.symbols)
        session = TradingSession(
            session_id=sid,
            mode=mode,
            starting_cash_usd=float(active_cfg.starting_cash_usd),
            max_daily_loss_usd=float(active_cfg.risk.max_daily_loss_usd),
            max_total_notional_usd=float(active_cfg.risk.max_total_notional_usd),
            target_annual_vol=float(active_cfg.portfolio.target_annual_vol),
            started_at=now,
        )
        self.sessions.insert(session)

        # Seed flat position rows for every configured instrument in this session.
        seed_rows = [
            {
                "session_id": sid,
                "symbol": sym.strip().upper(),
                "net_quantity": 0,
                "avg_cost_bps": 0,
                "realised_pnl_bps": 0,
                "unrealised_pnl_bps": 0,
                "last_price_bps": 0,
                "updated_at": now,
            }
            for sym in active_cfg.symbols
            if sym and sym.strip()
        ]
        if seed_rows:
            with self._lock, self._conn:
                self._conn.executemany(
                    """
                    INSERT OR IGNORE INTO positions (
                        session_id, symbol, net_quantity, avg_cost_bps,
                        realised_pnl_bps, unrealised_pnl_bps, last_price_bps, updated_at
                    ) VALUES (
                        :session_id, :symbol, :net_quantity, :avg_cost_bps,
                        :realised_pnl_bps, :unrealised_pnl_bps, :last_price_bps, :updated_at
                    )
                    """,
                    seed_rows,
                )

        self._active_session_id = sid
        logger.info("Opened Wing A trading session %s (mode=%s)", sid, mode)
        return session

    def end_session(self, session_id: Optional[str] = None) -> None:
        """Mark a trading session as ended."""
        sid = session_id or self._active_session_id
        if sid:
            self.sessions.end(sid)
            logger.info("Closed Wing A trading session %s", sid)

    def ensure_session(self, cfg: Optional[Settings] = None) -> str:
        """Return the active session_id, creating one if not yet started."""
        if self._active_session_id is None:
            session = self.start_session(cfg=cfg)
            return session.session_id
        return self._active_session_id

    def record_fill_and_position(
        self,
        trade: TradeRecord,
        position: PositionRecord,
        snapshot: Optional[PnLSnapshotRecord] = None,
    ) -> int:
        """Atomically persist a fill, updated position, and PnL snapshot."""
        trade_params = trade.to_params()
        trade_sql = self.trades._insert_sql(trade_params, or_ignore=True)
        with self._lock, self._conn:
            cur = self._conn.execute(trade_sql, trade_params)
            trade_pk = int(cur.lastrowid or 0)
            self._conn.execute(PositionTable._UPSERT_SQL, position.to_params())
            if snapshot is not None:
                snap_params = snapshot.to_params()
                snap_sql = self.pnl_snapshots._insert_sql(snap_params)
                self._conn.execute(snap_sql, snap_params)
        return trade_pk

    # ── Analytical query helpers ──────────────────────────────────────────────

    def query(
        self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()
    ) -> list[dict[str, Any]]:
        """Execute a read query and return results as a list of dicts."""
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def trade_history(
        self,
        session_id: Optional[str] = None,
        symbol: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if symbol is not None:
            clauses.append("symbol = ?")
            params.append(symbol.upper())
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = f" LIMIT {int(limit)}" if limit is not None else ""
        return self.query(
            f"SELECT * FROM v_trade_history{where} ORDER BY executed_at DESC, trade_pk DESC{lim}",
            tuple(params),
        )

    def order_execution_summary(
        self,
        session_id: Optional[str] = None,
        symbol: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if symbol is not None:
            clauses.append("symbol = ?")
            params.append(symbol.upper())
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return self.query(
            f"SELECT * FROM v_order_execution_summary{where} ORDER BY created_at DESC",
            tuple(params),
        )

    def symbol_performance(
        self, session_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        if session_id is not None:
            return self.query(
                "SELECT * FROM v_symbol_performance WHERE session_id = ? ORDER BY realised_pnl_usd DESC",
                (session_id,),
            )
        return self.query(
            "SELECT * FROM v_symbol_performance ORDER BY session_id DESC, realised_pnl_usd DESC"
        )

    def session_summary(
        self, session_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        if session_id is not None:
            return self.query(
                "SELECT * FROM v_session_summary WHERE session_id = ?",
                (session_id,),
            )
        return self.query("SELECT * FROM v_session_summary ORDER BY started_at DESC")

    def pnl_history(
        self,
        session_id: Optional[str] = None,
        symbol: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if symbol is not None:
            clauses.append("symbol = ?")
            params.append(symbol.upper())
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return self.query(
            f"SELECT * FROM v_pnl_history{where} ORDER BY snapshot_at ASC, snapshot_id ASC",
            tuple(params),
        )

    def close(self) -> None:
        """Close the SQLite connection cleanly."""
        with self._lock:
            self._conn.close()
