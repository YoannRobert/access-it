"""Probabilities of the riders entered in upcoming races to win or make the podium, top 5 or top 10.

The forecast chains the features and the model layers on a table of entries
(for instance the entries of the upcoming races built from their startlist
pages). Rules:

- the history is made of the ranked riders of the past races selected by
  select_forecast_entries of the entries module: from the earliest race date
  of the entries minus window_months (twice window_months with
  few_races_correction), brought back to January 1 of FIRST_SEASON if
  earlier, to the end of the season of the latest race date of the entries;
  the history and the entries get their features from two calls
  of build_race_eve_features of the examples module, with its default
  settings;
- with few_races_correction (the default), the probabilities are corrected
  for the riders seen in few races: forecast_place_probabilities of the
  forecasts module, with the same window_months and its activity features,
  forecasts in one call the entries and the rows of the history from the
  earliest race date minus window_months to the eve of the latest race date,
  except the races of the entries (entries of past races, such as their
  ranked riders, are thus forecast once); recalibrate_place_probabilities of
  the forecasts module, with the same window_months, then recalibrates them
  from the earliest race date, and only the rows of the entries are kept (see
  their docstrings);
- without few_races_correction, the probabilities and the ranks are given by
  forecast_place_probabilities with the same window_months, without the
  activity features and without recalibration (the forecast before the
  correction);
- the features of the entries (the FEATURES and the ACTIVITY_FEATURES of the
  examples module) are kept in the output, to explain the forecasts; a date
  whose training window lacks a place class is not forecast, and its races
  are absent from the output;
- a forecast error must not stop the other forecasts: an empty table of
  entries gives an empty output (logged as an information), and a history
  that cannot be selected (no race in the window, missing race date in the
  results...) gives an empty output, the error being logged as a warning.

The computation is free of any Streamlit dependency.
"""

import logging

import pandas as pd

from access_it.analytics.ranking_tools import check_at_least_one, to_datetime
from access_it.common.seasons import FIRST_SEASON
from access_it.features.entries import check_entries, select_forecast_entries
from access_it.features.examples import ACTIVITY_FEATURES, FEATURES, build_race_eve_features
from access_it.model.forecasts import (
    PROBABILITY_COLUMNS, RANK_COLUMNS, RAW_PROBABILITY_COLUMNS, forecast_place_probabilities,
    recalibrate_place_probabilities,
)

logger = logging.getLogger(__name__)


def forecast_upcoming_entries(
        races: pd.DataFrame,
        rankings: pd.DataFrame,
        entries: pd.DataFrame,
        window_months: int = 12,
        few_races_correction: bool = True
    ) -> pd.DataFrame:
    """Probability and rank of each rider entered in upcoming races to reach each target.

    See the module docstring for the rules.

    Args:
        races: Race table.
        rankings: Ranking table.
        entries: One row per race and rider entered, with race_id, race_date
            and rider_id; any other column is kept.
        window_months: Length of the training window before each date, and of
            the history before the earliest race date (twice with
            few_races_correction), at least 1.
        few_races_correction: Whether the forecasts are corrected for the
            riders seen in few races (activity features and recalibration);
            False gives the forecast before the correction.

    Returns:
        The output of forecast_place_probabilities: the columns of the
        entries, then the FEATURES and the ACTIVITY_FEATURES of the examples
        module, the PROBABILITY_COLUMNS, the RAW_PROBABILITY_COLUMNS and the
        RANK_COLUMNS; the races not forecast are absent, and the table is
        empty (same columns) if no race is forecast.

    Raises:
        ValueError: If window_months is lower than 1, then if a race date of
            the entries is missing, then if a rider is entered twice in a race.
    """
    check_at_least_one(window_months, "window_months")
    columns = [
        *entries.columns, *FEATURES, *ACTIVITY_FEATURES, *PROBABILITY_COLUMNS,
        *RAW_PROBABILITY_COLUMNS, *RANK_COLUMNS,
    ]
    empty = pd.DataFrame(columns=columns)
    if entries.empty:
        logger.info("No entries to forecast")
        return empty
    check_entries(entries)
    race_dates = to_datetime(entries["race_date"])
    try:
        past_entries = select_forecast_entries(
            races,
            rankings,
            race_dates.max().year,
            max(
                race_dates.min() - pd.DateOffset(
                    months=window_months * (2 if few_races_correction else 1)
                ),
                pd.Timestamp(year=FIRST_SEASON, month=1, day=1),
            ),
        )
    except ValueError as error:
        logger.warning("No forecast, the history cannot be selected: %s", error)
        return empty
    history = build_race_eve_features(races, rankings, past_entries)
    upcoming = build_race_eve_features(races, rankings, entries)
    if not few_races_correction:
        return forecast_place_probabilities(
            history, upcoming, window_months, activity_features=False
        )
    past_rows = history[
        (history["race_date"] >= race_dates.min() - pd.DateOffset(months=window_months))
        & (history["race_date"] < race_dates.max())
        & ~history["race_id"].isin(entries["race_id"])
    ]
    forecasts = forecast_place_probabilities(
        history, pd.concat([past_rows, upcoming], ignore_index=True), window_months
    )
    recalibrated = recalibrate_place_probabilities(
        forecasts, race_dates.min(), window_months=window_months
    )
    return recalibrated[recalibrated["race_id"].isin(entries["race_id"])].reset_index(
        drop=True
    )[columns]
