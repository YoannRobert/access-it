"""Features of the riders entered in each race, known on the eve of the race.

The features feed the models of the model layer. Rules:

- the entries are given by the caller (checked by check_entries of the
  entries module): the ranked riders of past races (select_forecast_entries
  of the entries module), or the riders entered in coming races; all their
  columns are kept (the finish rank of a past race is kept, but is never a
  feature);
- the recent form of a rider is computed on the eve of the race: the results
  are selected by select_recent_results of ranking_tools with the race date
  as reference date (its races are excluded), and the tops are counted by
  summarize_top_n of ranking_tools; see their docstrings for the rules;
- the places are the best place and the mean place in the same results as
  the recent form (absolute finish ranks, even outside the top N); a rider
  without recent result gets MISSING_PLACE for both, worse than any place;
- the rating is the OpenSkill rating on the eve of the race, given by
  rate_entries_on_race_eve of the ratings module with its default settings
  (see its docstring);
- the activity is computed from all the results of the history, without
  window, strictly before the day of the race (its races are excluded); the
  results whose race date is missing are ignored (only possible after the
  season of the last entry, the dates of the previous seasons being checked
  by rate_entries_on_race_eve); days_since_last_result is the number of days
  from the last result to the day of the race, MISSING_DAYS for a rider never
  ranked before, worse than any real value; nb_races_season is the number of
  results from January 1 of the year of the race to its eve, without cap
  (two races of the same day count twice).

The computation is free of any Streamlit dependency.
"""

import pandas as pd

from access_it.analytics.ranking_tools import (
    check_recent_form_arguments, select_recent_results, summarize_top_n, to_datetime
)
from access_it.features.ratings import rate_entries_on_race_eve

FEATURES = ["nb_races_used", "nb_top_n", "top_n_rate", "mu", "sigma", "best_place", "mean_place"]
ACTIVITY_FEATURES = ["days_since_last_result", "nb_races_season"]
MISSING_PLACE = 100
MISSING_DAYS = 9999


def build_race_eve_features(
        races: pd.DataFrame,
        rankings: pd.DataFrame,
        entries: pd.DataFrame,
        top_n: int = 20,
        last_races: int = 10,
        window_months: int = 12
    ) -> pd.DataFrame:
    """Recent form, rating, places and activity of the riders entered in each race, on its eve.

    See the module docstring for the rules.

    Args:
        races: Race table.
        rankings: Ranking table.
        entries: One row per race and rider entered, with race_id, race_date
            and rider_id; any other column is kept.
        top_n: Last finish rank counting as a top N, from 1 to MAX_TOP_N.
        last_races: Maximum number of races used per rider, at least 1.
        window_months: Length of the window before each race, at least 1.

    Returns:
        The columns of the entries (race_date as datetime64[ns]), then the
        FEATURES: nb_races_used and nb_top_n (integers), top_n_rate, mu,
        sigma, best_place and mean_place (floats), and the
        ACTIVITY_FEATURES: days_since_last_result (float) and
        nb_races_season (integer); sorted by race date, race_id and
        rider_id, with the index reset.

    Raises:
        ValueError: If top_n is not between 1 and MAX_TOP_N, then if
            last_races is lower than 1, then if window_months is lower than 1,
            then if there is no entry, then if a race date of the entries is
            missing, then if a rider is entered twice in a race, then if a
            race date of the seasons FIRST_SEASON to the season of the last
            entry is missing.
    """
    check_recent_form_arguments(top_n, last_races, window_months)
    rated = rate_entries_on_race_eve(races, rankings, entries)
    features = []
    for race_date, day_entries in rated.groupby("race_date"):
        rider_ids = day_entries["rider_id"].unique()
        recent = select_recent_results(
            races, rankings, rider_ids, race_date, last_races, window_months
        )
        form = summarize_top_n(recent, rider_ids, top_n)
        places = (
            recent.groupby("rider_id")["finish_rank"]
            .agg(best_place="min", mean_place="mean")
            .reindex(rider_ids)
            .astype(float)
            .fillna(float(MISSING_PLACE))
            .rename_axis("rider_id")
            .reset_index()
        )
        features.append(day_entries.merge(form, on="rider_id").merge(places, on="rider_id"))
    features = (
        pd.concat(features)
        .sort_values(["race_date", "race_id", "rider_id"])
        .reset_index(drop=True)[[*entries.columns, *FEATURES]]
    )
    return _add_activity_features(races, rankings, features)


def _add_activity_features(
        races: pd.DataFrame,
        rankings: pd.DataFrame,
        features: pd.DataFrame
    ) -> pd.DataFrame:
    """Features with the ACTIVITY_FEATURES of each rider entered, on the eve of the race.

    See the module docstring for the rules.

    Args:
        races: Race table.
        rankings: Ranking table.
        features: Rows of build_race_eve_features, with race_date as
            datetime64[ns] and a reset index.

    Returns:
        The features, then the ACTIVITY_FEATURES.
    """
    results = (
        rankings[["race_id", "rider_id"]]
        .merge(races[["race_id", "race_date"]], on="race_id")
        .assign(result_date=lambda df: to_datetime(df["race_date"]))
        .dropna(subset=["result_date"])
        .sort_values(["result_date", "rider_id"])
    )
    results["nb_results"] = results.groupby("rider_id").cumcount() + 1
    results = results.drop_duplicates(["rider_id", "result_date"], keep="last")[
        ["rider_id", "result_date", "nb_results"]
    ]
    eve = features[["rider_id", "race_date"]].assign(
        season_start=lambda df: df["race_date"].dt.to_period("Y").dt.start_time
        .astype("datetime64[ns]")
    ).reset_index()

    def last_result_before(key: str) -> pd.DataFrame:
        """Last result of each rider strictly before the date of the given column."""
        return pd.merge_asof(
            eve.sort_values(key), results, left_on=key, right_on="result_date",
            by="rider_id", allow_exact_matches=False,
        ).set_index("index").sort_index()

    before_race = last_result_before("race_date")
    before_season = last_result_before("season_start")
    return features.assign(
        days_since_last_result=(features["race_date"] - before_race["result_date"]).dt.days
        .fillna(MISSING_DAYS).astype(float),
        nb_races_season=(
            before_race["nb_results"].fillna(0) - before_season["nb_results"].fillna(0)
        ).astype(int),
    )
