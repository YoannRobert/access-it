"""Forecasts evaluated in real conditions: the published forecasts against the official rankings.

The forecasts of the runs of the forecast of the upcoming races are given as a
single table with a run_time column (UTC timestamp of the run, with a time
zone). Rules:

- the published forecast of a race is the one of the most recent run held at
  the latest on the race day, in the time of Paris; a race forecast only by
  later runs is left out, with a message in the log;
- the races of the published forecasts are matched with the ranked races by
  match_races of the race_matching module, the riders forecast being the
  riders entered; only the simple races, matched with a single ranked race,
  are kept: a race matched with several ranked races (e.g. one table of
  entries for A1,A2 and A3,A4) or with none is left out;
- the ranked riders not entered are removed from the official ranking (riders
  entered on the spot or not identified in the entries); the finish rank is
  computed again among the riders entered and ranked, ties sharing the lowest
  rank; the riders entered and not ranked are kept, without finish rank;
- the races evaluated are the simple races with more than TOP_N riders
  entered and ranked (TOP_N of the metrics module), so that a rider not
  ranked is a rider outside the targets;
- the populations count the published races (simple, double or more, and
  unmatched), then give, over the simple races, the share of the riders
  entered not ranked and the share of the ranked riders not entered;
- the approximate baseline ranks the riders of each race by decreasing rate
  of top N, then by best place, mean place and rider_id, the missing values
  last; its tie-breaking differs from rank_by_recent_form.

The computation is free of any Streamlit dependency.
"""

import logging
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from access_it.analytics.race_matching import match_races
from access_it.analytics.ranking_tools import to_datetime
from access_it.model.forecasts import RANK_COLUMNS
from access_it.model.metrics import TOP_N

PARIS = ZoneInfo("Europe/Paris")

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RealConditions:
    """Published forecasts matched with the official rankings.

    Attributes:
        matches: Output of match_races for the published forecasts.
        entered: Published forecasts of the simple races, with ffc_race_id,
            official_rank and finish_rank (missing for a rider not ranked).
        not_entered: Ranked riders of the simple races who were not entered
            (ffc_race_id, rider_id, official_rank).
        evaluated: Rows of entered for the races with more than TOP_N riders
            entered and ranked.
    """

    matches: pd.DataFrame
    entered: pd.DataFrame
    not_entered: pd.DataFrame
    evaluated: pd.DataFrame


def select_published_forecasts(forecasts: pd.DataFrame) -> pd.DataFrame:
    """Rows of the published forecast of each race (see the module docstring for the rules).

    Args:
        forecasts: Forecasts of all the runs, one row per run, race and rider,
            with run_time (UTC timestamp with a time zone) and race_date.

    Returns:
        The rows of the published run of each race, with their columns
        unchanged, in their original order.

    Raises:
        ValueError: If a run time is missing, then if the run times have no
            time zone, then if a race date is missing.
    """
    if forecasts["run_time"].isna().any():
        raise ValueError("Missing run times in the forecasts")
    run_times = pd.to_datetime(forecasts["run_time"])
    if run_times.dt.tz is None:
        raise ValueError("Run times without time zone in the forecasts")
    race_dates = to_datetime(forecasts["race_date"])
    if race_dates.isna().any():
        raise ValueError("Missing race dates in the forecasts")
    run_days = run_times.dt.tz_convert(PARIS).dt.tz_localize(None).dt.normalize()
    eligible = forecasts[run_days <= race_dates]
    latest = eligible.groupby("race_id")["run_time"].transform("max")
    published = eligible[eligible["run_time"] == latest]
    nb_left_out = forecasts["race_id"].nunique() - published["race_id"].nunique()
    if nb_left_out:
        logger.info("Races forecast only after their race day, left out: %d", nb_left_out)
    return published


def build_real_conditions(
        published: pd.DataFrame,
        races: pd.DataFrame,
        rankings: pd.DataFrame
    ) -> RealConditions:
    """Match the published forecasts with the official rankings (see the module docstring).

    Args:
        published: Published forecasts, as returned by
            select_published_forecasts: one row per race and rider entered,
            with race_id, race_date, rider_id and rank_win.
        races: Race table.
        rankings: Ranking table.

    Returns:
        The matches and the entered, not entered and evaluated tables;
        entered and evaluated are sorted by race date, race_id, rank of win
        and rider_id, with the index reset; all are empty (with their
        columns) without published forecast.

    Raises:
        ValueError: As match_races.
    """
    matches = match_races(published, races, rankings)
    nb_ranked_races = matches.groupby("race_id")["ffc_race_id"].count()
    simple_matches = matches.loc[
        matches["race_id"].isin(nb_ranked_races.index[nb_ranked_races == 1]),
        ["race_id", "ffc_race_id"],
    ]
    official = rankings[["race_id", "rider_id", "finish_rank"]].rename(
        columns={"race_id": "ffc_race_id", "finish_rank": "official_rank"}
    )
    entered = published.merge(simple_matches, on="race_id").merge(
        official, on=["ffc_race_id", "rider_id"], how="left"
    )
    entered["finish_rank"] = entered.groupby("race_id")["official_rank"].rank(method="min")
    entered = entered.sort_values(
        ["race_date", "race_id", "rank_win", "rider_id"]
    ).reset_index(drop=True)
    ranked = official[official["ffc_race_id"].isin(simple_matches["ffc_race_id"])].merge(
        entered[["ffc_race_id", "rider_id"]], how="left", indicator=True
    )
    not_entered = ranked.loc[
        ranked["_merge"] == "left_only", ["ffc_race_id", "rider_id", "official_rank"]
    ].reset_index(
        drop=True
    )
    nb_ranked_entered = entered.groupby("race_id")["finish_rank"].transform("count")
    evaluated = entered[nb_ranked_entered > TOP_N].reset_index(drop=True)
    return RealConditions(
        matches=matches, entered=entered, not_entered=not_entered, evaluated=evaluated
    )


def compute_populations(real_conditions: RealConditions) -> dict[str, float]:
    """Numbers of races and shares of riders (see the module docstring for the rules).

    Args:
        real_conditions: Output of build_real_conditions.

    Returns:
        As floats: nb_published_races, nb_simple_races, nb_double_races (two
        ranked races or more), nb_unmatched_races, entered_not_ranked_share
        and ranked_not_entered_share; a share is NaN without rider.
    """
    nb_ranked_races = real_conditions.matches.groupby("race_id")["ffc_race_id"].count()
    entered = real_conditions.entered
    nb_entered_ranked = int(entered["finish_rank"].notna().sum())
    nb_ranked = nb_entered_ranked + len(real_conditions.not_entered)
    return {
        "nb_published_races": float(len(nb_ranked_races)),
        "nb_simple_races": float((nb_ranked_races == 1).sum()),
        "nb_double_races": float((nb_ranked_races >= 2).sum()),
        "nb_unmatched_races": float((nb_ranked_races == 0).sum()),
        "entered_not_ranked_share": (
            1 - nb_entered_ranked / len(entered) if len(entered) else np.nan
        ),
        "ranked_not_entered_share": (
            len(real_conditions.not_entered) / nb_ranked if nb_ranked else np.nan
        ),
    }


def add_approx_baseline_ranks(evaluated: pd.DataFrame) -> pd.DataFrame:
    """Rows evaluated with the RANK_COLUMNS of the approximate baseline (see the module docstring).

    Args:
        evaluated: Rows of the races evaluated, with race_id, top_n_rate,
            best_place, mean_place and rider_id.

    Returns:
        A copy in the same order, every column of the RANK_COLUMNS holding the
        rank of the baseline (1 to the number of riders of the race); the
        other columns are unchanged.
    """
    ordered = evaluated.sort_values(
        ["race_id", "top_n_rate", "best_place", "mean_place", "rider_id"],
        ascending=[True, False, True, True, True], na_position="last",
    )
    rank = ordered.groupby("race_id").cumcount() + 1
    return evaluated.assign(**{column: rank for column in RANK_COLUMNS})
