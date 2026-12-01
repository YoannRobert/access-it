"""Tracking of the forecasts of the workflow and of their evaluation in real conditions with MLflow.

The pairs of files (entries, forecasts) uploaded by the workflow to the S3
bucket are tracked in two experiments. Rules:

- the MLflow server, a Hugging Face Space, may be stopped after a long
  inactivity: before any call, its stage is read; a running Space is used as
  is, a starting one (STARTING_STAGES) is waited for, any other stage (paused,
  asleep, in error, unknown) leads to a restart, then a wait; the wait lasts
  at most WAKE_TIMEOUT seconds, the stage being read every
  WAKE_POLL_INTERVAL seconds;
- each pair gets one run in FORECASTS_EXPERIMENT, named after its timestamp
  and tagged with it (PAIR_TAG): the pairs without run are found by a single
  search and tracked from the oldest to the most recent, so that a pair
  missed by a failed run is tracked by the next one; a pair without its file
  of entries is not tracked, with a warning;
- a run of a pair holds the tags of the Git repository and the time it was
  logged, the settings of the forecast (FORECAST_PARAMS: defaults of
  forecast_upcoming_entries and the recalibration prior), the first and last
  race dates, the numbers of races and riders entered, with and without
  forecast, and both files as artifacts;
- each season (calendar year of the races) of the published forecasts gets
  a run in EVALUATION_EXPERIMENT when the races evaluated change: the races
  are evaluated in real conditions (see the real_conditions module); a season
  without race evaluated gets no run; the fingerprint of a season is the
  SHA-256 of the sorted lines (race_id, timestamp of the published pair,
  ffc_race_id) of its races evaluated, and a run is logged only if it differs
  from the fingerprint of the last run of the season (SEASON_TAG,
  FINGERPRINT_TAG);
- a run of a season is logged by log_evaluation_run on the whole year, with
  the settings of the forecast, the populations and the list metrics of the
  approximate baseline (prefix "baseline_") as extra metrics, and the table
  of its published races (PUBLISHED_RACES_FILE) as extra artifact: one row
  per race, with its status, evaluated, under_threshold (simple race with
  TOP_N riders entered and ranked or fewer), double (several ranked races) or
  unmatched;
- the tracking server, the token and the telemetry setting are read by
  MLflow from the environment, after loading the .env file.

The computation is free of any Streamlit dependency.
"""

import hashlib
import inspect
import logging
import time
from collections.abc import Sequence
from datetime import datetime, timezone

import mlflow
import pandas as pd
from dotenv import load_dotenv
from huggingface_hub import HfApi

from access_it.analytics.ranking_tools import to_datetime
from access_it.export.s3 import TIMESTAMP_FORMAT
from access_it.export.upcoming import UpcomingFiles
from access_it.model.forecasts import RECALIBRATION_PRIOR
from access_it.model.metrics import summarize_metrics
from access_it.model.real_conditions import (
    RealConditions, add_approx_baseline_ranks, build_real_conditions, compute_populations,
    select_published_forecasts
)
from access_it.model.target_metrics import LIST_METRICS, compute_list_metrics
from access_it.model.tracking import log_evaluation_run, read_git_tags
from access_it.model.upcoming import forecast_upcoming_entries

FORECASTS_EXPERIMENT = "upcoming-forecasts"
EVALUATION_EXPERIMENT = "real-conditions"
PAIR_TAG = "pair_timestamp"
SEASON_TAG = "season"
FINGERPRINT_TAG = "fingerprint"
PUBLISHED_RACES_FILE = "published_races.csv"
WAKE_TIMEOUT = 600
WAKE_POLL_INTERVAL = 15
STARTING_STAGES = {"BUILDING", "APP_STARTING", "RUNNING_BUILDING", "RUNNING_APP_STARTING"}
FORECAST_PARAMS = {
    **{
        name: inspect.signature(forecast_upcoming_entries).parameters[name].default
        for name in ("window_months", "few_races_correction")
    },
    "recalibration_prior": RECALIBRATION_PRIOR,
}

logger = logging.getLogger(__name__)


def _read_stage(api: HfApi, space_id: str) -> str:
    """Stage of a Space, as its name."""
    stage = api.get_space_runtime(space_id).stage
    return str(getattr(stage, "value", stage))


def wake_space(
        space_id: str,
        token: str | None = None,
        api: HfApi | None = None,
        timeout: float = WAKE_TIMEOUT,
        poll_interval: float = WAKE_POLL_INTERVAL
    ) -> None:
    """Make sure that a Space is running, restarting it if needed (see the module docstring).

    Args:
        space_id: ID of the Space, as "owner/name".
        token: Hugging Face token, with write access to the Space for a
            restart (None: the token of the environment).
        api: Client of the Hugging Face Hub (created from the token if None).
        timeout: Longest wait for the Space to run, in seconds.
        poll_interval: Time between two readings of the stage, in seconds.

    Raises:
        RuntimeError: If the Space is not running at the end of the wait.
    """
    api = api or HfApi(token=token)
    stage = _read_stage(api, space_id)
    logger.info("Space %s: %s", space_id, stage)
    if stage == "RUNNING":
        return
    if stage not in STARTING_STAGES:
        logger.info("Restarting the Space %s", space_id)
        api.restart_space(space_id)
    deadline = time.monotonic() + timeout
    while True:
        stage = _read_stage(api, space_id)
        if stage == "RUNNING":
            logger.info("Space %s running", space_id)
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Space {space_id} not running after {timeout} s: {stage}")
        time.sleep(poll_interval)


def _format_timestamp(timestamp: datetime | pd.Timestamp) -> str:
    """Timestamp of a pair, in the format of the keys of the bucket."""
    return timestamp.astimezone(timezone.utc).strftime(TIMESTAMP_FORMAT)


def log_forecast_runs(runs: Sequence[UpcomingFiles]) -> list[datetime]:
    """Log a run for each pair without one (see the module docstring for the rules).

    Args:
        runs: Local files of the pairs, as returned by
            download_upcoming_entries_and_forecasts.

    Returns:
        The timestamps of the pairs tracked, from the oldest to the most
        recent.

    Raises:
        ValueError: If the working directory is not in a Git repository.
    """
    load_dotenv()
    experiment = mlflow.set_experiment(FORECASTS_EXPERIMENT)
    tracked = {
        run.data.tags.get(PAIR_TAG)
        for run in mlflow.search_runs(
            experiment_ids=[experiment.experiment_id], output_format="list"
        )
    }
    missing = sorted(
        (run for run in runs if _format_timestamp(run.timestamp) not in tracked),
        key=lambda run: run.timestamp,
    )
    if not missing:
        return []
    git_tags = read_git_tags()
    logged = []
    for run in missing:
        pair = _format_timestamp(run.timestamp)
        if run.entries_path is None:
            logger.warning("No entries for the pair %s: not tracked", pair)
            continue
        entries = pd.read_parquet(run.entries_path)
        forecasts = pd.read_parquet(run.forecasts_path)
        race_dates = to_datetime(entries["race_date"])
        with mlflow.start_run(run_name=f"pair-{pair}"):
            mlflow.set_tags({
                PAIR_TAG: pair, **git_tags,
                "logged_at": _format_timestamp(datetime.now(timezone.utc)),
            })
            mlflow.log_params({
                **FORECAST_PARAMS,
                "first_race_date": race_dates.min().strftime("%Y-%m-%d"),
                "last_race_date": race_dates.max().strftime("%Y-%m-%d"),
            })
            mlflow.log_metrics({
                "nb_races": float(entries["race_id"].nunique()),
                "nb_entries": float(len(entries)),
                "nb_forecast_races": float(forecasts["race_id"].nunique()),
                "nb_forecast_entries": float(len(forecasts)),
            })
            mlflow.log_artifact(str(run.entries_path))
            mlflow.log_artifact(str(run.forecasts_path))
        logged.append(run.timestamp)
    return logged


def _fingerprint(evaluated: pd.DataFrame) -> str:
    """SHA-256 of the sorted lines (race_id, pair timestamp, ffc_race_id) of the races evaluated."""
    lines = sorted({
        f"{row.race_id},{_format_timestamp(row.run_time)},{row.ffc_race_id}"
        for row in evaluated[["race_id", "run_time", "ffc_race_id"]].itertuples()
    })
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def _published_races(
        published: pd.DataFrame,
        real_conditions: RealConditions
    ) -> pd.DataFrame:
    """Table of the published races of a season, with their ranked races and status."""
    matches = real_conditions.matches
    ffc_race_ids = (
        matches.dropna(subset=["ffc_race_id"]).groupby("race_id")["ffc_race_id"]
        .agg(lambda ids: ";".join(sorted(ids)))
    )
    nb_ranked_races = matches.groupby("race_id")["ffc_race_id"].count()
    races = published.drop_duplicates("race_id")[["race_id", "race_date", "run_time"]].copy()
    races["race_date"] = to_datetime(races["race_date"]).dt.strftime("%Y-%m-%d")
    races["pair_timestamp"] = races.pop("run_time").map(_format_timestamp)
    races["ffc_race_ids"] = races["race_id"].map(ffc_race_ids).fillna("")
    nb = races["race_id"].map(nb_ranked_races)
    evaluated = races["race_id"].isin(real_conditions.evaluated["race_id"])
    races["status"] = "under_threshold"
    races.loc[evaluated, "status"] = "evaluated"
    races.loc[nb >= 2, "status"] = "double"
    races.loc[nb == 0, "status"] = "unmatched"
    return races.sort_values(["race_date", "race_id"]).reset_index(drop=True)


def log_season_evaluations(
        forecasts: pd.DataFrame,
        races: pd.DataFrame,
        rankings: pd.DataFrame
    ) -> dict[int, str | None]:
    """Log a run for each season whose races evaluated changed (see the module docstring).

    Args:
        forecasts: Forecasts of all the pairs, with their run_time.
        races: Race table.
        rankings: Ranking table.

    Returns:
        For each season of the published forecasts, from the oldest, the id
        of the run logged, or None if no run was logged (no race evaluated,
        or same fingerprint as the last run of the season).

    Raises:
        ValueError: As select_published_forecasts, build_real_conditions and
            log_evaluation_run.
    """
    load_dotenv()
    experiment = mlflow.set_experiment(EVALUATION_EXPERIMENT)
    published = select_published_forecasts(forecasts)
    seasons = to_datetime(published["race_date"]).dt.year
    run_ids = {}
    for season in sorted(seasons.unique()):
        season = int(season)
        season_published = published[seasons == season]
        real_conditions = build_real_conditions(season_published, races, rankings)
        evaluated = real_conditions.evaluated
        if evaluated.empty:
            logger.info("Season %d: no race evaluated", season)
            run_ids[season] = None
            continue
        fingerprint = _fingerprint(evaluated)
        last_runs = mlflow.search_runs(
            experiment_ids=[experiment.experiment_id],
            filter_string=f"tags.{SEASON_TAG} = '{season}'",
            order_by=["attributes.start_time DESC"], max_results=1, output_format="list",
        )
        if last_runs and last_runs[0].data.tags.get(FINGERPRINT_TAG) == fingerprint:
            logger.info("Season %d: races evaluated unchanged", season)
            run_ids[season] = None
            continue
        baseline = summarize_metrics(
            compute_list_metrics(add_approx_baseline_ranks(evaluated)), LIST_METRICS
        )
        run_ids[season] = log_evaluation_run(
            evaluated, EVALUATION_EXPERIMENT, f"season-{season}", FORECAST_PARAMS,
            start_date=f"{season}-01-01", end_date=f"{season}-12-31",
            extra_metrics={
                **compute_populations(real_conditions),
                **{f"baseline_{row.metric}": float(row.mean) for row in baseline.itertuples()},
            },
            extra_tags={SEASON_TAG: str(season), FINGERPRINT_TAG: fingerprint},
            extra_artifacts={
                PUBLISHED_RACES_FILE: _published_races(season_published, real_conditions)
            },
        )
        logger.info("Season %d: run %s logged", season, run_ids[season])
    return run_ids
