"""Track the forecasts of the workflow and their evaluation in real conditions with MLflow.

The MLflow Space is woken up first if MLFLOW_SPACE_ID is set. The pairs of
the S3 bucket are downloaded, each pair without run gets one, then each season
whose races evaluated changed gets a run (see the forecast_tracking module).
A summary is printed.

Usage, from the repository root, after a transform:
    python scripts/track_forecasts.py
"""

import os

import pandas as pd

from access_it.common.log import setup_logging
from access_it.config import get_settings
from access_it.etl.extract.cache import RACES_PARQUET_FILE, RANKINGS_PARQUET_FILE, UPCOMING_DIR
from access_it.export.upcoming import download_upcoming_entries_and_forecasts
from access_it.model.forecast_tracking import (
    log_forecast_runs, log_season_evaluations, wake_space
)


def track_forecasts() -> None:
    """Wake the MLflow Space if needed, then log the runs of the pairs and of the seasons."""
    bucket = get_settings().s3_bucket
    space_id = os.getenv("MLFLOW_SPACE_ID")
    if space_id:
        wake_space(space_id, token=os.getenv("MLFLOW_TRACKING_TOKEN"))
    runs = download_upcoming_entries_and_forecasts(bucket, UPCOMING_DIR)
    print(f"Pairs on the S3 bucket: {len(runs)}")
    logged = log_forecast_runs(runs)
    print(f"Pairs tracked: {len(logged)}")
    if not runs:
        return
    forecasts = pd.concat(
        [pd.read_parquet(run.forecasts_path).assign(run_time=run.timestamp) for run in runs],
        ignore_index=True,
    )
    races = pd.read_parquet(RACES_PARQUET_FILE)
    rankings = pd.read_parquet(RANKINGS_PARQUET_FILE)
    for season, run_id in log_season_evaluations(forecasts, races, rankings).items():
        print(f"Season {season}: " + (f"run {run_id}" if run_id else "no new run"))


if __name__ == "__main__":
    setup_logging()
    track_forecasts()
