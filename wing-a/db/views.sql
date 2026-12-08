-- wing-a/db/views.sql
-- ─────────────────────────────────────────────────────────────────────────────
--  ANALYTICAL SQL VIEWS FOR WING A TRADE HISTORY
--  Derived attributes (USD prices, notional values, fill rates, slippage,
--  session rollups) are computed here rather than duplicated in 3NF base tables.
-- ─────────────────────────────────────────────────────────────────────────────

DROP VIEW IF EXISTS v_trade_history;
CREATE VIEW v_trade_history AS
SELECT
    t.trade_pk,
    t.session_id,
    s.mode,
    t.symbol,
    i.asset_class,
    i.currency,
    t.engine_trade_id,
    t.order_id,
    o.execution_algo,
    o.order_type,
    o.mid_price_bps                                      AS order_mid_price_bps,
    o.signal_id,
    sig.signal_value,
    sig.confidence                                       AS signal_confidence,
    t.our_side,
    t.taker_side,
    t.quantity,
    CASE WHEN t.our_side = 'BUY' THEN t.quantity ELSE -t.quantity END AS signed_quantity,
    t.price_bps,
    ROUND(t.price_bps / 10000.0, 4)                      AS price_usd,
    ROUND(t.quantity * (t.price_bps / 10000.0), 4)       AS notional_usd,
    CASE
        WHEN o.mid_price_bps IS NOT NULL AND o.mid_price_bps > 0 THEN
            CASE
                WHEN t.our_side = 'BUY'  THEN t.price_bps - o.mid_price_bps
                ELSE o.mid_price_bps - t.price_bps
            END
    END                                                  AS slippage_bps,
    t.realised_pnl_bps,
    ROUND(t.realised_pnl_bps / 10000.0, 4)               AS realised_pnl_usd,
    t.maker_order_id,
    t.taker_order_id,
    t.executed_at,
    t.recorded_at
FROM trades t
JOIN trading_sessions s ON s.session_id = t.session_id
JOIN instruments i      ON i.symbol = t.symbol
LEFT JOIN orders o      ON o.order_id = t.order_id
LEFT JOIN alpha_signals sig ON sig.signal_id = o.signal_id;

DROP VIEW IF EXISTS v_order_execution_summary;
CREATE VIEW v_order_execution_summary AS
WITH slice_agg AS (
    SELECT
        order_id,
        COUNT(*) AS slice_count,
        SUM(CASE WHEN dispatch_status = 'SENT' THEN 1 ELSE 0 END) AS sent_slice_count,
        SUM(retry_count) AS total_retries
    FROM order_slices
    GROUP BY order_id
),
fill_agg AS (
    SELECT
        order_id,
        COUNT(*) AS fill_count,
        SUM(quantity) AS filled_qty,
        SUM(quantity * price_bps) * 1.0 / NULLIF(SUM(quantity), 0) AS vwap_fill_price_bps,
        SUM(realised_pnl_bps) AS realised_pnl_bps,
        MIN(executed_at) AS first_fill_at,
        MAX(executed_at) AS last_fill_at
    FROM trades
    WHERE order_id IS NOT NULL
    GROUP BY order_id
)
SELECT
    o.order_id,
    o.session_id,
    o.signal_id,
    o.symbol,
    o.side,
    o.order_type,
    o.execution_algo,
    o.status,
    o.rejection_reason,
    o.requested_qty,
    COALESCE(fa.filled_qty, 0)                           AS filled_qty,
    o.requested_qty - COALESCE(fa.filled_qty, 0)         AS remaining_qty,
    ROUND(COALESCE(fa.filled_qty, 0) * 1.0 / o.requested_qty, 4) AS fill_rate,
    o.limit_price_bps,
    ROUND(o.limit_price_bps / 10000.0, 4)                AS limit_price_usd,
    o.mid_price_bps,
    ROUND(fa.vwap_fill_price_bps, 2)                     AS vwap_fill_price_bps,
    ROUND(fa.vwap_fill_price_bps / 10000.0, 4)           AS vwap_fill_price_usd,
    ROUND(COALESCE(fa.realised_pnl_bps, 0) / 10000.0, 4) AS realised_pnl_usd,
    COALESCE(sa.slice_count, 0)                          AS slice_count,
    COALESCE(sa.sent_slice_count, 0)                     AS sent_slice_count,
    COALESCE(sa.total_retries, 0)                        AS total_retries,
    COALESCE(fa.fill_count, 0)                           AS fill_count,
    fa.first_fill_at,
    fa.last_fill_at,
    o.created_at,
    o.updated_at
FROM orders o
LEFT JOIN slice_agg sa ON sa.order_id = o.order_id
LEFT JOIN fill_agg fa  ON fa.order_id = o.order_id;

DROP VIEW IF EXISTS v_symbol_performance;
CREATE VIEW v_symbol_performance AS
SELECT
    t.session_id,
    t.symbol,
    COUNT(*)                                                                AS trade_count,
    SUM(CASE WHEN t.our_side = 'BUY'  THEN 1 ELSE 0 END)                    AS buy_count,
    SUM(CASE WHEN t.our_side = 'SELL' THEN 1 ELSE 0 END)                    AS sell_count,
    SUM(t.quantity)                                                         AS total_shares_traded,
    ROUND(SUM(t.quantity * (t.price_bps / 10000.0)), 4)                     AS total_notional_usd,
    ROUND(SUM(t.quantity * t.price_bps) * 1.0 / NULLIF(SUM(t.quantity), 0) / 10000.0, 4) AS vwap_price_usd,
    ROUND(SUM(t.realised_pnl_bps) / 10000.0, 4)                             AS realised_pnl_usd,
    SUM(CASE WHEN t.realised_pnl_bps > 0 THEN 1 ELSE 0 END)                 AS winning_fills,
    SUM(CASE WHEN t.realised_pnl_bps < 0 THEN 1 ELSE 0 END)                 AS losing_fills,
    MIN(t.executed_at)                                                      AS first_trade_at,
    MAX(t.executed_at)                                                      AS last_trade_at
FROM trades t
GROUP BY t.session_id, t.symbol;

DROP VIEW IF EXISTS v_pnl_history;
CREATE VIEW v_pnl_history AS
SELECT
    p.snapshot_id,
    p.session_id,
    p.symbol,
    p.net_quantity,
    p.mid_price_bps,
    ROUND(p.mid_price_bps / 10000.0, 4)                                     AS mid_price_usd,
    p.realised_pnl_bps,
    ROUND(p.realised_pnl_bps / 10000.0, 4)                                  AS realised_pnl_usd,
    p.unrealised_pnl_bps,
    ROUND(p.unrealised_pnl_bps / 10000.0, 4)                                AS unrealised_pnl_usd,
    p.realised_pnl_bps + p.unrealised_pnl_bps                               AS total_pnl_bps,
    ROUND((p.realised_pnl_bps + p.unrealised_pnl_bps) / 10000.0, 4)         AS total_pnl_usd,
    p.snapshot_at
FROM pnl_snapshots p;

DROP VIEW IF EXISTS v_current_positions;
CREATE VIEW v_current_positions AS
WITH latest_session AS (
    SELECT session_id
    FROM trading_sessions
    ORDER BY started_at DESC, rowid DESC
    LIMIT 1
)
SELECT
    pos.session_id,
    pos.symbol,
    pos.net_quantity,
    pos.avg_cost_bps,
    ROUND(pos.avg_cost_bps / 10000.0, 4)                                    AS avg_cost_usd,
    pos.last_price_bps,
    ROUND(pos.last_price_bps / 10000.0, 4)                                  AS last_price_usd,
    ROUND(pos.net_quantity * (pos.last_price_bps / 10000.0), 4)             AS market_value_usd,
    ROUND(pos.realised_pnl_bps / 10000.0, 4)                                AS realised_pnl_usd,
    ROUND(pos.unrealised_pnl_bps / 10000.0, 4)                              AS unrealised_pnl_usd,
    ROUND((pos.realised_pnl_bps + pos.unrealised_pnl_bps) / 10000.0, 4)     AS total_pnl_usd,
    pos.updated_at
FROM positions pos
JOIN latest_session ls ON ls.session_id = pos.session_id;

DROP VIEW IF EXISTS v_session_summary;
CREATE VIEW v_session_summary AS
WITH trade_agg AS (
    SELECT
        session_id,
        COUNT(*) AS trade_count,
        SUM(quantity) AS total_shares,
        SUM(quantity * (price_bps / 10000.0)) AS total_notional_usd
    FROM trades
    GROUP BY session_id
),
order_agg AS (
    SELECT
        session_id,
        COUNT(*) AS order_count,
        SUM(CASE WHEN status = 'REJECTED' THEN 1 ELSE 0 END) AS rejected_order_count
    FROM orders
    GROUP BY session_id
),
signal_agg AS (
    SELECT session_id, COUNT(*) AS signal_count
    FROM alpha_signals
    GROUP BY session_id
),
pos_agg AS (
    SELECT
        session_id,
        SUM(realised_pnl_bps) AS realised_pnl_bps,
        SUM(unrealised_pnl_bps) AS unrealised_pnl_bps
    FROM positions
    GROUP BY session_id
),
halt_agg AS (
    SELECT session_id, COUNT(*) AS halt_count
    FROM circuit_breaker_events
    GROUP BY session_id
)
SELECT
    s.session_id,
    s.mode,
    s.started_at,
    s.ended_at,
    s.starting_cash_usd,
    COALESCE(sa.signal_count, 0)                                            AS signal_count,
    COALESCE(oa.order_count, 0)                                             AS order_count,
    COALESCE(oa.rejected_order_count, 0)                                    AS rejected_order_count,
    COALESCE(ta.trade_count, 0)                                             AS trade_count,
    COALESCE(ta.total_shares, 0)                                            AS total_shares_traded,
    ROUND(COALESCE(ta.total_notional_usd, 0.0), 4)                          AS total_notional_usd,
    ROUND(COALESCE(pa.realised_pnl_bps, 0) / 10000.0, 4)                    AS total_realised_pnl_usd,
    ROUND(COALESCE(pa.unrealised_pnl_bps, 0) / 10000.0, 4)                  AS total_unrealised_pnl_usd,
    ROUND((COALESCE(pa.realised_pnl_bps, 0) + COALESCE(pa.unrealised_pnl_bps, 0)) / 10000.0, 4) AS total_pnl_usd,
    COALESCE(ha.halt_count, 0)                                              AS halt_count
FROM trading_sessions s
LEFT JOIN signal_agg sa ON sa.session_id = s.session_id
LEFT JOIN order_agg oa  ON oa.session_id = s.session_id
LEFT JOIN trade_agg ta  ON ta.session_id = s.session_id
LEFT JOIN pos_agg pa    ON pa.session_id = s.session_id
LEFT JOIN halt_agg ha   ON ha.session_id = s.session_id;
