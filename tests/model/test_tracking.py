"""Unit tests of the tracking of the evaluations with MLflow, against a temporary SQLite store."""

import re

import mlflow
import pandas as pd
import pytest
from mlflow.tracking import MlflowClient

from access_it.model.evaluation import select_evaluated_forecasts
from access_it.model.forecasts import PROBABILITY_COLUMNS, RANK_COLUMNS
from access_it.model.metrics import summarize_metrics
from access_it.model.target_metrics import (
    LIST_METRICS, compute_calibration, compute_list_metrics, compute_probability_metrics
)
from access_it.model.tracking import (
    CALIBRATION_FILE, LIST_METRICS_FILE, log_evaluation_run, summarize_target_metrics
)

EXPERIMENT = "test-experiment"


def race_forecast(
        race_id: str,
        nb_riders: int = 22,
        race_date: str = "2024-05-01",
        first_rank: int = 1,
        with_probabilities: bool = True
    ) -> pd.DataFrame:
    """Forecast of a race, the riders predicted in the order of their finish ranks."""
    positions = range(1, nb_riders + 1)
    forecast = pd.DataFrame({
        "race_id": race_id,
        "race_date": race_date,
        "rider_id": [f"{race_id}-{i:02d}" for i in positions],
        "finish_rank": [first_rank + i - 1 for i in positions],
        **{rank: positions for rank in RANK_COLUMNS},
    })
    if with_probabilities:
        forecast = forecast.assign(**{
            probability: [min(1.0, factor / i) for i in positions]
            for factor, probability in zip([0.5, 1.0, 1.5, 2.0], PROBABILITY_COLUMNS)
        })
    return forecast


@pytest.fixture
def client(tmp_path, monkeypatch) -> MlflowClient:
    """Client of a temporary SQLite store, with an experiment storing its artifacts in tmp_path."""
    monkeypatch.setenv("MLFLOW_TRACKING_URI", f"sqlite:///{tmp_path / 'mlflow.db'}")
    monkeypatch.setenv("MLFLOW_DISABLE_TELEMETRY", "true")
    mlflow.create_experiment(EXPERIMENT, artifact_location=(tmp_path / "artifacts").as_uri())
    return MlflowClient()


def log_run(forecasts: pd.DataFrame, **kwargs) -> str:
    """Log the evaluation of the forecasts of 2024, with default arguments."""
    arguments = {
        "experiment_name": EXPERIMENT,
        "run_name": "variant",
        "params": {"window_months": 12},
        "start_date": "2024-01-01",
        "end_date": "2024-12-31",
    }
    return log_evaluation_run(forecasts, **{**arguments, **kwargs})


def test_summary_of_the_metrics_with_probabilities():
    forecasts = pd.concat([race_forecast("r1"), race_forecast("r2", nb_riders=25)])
    summary = summarize_metrics(compute_list_metrics(forecasts), LIST_METRICS)
    probability_metrics = compute_probability_metrics(forecasts)
    expected = dict(zip(summary["metric"], summary["mean"]))
    for row in probability_metrics.itertuples():
        expected[f"log_loss_{row.target}"] = row.log_loss
        expected[f"brier_{row.target}"] = row.brier
    expected["nb_races"] = 2.0
    expected["nb_rows"] = 47.0
    metrics = summarize_target_metrics(forecasts)
    assert list(metrics) == list(expected)
    assert metrics == pytest.approx(expected)


def test_summary_without_probabilities_has_the_list_metrics_and_the_counts():
    metrics = summarize_target_metrics(race_forecast("r1", with_probabilities=False))
    assert list(metrics) == [*LIST_METRICS, "nb_races", "nb_rows"]


def test_summary_with_some_probability_columns_missing_raises():
    forecasts = race_forecast("r1").drop(columns=PROBABILITY_COLUMNS[0])
    with pytest.raises(ValueError, match="Missing probability columns"):
        summarize_target_metrics(forecasts)


def test_run_logged_with_its_params_metrics_and_tags(client):
    forecasts = pd.concat([race_forecast("r1", first_rank=2), race_forecast("r2", first_rank=2)])
    run_id = log_run(forecasts, extra_metrics={"extra_metric": 1.5})
    run = client.get_run(run_id)
    expected_metrics = {**summarize_target_metrics(forecasts), "extra_metric": 1.5}
    assert client.get_experiment(run.info.experiment_id).name == EXPERIMENT
    assert run.info.run_name == "variant"
    assert run.data.params == {
        "window_months": "12", "start_date": "2024-01-01", "end_date": "2024-12-31",
        "months": "all",
    }
    assert run.data.metrics == pytest.approx(expected_metrics, nan_ok=True)
    assert pd.isna(run.data.metrics["win_recall_at_10"])
    assert re.fullmatch(r"[0-9a-f]{40}", run.data.tags["git_commit"])
    assert run.data.tags["git_dirty"] in {"true", "false"}


@pytest.mark.parametrize("with_probabilities", [True, False])
def test_artifacts_of_the_run(client, tmp_path, with_probabilities):
    forecasts = race_forecast("r1", with_probabilities=with_probabilities)
    run_id = log_run(forecasts)
    artifacts = [artifact.path for artifact in client.list_artifacts(run_id)]
    path = client.download_artifacts(run_id, LIST_METRICS_FILE, str(tmp_path))
    with open(path) as file:
        assert file.read() == compute_list_metrics(forecasts).to_csv(index=False)
    if with_probabilities:
        assert sorted(artifacts) == [CALIBRATION_FILE, LIST_METRICS_FILE]
        path = client.download_artifacts(run_id, CALIBRATION_FILE, str(tmp_path))
        with open(path) as file:
            assert file.read() == compute_calibration(forecasts).to_csv(index=False)
    else:
        assert artifacts == [LIST_METRICS_FILE]


def test_extra_tags_and_artifacts_of_the_run(client, tmp_path):
    table = pd.DataFrame({"race_id": ["r1", "r2"], "value": [1.5, None]})
    run_id = log_run(
        race_forecast("r1"), extra_tags={"fingerprint": "abc"},
        extra_artifacts={"races.csv": table},
    )
    run = client.get_run(run_id)
    assert run.data.tags["fingerprint"] == "abc"
    assert re.fullmatch(r"[0-9a-f]{40}", run.data.tags["git_commit"])
    artifacts = [artifact.path for artifact in client.list_artifacts(run_id)]
    assert sorted(artifacts) == [CALIBRATION_FILE, LIST_METRICS_FILE, "races.csv"]
    path = client.download_artifacts(run_id, "races.csv", str(tmp_path))
    with open(path) as file:
        assert file.read() == table.to_csv(index=False)


def test_only_the_races_evaluated_are_counted(client):
    forecasts = pd.concat([
        race_forecast("r1"),
        race_forecast("r2", nb_riders=20),
        race_forecast("r3", race_date="2023-05-01"),
    ])
    run_id = log_run(forecasts, months=[5])
    run = client.get_run(run_id)
    evaluated = select_evaluated_forecasts(forecasts, "2024-01-01", "2024-12-31", [5])
    assert run.data.metrics["nb_races"] == 1
    assert run.data.metrics["nb_rows"] == len(evaluated) == 22
    assert run.data.params["months"] == "5"


@pytest.mark.parametrize("kwargs, outside_git, message", [
    ({"params": {"months": 4}}, False, "Reserved parameters"),
    ({"start_date": "2030-01-01", "end_date": "2030-12-31"}, False, "No race evaluated"),
    ({"extra_metrics": {"nb_races": 1.0}}, False, "Extra metrics already computed"),
    ({"extra_tags": {"git_commit": "abc"}}, False, "Extra tags already set"),
    ({"extra_artifacts": {LIST_METRICS_FILE: pd.DataFrame()}}, False,
     "Extra artifacts already logged"),
    ({"extra_artifacts": {CALIBRATION_FILE: pd.DataFrame()}}, False,
     "Extra artifacts already logged"),
    ({}, True, "not in a Git repository"),
])
def test_errors_raise_without_run(client, tmp_path, monkeypatch, kwargs, outside_git, message):
    if outside_git:
        monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match=message):
        log_run(race_forecast("r1"), **kwargs)
    experiment = client.get_experiment_by_name(EXPERIMENT)
    assert client.search_runs([experiment.experiment_id]) == []
