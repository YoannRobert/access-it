"""Tracking of the evaluations of the forecasts with MLflow.

An evaluation run records a variant of the forecasts (a model and its
settings) evaluated on a period, to compare the variants with each other.
Rules:

- the races evaluated are selected by select_evaluated_forecasts of the
  evaluation module (more than TOP_N ranked riders, held from start_date to
  end_date, in the given months if any); a period without race is an error;
- the metrics are the means of the LIST_METRICS of the target_metrics module
  over the races where they are defined (NaN if none is), the log-loss and
  the Brier score of each target (log_loss_<target>, brier_<target>) when the
  forecasts have the PROBABILITY_COLUMNS, the number of races evaluated
  (nb_races) and the number of rows (nb_rows); the forecasts have all the
  PROBABILITY_COLUMNS or none of them (the baseline only gives ranks);
- extra metrics may be added, under names that are not computed; extra
  tags, under names other than GIT_TAGS; extra tables, logged as CSV files
  under names other than LIST_METRICS_FILE and CALIBRATION_FILE;
- the parameters are those given, plus the period (PERIOD_PARAMS):
  start_date and end_date as YYYY-MM-DD, months as the months joined by
  commas, or "all" without months; the given parameters cannot use these
  names;
- the run is tagged with the commit of the Git repository of the working
  directory (git_commit) and whether this repository has modified or
  untracked files (git_dirty, "true" or "false"); the tags are read before
  the run is opened, so that an error leaves no run;
- the artifacts are the list metrics of each race (LIST_METRICS_FILE) and,
  with probabilities, the calibration of each target (CALIBRATION_FILE);
- the tracking server, the token and the telemetry setting are read by
  MLflow from the environment (MLFLOW_TRACKING_URI, MLFLOW_TRACKING_TOKEN,
  MLFLOW_DISABLE_TELEMETRY), after loading the .env file.
"""

import subprocess
from collections.abc import Mapping, Sequence

import mlflow
import pandas as pd
from dotenv import load_dotenv

from access_it.analytics.ranking_tools import to_day
from access_it.model.evaluation import select_evaluated_forecasts
from access_it.model.forecasts import PROBABILITY_COLUMNS
from access_it.model.metrics import summarize_metrics
from access_it.model.target_metrics import (
    LIST_METRICS, compute_calibration, compute_list_metrics, compute_probability_metrics
)

PERIOD_PARAMS = ["start_date", "end_date", "months"]
LIST_METRICS_FILE = "list_metrics.csv"
CALIBRATION_FILE = "calibration.csv"
GIT_TAGS = ["git_commit", "git_dirty"]


def _has_probabilities(forecasts: pd.DataFrame) -> bool:
    """Whether the forecasts have the PROBABILITY_COLUMNS, all of them or none.

    Raises:
        ValueError: If only some of the PROBABILITY_COLUMNS are present.
    """
    missing = [column for column in PROBABILITY_COLUMNS if column not in forecasts.columns]
    if missing and len(missing) < len(PROBABILITY_COLUMNS):
        raise ValueError(f"Missing probability columns: {missing}")
    return not missing


def read_git_tags() -> dict[str, str]:
    """Commit of the Git repository of the working directory and whether it has changes.

    Returns:
        The GIT_TAGS: git_commit, the commit of HEAD, and git_dirty, "true"
        if the repository has modified or untracked files, else "false".

    Raises:
        ValueError: If the working directory is not in a Git repository.
    """
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
        changes = subprocess.run(
            ["git", "status", "--porcelain"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except subprocess.CalledProcessError as error:
        raise ValueError("The working directory is not in a Git repository") from error
    return {"git_commit": commit, "git_dirty": "true" if changes else "false"}


def summarize_target_metrics(forecasts: pd.DataFrame) -> dict[str, float]:
    """Means of the metrics of the targets over the races of the forecasts.

    See the module docstring for the rules.

    Args:
        forecasts: Rows of the races evaluated: one row per race and ranked
            rider, with race_id, race_date, finish_rank, the RANK_COLUMNS and,
            optionally, the PROBABILITY_COLUMNS.

    Returns:
        The LIST_METRICS, then log_loss_<target> and brier_<target> for each
        target when there are probabilities, then nb_races and nb_rows, as
        floats (NaN where a mean is not defined).

    Raises:
        ValueError: If only some of the PROBABILITY_COLUMNS are present.
    """
    with_probabilities = _has_probabilities(forecasts)
    list_metrics = compute_list_metrics(forecasts)
    summary = summarize_metrics(list_metrics, LIST_METRICS)
    metrics = {row.metric: float(row.mean) for row in summary.itertuples()}
    if with_probabilities:
        for row in compute_probability_metrics(forecasts).itertuples():
            metrics[f"log_loss_{row.target}"] = float(row.log_loss)
            metrics[f"brier_{row.target}"] = float(row.brier)
    metrics["nb_races"] = float(len(list_metrics))
    metrics["nb_rows"] = float(len(forecasts))
    return metrics


def log_evaluation_run(
        forecasts: pd.DataFrame,
        experiment_name: str,
        run_name: str,
        params: Mapping[str, object],
        start_date: str | pd.Timestamp,
        end_date: str | pd.Timestamp,
        months: Sequence[int] | None = None,
        extra_metrics: Mapping[str, float] | None = None,
        extra_tags: Mapping[str, str] | None = None,
        extra_artifacts: Mapping[str, pd.DataFrame] | None = None
    ) -> str:
    """Evaluate the forecasts on a period and log the evaluation as an MLflow run.

    See the module docstring for the rules.

    Args:
        forecasts: One row per race and ranked rider, with race_id,
            race_date, finish_rank, the RANK_COLUMNS and, optionally, the
            PROBABILITY_COLUMNS.
        experiment_name: Name of the MLflow experiment, created if missing.
        run_name: Name of the run (the variant evaluated).
        params: Settings of the variant, logged as parameters.
        start_date: First day of the races evaluated, as "YYYY-MM-DD" or a
            date.
        end_date: Last day of the races evaluated, same format.
        months: Months (1 to 12) of the races evaluated; None for all of
            them.
        extra_metrics: Metrics computed by the caller, logged with the
            others.
        extra_tags: Tags set by the caller, set with the GIT_TAGS.
        extra_artifacts: Tables of the caller by file name, logged as CSV
            files (without index) with the other artifacts.

    Returns:
        The id of the run.

    Raises:
        ValueError: If a parameter has the name of a PERIOD_PARAMS, then if
            the period is invalid (see select_evaluated_forecasts), then if
            no race is evaluated, then if only some of the
            PROBABILITY_COLUMNS are present, then if an extra metric has the
            name of a computed one, then if an extra tag has the name of one
            of the GIT_TAGS, then if an extra artifact has the name of
            LIST_METRICS_FILE or CALIBRATION_FILE, then if the working
            directory is not in a Git repository.
    """
    reserved = sorted(set(params) & set(PERIOD_PARAMS))
    if reserved:
        raise ValueError(f"Reserved parameters: {reserved}")
    evaluated = select_evaluated_forecasts(forecasts, start_date, end_date, months)
    if evaluated.empty:
        raise ValueError(f"No race evaluated from {start_date} to {end_date}")
    metrics = summarize_target_metrics(evaluated)
    extra_metrics = dict(extra_metrics or {})
    duplicated = sorted(set(extra_metrics) & set(metrics))
    if duplicated:
        raise ValueError(f"Extra metrics already computed: {duplicated}")
    extra_tags = dict(extra_tags or {})
    duplicated = sorted(set(extra_tags) & set(GIT_TAGS))
    if duplicated:
        raise ValueError(f"Extra tags already set: {duplicated}")
    extra_artifacts = dict(extra_artifacts or {})
    duplicated = sorted(set(extra_artifacts) & {LIST_METRICS_FILE, CALIBRATION_FILE})
    if duplicated:
        raise ValueError(f"Extra artifacts already logged: {duplicated}")
    tags = read_git_tags()
    period = {
        "start_date": to_day(start_date, "start date").strftime("%Y-%m-%d"),
        "end_date": to_day(end_date, "end date").strftime("%Y-%m-%d"),
        "months": "all" if months is None else ",".join(str(month) for month in months),
    }
    load_dotenv()
    mlflow.set_experiment(experiment_name)
    with mlflow.start_run(run_name=run_name) as run:
        mlflow.set_tags({**tags, **extra_tags})
        mlflow.log_params({**params, **period})
        mlflow.log_metrics({**metrics, **extra_metrics})
        mlflow.log_text(compute_list_metrics(evaluated).to_csv(index=False), LIST_METRICS_FILE)
        if _has_probabilities(evaluated):
            mlflow.log_text(
                compute_calibration(evaluated).to_csv(index=False), CALIBRATION_FILE
            )
        for file_name, table in extra_artifacts.items():
            mlflow.log_text(table.to_csv(index=False), file_name)
    return run.info.run_id
