# Dualis: A Dual-Wing Algorithmic Trading Engine

Dualis is a paper-trading system built to mirror how a quantitative fund is structured internally: a **research and portfolio-construction layer** that decides *what* to trade, and a **matching-engine layer** that decides *how* to trade it. Rather than one monolithic script, it is split into two independently deployable services — **Wing B** (analytics and signal generation) and **Wing A** (portfolio construction and execution) — that communicate through a shared JSON signal contract. Either wing can be developed, tested, or restarted without touching the other.

It covers the stack end to end: **ML-based alpha modeling, a human-analyst override path, a multithreaded C++ matching engine with an O(1) array-based price book, ZeroMQ between the Python execution layer and the C++ engine, optional TimescaleDB persistence, and a live FastAPI + React monitoring dashboard.** It runs entirely on your machine — no cloud account is needed, and Docker is only used for the optional TimescaleDB.

## Table of Contents
- [Architecture Overview](#architecture-overview)
- [What Is Real and What Is Simulated](#what-is-real-and-what-is-simulated)
- [Wing B Database: 3NF Tables, Relationships and Data Flow](#wing-b-database-3nf-tables-relationships-and-data-flow)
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

- **Wing B → Wing A: a polled local file directory** (`wing-bb/signals_out/signals/{model,analyst}/`). Wing B writes one JSON file per signal; Wing A polls the directory. This is the research/execution decoupling — neither side needs the other to be running.
- **Inside Wing A: ZeroMQ** between the Python execution layer and the C++ engine — PUSH/PULL for orders (and market-depth updates) going in, PUB/SUB for fills coming back. This is the low-latency hot path.

The two wings:

- **Wing B (Python analytics + SQL views)** — point-in-time data ingestion (yfinance OHLCV + `SPY` benchmark, SEC EDGAR Company Facts XBRL filings, and FRED/ALFRED macro vintages), SQL views (`common/views.sql`) that assemble the training and scoring panels directly in the database, a walk-forward tuned valuation model (`analytics/valuation.py`), and a Streamlit app with a human-analyst signal publisher. Its only output to Wing A is trading signals in a strict JSON contract.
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

## Wing B Database: 3NF Tables, Relationships and Data Flow

Wing B uses a normalized relational schema for market data, financial fundamentals, macroeconomic observations, analyst inputs, and model-training history. The base schema contains **12 physical tables**. The SQL views are derived query layers; they are **not additional physical tables**.

### 1. Entity-relationship diagram: the 12 base tables

```mermaid
erDiagram
    SECTORS o|--o{ SECURITIES : "classifies"
    SECURITIES ||--o{ SECTOR_PRICES : "has daily prices"
    SECURITIES ||--o{ WEEKLY_MARKET : "has weekly features"
    SECURITIES ||--o{ SEC_FUNDAMENTALS : "has SEC facts"
    SECURITIES ||--o{ ANALYST_SIGNALS : "is the signal ticker"
    MACRO_SERIES ||--o{ MACRO_INDICATORS : "defines observations"
    SECTOR_PRICES ||--o| WEEKLY_MARKET : "provides weekly snapshot"
    MODEL_TRAINING_RUNS ||--o{ MODEL_RUN_FEATURES : "records features"
    MODEL_TRAINING_RUNS ||--o{ MODEL_RUN_PARAMETERS : "records parameters"
    MODEL_TRAINING_RUNS ||--o{ MODEL_RUN_DETAILS : "records diagnostics"

    SECTORS {
        INTEGER sector_id PK
        VARCHAR_50 sector_name UK
    }
    SECURITIES {
        VARCHAR_10 ticker PK
        VARCHAR_120 company_name
        INTEGER sector_id FK
    }
    MACRO_SERIES {
        VARCHAR_20 series_id PK
        VARCHAR_100 series_name
    }
    SECTOR_PRICES {
        DATE trade_date PK
        VARCHAR_10 ticker PK, FK
        FLOAT open
        FLOAT high
        FLOAT low
        FLOAT close
        FLOAT adj_close
        BIGINT volume
        FLOAT dividends
        FLOAT stock_splits
    }
    WEEKLY_MARKET {
        DATE week_ending PK
        VARCHAR_10 ticker PK, FK
        DATE as_of_date UK
        FLOAT momentum_1m
        FLOAT momentum_3m
        FLOAT momentum_6m
        FLOAT momentum_12m
        FLOAT volatility_20d
        FLOAT volatility_60d
        FLOAT max_drawdown_60d
        FLOAT log_avg_dollar_volume_20d
        FLOAT volume_ratio_20d
        FLOAT atr_pct_14d
        FLOAT beta_252d
        FLOAT relative_momentum_6m
    }
    SEC_FUNDAMENTALS {
        VARCHAR_10 ticker PK, FK
        DATE period_end PK
        DATE available_date
        VARCHAR_64 availability_method
        FLOAT net_income_q
        FLOAT diluted_eps_q
        FLOAT total_assets
        FLOAT rev_growth
        FLOAT margin
        FLOAT ttm_eps
    }
    MACRO_INDICATORS {
        DATE obs_date PK
        VARCHAR_20 series_id PK, FK
        DATE available_date
        FLOAT value
    }
    ANALYST_SIGNALS {
        INTEGER id PK
        VARCHAR_10 ticker FK
        TIMESTAMP created_at
        VARCHAR_5 direction
        INTEGER conviction
        TEXT thesis
        TIMESTAMP expires_at
    }
    MODEL_TRAINING_RUNS {
        VARCHAR_36 run_id PK
        TIMESTAMP trained_at
        TEXT training_sql
        INTEGER training_rows
        VARCHAR_64 best_experiment
        VARCHAR_64 best_model_name
        FLOAT best_cv_mae
        FLOAT test_mae_log
        FLOAT test_rmse_log
    }
    MODEL_RUN_FEATURES {
        VARCHAR_36 run_id PK, FK
        VARCHAR_100 feature_name PK
        INTEGER feature_order
    }
    MODEL_RUN_PARAMETERS {
        VARCHAR_36 run_id PK, FK
        VARCHAR_100 parameter_name PK
        TEXT parameter_value
        VARCHAR_20 value_type
    }
    MODEL_RUN_DETAILS {
        VARCHAR_36 run_id PK, FK
        VARCHAR_150 detail_key PK
        TEXT detail_value
        VARCHAR_20 value_type
    }
```

**How to read the relationships**

- `sectors` → `securities`: one sector can classify many securities. A security's `sector_id` is optional.
- `securities` → `sector_prices`, `weekly_market`, `sec_fundamentals`, and `analyst_signals`: each of these rows references a valid ticker in `securities`.
- `macro_series` → `macro_indicators`: one FRED series definition, such as `DGS10`, can have many dated observations.
- `sector_prices` → `weekly_market`: each weekly feature row points to the exact daily price row used for its weekly snapshot. The composite foreign key is `weekly_market(as_of_date, ticker)` → `sector_prices(trade_date, ticker)`. The unique `(as_of_date, ticker)` constraint means a daily row can be used by at most one weekly row.
- `model_training_runs` → the three `model_run_*` tables: each training run has zero or many feature, parameter, and diagnostic-detail rows. The `run_id` foreign keys connect those child records to their parent run.

### 2. Base-table inventory: what each table stores

| Table | Role | Data stored |
|---|---|---|
| `sectors` | Reference/dimension | One row per sector name, identified by `sector_id`. |
| `securities` | Reference/dimension | One row per ticker, its company name, and an optional `sector_id`. |
| `macro_series` | Reference/dimension | FRED series identifiers and their readable names, such as `DGS10`, `CPIAUCSL`, `UNRATE`, and `VIXCLS`. |
| `sector_prices` | Market fact | Daily yfinance OHLCV, adjusted close, dividends, and stock splits, keyed by `(trade_date, ticker)`. |
| `weekly_market` | Market-feature fact | Weekly momentum, volatility, drawdown, liquidity, ATR, beta, and relative-momentum features. It references the daily snapshot rather than repeating OHLCV and sector fields. |
| `sec_fundamentals` | Fundamentals fact | Quarterly SEC-derived net income, diluted EPS, total assets, revenue growth, margin, TTM EPS, fiscal period end, and availability metadata. |
| `macro_indicators` | Macro fact | FRED/ALFRED observations: observation date, availability date, series ID, and numeric value. |
| `analyst_signals` | Human-input/audit fact | Analyst-created ticker, long/short direction, conviction, thesis, creation time, and expiry. |
| `model_training_runs` | Model-run parent | One summary row per training run: dataset range and counts, selected experiment/model, CV and test metrics, and execution timings. |
| `model_run_features` | Model-run child | The selected feature names and their order for a run. |
| `model_run_parameters` | Model-run child | Hyperparameter names, stored values, and value types for a run. |
| `model_run_details` | Model-run child | Flattened experiment results, fold diagnostics, importance values, and other run details as key/value records. |

### 3. Data lineage: how source data reaches the tables and model

```mermaid
flowchart TB
    subgraph SOURCES["External sources and human input"]
        YF["yfinance<br/>daily OHLCV + corporate actions<br/>SPY benchmark"]
        SEC["SEC EDGAR Company Facts<br/>quarterly XBRL facts + filing dates"]
        FRED["FRED / ALFRED<br/>macro observations + availability dates"]
        HUMAN["Streamlit analyst publisher<br/>ticker, direction, conviction, thesis"]
    end

    subgraph ETL["Wing B Python ETL"]
        PIPE["run_etl.py → etl/pipeline.py"]
        PRICE_CLEAN["Price validation / deduplication<br/>Polars cleaning"]
        MARKET_FE["Rolling market features<br/>then weekly sampling"]
        SEC_CLEAN["SEC fundamentals cleaning<br/>period_end + available_date"]
        MACRO_CLEAN["FRED / ALFRED shaping<br/>obs_date + available_date"]
        LOADER["common/db.py<br/>load_domain_frames()"]
    end

    subgraph BASE["3NF base tables"]
        SECTORS["sectors"]
        SECURITIES["securities"]
        PRICES["sector_prices"]
        WEEKLY["weekly_market"]
        FUND["sec_fundamentals"]
        SERIES["macro_series"]
        MACRO["macro_indicators"]
        ANALYST["analyst_signals"]
        RUNS["model_training_runs"]
        RUN_FEATURES["model_run_features"]
        RUN_PARAMS["model_run_parameters"]
        RUN_DETAILS["model_run_details"]
    end

    subgraph VIEWS["SQL views — derived, not base tables"]
        MACRO_VIEW["v_macro_factors"]
        PIT["v_weekly_pit_panel"]
        TRAIN["v_training_dataset"]
        SCORE_VIEW["v_scoring_universe"]
        DASH_VIEW["sector_fundamentals<br/>(dashboard view)"]
    end

    subgraph MODEL["Model and signal output"]
        VAL["analytics/valuation.py<br/>train, evaluate, score"]
        SCORER["scoring/scorer.py<br/>rank valid upside into signals"]
        WRITER["common/signal_writer.py<br/>build JSON contract + write files"]
        FILES[("signals_out/signals/{model,analyst}/*.json")]
        WINGA["Wing A signal ingestor"]
    end

    YF --> PIPE
    SEC --> PIPE
    FRED --> PIPE
    PIPE --> PRICE_CLEAN
    PIPE --> PRICE_CLEAN
    PIPE --> MARKET_FE
    PRICE_CLEAN --> LOADER
    MARKET_FE --> LOADER
    SEC --> SEC_CLEAN
    SEC_CLEAN --> LOADER
    FRED --> MACRO_CLEAN
    MACRO_CLEAN --> LOADER

    LOADER --> SECTORS
    LOADER --> SECURITIES
    LOADER --> SERIES
    LOADER --> PRICES
    LOADER --> WEEKLY
    LOADER --> FUND
    LOADER --> MACRO

    SECTORS --> SECURITIES
    SECURITIES --> PRICES
    SECURITIES --> WEEKLY
    SECURITIES --> FUND
    PRICES --> WEEKLY
    SERIES --> MACRO

    MACRO --> MACRO_VIEW
    SERIES --> MACRO_VIEW
    PRICES --> PIT
    WEEKLY --> PIT
    SECURITIES --> PIT
    SECTORS --> PIT
    FUND --> PIT
    MACRO_VIEW --> PIT
    MACRO --> PIT
    PIT --> TRAIN
    PIT --> SCORE_VIEW
    SCORE_VIEW --> DASH_VIEW

    TRAIN --> VAL
    SCORE_VIEW --> VAL
    VAL --> RUNS
    RUNS --> RUN_FEATURES
    RUNS --> RUN_PARAMS
    RUNS --> RUN_DETAILS
    VAL --> SCORER
    SCORER --> WRITER
    HUMAN --> ANALYST
    HUMAN --> WRITER
    WRITER --> FILES
    FILES --> WINGA
```

**Load order matters.** `load_domain_frames()` first synchronises reference rows in `sectors`, `securities`, and `macro_series`. It then upserts daily prices into `sector_prices` before weekly rows in `weekly_market`, followed by SEC and FRED facts. This order satisfies the foreign-key dependencies. The loader also removes duplicated `sector` and `series_name` values from fact frames and maps a macro `observation_date` field to `obs_date`.

### 4. SQL views: how normalized tables become model-ready data

The base tables store domain facts separately. The views assemble them into wider analytical projections without storing another copy of the combined dataset.

| View | Reads from / purpose |
|---|---|
| `v_macro_factors` | Reads `macro_indicators` and `macro_series`; calculates CPI year-on-year growth and exposes the selected macro series in a consistent long format. |
| `v_weekly_pit_panel` | Joins `weekly_market` to the matching `sector_prices` row, obtains sector through `securities` → `sectors`, selects SEC facts available by the weekly `as_of_date`, and attaches the latest eligible macro observations. It calculates `pe_ratio` and `log_pe`. |
| `v_training_dataset` | Filters the panel to historical rows with a valid positive close and positive TTM EPS, giving the model a valid P/E and log-P/E target. |
| `v_scoring_universe` | Keeps the latest weekly row for each ticker. It deliberately retains companies with zero, negative, or missing EPS; their P/E and upside may be `NULL`. |
| `sector_fundamentals` | A dashboard-friendly view over `v_scoring_universe`, not a physical base table. It exposes the latest company snapshot. |

**Point-in-time rules:** the SEC lookup uses `available_date <= as_of_date`; the macro lookup uses the stricter `available_date < as_of_date`. CPI YoY is calculated in `v_macro_factors` using the observation 12 monthly records earlier. `pe_ratio` is calculated as `close / ttm_eps` only where both are positive, and `log_pe` is the natural logarithm of that ratio.

### 5. Important distinction: base tables versus views and legacy tables

- The active schema has **12 physical base tables** listed above.
- `v_macro_factors`, `v_weekly_pit_panel`, `v_training_dataset`, `v_scoring_universe`, and `sector_fundamentals` are **SQL views**, not physical tables.
- In the 3NF design, `sector_fundamentals` is a view. The old physical table with that name is archived by the migration as a `_legacy_backup` table.
- The old `weekly_features` table, if present, is also archived by the migration. The active weekly feature table is `weekly_market`.
- Wing A's optional TimescaleDB persistence for execution/PnL is separate from Wing B's normalized analytics database.

**Current schema assumptions and limits**

- `securities` stores the current sector mapping for a ticker. It does not preserve sector history; point-in-time historical sector classification would need a dated sector-history table.
- `macro_indicators` stores one first-release record per `(obs_date, series_id)`. It is not a complete store of every later ALFRED revision/vintage.
- `sec_fundamentals` stores one selected record per `(ticker, period_end)`. Multiple amended filings or restatements are not separately versioned in this schema.
- The supplied `migrate_to_3nf.py` migration utility is for an existing file-backed SQLite database. It creates a timestamped backup before changing the database; it is not a PostgreSQL migration utility.

---

## Data Flow: Signal to Fill, by Exact File

The diagram traces one model signal — `{"symbol":"AAPL","signal":0.8,"confidence":0.8,"target_qty":400,"limit_price_bps":0}` — through the local JSON handoff and execution path, from Wing B to a fill on the dashboard.

```mermaid
graph TD
    subgraph WingB["WING B — Analytics & Signal Generation"]
        ETL["run_etl.py → etl/pipeline.py<br/>extract, clean, engineer, load_domain_frames()"]
        SQL["common/views.sql<br/>v_macro_factors → v_weekly_pit_panel<br/>→ training / scoring / dashboard views"]
        SCORE["run_score.py → scoring/scorer.py<br/>SQL-driven valuation model → alpha score<br/>(looped, ~every 30s)"]
        ANALYST["dashboard/pages/5_signal_publisher.py<br/>human analyst UI (Streamlit)"]
        DB[("Wing B SQL database<br/>12 normalized 3NF base tables<br/>+ 5 SQL views")]
        WRITER["common/signal_writer.py<br/>build contract JSON + write local files"]

        ETL --> DB --> SQL --> SCORE
        SCORE --> WRITER
        ANALYST --> DB
        ANALYST --> WRITER
    end

    SIGDIR[("wing-bb/signals_out/signals/{model,analyst}/*.json<br/>shared local JSON contract")]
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
        TS[("TimescaleDB<br/>optional")]
        API["dashboard/api.py<br/>FastAPI, read-only GETs"]
        REACT["React dashboard<br/>polls /api/snapshot every 2s"]

        ZMQPUB --> FILLSUB --> MAIN
        MAIN --> OM
        MAIN --> PNL
        MAIN --> API
        PNL -.-> TS
        API --> REACT
    end
```

**Reading the diagram:** a signal is born in Wing B and lands in the signal directory as a JSON file. Wing A polls it, sizes it against a live Alpaca quote into a limit order, passes the Python risk gate, and sends it over ZeroMQ. In the C++ core it passes a second, independent risk check and rests in the order book. Meanwhile every Alpaca quote is also pushed into the same engine as a `MARKET_DEPTH` update; when a quote crosses a resting order, the trade fires, the engine updates its risk state and publishes the fill on a PUB socket, and Wing A fans it out to the order manager, the PnL tracker, and the dashboard.

---

## Wing B: The Analytics & Signal Generation Core

Wing B owns data processing and modeling. It blends **systematic, ML-driven signals** with **discretionary, human-driven signals** through the same publication path, so Wing A never needs to know which kind it is consuming — both arrive as the same `AlphaSignal` JSON.

### 1. Data pipeline & SQL point-in-time layer

`run_etl.py` → `etl/pipeline.py` orchestrates three external data sources. The Python ETL performs extraction, validation, cleaning, and feature engineering; `common/db.py::load_domain_frames()` loads the normalized facts and their reference rows.

- **Market data (`yfinance`)** — downloads daily OHLCV, adjusted close, dividends, and stock splits for the equity universe plus `SPY`. The cleaned equity observations are stored in `sector_prices`. `SPY` is retained during feature calculation to calculate beta and relative momentum, but is excluded from the equity price and weekly-feature tables. Rolling momentum, volatility, drawdown, liquidity, ATR, beta, and relative momentum are sampled at each ticker's final trading observation of the week and stored in `weekly_market`.
- **Company fundamentals (SEC EDGAR Company Facts)** — quarterly Company Facts observations are cleaned into `sec_fundamentals`. The active table stores `ticker`, `period_end`, `available_date`, `availability_method`, `net_income_q`, `diluted_eps_q`, `total_assets`, `rev_growth`, `margin`, and `ttm_eps`. Keeping the filing/availability date alongside the fiscal period end lets the SQL layer avoid using information before it was available.
- **Macroeconomic data (FRED / ALFRED)** — the observation values are stored in `macro_indicators` (`obs_date`, `available_date`, `series_id`, `value`), while readable series definitions are stored once in `macro_series` (`series_id`, `series_name`). The configured series include `DGS10`, `CPIAUCSL`, `UNRATE`, and `VIXCLS`. The availability date supplied by the extractor is retained for point-in-time filtering.
- **Reference data** — `sectors` stores each sector name once, and `securities` stores one row per ticker with an optional `sector_id`. The loader synchronizes these reference rows before inserting market and SEC facts. `macro_series` is also synchronized before macro observations are inserted.

### 1.1 The active 3NF database

The active schema contains 12 base tables:

- **Reference tables:** `sectors`, `securities`, `macro_series`.
- **Market and source facts:** `sector_prices`, `weekly_market`, `sec_fundamentals`, `macro_indicators`.
- **Application/model records:** `analyst_signals`, `model_training_runs`, `model_run_features`, `model_run_parameters`, `model_run_details`.

The key relationships are:

- `sectors.sector_id` → `securities.sector_id`.
- `securities.ticker` → `sector_prices.ticker`, `weekly_market.ticker`, `sec_fundamentals.ticker`, and `analyst_signals.ticker`.
- `macro_series.series_id` → `macro_indicators.series_id`.
- `weekly_market(as_of_date, ticker)` → `sector_prices(trade_date, ticker)` using a composite foreign key.
- `model_training_runs.run_id` → each of `model_run_features.run_id`, `model_run_parameters.run_id`, and `model_run_details.run_id`.

`weekly_market` stores only weekly engineered features; daily OHLCV stays in `sector_prices`. It does not repeat the sector name either: the sector is obtained through `securities` and `sectors` when the SQL view is built.

### 1.2 SQL views: point-in-time joins and serving datasets

The ETL does not pre-join every source into one wide DataFrame for storage. Instead, `wing-bb/common/views.sql` provides these read-only projections:

1. `v_macro_factors` — transforms macro observations and calculates CPI year-on-year growth.
2. `v_weekly_pit_panel` — combines the weekly market snapshot with its daily price row, the security's sector, the latest eligible SEC fundamental data, and the latest eligible macro observations.
3. `v_training_dataset` — filters the panel to rows with a valid positive P/E target (`close > 0` and `ttm_eps > 0`).
4. `v_scoring_universe` — selects the latest weekly observation per ticker without excluding loss-making companies. Their market P/E and upside can be `NULL`.
5. `sector_fundamentals` — a dashboard-friendly view over the latest scoring universe; it is **not** a physical table in the new design.

The SEC as-of lookup uses `available_date <= as_of_date`; the macro lookup uses `available_date < as_of_date`. The panel calculates `pe_ratio = close / ttm_eps` only when both values are positive, then calculates `log_pe = LN(pe_ratio)`. These rules keep the historical training panel aligned to information that was available at each weekly observation.

`v_training_dataset` and `v_scoring_universe` are SQL views, so they do not duplicate and persist a second copy of the source facts. `analytics/valuation.py` queries them directly.

If live fetching fails, the data-source layer is intended to fail rather than silently substitute synthetic observations unless synthetic mode has explicitly been enabled for an offline/demo run.

### 2. SQL-driven ML alpha generation

`scoring/scorer.py` and `analytics/valuation.py` pull training and scoring data directly via SQL (`SELECT * FROM v_training_dataset ORDER BY week_ending, ticker` and `SELECT * FROM v_scoring_universe ORDER BY ticker`, with optional custom `training_sql` / `scoring_sql` overrides):

- **Walk-forward model selection & tuning** — models `log_pe` (handling extreme right-skew in P/E ratios, converting back via `exp`) inside a leak-free `ColumnTransformer` + `Pipeline` (median imputation, standard scaling, one-hot `sector`). Evaluates five progressive feature sets (`A_baseline` to `E_add_liquidity`) across four candidates (`Baseline`, `Ridge`, `Random Forest`, `Gradient Boosting`) using date-grouped `TimeSeriesSplit` folds, tunes the winning architecture via `GridSearchCV` (`neg_mean_absolute_error`), and validates on a chronological 20% holdout split.
- **Caching & explainability** — caches the fitted bundle (`MODEL_CACHE_DIR`, keyed by the SQL, date range, row count, and a hash of the training dataset so historical data corrections invalidate the cache), and surfaces holdout metrics, CV results, permutation importance, and per-stock SHAP explanations in `dashboard/pages/4_valuation_model.py`.
- **Signal construction** — ranks each ticker's predicted `upside = fair_pe / pe_ratio - 1` cross-sectionally across the universe and maps ranks into `[-1.0, +1.0]`, routing every signal through `common/signal_writer.py`.

### 3. Human-in-the-loop: the analyst signal bridge

`dashboard/pages/5_signal_publisher.py` (part of the Streamlit app, `streamlit run wing-bb/dashboard/app.py`) lets an analyst inject a discretionary idea into the same path the model uses: ticker, direction, conviction (mapped to `confidence`), and a written thesis. The analyst entry is stored in the `analyst_signals` base table as an audit trail (with its ticker linked to `securities`), then emitted through `signal_writer.py` as a contract JSON file. Wing A picks it up on its next poll. Model-generated signals are emitted as files too; they are not rows in `analyst_signals`.

### 4. Scheduling

`run_etl.py` and `run_score.py` are plain scripts. Locally, run the ETL once (or daily) and loop the scorer:

```bash
while true; do python run_score.py; sleep 30; done
```

30 seconds is a testing cadence chosen for fast feedback. The fundamentals being scored do not change intraday, so re-scoring mostly re-emits near-identical scores — but with fresh timestamps, which keeps signals inside Wing A's 300 s staleness window and gives Wing A a fresh quote to price each new limit order against.

Airflow DAG definitions (`wing-bb/dags/`) exist as an option for scheduled deployment, but Airflow is **not** part of the local run path and nothing here requires it.

---

## The Signal Contract: Bridging Wing B and Wing A

Every producer builds signals through `common/signal_writer.py` using the same JSON schema. The writer stores files under the configured local signal directory (by default `signals_out/signals/{model,analyst}/`). This contract *is* the boundary between the wings:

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
- **`pnl/tracker.py`** — keeps positions (VWAP cost basis), realised and unrealised PnL, and a **synthetic cash ledger**: it starts at `STARTING_CASH_USD` (default $50,000), is debited on our buys and credited on our sells, and `equity = cash + marked positions`. Fills and positions are persisted to TimescaleDB if it is reachable; otherwise it logs the failure and carries on.
- **Dashboard** — `dashboard/api.py` is a **read-only** FastAPI app (GET endpoints only, port 8000) and the React app (Vite, port 3000) polls `/api/snapshot` every 2 s through a Zustand store. The Overview screen shows headline metrics (session PnL, open orders, drawdown), a top-of-book **order book** panel, a **risk** panel rendering each limit as a utilisation bar, a **PnL** panel (session / realised / unrealised, cash and equity, intraday chart), and a scrolling **fill feed**. Every panel is labelled with the backend file that produces its data. If the API is unreachable, the dashboard shows an error banner — it never falls back to mock data — and metrics that aren't implemented (portfolio β, ZMQ latency) show "—" rather than an invented number. It is a monitoring tool: there are no controls for cancelling orders or changing limits.

---

## Optional Infrastructure

Nothing is required to run the system directly on your machine (see Getting Started). Two optional layers sit on top.

### Run everything in containers (Docker Compose)

The root `docker-compose.yml` runs the whole stack — the C++ engine, Wing A's Python process (including the dashboard API on port 8000), Wing B's ETL-then-score loop, the React dashboard, and TimescaleDB:

```bash
docker compose up --build
```

- The C++ engine is a multi-stage build (`wing-a/docker/engine.Dockerfile`): a full toolchain image compiles it, and only the binary and its runtime libraries are copied into the final image.
- Each container has its own filesystem, so Wing B and Wing A share the signal files through a named volume (`signals`, mounted at `/data`). Wing A reaches the engine by service name (`ZMQ_ENGINE_HOST=engine`) instead of `localhost`.
- Secrets are read from the existing `wing-a/.env` and `wing-bb/.env`; they are not baked into any image.
- The React dashboard is the `frontend` container: nginx serves the built app and forwards `/api/*` to Wing A, so the browser only talks to one address — open **http://localhost:3000** (`FRONTEND_PORT=3100 docker compose up` to use another port; `npm run dev` also wants 3000, so stop one of them). Your Alpaca free plan allows one live stream per account, so only one running copy of Wing A (this stack *or* a cloud deployment) can receive prices at a time; the second shows the gateway as DOWN and logs `connection limit exceeded`.

To run only the database (for persistence while running everything else directly): `docker compose up -d timescaledb`, then `psql postgresql://quant:quant@localhost:5434/quantcore -f wing-a/db/schema.sql`. Persistence happens in Python (`PnLTracker`); the C++ `persist_trade()` / `pg_pool.hpp` path is not wired up.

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

The C++ engine needs libzmq, cppzmq, nlohmann-json and the PostgreSQL client libraries (`brew install zeromq cppzmq nlohmann-json`), plus a C++20 compiler.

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

### Optional: Wing B analyst UI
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
- **SQL-first separation between domain storage and ML training.** Wing B stores source facts in 3NF base tables (`sector_prices`, `weekly_market`, `sec_fundamentals`, `macro_indicators`) and shared reference data in (`sectors`, `securities`, `macro_series`). `common/views.sql` assembles point-in-time panels and targets without duplicating the normalized facts. `analytics/valuation.py` reads `v_training_dataset` and `v_scoring_universe`; training-run summaries and their feature, parameter, and diagnostic records are stored in the four normalized model-run tables.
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
- **Persistence lives in Python only** (see Optional Infrastructure), and the C++ logger's fallback writes to stderr rather than a log file.
