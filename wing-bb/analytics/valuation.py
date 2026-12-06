"""
valuation.py — SQL-driven ML fair-value estimation, model selection,
hyperparameter tuning, holdout evaluation, training-run logging, and SHAP.

Database / ML Separation:
- Data assembly, point-in-time joins, macro YoY, target construction (`pe_ratio`,
  `log_pe`), and target filtering (`ttm_eps > 0`, `close > 0`) live in SQL
  (`common/views.sql`).
- `train_and_evaluate()` pulls the training panel directly via SQL, benchmarks
  progressive feature sets across candidate models with date-grouped
  `TimeSeriesSplit` folds, records fit/tune timings and per-fold diagnostics,
  logs run metadata and normalized child records to the 3NF model-run tables,
  and caches the fitted bundle.
- `train_and_score()` scores the latest cross-section via `v_scoring_universe`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd
from sklearn.base import clone
from sklearn.compose import ColumnTransformer
from sklearn.dummy import DummyRegressor
from sklearn.ensemble import GradientBoostingRegressor, RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.inspection import permutation_importance
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
from sklearn.model_selection import GridSearchCV, TimeSeriesSplit
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sqlalchemy import text

from common.config import MODEL_CACHE_DIR
from common.db import engine, init_tables

logger = logging.getLogger(__name__)

DEFAULT_TRAINING_SQL = "SELECT * FROM v_training_dataset ORDER BY week_ending, ticker"
DEFAULT_SCORING_SQL = "SELECT * FROM v_scoring_universe ORDER BY ticker"

FEATURES = [
    "momentum_6m",
    "volatility_60d",
    "max_drawdown_60d",
    "dgs10",
    "relative_momentum_6m",
    "log_avg_dollar_volume_20d",
    "sector",
]

FEATURE_SETS: dict[str, list[str]] = {
    "A_baseline": [
        "momentum_6m",
        "volatility_60d",
        "sector",
    ],
    "B_add_drawdown": [
        "momentum_6m",
        "volatility_60d",
        "max_drawdown_60d",
        "sector",
    ],
    "C_add_interest_rate": [
        "momentum_6m",
        "volatility_60d",
        "max_drawdown_60d",
        "dgs10",
        "sector",
    ],
    "D_add_relative_momentum": [
        "momentum_6m",
        "volatility_60d",
        "max_drawdown_60d",
        "dgs10",
        "relative_momentum_6m",
        "sector",
    ],
    "E_add_liquidity": [
        "momentum_6m",
        "volatility_60d",
        "max_drawdown_60d",
        "dgs10",
        "relative_momentum_6m",
        "log_avg_dollar_volume_20d",
        "sector",
    ],
}

FEATURE_SET_DESCRIPTIONS: dict[str, str] = {
    "A_baseline": "6m momentum + 60d volatility + sector",
    "B_add_drawdown": "+ 60d max drawdown (downside risk)",
    "C_add_interest_rate": "+ 10Y Treasury yield (macro discount rate)",
    "D_add_relative_momentum": "+ 6m relative momentum vs SPY",
    "E_add_liquidity": "+ 20d log avg dollar volume (liquidity)",
}

MODEL_CANDIDATES: dict[str, Any] = {
    "Baseline": DummyRegressor(strategy="median"),
    "Ridge": Ridge(alpha=1.0),
    "Random Forest": RandomForestRegressor(
        n_estimators=200,
        max_depth=6,
        min_samples_leaf=5,
        random_state=42,
        n_jobs=-1,
    ),
    "Gradient Boosting": GradientBoostingRegressor(
        n_estimators=150,
        learning_rate=0.05,
        max_depth=2,
        min_samples_leaf=5,
        random_state=42,
    ),
}


def load_sql_dataset(sql: str) -> pd.DataFrame:
    """Execute a SQL query against the shared DB and normalise date/target types."""
    df = pd.read_sql(text(sql), engine)
    if df.empty:
        raise RuntimeError(
            "SQL query returned 0 rows. Run `python run_etl.py` first or verify your SQL filter."
        )
    if "week_ending" in df.columns:
        df["week_ending"] = pd.to_datetime(df["week_ending"], errors="coerce")
    if "as_of_date" in df.columns:
        df["as_of_date"] = pd.to_datetime(df["as_of_date"], errors="coerce")
    df = df.replace([np.inf, -np.inf], np.nan)
    if "log_pe" not in df.columns and "pe_ratio" in df.columns:
        positive_pe = pd.to_numeric(df["pe_ratio"], errors="coerce") > 0
        df = df.loc[positive_pe].copy()
        df["log_pe"] = np.log(pd.to_numeric(df["pe_ratio"], errors="coerce"))
    return df


def make_preprocessor(features: list[str]) -> ColumnTransformer:
    """Build median-imputation + standard-scaling + one-hot sector preprocessor."""
    numerical_features = [col for col in features if col != "sector"]
    categorical_features = ["sector"] if "sector" in features else []

    transformers: list[tuple[str, Any, list[str]]] = []
    if numerical_features:
        numerical_pipeline = Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scaler", StandardScaler()),
            ]
        )
        transformers.append(("numerical", numerical_pipeline, numerical_features))

    if categorical_features:
        categorical_pipeline = Pipeline(
            [
                (
                    "encoder",
                    OneHotEncoder(handle_unknown="ignore", sparse_output=False),
                ),
            ]
        )
        transformers.append(("categorical", categorical_pipeline, categorical_features))

    return ColumnTransformer(transformers)


def make_model_pipeline(features: list[str], estimator: Any) -> Pipeline:
    """Combine preprocessing and estimator into one leak-free scikit-learn Pipeline."""
    return Pipeline(
        [
            ("preprocessor", make_preprocessor(features)),
            ("model", estimator),
        ]
    )


def split_train_test(
    model_df: pd.DataFrame, train_ratio: float = 0.80
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Chronological split by unique week_ending dates."""
    unique_dates = np.sort(model_df["week_ending"].unique())
    if len(unique_dates) < 5:
        raise ValueError("Need at least 5 unique weeks for train/test split.")
    split_pos = max(1, min(len(unique_dates) - 1, int(len(unique_dates) * train_ratio)))
    test_start_date = unique_dates[split_pos]

    development_df = (
        model_df[model_df["week_ending"] < test_start_date]
        .copy()
        .reset_index(drop=True)
    )
    test_df = (
        model_df[model_df["week_ending"] >= test_start_date]
        .copy()
        .reset_index(drop=True)
    )
    return development_df, test_df


def make_date_folds(
    data: pd.DataFrame,
    n_splits: int = 5,
    validation_weeks: int = 26,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Create chronological folds while keeping every stock-week together."""
    if "week_ending" not in data.columns:
        raise ValueError("Training data must contain a week_ending column.")

    dates = np.sort(pd.to_datetime(data["week_ending"]).dropna().unique())
    n_dates = len(dates)
    if n_dates < 3:
        raise ValueError(
            f"Need at least 3 distinct development weeks for time-series CV; found {n_dates}."
        )

    # TimeSeriesSplit requires n_splits * test_size < n_samples. Keep at least
    # one initial training date and use smaller folds for shorter histories.
    effective_splits = min(n_splits, max(2, n_dates // 4), n_dates - 1)
    effective_splits = max(2, effective_splits)
    max_validation = max(1, (n_dates - 2) // (effective_splits + 1))
    effective_val_weeks = min(validation_weeks, max_validation)

    splitter = TimeSeriesSplit(
        n_splits=effective_splits,
        test_size=effective_val_weeks,
    )

    folds: list[tuple[np.ndarray, np.ndarray]] = []
    week_series = pd.to_datetime(data["week_ending"])
    for train_positions, valid_positions in splitter.split(dates):
        train_dates = dates[train_positions]
        valid_dates = dates[valid_positions]
        train_rows = np.flatnonzero(week_series.isin(train_dates).to_numpy())
        valid_rows = np.flatnonzero(week_series.isin(valid_dates).to_numpy())
        if len(train_rows) == 0 or len(valid_rows) == 0:
            continue
        folds.append((train_rows, valid_rows))

    if len(folds) < 2:
        raise ValueError(
            "Could not create at least two valid date-grouped CV folds. "
            "Add more historical weeks or reduce the requested split count."
        )
    return folds


def describe_folds(
    development_df: pd.DataFrame,
    folds: list[tuple[np.ndarray, np.ndarray]],
) -> pd.DataFrame:
    """Summarize each walk-forward fold's train/validation date bounds and row counts."""
    rows: list[dict[str, Any]] = []
    for idx, (train_idx, valid_idx) in enumerate(folds, start=1):
        tr = development_df.iloc[train_idx]
        va = development_df.iloc[valid_idx]
        rows.append(
            {
                "fold": f"Fold {idx}",
                "train_start": str(pd.Timestamp(tr["week_ending"].min()).date()),
                "train_end": str(pd.Timestamp(tr["week_ending"].max()).date()),
                "valid_start": str(pd.Timestamp(va["week_ending"].min()).date()),
                "valid_end": str(pd.Timestamp(va["week_ending"].max()).date()),
                "train_rows": int(len(tr)),
                "valid_rows": int(len(va)),
            }
        )
    return pd.DataFrame(rows)


def compare_models(
    data: pd.DataFrame,
    features: list[str],
    folds: list[tuple[np.ndarray, np.ndarray]],
) -> pd.DataFrame:
    """Evaluate candidate models across date-grouped folds with MAE and fit timings."""
    results: list[dict[str, Any]] = []
    for model_name, estimator in MODEL_CANDIDATES.items():
        fold_errors: list[float] = []
        fold_times: list[float] = []
        for train_idx, valid_idx in folds:
            train = data.iloc[train_idx]
            valid = data.iloc[valid_idx]

            t0 = time.perf_counter()
            pipeline = make_model_pipeline(features, clone(estimator))
            pipeline.fit(train[features], train["log_pe"])
            predictions = pipeline.predict(valid[features])
            fold_times.append(time.perf_counter() - t0)

            fold_errors.append(float(mean_absolute_error(valid["log_pe"], predictions)))

        results.append(
            {
                "model": model_name,
                "mean_cv_mae": float(np.mean(fold_errors)),
                "std_cv_mae": float(np.std(fold_errors)),
                "mean_fit_time_s": float(np.mean(fold_times)),
                "total_fit_time_s": float(np.sum(fold_times)),
                "fold_maes": fold_errors,
            }
        )
    return pd.DataFrame(results).sort_values("mean_cv_mae").reset_index(drop=True)


def _tune_best_model_detailed(
    model_name: str,
    features: list[str],
    development_df: pd.DataFrame,
    folds: list[tuple[np.ndarray, np.ndarray]],
) -> tuple[Pipeline, dict[str, Any], float, pd.DataFrame, float]:
    """Tune winning model and return pipeline, params, score, grid df, and tune_time_s."""
    t0 = time.perf_counter()
    if model_name == "Baseline":
        pipeline = make_model_pipeline(features, clone(MODEL_CANDIDATES["Baseline"]))
        pipeline.fit(development_df[features], development_df["log_pe"])
        return pipeline, {}, float("nan"), pd.DataFrame(), time.perf_counter() - t0

    if model_name == "Ridge":
        estimator = Ridge()
        parameter_grid: dict[str, Any] = {"model__alpha": [0.1, 1, 10, 100]}
    elif model_name == "Random Forest":
        estimator = RandomForestRegressor(random_state=42, n_jobs=-1)
        parameter_grid = {
            "model__n_estimators": [100, 200],
            "model__max_depth": [4, 6, 10],
            "model__min_samples_leaf": [3, 5, 10],
        }
    elif model_name == "Gradient Boosting":
        estimator = GradientBoostingRegressor(random_state=42)
        parameter_grid = {
            "model__n_estimators": [100, 200],
            "model__learning_rate": [0.03, 0.05],
            "model__max_depth": [1, 2],
            "model__min_samples_leaf": [3, 5],
        }
    else:
        raise ValueError(f"Unsupported model for tuning: {model_name}")

    pipeline = make_model_pipeline(features, estimator)
    search = GridSearchCV(
        estimator=pipeline,
        param_grid=parameter_grid,
        scoring="neg_mean_absolute_error",
        cv=folds,
        n_jobs=-1,
        refit=True,
    )
    search.fit(development_df[features], development_df["log_pe"])
    tune_time_s = time.perf_counter() - t0

    cv_res = pd.DataFrame(search.cv_results_)
    tuning_rows: list[dict[str, Any]] = []
    for _, r in cv_res.iterrows():
        params_clean = {k.replace("model__", ""): v for k, v in r["params"].items()}
        tuning_rows.append(
            {
                "params": json.dumps(params_clean, sort_keys=True),
                "cv_mae": float(-r["mean_test_score"]),
                "std_cv_mae": float(r["std_test_score"]),
                "mean_fit_time_s": float(r["mean_fit_time"]),
                "rank": int(r["rank_test_score"]),
            }
        )
    tuning_df = pd.DataFrame(tuning_rows).sort_values("rank").reset_index(drop=True)

    return (
        search.best_estimator_,
        dict(search.best_params_),
        float(-search.best_score_),
        tuning_df,
        tune_time_s,
    )


def tune_best_model(
    model_name: str,
    features: list[str],
    development_df: pd.DataFrame,
    folds: list[tuple[np.ndarray, np.ndarray]],
) -> tuple[Pipeline, dict[str, Any], float]:
    """Hyperparameter tune the winning model architecture with GridSearchCV."""
    best_est, best_params, best_score, _, _ = _tune_best_model_detailed(
        model_name, features, development_df, folds
    )
    return best_est, best_params, best_score


def evaluate_model(
    pipeline: Pipeline,
    test_df: pd.DataFrame,
    features: list[str],
) -> tuple[dict[str, float], pd.DataFrame]:
    """Evaluate a fitted pipeline on the chronological holdout test set."""
    X_test = test_df[features]
    y_test = test_df["log_pe"]

    predicted_log_pe = pipeline.predict(X_test)
    predicted_pe = np.exp(predicted_log_pe)

    metrics = {
        "mae_log": float(mean_absolute_error(y_test, predicted_log_pe)),
        "rmse_log": float(np.sqrt(mean_squared_error(y_test, predicted_log_pe))),
        "r2_log": float(r2_score(y_test, predicted_log_pe)),
        "mae_pe": float(mean_absolute_error(test_df["pe_ratio"], predicted_pe)),
        "rmse_pe": float(np.sqrt(mean_squared_error(test_df["pe_ratio"], predicted_pe))),
    }

    comparison_df = test_df[["week_ending", "ticker", "sector", "pe_ratio"]].copy()
    comparison_df["predicted_pe"] = predicted_pe
    comparison_df["error"] = comparison_df["pe_ratio"] - comparison_df["predicted_pe"]
    comparison_df["absolute_error"] = comparison_df["error"].abs()
    return metrics, comparison_df


def compute_permutation_importance(
    pipeline: Pipeline,
    test_df: pd.DataFrame,
    features: list[str],
) -> pd.DataFrame:
    """Compute holdout permutation importance (MAE decrease when shuffled)."""
    importance = permutation_importance(
        pipeline,
        test_df[features],
        test_df["log_pe"],
        scoring="neg_mean_absolute_error",
        n_repeats=10,
        random_state=42,
    )
    return (
        pd.DataFrame(
            {
                "feature": features,
                "importance": importance.importances_mean,
            }
        )
        .sort_values("importance", ascending=False)
        .reset_index(drop=True)
    )


def build_win_explanation(bundle: dict[str, Any]) -> dict[str, Any]:
    """Derive quantitative reasons explaining why the winning model beat alternatives."""
    cv_results: pd.DataFrame = bundle["cv_results"]
    best_exp = bundle["best_experiment"]
    best_model = bundle["best_model_name"]
    best_row = cv_results.iloc[0]
    best_mae = float(best_row["mean_cv_mae"])

    # 1. Gain over Baseline on the same experiment (or overall median baseline)
    baseline_rows = cv_results[
        (cv_results["model"] == "Baseline") & (cv_results["experiment"] == best_exp)
    ]
    if baseline_rows.empty:
        baseline_rows = cv_results[cv_results["model"] == "Baseline"]
    baseline_mae = float(baseline_rows["mean_cv_mae"].iloc[0]) if not baseline_rows.empty else np.nan
    gain_vs_baseline_pct = (
        ((baseline_mae - best_mae) / baseline_mae) * 100.0
        if np.isfinite(baseline_mae) and baseline_mae > 0
        else 0.0
    )

    # 2. Runner-up model (next best distinct model across experiments)
    other_models = cv_results[cv_results["model"] != best_model]
    runner_up_model = str(other_models.iloc[0]["model"]) if not other_models.empty else "N/A"
    runner_up_mae = float(other_models.iloc[0]["mean_cv_mae"]) if not other_models.empty else np.nan
    margin_vs_runner_up = float(runner_up_mae - best_mae) if np.isfinite(runner_up_mae) else 0.0

    # 3. Feature ablation gain (A_baseline -> winning experiment for winning model)
    model_across_exps = cv_results[cv_results["model"] == best_model].set_index("experiment")
    ablation_gain_pct = 0.0
    if "A_baseline" in model_across_exps.index and best_exp in model_across_exps.index:
        exp_a_mae = float(model_across_exps.loc["A_baseline", "mean_cv_mae"])
        if exp_a_mae > 0:
            ablation_gain_pct = ((exp_a_mae - best_mae) / exp_a_mae) * 100.0

    # 4. Tuning gain
    tuned_cv_mae = bundle.get("best_cv_mae", best_mae)
    tune_gain = float(best_mae - tuned_cv_mae) if np.isfinite(tuned_cv_mae) else 0.0

    # 5. Top driver from permutation importance
    imp_df: pd.DataFrame = bundle["importance_df"]
    top_feature = str(imp_df.iloc[0]["feature"]) if not imp_df.empty else "N/A"
    top_importance = float(imp_df.iloc[0]["importance"]) if not imp_df.empty else 0.0

    return {
        "best_model": best_model,
        "best_experiment": best_exp,
        "baseline_mae": baseline_mae,
        "pre_tune_cv_mae": best_mae,
        "tuned_cv_mae": tuned_cv_mae,
        "gain_vs_baseline_pct": gain_vs_baseline_pct,
        "runner_up_model": runner_up_model,
        "runner_up_mae": runner_up_mae,
        "margin_vs_runner_up": margin_vs_runner_up,
        "ablation_gain_pct": ablation_gain_pct,
        "tune_gain": tune_gain,
        "top_feature": top_feature,
        "top_importance": top_importance,
    }


def _json_safe(value: Any) -> Any:
    """Convert NumPy/pandas values into JSON-safe Python values."""
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.isoformat()
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _value_for_child_table(value: Any) -> tuple[str | None, str]:
    """Encode a model parameter/detail value and retain its original type."""
    safe = _json_safe(value)
    if safe is None:
        return None, "null"
    if isinstance(safe, bool):
        return ("true" if safe else "false"), "boolean"
    if isinstance(safe, int):
        return str(safe), "integer"
    if isinstance(safe, float):
        if not np.isfinite(safe):
            return None, "null"
        return repr(safe), "number"
    if isinstance(safe, str):
        return safe, "string"
    return json.dumps(safe, sort_keys=True), "json"


def _flatten_detail_values(value: Any, prefix: str = "") -> list[tuple[str, Any]]:
    """Flatten nested dictionaries/lists into key-value rows for model_run_details."""
    rows: list[tuple[str, Any]] = []
    if isinstance(value, dict):
        if not value:
            return [(prefix or "value", {})]
        for key, child in value.items():
            key_name = f"{prefix}.{key}" if prefix else str(key)
            rows.extend(_flatten_detail_values(child, key_name))
    elif isinstance(value, (list, tuple)):
        if not value:
            return [(prefix or "value", [])]
        for index, child in enumerate(value):
            key_name = f"{prefix}[{index}]" if prefix else f"[{index}]"
            rows.extend(_flatten_detail_values(child, key_name))
    else:
        rows.append((prefix or "value", value))
    return rows


def _finite_or_none(value: Any) -> float | None:
    """Convert a metric to a finite float, or SQL NULL for NaN/infinity."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if np.isfinite(number) else None


def _record_training_run(bundle: dict[str, Any]) -> None:
    """Persist training metadata in the normalized 3NF model-run tables.

    The 3NF schema deliberately has no best_features_json, best_params_json,
    or details_json columns. Those values are written to child tables instead:
    model_run_features, model_run_parameters, and model_run_details.
    """
    try:
        init_tables()
        why = build_win_explanation(bundle)
        tm = bundle["test_metrics"]
        split = bundle["split_summary"]
        run_id = str(bundle["run_id"])

        cv_clean = bundle["cv_results"].drop(columns=["fold_maes"], errors="ignore")
        details = {
            "feature_set_description": FEATURE_SET_DESCRIPTIONS.get(
                bundle["best_experiment"], ""
            ),
            "split_summary": split,
            "win_explanation": why,
            "cv_results": cv_clean.to_dict(orient="records"),
            "fold_windows": bundle["fold_windows"].to_dict(orient="records"),
            "permutation_importance": bundle["importance_df"].to_dict(orient="records"),
            "fold_maes_by_model": bundle["cv_results"][
                ["experiment", "model", "fold_maes"]
            ].to_dict(orient="records"),
            "tuning_results": bundle.get("tuning_df", pd.DataFrame()).to_dict(
                orient="records"
            ),
        }

        params_clean = {
            str(key).replace("model__", "", 1): value
            for key, value in bundle.get("best_params", {}).items()
        }

        trained_at = bundle["trained_at"]
        if isinstance(trained_at, pd.Timestamp):
            trained_at = trained_at.to_pydatetime()

        parent_values = {
            "run_id": run_id,
            "trained_at": trained_at,
            "training_sql": bundle["training_sql"],
            "training_rows": int(split["total_rows"]),
            "dev_rows": int(split["dev_rows"]),
            "test_rows": int(split["test_rows"]),
            "n_weeks": int(split["total_weeks"]),
            "date_min": split["date_min"],
            "date_max": split["date_max"],
            "best_experiment": bundle["best_experiment"],
            "best_model_name": bundle["best_model_name"],
            "baseline_cv_mae": _finite_or_none(why["baseline_mae"]),
            "best_cv_mae": _finite_or_none(why["pre_tune_cv_mae"]),
            "tuned_cv_mae": _finite_or_none(why["tuned_cv_mae"]),
            "runner_up_model": why["runner_up_model"],
            "runner_up_cv_mae": _finite_or_none(why["runner_up_mae"]),
            "test_mae_log": _finite_or_none(tm.get("mae_log")),
            "test_rmse_log": _finite_or_none(tm.get("rmse_log")),
            "test_r2_log": _finite_or_none(tm.get("r2_log")),
            "test_mae_pe": _finite_or_none(tm.get("mae_pe")),
            "test_rmse_pe": _finite_or_none(tm.get("rmse_pe")),
            "cv_time_s": _finite_or_none(bundle.get("cv_time_s")),
            "tune_time_s": _finite_or_none(bundle.get("tune_time_s")),
            "total_time_s": _finite_or_none(bundle.get("total_time_s")),
        }

        with engine.begin() as conn:
            # Insert/update the run-level record using only columns that exist
            # in the normalized model_training_runs table.
            conn.execute(
                text("""
                    INSERT INTO model_training_runs (
                        run_id, trained_at, training_sql, training_rows,
                        dev_rows, test_rows, n_weeks, date_min, date_max,
                        best_experiment, best_model_name, baseline_cv_mae,
                        best_cv_mae, tuned_cv_mae, runner_up_model,
                        runner_up_cv_mae, test_mae_log, test_rmse_log,
                        test_r2_log, test_mae_pe, test_rmse_pe,
                        cv_time_s, tune_time_s, total_time_s
                    ) VALUES (
                        :run_id, :trained_at, :training_sql, :training_rows,
                        :dev_rows, :test_rows, :n_weeks, :date_min, :date_max,
                        :best_experiment, :best_model_name, :baseline_cv_mae,
                        :best_cv_mae, :tuned_cv_mae, :runner_up_model,
                        :runner_up_cv_mae, :test_mae_log, :test_rmse_log,
                        :test_r2_log, :test_mae_pe, :test_rmse_pe,
                        :cv_time_s, :tune_time_s, :total_time_s
                    )
                    ON CONFLICT (run_id) DO UPDATE SET
                        trained_at = excluded.trained_at,
                        training_sql = excluded.training_sql,
                        training_rows = excluded.training_rows,
                        dev_rows = excluded.dev_rows,
                        test_rows = excluded.test_rows,
                        n_weeks = excluded.n_weeks,
                        date_min = excluded.date_min,
                        date_max = excluded.date_max,
                        best_experiment = excluded.best_experiment,
                        best_model_name = excluded.best_model_name,
                        baseline_cv_mae = excluded.baseline_cv_mae,
                        best_cv_mae = excluded.best_cv_mae,
                        tuned_cv_mae = excluded.tuned_cv_mae,
                        runner_up_model = excluded.runner_up_model,
                        runner_up_cv_mae = excluded.runner_up_cv_mae,
                        test_mae_log = excluded.test_mae_log,
                        test_rmse_log = excluded.test_rmse_log,
                        test_r2_log = excluded.test_r2_log,
                        test_mae_pe = excluded.test_mae_pe,
                        test_rmse_pe = excluded.test_rmse_pe,
                        cv_time_s = excluded.cv_time_s,
                        tune_time_s = excluded.tune_time_s,
                        total_time_s = excluded.total_time_s
                """),
                parent_values,
            )

            # Replace any previous child records if this run_id is being saved again.
            for table_name in (
                "model_run_features",
                "model_run_parameters",
                "model_run_details",
            ):
                conn.execute(
                    text(f"DELETE FROM {table_name} WHERE run_id = :run_id"),
                    {"run_id": run_id},
                )

            # Store selected features as ordered child records.
            for index, feature_name in enumerate(bundle["best_features"]):
                conn.execute(
                    text("""
                        INSERT INTO model_run_features
                            (run_id, feature_name, feature_order)
                        VALUES (:run_id, :feature_name, :feature_order)
                    """),
                    {
                        "run_id": run_id,
                        "feature_name": str(feature_name),
                        "feature_order": index,
                    },
                )

            # Store hyperparameters in key/value rows with their original types.
            for parameter_name, parameter_value in params_clean.items():
                stored_value, value_type = _value_for_child_table(parameter_value)
                conn.execute(
                    text("""
                        INSERT INTO model_run_parameters
                            (run_id, parameter_name, parameter_value, value_type)
                        VALUES (:run_id, :parameter_name, :parameter_value, :value_type)
                    """),
                    {
                        "run_id": run_id,
                        "parameter_name": parameter_name[:100],
                        "parameter_value": stored_value,
                        "value_type": value_type,
                    },
                )

            # Store diagnostics and experiment results as normalized detail rows.
            used_keys: set[str] = set()
            for detail_key, detail_value in _flatten_detail_values(details):
                base_key = str(detail_key)[:150]
                key = base_key
                suffix = 1
                while key in used_keys:
                    marker = f"_{suffix}"
                    key = f"{base_key[:150 - len(marker)]}{marker}"
                    suffix += 1
                used_keys.add(key)
                stored_value, value_type = _value_for_child_table(detail_value)
                conn.execute(
                    text("""
                        INSERT INTO model_run_details
                            (run_id, detail_key, detail_value, value_type)
                        VALUES (:run_id, :detail_key, :detail_value, :value_type)
                    """),
                    {
                        "run_id": run_id,
                        "detail_key": key,
                        "detail_value": stored_value,
                        "value_type": value_type,
                    },
                )

    except Exception as exc:
        logger.exception("Could not persist model training run %s: %s", bundle.get("run_id"), exc)


def load_training_runs() -> pd.DataFrame:
    """Return historical training runs ordered newest first."""
    try:
        df = pd.read_sql(
            "SELECT * FROM model_training_runs ORDER BY trained_at DESC",
            engine,
        )
        if not df.empty and "trained_at" in df.columns:
            df["trained_at"] = pd.to_datetime(df["trained_at"])
        return df
    except Exception:
        return pd.DataFrame()


def _bundle_path() -> Path:
    return Path(MODEL_CACHE_DIR) / "valuation_bundle.joblib"


def train_and_evaluate(
    force_retrain: bool = False,
    training_sql: str | None = None,
) -> dict[str, Any]:
    """Pull training panel via SQL, run CV selection + GridSearchCV + test evaluation."""
    sql = training_sql or DEFAULT_TRAINING_SQL
    model_df = load_sql_dataset(sql)
    # Include a content fingerprint: row count and latest date alone can miss
    # corrections to historical observations with unchanged dataset dimensions.
    row_hashes = pd.util.hash_pandas_object(model_df, index=True).values
    data_fingerprint = hashlib.sha256(row_hashes.tobytes()).hexdigest()
    signature = (
        sql,
        len(model_df),
        str(model_df["week_ending"].min()),
        str(model_df["week_ending"].max()),
        data_fingerprint,
    )

    bundle_file = _bundle_path()
    if not force_retrain and bundle_file.exists():
        try:
            cached = joblib.load(bundle_file)
            if cached.get("data_signature") == signature and "fold_windows" in cached:
                return cached
        except Exception as exc:
            logger.warning("Failed to load cached valuation bundle (%s); retraining.", exc)

    t_total_start = time.perf_counter()
    development_df, test_df = split_train_test(model_df)
    folds = make_date_folds(development_df)
    fold_windows = describe_folds(development_df, folds)

    t_cv_start = time.perf_counter()
    all_results: list[pd.DataFrame] = []
    for experiment_name, features in FEATURE_SETS.items():
        missing_cols = [col for col in features if col not in model_df.columns]
        if missing_cols:
            logger.warning("Skipping %s; missing columns %s", experiment_name, missing_cols)
            continue
        res = compare_models(development_df, features, folds)
        res["experiment"] = experiment_name
        all_results.append(res)
    cv_time_s = time.perf_counter() - t_cv_start

    if not all_results:
        raise RuntimeError("No valid feature experiments could be evaluated.")

    cv_results = (
        pd.concat(all_results, ignore_index=True)
        .sort_values("mean_cv_mae")
        .reset_index(drop=True)
    )

    best_row = cv_results.iloc[0]
    best_experiment = str(best_row["experiment"])
    best_model_name = str(best_row["model"])
    best_features = list(FEATURE_SETS[best_experiment])

    best_pipeline, best_params, best_cv_mae, tuning_df, tune_time_s = _tune_best_model_detailed(
        best_model_name,
        best_features,
        development_df,
        folds,
    )
    test_metrics, test_comparison_df = evaluate_model(best_pipeline, test_df, best_features)
    importance_df = compute_permutation_importance(best_pipeline, test_df, best_features)
    bg_sample = development_df[best_features].tail(min(200, len(development_df))).copy()
    total_time_s = time.perf_counter() - t_total_start

    split_summary = {
        "total_rows": int(len(model_df)),
        "total_weeks": int(model_df["week_ending"].nunique()),
        "n_tickers": int(model_df["ticker"].nunique()),
        "date_min": str(pd.Timestamp(model_df["week_ending"].min()).date()),
        "date_max": str(pd.Timestamp(model_df["week_ending"].max()).date()),
        "dev_rows": int(len(development_df)),
        "dev_weeks": int(development_df["week_ending"].nunique()),
        "test_rows": int(len(test_df)),
        "test_weeks": int(test_df["week_ending"].nunique()),
        "test_start_date": str(pd.Timestamp(test_df["week_ending"].min()).date()),
        "pe_median": float(model_df["pe_ratio"].median()),
        "pe_p95": float(model_df["pe_ratio"].quantile(0.95)),
        "pe_max": float(model_df["pe_ratio"].max()),
    }

    bundle: dict[str, Any] = {
        "run_id": uuid.uuid4().hex[:10],
        "trained_at": datetime.now(timezone.utc).replace(tzinfo=None),
        "pipeline": best_pipeline,
        "best_experiment": best_experiment,
        "best_model_name": best_model_name,
        "best_features": best_features,
        "best_params": best_params,
        "best_cv_mae": best_cv_mae,
        "cv_results": cv_results,
        "tuning_df": tuning_df,
        "fold_windows": fold_windows,
        "split_summary": split_summary,
        "test_metrics": test_metrics,
        "test_comparison_df": test_comparison_df,
        "importance_df": importance_df,
        "background_df": bg_sample,
        "cv_time_s": float(cv_time_s),
        "tune_time_s": float(tune_time_s),
        "total_time_s": float(total_time_s),
        "data_signature": signature,
        "training_sql": sql,
    }

    bundle_file.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, bundle_file)
    _record_training_run(bundle)
    logger.info(
        "Trained valuation model from SQL: %s (%s), CV MAE=%.4f, Test Log MAE=%.4f (%.2fs)",
        best_model_name,
        best_experiment,
        best_cv_mae,
        test_metrics["mae_log"],
        total_time_s,
    )
    return bundle


def train_and_score(
    force_retrain: bool = False,
    training_sql: str | None = None,
    scoring_sql: str | None = None,
) -> tuple[pd.DataFrame, Pipeline]:
    """Train/load model from SQL training view and score latest SQL universe."""
    bundle = train_and_evaluate(force_retrain=force_retrain, training_sql=training_sql)
    pipeline: Pipeline = bundle["pipeline"]
    best_features: list[str] = bundle["best_features"]

    latest = load_sql_dataset(scoring_sql or DEFAULT_SCORING_SQL)

    predicted_log_pe = pipeline.predict(latest[best_features])
    latest["fair_pe"] = np.exp(predicted_log_pe)

    # The scoring view intentionally retains stocks with zero/negative/missing
    # EPS. They can receive a fair_pe estimate, but upside is undefined when
    # there is no valid positive market P/E to compare against.
    market_pe = pd.to_numeric(latest["pe_ratio"], errors="coerce")
    valid_market_pe = market_pe.notna() & np.isfinite(market_pe) & (market_pe > 0)
    latest["upside"] = np.nan
    latest.loc[valid_market_pe, "upside"] = (
        latest.loc[valid_market_pe, "fair_pe"] / market_pe.loc[valid_market_pe] - 1.0
    )

    scored = latest.sort_values(
        "upside", ascending=False, na_position="last"
    ).reset_index(drop=True)
    return scored, pipeline


def _raw_feature_name(transformed_name: str, raw_features: list[str]) -> str:
    """Map ColumnTransformer output names back to original feature names."""
    if "__" in transformed_name:
        _, bare = transformed_name.split("__", 1)
    else:
        bare = transformed_name

    if bare in raw_features:
        return bare
    if bare.startswith("sector_") and "sector" in raw_features:
        return "sector"
    return bare


def shap_explanation(
    model: Pipeline,
    scored: pd.DataFrame,
    ticker: str,
) -> pd.DataFrame:
    """Explain one stock's log-P/E fair-value estimate, feature by feature."""
    import shap

    if not isinstance(model, Pipeline) or "preprocessor" not in model.named_steps:
        explainer = shap.TreeExplainer(model)
        row = scored.loc[scored["ticker"] == ticker, FEATURES]
        values = explainer.shap_values(row)[0]
        return (
            pd.DataFrame({"feature": FEATURES, "shap_value": values})
            .assign(abs_impact=lambda d: d["shap_value"].abs())
            .sort_values("abs_impact", ascending=False)
            .drop(columns="abs_impact")
            .reset_index(drop=True)
        )

    preprocessor: ColumnTransformer = model.named_steps["preprocessor"]
    estimator = model.named_steps["model"]
    raw_features = list(preprocessor.feature_names_in_)

    row = scored.loc[scored["ticker"] == ticker, raw_features]
    if row.empty:
        raise ValueError(f"Ticker {ticker!r} not found in scored DataFrame.")

    X_trans = preprocessor.transform(row)
    trans_names = list(preprocessor.get_feature_names_out())

    if isinstance(estimator, (RandomForestRegressor, GradientBoostingRegressor)):
        explainer = shap.TreeExplainer(estimator)
        raw_shap = np.asarray(explainer.shap_values(X_trans))[0]
    elif isinstance(estimator, Ridge):
        bundle_file = _bundle_path()
        if bundle_file.exists():
            bg = joblib.load(bundle_file).get("background_df", scored[raw_features])
        else:
            bg = scored[raw_features]
        explainer = shap.LinearExplainer(estimator, preprocessor.transform(bg))
        raw_shap = np.asarray(explainer.shap_values(X_trans))[0]
    else:
        raw_shap = np.zeros(len(trans_names), dtype=float)

    grouped: dict[str, float] = {}
    for tname, val in zip(trans_names, raw_shap):
        fname = _raw_feature_name(tname, raw_features)
        grouped[fname] = grouped.get(fname, 0.0) + float(val)

    return (
        pd.DataFrame([{"feature": k, "shap_value": v} for k, v in grouped.items()])
        .assign(abs_impact=lambda d: d["shap_value"].abs())
        .sort_values("abs_impact", ascending=False)
        .drop(columns="abs_impact")
        .reset_index(drop=True)
    )
