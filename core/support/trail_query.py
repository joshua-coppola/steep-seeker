from dataclasses import dataclass

from core.connectors.database import DATABASE_PATH, cursor
from core.datamodels.database import MountainTable, TrailTable
from core.datamodels.region import Region
from core.datamodels.season_pass import Season_Pass
from core.datamodels.state import State
from core.support.query_common import name_and_location_where, parse_season_passes
from core.support.utils import (
    DIFFICULTY_TIERS,
    difficulty_tier_bounds,
    meters_to_feet,
    official_rating_color,
    round_degrees,
    round_feet,
    trail_color,
)

VALID_SORT_FIELDS = {
    "length",
    "difficulty",
    "max_slope",
    "average_slope",
    "steepest_100ft",
    "steepest_150ft",
    "steepest_300ft",
    "steepest_500ft",
    "steepest_1320ft",
    "steepest_2640ft",
    "steepest_5280ft",
}


@dataclass
class TrailSummary:
    """
    Lightweight view of a Trail for the trail-rankings list page, joined
    with its mountain's name/state. Display-rounded: length to the nearest
    foot (Trail stores it in meters); difficulty/max_slope/average_slope/
    steepest_Xft (degrees, not a distance unit) to the nearest 0.1 degree.
    """

    trail_id: str
    name: str
    resort_name: str
    state: State
    season_passes: list[Season_Pass]
    gladed: bool
    ungroomed: bool
    hazardous: bool
    length: int | None
    difficulty: float | None
    max_slope: float | None
    average_slope: float | None
    steepest_100ft: float | None
    steepest_150ft: float | None
    steepest_300ft: float | None
    steepest_500ft: float | None
    steepest_1320ft: float | None
    steepest_2640ft: float | None
    steepest_5280ft: float | None


def list_trails(
    db_path: str = DATABASE_PATH,
    state: State | None = None,
    region: Region | None = None,
    season_pass: Season_Pass | None = None,
    sort: str = "difficulty",
    limit: int | None = None,
    offset: int = 0,
) -> tuple[list[TrailSummary], int]:
    """
    Returns trail summaries (joined with resort name/state) for trails
    matching the given region/state filter (state takes priority when both
    are given) and resort season pass, sorted descending by `sort`, and paginated.

    Returns (summaries, total_count), where total_count is the number of
    matches before pagination, for building pager UIs.
    """
    if sort not in VALID_SORT_FIELDS:
        sort = "difficulty"

    where_sql, params = name_and_location_where(
        "Trails", TrailTable.name, state, region, season_pass
    )

    with cursor(db_path=db_path) as cur:
        count_query = f"""
            SELECT COUNT(*)
            FROM Trails
            INNER JOIN Mountains
                ON Trails.{TrailTable.mountain_id} = Mountains.{MountainTable.mountain_id}
            WHERE {where_sql}
        """
        total_count = cur.execute(count_query, params).fetchone()[0]

        query = f"""
            SELECT
                Trails.{TrailTable.trail_id},
                Trails.{TrailTable.name},
                Mountains.{MountainTable.name} AS resort_name,
                Mountains.{MountainTable.state} AS resort_state,
                Mountains.{MountainTable.season_passes} AS resort_season_passes,
                Trails.{TrailTable.gladed},
                Trails.{TrailTable.ungroomed},
                Trails.{TrailTable.hazardous},
                Trails.{TrailTable.length},
                Trails.{TrailTable.difficulty},
                Trails.{TrailTable.max_slope},
                Trails.{TrailTable.average_slope},
                Trails.{TrailTable.steepest_100ft},
                Trails.{TrailTable.steepest_150ft},
                Trails.{TrailTable.steepest_300ft},
                Trails.{TrailTable.steepest_500ft},
                Trails.{TrailTable.steepest_1320ft},
                Trails.{TrailTable.steepest_2640ft},
                Trails.{TrailTable.steepest_5280ft}
            FROM Trails
            INNER JOIN Mountains
                ON Trails.{TrailTable.mountain_id} = Mountains.{MountainTable.mountain_id}
            WHERE {where_sql}
            ORDER BY Trails.{sort} DESC
            LIMIT ? OFFSET ?
        """
        query_params = [*params, -1 if limit is None else limit, offset]
        rows = cur.execute(query, query_params).fetchall()

    summaries = [
        TrailSummary(
            trail_id=row[TrailTable.trail_id],
            name=row[TrailTable.name],
            resort_name=row["resort_name"],
            state=State(row["resort_state"]),
            season_passes=parse_season_passes(row["resort_season_passes"]),
            gladed=bool(row[TrailTable.gladed]),
            ungroomed=bool(row[TrailTable.ungroomed]),
            hazardous=bool(row[TrailTable.hazardous]),
            length=round_feet(meters_to_feet(row[TrailTable.length])),
            difficulty=round_degrees(row[TrailTable.difficulty]),
            max_slope=round_degrees(row[TrailTable.max_slope]),
            average_slope=round_degrees(row[TrailTable.average_slope]),
            steepest_100ft=round_degrees(row[TrailTable.steepest_100ft]),
            steepest_150ft=round_degrees(row[TrailTable.steepest_150ft]),
            steepest_300ft=round_degrees(row[TrailTable.steepest_300ft]),
            steepest_500ft=round_degrees(row[TrailTable.steepest_500ft]),
            steepest_1320ft=round_degrees(row[TrailTable.steepest_1320ft]),
            steepest_2640ft=round_degrees(row[TrailTable.steepest_2640ft]),
            steepest_5280ft=round_degrees(row[TrailTable.steepest_5280ft]),
        )
        for row in rows
    ]

    return summaries, total_count


@dataclass
class RatingDiscrepancy:
    """
    A trail whose SteepSeeker difficulty lands outside the tier its
    resort's official rating (OSM piste:difficulty) implies, for the
    management Bulk Operations page. `gap` is how many degrees the
    difficulty falls outside that tier's range (see difficulty_tier_bounds):
    0.0 for one exactly on the tier's upper edge, which trail_color already
    puts in the next tier up.
    """

    trail_id: str
    name: str
    resort_name: str
    state: State
    gladed: bool
    ungroomed: bool
    hazardous: bool
    difficulty: float
    difficulty_color: str
    official_rating: str
    official_color: str
    gap: float


def _tier_gap(difficulty: float, official_color: str) -> float:
    """Degrees `difficulty` lies outside official_color's tier range."""
    low, high = difficulty_tier_bounds(official_color)
    if difficulty < low:
        return low - difficulty
    if difficulty >= high:
        return difficulty - high
    return 0.0


def _officially_rated_trails(db_path: str) -> list[tuple]:
    """
    Every named, rated trail whose official rating (OSM piste:difficulty)
    maps to a tier, as (row, official_color) pairs -- what the rating
    comparisons below work from. Untagged and freeride trails are left out.
    """
    with cursor(db_path=db_path) as cur:
        rows = cur.execute(
            f"""
            SELECT
                Trails.{TrailTable.trail_id},
                Trails.{TrailTable.name},
                Mountains.{MountainTable.name} AS resort_name,
                Mountains.{MountainTable.state} AS resort_state,
                Trails.{TrailTable.gladed},
                Trails.{TrailTable.ungroomed},
                Trails.{TrailTable.hazardous},
                Trails.{TrailTable.difficulty},
                Trails.{TrailTable.official_rating}
            FROM Trails
            INNER JOIN Mountains
                ON Trails.{TrailTable.mountain_id} = Mountains.{MountainTable.mountain_id}
            WHERE Trails.{TrailTable.official_rating} IS NOT NULL
                AND Trails.{TrailTable.difficulty} IS NOT NULL
                AND TRIM(Trails.{TrailTable.name}) != ''
            """
        ).fetchall()

    rated = []
    for row in rows:
        official_color = official_rating_color(row[TrailTable.official_rating])
        if official_color is not None:
            rated.append((row, official_color))
    return rated


def rating_tier_agreement(db_path: str = DATABASE_PATH) -> dict[int, int]:
    """
    How many trails' SteepSeeker tier (trail_color) is 0, 1, 2 or 3+ tiers
    away from their official rating's tier, keyed by that distance (3
    counts anything 3 or more apart; green vs gold, 4 apart, would land
    there). Same trails as rating_discrepancies considers.
    """
    counts = dict.fromkeys(range(4), 0)
    for row, official_color in _officially_rated_trails(db_path):
        distance = abs(
            DIFFICULTY_TIERS.index(trail_color(row[TrailTable.difficulty]))
            - DIFFICULTY_TIERS.index(official_color)
        )
        counts[min(distance, 3)] += 1
    return counts


def rating_discrepancies(
    db_path: str = DATABASE_PATH, limit: int | None = None, offset: int = 0
) -> tuple[list[RatingDiscrepancy], int]:
    """
    Named trails whose SteepSeeker difficulty disagrees with their official
    rating's tier, biggest disagreement (gap, in degrees) first, paginated.
    Trails with no official rating, or one with no tier (freeride), are
    left out. Returns (discrepancies, total_count) like list_trails.

    Computed in Python over every rated trail rather than in SQL, since the
    tier bounds come from DIFFICULTY_CONSTANTS -- one query over ~20k rows.
    """
    discrepancies = []
    for row, official_color in _officially_rated_trails(db_path):
        difficulty = row[TrailTable.difficulty]
        # by tier, not gap > 0: a difficulty exactly on its official tier's
        # upper edge (16.0 for green) is already the next tier up, 0 degrees out
        difficulty_color = trail_color(difficulty)
        if difficulty_color == official_color:
            continue
        gap = _tier_gap(difficulty, official_color)
        discrepancies.append(
            RatingDiscrepancy(
                trail_id=row[TrailTable.trail_id],
                name=row[TrailTable.name],
                resort_name=row["resort_name"],
                state=State(row["resort_state"]),
                gladed=bool(row[TrailTable.gladed]),
                ungroomed=bool(row[TrailTable.ungroomed]),
                hazardous=bool(row[TrailTable.hazardous]),
                difficulty=round_degrees(difficulty),
                difficulty_color=difficulty_color,
                official_rating=row[TrailTable.official_rating].strip().capitalize(),
                official_color=official_color,
                gap=round_degrees(gap),
            )
        )

    # biggest gap first; ties broken by resort then trail name so the
    # pages are stable
    discrepancies.sort(key=lambda d: (-d.gap, d.resort_name, d.name))
    end = None if limit is None else offset + limit
    return discrepancies[offset:end], len(discrepancies)
