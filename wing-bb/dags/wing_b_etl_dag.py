"""
wing_b_etl_dag.py — the Airflow DAG that schedules Wing B's SQL-first ETL.
"""

from datetime import datetime, timedelta

from airflow.decorators import dag, task

default_args = {
    "owner": "wing-b",
    "retries": 3,
    "retry_delay": timedelta(minutes=5),
    "retry_exponential_backoff": True,
}


@dag(
    dag_id="wing_b_sector_etl",
    schedule="0 6 * * 1-5",
    start_date=datetime(2026, 1, 1),
    catchup=False,
    default_args=default_args,
    tags=["wing-b", "etl", "sector-data"],
)
def wing_b_sector_etl():
    """Run the domain-table ETL and verify the SQL training view row counts."""

    @task
    def run_etl_pipeline() -> dict:
        from sqlalchemy import text
        from common.db import engine
        from etl.pipeline import run

        run()
        with engine.connect() as conn:
            price_rows = conn.execute(text("SELECT COUNT(*) FROM sector_prices")).scalar_one()
            training_rows = conn.execute(text("SELECT COUNT(*) FROM v_training_dataset")).scalar_one()
        return {"price_rows": int(price_rows), "training_rows": int(training_rows)}

    @task
    def verify(counts: dict) -> None:
        if counts["price_rows"] < 1000 or counts["training_rows"] < 100:
            raise ValueError(
                f"Unexpectedly low ETL row counts: {counts}. "
                "Upstream data source may be broken."
            )
        print(
            f"[verify] OK — {counts['price_rows']:,} sector_prices rows, "
            f"{counts['training_rows']:,} v_training_dataset rows."
        )

    verify(run_etl_pipeline())


wing_b_sector_etl()
