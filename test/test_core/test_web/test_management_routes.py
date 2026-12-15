import shutil

import pytest
from shapely import LineString

from core.connectors.osm_api import OSMFetchError
from core.datamodels.season_pass import Season_Pass
from core.datamodels.state import State
from core.osm import osm_processor
from core.support import mountain as mountain_module
from core.support.blacklist import add_to_blacklist, is_blacklisted
from core.support.mountain import Mountain
from core.support.utils import get_mountain_rating
from core.web import management_routes
from core.web.app import create_app
from core.web.management_app import create_management_app
from test.test_core.conftest import FakeElevation, FakeWeather


@pytest.fixture(autouse=True)
def share_images(monkeypatch):
    """
    Stubs out create_share_image for every test here (it would otherwise
    write real PNGs under the repo's static/share), recording the name of
    each mountain it was called for.
    """
    calls = []
    monkeypatch.setattr(
        management_routes,
        "create_share_image",
        lambda mountain, *a, **k: calls.append(mountain.name),
    )
    return calls


@pytest.fixture
def management_client(db_path):
    app = create_management_app(db_path=db_path)
    app.testing = True
    return app.test_client()


def test_public_app_does_not_expose_management_routes(db_path):
    app = create_app(db_path=db_path)
    app.testing = True
    client = app.test_client()

    response = client.get("/management-add-resort")

    assert response.status_code == 404


def test_management_app_serves_public_routes_too(management_client):
    response = management_client.get("/")

    assert response.status_code == 200
    assert b"Steep Seeker" in response.data


def test_management_nav_link_appears_on_every_page_in_management_app(
    management_client,
):
    response = management_client.get("/")

    body = response.data.decode()
    assert 'href="/management-add-resort"' in body


def test_management_nav_link_absent_from_public_app(db_path):
    app = create_app(db_path=db_path)
    app.testing = True
    client = app.test_client()

    response = client.get("/")

    body = response.data.decode()
    assert 'href="/management-add-resort"' not in body


def test_management_bulk_operations_page_renders(management_client):
    response = management_client.get("/management-bulk-operations")

    assert response.status_code == 200
    body = response.data.decode()
    assert "Recalibrate" in body
    # same shell / sidebar CSS as the other management pages
    assert '<div class="map-pane mountain-details">' in body
    # (asset_url appends a ?v= content hash to the stylesheet link)
    assert 'href="/management-edit-resort.css?v=' in body


def test_management_bulk_operations_recalibrate_reports_summary(
    management_client, db_path, mountain_factory, trail_factory, monkeypatch
):
    maps = {"map": 0, "thumbnail": 0}
    monkeypatch.setattr(
        management_routes,
        "create_map",
        lambda *a, **k: maps.__setitem__("map", maps["map"] + 1),
    )
    monkeypatch.setattr(
        management_routes,
        "create_thumbnail",
        lambda *a, **k: maps.__setitem__("thumbnail", maps["thumbnail"] + 1),
    )

    mountain_factory(
        mountain_id="a",
        name="Alpha",
        average_icy_days=10.0,
        average_rain=2.0,
        average_snow=200.0,
        trails={
            "w1": trail_factory(
                trail_id="w1",
                mountain_id="a",
                gladed=False,
                ungroomed=False,
                steepest_150ft=20.0,
                difficulty=99.0,
                length=200,
            )
        },
    ).to_db(db_path)
    mountain_factory(
        mountain_id="b",
        name="Beta",
        average_icy_days=90.0,
        average_rain=12.0,
        average_snow=10.0,
    ).to_db(db_path)

    response = management_client.post(
        "/management-bulk-operations", data={"action": "recalibrate"}
    )

    assert response.status_code == 200
    body = response.data.decode()
    assert "2 resorts" in body and "2 trails" in body
    assert "2 maps" in body

    # both resorts had their maps + thumbnails regenerated
    assert maps == {"map": 2, "thumbnail": 2}

    # Alpha holds the population-min weather -> modifier 0 -> difficulty == pitch
    updated = Mountain.from_db("a", db_path=db_path)
    assert updated.trails["w1"].difficulty == 20.0


def test_management_bulk_operations_refresh_all_runs_stats_refresh_on_every_resort(
    management_client, db_path, refresh_setup, mountain_factory, share_images
):
    # a second resort with no matching OSM file -- its stats_refresh can't
    # run, and is reported as a failure (with the reason) rather than
    # quietly counted as refreshed
    mountain_factory(mountain_id="2", name="No File", state=State.VERMONT).to_db(
        db_path
    )

    response = management_client.post(
        "/management-bulk-operations",
        data={"action": "bulk_refresh", "stats_refresh": "True"},
    )

    assert response.status_code == 200
    body = response.data.decode()
    assert "Refreshed 1 of 2 resorts" in body
    assert "No File, VT: Refresh failed: no local OSM file at" in body

    # Bolton Valley's local OSM file exists -> rebuilt from it
    bolton = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert len(bolton.trails) == 140  # 151 raw ways, 11 fold into 7 multi_route trails
    assert refresh_setup["calls"]["create_map"] == 1
    # re-rendered alongside the map, since it shows the same trails
    assert share_images == ["Bolton Valley"]


def test_management_bulk_operations_refresh_all_reports_failures_and_continues(
    management_client, db_path, refresh_setup, mountain_factory, monkeypatch
):
    mountain_factory(mountain_id="2", name="Broken", state=State.VERMONT).to_db(db_path)

    original = management_routes._apply_refresh

    def flaky(mountain, db_path, **kwargs):
        if mountain.name == "Broken":
            raise ValueError("boom")
        return original(mountain, db_path, **kwargs)

    monkeypatch.setattr(management_routes, "_apply_refresh", flaky)

    response = management_client.post(
        "/management-bulk-operations",
        data={"action": "bulk_refresh", "stats_refresh": "True"},
    )

    assert response.status_code == 200
    body = response.data.decode()
    assert "Refreshed 1 of 2 resorts" in body
    assert "Broken, VT: boom" in body

    # the other resort still got refreshed despite the failure
    bolton = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert len(bolton.trails) == 140  # 151 raw ways, 11 fold into 7 multi_route trails


def test_management_bulk_operations_refresh_all_no_options_is_a_noop(
    management_client, db_path, refresh_setup
):
    response = management_client.post(
        "/management-bulk-operations", data={"action": "bulk_refresh"}
    )

    assert response.status_code == 200
    assert "Refreshed 0 of 0 resorts" in response.data.decode()
    assert refresh_setup["calls"]["create_map"] == 0


def test_management_add_resort_lists_available_osm_files(
    management_client, tmp_path, monkeypatch
):
    osm_dir = tmp_path / "osm"
    (osm_dir / "VT").mkdir(parents=True)
    (osm_dir / "UT").mkdir(parents=True)
    (osm_dir / "VT" / "Test1.osm").write_text("")
    (osm_dir / "UT" / "Test2.osm").write_text("")
    monkeypatch.setattr(management_routes, "OSM_DIR", str(osm_dir))

    response = management_client.get("/management-add-resort")

    assert response.status_code == 200
    body = response.data.decode()
    assert "VT/Test1" in body
    assert "UT/Test2" in body


def test_management_add_resort_excludes_mountains_already_in_db(
    management_client, db_path, mountain_factory, tmp_path, monkeypatch
):
    osm_dir = tmp_path / "osm"
    (osm_dir / "VT").mkdir(parents=True)
    (osm_dir / "UT").mkdir(parents=True)
    (osm_dir / "VT" / "Test1.osm").write_text("")
    (osm_dir / "UT" / "Test2.osm").write_text("")
    monkeypatch.setattr(management_routes, "OSM_DIR", str(osm_dir))

    mountain_factory(mountain_id="1", name="Test1", state=State.VERMONT).to_db(db_path)

    response = management_client.get("/management-add-resort")

    body = response.data.decode()
    assert "VT/Test1" not in body
    assert "UT/Test2" in body


def test_management_add_resort_ingests_selected_file_and_redirects(
    management_client, db_path, tmp_path, monkeypatch
):
    monkeypatch.setattr(osm_processor, "Elevation", FakeElevation)
    monkeypatch.setattr(mountain_module, "Weather", FakeWeather)
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    osm_dir = tmp_path / "osm"
    (osm_dir / "VT").mkdir(parents=True)
    shutil.copy("test/test_core/test_osm/test.osm", osm_dir / "VT" / "test.osm")
    monkeypatch.setattr(management_routes, "OSM_DIR", str(osm_dir))

    response = management_client.post("/management-add-resort", data={"q": "VT/test"})

    assert response.status_code == 302
    assert response.headers["Location"] == "/management-edit-resort?q=test,+VT"

    # follow the redirect against the same seeded db
    follow = management_client.get(response.headers["Location"])
    assert follow.status_code == 200
    assert b"test" in follow.data


def test_management_edit_resort_no_query_shows_selector_only(management_client):
    response = management_client.get("/management-edit-resort")

    assert response.status_code == 200
    body = response.data.decode()
    assert "Select a resort above to view it." in body


def test_management_edit_resort_with_valid_mountain(
    management_client, db_path, mountain_factory
):
    mountain_factory(mountain_id="1", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )

    response = management_client.get(
        "/management-edit-resort", query_string={"q": "Bolton Valley, VT"}
    )

    assert response.status_code == 200
    body = response.data.decode()
    assert "Bolton Valley, VT" in body


def test_management_edit_resort_invalid_query_falls_back_to_selector(
    management_client, db_path, mountain_factory
):
    mountain_factory(mountain_id="1", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )

    response = management_client.get(
        "/management-edit-resort", query_string={"q": "Nonexistent, VT"}
    )

    assert response.status_code == 200
    body = response.data.decode()
    assert "Select a resort above to view it." in body
    assert "No resort matches &#34;Nonexistent, VT&#34;" in body


def test_management_edit_resort_search_box_lists_resorts_for_autocomplete(
    management_client, db_path, mountain_factory
):
    mountain_factory(mountain_id="1", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )

    body = management_client.get("/management-edit-resort").data.decode()

    assert 'data-autocomplete="resort-options"' in body
    assert '"value": "Bolton Valley, VT"' in body


def test_management_edit_resort_typed_text_narrowing_to_one_resort_loads_it(
    management_client, db_path, mountain_factory
):
    mountain_factory(mountain_id="1", name="Alta", state=State.UTAH).to_db(db_path)
    mountain_factory(mountain_id="2", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )

    response = management_client.get(
        "/management-edit-resort", query_string={"q": "bolton"}
    )

    body = response.data.decode()
    assert "<h2>Bolton Valley, VT</h2>" in body


def test_management_edit_resort_ambiguous_typed_text_asks_to_pick(
    management_client, db_path, mountain_factory
):
    mountain_factory(mountain_id="1", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )
    mountain_factory(mountain_id="2", name="Bolton Peak", state=State.VERMONT).to_db(
        db_path
    )

    response = management_client.get(
        "/management-edit-resort", query_string={"q": "bolton"}
    )

    body = response.data.decode()
    assert "Select a resort above to view it." in body
    assert "matches 2 resorts; pick one from the suggestions" in body


def test_management_edit_resort_lists_blacklisted_items_with_osm_links(
    management_client, db_path, mountain_factory
):
    mountain_factory(mountain_id="1", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )
    mountain_factory(mountain_id="2", name="Alta", state=State.UTAH).to_db(db_path)
    add_to_blacklist("1", "w1000", db_path=db_path)
    add_to_blacklist("1", "r2000", db_path=db_path)
    add_to_blacklist("2", "w3000", db_path=db_path)

    body = management_client.get(
        "/management-edit-resort", query_string={"q": "Bolton Valley, VT"}
    ).data.decode()

    assert "Blacklisted Items (2)" in body
    assert 'href="https://www.openstreetmap.org/way/1000"' in body
    assert 'href="https://www.openstreetmap.org/relation/2000"' in body
    # another resort's blacklist isn't shown
    assert "w3000" not in body


def test_management_edit_resort_unblacklists_item(
    management_client, db_path, mountain_factory
):
    mountain_factory(mountain_id="1", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )
    add_to_blacklist("1", "w1000", db_path=db_path)
    add_to_blacklist("1", "w2000", db_path=db_path)

    body = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "unblacklist": "w1000"},
    ).data.decode()

    assert is_blacklisted("1", "w1000", db_path=db_path) is False
    assert is_blacklisted("1", "w2000", db_path=db_path) is True
    assert "Blacklisted Items (1)" in body


def test_management_edit_resort_unblacklist_ignores_other_resorts_items(
    management_client, db_path, mountain_factory
):
    mountain_factory(mountain_id="1", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )
    mountain_factory(mountain_id="2", name="Alta", state=State.UTAH).to_db(db_path)
    add_to_blacklist("2", "w3000", db_path=db_path)

    management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "unblacklist": "w3000"},
    )

    assert is_blacklisted("2", "w3000", db_path=db_path) is True


def test_management_edit_resort_empty_blacklist_says_so(
    management_client, db_path, mountain_factory
):
    mountain_factory(mountain_id="1", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )

    body = management_client.get(
        "/management-edit-resort", query_string={"q": "Bolton Valley, VT"}
    ).data.decode()

    assert "Blacklisted Items (0)" in body
    assert "Nothing is blacklisted at this resort." in body


def test_management_edit_resort_next_mountain_wraps_around(
    management_client, db_path, mountain_factory
):
    mountain_factory(mountain_id="1", name="Alta", state=State.UTAH).to_db(db_path)
    mountain_factory(mountain_id="2", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )

    # "Bolton Valley, VT" sorts after "Alta, UT" -- selecting the last
    # mountain alphabetically should wrap next_mountain back to the first
    response = management_client.get(
        "/management-edit-resort", query_string={"q": "Bolton Valley, VT"}
    )

    body = response.data.decode()
    assert 'value="Alta, UT"' in body


def test_management_edit_resort_updates_season_passes(
    management_client, db_path, mountain_factory
):

    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        season_passes=[Season_Pass.EPIC],
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "update_passes": "True",
            "ikon": "True",
            "indy": "True",
        },
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert set(mountain.season_passes) == {Season_Pass.IKON, Season_Pass.INDY}


def test_management_edit_resort_clears_season_passes_when_none_checked(
    management_client, db_path, mountain_factory
):

    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        season_passes=[Season_Pass.EPIC],
    ).to_db(db_path)

    management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "update_passes": "True"},
    )

    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert mountain.season_passes == []


def test_management_edit_resort_updates_url(
    management_client, db_path, mountain_factory
):

    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        url="https://old.example.com",
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "url": "https://new.example.com"},
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert mountain.url == "https://new.example.com"


def test_management_edit_resort_renames_mountain_and_files(
    management_client, db_path, mountain_factory, tmp_path, monkeypatch, share_images
):
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)

    osm_dir = tmp_path / "osm"
    (osm_dir / "VT").mkdir(parents=True)
    (osm_dir / "VT" / "Bolton Valley.osm").write_text("")
    monkeypatch.setattr(management_routes, "OSM_DIR", str(osm_dir))

    # _rename_resort_files uses a hardcoded relative "static/thumbnails"
    # path, so give it a matching tree under a cwd sandboxed to tmp_path
    monkeypatch.chdir(tmp_path)
    thumbnails_dir = tmp_path / "static" / "thumbnails" / "VT"
    thumbnails_dir.mkdir(parents=True)
    (thumbnails_dir / "Bolton Valley.svg").write_text("")
    share_dir = tmp_path / "static" / "share" / "VT"
    share_dir.mkdir(parents=True)
    (share_dir / "Bolton Valley.png").write_text("")

    mountain_factory(mountain_id="1", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "rename": "Bolton Valley Resort"},
    )

    # the share image shows the name, so it's re-rendered, not moved
    assert not (share_dir / "Bolton Valley.png").exists()
    assert share_images == ["Bolton Valley Resort"]

    assert response.status_code == 200
    renamed = Mountain.from_name("Bolton Valley Resort", State.VERMONT, db_path)
    assert renamed is not None
    assert Mountain.from_name("Bolton Valley", State.VERMONT, db_path) is None

    assert (osm_dir / "VT" / "Bolton Valley Resort.osm").exists()
    assert not (osm_dir / "VT" / "Bolton Valley.osm").exists()
    assert (
        tmp_path / "static" / "thumbnails" / "VT" / "Bolton Valley Resort.svg"
    ).exists()


def test_management_edit_resort_updates_trail_gladed_and_recomputes_difficulty(
    management_client, db_path, mountain_factory, trail_factory
):
    trail = trail_factory(
        trail_id="w42",
        mountain_id="1",
        name="Test Trail",
        difficulty=25.0,
        steepest_150ft=20.0,
        gladed=False,
        ungroomed=False,
    )
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={"w42": trail},
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "trail_id": "w42",
            "gladed": "True",
        },
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    updated_trail = mountain.trails["w42"]
    assert updated_trail.gladed is True
    assert updated_trail.ungroomed is False
    # weather_modifier recovered as 25.0 - 20.0 - 0 = 5.0, then
    # 20.0 + 5.0 + 8.0 (gladed bonus) = 33.0
    assert updated_trail.difficulty == 33.0


def _mountain_with_lift(mountain_factory, lift_factory, db_path, **lift_fields):
    lift = lift_factory(lift_id="l7", mountain_id="1", name="Test Lift", **lift_fields)
    mountain_factory(
        mountain_id="1", name="Bolton Valley", state=State.VERMONT, lifts={"l7": lift}
    ).to_db(db_path)


def test_management_edit_resort_renames_trail_and_redraws_map(
    management_client, db_path, mountain_factory, monkeypatch, share_images
):
    maps = []
    monkeypatch.setattr(
        management_routes, "create_map", lambda mountain, *a, **k: maps.append(1)
    )
    mountain_factory(mountain_id="1", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )

    management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "item_id": "w1000",
            "item_name": "  Wilderness Glades ",
        },
    )

    trail = Mountain.from_name("Bolton Valley", State.VERMONT, db_path).trails["w1000"]
    assert trail.name == "Wilderness Glades"
    assert maps == [1]
    assert share_images == ["Bolton Valley"]


def test_management_edit_resort_renames_lift(
    management_client, db_path, mountain_factory, lift_factory, monkeypatch
):
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)
    _mountain_with_lift(mountain_factory, lift_factory, db_path)

    management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "item_id": "l7", "item_name": "Vista"},
    )

    lift = Mountain.from_name("Bolton Valley", State.VERMONT, db_path).lifts["l7"]
    assert lift.name == "Vista"


def test_management_edit_resort_blank_item_name_is_ignored(
    management_client, db_path, mountain_factory, monkeypatch
):
    maps = []
    monkeypatch.setattr(
        management_routes, "create_map", lambda mountain, *a, **k: maps.append(1)
    )
    mountain_factory(mountain_id="1", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )

    management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "item_id": "w1000", "item_name": " "},
    )

    trail = Mountain.from_name("Bolton Valley", State.VERMONT, db_path).trails["w1000"]
    assert trail.name == "Test"
    assert maps == []


def test_management_edit_resort_updates_lift_details(
    management_client, db_path, mountain_factory, lift_factory
):
    _mountain_with_lift(
        mountain_factory,
        lift_factory,
        db_path,
        occupancy=None,
        capacity=None,
        detachable=None,
        bubble=None,
        heating=None,
    )

    response = management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "lift_id": "l7",
            "occupancy": "6",
            "capacity": "3000",
            "detachable": "True",
            "bubble": "True",
            "heating": "True",
        },
    )

    assert response.status_code == 200
    lift = Mountain.from_name("Bolton Valley", State.VERMONT, db_path).lifts["l7"]
    assert (lift.occupancy, lift.capacity) == (6, 3000)
    assert (lift.detachable, lift.bubble, lift.heating) == (True, True, True)


def test_management_edit_resort_lift_blanks_unchecks_and_bad_numbers(
    management_client, db_path, mountain_factory, lift_factory
):
    _mountain_with_lift(
        mountain_factory,
        lift_factory,
        db_path,
        occupancy=4,
        capacity=2400,
        detachable=True,
        bubble=True,
        heating=True,
    )

    # occupancy blanked (unknown), capacity not a number (left alone), and
    # every box unchecked (False, like a trail's tags)
    management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "lift_id": "l7",
            "occupancy": "",
            "capacity": "lots",
        },
    )

    lift = Mountain.from_name("Bolton Valley", State.VERMONT, db_path).lifts["l7"]
    assert lift.occupancy is None
    assert lift.capacity == 2400
    assert (lift.detachable, lift.bubble, lift.heating) == (False, False, False)


def test_management_edit_resort_unchecking_gladed_removes_bonus(
    management_client, db_path, mountain_factory, trail_factory
):
    trail = trail_factory(
        trail_id="w42",
        mountain_id="1",
        name="Test Trail",
        difficulty=33.0,
        steepest_150ft=20.0,
        gladed=True,
        ungroomed=False,
    )
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={"w42": trail},
    ).to_db(db_path)

    # gladed omitted entirely -- an unchecked checkbox isn't sent at all
    management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "trail_id": "w42"},
    )

    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    updated_trail = mountain.trails["w42"]
    assert updated_trail.gladed is False
    assert updated_trail.difficulty == 25.0


def test_management_edit_resort_updates_trail_hazardous_and_recomputes_difficulty(
    management_client, db_path, mountain_factory, trail_factory
):
    trail = trail_factory(
        trail_id="w42",
        mountain_id="1",
        name="Test Trail",
        difficulty=25.0,
        steepest_150ft=20.0,
        gladed=False,
        ungroomed=False,
        hazardous=False,
    )
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={"w42": trail},
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "trail_id": "w42",
            "hazardous": "True",
        },
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    updated_trail = mountain.trails["w42"]
    assert updated_trail.hazardous is True
    # weather_modifier recovered as 25.0 - 20.0 - 0 = 5.0, then
    # 20.0 + 5.0 + 5.0 (hazardous bonus) = 30.0
    assert updated_trail.difficulty == 30.0


def test_management_edit_resort_unchecking_hazardous_removes_bonus(
    management_client, db_path, mountain_factory, trail_factory
):
    trail = trail_factory(
        trail_id="w42",
        mountain_id="1",
        name="Test Trail",
        difficulty=30.0,
        steepest_150ft=20.0,
        gladed=False,
        ungroomed=False,
        hazardous=True,
    )
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={"w42": trail},
    ).to_db(db_path)

    # hazardous omitted entirely -- an unchecked checkbox isn't sent at all
    management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "trail_id": "w42"},
    )

    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    updated_trail = mountain.trails["w42"]
    assert updated_trail.hazardous is False
    assert updated_trail.difficulty == 25.0


def test_management_edit_resort_rotates_clockwise(
    management_client, db_path, mountain_factory, monkeypatch
):
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    mountain_factory(
        mountain_id="1", name="Bolton Valley", state=State.VERMONT, direction="n"
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "rotate": "True"},
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert mountain.direction == "e"


def test_management_edit_resort_rotates_counterclockwise(
    management_client, db_path, mountain_factory, monkeypatch
):
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    mountain_factory(
        mountain_id="1", name="Bolton Valley", state=State.VERMONT, direction="n"
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "rotate_ccw": "True"},
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert mountain.direction == "w"


def test_management_edit_resort_deletes_trail(
    management_client, db_path, mountain_factory, trail_factory, monkeypatch
):
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    trail = trail_factory(trail_id="w42", mountain_id="1", name="Test Trail")
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={"w42": trail},
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "delete": "w42"},
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert "w42" not in mountain.trails


def test_management_edit_resort_delete_trail_recalculates_mountain_stats(
    management_client, db_path, mountain_factory, trail_factory, monkeypatch
):
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    keep = trail_factory(
        trail_id="w1",
        mountain_id="1",
        name="Easy",
        geometry=LineString([[0, 0, 0], [1, 1, 100]]),
        length=200,
        difficulty=20.0,
    )
    drop = trail_factory(
        trail_id="w2",
        mountain_id="1",
        name="Hard",
        geometry=LineString([[0, 0, 0], [1, 1, 500]]),
        length=200,
        difficulty=40.0,
    )
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        difficulty=30.0,
        beginner_friendliness=30.0,
        vertical=500,
        trails={"w1": keep, "w2": drop},
    ).to_db(db_path)

    management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "delete": "w2"},
    )

    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert mountain.difficulty == 20.0
    assert mountain.beginner_friendliness == 20.0
    assert mountain.vertical == 100


def test_management_edit_resort_trail_difficulty_edit_recalculates_mountain_stats(
    management_client, db_path, mountain_factory, trail_factory, monkeypatch
):
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    trail = trail_factory(
        trail_id="w42",
        mountain_id="1",
        name="Test Trail",
        length=200,
        difficulty=25.0,
        steepest_150ft=20.0,
        gladed=False,
        ungroomed=False,
    )
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        difficulty=25.0,
        beginner_friendliness=25.0,
        trails={"w42": trail},
    ).to_db(db_path)

    management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "trail_id": "w42", "gladed": "True"},
    )

    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    # trail difficulty 25.0 -> 33.0 (gladed bonus), and it's the only rated
    # trail, so the mountain rating follows it
    assert mountain.trails["w42"].difficulty == 33.0
    assert mountain.difficulty == 33.0
    assert mountain.beginner_friendliness == 33.0


def test_management_edit_resort_deletes_lift(
    management_client, db_path, mountain_factory, lift_factory, monkeypatch
):
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    lift = lift_factory(lift_id="w99", mountain_id="1", name="Test Lift")
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        lifts={"w99": lift},
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "delete": "w99"},
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert "w99" not in mountain.lifts


def test_management_edit_resort_deletes_and_blacklists(
    management_client, db_path, mountain_factory, trail_factory, monkeypatch
):
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    trail = trail_factory(trail_id="w42", mountain_id="1", name="Test Trail")
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={"w42": trail},
    ).to_db(db_path)

    management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "delete": "w42", "blacklist": "True"},
    )

    assert is_blacklisted("1", "w42", db_path) is True


def test_management_bulk_delete_removes_all_ids_and_regenerates_once(
    management_client,
    db_path,
    mountain_factory,
    trail_factory,
    lift_factory,
    monkeypatch,
):
    calls = {"map": 0, "thumbnail": 0}
    monkeypatch.setattr(
        management_routes,
        "create_map",
        lambda *a, **k: calls.__setitem__("map", calls["map"] + 1),
    )
    monkeypatch.setattr(
        management_routes,
        "create_thumbnail",
        lambda *a, **k: calls.__setitem__("thumbnail", calls["thumbnail"] + 1),
    )

    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={
            "w1": trail_factory(trail_id="w1", mountain_id="1", name="A"),
            "w2": trail_factory(trail_id="w2", mountain_id="1", name="B"),
        },
        lifts={"w3": lift_factory(lift_id="w3", mountain_id="1", name="C")},
    ).to_db(db_path)

    response = management_client.post(
        "/management-edit-resort/bulk-delete",
        data={"q": "Bolton Valley, VT", "ids": ["w1", "w2", "w3"]},
    )

    assert response.status_code == 302
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert mountain.trails == {}
    assert mountain.lifts == {}
    # regenerated once for the whole batch, not once per deleted item
    assert calls == {"map": 1, "thumbnail": 1}


def test_management_bulk_delete_blacklists_when_checked(
    management_client, db_path, mountain_factory, trail_factory, monkeypatch
):
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={"w1": trail_factory(trail_id="w1", mountain_id="1", name="A")},
    ).to_db(db_path)

    management_client.post(
        "/management-edit-resort/bulk-delete",
        data={"q": "Bolton Valley, VT", "ids": ["w1"], "blacklist": "True"},
    )

    assert is_blacklisted("1", "w1", db_path) is True


def test_management_bulk_delete_no_ids_leaves_map_untouched(
    management_client, db_path, mountain_factory, trail_factory, monkeypatch
):
    calls = {"n": 0}
    monkeypatch.setattr(
        management_routes,
        "create_map",
        lambda *a, **k: calls.__setitem__("n", calls["n"] + 1),
    )
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={"w1": trail_factory(trail_id="w1", mountain_id="1", name="A")},
    ).to_db(db_path)

    response = management_client.post(
        "/management-edit-resort/bulk-delete", data={"q": "Bolton Valley, VT"}
    )

    assert response.status_code == 302
    assert calls["n"] == 0
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert "w1" in mountain.trails


def test_management_bulk_modifiers_applies_to_all_ids_and_regenerates_once(
    management_client,
    db_path,
    mountain_factory,
    trail_factory,
    lift_factory,
    monkeypatch,
):
    calls = {"map": 0, "thumbnail": 0}
    monkeypatch.setattr(
        management_routes,
        "create_map",
        lambda *a, **k: calls.__setitem__("map", calls["map"] + 1),
    )
    monkeypatch.setattr(
        management_routes,
        "create_thumbnail",
        lambda *a, **k: calls.__setitem__("thumbnail", calls["thumbnail"] + 1),
    )

    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={
            "w1": trail_factory(
                trail_id="w1",
                mountain_id="1",
                name="A",
                difficulty=25.0,
                steepest_150ft=20.0,
                gladed=False,
                ungroomed=False,
                hazardous=False,
            ),
            "w2": trail_factory(
                trail_id="w2",
                mountain_id="1",
                name="B",
                difficulty=25.0,
                steepest_150ft=20.0,
                gladed=False,
                ungroomed=False,
                hazardous=False,
            ),
        },
        lifts={"w3": lift_factory(lift_id="w3", mountain_id="1", name="C")},
    ).to_db(db_path)

    response = management_client.post(
        "/management-edit-resort/bulk-modifiers",
        data={
            "q": "Bolton Valley, VT",
            "ids": ["w1", "w2", "w3"],
            "gladed": "True",
        },
    )

    assert response.status_code == 302
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    # weather_modifier recovered as 25.0 - 20.0 - 0 = 5.0, then
    # 20.0 + 5.0 + 8.0 (gladed bonus) = 33.0, for both flagged trails
    assert mountain.trails["w1"].gladed is True
    assert mountain.trails["w1"].difficulty == 33.0
    assert mountain.trails["w2"].gladed is True
    assert mountain.trails["w2"].difficulty == 33.0
    # regenerated once for the whole batch, not once per trail
    assert calls == {"map": 1, "thumbnail": 1}


def test_management_bulk_modifiers_ignores_lift_ids(
    management_client, db_path, mountain_factory, lift_factory, monkeypatch
):
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={},
        lifts={"w3": lift_factory(lift_id="w3", mountain_id="1", name="C")},
    ).to_db(db_path)

    response = management_client.post(
        "/management-edit-resort/bulk-modifiers",
        data={"q": "Bolton Valley, VT", "ids": ["w3"], "gladed": "True"},
    )

    assert response.status_code == 302


def test_management_bulk_modifiers_unchecked_clears_existing_modifier(
    management_client, db_path, mountain_factory, trail_factory, monkeypatch
):
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={
            "w1": trail_factory(
                trail_id="w1",
                mountain_id="1",
                name="A",
                difficulty=33.0,
                steepest_150ft=20.0,
                gladed=True,
                ungroomed=False,
                hazardous=False,
            )
        },
    ).to_db(db_path)

    # gladed omitted entirely -- an unchecked checkbox isn't sent at all
    management_client.post(
        "/management-edit-resort/bulk-modifiers",
        data={"q": "Bolton Valley, VT", "ids": ["w1"]},
    )

    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert mountain.trails["w1"].gladed is False
    assert mountain.trails["w1"].difficulty == 25.0


def test_management_bulk_modifiers_no_ids_leaves_map_untouched(
    management_client, db_path, mountain_factory, trail_factory, monkeypatch
):
    calls = {"n": 0}
    monkeypatch.setattr(
        management_routes,
        "create_map",
        lambda *a, **k: calls.__setitem__("n", calls["n"] + 1),
    )
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={"w1": trail_factory(trail_id="w1", mountain_id="1", name="A")},
    ).to_db(db_path)

    response = management_client.post(
        "/management-edit-resort/bulk-modifiers", data={"q": "Bolton Valley, VT"}
    )

    assert response.status_code == 302
    assert calls["n"] == 0


def test_management_edit_resort_delete_nonexistent_id_is_a_no_op(
    management_client, db_path, mountain_factory, trail_factory, monkeypatch
):
    monkeypatch.setattr(management_routes, "create_map", lambda *a, **k: None)
    monkeypatch.setattr(management_routes, "create_thumbnail", lambda *a, **k: None)

    trail = trail_factory(trail_id="w42", mountain_id="1", name="Test Trail")
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={"w42": trail},
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "delete": "nonexistent"},
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert "w42" in mountain.trails


def test_management_edit_resort_delete_resort_requires_exact_confirmation(
    management_client, db_path, mountain_factory
):
    mountain_factory(mountain_id="1", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "delete_resort": "delete"},
    )

    assert response.status_code == 200
    assert Mountain.from_name("Bolton Valley", State.VERMONT, db_path) is not None


def test_management_edit_resort_deletes_resort(
    management_client, db_path, mountain_factory, trail_factory, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    osm_dir = tmp_path / "osm"
    (osm_dir / "VT").mkdir(parents=True)
    osm_path = osm_dir / "VT" / "Bolton Valley.osm"
    osm_path.write_text("")
    monkeypatch.setattr(management_routes, "OSM_DIR", str(osm_dir))

    maps_dir = tmp_path / "static" / "maps" / "VT"
    maps_dir.mkdir(parents=True)
    (maps_dir / "Bolton Valley.svg").write_text("")
    thumbnails_dir = tmp_path / "static" / "thumbnails" / "VT"
    thumbnails_dir.mkdir(parents=True)
    (thumbnails_dir / "Bolton Valley.svg").write_text("")
    share_dir = tmp_path / "static" / "share" / "VT"
    share_dir.mkdir(parents=True)
    (share_dir / "Bolton Valley.png").write_text("")

    trail = trail_factory(trail_id="w42", mountain_id="1")
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={"w42": trail},
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "delete_resort": "DELETE"},
    )

    assert response.status_code == 200
    body = response.data.decode()
    assert "Select a resort above to view it." in body

    assert Mountain.from_name("Bolton Valley", State.VERMONT, db_path) is None
    assert not (maps_dir / "Bolton Valley.svg").exists()
    assert not (share_dir / "Bolton Valley.png").exists()
    assert not (thumbnails_dir / "Bolton Valley.svg").exists()
    # osm file is kept by default
    assert osm_path.exists()


def test_management_edit_resort_deletes_resort_and_osm_file_when_checked(
    management_client, db_path, mountain_factory, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    osm_dir = tmp_path / "osm"
    (osm_dir / "VT").mkdir(parents=True)
    osm_path = osm_dir / "VT" / "Bolton Valley.osm"
    osm_path.write_text("")
    monkeypatch.setattr(management_routes, "OSM_DIR", str(osm_dir))

    mountain_factory(mountain_id="1", name="Bolton Valley", state=State.VERMONT).to_db(
        db_path
    )

    response = management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "delete_resort": "DELETE",
            "delete_osm": "True",
        },
    )

    assert response.status_code == 200
    assert Mountain.from_name("Bolton Valley", State.VERMONT, db_path) is None
    assert not osm_path.exists()


@pytest.fixture
def refresh_setup(
    db_path, mountain_factory, trail_factory, osm_file, tmp_path, monkeypatch
):
    """
    Common setup for refresh tests: a mountain named to match the OSM
    fixture file (159 trails / 20 lifts, mountain_id preserved via
    explicit override), the fixture file copied into a sandboxed OSM_DIR,
    real Elevation/Weather calls faked out, and create_map/create_thumbnail
    replaced with call-count spies.
    """
    monkeypatch.setattr(osm_processor, "Elevation", FakeElevation)
    monkeypatch.setattr(mountain_module, "Weather", FakeWeather)

    calls = {"create_map": 0, "create_thumbnail": 0}
    monkeypatch.setattr(
        management_routes,
        "create_map",
        lambda *a, **k: calls.__setitem__("create_map", calls["create_map"] + 1),
    )
    monkeypatch.setattr(
        management_routes,
        "create_thumbnail",
        lambda *a, **k: calls.__setitem__(
            "create_thumbnail", calls["create_thumbnail"] + 1
        ),
    )

    osm_dir = tmp_path / "osm"
    (osm_dir / "VT").mkdir(parents=True)
    shutil.copy(osm_file, osm_dir / "VT" / "Bolton Valley.osm")
    monkeypatch.setattr(management_routes, "OSM_DIR", str(osm_dir))

    osm_old_dir = tmp_path / "osm-old"
    monkeypatch.setattr(management_routes, "OSM_OLD_DIR", str(osm_old_dir))

    old_trail = trail_factory(trail_id="old-trail", mountain_id="1")
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={"old-trail": old_trail},
        lifts={},
    ).to_db(db_path)

    return {"osm_dir": osm_dir, "osm_old_dir": osm_old_dir, "calls": calls}


def test_management_edit_resort_stats_refresh_rebuilds_trails_and_lifts(
    management_client, db_path, refresh_setup
):
    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "stats_refresh": "True"},
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert mountain.mountain_id == "1"
    assert "old-trail" not in mountain.trails
    assert (
        len(mountain.trails) == 140
    )  # 151 raw ways, 11 fold into 7 multi_route trails
    assert len(mountain.lifts) == 20
    assert refresh_setup["calls"]["create_map"] == 1
    assert refresh_setup["calls"]["create_thumbnail"] == 1


def test_management_edit_resort_stats_refresh_keeps_map_orientation(
    management_client, db_path, refresh_setup, mountain_factory, trail_factory
):
    # the OSM file parses to direction "w"; a refresh must not override an
    # orientation that was already set (e.g. by an admin rotating the map)
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        direction="s",
        trails={"old-trail": trail_factory(trail_id="old-trail", mountain_id="1")},
        lifts={},
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "stats_refresh": "True"},
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert mountain.direction == "s"


def test_management_edit_resort_stats_refresh_respects_blacklist(
    management_client, db_path, refresh_setup
):
    add_to_blacklist("1", "w11", db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "stats_refresh": "True"},
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert "w11" not in mountain.trails
    assert "w10" in mountain.trails


def test_management_edit_resort_stats_refresh_ignore_areas(
    management_client, db_path, refresh_setup
):
    response = management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "stats_refresh": "True",
            "ignore_areas": "True",
        },
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    # w10 is an area trail, w11 is a line trail
    assert "w10" not in mountain.trails
    assert "w11" in mountain.trails
    # ignoring areas alone doesn't blacklist them
    assert is_blacklisted("1", "w10", db_path) is False


def test_management_edit_resort_stats_refresh_blacklist_ignored_areas(
    management_client, db_path, refresh_setup
):
    response = management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "stats_refresh": "True",
            "ignore_areas": "True",
            "blacklist_areas": "True",
        },
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    # w10 is an area trail, w11 is a line trail
    assert "w10" not in mountain.trails
    assert "w11" in mountain.trails
    assert is_blacklisted("1", "w10", db_path) is True
    assert is_blacklisted("1", "w11", db_path) is False


def test_management_edit_resort_blacklist_areas_without_ignore_areas_is_a_no_op(
    management_client, db_path, refresh_setup
):
    response = management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "stats_refresh": "True",
            "blacklist_areas": "True",
        },
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert "w10" in mountain.trails
    assert is_blacklisted("1", "w10", db_path) is False


def test_management_edit_resort_stats_refresh_without_preserve_modifiers_loses_manual_tag(
    management_client, db_path, refresh_setup, mountain_factory, trail_factory
):
    # w11 (piste:type snow_park, no gladed/ungroomed/hazardous tags) parses
    # from OSM with hazardous=False; a manual hazardous flag set on it
    # before a plain refresh is lost, same as today
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={
            "w11": trail_factory(
                trail_id="w11", mountain_id="1", gladed=False, hazardous=True
            )
        },
        lifts={},
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "stats_refresh": "True"},
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert mountain.trails["w11"].hazardous is False


def test_management_edit_resort_stats_refresh_preserve_modifiers_fills_missing_tag(
    management_client, db_path, refresh_setup, mountain_factory, trail_factory
):
    # same starting point as above, but with preserve_modifiers set -- the
    # manual hazardous flag (which OSM never tags, so the fresh parse always
    # comes back False) should survive the refresh
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={
            "w11": trail_factory(
                trail_id="w11", mountain_id="1", gladed=False, hazardous=True
            )
        },
        lifts={},
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "stats_refresh": "True",
            "preserve_modifiers": "True",
        },
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    trail = mountain.trails["w11"]
    assert trail.hazardous is True
    assert trail.gladed is False
    assert (
        trail.difficulty == trail.steepest_150ft + 3.0 + 5.0
    )  # weather + hazard bonus


def _refresh_with_manual_lift_details(
    management_client, db_path, mountain_factory, trail_factory, lift_factory, preserve
):
    # manual edits (as _apply_lift_edit saves them) on two lifts the OSM file
    # parses: Morning Star Triple (w44077716) is tagged 3 seats, no capacity,
    # not detachable/heated; Sunburst Six (w44077724) is tagged heated
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={"old-trail": trail_factory(trail_id="old-trail", mountain_id="1")},
        lifts={
            "w44077716": lift_factory(
                lift_id="w44077716",
                mountain_id="1",
                occupancy=4,
                capacity=1800,
                detachable=True,
                bubble=False,
                heating=True,
            ),
            "w44077724": lift_factory(
                lift_id="w44077724",
                mountain_id="1",
                occupancy=6,
                capacity=None,
                detachable=False,
                bubble=True,
                heating=False,
            ),
        },
    ).to_db(db_path)

    query = {"q": "Bolton Valley, VT", "stats_refresh": "True"}
    if preserve:
        query["preserve_modifiers"] = "True"
    response = management_client.get("/management-edit-resort", query_string=query)
    assert response.status_code == 200
    return Mountain.from_name("Bolton Valley", State.VERMONT, db_path).lifts


def test_management_edit_resort_stats_refresh_without_preserve_modifiers_loses_lift_details(
    management_client,
    db_path,
    refresh_setup,
    mountain_factory,
    trail_factory,
    lift_factory,
):
    lifts = _refresh_with_manual_lift_details(
        management_client, db_path, mountain_factory, trail_factory, lift_factory, False
    )

    triple = lifts["w44077716"]
    assert (triple.occupancy, triple.capacity) == (3, None)
    assert (triple.detachable, triple.heating) == (False, False)


def test_management_edit_resort_stats_refresh_preserve_modifiers_fills_lift_details(
    management_client,
    db_path,
    refresh_setup,
    mountain_factory,
    trail_factory,
    lift_factory,
):
    lifts = _refresh_with_manual_lift_details(
        management_client, db_path, mountain_factory, trail_factory, lift_factory, True
    )

    triple = lifts["w44077716"]
    # OSM's tagged seat count wins over the manual 4; what OSM doesn't tag
    # (capacity, detachable, heating) comes back from the manual edit
    assert triple.occupancy == 3
    assert triple.capacity == 1800
    assert (triple.detachable, triple.bubble, triple.heating) == (True, False, True)

    # OSM tags Sunburst Six heated, which wins over the manual "not heated"
    six = lifts["w44077724"]
    assert six.heating is True
    assert six.bubble is True


def test_management_edit_resort_stats_refresh_preserve_modifiers_never_double_stacks_surface_bonus(
    management_client, db_path, refresh_setup, mountain_factory, trail_factory
):
    # w9 (natural=wood) parses from OSM as gladed=True on its own; a stale
    # cached ungroomed=True from before the refresh must not get applied on
    # top, since gladed/ungroomed don't stack
    mountain_factory(
        mountain_id="1",
        name="Bolton Valley",
        state=State.VERMONT,
        trails={
            "w9": trail_factory(
                trail_id="w9", mountain_id="1", gladed=False, ungroomed=True
            )
        },
        lifts={},
    ).to_db(db_path)

    response = management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "stats_refresh": "True",
            "preserve_modifiers": "True",
        },
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    trail = mountain.trails["w9"]
    assert trail.gladed is True
    assert trail.ungroomed is False


def test_management_edit_resort_stats_refresh_rates_off_kept_trails_only(
    management_client, db_path, refresh_setup
):
    # A plain refresh rates the mountain off all 159 parsed trails.
    management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "stats_refresh": "True"},
    )
    full = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)

    # Refreshing again with ignore_areas drops the area trails; the persisted
    # rating must reflect only what was actually saved, not the full parse.
    management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "stats_refresh": "True",
            "ignore_areas": "True",
        },
    )
    no_areas = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)

    assert not any(t.area for t in no_areas.trails.values())
    assert len(no_areas.trails) < len(full.trails)
    recomputed = get_mountain_rating(
        [
            t.difficulty
            for t in no_areas.trails.values()
            if t.length > 100 and t.difficulty is not None
        ]
    )
    assert (no_areas.difficulty, no_areas.beginner_friendliness) == recomputed
    assert (no_areas.difficulty, no_areas.beginner_friendliness) != (
        full.difficulty,
        full.beginner_friendliness,
    )


def test_management_edit_resort_stats_refresh_missing_file_is_a_no_op(
    management_client, db_path, refresh_setup
):
    (refresh_setup["osm_dir"] / "VT" / "Bolton Valley.osm").unlink()

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "stats_refresh": "True"},
    )

    assert response.status_code == 200
    assert "Refresh failed: no local OSM file at" in response.data.decode()
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert "old-trail" in mountain.trails
    # a failed refresh leaves the existing map alone
    assert refresh_setup["calls"]["create_map"] == 0


def test_management_edit_resort_map_refresh_only_regenerates_map(
    management_client, db_path, refresh_setup
):
    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "map_refresh": "True"},
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert "old-trail" in mountain.trails
    assert refresh_setup["calls"]["create_map"] == 1
    assert refresh_setup["calls"]["create_thumbnail"] == 1


def test_management_edit_resort_full_refresh_fetches_and_rebuilds(
    management_client, db_path, refresh_setup, osm_file, monkeypatch
):
    fetched_bboxes = []
    with open(osm_file, "rb") as f:
        fixture_bytes = f.read()

    class FakeOSM:
        def get(self, bounding_box):
            fetched_bboxes.append(bounding_box)
            return fixture_bytes

    monkeypatch.setattr(management_routes, "OSM", FakeOSM)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "full_refresh": "True"},
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert mountain.mountain_id == "1"
    assert (
        len(mountain.trails) == 140
    )  # 151 raw ways, 11 fold into 7 multi_route trails
    assert len(mountain.lifts) == 20
    assert len(fetched_bboxes) == 1
    assert (
        refresh_setup["osm_dir"] / "VT" / "Bolton Valley.osm"
    ).read_bytes() == fixture_bytes
    assert refresh_setup["calls"]["create_map"] == 1


def test_management_edit_resort_full_refresh_ignore_areas(
    management_client, db_path, refresh_setup, osm_file, monkeypatch
):
    class FakeOSM:
        def get(self, bounding_box):
            with open(osm_file, "rb") as f:
                return f.read()

    monkeypatch.setattr(management_routes, "OSM", FakeOSM)

    response = management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "full_refresh": "True",
            "ignore_areas": "True",
        },
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    # w10 is an area trail, w11 is a line trail
    assert "w10" not in mountain.trails
    assert "w11" in mountain.trails


def test_management_edit_resort_full_refresh_blacklist_ignored_areas(
    management_client, db_path, refresh_setup, osm_file, monkeypatch
):
    class FakeOSM:
        def get(self, bounding_box):
            with open(osm_file, "rb") as f:
                return f.read()

    monkeypatch.setattr(management_routes, "OSM", FakeOSM)

    response = management_client.get(
        "/management-edit-resort",
        query_string={
            "q": "Bolton Valley, VT",
            "full_refresh": "True",
            "ignore_areas": "True",
            "blacklist_areas": "True",
        },
    )

    assert response.status_code == 200
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    # w10 is an area trail, w11 is a line trail
    assert "w10" not in mountain.trails
    assert "w11" in mountain.trails
    assert is_blacklisted("1", "w10", db_path) is True
    assert is_blacklisted("1", "w11", db_path) is False


def test_management_edit_resort_full_refresh_archives_old_osm_file(
    management_client, db_path, refresh_setup, osm_file, monkeypatch
):
    old_bytes = (refresh_setup["osm_dir"] / "VT" / "Bolton Valley.osm").read_bytes()

    class FakeOSM:
        def get(self, bounding_box):
            with open(osm_file, "rb") as f:
                return f.read()

    monkeypatch.setattr(management_routes, "OSM", FakeOSM)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "full_refresh": "True"},
    )

    assert response.status_code == 200
    archived = list((refresh_setup["osm_old_dir"] / "VT").glob("* Bolton Valley.osm"))
    assert len(archived) == 1
    assert archived[0].read_bytes() == old_bytes


def test_management_edit_resort_full_refresh_no_existing_file_skips_archiving(
    management_client, db_path, refresh_setup, osm_file, monkeypatch
):
    (refresh_setup["osm_dir"] / "VT" / "Bolton Valley.osm").unlink()

    class FakeOSM:
        def get(self, bounding_box):
            with open(osm_file, "rb") as f:
                return f.read()

    monkeypatch.setattr(management_routes, "OSM", FakeOSM)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "full_refresh": "True"},
    )

    assert response.status_code == 200
    assert not refresh_setup["osm_old_dir"].exists()
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert (
        len(mountain.trails) == 140
    )  # 151 raw ways, 11 fold into 7 multi_route trails


def test_management_edit_resort_full_refresh_failed_fetch_leaves_mountain_unchanged(
    management_client, db_path, refresh_setup, monkeypatch
):
    class FakeOSM:
        def get(self, bounding_box):
            raise OSMFetchError("Overpass rate limit hit (HTTP 429)")

    monkeypatch.setattr(management_routes, "OSM", FakeOSM)
    osm_path = refresh_setup["osm_dir"] / "VT" / "Bolton Valley.osm"
    old_bytes = osm_path.read_bytes()

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "full_refresh": "True"},
    )

    assert response.status_code == 200
    body = response.data.decode()
    assert "refresh-status-failed" in body
    assert (
        "Refresh failed: couldn&#39;t pull a new OSM file: "
        "Overpass rate limit hit (HTTP 429)." in body
    )
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert "old-trail" in mountain.trails
    # a failed fetch leaves the existing map and local file alone
    assert refresh_setup["calls"]["create_map"] == 0
    assert osm_path.read_bytes() == old_bytes
    assert not refresh_setup["osm_old_dir"].exists()


def test_management_edit_resort_full_refresh_reports_success(
    management_client, db_path, refresh_setup, osm_file, monkeypatch
):
    with open(osm_file, "rb") as f:
        fixture_bytes = f.read()

    class FakeOSM:
        def get(self, bounding_box):
            return fixture_bytes

    monkeypatch.setattr(management_routes, "OSM", FakeOSM)

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "full_refresh": "True"},
    )

    body = response.data.decode()
    assert "refresh-status-failed" not in body
    kb = round(len(fixture_bytes) / 1024)
    assert (
        f"Pulled a new OSM file ({kb} KB): 140 trails (was 1), 20 lifts (was 0). "
        "Maps regenerated." in body
    )


def test_management_edit_resort_full_refresh_unusable_extract_restores_old_file(
    management_client, db_path, refresh_setup, monkeypatch
):
    # an extract that parses to no trails (only a lift) -- the old local
    # file must come back so it still matches what's in the DB
    class FakeOSM:
        def get(self, bounding_box):
            return (
                b'<osm version="0.6"><node id="1" lat="44.4" lon="-72.8"/>'
                b'<node id="2" lat="44.5" lon="-72.8"/>'
                b'<way id="3"><nd ref="1"/><nd ref="2"/>'
                b'<tag k="aerialway" v="chair_lift"/></way></osm>'
            )

    monkeypatch.setattr(management_routes, "OSM", FakeOSM)
    osm_path = refresh_setup["osm_dir"] / "VT" / "Bolton Valley.osm"
    old_bytes = osm_path.read_bytes()

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "full_refresh": "True"},
    )

    body = response.data.decode()
    assert (
        "Refresh failed: pulled a new OSM file, but the OSM file has no trails "
        "in it -- kept the previous file." in body
    )
    assert osm_path.read_bytes() == old_bytes
    assert list((refresh_setup["osm_old_dir"] / "VT").iterdir()) == []
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert "old-trail" in mountain.trails
    assert refresh_setup["calls"]["create_map"] == 0


def test_management_edit_resort_full_refresh_unparseable_extract_reports_error(
    management_client, db_path, refresh_setup, monkeypatch
):
    # e.g. a download cut off mid-stream -- osmium raises rather than
    # parsing it; that surfaces as a status, not a 500
    class FakeOSM:
        def get(self, bounding_box):
            return b'<osm><way id="1"><nd ref="1"/></way'

    monkeypatch.setattr(management_routes, "OSM", FakeOSM)
    osm_path = refresh_setup["osm_dir"] / "VT" / "Bolton Valley.osm"
    old_bytes = osm_path.read_bytes()

    response = management_client.get(
        "/management-edit-resort",
        query_string={"q": "Bolton Valley, VT", "full_refresh": "True"},
    )

    assert response.status_code == 200
    body = response.data.decode()
    assert "Refresh failed: unexpected error (RuntimeError:" in body
    assert osm_path.read_bytes() == old_bytes
    mountain = Mountain.from_name("Bolton Valley", State.VERMONT, db_path)
    assert "old-trail" in mountain.trails


def test_management_bulk_operations_lists_rating_discrepancies(
    management_client, db_path, mountain_factory, trail_factory
):
    trail = trail_factory(
        trail_id="w1", name="Soft Expert", difficulty=26.0, official_rating="expert"
    )
    mountain_factory(
        mountain_id="1", name="Bolton Valley", state=State.VERMONT, trails={"w1": trail}
    ).to_db(db_path)

    body = management_client.get("/management-bulk-operations").data.decode()

    assert "<h1>Rating Discrepancies</h1>" in body
    assert (
        'href="/management-edit-resort?q=Bolton+Valley%2C+VT&amp;select=trail%3Aw1"'
        in body
    )
    assert "difficulty-black" in body
    assert "difficulty-red" in body
    # the tiers-apart summary: the one trail is black vs red, 1 apart
    assert (
        "1 rating apart</td>\n                <td>1</td>\n                <td>100.0%"
        in body
    )
