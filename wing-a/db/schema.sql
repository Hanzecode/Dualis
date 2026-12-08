-- wing-a/db/schema.sql
-- ─────────────────────────────────────────────────────────────────────────────
--  WING A DATABASE SCHEMA (SQLite, Third Normal Form)
--
--  Purpose: Mandatory local persistence for Wing A's trading lifecycle so
--  every signal, order decision, TWAP slice, fill, position update, PnL
--  curve point, and circuit-breaker halt can be audited and analysed later.
--
--  3NF Design Summary:
--    1. instruments            — Symbol reference dimension (no repeating symbol attrs).
--    2. trading_sessions       — One row per Wing A run; owns session-level config.
--    3. alpha_signals          — Validated signals ingested from Wing B.
--    4. orders                 — Parent order intent + risk/execution status.
--                                Derived fill totals live in views, not here.
--    5. order_slices           — Child ZMQ dispatches per parent order (1NF).
--    6. trades                 — Canonical executed fills (bps integer pricing;
--                                derived USD/notional metrics live in views).
--    7. positions              — Current/final position state per (session_id, symbol).
--    8. pnl_snapshots          — Time-series PnL marks per (session_id, symbol).
--    9. circuit_breaker_events — Daily-loss halts and async AI post-mortems.
-- ─────────────────────────────────────────────────────────────────────────────

PRAGMA foreign_keys = ON;

-- 1. Instruments dimension
CREATE TABLE IF NOT EXISTS instruments (
    symbol       TEXT PRIMARY KEY,
    asset_class  TEXT NOT NULL DEFAULT 'EQUITY',
    currency     TEXT NOT NULL DEFAULT 'USD',
    is_active    INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at   TEXT NOT NULL
);

-- 2. Trading sessions (each Wing A startup creates one session)
CREATE TABLE IF NOT EXISTS trading_sessions (
    session_id              TEXT PRIMARY KEY,
    mode                    TEXT NOT NULL CHECK (mode IN ('PAPER', 'LIVE')),
    starting_cash_usd       REAL NOT NULL CHECK (starting_cash_usd >= 0),
    max_daily_loss_usd      REAL NOT NULL CHECK (max_daily_loss_usd > 0),
    max_total_notional_usd  REAL NOT NULL CHECK (max_total_notional_usd > 0),
    target_annual_vol       REAL NOT NULL CHECK (target_annual_vol > 0),
    started_at              TEXT NOT NULL,
    ended_at                TEXT
);

-- 3. Alpha signals ingested from Wing B
CREATE TABLE IF NOT EXISTS alpha_signals (
    signal_id        TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL REFERENCES trading_sessions(session_id) ON DELETE CASCADE,
    symbol           TEXT NOT NULL REFERENCES instruments(symbol) ON DELETE RESTRICT,
    signal_value     REAL NOT NULL CHECK (signal_value BETWEEN -1.0 AND 1.0),
    confidence       REAL NOT NULL CHECK (confidence BETWEEN 0.0 AND 1.0),
    target_qty       INTEGER NOT NULL CHECK (target_qty > 0),
    limit_price_bps  INTEGER NOT NULL DEFAULT 0 CHECK (limit_price_bps >= 0),
    source_file      TEXT,
    generated_at     TEXT NOT NULL,
    ingested_at      TEXT NOT NULL
);

-- 4. Parent orders (sized by PortfolioConstructor, gated by RiskGate)
CREATE TABLE IF NOT EXISTS orders (
    order_id          TEXT PRIMARY KEY,
    session_id        TEXT NOT NULL REFERENCES trading_sessions(session_id) ON DELETE CASCADE,
    signal_id         TEXT REFERENCES alpha_signals(signal_id) ON DELETE SET NULL,
    symbol            TEXT NOT NULL REFERENCES instruments(symbol) ON DELETE RESTRICT,
    side              TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    order_type        TEXT NOT NULL CHECK (order_type IN ('LIMIT', 'MARKET')),
    requested_qty     INTEGER NOT NULL CHECK (requested_qty > 0),
    limit_price_bps   INTEGER NOT NULL DEFAULT 0 CHECK (limit_price_bps >= 0),
    mid_price_bps     INTEGER CHECK (mid_price_bps IS NULL OR mid_price_bps > 0),
    execution_algo    TEXT NOT NULL DEFAULT 'SINGLE' CHECK (execution_algo IN ('SINGLE', 'TWAP')),
    status            TEXT NOT NULL CHECK (
                          status IN ('NEW', 'SENT', 'OPEN', 'PARTIALLY_FILLED', 'FILLED', 'CANCELLED', 'REJECTED')
                      ),
    rejection_reason  TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

-- 5. Child slices dispatched to the C++ matching engine via ZMQ PUSH
CREATE TABLE IF NOT EXISTS order_slices (
    slice_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id         TEXT NOT NULL REFERENCES orders(order_id) ON DELETE CASCADE,
    slice_index      INTEGER NOT NULL CHECK (slice_index >= 0),
    quantity         INTEGER NOT NULL CHECK (quantity > 0),
    price_bps        INTEGER NOT NULL DEFAULT 0 CHECK (price_bps >= 0),
    order_type       TEXT NOT NULL CHECK (order_type IN ('LIMIT', 'MARKET')),
    dispatch_status  TEXT NOT NULL CHECK (dispatch_status IN ('SENT', 'FAILED', 'CANCELLED')),
    retry_count      INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    sent_at          TEXT NOT NULL,
    UNIQUE (order_id, slice_index)
);

-- 6. Executed fills (core trade history)
CREATE TABLE IF NOT EXISTS trades (
    trade_pk          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id        TEXT NOT NULL REFERENCES trading_sessions(session_id) ON DELETE CASCADE,
    order_id          TEXT REFERENCES orders(order_id) ON DELETE SET NULL,
    symbol            TEXT NOT NULL REFERENCES instruments(symbol) ON DELETE RESTRICT,
    engine_trade_id   INTEGER NOT NULL,
    maker_order_id    INTEGER,
    taker_order_id    INTEGER,
    our_side          TEXT NOT NULL CHECK (our_side IN ('BUY', 'SELL')),
    taker_side        TEXT NOT NULL CHECK (taker_side IN ('BUY', 'SELL')),
    price_bps         INTEGER NOT NULL CHECK (price_bps > 0),
    quantity          INTEGER NOT NULL CHECK (quantity > 0),
    realised_pnl_bps  INTEGER NOT NULL DEFAULT 0,
    executed_at       TEXT NOT NULL,
    recorded_at       TEXT NOT NULL,
    UNIQUE (session_id, symbol, engine_trade_id)
);

-- 7. Net positions per (session_id, symbol)
CREATE TABLE IF NOT EXISTS positions (
    session_id          TEXT NOT NULL REFERENCES trading_sessions(session_id) ON DELETE CASCADE,
    symbol              TEXT NOT NULL REFERENCES instruments(symbol) ON DELETE RESTRICT,
    net_quantity        INTEGER NOT NULL DEFAULT 0,
    avg_cost_bps        INTEGER NOT NULL DEFAULT 0,
    realised_pnl_bps    INTEGER NOT NULL DEFAULT 0,
    unrealised_pnl_bps  INTEGER NOT NULL DEFAULT 0,
    last_price_bps      INTEGER NOT NULL DEFAULT 0,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (session_id, symbol)
);

-- 8. Mark-to-market PnL snapshots for intraday/historical curve analysis
CREATE TABLE IF NOT EXISTS pnl_snapshots (
    snapshot_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id          TEXT NOT NULL REFERENCES trading_sessions(session_id) ON DELETE CASCADE,
    symbol              TEXT NOT NULL REFERENCES instruments(symbol) ON DELETE RESTRICT,
    net_quantity        INTEGER NOT NULL,
    mid_price_bps       INTEGER NOT NULL DEFAULT 0,
    realised_pnl_bps    INTEGER NOT NULL,
    unrealised_pnl_bps  INTEGER NOT NULL,
    snapshot_at         TEXT NOT NULL
);

-- 9. Circuit-breaker halt events and optional post-mortem narrative
CREATE TABLE IF NOT EXISTS circuit_breaker_events (
    event_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id           TEXT NOT NULL REFERENCES trading_sessions(session_id) ON DELETE CASCADE,
    daily_pnl_usd        REAL NOT NULL,
    loss_limit_usd       REAL NOT NULL CHECK (loss_limit_usd > 0),
    market_open_minutes  INTEGER NOT NULL DEFAULT 0 CHECK (market_open_minutes >= 0),
    triggered_at         TEXT NOT NULL,
    postmortem_text      TEXT,
    postmortem_at        TEXT
);

-- Indexes for analytical queries
CREATE INDEX IF NOT EXISTS idx_alpha_signals_session_symbol
    ON alpha_signals (session_id, symbol, generated_at);

CREATE INDEX IF NOT EXISTS idx_orders_session_symbol
    ON orders (session_id, symbol, created_at);

CREATE INDEX IF NOT EXISTS idx_orders_signal
    ON orders (signal_id);

CREATE INDEX IF NOT EXISTS idx_order_slices_order
    ON order_slices (order_id, slice_index);

CREATE INDEX IF NOT EXISTS idx_trades_session_time
    ON trades (session_id, executed_at);

CREATE INDEX IF NOT EXISTS idx_trades_symbol_time
    ON trades (symbol, executed_at);

CREATE INDEX IF NOT EXISTS idx_trades_order
    ON trades (order_id);

CREATE INDEX IF NOT EXISTS idx_pnl_snapshots_session_symbol_time
    ON pnl_snapshots (session_id, symbol, snapshot_at);

CREATE INDEX IF NOT EXISTS idx_cb_events_session_time
    ON circuit_breaker_events (session_id, triggered_at);
