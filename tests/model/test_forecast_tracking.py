"""Unit tests of the tracking of the forecasts of the workflow, against a temporary SQLite store."""

import logging
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import mlflow
import pandas as pd
import pytest
from mlflow.tracking import MlflowClient

from access_it.export.upcoming import UpcomingFiles
from access_it.model.forecast_tracking import (
    EVALUATION_EXPERIMENT, FINGERPRINT_TAG, FORECAST_PARAMS, FORECASTS_EXPERIMENT, PAIR_TAG,
    PUBLISHED_RACES_FILE, SEASON_TAG, log_forecast_runs, log_season_evaluations, wake_space
)
from access_it.model.forecasts import PROBABILITY_COLUMNS, RANK_COLUMNS
from access_it.model.target_metrics import LIST_METRICS

SPACE = "owner/space"
DAY = "2026-05-03"


class FakeApi:
    """Client of the Hub returning the given stages, the last one repeated."""

    def __init__(self, *stages: str) -> None:
        self.stages = list(stages)
        self.restarts = []

    def get_space_runtime(self, repo_id: str) -> SimpleNamespace:
        stage = self.stages.pop(0) if len(self.stages) > 1 else self.stages[0]
        return SimpleNamespace(stage=stage)

    def restart_space(self, repo_id: str) -> None:
        self.restarts.append(repo_id)


@pytest.fixture
def client(tmp_path, monkeypatch) -> MlflowClient:
    """Client of a temporary SQLite store, with both experiments storing their artifacts in tmp_path."""
    monkeypatch.setenv("MLFLOW_TRACKING_URI", f"sqlite:///{tmp_path / 'mlflow.db'}")
    monkeypatch.setenv("MLFLOW_DISABLE_TELEMETRY", "true")
    for name in (FORECASTS_EXPERIMENT, EVALUATION_EXPERIMENT):
        mlflow.create_experiment(name, artifact_location=(tmp_path / name).as_uri())
    return MlflowClient()


def riders(prefix: str, count: int) -> list[str]:
    """Fictitious rider ids."""
    return [f"{prefix}{i:02d}" for i in range(count)]


def make_forecasts(*races: tuple[str, str, list[str]]) -> pd.DataFrame:
    """Forecasts of races given as (race_id, race_date, rider ids), in the order of the riders."""
    rows = []
    for race_id, race_date, rider_ids in races:
        for position, rider_id in enumerate(rider_ids, start=1):
            rows.append({
                "race_id": race_id, "race_date": race_date, "rider_id": rider_id,
                "top_n_rate": 1 / position, "best_place": position, "mean_place": position,
                **{rank: position for rank in RANK_COLUMNS},
                **{probability: min(1.0, factor / position)
                   for factor, probability in zip([0.5, 1.0, 1.5, 2.0], PROBABILITY_COLUMNS)},
            })
    return pd.DataFrame(rows)


def make_results(*races: tuple[str, str, list[str]]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Race and ranking tables of ranked races given as (race_id, race_date, rider ids)."""
    race_table = pd.DataFrame({
        "race_id": [race_id for race_id, _, _ in races],
        "race_date": [race_date for _, race_date, _ in races],
    })
    ranking_table = pd.DataFrame(
        [
            {"race_id": race_id, "rider_id": rider_id, "finish_rank": rank}
            for race_id, _, rider_ids in races
            for rank, rider_id in enumerate(rider_ids, start=1)
        ],
        columns=["race_id", "rider_id", "finish_rank"],
    )
    return race_table, ranking_table


def write_pair(
        directory: Path,
        timestamp: datetime,
        forecasts: pd.DataFrame,
        with_entries: bool = True
    ) -> UpcomingFiles:
    """Write the files of a pair, the entries being the riders forecast plus one race without forecast."""
    stamp = timestamp.strftime("%Y%m%dT%H%M%SZ")
    forecasts_path = directory / f"forecasts_{stamp}.parquet"
    forecasts.to_parquet(forecasts_path)
    entries_path = None
    if with_entries:
        entries_path = directory / f"entries_{stamp}.parquet"
        extra = pd.DataFrame({"race_id": ["vpc-9-1"], "race_date": [DAY], "rider_id": ["z"]})
        pd.concat([forecasts[["race_id", "race_date", "rider_id"]], extra]).to_parquet(entries_path)
    return UpcomingFiles(timestamp=timestamp, forecasts_path=forecasts_path, entries_path=entries_path)


# --- wake_space ---

def test_running_space_is_used_as_is() -> None:
    api = FakeApi("RUNNING")
    wake_space(SPACE, api=api, poll_interval=0)
    assert api.restarts == []


def test_starting_space_is_waited_for_without_restart() -> None:
    api = FakeApi("APP_STARTING", "APP_STARTING", "RUNNING")
    wake_space(SPACE, api=api, poll_interval=0)
    assert api.restarts == []


@pytest.mark.parametrize("stage", ["PAUSED", "SLEEPING", "RUNTIME_ERROR"])
def test_space_not_running_is_restarted(stage: str) -> None:
    api = FakeApi(stage, "APP_STARTING", "RUNNING")
    wake_space(SPACE, api=api, poll_interval=0)
    assert api.restarts == [SPACE]


def test_space_not_running_after_the_wait_raises() -> None:
    api = FakeApi("PAUSED")
    with pytest.raises(RuntimeError, match="not running after 0 s: PAUSED"):
        wake_space(SPACE, api=api, timeout=0, poll_interval=0)
    assert api.restarts == [SPACE]


# --- log_forecast_runs ---

def test_pairs_without_run_are_tracked_once(client, tmp_path) -> None:
    first = datetime(2026, 5, 1, 20, tzinfo=timezone.utc)
    second = datetime(2026, 5, 8, 20, tzinfo=timezone.utc)
    runs = [
        write_pair(tmp_path, second, make_forecasts(("vpc-2-1", "2026-05-10", riders("b", 3)))),
        write_pair(tmp_path, first, make_forecasts(("vpc-1-1", DAY, riders("a", 4)))),
    ]
    assert log_forecast_runs(runs) == [first, second]
    assert log_forecast_runs(runs) == []
    experiment = client.get_experiment_by_name(FORECASTS_EXPERIMENT)
    tracked = client.search_runs([experiment.experiment_id])
    assert len(tracked) == 2
    run = next(run for run in tracked if run.data.tags[PAIR_TAG] == "20260501T200000Z")
    assert run.info.run_name == "pair-20260501T200000Z"
    assert run.data.params == {
        **{name: str(value) for name, value in FORECAST_PARAMS.items()},
        "first_race_date": DAY, "last_race_date": DAY,
    }
    assert run.data.metrics == {
        "nb_races": 2.0, "nb_entries": 5.0, "nb_forecast_races": 1.0, "nb_forecast_entries": 4.0,
    }
    assert {"git_commit", "git_dirty", "logged_at"} <= set(run.data.tags)
    artifacts = sorted(artifact.path for artifact in client.list_artifacts(run.info.run_id))
    assert artifacts == ["entries_20260501T200000Z.parquet", "forecasts_20260501T200000Z.parquet"]


def test_pair_without_entries_is_not_tracked(client, tmp_path, caplog) -> None:
    timestamp = datetime(2026, 5, 1, 20, tzinfo=timezone.utc)
    runs = [write_pair(tmp_path, timestamp, make_forecasts(("vpc-1-1", DAY, ["a"])), False)]
    with caplog.at_level(logging.WARNING):
        assert log_forecast_runs(runs) == []
    assert "No entries for the pair 20260501T200000Z" in caplog.text


# --- log_season_evaluations ---

def pair_forecasts(run_time: str, *races: tuple[str, str, list[str]]) -> pd.DataFrame:
    """Forecasts of a pair with their run_time."""
    return make_forecasts(*races).assign(run_time=pd.Timestamp(run_time))


def test_season_run_logged_then_unchanged_then_logged_again(client, tmp_path) -> None:
    forecasts = pair_forecasts(
        "2026-05-01T20:00:00Z",
        ("vpc-1-1", DAY, riders("a", 25)),
        ("vpc-2-1", DAY, riders("b", 25)),
        ("vpc-3-1", DAY, riders("c", 25)),
    )
    races, rankings = make_results(
        ("ffc-1", DAY, riders("a", 25)), ("ffc-2", DAY, riders("b", 15))
    )
    run_id = log_season_evaluations(forecasts, races, rankings)[2026]
    run = client.get_run(run_id)
    assert run.info.run_name == "season-2026"
    assert run.data.tags[SEASON_TAG] == "2026"
    assert len(run.data.tags[FINGERPRINT_TAG]) == 64
    assert run.data.metrics["nb_races"] == 1
    assert run.data.metrics["nb_published_races"] == 3
    assert run.data.metrics["nb_unmatched_races"] == 1
    assert {f"baseline_{metric}" for metric in LIST_METRICS} <= set(run.data.metrics)
    assert run.data.params["start_date"] == "2026-01-01"
    path = client.download_artifacts(run_id, PUBLISHED_RACES_FILE, str(tmp_path))
    published = pd.read_csv(path, keep_default_na=False)
    assert published.to_dict("records") == [
        {"race_id": "vpc-1-1", "race_date": DAY, "pair_timestamp": "20260501T200000Z",
         "ffc_race_ids": "ffc-1", "status": "evaluated"},
        {"race_id": "vpc-2-1", "race_date": DAY, "pair_timestamp": "20260501T200000Z",
         "ffc_race_ids": "ffc-2", "status": "under_threshold"},
        {"race_id": "vpc-3-1", "race_date": DAY, "pair_timestamp": "20260501T200000Z",
         "ffc_race_ids": "", "status": "unmatched"},
    ]
    assert log_season_evaluations(forecasts, races, rankings) == {2026: None}
    later = pair_forecasts("2026-05-08T20:00:00Z", ("vpc-4-1", "2026-05-10", riders("d", 25)))
    races, rankings = make_results(
        ("ffc-1", DAY, riders("a", 25)), ("ffc-2", DAY, riders("b", 15)),
        ("ffc-4", "2026-05-10", riders("d", 25)),
    )
    new_run_id = log_season_evaluations(pd.concat([forecasts, later]), races, rankings)[2026]
    assert new_run_id not in (None, run_id)
    assert client.get_run(new_run_id).data.metrics["nb_races"] == 2


def test_season_without_race_evaluated_gets_no_run(client) -> None:
    forecasts = pair_forecasts("2026-05-01T20:00:00Z", ("vpc-1-1", DAY, riders("a", 25)))
    races, rankings = make_results(("ffc-1", DAY, riders("a", 10)))
    assert log_season_evaluations(forecasts, races, rankings) == {2026: None}
    experiment = client.get_experiment_by_name(EVALUATION_EXPERIMENT)
    assert client.search_runs([experiment.experiment_id]) == []
