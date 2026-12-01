"""Unit tests of the probabilities of the riders entered in each race to reach each target."""

import logging

import numpy as np
import pandas as pd
import pytest

from access_it.features.examples import ACTIVITY_FEATURES, FEATURES
from access_it.model.forecasts import (
    PROBABILITY_COLUMNS, RANK_COLUMNS, RAW_PROBABILITY_COLUMNS,
    forecast_place_probabilities, normalize_place_classes, recalibrate_place_probabilities,
)


def make_history(dates: list[str], nb_riders: int, seed: int = 0) -> pd.DataFrame:
    """One race per date, its riders ranked in the order of features drawn with a fixed seed."""
    rng = np.random.default_rng(seed)
    activity_rng = np.random.default_rng(seed + 1)
    races = []
    for i, race_date in enumerate(dates):
        features = pd.DataFrame(rng.random((nb_riders, len(FEATURES))), columns=FEATURES)
        activity = activity_rng.random((nb_riders, len(ACTIVITY_FEATURES)))
        features[ACTIVITY_FEATURES] = activity
        races.append(features.assign(
            race_id=f"r{i}",
            race_date=race_date,
            rider_id=[f"rider{j:02d}" for j in range(nb_riders)],
            finish_rank=features["mu"].rank(ascending=False, method="first").astype(int),
        ))
    return pd.concat(races, ignore_index=True)[
        ["race_id", "race_date", "rider_id", "finish_rank", *FEATURES, *ACTIVITY_FEATURES]
    ]


HISTORY_DATES = [f"2024-{month:02d}-01" for month in range(3, 10)]


def test_normalized_classes_hold_their_numbers_of_riders():
    probabilities = np.random.default_rng(0).random((15, 5))
    normalized = normalize_place_classes(probabilities)
    assert normalized.sum(axis=1) == pytest.approx(np.ones(15))
    assert normalized.sum(axis=0) == pytest.approx([1, 2, 2, 5, 5], abs=1e-6)


def test_class_numbers_are_brought_down_in_a_small_race():
    normalized = normalize_place_classes(np.random.default_rng(0).random((4, 5)))
    assert normalized.sum(axis=0) == pytest.approx([1, 2, 1, 0, 0], abs=1e-6)
    assert (normalized[:, 3:] == 0).all()


def test_null_probabilities_are_floored():
    probabilities = np.random.default_rng(0).random((12, 5))
    probabilities[0] = 0.0
    normalized = normalize_place_classes(probabilities)
    assert np.isfinite(normalized).all()
    assert normalized.sum(axis=1) == pytest.approx(np.ones(12))
    assert normalized.sum(axis=0) == pytest.approx([1, 2, 2, 5, 2], abs=1e-6)


def test_probabilities_are_cumulative_and_sum_to_the_targets():
    history = make_history(HISTORY_DATES, 20)
    entries = make_history(["2024-10-01", "2024-10-08"], 15, seed=1)
    forecasts = forecast_place_probabilities(history, entries)
    probabilities = forecasts[PROBABILITY_COLUMNS].to_numpy()
    assert (np.diff(probabilities, axis=1) >= 0).all()
    sums = forecasts.groupby("race_id")[PROBABILITY_COLUMNS].sum().to_numpy()
    assert sums == pytest.approx(np.tile([1, 3, 5, 10], (2, 1)), abs=1e-6)


def test_ranks_follow_decreasing_probabilities_then_rider_id():
    history = make_history(HISTORY_DATES, 20)
    entries = make_history(["2024-10-01"], 15, seed=1)
    entries.loc[entries["rider_id"] == "rider01", [*FEATURES, *ACTIVITY_FEATURES]] = (
        entries.loc[entries["rider_id"] == "rider00", [*FEATURES, *ACTIVITY_FEATURES]].to_numpy()
    )
    forecasts = forecast_place_probabilities(history, entries)
    for probability, rank in zip(PROBABILITY_COLUMNS, RANK_COLUMNS):
        assert sorted(forecasts[rank]) == list(range(1, 16))
        ordered = forecasts.sort_values(rank)
        assert ordered[probability].is_monotonic_decreasing
        tied = forecasts.set_index("rider_id").loc[["rider00", "rider01"], rank]
        assert tied["rider01"] == tied["rider00"] + 1


def test_training_window_excludes_the_day_and_older_rows():
    entries = make_history(["2025-04-01"], 15, seed=1)
    same_day = make_history(["2025-04-01"], 20)
    assert forecast_place_probabilities(same_day, entries).empty
    old = make_history(["2024-03-01"], 20)
    assert forecast_place_probabilities(old, entries).empty
    assert len(forecast_place_probabilities(old, entries, window_months=14)) == 15


def test_skipped_date_is_logged_and_absent(caplog):
    history = make_history(["2024-09-01"], 20)
    entries = make_history(["2024-10-01", "2026-10-01"], 15, seed=1)
    with caplog.at_level(logging.WARNING, logger="access_it.model.forecasts"):
        forecasts = forecast_place_probabilities(history, entries)
    assert "Dates skipped, their training window lacks a place class: ['2026-10-01']" in (
        caplog.text
    )
    assert forecasts["race_date"].unique().tolist() == [pd.Timestamp("2024-10-01")]


def test_all_dates_skipped_give_an_empty_table():
    entries = make_history(["2024-10-01"], 15, seed=1).assign(category="A1")
    forecasts = forecast_place_probabilities(make_history(["2020-01-01"], 20), entries)
    assert forecasts.empty
    assert forecasts.columns.tolist() == [
        *entries.columns, *PROBABILITY_COLUMNS, *RAW_PROBABILITY_COLUMNS, *RANK_COLUMNS
    ]


def test_forecast_does_not_depend_on_the_order_of_the_history():
    # Large enough (4,000 rows) for the trees of XGBoost to change with the order of the rows
    dates = pd.date_range("2023-10-01", periods=40, freq="7D").strftime("%Y-%m-%d").tolist()
    history = make_history(dates, 100)
    entries = make_history(["2024-10-01"], 15, seed=1)
    forecasts = forecast_place_probabilities(history, entries)
    shuffled = forecast_place_probabilities(history.sample(frac=1, random_state=1), entries)
    pd.testing.assert_frame_equal(shuffled, forecasts)


def test_output_keeps_the_columns_of_the_entries():
    history = make_history(HISTORY_DATES, 20)
    entries = pd.concat([
        make_history(["2024-10-08"], 12, seed=1).assign(race_id="b"),
        make_history(["2024-10-01"], 12, seed=2).assign(race_id="c"),
        make_history(["2024-10-01"], 12, seed=3).assign(race_id="a"),
    ], ignore_index=True).assign(category="A1")
    forecasts = forecast_place_probabilities(history, entries)
    assert forecasts.columns.tolist() == [
        *entries.columns, *PROBABILITY_COLUMNS, *RAW_PROBABILITY_COLUMNS, *RANK_COLUMNS
    ]
    assert forecasts["race_id"].drop_duplicates().tolist() == ["a", "c", "b"]
    assert (forecasts.groupby("race_id")["rank_win"].diff().dropna() == 1).all()
    assert forecasts.index.tolist() == list(range(36))
    assert forecasts["race_date"].dtype == "datetime64[ns]"


@pytest.mark.parametrize("kwargs, no_entry, missing_rank, message", [
    ({"window_months": 0}, False, False, "window_months must be at least 1, not 0"),
    ({}, True, False, "No entries"),
    ({}, False, True, "Missing finish ranks in the history"),
])
def test_invalid_arguments_raise(kwargs, no_entry, missing_rank, message):
    history = make_history(HISTORY_DATES, 20)
    if missing_rank:
        history.loc[0, "finish_rank"] = None
    entries = make_history(["2024-10-01"], 15, seed=1)
    if no_entry:
        entries = entries.iloc[0:0]
    with pytest.raises(ValueError, match=message):
        forecast_place_probabilities(history, entries, **kwargs)


@pytest.mark.parametrize("kwargs, missing_rank, message", [
    ({"window_months": 0}, False, "window_months must be at least 1"),
    ({}, True, "No entries"),
])
def test_errors_raise_in_order(kwargs, missing_rank, message):
    history = make_history(HISTORY_DATES, 20)
    if missing_rank:
        history.loc[0, "finish_rank"] = None
    with pytest.raises(ValueError, match=message):
        forecast_place_probabilities(history, history.iloc[0:0], **kwargs)


def test_models_use_the_activity_features_by_default():
    history = make_history(HISTORY_DATES, 20)
    entries = make_history(["2024-10-01"], 15, seed=1).drop(columns=ACTIVITY_FEATURES)
    with pytest.raises(KeyError):
        forecast_place_probabilities(history, entries)


def test_models_without_activity_features_ignore_them():
    history = make_history(HISTORY_DATES, 20)
    entries = make_history(["2024-10-01"], 15, seed=1)
    without = forecast_place_probabilities(
        history.drop(columns=ACTIVITY_FEATURES), entries.drop(columns=ACTIVITY_FEATURES),
        activity_features=False,
    )
    changed = forecast_place_probabilities(
        history.assign(**{feature: 0.5 for feature in ACTIVITY_FEATURES}),
        entries.assign(**{feature: 0.5 for feature in ACTIVITY_FEATURES}),
        activity_features=False,
    )
    pd.testing.assert_frame_equal(
        without[PROBABILITY_COLUMNS], changed[PROBABILITY_COLUMNS]
    )


TARGETS_SIZES = [1, 3, 5, 10]
UNIFORM_CLASSES = np.array([1, 2, 2, 5, 2]) / 12


def class_probabilities(cumulative: np.ndarray) -> np.ndarray:
    """Probabilities of the place classes from cumulative probabilities of the targets."""
    nb_rows = len(cumulative)
    return np.diff(np.column_stack([np.zeros(nb_rows), cumulative, np.ones(nb_rows)]), axis=1)


def test_raw_probabilities_normalized_give_the_probabilities():
    history = make_history(HISTORY_DATES, 20)
    entries = make_history(["2024-10-01"], 15, seed=1)
    forecasts = forecast_place_probabilities(history, entries)
    raw_classes = class_probabilities(forecasts[RAW_PROBABILITY_COLUMNS].to_numpy())
    normalized = normalize_place_classes(raw_classes).cumsum(axis=1)[:, :len(TARGETS_SIZES)]
    np.testing.assert_allclose(normalized, forecasts[PROBABILITY_COLUMNS].to_numpy())



def make_forecasts(dates: list[str], finished: bool = True) -> pd.DataFrame:
    """Forecasts of one race of 12 riders per date, all with the same probabilities.

    The riders rider00 to rider05 have no recent race, the others 8; when
    finished, the riders with recent races take the first six places.
    """
    cumulative = UNIFORM_CLASSES.cumsum()[:len(TARGETS_SIZES)]
    races = []
    for race_date in dates:
        races.append(pd.DataFrame({
            "race_id": f"r{race_date}",
            "race_date": race_date,
            "rider_id": [f"rider{j:02d}" for j in range(12)],
            "nb_races_used": [0] * 6 + [8] * 6,
            "finish_rank": [7, 8, 9, 10, 11, 12, 1, 2, 3, 4, 5, 6] if finished else np.nan,
            **dict(zip(PROBABILITY_COLUMNS, cumulative)),
            **dict(zip(RAW_PROBABILITY_COLUMNS, cumulative)),
            **{rank: range(1, 13) for rank in RANK_COLUMNS},
        }))
    return pd.concat(races, ignore_index=True)


PAST_DATES = ["2024-05-01", "2024-05-08"]


def test_bin_overestimated_in_the_past_is_brought_down():
    forecasts = pd.concat([make_forecasts(PAST_DATES), make_forecasts(["2024-06-01"], False)])
    recalibrated = recalibrate_place_probabilities(forecasts, "2024-06-01", prior=0)
    by_bin = recalibrated.groupby("nb_races_used")[PROBABILITY_COLUMNS].mean()
    assert (by_bin.loc[0] < UNIFORM_CLASSES.cumsum()[:4]).all()
    assert (by_bin.loc[8] > UNIFORM_CLASSES.cumsum()[:4]).all()


def test_without_learning_rows_or_with_a_large_prior_the_raw_probabilities_are_normalized():
    target = make_forecasts(["2024-06-01"], False)
    expected = target[PROBABILITY_COLUMNS].to_numpy()
    alone = recalibrate_place_probabilities(target, "2024-06-01", prior=0)
    np.testing.assert_allclose(alone[PROBABILITY_COLUMNS].to_numpy(), expected)
    with_past = recalibrate_place_probabilities(
        pd.concat([make_forecasts(PAST_DATES), target]), "2024-06-01", prior=1e12
    )
    np.testing.assert_allclose(with_past[PROBABILITY_COLUMNS].to_numpy(), expected, atol=1e-9)


def test_rows_outside_the_window_or_the_period_or_without_rank_are_not_learned():
    target = make_forecasts(["2024-06-01"], False)
    reference = recalibrate_place_probabilities(
        pd.concat([make_forecasts(PAST_DATES), target]), "2024-06-01", prior=0
    )
    ignored = pd.concat([
        make_forecasts(["2023-05-01"]),
        make_forecasts(["2024-02-01"]),
        make_forecasts(["2024-05-15"], False),
    ]).assign(finish_rank=lambda df: df["finish_rank"].where(df["race_date"] != "2023-05-01", 1))
    recalibrated = recalibrate_place_probabilities(
        pd.concat([make_forecasts(PAST_DATES), ignored, target]), "2024-06-01", prior=0
    )
    pd.testing.assert_frame_equal(recalibrated, reference)


def test_output_holds_the_rows_from_the_start_date_with_the_columns_of_the_forecasts():
    forecasts = pd.concat([
        make_forecasts(PAST_DATES),
        make_forecasts(["2024-06-08"], False).assign(category="A1"),
        make_forecasts(["2024-06-01"], False).assign(category="A1"),
    ])
    recalibrated = recalibrate_place_probabilities(forecasts, "2024-06-01")
    assert recalibrated.columns.tolist() == forecasts.columns.tolist()
    assert recalibrated["race_date"].unique().tolist() == [
        pd.Timestamp("2024-06-01"), pd.Timestamp("2024-06-08")
    ]
    assert recalibrated.index.tolist() == list(range(24))
    assert (recalibrated.groupby("race_id")["rank_win"].diff().dropna() == 1).all()
    sums = recalibrated.groupby("race_id")[PROBABILITY_COLUMNS].sum().to_numpy()
    np.testing.assert_allclose(sums, [TARGETS_SIZES] * 2)
    pd.testing.assert_frame_equal(
        recalibrated[RAW_PROBABILITY_COLUMNS],
        forecasts[forecasts["race_date"] >= "2024-06-01"][RAW_PROBABILITY_COLUMNS]
        .reset_index(drop=True),
    )
    empty = recalibrate_place_probabilities(forecasts, "2024-07-01")
    assert empty.empty and empty.columns.tolist() == forecasts.columns.tolist()


@pytest.mark.parametrize("kwargs, message", [
    ({"window_months": 0}, "window_months must be at least 1, not 0"),
    ({"prior": -1}, "prior must not be negative, not -1"),
    ({"start_date": None}, "Missing start date: None"),
    ({"window_months": 0, "prior": -1, "start_date": None}, "window_months must be at least 1"),
    ({"prior": -1, "start_date": None}, "prior must not be negative"),
])
def test_invalid_recalibration_arguments_raise_in_order(kwargs, message):
    arguments = {"start_date": "2024-06-01", **kwargs}
    with pytest.raises(ValueError, match=message):
        recalibrate_place_probabilities(make_forecasts(["2024-06-01"], False), **arguments)
