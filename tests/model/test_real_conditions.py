"""Unit tests of the forecasts evaluated in real conditions."""

import logging
import math

import pandas as pd
import pytest

from access_it.model.forecasts import RANK_COLUMNS
from access_it.model.real_conditions import (
    add_approx_baseline_ranks, build_real_conditions, compute_populations,
    select_published_forecasts
)

DAY = "2026-05-03"


def make_forecasts(*races: tuple[str, str, list[str]], run_time: str) -> pd.DataFrame:
    """Forecasts of one run for races given as (race_id, race_date, rider ids)."""
    return pd.DataFrame(
        [
            {"race_id": race_id, "race_date": race_date, "rider_id": rider_id,
             "rank_win": rank, "run_time": pd.Timestamp(run_time)}
            for race_id, race_date, rider_ids in races
            for rank, rider_id in enumerate(rider_ids, start=1)
        ],
        columns=["race_id", "race_date", "rider_id", "rank_win", "run_time"],
    )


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


def riders(prefix: str, count: int) -> list[str]:
    """Fictitious rider ids."""
    return [f"{prefix}{i:02d}" for i in range(count)]


# --- select_published_forecasts ---

def test_published_forecast_is_the_latest_run_until_the_race_day() -> None:
    forecasts = pd.concat([
        make_forecasts(("vpc-1-1", DAY, ["a"]), run_time="2026-04-29T20:00:00Z"),
        make_forecasts(("vpc-1-1", DAY, ["a", "b"]), run_time="2026-05-01T20:00:00Z"),
        make_forecasts(("vpc-1-1", DAY, ["a", "b", "c"]), run_time="2026-05-04T20:00:00Z"),
    ], ignore_index=True)
    published = select_published_forecasts(forecasts)
    assert published["run_time"].unique().tolist() == [pd.Timestamp("2026-05-01T20:00:00Z")]
    assert published["rider_id"].tolist() == ["a", "b"]


def test_run_day_is_the_day_in_paris() -> None:
    # 22:30 UTC on the eve is 00:30 on the race day in Paris (summer time)
    forecasts = pd.concat([
        make_forecasts(("vpc-1-1", DAY, ["a"]), run_time="2026-05-01T20:00:00Z"),
        make_forecasts(("vpc-1-1", DAY, ["a", "b"]), run_time="2026-05-02T22:30:00Z"),
    ], ignore_index=True)
    published = select_published_forecasts(forecasts)
    assert published["run_time"].unique().tolist() == [pd.Timestamp("2026-05-02T22:30:00Z")]


def test_race_forecast_only_after_its_day_is_left_out(caplog: pytest.LogCaptureFixture) -> None:
    forecasts = pd.concat([
        make_forecasts(("vpc-1-1", DAY, ["a"]), run_time="2026-05-04T20:00:00Z"),
        make_forecasts(("vpc-2-1", DAY, ["b"]), run_time="2026-05-01T20:00:00Z"),
    ], ignore_index=True)
    with caplog.at_level(logging.INFO):
        published = select_published_forecasts(forecasts)
    assert published["race_id"].tolist() == ["vpc-2-1"]
    assert "left out: 1" in caplog.text


def test_missing_run_time_is_an_error() -> None:
    forecasts = make_forecasts(("vpc-1-1", DAY, ["a"]), run_time="2026-05-01T20:00:00Z")
    forecasts.loc[0, "run_time"] = pd.NaT
    with pytest.raises(ValueError, match="Missing run times"):
        select_published_forecasts(forecasts)


def test_run_time_without_time_zone_is_an_error() -> None:
    forecasts = make_forecasts(("vpc-1-1", DAY, ["a"]), run_time="2026-05-01T20:00:00")
    with pytest.raises(ValueError, match="without time zone"):
        select_published_forecasts(forecasts)


def test_missing_race_date_is_an_error() -> None:
    forecasts = make_forecasts(("vpc-1-1", None, ["a"]), run_time="2026-05-01T20:00:00Z")
    with pytest.raises(ValueError, match="Missing race dates"):
        select_published_forecasts(forecasts)


# --- build_real_conditions ---

def test_finish_rank_is_computed_again_among_the_riders_entered() -> None:
    entered = riders("e", 24)
    published = make_forecasts(("vpc-1-1", DAY, entered), run_time="2026-05-01T20:00:00Z")
    # official ranking: a rider not entered first, two entered riders tied, e23 not ranked
    races, rankings = make_results(("ffc-1", DAY, ["x0", *entered[:23]]))
    rankings.loc[rankings["rider_id"] == "e02", "finish_rank"] = 3
    real_conditions = build_real_conditions(published, races, rankings)
    finish = real_conditions.entered.set_index("rider_id")["finish_rank"]
    assert finish["e00"] == 1
    assert finish["e01"] == 2 and finish["e02"] == 2
    assert finish["e03"] == 4
    assert math.isnan(finish["e23"])
    assert real_conditions.entered["ffc_race_id"].unique().tolist() == ["ffc-1"]
    assert real_conditions.not_entered.values.tolist() == [["ffc-1", "x0", 1]]


def test_double_and_unmatched_races_are_left_out() -> None:
    published = make_forecasts(
        ("vpc-1-1", DAY, riders("a", 25) + riders("b", 25)),
        ("vpc-2-1", DAY, riders("c", 25)),
        run_time="2026-05-01T20:00:00Z",
    )
    races, rankings = make_results(
        ("ffc-1", DAY, riders("a", 25)), ("ffc-2", DAY, riders("b", 25))
    )
    real_conditions = build_real_conditions(published, races, rankings)
    assert real_conditions.entered.empty
    assert real_conditions.evaluated.empty
    assert set(real_conditions.matches["race_id"]) == {"vpc-1-1", "vpc-2-1"}


@pytest.mark.parametrize("nb_ranked, is_evaluated", [(20, False), (21, True)])
def test_races_evaluated_have_more_than_top_n_riders_entered_and_ranked(
        nb_ranked: int, is_evaluated: bool
    ) -> None:
    entered = riders("e", 30)
    published = make_forecasts(("vpc-1-1", DAY, entered), run_time="2026-05-01T20:00:00Z")
    races, rankings = make_results(("ffc-1", DAY, entered[:nb_ranked]))
    real_conditions = build_real_conditions(published, races, rankings)
    assert len(real_conditions.entered) == 30
    assert len(real_conditions.evaluated) == (30 if is_evaluated else 0)


def test_no_published_forecast_gives_empty_tables() -> None:
    published = make_forecasts(run_time="2026-05-01T20:00:00Z")
    races, rankings = make_results(("ffc-1", DAY, riders("a", 25)))
    real_conditions = build_real_conditions(published, races, rankings)
    for table in (
        real_conditions.matches, real_conditions.entered, real_conditions.not_entered,
        real_conditions.evaluated,
    ):
        assert table.empty
    assert {"ffc_race_id", "official_rank", "finish_rank"} <= set(real_conditions.entered.columns)
    assert real_conditions.not_entered.columns.tolist() == [
        "ffc_race_id", "rider_id", "official_rank"
    ]


# --- compute_populations ---

def test_populations() -> None:
    published = make_forecasts(
        ("vpc-1-1", DAY, riders("a", 30)),
        ("vpc-2-1", DAY, riders("b", 25) + riders("c", 25)),
        ("vpc-3-1", DAY, riders("d", 25)),
        run_time="2026-05-01T20:00:00Z",
    )
    races, rankings = make_results(
        ("ffc-1", DAY, ["x0", "x1", *riders("a", 30)[:18]]),
        ("ffc-2", DAY, riders("b", 25)),
        ("ffc-3", DAY, riders("c", 25)),
    )
    populations = compute_populations(build_real_conditions(published, races, rankings))
    assert populations == {
        "nb_published_races": 3.0,
        "nb_simple_races": 1.0,
        "nb_double_races": 1.0,
        "nb_unmatched_races": 1.0,
        "entered_not_ranked_share": pytest.approx(12 / 30),
        "ranked_not_entered_share": pytest.approx(2 / 20),
    }


def test_populations_without_rider() -> None:
    published = make_forecasts(run_time="2026-05-01T20:00:00Z")
    races, rankings = make_results(("ffc-1", DAY, riders("a", 25)))
    populations = compute_populations(build_real_conditions(published, races, rankings))
    assert populations["nb_published_races"] == 0.0
    assert math.isnan(populations["entered_not_ranked_share"])
    assert math.isnan(populations["ranked_not_entered_share"])


# --- add_approx_baseline_ranks ---

def test_approx_baseline_ranks() -> None:
    evaluated = pd.DataFrame({
        "race_id": ["r1"] * 5 + ["r2"],
        "rider_id": ["a", "b", "c", "d", "e", "f"],
        "top_n_rate": [0.5, 0.8, 0.5, 0.5, None, 0.1],
        "best_place": [3, 1, 2, 2, None, 5],
        "mean_place": [4.0, 2.0, 6.0, 5.0, None, 9.0],
        "p_win": [0.1] * 6,
        **{column: [9] * 6 for column in RANK_COLUMNS},
    })
    baseline = add_approx_baseline_ranks(evaluated)
    assert baseline["rider_id"].tolist() == ["a", "b", "c", "d", "e", "f"]
    for column in RANK_COLUMNS:
        assert baseline[column].tolist() == [4, 1, 3, 2, 5, 1]
    assert baseline["p_win"].tolist() == [0.1] * 6
    assert evaluated["rank_win"].tolist() == [9] * 6
