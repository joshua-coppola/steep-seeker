from types import SimpleNamespace

import pytest
from shapely import LineString, MultiLineString, Point, Polygon

from core.datamodels.season_pass import Season_Pass
from core.datamodels.state import State
from core.web.app import create_app
from core.web.management_app import create_management_app
from core.web.routes import (
    _compare_stat,
    _lift_feature,
    _lift_type_label,
    _orientation,
    _rank,
    _resolve_compare_label,
    _sorted_trails_and_lifts,
    _trail_features,
    inline_ad_slots,
)


@pytest.fixture
def client(db_path):
    app = create_app(db_path=db_path)
    app.testing = True
    return app.test_client()


def test_index_returns_ok(client):
    response = client.get("/")

    assert response.status_code == 200
    assert b"Steep Seeker" in response.data


def test_about_returns_ok(client):
    response = client.get("/about")

    assert response.status_code == 200
    assert b"About" in response.data


def test_privacy_policy_returns_ok(client):
    response = client.get("/privacy-policy")

    assert response.status_code == 200
    assert b"Privacy Policy" in response.data


def _trails(trail_factory, mountain_id, count):
    return {
        f"{mountain_id}-t{i}": trail_factory(
            trail_id=f"{mountain_id}-t{i}", mountain_id=mountain_id
        )
        for i in range(count)
    }


@pytest.fixture
def seeded_client(client, db_path, mountain_factory, trail_factory):
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        difficulty=40,
        beginner_friendliness=1,
        trails=_trails(trail_factory, "1", 3),
        lifts={},
    ).to_db(db_path)
    mountain_factory(
        mountain_id="2",
        name="Killington",
        state=State.VERMONT,
        difficulty=70,
        beginner_friendliness=2,
        trails=_trails(trail_factory, "2", 10),
        lifts={},
    ).to_db(db_path)
    mountain_factory(
        mountain_id="3",
        name="Alta",
        state=State.UTAH,
        difficulty=90,
        beginner_friendliness=5,
        trails=_trails(trail_factory, "3", 5),
        lifts={},
    ).to_db(db_path)

    return client


def test_random_mountain_redirects_to_interactive_map(seeded_client):
    response = seeded_client.get("/random-mountain")

    assert response.status_code == 302
    valid_targets = {
        "/interactive-map/VT/Bolton%20Valley",
        "/interactive-map/VT/Killington",
        "/interactive-map/UT/Alta",
    }
    assert response.headers["Location"] in valid_targets


def test_sitemap_returns_xml(seeded_client):
    response = seeded_client.get("/sitemap.xml")

    assert response.status_code == 200
    assert response.mimetype == "text/xml"
    body = response.data.decode()
    assert "<urlset" in body
    assert "https://steepseeker.com/search" in body
    assert "https://steepseeker.com/explore-map" in body
    assert "https://steepseeker.com/trail-rankings" in body
    assert "https://steepseeker.com/lift-rankings" in body
    # names are percent-encoded, matching the pages' canonical URLs
    assert "https://steepseeker.com/interactive-map/VT/Bolton%20Valley" in body
    assert "https://steepseeker.com/interactive-map/UT/Alta" in body
    # static maps canonicalize to the interactive map, so aren't listed
    assert "https://steepseeker.com/map/" not in body


def test_sitemap_escapes_names_for_xml(client, db_path, mountain_factory):
    mountain_factory(name="Smugglers' Notch & Co", state=State.VERMONT).to_db(db_path)

    body = client.get("/sitemap.xml").data.decode()

    # url_for leaves ' and & unencoded in a path, so XML-escaping has to
    assert "/VT/Smugglers&#39;%20Notch%20&amp;%20Co</loc>" in body


def test_pages_have_canonical_url_without_query_string(seeded_client):
    body = seeded_client.get("/trail-rankings?region=usa&page=2&sort=pitch").data

    assert b'<link rel="canonical" href="https://steepseeker.com/trail-rankings">' in (
        body
    )


def test_index_canonical_url(client):
    body = client.get("/").data

    assert b'<link rel="canonical" href="https://steepseeker.com/">' in body


def test_compare_has_no_canonical_url(seeded_client):
    body = seeded_client.get("/compare?m=Alta, UT&m=Killington, VT").data

    assert b'rel="canonical"' not in body


@pytest.mark.parametrize(
    "path",
    ["/about", "/search", "/rankings", "/trail-rankings", "/lift-rankings"],
)
def test_pages_have_their_own_meta_description(client, path):
    default = b"Standardized ski trail difficulty ratings, comparable across resorts."

    body = client.get(path).data

    assert b'<meta name="description" content="' in body
    assert default not in body


def test_explore_map_returns_ok_with_all_mountains(seeded_client):
    response = seeded_client.get("/explore-map")

    assert response.status_code == 200
    body = response.data.decode()
    assert "Bolton Valley" in body
    assert "Killington" in body
    assert "Alta" in body
    assert '"type": "FeatureCollection"' in body
    assert '"type": "Point"' in body


def test_explore_map_has_in_page_filters_and_pass_data(
    client, db_path, mountain_factory
):
    # explore.js filters the embedded mountains in the page, so each needs its
    # passes as data, and the sidebar applies without reloading
    mountain_factory(
        mountain_id="1",
        name="Collective Mountain",
        season_passes=[Season_Pass.MOUNTAIN_COLLECTIVE, Season_Pass.INDY],
    ).to_db(db_path)

    body = client.get("/explore-map").data.decode()

    assert '"passes": ["mountain_collective", "indy"]' in body
    assert 'data-apply="page"' in body
    assert 'id="match-count"' in body
    # the same sidebar ad slot as the search page
    assert 'id="ezoic-pub-ad-placeholder-124"' in body


def test_search_returns_all_mountains_by_default(seeded_client):
    response = seeded_client.get("/search")

    assert response.status_code == 200
    body = response.data.decode()
    assert "Bolton Valley" in body
    assert "Killington" in body
    assert "Alta" in body


def test_search_filters_by_name(seeded_client):
    response = seeded_client.get("/search?q=Kill")

    # just the results: the search box's suggestions list every mountain
    body = response.data.decode()
    results = body[body.index('<ul class="results">') :]
    assert "Killington" in results
    assert "Bolton Valley" not in results


def test_search_suggests_mountain_names_labeled_by_state(seeded_client):
    body = seeded_client.get("/search?q=Kill").data.decode()

    assert 'data-autocomplete="mountain-options"' in body
    # whatever's typed, every mountain is still suggested
    assert '{"detail": "VT", "name": "Bolton Valley", "value": "Bolton Valley"}' in body
    assert '{"detail": "UT", "name": "Alta", "value": "Alta"}' in body


def test_search_suggestions_follow_the_sidebar_filters(seeded_client):
    body = seeded_client.get("/search?state=UT").data.decode()

    assert '"name": "Alta"' in body
    assert '"name": "Killington"' not in body


def test_search_filters_by_state(seeded_client):
    response = seeded_client.get("/search?location=UT")

    body = response.data.decode()
    assert "Alta" in body
    assert "Killington" not in body


def test_search_filters_by_state_param(seeded_client):
    # filters.js sends state=; location= (above) is the old name, still read
    response = seeded_client.get("/search?state=UT")

    body = response.data.decode()
    assert "Alta" in body
    assert "Killington" not in body


def test_search_filters_by_region(seeded_client):
    response = seeded_client.get("/search?region=northeast")

    body = response.data.decode()
    assert "Bolton Valley" in body
    assert "Killington" in body
    assert "Alta" not in body


def test_search_state_overrides_region(seeded_client):
    # same rule as the rankings pages: a state, when given, wins over region
    response = seeded_client.get("/search?region=northeast&location=UT")

    body = response.data.decode()
    assert "Alta" in body
    assert "Killington" not in body


@pytest.mark.parametrize("path", ["/search", "/rankings"])
def test_filters_by_vertical(client, db_path, mountain_factory, path):
    # both pages share the filters sidebar; vertmin/vertmax are feet
    # (vertical is stored in meters: 100m is ~328ft, 500m is ~1640ft)
    mountain_factory(mountain_id="1", name="Small Hill", vertical=100).to_db(db_path)
    mountain_factory(
        mountain_id="2", name="Big Mountain", vertical=500, lifts={}
    ).to_db(db_path)

    body = client.get(f"{path}?vertmin=1000&vertmax=Infinity").data.decode()

    assert "Big Mountain" in body
    assert "Small Hill" not in body


def test_search_filters_by_season_pass(client, db_path, mountain_factory):
    mountain_factory(
        mountain_id="1", name="Epic Mountain", season_passes=[Season_Pass.EPIC]
    ).to_db(db_path)
    mountain_factory(
        mountain_id="2",
        name="Collective Mountain",
        season_passes=[Season_Pass.MOUNTAIN_COLLECTIVE],
        lifts={},
    ).to_db(db_path)

    response = client.get("/search?pass=mountain_collective")

    body = response.data.decode()
    assert "Collective Mountain" in body
    assert "Epic Mountain" not in body


def test_search_invalid_season_pass_returns_no_results(seeded_client):
    response = seeded_client.get("/search?pass=nonexistent")

    assert response.status_code == 200
    body = response.data.decode()
    assert "Bolton Valley" not in body
    assert "Killington" not in body
    assert "Alta" not in body


def test_search_invalid_state_returns_no_results(seeded_client):
    # an unparseable location should match nothing, not silently show
    # every mountain the way a missing/empty location does
    response = seeded_client.get("/search?location=Nonexistent")

    assert response.status_code == 200
    body = response.data.decode()
    assert "Bolton Valley" not in body
    assert "Killington" not in body
    assert "Alta" not in body


def test_search_paginates(seeded_client):
    response = seeded_client.get("/search?limit=1&sort=name&order=asc")

    body = response.data.decode()
    results = body[body.index('<ul class="results">') :]
    assert "Alta" in results
    assert "Bolton Valley" not in results
    assert "Next Page" in body


def test_search_accepts_infinity_trailsmax(seeded_client):
    # search.js sends trailsmax=Infinity when its slider's upper handle is
    # maxed out, meaning "no limit"
    response = seeded_client.get("/search?trailsmax=Infinity")

    assert response.status_code == 200
    body = response.data.decode()
    assert "Bolton Valley" in body
    assert "Killington" in body
    assert "Alta" in body


@pytest.mark.parametrize(
    "path",
    [
        "/search?page=abc",
        "/search?limit=&diffmin=x",
        "/search?page=-5",
        "/trail-rankings?page=abc&limit=nan",
        "/lift-rankings?page=-3",
    ],
)
def test_list_pages_tolerate_junk_pagination_params(seeded_client, path):
    # bad query params should fall back to defaults, not 500
    assert seeded_client.get(path).status_code == 200


@pytest.mark.parametrize(
    "result_count, expected",
    [
        (0, {}),
        (9, {}),
        (10, {5: 111}),
        (15, {7: 111}),
        (20, {10: 111}),
        (21, {10: 111, 20: 112}),
        (30, {10: 111, 20: 112}),
        (50, {10: 111, 20: 112, 30: 113, 40: 114}),
    ],
)
def test_inline_ad_slots(result_count, expected):
    assert inline_ad_slots(result_count) == expected


@pytest.mark.parametrize(
    "result_count, expected",
    [
        (25, {}),
        (26, {13: 111}),
        (50, {25: 111}),
        (51, {50: 111}),
        (150, {50: 111, 100: 112}),
        (500, {50: 111, 100: 112, 150: 113, 200: 114}),
    ],
)
def test_inline_ad_slots_mountain_rankings(result_count, expected):
    # rankings.jinja's thresholds: more than 25 results, then every 50
    assert inline_ad_slots(result_count, 26, 50, 50) == expected


def test_rankings_defaults_to_difficulty_desc(seeded_client):
    response = seeded_client.get("/rankings")

    assert response.status_code == 200
    body = response.data.decode()
    assert body.index("Alta") < body.index("Killington") < body.index("Bolton Valley")


def test_rankings_filters_by_region(seeded_client):
    response = seeded_client.get("/rankings?region=northeast")

    body = response.data.decode()
    assert "Bolton Valley" in body
    assert "Killington" in body
    assert "Alta" not in body


def test_rankings_filters_by_state(seeded_client):
    response = seeded_client.get("/rankings?state=UT")

    body = response.data.decode()
    assert "Alta" in body
    assert "Killington" not in body


def test_rankings_invalid_state_returns_no_results(seeded_client):
    response = seeded_client.get("/rankings?state=Nonexistent")

    assert response.status_code == 200
    body = response.data.decode()
    assert "Bolton Valley" not in body
    assert "Killington" not in body
    assert "Alta" not in body


def test_rankings_filters_by_difficulty(seeded_client):
    # the filters sidebar (filters.js) is shared with search, so rankings
    # takes the same difficulty/trail count params
    response = seeded_client.get("/rankings?diffmin=60&diffmax=100")

    body = response.data.decode()
    assert "Killington" in body
    assert "Alta" in body
    assert "Bolton Valley" not in body


def test_rankings_filters_by_trail_count(seeded_client):
    response = seeded_client.get("/rankings?trailsmin=4&trailsmax=8")

    body = response.data.decode()
    assert "Alta" in body
    assert "Killington" not in body
    assert "Bolton Valley" not in body


def test_rankings_sort_links_keep_filters(seeded_client):
    response = seeded_client.get(
        "/rankings?region=northeast&sort=difficulty&order=desc"
    )

    body = response.data.decode()
    # the inactive sort starts descending; the active one flips its order
    # (autoescaped, so the links' &s are &amp; in the HTML)
    assert "region=northeast&amp;sort=beginner&amp;order=desc" in body
    assert "region=northeast&amp;sort=difficulty&amp;order=asc" in body


def test_rankings_invalid_sort_falls_back_to_difficulty(seeded_client):
    response = seeded_client.get("/rankings?sort=bogus")

    assert response.status_code == 200
    body = response.data.decode()
    assert body.index("Alta") < body.index("Killington") < body.index("Bolton Valley")


def test_rankings_beginner_sort(seeded_client):
    # order=desc on beginner friendliness means friendliest first, i.e.
    # the lowest raw beginner_friendliness (highest 30 - raw)
    response = seeded_client.get("/rankings?sort=beginner&order=desc")

    assert response.status_code == 200
    body = response.data.decode()
    assert body.index("Bolton Valley") < body.index("Killington") < body.index("Alta")


@pytest.fixture
def ranked_client(client, db_path, mountain_factory, trail_factory, lift_factory):
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={
            "1-a": trail_factory(
                trail_id="1-a", mountain_id="1", name="Trail A", difficulty=80
            ),
        },
        lifts={
            "1-a": lift_factory(
                lift_id="1-a",
                mountain_id="1",
                name="Lift A",
                vertical=500,
                length=2000,
                average_slope=25,
                capacity=3000,
                heating=True,
            ),
        },
    ).to_db(db_path)
    mountain_factory(
        mountain_id="2",
        name="Alta",
        state=State.UTAH,
        trails={
            "2-b": trail_factory(
                trail_id="2-b", mountain_id="2", name="Trail B", difficulty=95
            ),
        },
        lifts={
            "2-b": lift_factory(
                lift_id="2-b",
                mountain_id="2",
                name="Lift B",
                vertical=800,
                length=2500,
                average_slope=20,
                capacity=1200,
                heating=False,
            ),
        },
    ).to_db(db_path)

    return client


def test_trail_rankings_shows_hazardous_icon(
    client, db_path, mountain_factory, trail_factory
):
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        trails={
            "t1": trail_factory(
                trail_id="t1", mountain_id="1", name="Cliffs", hazardous=True
            ),
        },
    ).to_db(db_path)

    body = client.get("/trail-rankings").data.decode()

    # once beside the name in the table, once in the phone cards, and once
    # in the legend
    assert body.count('<span class="icon hazardous"></span>') == 3


def test_trail_rankings_defaults_to_difficulty_desc(ranked_client):
    response = ranked_client.get("/trail-rankings")

    assert response.status_code == 200
    body = response.data.decode()
    assert body.index("Trail B") < body.index("Trail A")


def test_trail_rankings_filters_by_state(ranked_client):
    response = ranked_client.get("/trail-rankings?state=UT")

    body = response.data.decode()
    assert "Trail B" in body
    assert "Trail A" not in body


@pytest.fixture
def pass_client(client, db_path, mountain_factory, trail_factory, lift_factory):
    # one Epic resort and one Indy resort, each with a trail and a lift
    for mountain_id, name, season_pass in (
        ("1", "Epic Resort", Season_Pass.EPIC),
        ("2", "Indy Resort", Season_Pass.INDY),
    ):
        mountain_factory(
            mountain_id=mountain_id,
            name=name,
            season_passes=[season_pass],
            trails={
                f"t{mountain_id}": trail_factory(
                    trail_id=f"t{mountain_id}",
                    mountain_id=mountain_id,
                    name=f"{name} Trail",
                )
            },
            lifts={
                f"l{mountain_id}": lift_factory(
                    lift_id=f"l{mountain_id}",
                    mountain_id=mountain_id,
                    name=f"{name} Lift",
                )
            },
        ).to_db(db_path)
    return client


@pytest.mark.parametrize("path", ["/trail-rankings", "/lift-rankings"])
def test_trail_and_lift_rankings_filter_by_season_pass(pass_client, path):
    # the shared filters sidebar's pass filter, applied by the resort
    body = pass_client.get(f"{path}?pass=indy").data.decode()

    assert "Indy Resort" in body
    assert "Epic Resort" not in body


@pytest.mark.parametrize("path", ["/trail-rankings", "/lift-rankings"])
def test_trail_and_lift_rankings_invalid_pass_returns_no_results(pass_client, path):
    body = pass_client.get(f"{path}?pass=nonexistent").data.decode()

    assert "Indy Resort" not in body
    assert "Epic Resort" not in body


@pytest.mark.parametrize("path", ["/trail-rankings", "/lift-rankings"])
def test_trail_and_lift_rankings_sort_links_keep_filters(pass_client, path):
    body = pass_client.get(
        f"{path}?region=west&pass=indy&sort=length&page=2"
    ).data.decode()

    # sort links start from the current filters, minus page and sort
    # (autoescaped, so the links' &s are &amp; in the HTML)
    assert f'href="{path}?region=west&amp;pass=indy&amp;sort=' in body
    assert "page=2&amp;sort=" not in body


@pytest.mark.parametrize("path", ["/trail-rankings", "/lift-rankings"])
def test_trail_and_lift_rankings_sidebar_has_location_and_pass_only(pass_client, path):
    body = pass_client.get(path).data.decode()

    assert (
        '<form id="filters" class="collapsible" data-groups="location,season_pass">'
        in body
    )


def test_trail_rankings_invalid_state_returns_no_results(ranked_client):
    response = ranked_client.get("/trail-rankings?state=Nonexistent")

    assert response.status_code == 200
    body = response.data.decode()
    assert "Trail A" not in body
    assert "Trail B" not in body


def test_lift_rankings_defaults_to_vertical_desc(ranked_client):
    response = ranked_client.get("/lift-rankings")

    assert response.status_code == 200
    body = response.data.decode()
    assert body.index("Lift B") < body.index("Lift A")


def test_lift_rankings_sorts_by_average_slope(ranked_client):
    response = ranked_client.get("/lift-rankings?sort=average_slope")

    assert response.status_code == 200
    body = response.data.decode()
    assert body.index("Lift A") < body.index("Lift B")


def test_lift_rankings_shows_capacity(ranked_client):
    body = ranked_client.get("/lift-rankings").data.decode()

    assert "Capacity" in body
    # bubble/detachable/heating have no columns (or sort options) of their
    # own; the lift icons after each name show them instead
    for column in ("Bubble", "Detachable", "Heating"):
        assert f">{column}</a>" not in body
        assert f"<td>{column}</td>" not in body
        assert f"sort={column.lower()}" not in body
    assert (
        '3000<span class="small-spacer"></span><span class="icon person"></span>/hr'
        in body
    )


def test_lift_rankings_shows_lift_icons(ranked_client):
    # Lift A is a heated quad, Lift B a plain quad; each layout (desktop
    # table, phone cards) shows them, so each icon appears twice per lift.
    # Counted by their titles, which the legend's samples don't have
    body = ranked_client.get("/lift-rankings").data.decode()

    assert body.count('title="Quad chair"') == 4
    assert body.count('title="Heated"') == 2
    assert 'title="Express (detachable)"' not in body


def test_lift_rankings_shows_lift_icon_legend(ranked_client):
    body = ranked_client.get("/lift-rankings").data.decode()
    legend = body[body.index('<div class="legend lift-legend">') :]
    legend = legend[: legend.index("</div>")]

    for icon, label in [
        ("quad_chair", "Chairlift"),
        ("quad_bubble_chair", "Bubble Chairlift"),
        ("gondola", "Gondola/<wbr>Tram"),
        ("surface_lift", "Surface Lift"),
        ("heated", "Heated"),
        ("express", "Express"),
    ]:
        assert f'src="/icons/{icon}.svg"' in legend
        assert f"<span>{label}</span>" in legend


def test_lift_rankings_sorts_by_capacity(ranked_client):
    # Lift A has the higher capacity but lower vertical, so this is the
    # reverse of the default vertical order
    body = ranked_client.get("/lift-rankings?sort=capacity").data.decode()

    assert body.index("Lift A") < body.index("Lift B")


def test_lift_rankings_filters_by_region(ranked_client):
    response = ranked_client.get("/lift-rankings?region=west")

    body = response.data.decode()
    assert "Lift B" in body
    assert "Lift A" not in body


def test_lift_rankings_invalid_state_returns_no_results(ranked_client):
    response = ranked_client.get("/lift-rankings?state=Nonexistent")

    assert response.status_code == 200
    body = response.data.decode()
    assert "Lift A" not in body
    assert "Lift B" not in body


@pytest.fixture
def mapped_client(client, db_path, mountain_factory, trail_factory, lift_factory):
    line_trail = trail_factory(
        trail_id="line-1",
        mountain_id="1",
        name="Line Trail",
        area=False,
        geometry=LineString([[-72.0, 43.0, 1000], [-72.001, 43.001, 950]]),
        interior_geometry="",
        route=None,
        difficulty=25.0,
        steepest_100ft=20.0,
    )
    area_trail = trail_factory(
        trail_id="area-1",
        mountain_id="1",
        name="Area Trail",
        area=True,
        geometry=Polygon(
            [[0, 0, 100], [0, 1, 100], [1, 1, 50], [1, 0, 50], [0, 0, 100]]
        ),
        interior_geometry=LineString([[0.4, 0.4, 80], [0.6, 0.6, 70]]),
        route=LineString([[0, 1, 100], [0.5, 0.5, 75], [1, 0, 50]]),
        difficulty=30.0,
        steepest_100ft=25.0,
    )
    lift = lift_factory(
        lift_id="lift-1",
        mountain_id="1",
        name="Test Lift",
        geometry=LineString([[-72.0, 43.0, 1000], [-72.001, 43.001, 1100]]),
    )

    mountain_factory(
        mountain_id="1",
        name="TestMountain",
        state=State.VERMONT,
        direction="n",
        coordinates=Point(-72.0, 43.0),
        trails={"line-1": line_trail, "area-1": area_trail},
        lifts={"lift-1": lift},
    ).to_db(db_path)

    return client


def test_static_map_404_for_unknown_mountain(client):
    response = client.get("/map/VT/Nonexistent")

    assert response.status_code == 404


def test_static_map_404_for_invalid_state(client):
    response = client.get("/map/Nonexistent/Nonexistent")

    assert response.status_code == 404


def test_static_map_returns_ok(mapped_client):
    response = mapped_client.get("/map/VT/TestMountain")

    assert response.status_code == 200
    body = response.data.decode()
    assert "TestMountain" in body
    assert "Line Trail" in body
    assert "Area Trail" in body
    assert "Test Lift" in body
    assert "/maps/VT/TestMountain.svg" in body
    assert "/interactive-map/VT/TestMountain" in body


def test_static_map_canonicalizes_to_interactive_map(mapped_client):
    body = mapped_client.get("/map/VT/TestMountain").data.decode()

    assert (
        '<link rel="canonical" '
        'href="https://steepseeker.com/interactive-map/VT/TestMountain">'
    ) in body


def test_interactive_map_is_its_own_canonical(mapped_client):
    body = mapped_client.get("/interactive-map/VT/TestMountain?debug=true").data

    assert (
        b'<link rel="canonical" '
        b'href="https://steepseeker.com/interactive-map/VT/TestMountain">'
    ) in body


@pytest.mark.parametrize(
    "path", ["/map/VT/TestMountain", "/interactive-map/VT/TestMountain"]
)
def test_map_pages_describe_the_mountain(mapped_client, path):
    body = mapped_client.get(path).data.decode()

    # Area Trail (30.0) is the hardest, and advanced
    assert (
        '<meta name="description" content="TestMountain, VT trail map: 2 trails, 1 lift'
    ) in body
    assert "with the hardest run, Area Trail, rated Advanced." in body


def test_pages_default_to_logo_share_image(client):
    body = client.get("/about").data.decode()

    assert '<meta property="og:title" content="About Steep Seeker">' in body
    assert '<meta property="og:url" content="https://steepseeker.com/about">' in body
    assert (
        '<meta property="og:image" content="https://steepseeker.com/logo_large.png">'
    ) in body
    assert '<meta name="twitter:card" content="summary">' in body


@pytest.mark.parametrize(
    "path", ["/map/VT/TestMountain", "/interactive-map/VT/TestMountain"]
)
def test_map_pages_use_the_mountains_share_image(mapped_client, tmp_path, path):
    mapped_client.application.static_folder = str(tmp_path)
    (tmp_path / "share" / "VT").mkdir(parents=True)
    (tmp_path / "share" / "VT" / "TestMountain.png").write_bytes(b"")

    body = mapped_client.get(path).data.decode()

    assert (
        '<meta property="og:image" '
        'content="https://steepseeker.com/share/VT/TestMountain.png">'
    ) in body
    assert '<meta property="og:image:width" content="1200">' in body
    assert '<meta name="twitter:card" content="summary_large_image">' in body
    assert '<meta property="og:title" content="TestMountain - ' in body
    assert '<meta property="og:description" content="TestMountain, VT trail map' in body


def test_map_page_falls_back_to_logo_before_share_image_exists(mapped_client, tmp_path):
    mapped_client.application.static_folder = str(tmp_path)

    body = mapped_client.get("/interactive-map/VT/TestMountain").data.decode()

    assert (
        '<meta property="og:image" content="https://steepseeker.com/logo_large.png">'
    ) in body


def test_map_sidebar_shows_difficulty_distribution(mapped_client):
    # Line Trail (25.0) is intermediate and Area Trail (30.0) advanced
    body = mapped_client.get("/map/VT/TestMountain").data.decode()

    assert "Difficulty Distribution" in body
    assert 'title="1 Intermediate trail (50%)"' in body
    assert 'title="1 Advanced trail (50%)"' in body
    assert 'title="0 Expert trails (0%)"' in body


@pytest.mark.parametrize("factory", [create_app, create_management_app])
def test_apps_autoescape_jinja_templates(factory, db_path):
    # Flask only autoescapes .html-style templates by extension; ours are
    # .jinja, so each factory has to turn it on itself
    assert factory(db_path=db_path).jinja_env.autoescape is True


def test_interactive_map_geojson_url_survives_an_apostrophe(
    client, db_path, mountain_factory
):
    # the URL sits in a <script>, where an HTML entity (&#39;) wouldn't be
    # decoded and the map would fetch a path that doesn't exist
    mountain_factory(mountain_id="1", name="Cochran's", state=State.VERMONT).to_db(
        db_path
    )

    body = client.get("/interactive-map/VT/Cochran's").data.decode()

    assert 'fetch("/interactive-map/VT/Cochran\\u0027s/geojson")' in body


def test_interactive_map_404_for_unknown_mountain(client):
    response = client.get("/interactive-map/VT/Nonexistent")

    assert response.status_code == 404


def test_interactive_map_geojson_404_for_unknown_mountain(client):
    response = client.get("/interactive-map/VT/Nonexistent/geojson")

    assert response.status_code == 404


def test_map_sidebar_shows_lift_occupancy(
    client, db_path, mountain_factory, trail_factory, lift_factory
):
    mountain_factory(
        mountain_id="1",
        name="OccMountain",
        state=State.VERMONT,
        trails={"t1": trail_factory(trail_id="t1", mountain_id="1")},
        lifts={
            "double": lift_factory(
                lift_id="double", mountain_id="1", name="Double", occupancy=2
            ),
            "six": lift_factory(
                lift_id="six", mountain_id="1", name="Six Pack", occupancy=6
            ),
            "unknown": lift_factory(
                lift_id="unknown", mountain_id="1", name="Mystery", occupancy=None
            ),
        },
    ).to_db(db_path)

    body = client.get("/map/VT/OccMountain").data.decode()

    def lift_li(name):
        start = body.rindex("<li>", 0, body.index(f"<span>{name}"))
        return body[start : body.index("</li>", start)]

    # occupancy <= 2 repeats the person icon; > 2 shows the number beside one
    assert lift_li("Double").count('class="icon person"') == 2
    six = lift_li("Six Pack")
    assert six.count('class="icon person"') == 1
    assert "6<span" in six
    assert 'class="icon person"' not in lift_li("Mystery")

    # and the lift icons (templates/lift_icons.jinja) follow each name; a
    # chair of unknown size gets none
    assert 'src="/icons/double_chair.svg"' in lift_li("Double")
    assert 'src="/icons/six_pack_chair.svg"' in six
    assert "/icons/" not in lift_li("Mystery")


def test_interactive_map_returns_ok(mapped_client):
    response = mapped_client.get("/interactive-map/VT/TestMountain")

    assert response.status_code == 200
    body = response.data.decode()
    assert "TestMountain" in body
    assert "Line Trail" in body
    assert "Area Trail" in body
    assert "Test Lift" in body


def test_interactive_map_geojson_includes_area_route_feature(mapped_client):
    response = mapped_client.get("/interactive-map/VT/TestMountain/geojson")

    body = response.data.decode()
    assert "isRoute" in body
    assert "routeCoordinates" in body


def test_sorted_trails_and_lifts_includes_unnamed_trails_and_lifts(
    mountain_factory, trail_factory, lift_factory
):
    named_trail = trail_factory(trail_id="w1", name="Named Trail", difficulty=10.0)
    unnamed_trail = trail_factory(trail_id="w2", name="", difficulty=20.0)
    named_lift = lift_factory(lift_id="l1", name="Named Lift")
    unnamed_lift = lift_factory(lift_id="l2", name="")

    mountain = mountain_factory(
        trails={"w1": named_trail, "w2": unnamed_trail},
        lifts={"l1": named_lift, "l2": unnamed_lift},
    )

    trails, lifts = _sorted_trails_and_lifts(mountain)

    # sorted by difficulty descending -- the unnamed trail rates higher
    assert [t.trail_id for t in trails] == ["w2", "w1"]
    assert {lift.lift_id for lift in lifts} == {"l1", "l2"}


def test_trail_features_line_trail_has_single_linestring_feature(trail_factory):

    line_trail = trail_factory(
        area=False,
        geometry=LineString([[-72.0, 43.0, 1000], [-72.001, 43.001, 950]]),
        interior_geometry="",
        route=None,
    )

    features = _trail_features(line_trail, direction="n", debug_mode=False)

    assert len(features) == 1
    assert features[0]["geometry"]["type"] == "LineString"
    assert "routeCoordinates" not in features[0]["properties"]


def test_trail_features_always_structured_popup_data(trail_factory):
    line_trail = trail_factory(
        trail_id="w42",
        area=False,
        geometry=LineString([[-72.0, 43.0, 1000], [-72.001, 43.001, 950]]),
        interior_geometry="",
        route=None,
        gladed=True,
        ungroomed=False,
    )

    features = _trail_features(line_trail, direction="n", debug_mode=False)

    # popups are always sent as structured data -- interactive-map.js
    # builds the HTML (including, when editable, the tag-edit/delete
    # forms) lazily on the client, so no pre-rendered HTML or edit-query
    # ever crosses the wire from here
    properties = features[0]["properties"]
    assert "popupContent" not in properties
    assert properties["item_id"] == "w42"
    assert properties["popupData"]["gladed"] is True
    assert properties["popupData"]["ungroomed"] is False


def test_lift_feature_always_structured_popup_data(lift_factory):
    lift = lift_factory(
        lift_id="w99",
        geometry=LineString([[-72.0, 43.0, 1000], [-72.001, 43.001, 1100]]),
    )

    feature = _lift_feature(lift, direction="n", weather_modifier=0, debug_mode=False)

    properties = feature["properties"]
    assert "popupContent" not in properties
    assert properties["item_id"] == "w99"


def test_lift_feature_includes_lift_type(lift_factory):
    lift = lift_factory(
        lift_type="hike",
        geometry=LineString([[-72.0, 43.0, 1000], [-72.001, 43.001, 1100]]),
    )

    feature = _lift_feature(lift, direction="n", weather_modifier=0, debug_mode=False)

    assert feature["properties"]["lift_type"] == "hike"


def test_lift_feature_popup_shows_type(lift_factory):
    lift = lift_factory(
        lift_type="chair_lift",
        geometry=LineString([[-72.0, 43.0, 1000], [-72.001, 43.001, 1100]]),
    )

    feature = _lift_feature(lift, direction="n", weather_modifier=0, debug_mode=False)

    assert feature["properties"]["popupData"]["lift_type_label"] == "Chairlift"


def test_lift_feature_popup_includes_icons(lift_factory):
    # the popup's title shows the same badges as the sidebar (lift_icons.py)
    lift = lift_factory(
        lift_type="chair_lift",
        occupancy=4,
        bubble=True,
        heating=True,
        geometry=LineString([[-72.0, 43.0, 1000], [-72.001, 43.001, 1100]]),
    )

    feature = _lift_feature(lift, direction="n", weather_modifier=0, debug_mode=False)

    assert feature["properties"]["popupData"]["icons"] == [
        {"file": "quad_bubble_chair", "label": "Bubble quad chair", "kind": "chair"},
        {"file": "heated", "label": "Heated", "kind": "heated"},
    ]


def test_lift_feature_popup_shows_hike_type(lift_factory):
    lift = lift_factory(
        lift_type="hike",
        geometry=LineString([[-72.0, 43.0, 1000], [-72.001, 43.001, 1100]]),
    )

    feature = _lift_feature(lift, direction="n", weather_modifier=0, debug_mode=False)

    assert feature["properties"]["popupData"]["lift_type_label"] == "Hike-to Access"


class TestLiftTypeLabel:
    def test_known_types_use_mapped_label(self):
        assert _lift_type_label("t-bar") == "T-Bar"
        assert _lift_type_label("hike") == "Hike-to Access"

    def test_unknown_type_falls_back_to_titlecased_value(self):
        assert _lift_type_label("funicular") == "Funicular"
        assert _lift_type_label("some_new_tag") == "Some New Tag"


def test_trail_features_area_trail_with_route_adds_route_feature(trail_factory):
    area_trail = trail_factory(
        area=True,
        geometry=Polygon(
            [[0, 0, 100], [0, 1, 100], [1, 1, 50], [1, 0, 50], [0, 0, 100]]
        ),
        interior_geometry=LineString([[0.4, 0.4, 80], [0.6, 0.6, 70]]),
        route=LineString([[0, 1, 100], [0.5, 0.5, 75], [1, 0, 50]]),
    )

    features = _trail_features(area_trail, direction="n", debug_mode=False)

    assert len(features) == 2
    polygon_feature, route_feature = features
    assert polygon_feature["geometry"]["type"] == "Polygon"
    assert "routeCoordinates" in polygon_feature["properties"]
    assert route_feature["geometry"]["type"] == "LineString"
    assert route_feature["properties"]["isRoute"] is True
    # the route line reuses the polygon's own difficulty color, shown
    # partially transparent (see interactive-map.js's style())
    assert (
        route_feature["properties"]["color"] == polygon_feature["properties"]["color"]
    )
    assert "popupContent" not in route_feature["properties"]

    # the name label moves from the polygon's border onto the route line,
    # which reads much better as a text path
    assert "label" not in polygon_feature["properties"]
    assert route_feature["properties"]["label"] == area_trail.name

    # name identifies the trail for the elevation-profile title regardless
    # of which feature was clicked, unlike label (on-map text only)
    assert polygon_feature["properties"]["name"] == area_trail.name


def test_trail_features_route_feature_flags_multi_route_only(trail_factory):
    area_trail = trail_factory(
        area=True,
        geometry=Polygon(
            [[0, 0, 100], [0, 1, 100], [1, 1, 50], [1, 0, 50], [0, 0, 100]]
        ),
        interior_geometry=LineString([[0.4, 0.4, 80], [0.6, 0.6, 70]]),
        route=LineString([[0, 1, 100], [0.5, 0.5, 75], [1, 0, 50]]),
    )
    multi_route_trail = trail_factory(
        multi_route=True,
        geometry=MultiLineString(
            [
                [[0, 1, 100], [0.4, 0.5, 75], [1, 0, 50]],
                [[0, 1, 100], [0.6, 0.5, 75], [1, 0, 50]],
            ]
        ),
        route=LineString([[0, 1, 100], [0.4, 0.5, 75], [1, 0, 50]]),
    )

    area_route = _trail_features(area_trail, direction="n", debug_mode=False)[1]
    multi_route = _trail_features(multi_route_trail, direction="n", debug_mode=False)[1]

    # interactive-map.js draws only area routes; a multi-route one just
    # carries the label (see style())
    assert area_route["properties"]["multiRoute"] is False
    assert multi_route["properties"]["isRoute"] is True
    assert multi_route["properties"]["multiRoute"] is True


def test_trail_features_area_trail_without_route_has_single_feature(trail_factory):

    area_trail = trail_factory(
        area=True,
        geometry=Polygon(
            [[0, 0, 100], [0, 1, 100], [1, 1, 50], [1, 0, 50], [0, 0, 100]]
        ),
        interior_geometry=LineString([[0.4, 0.4, 80], [0.6, 0.6, 70]]),
        route=None,
    )

    features = _trail_features(area_trail, direction="n", debug_mode=False)

    assert len(features) == 1
    assert "routeCoordinates" not in features[0]["properties"]


def test_trail_features_popup_data_carries_raw_unescaped_name(trail_factory):
    """
    popupData is structured data, not pre-rendered HTML -- escaping now
    happens client-side, when interactive-map.js actually builds the
    popup (see its escapeHtml), not here.
    """
    line_trail = trail_factory(
        name="<img src=x onerror=alert(1)>",
        area=False,
        geometry=LineString([[-72.0, 43.0, 1000], [-72.001, 43.001, 950]]),
        interior_geometry="",
        route=None,
    )

    popup_data = _trail_features(line_trail, direction="n", debug_mode=False)[0][
        "properties"
    ]["popupData"]

    assert popup_data["name"] == "<img src=x onerror=alert(1)>"


def test_lift_feature_popup_data_carries_raw_unescaped_name(lift_factory):
    lift = lift_factory(
        name="<script>alert(1)</script>",
        geometry=LineString([[-72.0, 43.0, 1000], [-72.001, 43.001, 1100]]),
    )

    popup_data = _lift_feature(
        lift, direction="n", weather_modifier=0, debug_mode=False
    )["properties"]["popupData"]

    assert popup_data["name"] == "<script>alert(1)</script>"


@pytest.mark.parametrize("points", [[], [1.0]])
def test_orientation_handles_degenerate_lines(points):
    # fewer than two points has no bearing -- return 0, don't IndexError
    assert _orientation(points, points, is_area=False, direction="s") == 0


def test_compare_stat_notes_the_difference_on_the_better_side():
    higher = _compare_stat(30, 20.5, True, "{:.1f}°")
    assert (higher.better, higher.difference_side) == (0, 0)
    assert higher.difference == "+9.5°"

    lower = _compare_stat(30, 20.5, False, "{:.1f}°")
    assert (lower.better, lower.difference_side) == (1, 1)
    assert lower.difference == "\N{MINUS SIGN}9.5°"


def test_compare_stat_without_a_better_side_notes_it_on_the_larger():
    stat = _compare_stat(2, 5, None, "{:,}")
    assert stat.better is None
    assert (stat.difference_side, stat.difference) == (1, "+3")


def test_compare_stat_is_empty_on_a_tie_or_missing_value():
    assert _compare_stat(20, 20, True, "{:,}").difference is None
    assert _compare_stat(None, 20, True, "{:,}").better is None


def test_rank_is_one_based_and_ties_share_a_rank():
    assert _rank(50, [10, 50, 50, 70]) == 2


@pytest.fixture
def compare_client(client, db_path, mountain_factory, trail_factory):
    mountain_factory(
        mountain_id="1",
        name="Steep",
        state=State.UTAH,
        difficulty=40.0,
        beginner_friendliness=10.0,
        trails={
            "s1": trail_factory(
                trail_id="s1", mountain_id="1", name="Chute", difficulty=50.0
            ),
            "s2": trail_factory(
                trail_id="s2", mountain_id="1", name="Bowl", difficulty=35.0
            ),
            "s3": trail_factory(
                trail_id="s3", mountain_id="1", name="", difficulty=60.0
            ),
        },
    ).to_db(db_path)
    mountain_factory(
        mountain_id="2",
        name="Mellow",
        state=State.VERMONT,
        difficulty=20.0,
        beginner_friendliness=5.0,
        trails={
            "m1": trail_factory(
                trail_id="m1", mountain_id="2", name="Cruiser", difficulty=20.0
            ),
        },
    ).to_db(db_path)

    return client


def test_compare_without_mountains_shows_only_the_picker(compare_client):
    response = compare_client.get("/compare")

    assert response.status_code == 200
    body = response.data.decode()
    assert '{"detail": "VT", "name": "Mellow", "value": "Mellow, VT"}' in body
    assert "compare-stats" not in body
    assert '<meta name="robots" content="noindex">' in body


def test_compare_prefills_the_picker(compare_client):
    body = compare_client.get("/compare?m=Steep, UT").data.decode()

    assert 'value="Steep, UT"' in body
    assert "compare-stats" not in body


def test_compare_flags_an_unknown_mountain(compare_client):
    body = compare_client.get("/compare?m=Steep, UT&m=Nowhere, VT").data.decode()

    assert "No mountain matches &#34;Nowhere, VT&#34;" in body


def test_compare_escapes_typed_text(compare_client):
    body = compare_client.get('/compare?m=<script>x</script>"').data.decode()

    assert "<script>x</script>" not in body
    assert 'value="&lt;script&gt;x&lt;/script&gt;&#34;"' in body
    assert "compare-stats" not in body


def test_compare_bolds_the_better_values(compare_client):
    body = compare_client.get("/compare?m=Steep, UT&m=Mellow, VT").data.decode()

    assert "<title>\nSteep vs Mellow - Compare Ski Resorts\n</title>" in body
    # Steep is harder (40 vs 20); with Mellow's 5.0 stored beginner_friendliness
    # flipping to the friendlier display score, Mellow wins that row
    difficulty_row = body[
        body.index(">Difficulty<") : body.index(
            ">Beginner Friend\N{SOFT HYPHEN}liness<"
        )
    ]
    assert difficulty_row.index('class="better"') < difficulty_row.index("#2 of 2")
    beginner_row = body[
        body.index(">Beginner Friend\N{SOFT HYPHEN}liness<") : body.index(">Vertical<")
    ]
    assert beginner_row.index('class="better"') > beginner_row.index("#2 of 2")


def test_compare_hardest_trails_skip_unnamed_and_link_to_the_map(compare_client):
    body = compare_client.get("/compare?m=Steep, UT&m=Mellow, VT").data.decode()
    trails = body[body.index("Hardest Trails") :]

    assert "/interactive-map/UT/Steep?select=trail:s1" in trails
    assert "select=trail:s3" not in trails
    assert trails.index("Chute") < trails.index("Bowl")


def test_compare_distributions_share_one_scale(compare_client):
    body = compare_client.get("/compare?m=Steep, UT&m=Mellow, VT").data.decode()

    # Mellow's one trail (100% intermediate) sets the scale, so Steep's
    # 2-of-3 extreme trails (the unnamed one counts here) fill 2/3 of the
    # bar rather than all of it
    assert 'class="chart-bar bar-royalblue" style="width: 100.0%"' in body
    assert 'class="chart-bar bar-gold" style="width: 66.7%"' in body
    assert 'class="chart-bar bar-black" style="width: 33.3%"' in body


def test_map_sidebar_links_to_compare(mapped_client):
    body = mapped_client.get("/map/VT/TestMountain").data.decode()

    assert "/compare?m=TestMountain,+VT" in body


def test_compare_resolves_typed_text_matching_one_mountain(compare_client):
    # Enter without picking a suggestion: "stee" only matches Steep, UT
    response = compare_client.get("/compare?m=stee&m=Mellow, VT")

    assert response.status_code == 302
    assert response.headers["Location"] == "/compare?m=Steep,+UT&m=Mellow,+VT"


def test_compare_flags_typed_text_matching_several_mountains(compare_client):
    # "e" is in both "Steep, UT" and "Mellow, VT"
    body = compare_client.get("/compare?m=e&m=Mellow, VT").data.decode()

    assert "&#34;e&#34; matches 2 mountains; pick one from the suggestions" in body
    assert "compare-stats" not in body


def test_resolve_compare_label_prefers_a_whole_name_typed_out():
    def summary(name, state):
        return SimpleNamespace(name=name, state=state)

    alta = summary("Alta", State.UTAH)
    summaries = [alta, summary("Altamont", State.NEW_YORK)]

    assert _resolve_compare_label("alta", summaries) == (alta, 1)
    assert _resolve_compare_label("alt", summaries) == (None, 2)
    assert _resolve_compare_label("ALTA, ut", summaries) == (alta, 1)
