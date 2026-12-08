# Dualis: A Dual-Wing Algorithmic Trading Engine

Dualis is a paper-trading system built to mirror how a quantitative fund is structured internally: a **research and portfolio-construction layer** that decides *what* to trade, and a **matching-engine layer** that decides *how* to trade it. Rather than one monolithic script, it is split into two independently deployable services — **Wing B** (analytics and signal generation) and **Wing A** (portfolio construction and execution) — that communicate through a versioned file contract. Either wing can be developed, tested, or restarted without touching the other.

It covers the stack end to end: **ML-based alpha modeling with an interactive Streamlit ML training & diagnostics studio, a multithreaded C++ matching engine with an O(1) array-based price book, ZeroMQ between the Python execution layer and the C++ engine, mandatory 3NF SQLite trade-history persistence, and a live FastAPI + React monitoring dashboard.** It runs entirely on your machine — no cloud account or external database server is needed.

## Table of Contents
- [Architecture Overview](#architecture-overview)
- [What Is Real and What Is Simulated](#what-is-real-and-what-is-simulated)
- [Data Flow: Signal to Fill, by Exact File](#data-flow-signal-to-fill-by-exact-file)
- [Wing B: The Analytics & Signal Generation Core](#wing-b-the-analytics--signal-generation-core)
- [The Signal Contract: Bridging Wing B and Wing A](#the-signal-contract-bridging-wing-b-and-wing-a)
- [Wing A: The Portfolio & Execution Core](#wing-a-the-portfolio--execution-core)
- [Optional Infrastructure](#optional-infrastructure)
- [Getting Started](#getting-started)
- [Design Decisions Worth Highlighting](#design-decisions-worth-highlighting)
- [Known Limitations](#known-limitations)

---

## Architecture Overview

There are two service boundaries, and they use different transports on purpose:

- **Wing B → Wing A: a polled local file directory** (`wing-bb/signals_out/signals/`). Wing B writes one JSON file per signal; Wing A polls the directory. This is the research/execution decoupling — neither side needs the other to be running.
- **Inside Wing A: ZeroMQ** between the Python execution layer and the C++ engine — PUSH/PULL for orders (and market-depth updates) going in, PUB/SUB for fills coming back. This is the low-latency hot path.

The two wings:

- **Wing B (Python analytics + SQL views)** — point-in-time data ingestion (yfinance OHLCV + `SPY` benchmark, SEC EDGAR Company Facts XBRL filings, and FRED/ALFRED macro vintages), SQL views (`common/views.sql`) that assemble the training and scoring panels directly in the database, a walk-forward tuned valuation model (`analytics/valuation.py`), and an interactive Streamlit ML training & monitoring studio (`wing-bb/dashboard/app.py`). Its only output to Wing A is systematic trading signals in a strict JSON contract.
- **Wing A (Python + C++ execution)** — ingests signals, sizes them into orders, runs them through a pre-trade risk gate, and hands them to a C++ matching engine. Portfolio logic stays in Python for iteration speed; matching and the second risk gate are C++.

Wing A can be exercised without a live model by hand-writing signal files into the signal directory.

## What Is Real and What Is Simulated

| Real | Simulated |
|---|---|
| Live bid/ask quotes from Alpaca's market-data WebSocket | Fills, positions, and cash |
| Real price, SEC EDGAR filing, and FRED/ALFRED macro data feeding a point-in-time ML model | The account: a $50,000 in-memory cash ledger (`STARTING_CASH_USD`) |
| The order book, matching, and risk logic | The counterparty: there is none |

Alpaca is used **only as a quote feed** — no order is ever sent to Alpaca, and your Alpaca account balance is never read, so a $0 account works. Orders go to the local C++ engine.

Because no one else trades in the local book, a resting limit order fills only when the **live quote crosses it**: `BookRouter` checks every incoming quote against our resting orders, and if the market has moved through one it injects a synthetic opposite-side market order that fills through the normal matching path, at our limit price. A limit order priced at the mid can therefore take several ticks — or minutes — to fill, and is not guaranteed to fill at all.

## Data Flow: Signal to Fill, by Exact File

The diagram traces one signal — `{"symbol":"AAPL","signal":0.8,"confidence":0.8,"target_qty":400,"limit_price_bps":0}` — through every file it touches, from Wing B to a fill on the dashboard.

```mermaid
graph TD
    subgraph WingB["WING B — Analytics & Signal Generation"]
        ETL["run_etl.py → etl/pipeline.py<br/>yfinance + SEC EDGAR + FRED/ALFRED → Domain Tables"]
        SQL["common/views.sql<br/>v_weekly_pit_panel → v_training_dataset / v_scoring_universe"]
        SCORE["run_score.py → scoring/scorer.py<br/>SQL-driven valuation model → alpha score<br/>(looped, ~every 30s)"]
        MLMON["dashboard/app.py<br/>ML training & diagnostics monitor (Streamlit)"]
        DB[("SQLite (3NF)<br/>domain + model_training_runs tables")]
        WRITER["common/signal_writer.py<br/>validate + serialize to contract"]

        ETL --> DB --> SQL --> SCORE
        DB --> MLMON
        SCORE --> WRITER
    end

    SIGDIR[("wing-bb/signals_out/signals/*.json<br/>the contract")]
    WRITER -- "writes AlphaSignal JSON" --> SIGDIR

    subgraph WingA["WING A — Portfolio Construction & Execution (Python)"]
        INGEST["signal_ingestion/ingestor.py<br/>poll dir every 10s, validate"]
        CONSTRUCT["portfolio/constructor.py<br/>vol-target sizing, delta calc"]
        RISK["risk/gate.py<br/>Python pre-trade gate"]
        OM["order_manager/manager.py<br/>TWAP slicing, ZMQ serialize"]
        ALPACA["gateway/alpaca_feed.py<br/>live quotes, WebSocket"]

        SIGDIR -- "polls" --> INGEST
        ALPACA -. "live mid price" .-> CONSTRUCT
        ALPACA -. "live mid price" .-> RISK
        INGEST -- "AlphaSignal" --> CONSTRUCT
        CONSTRUCT -- "Order" --> RISK
        RISK -- "approved" --> OM
    end

    ZMQPUSH{{"ZeroMQ PUSH → PULL<br/>tcp://*:5557"}}
    OM -- "ORDER" --> ZMQPUSH
    ALPACA -- "MARKET_DEPTH" --> ZMQPUSH

    subgraph CppCore["C++ EXECUTION CORE"]
        RECV["push_pull_receiver.hpp<br/>receiver thread, parse JSON"]
        ENGINE["execution_engine.hpp<br/>route by symbol"]
        RM["risk_manager.hpp<br/>C++ pre-trade check + post-trade position/PnL"]
        ROUTER["book_router.hpp<br/>sync flat + tree books, crossing check"]
        BOOK["order_book.cpp<br/>match_market / match_limit"]
        FLAT["flat_order_book.hpp<br/>O(1) price discovery"]
        ONTRADE["execution_engine.hpp::on_trade<br/>update risk state, publish fill"]

        ZMQPUSH --> RECV --> ENGINE
        ENGINE -- "check()" --> RM
        ENGINE --> ROUTER
        ROUTER --> BOOK
        ROUTER --> FLAT
        BOOK -- "Trade callback" --> ONTRADE
        ONTRADE -- "on_trade()" --> RM
    end

    ZMQPUB{{"ZeroMQ PUB → SUB<br/>tcp://*:5556"}}
    ONTRADE --> ZMQPUB

    subgraph Return["FILL RETURN PATH (Python)"]
        FILLSUB["gateway/fill_subscriber.py"]
        MAIN["main.py<br/>_on_fill_from_engine fan-out"]
        PNL["pnl/tracker.py<br/>positions, PnL, cash ledger"]
        DB_A[("SQLite (3NF)<br/>mandatory trade history")]
        API["dashboard/api.py<br/>FastAPI, read-only GETs"]
        REACT["React dashboard<br/>polls /api/snapshot every 2s"]

        ZMQPUB --> FILLSUB --> MAIN
        MAIN --> OM
        MAIN --> PNL
        MAIN --> API
        PNL --> DB_A
        API --> REACT
    end
```

**Reading the diagram:** a signal is born in Wing B and lands in the signal directory as a JSON file. Wing A polls it, sizes it against a live Alpaca quote into a limit order, passes the Python risk gate, and sends it over ZeroMQ. In the C++ core it passes a second, independent risk check and rests in the order book. Meanwhile every Alpaca quote is also pushed into the same engine as a `MARKET_DEPTH` update; when a quote crosses a resting order, the trade fires, the engine updates its risk state and publishes the fill on a PUB socket, and Wing A fans it out to the order manager, the PnL tracker, and the dashboard.

---

## Wing B: The Analytics & Signal Generation Core

Wing B owns data processing, systematic ML modeling, and model-training observability. Every signal sent to Wing A is produced systematically by the ML scorer in the `AlphaSignal` JSON contract.

### 1. Data pipeline & SQL point-in-time layer

`run_etl.py` → `etl/pipeline.py` pulls three independent, point-in-time data sources across 16 stocks in four sectors (plus `SPY` as benchmark):

- **Prices (`yfinance`)** — 10 years of daily OHLCV and corporate actions (`auto_adjust=False`, `SPY` included) cleaned with Polars (`sector_prices`) and enriched with rolling momentum, volatility, 60-day max drawdown, dollar-volume liquidity, 14-day ATR, 252-day beta, and 6-month relative momentum (`weekly_market`).
- **Fundamentals (SEC EDGAR Company Facts)** — quarterly US-GAAP revenue, net income, diluted EPS, and total assets (`sec_fundamentals`) with Q4 derived from annual 10-K minus Q1–Q3, gap-safe rolling TTM calculations, local JSON caching, and `available_date = filed + 1 day` to prevent lookahead bias.
- **Macro (FRED / ALFRED)** — `DGS10` and `VIXCLS` made available the next business day, and `CPIAUCSL` and `UNRATE` pulled at their **first-release vintage dates** (`get_series_all_releases`) into `macro_indicators` (requires `FRED_API_KEY` in `wing-bb/.env`).

Rather than hardcoding joins and filters in Python, the ETL loads these clean domain tables into SQLite (`wing_b_local.db` locally, or `/db/wing_b.db` in the isolated `wing-b-db` container) and leaves dataset assembly to **SQL views** in `wing-bb/common/views.sql` (`v_macro_factors` → `v_weekly_pit_panel` → `v_training_dataset`, `v_scoring_universe`, and the `sector_fundamentals` view). The SQL layer performs the point-in-time backward as-of joins (`sec.available_date <= as_of_date`, `macro.available_date < as_of_date`), CPI YoY calculation, `pe_ratio = close / ttm_eps`, and `log_pe` target filtering — so data rules, exclusions, or feature filters can be modified directly in SQL without rewriting Python ETL code.

If live fetching fails, `fetch_prices` and `fetch_sec_quarterly_fundamentals` **raise** rather than silently substituting fake data. Set `ALLOW_SYNTHETIC_DATA=true` to opt into synthetic data for offline/demo runs.

### 2. SQL-driven ML alpha generation

`scoring/scorer.py` and `analytics/valuation.py` pull training and scoring data directly via SQL (`SELECT * FROM v_training_dataset ORDER BY week_ending, ticker` and `SELECT * FROM v_scoring_universe ORDER BY ticker`, with optional custom `training_sql` / `scoring_sql` overrides):

- **Walk-forward model selection & tuning** — models `log_pe` (handling extreme right-skew in P/E ratios, converting back via `exp`) inside a leak-free `ColumnTransformer` + `Pipeline` (median imputation, standard scaling, one-hot `sector`). Evaluates five progressive feature sets (`A_baseline` to `E_add_liquidity`) across four candidates (`Baseline`, `Ridge`, `Random Forest`, `Gradient Boosting`) using date-grouped `TimeSeriesSplit` folds, tunes the winning architecture via `GridSearchCV` (`neg_mean_absolute_error`), and validates on a chronological 20% holdout split.
- **Caching & explainability** — caches the fitted bundle (`MODEL_CACHE_DIR`, keyed by SQL + content fingerprint so SQL or data edits invalidate automatically), logs normalized run metadata to `model_training_runs` / `model_run_features` / `model_run_parameters` / `model_run_details`, and surfaces the full ML lifecycle in `wing-bb/dashboard/`.
- **Signal construction** — ranks each ticker's predicted `upside = fair_pe / pe_ratio - 1` cross-sectionally across the universe and maps ranks into `[-1.0, +1.0]`, routing every signal through `common/signal_writer.py`.

### 3. ML Training & Monitoring Dashboard

`streamlit run wing-bb/dashboard/app.py` launches an interactive monitoring studio dedicated to Wing B's ML training pipeline: walk-forward fold timelines, dataset funnel & feature drift checks, model × feature ablation heatmaps, `GridSearchCV` hyperparameter curves, out-of-sample holdout calibration & residual diagnostics, global permutation importance + per-stock SHAP explanations, systematic signal output status, and the 3NF `model_training_runs` registry with an interactive SQL training lab.

### 4. Scheduling

`run_etl.py` and `run_score.py` are plain scripts. Locally, run the ETL once (or daily) and loop the scorer:

```bash
while true; do python run_score.py; sleep 30; done
```

30 seconds is a testing cadence chosen for fast feedback. The fundamentals being scored do not change intraday, so re-scoring mostly re-emits near-identical scores — but with fresh timestamps, which keeps signals inside Wing A's 300 s staleness window and gives Wing A a fresh quote to price each new limit order against.

Airflow DAG definitions (`wing-bb/dags/`) exist as an option for scheduled deployment, but Airflow is **not** part of the local run path and nothing here requires it.

---

## The Signal Contract: Bridging Wing B and Wing A

Every producer writes through `common/signal_writer.py`, which enforces one JSON schema. This contract *is* the boundary between the wings:

```json
{
  "symbol": "MSFT",
  "signal": -0.875,
  "confidence": 0.8687,
  "target_qty": 437,
  "limit_price_bps": 0,
  "generated_at": "2026-09-17T18:41:44.275104Z"
}
```

| Field | Range / Type | Role |
|---|---|---|
| `symbol` | ticker string | Which instrument this idea concerns |
| `signal` | `[-1.0, +1.0]` | Direction (sign) and raw conviction |
| `confidence` | `[0.0, 1.0]` | Trust in the call — scales position size, and gates the signal out entirely below a minimum |
| `target_qty` | integer, shares | Wing B's suggested ceiling — Wing A's own vol-targeted size is capped at this |
| `limit_price_bps` | integer, price × 10,000 | `0` means "no opinion": Wing A prices a **limit** order at the live mid. Non-zero pins that limit price |
| `generated_at` | ISO-8601 UTC | Freshness check — Wing A rejects anything older than its staleness window |

---

## Wing A: The Portfolio & Execution Core

### 1. Signal ingestion

`signal_ingestion/ingestor.py` polls the signal directory (recursively) every **10 s**, skipping files it has already processed. Each new file is validated — schema, staleness (max age **300 s**), universe membership, and minimum thresholds (`|signal| ≥ 0.10`, `confidence ≥ 0.50`) — and turned into an `AlphaSignal`.

A file handoff means either wing can restart independently. Because signals expire after 300 s, Wing A resumes from the next fresh batch after a restart instead of replaying stale ideas. If a signal arrives before the first quote for its symbol (it happens in the first second after startup), the constructor drops it with a "No market data yet" warning and the next batch picks the symbol up.

### 2. Portfolio construction

`portfolio/constructor.py` turns a validated signal into an order:

1. **Price check** — needs a live mid price for the symbol; otherwise the signal is dropped.
2. **Vol-targeted size** — `_vol_target_size()` scales size inversely to estimated volatility (target 15% annualised) against a fixed $10,000 per-position risk budget, scaled by `confidence` and capped by `target_qty`.
3. **Delta** — target position minus current position is the quantity actually ordered, so a repeated signal on an already-held position doesn't double up.
4. **Order** — side from the sign of the delta; always a **LIMIT** order, at `limit_price_bps` if the signal supplied one, otherwise at the live mid (avoids crossing the spread). Quantity is capped at the 1,000-share order-size limit.

### 3. Order execution and the C++ core

- **`risk/gate.py`** — the Python pre-trade gate; see [Risk Management](#4-risk-management).
- **`order_manager/manager.py`** — orders over 500 shares are TWAP-sliced into `total // 500` child orders sent 30 s apart; smaller orders go out as one. Each order moves through a 7-state lifecycle (`NEW → SENT → OPEN → PARTIALLY_FILLED → FILLED / CANCELLED / REJECTED`) mirroring the C++ `OrderStatus`, and ZMQ send failures retry with backoff.
- **`gateway/alpaca_feed.py`** — besides feeding prices to the constructor and risk gate, it forwards every quote to the engine as a `MARKET_DEPTH` message.
- **`push_pull_receiver.hpp`** — C++ PULL socket on its own receiver thread; parses `ORDER`, `CANCEL` and `MARKET_DEPTH` messages.
- **`execution_engine.hpp`** — routes to the per-symbol router (a `shared_mutex` guards the router map), runs the C++ pre-trade check, and on each trade updates risk state and publishes the fill.
- **`book_router.hpp`** — owns and syncs the two book representations: a `std::map` tree for order lifecycle and matching, and a flat array (`flat_order_book.hpp`) for O(1) best-bid/ask reads. It also performs the quote-crossing check described [above](#what-is-real-and-what-is-simulated).
- **`order_book.cpp`** — price-time-priority matching (`match_market` / `match_limit`), producing `Trade` objects. Each trade records both `taker_side` (the aggressor — the synthetic market order for crossing fills) and `our_side` (the side of *our* position change, which is what risk, PnL and the dashboard consume).

### 4. Risk Management

There are two independent gates, deliberately. The Python gate is the first, richer line of defence and is cheap to change; the C++ gate is the last check before an order rests in the book and does not assume every caller went through the Python one.

| Check | Python `RiskGate` | C++ `RiskManager` |
|---|---|---|
| Circuit breaker / daily loss | $1,000 | $1,000 |
| Order size | 1,000 shares | 1,000 shares |
| Rate limit | 10 orders/s | 50 orders/s |
| Position per symbol | 10,000 shares | 10,000 shares |
| Total notional | $50,000 | — |

The C++ side also tracks positions and realised PnL from fills (`on_trade`, using `our_side`), and keeps its halt flag and counters in `std::atomic`. See [Known Limitations](#known-limitations) for what is configured but not enforced.

### 5. Fills, PnL, and the live dashboard

- **Fill return path** — the engine publishes each fill as `fills {json}` on a PUB socket. `gateway/fill_subscriber.py` receives it and `main.py` fans it out to the order manager, the PnL tracker, and the dashboard state.
- **`pnl/tracker.py`** — keeps positions (VWAP cost basis), realised and unrealised PnL, and a **synthetic cash ledger**: it starts at `STARTING_CASH_USD` (default $50,000), is debited on our buys and credited on our sells, and `equity = cash + marked positions`. Fills, positions, and PnL snapshots are persisted atomically to Wing A's mandatory 3NF SQLite database (`wing-a/db/schema.sql`, `wing-a/db/views.sql`, default `wing-a/data/wing_a_trades.db`), alongside signals, orders, TWAP slices, and circuit-breaker events.
- **Dashboard** — `dashboard/api.py` is a **read-only** FastAPI app (GET endpoints only, port 8000) and the React app (Vite, port 3000) polls `/api/snapshot` every 2 s through a Zustand store. The Overview screen shows headline metrics (session PnL, open orders, drawdown), a top-of-book **order book** panel, a **risk** panel rendering each limit as a utilisation bar, a **PnL** panel (session / realised / unrealised, cash and equity, intraday chart), and a scrolling **fill feed**. Every panel is labelled with the backend file that produces its data. If the API is unreachable, the dashboard shows an error banner — it never falls back to mock data — and metrics that aren't implemented (portfolio β, ZMQ latency) show "—" rather than an invented number. It is a monitoring tool: there are no controls for cancelling orders or changing limits.

---

## Optional Infrastructure

Nothing is required to run the system directly on your machine (see Getting Started). Two optional layers sit on top.

### Run everything in containers (Docker Compose)

The root `docker-compose.yml` runs the whole stack with **100% SQLite** persistence split across dedicated, isolated SQLite containers (`wing-a-db` and `wing-b-db`) — the C++ engine, Wing A's SQLite container (`wing-a-db`), Wing A's Python process (dashboard API on port 8000), Wing A's React dashboard (port 3000), Wing B's SQLite container (`wing-b-db`), Wing B's ETL-then-score loop (`wing-b`), and Wing B's Streamlit ML Training & Monitoring Studio (`wing-b-dashboard`, port 8501):

```bash
docker compose up --build
```

- The C++ engine is a multi-stage build (`wing-a/docker/engine.Dockerfile`): a full toolchain image compiles it, and only the binary and its runtime libraries are copied into the final image.
- Each container has its own filesystem, so Wing B and Wing A share the signal files through a named volume (`signals`, mounted at `/data`). Wing A reaches the engine by service name (`ZMQ_ENGINE_HOST=engine`) instead of `localhost`.
- Secrets are read from the existing `wing-a/.env` and `wing-bb/.env`; they are not baked into any image.
- The React dashboard is the `frontend` container: nginx serves the built app and forwards `/api/*` to Wing A, so the browser only talks to one address — open **http://localhost:3000** (`FRONTEND_PORT=3100 docker compose up` to use another port; `npm run dev` also wants 3000, so stop one of them). Your Alpaca free plan allows one live stream per account, so only one running copy of Wing A (this stack *or* a cloud deployment) can receive prices at a time; the second shows the gateway as DOWN and logs `connection limit exceeded`.

Each wing has its own dedicated Alpine+SQLite container and isolated volume:
- **`wing-a-db`** (`wing-a/docker/db.Dockerfile`, volume `wing_a_db_data` at `/db/wing_a_trades.db`, network `wing_a_net`) initializes Wing A's 9 3NF tables and 6 views in WAL mode, verifies foreign keys, runs healthchecks, and performs passive WAL checkpoints. Inspect with `docker compose exec wing-a-db sqlite3 /db/wing_a_trades.db`.
- **`wing-b-db`** (`wing-bb/docker/db.Dockerfile`, volume `wing_b_db_data` at `/db/wing_b.db`, network `wing_b_net`) initializes Wing B's 11 3NF tables and 5 point-in-time views in WAL mode, completely isolated from Wing A (`wing_a_net` has no route or volume shared with `wing-b-db` beyond the `signals` file-contract volume). Inspect with `docker compose exec wing-b-db sqlite3 /db/wing_b.db`.

### Deploy to AWS (Terraform + Ansible)

`terraform/` provisions one EC2 instance and a security group (SSH and the dashboard API, restricted to a CIDR you supply) and writes `ansible/inventory.ini`; `ansible/playbook.yml` then installs Docker on that instance, clones this repo, copies the two `.env` files over SSH, and runs `docker compose up -d --build`. AWS credentials come from the standard credential chain (`aws configure`), never from the `.tf` files.

```bash
cd terraform
terraform plan  -var="allowed_cidr=$(curl -s https://checkip.amazonaws.com)/32"
terraform apply -var="allowed_cidr=$(curl -s https://checkip.amazonaws.com)/32"
cd ../ansible && ansible-playbook playbook.yml
```

Status: the Terraform configuration is validated (`terraform validate`) and the Docker stack has been run end to end locally, but the AWS deployment itself has not yet been applied against a real account. Run `terraform destroy` with the same variables when you are done to stop paying for the instance.

## Getting Started

There is no mocked/demo mode — every step runs the real component. If something is missing (no Alpaca key, `yfinance` unreachable, engine not built), it is meant to fail loudly rather than substitute fake data.

### 0. One-time setup

One shared virtual environment at the repo root serves both wings:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r wing-a/requirements.txt -r wing-bb/requirements.txt
```

`wing-bb/requirements.txt` still lists `apache-airflow` (only needed for the optional DAGs); it is a large install you can remove if you don't want it.

Create two `.env` files (both git-ignored):

- `wing-a/.env` — `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` (market-data feed only)
- `wing-bb/.env` — `FRED_API_KEY` (free at fred.stlouisfed.org)

Optional overrides: `STARTING_CASH_USD`, `DATABASE_URL`, `ALLOW_SYNTHETIC_DATA`, `SEC_USER_AGENT`, `HISTORY_PERIOD`.

The C++ engine needs libzmq, cppzmq, and nlohmann-json (`brew install zeromq cppzmq nlohmann-json`), plus a C++20 compiler.

### 1. Build the C++ engine
```bash
cmake -S wing-a -B wing-a/build
cmake --build wing-a/build
```

### 2. Generate signals — Wing B
```bash
cd wing-bb
python run_etl.py                                     # once
while true; do python run_score.py; sleep 30; done    # keep this running
```

### 3. Run the C++ engine
```bash
./wing-a/build/quantcore
```

### 4. Run Wing A
```bash
cd wing-a
python main.py
```

You should see Wing A ingest signals from the signal directory, size them, pass the risk gate, and send orders to the engine. Fills appear once a live quote crosses a resting order — that can take a few minutes.

### 5. Dashboard
```bash
cd wing-a/dashboard
npm install && npm run dev      # http://localhost:3000
```

### Optional: Wing B ML Training & Monitoring UI
```bash
streamlit run wing-bb/dashboard/app.py
```

## Design Decisions Worth Highlighting

- **Two order-book representations, not one.** `order_book.cpp` (tree-based) handles correctness-critical order lifecycle and matching; `flat_order_book.hpp` (array-based) keeps per-price-level quantity for market-depth updates, where every update is a single allocation-free array write (measured ~4 ns, versus ~120–200 ns for the tree, which has to allocate a node and record each order). Reading the best bid is about 1 ns in both — the tree's is also a constant-time `begin()` — so the split pays off on updates, not reads. `BookRouter` keeps them in sync — and that sync is where a real bug lived: quote updates only touched the flat book, so resting orders never filled until the crossing check was added.
- **Two file/socket boundaries for two different jobs.** A polled file directory decouples research from execution (restart-tolerant, inspectable, no broker to run); ZeroMQ is reserved for the latency-sensitive Python↔C++ path, with PUSH/PULL where delivery matters (orders) and PUB/SUB where it's a broadcast (fills).
- **Polling over push for signals.** Slower than a push, but Wing A can be offline or restarted without Wing B knowing, and every signal is a file you can open and read.
- **Defence in depth on risk.** Two gates in two languages rather than one, so the last check doesn't rely on every upstream caller behaving.
- **Inverse-volatility sizing instead of `signal × constant`.** The intent is that each idea contributes comparable *risk*, not comparable share count (see the volatility-estimate caveat below).
- **TWAP slicing gated by a size threshold.** Small orders go out as a single order with no added latency; only orders above 500 shares are sliced.
- **SQL-first separation between domain storage and ML training.** Wing B's Python ETL stores normalized domain tables (`weekly_market`, `sec_fundamentals`, `macro_indicators`), while `common/views.sql` owns the point-in-time joins, target calculation (`pe_ratio`, `log_pe`), and filtering. `analytics/valuation.py` queries `v_training_dataset` and `v_scoring_universe` directly via SQL, making dataset tweaks and slicing pure SQL changes rather than Python ETL rewrites.
- **Fail loudly instead of faking data.** Fetch failures raise, the dashboard shows an error banner instead of mock numbers, and unimplemented metrics display "—".

## Known Limitations

Listed so they aren't a surprise:

- **Concentration limit is not enforced.** `max_concentration` (40%) is configured on both the Python and C++ side, but neither gate checks it. The C++ `RiskManager` also declares `NOTIONAL_LIMIT`, `CONCENTRATION` and `INVALID_PRICE` reject reasons without implementing them.
- **The Python gate doesn't see real fills.** `main.py` reports position updates to `RiskGate.on_fill()` with zero quantity/PnL, so the Python gate's position, notional and daily-loss state stays at zero; its order-size and rate-limit checks are live. The C++ gate does track real positions and daily loss from fills.
- **Rate limits differ** (10/s Python, 50/s C++) — they're configured independently.
- **Volatility estimate is crude.** It is computed from live quote-tick history and annualised with √252 as if the returns were daily, so it usually lands on the 5% floor. Sizing then differentiates mainly on confidence and price rather than true volatility. Feeding daily realised vol from Wing B's price table would fix it. The $10,000 risk budget is also fixed rather than tied to the cash ledger.
- **Fills depend on the market crossing our price.** There is no external liquidity, and a limit priced at the mid can sit unfilled.
- **Self-trades aren't modelled.** If an incoming order matches one of our own resting orders, the trade is recorded from the taker's side only.
- **The order-book panel is top-of-book only.** Full depth lives in the C++ engine and isn't exposed to the Python process.
- **Persistence lives in Python only** (via Wing A's mandatory SQLite store), and the C++ logger's fallback writes to stderr rather than a log file.
