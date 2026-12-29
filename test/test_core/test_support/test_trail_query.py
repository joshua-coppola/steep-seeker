import pytest

from core.datamodels.region import Region
from core.datamodels.season_pass import Season_Pass
from core.datamodels.state import State
from core.support.trail_query import (
    list_trails,
    rating_discrepancies,
    rating_tier_agreement,
)


@pytest.fixture
def seeded_db_path(mountain_factory, trail_factory, db_path):
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={
            "1-a": trail_factory(
                trail_id="1-a",
                mountain_id="1",
                name="Trail A",
                difficulty=80,
                length=500,
                max_slope=45,
                average_slope=30,
            ),
            "1-b": trail_factory(
                trail_id="1-b",
                mountain_id="1",
                name="Trail B",
                difficulty=20,
                length=100,
                max_slope=15,
                average_slope=10,
            ),
            "1-unnamed": trail_factory(
                trail_id="1-unnamed",
                mountain_id="1",
                name="",
                difficulty=99,
                length=50,
            ),
        },
        lifts={},
    ).to_db(db_path)
    mountain_factory(
        mountain_id="2",
        name="Alta",
        state=State.UTAH,
        trails={
            "2-c": trail_factory(
                trail_id="2-c",
                mountain_id="2",
                name="Trail C",
                difficulty=95,
                length=1000,
                max_slope=50,
                average_slope=35,
            ),
        },
        lifts={},
    ).to_db(db_path)

    return db_path


def test_list_trails_returns_all_named_trails_by_default(seeded_db_path):
    summaries, total_count = list_trails(db_path=seeded_db_path)

    assert total_count == 3
    assert {s.name for s in summaries} == {"Trail A", "Trail B", "Trail C"}


def test_list_trails_excludes_unnamed_trails(seeded_db_path):
    summaries, _ = list_trails(db_path=seeded_db_path)

    assert "" not in {s.name for s in summaries}


def test_list_trails_filters_by_region(seeded_db_path):
    summaries, total_count = list_trails(db_path=seeded_db_path, region=Region.WEST)

    assert total_count == 1
    assert summaries[0].name == "Trail C"


def test_list_trails_filters_by_state(seeded_db_path):
    summaries, total_count = list_trails(db_path=seeded_db_path, state=State.VERMONT)

    assert total_count == 2
    assert {s.name for s in summaries} == {"Trail A", "Trail B"}


def test_list_trails_sorts_by_difficulty_desc(seeded_db_path):
    summaries, _ = list_trails(db_path=seeded_db_path, sort="difficulty")

    assert [s.name for s in summaries] == ["Trail C", "Trail A", "Trail B"]


def test_list_trails_sorts_by_length_desc(seeded_db_path):
    summaries, _ = list_trails(db_path=seeded_db_path, sort="length")

    assert [s.name for s in summaries] == ["Trail C", "Trail A", "Trail B"]


def test_list_trails_paginates(seeded_db_path):
    summaries, total_count = list_trails(
        db_path=seeded_db_path, sort="difficulty", limit=1, offset=1
    )

    assert total_count == 3
    assert [s.name for s in summaries] == ["Trail A"]


def test_list_trails_includes_resort_name_and_state(seeded_db_path):
    summaries, _ = list_trails(db_path=seeded_db_path, state=State.UTAH)

    assert summaries[0].resort_name == "Alta"
    assert summaries[0].state == State.UTAH


def test_list_trails_includes_resort_season_passes(seeded_db_path):
    summaries, _ = list_trails(db_path=seeded_db_path, state=State.UTAH)

    assert summaries[0].season_passes == [Season_Pass.EPIC, Season_Pass.IKON]


def test_list_trails_length_converted_to_feet(seeded_db_path):
    summaries, _ = list_trails(db_path=seeded_db_path, state=State.UTAH)

    assert summaries[0].length == round(1000 * 3.28084)


def test_list_trails_includes_max_and_average_slope(seeded_db_path):
    summaries, _ = list_trails(db_path=seeded_db_path, state=State.UTAH)

    assert summaries[0].max_slope == 50
    assert summaries[0].average_slope == 35


def test_list_trails_includes_gladed_ungroomed_hazardous(
    mountain_factory, trail_factory, db_path
):
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        trails={
            "t1": trail_factory(
                trail_id="t1",
                mountain_id="1",
                name="Cliffs",
                gladed=False,
                ungroomed=True,
                hazardous=True,
            ),
        },
    ).to_db(db_path)

    summary = list_trails(db_path=db_path)[0][0]

    assert (summary.gladed, summary.ungroomed, summary.hazardous) == (False, True, True)


@pytest.fixture
def discrepancy_db_path(db_path, mountain_factory, trail_factory):
    trails = {
        # agrees: 20 is in the blue tier [16, 26)
        "w1": trail_factory(
            trail_id="w1",
            name="Agrees",
            difficulty=20.0,
            official_rating="intermediate",
        ),
        # 10 below the double-black tier's 36 floor
        "w2": trail_factory(
            trail_id="w2", name="Soft Expert", difficulty=26.0, official_rating="expert"
        ),
        # 4 above the green tier's 16 ceiling
        "w3": trail_factory(
            trail_id="w3", name="Steep Easy", difficulty=20.0, official_rating="easy"
        ),
        # no tier to compare against
        "w4": trail_factory(
            trail_id="w4", name="Freeride", difficulty=50.0, official_rating="freeride"
        ),
        "w5": trail_factory(
            trail_id="w5", name="Untagged", difficulty=50.0, official_rating=None
        ),
        "w6": trail_factory(
            trail_id="w6", name="", difficulty=50.0, official_rating="easy"
        ),
    }
    mountain_factory(
        mountain_id="1", name="Bolton Valley", state=State.VERMONT, trails=trails
    ).to_db(db_path)
    return db_path


def test_rating_discrepancies_orders_by_gap_and_skips_agreeing_and_untiered(
    discrepancy_db_path,
):
    discrepancies, total = rating_discrepancies(discrepancy_db_path)

    assert total == 2
    assert [(d.name, d.gap) for d in discrepancies] == [
        ("Soft Expert", 10.0),
        ("Steep Easy", 4.0),
    ]
    first = discrepancies[0]
    assert (first.difficulty_color, first.official_color) == ("black", "red")
    assert first.official_rating == "Expert"
    assert (first.resort_name, first.state) == ("Bolton Valley", State.VERMONT)


def test_rating_discrepancies_paginates(discrepancy_db_path):
    discrepancies, total = rating_discrepancies(discrepancy_db_path, limit=1, offset=1)

    assert total == 2
    assert [d.name for d in discrepancies] == ["Steep Easy"]


def test_rating_discrepancies_includes_difficulty_on_tier_upper_edge(
    db_path, mountain_factory, trail_factory
):
    # 16.0 is already blue (trail_color's tiers are [low, high)), so it
    # disagrees with "easy" even though it's 0 degrees past green's edge
    trail = trail_factory(
        trail_id="w1", name="Edge", difficulty=16.0, official_rating="easy"
    )
    mountain_factory(mountain_id="1", trails={"w1": trail}).to_db(db_path)

    discrepancies, total = rating_discrepancies(db_path)

    assert total == 1
    assert (discrepancies[0].gap, discrepancies[0].difficulty_color) == (
        0.0,
        "royalblue",
    )


def test_rating_tier_agreement_counts_tiers_apart(
    discrepancy_db_path, db_path, mountain_factory, trail_factory
):
    # discrepancy_db_path: Agrees (0 apart), Soft Expert (black vs red, 1),
    # Steep Easy (blue vs green, 1); freeride/untagged/unnamed left out
    far = trail_factory(
        trail_id="w9", name="Far", difficulty=40.0, official_rating="novice"
    )
    mountain_factory(
        mountain_id="2", name="Alta", state=State.UTAH, trails={"w9": far}
    ).to_db(db_path)

    assert rating_tier_agreement(discrepancy_db_path) == {0: 1, 1: 2, 2: 0, 3: 1}
