import os
import random
from dataclasses import asdict, dataclass
from math import atan2, degrees
from urllib.parse import urlencode

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from markupsafe import escape

from core.datamodels.region import Region
from core.datamodels.season_pass import Season_Pass
from core.datamodels.state import State
from core.support.lift_query import list_lifts
from core.support.mountain import Mountain
from core.support.mountain_query import list_mountains
from core.support.trail_query import list_trails
from core.support.utils import (
    BEGINNER_FRIENDLINESS_FLIP,
    DIFFICULTY_CONSTANTS,
    MAP_SIMPLIFY_TOLERANCE,
    PITCH_WINDOW_LABELS,
    SHARE_IMAGE_SIZE,
    beginner_color,
    build_elevation_profile,
    difficulty_distribution,
    difficulty_pitch_field,
    display_beginner_friendliness,
    round_degrees,
    simplify_geometry_max_gap,
    trail_color,
    weather_modifier_from_trail,
)
from core.web.assets import versioned_asset_url

web = Blueprint("web", __name__)

# the public site's origin, for absolute URLs (canonical links, sitemap) that
# have to name the production host whatever proxy or dev server renders them
SITE_URL = "https://steepseeker.com"


def _absolute_url(endpoint: str, **values) -> str:
    return SITE_URL + url_for(endpoint, **values)


@dataclass
class ShareImage:
    """
    A page's og:image (the picture in its link-preview card), for
    base.jinja's Open Graph/Twitter tags. `card` is the twitter:card type:
    summary_large_image for a wide image, summary for a square one.
    """

    url: str
    width: int
    height: int
    alt: str
    card: str


def _logo_share_image() -> ShareImage:
    # every page that isn't about one mountain
    return ShareImage(
        url=_absolute_url("static", filename="logo_large.png"),
        width=512,
        height=512,
        alt="Steep Seeker logo",
        card="summary",
    )


def _mountain_share_image(mountain: Mountain) -> ShareImage:
    """
    The mountain's map as rendered by maps.create_share_image, or the logo
    while that hasn't been generated yet (a resort not re-rendered since
    share images were added), so the tag never points at a 404.
    """
    filename = f"share/{mountain.state.value}/{mountain.name}.png"
    if not os.path.exists(os.path.join(current_app.static_folder, filename)):
        return _logo_share_image()
    width, height = SHARE_IMAGE_SIZE
    return ShareImage(
        url=_absolute_url("static", filename=filename),
        width=width,
        height=height,
        alt=f"{mountain.name} trail map",
        card="summary_large_image",
    )


@web.app_context_processor
def inject_page_meta():
    # canonical_url is base.jinja's <link rel="canonical"> (and og:url): the
    # page's own URL minus its query string, so filter/sort/pagination
    # variants (and the nav's ?region=usa links) all consolidate onto the
    # bare page, which renders the same defaults. A view can pass its own
    # canonical_url or share_image to render_template (it wins over these),
    # or canonical_url=None to emit no canonical tag at all
    if not has_request_context() or request.endpoint is None:
        return {"canonical_url": None, "share_image": None}
    return {
        "canonical_url": _absolute_url(request.endpoint, **request.view_args),
        "share_image": _logo_share_image(),
    }


@web.app_template_global()
def asset_url(path: str) -> str:
    # templates link local CSS/JS through this (e.g. {{ asset_url('/page.css') }})
    # so each deploy's changed files get a new URL; see core.web.assets
    return versioned_asset_url(current_app.static_folder, path)


# Ezoic placeholder ids for the ads interleaved with a page of results, in
# page order; pages cap at 50 results, so four is the most ever placed
INLINE_AD_IDS = (111, 112, 113, 114)


@web.app_template_global()
def inline_ad_slots(
    result_count: int, min_results: int = 10, middle_max: int = 20, every: int = 10
) -> dict[int, int]:
    # {result position (1-based) to place an ad after: its placeholder id}.
    # min_results to middle_max results get one ad in the middle; more than
    # middle_max get one after every `every`th result, never after the last
    # one, and at most len(INLINE_AD_IDS) of them (the mountain rankings can
    # list every mountain at once)
    if result_count < min_results:
        return {}
    if result_count <= middle_max:
        positions = [result_count // 2]
    else:
        positions = range(every, result_count, every)
    return dict(zip(positions, INLINE_AD_IDS))


@web.app_context_processor
def inject_rating_colors():
    # so templates can color a difficulty / beginner-friendliness number
    # the same way the Python serving code does, and build their own
    # threshold comparisons (search/rankings) from the same live constants
    # instead of hardcoding copies of them
    return {
        "trail_color": trail_color,
        "beginner_color": beginner_color,
        # per-tier trail counts for the map sidebar's difficulty chart
        "difficulty_distribution": difficulty_distribution,
        # a dict (not the dataclass instance) so it works with both Jinja's
        # dot-access convenience and the |tojson filter that hands it to
        # search.js/interactive-map.js via page_base.jinja
        "difficulty_thresholds": asdict(DIFFICULTY_CONSTANTS),
        "beginner_friendliness_max": BEGINNER_FRIENDLINESS_FLIP,
        "display_beginner_friendliness": display_beginner_friendliness,
        # (code, name) pairs for every state dropdown (search + rankings);
        # pairs rather than a dict so |tojson keeps them in name order
        # instead of sorting them by code
        "us_states": [
            (state.value, state.name.replace("_", " ").title()) for state in State
        ],
        # (param, name, state codes) for search.js's region dropdown, which
        # narrows its state dropdown to the chosen region
        "us_regions": [
            (region.name.lower(), region.name.title(), [s.value for s in region.value])
            for region in Region
        ],
        # (param, name) pairs for search.js's season pass dropdown
        "season_pass_options": [
            (season_pass.name.lower(), season_pass.value) for season_pass in Season_Pass
        ],
    }


@dataclass
class NavigationLink:
    title: str
    page: str
    to: str


nav_links = [
    NavigationLink("About", "about", "/about"),
    NavigationLink("Search", "search", "/search"),
    NavigationLink("Explore Map", "explore_map", "/explore-map"),
    NavigationLink(
        "Mountain Rankings",
        "rankings",
        "/rankings?sort=difficulty&order=desc&region=usa",
    ),
    NavigationLink("Trail Rankings", "trail_rankings", "/trail-rankings?region=usa"),
    NavigationLink("Lift Rankings", "lift_rankings", "/lift-rankings?region=usa"),
    NavigationLink("Random Mountain", "random_map", "/random-mountain"),
]


@web.route("/")
def index():
    return render_template("index.jinja", active_page="index")


@web.route("/about")
def about():
    return render_template("about.jinja", active_page="about")


@web.route("/privacy-policy")
def privacy_policy():
    return render_template("privacy_policy.jinja")


@web.route("/random-mountain")
def random_mountain():
    db_path = current_app.config["DATABASE_PATH"]
    mountains, _ = list_mountains(db_path=db_path)
    mountain = random.choice(mountains)

    return redirect(
        url_for("web.interactive_map", state=mountain.state.value, name=mountain.name)
    )


class _InvalidState:
    """Sentinel: a state value was given but doesn't parse to a real State."""


_INVALID_STATE = _InvalidState()


def _parse_state(value: str | None) -> State | None | _InvalidState:
    """
    Returns a State, None (no location given), or _INVALID_STATE (a
    location was given but isn't a real state). Callers filtering by the
    result must treat _INVALID_STATE as "matches nothing", not "no
    filter".
    """
    if not value or value in ("None", "%%"):
        return None
    try:
        return State.from_name(value)
    except ValueError:
        pass
    try:
        return State(value)
    except ValueError:
        return _INVALID_STATE


def _parse_region(region_param: str, state: State | None) -> Region | None:
    # state, when given, takes priority over region
    if state is not None or region_param == "usa":
        return None
    try:
        return Region[region_param.upper()]
    except KeyError:
        return None


class _InvalidSeasonPass:
    """Sentinel: a pass value was given but doesn't parse to a real Season_Pass."""


_INVALID_SEASON_PASS = _InvalidSeasonPass()


def _parse_season_pass(value: str | None) -> Season_Pass | None | _InvalidSeasonPass:
    """
    Parses a ?pass= param (a lowercased Season_Pass name, e.g.
    "mountain_collective"). Like _parse_state, an unparseable value is
    _INVALID_SEASON_PASS, which callers must treat as "matches nothing".
    """
    if not value:
        return None
    try:
        return Season_Pass[value.upper()]
    except KeyError:
        return _INVALID_SEASON_PASS


def _int_arg(
    name: str, default: int, minimum: int | None = None, maximum: int | None = None
) -> int:
    """
    Reads an int query param, falling back to `default` when it's missing,
    blank, or not a number (rather than 500ing), then clamping to
    [minimum, maximum] when those are given.
    """
    try:
        value = int(request.args.get(name) or default)
    except (TypeError, ValueError):
        value = default
    if minimum is not None:
        value = max(value, minimum)
    if maximum is not None:
        value = min(value, maximum)
    return value


def _float_arg(name: str, default: float) -> float:
    """
    Reads a float query param, falling back to `default` when it's missing,
    blank, or not a number. "Infinity" parses natively (filters.js sends it
    for a maxed-out slider handle).
    """
    try:
        return float(request.args.get(name) or default)
    except (TypeError, ValueError):
        return default


def _url_with_args(base_path: str, **changes: str) -> str:
    """
    Current request's query string with `changes` swapped in, for links
    that change one thing (page, sort) but keep the rest (filters, search).
    """
    args = request.args.to_dict()
    args.update(changes)
    return f"{base_path}?{urlencode(args)}"


def _pagination_url(base_path: str, target_page: int) -> str:
    """
    Current request's query string with `page` swapped to target_page,
    for a list page's prev/next links.
    """
    return _url_with_args(base_path, page=str(target_page))


def _location_filters() -> dict | None:
    """
    Reads the filters sidebar's location and season pass params
    (filters.js) into list_* keyword args (state/region/season_pass), the
    filters every page with the sidebar shares. Returns None when a state
    or pass was given but isn't real, which should match nothing.
    `location` is search's old name for `state`, still read so old links
    keep working.
    """
    state = _parse_state(request.args.get("state") or request.args.get("location"))
    season_pass = _parse_season_pass(request.args.get("pass"))
    if state is _INVALID_STATE or season_pass is _INVALID_SEASON_PASS:
        return None
    return {
        "state": state,
        "region": _parse_region(request.args.get("region") or "usa", state),
        "season_pass": season_pass,
    }


def _mountain_filters() -> dict | None:
    """
    _location_filters plus the sidebar's mountain-only filters (difficulty,
    trail count, vertical), for search and mountain rankings. None when
    _location_filters is.
    """
    filters = _location_filters()
    if filters is None:
        return None
    return {
        **filters,
        "difficulty_min": _float_arg("diffmin", 0),
        "difficulty_max": _float_arg("diffmax", 100),
        "trail_count_min": _float_arg("trailsmin", 0),
        "trail_count_max": _float_arg("trailsmax", 1000),
        "vertical_min": _float_arg("vertmin", 0),
        "vertical_max": _float_arg("vertmax", 100_000),
    }


def _sort_base_url(base_path: str) -> str:
    """
    The current request's URL minus its page and sort, for a list page's
    sort links to append "&sort=..." to: a new sort keeps the filters and
    starts back on the first page.
    """
    args = request.args.to_dict()
    args.pop("page", None)
    args.pop("sort", None)
    return f"{base_path}?{urlencode(args)}"


@web.route("/search", methods=["GET", "POST"])
def search():
    q = (request.args.get("q") or "").strip()
    page = _int_arg("page", 1, minimum=1)
    limit = _int_arg("limit", 20, minimum=1)
    sort = request.args.get("sort") or "name"
    order = request.args.get("order") or "asc"
    filters = _mountain_filters()

    offset = limit * (page - 1)

    db_path = current_app.config["DATABASE_PATH"]
    if filters is None:
        mountains, total_mountain_count = [], 0
        suggestions = []
    else:
        mountains, total_mountain_count = list_mountains(
            db_path=db_path,
            name_query=q or None,
            **filters,
            sort=sort,
            order=order,
            limit=limit,
            offset=offset,
        )
        # the search box's autocomplete: every mountain the sidebar's filters
        # allow, whatever's typed or whichever page this is, so picking one
        # never lands on an empty page
        suggestions, _ = list_mountains(db_path=db_path, **filters)

    pages = {}
    if total_mountain_count > limit and (limit * page) < total_mountain_count:
        pages["next"] = _pagination_url("/search", page + 1)
    if offset != 0:
        pages["prev"] = _pagination_url("/search", page - 1)

    return render_template(
        "search.jinja",
        active_page="search",
        mountains=mountains,
        pages=pages,
        # picking a suggestion fills in just the name, which is what q matches
        mountain_options=_autocomplete_options(suggestions, lambda s: s.name),
    )


def _autocomplete_options(summaries: list, value) -> list[dict]:
    """
    A search box's suggestions for autocomplete.js, in name (then state)
    order: each
    mountain's name and state to show and match against, and `value(summary)`
    as what picking it fills in.
    """
    return [
        {"value": value(s), "name": s.name, "detail": s.state.value}
        for s in sorted(summaries, key=lambda s: (s.name.lower(), s.state.value))
    ]


@dataclass
class SortLink:
    label: str
    url: str
    active: bool


_RANKING_SORTS = {"difficulty": "Difficulty", "beginner": "Beginner Friendliness"}


@web.route("/rankings")
def rankings():
    sort = request.args.get("sort")
    if sort not in _RANKING_SORTS:
        sort = "difficulty"
    order = request.args.get("order")
    if order not in ("asc", "desc"):
        order = "desc"
    sort_by = "beginner_friendliness" if sort == "beginner" else "difficulty"
    filters = _mountain_filters()

    db_path = current_app.config["DATABASE_PATH"]
    if filters is None:
        mountains = []
    else:
        mountains, _ = list_mountains(
            db_path=db_path, **filters, sort=sort_by, order=order
        )

    # clicking the active sort flips its order; another starts descending.
    # Either way the filters carry over
    sort_links = [
        SortLink(
            label=label,
            url=_url_with_args(
                "/rankings",
                sort=key,
                order=("asc" if order == "desc" else "desc") if key == sort else "desc",
            ),
            active=key == sort,
        )
        for key, label in _RANKING_SORTS.items()
    ]

    return render_template(
        "rankings.jinja",
        active_page="rankings",
        mountains=mountains,
        sort=sort,
        order=order,
        sort_links=sort_links,
    )


@web.route("/trail-rankings")
def trail_rankings():
    page = _int_arg("page", 1, minimum=1)
    limit = _int_arg("limit", 50, minimum=1, maximum=200)
    sort_by = request.args.get("sort") or "difficulty"
    filters = _location_filters()

    offset = limit * (page - 1)

    db_path = current_app.config["DATABASE_PATH"]
    if filters is None:
        trails, total_trail_count = [], 0
    else:
        trails, total_trail_count = list_trails(
            db_path=db_path, **filters, sort=sort_by, limit=limit, offset=offset
        )

    pages = {"offset": offset}
    if total_trail_count > limit and (limit * page) < total_trail_count:
        pages["next"] = _pagination_url("/trail-rankings", page + 1)
    if offset != 0:
        pages["prev"] = _pagination_url("/trail-rankings", page - 1)
    pages["first"] = _sort_base_url("/trail-rankings")

    return render_template(
        "trail_rankings.jinja",
        active_page="trail_rankings",
        trails=trails,
        pages=pages,
        sort_by=sort_by,
        pitch_fields=PITCH_WINDOW_LABELS,
    )


@web.route("/lift-rankings")
def lift_rankings():
    page = _int_arg("page", 1, minimum=1)
    limit = _int_arg("limit", 50, minimum=1, maximum=200)
    sort_by = request.args.get("sort") or "vertical"
    filters = _location_filters()

    offset = limit * (page - 1)

    db_path = current_app.config["DATABASE_PATH"]
    if filters is None:
        lifts, total_lift_count = [], 0
    else:
        lifts, total_lift_count = list_lifts(
            db_path=db_path, **filters, sort=sort_by, limit=limit, offset=offset
        )

    pages = {"offset": offset}
    if total_lift_count > limit and (limit * page) < total_lift_count:
        pages["next"] = _pagination_url("/lift-rankings", page + 1)
    if offset != 0:
        pages["prev"] = _pagination_url("/lift-rankings", page - 1)
    pages["first"] = _sort_base_url("/lift-rankings")

    return render_template(
        "lift_rankings.jinja",
        active_page="lift_rankings",
        lifts=lifts,
        pages=pages,
        sort_by=sort_by,
    )


def _orientation(
    lon_points: list[float], lat_points: list[float], is_area: bool, direction: str
) -> int:
    """
    Picks which side of a trail/lift line its name label should be
    written on (0 or 180 degrees), based on the line's rough bearing at
    its midpoint and which way the mountain map itself is rotated
    (mountain.direction). Area trails' polygon outlines don't have a
    single meaningful direction, so they're never flipped.
    """
    if len(lon_points) < 2:
        return 0

    midpoint = int(len(lon_points) / 2)
    dx = (
        lon_points[max(midpoint - 5, 0)]
        - lon_points[min(midpoint + 5, (midpoint * 2) - 1)]
    )
    dy = (
        lat_points[max(midpoint - 5, 0)]
        - lat_points[min(midpoint + 5, (midpoint * 2) - 1)]
    )
    ang = degrees(atan2(dy, dx))
    orientation = 0
    if abs(ang) < 90 and not is_area and direction == "s":
        orientation = 180
    if abs(ang) > 90 and not is_area and direction == "n":
        orientation = 180
    if ang > 0 and not is_area and direction == "w":
        orientation = 180
    if ang < 0 and not is_area and direction == "e":
        orientation = 180

    return orientation


def _trail_features(trail, direction: str, debug_mode: bool) -> list[dict]:
    """
    Builds the GeoJSON feature(s) for one trail. A line trail is a single
    LineString feature. An area trail (glade/bowl, sampled as a polygon)
    is its boundary Polygon feature; a multi-route trail (a branch/rejoin
    merged from several OSM ways) is a MultiLineString feature with one
    part per branch, every part rendered as a real trail line.

    Both area and multi-route trails additionally get a second,
    non-interactive LineString feature (styled in interactive-map.js)
    carrying their computed route's elevation profile and the trail's name
    label -- drawn as a faint band for an area trail, but left undrawn
    (label only) for a multi-route trail, whose branches already show it. The main feature's
    own properties carry the route's profile too (as routeCoordinates), so
    interactive-map.js can show a real heightgraph when it's clicked
    directly.

    Geometry is simplified (same MAP_SIMPLIFY_TOLERANCE and
    mechanism as maps.py's static SVG map) before being turned into
    coordinates.
    """
    simplified_geometry = simplify_geometry_max_gap(
        trail.geometry, MAP_SIMPLIFY_TOLERANCE
    )

    if trail.area:
        coords = list(simplified_geometry.exterior.coords)
        profile = build_elevation_profile(coords)
        geometry = {"type": "Polygon", "coordinates": [profile + [profile[0]]]}
        lon_points = [c[0] for c in coords]
        lat_points = [c[1] for c in coords]
    elif trail.multi_route:
        geometry = {
            "type": "MultiLineString",
            "coordinates": [
                build_elevation_profile(list(line.coords))
                for line in simplified_geometry.geoms
            ],
        }
        # no single meaningful direction for several branches, and the
        # label moves onto the route feature below anyway
        lon_points, lat_points = [], []
    else:
        coords = list(simplified_geometry.coords)
        profile = build_elevation_profile(coords)
        geometry = {"type": "LineString", "coordinates": profile}
        lon_points = [c[0] for c in coords]
        lat_points = [c[1] for c in coords]

    orientation = _orientation(lon_points, lat_points, trail.area, direction)

    properties = {
        # name is the trail's identity (used for the elevation-profile
        # title regardless of which feature was clicked); label is
        # specifically the text drawn along the map -- the two diverge for
        # an area trail, whose label moves onto its route line below
        "name": trail.name,
        "label": trail.name,
        "orientation": orientation,
        "color": trail_color(trail.difficulty),
        "gladed": str(trail.gladed),
        "difficulty_modifier": (trail.difficulty or 0)
        - (getattr(trail, difficulty_pitch_field()) or 0),
        # unconditional (not just under debug_mode) since the management
        # edit map's delete-mode click-flagging and its popup's tag-edit/
        # delete forms both need it -- see interactive-map.js
        "item_id": trail.trail_id,
    }

    # Popup data is sent structured rather than as pre-rendered HTML --
    # interactive-map.js builds the actual popup lazily, only for whichever
    # trail gets clicked, instead of every one of a resort's trails (600+
    # for a large one) carrying a full baked-in HTML popup that bloats the
    # GeoJSON payload whether it's ever opened or not. The management edit
    # map's popup additionally gets a gladed/ungroomed/hazardous tag-edit
    # form and a delete form, appended client-side when editable.
    properties["popupData"] = {
        "kind": "trail",
        "name": trail.name,
        "difficulty": trail.difficulty,
        "color": trail_color(trail.difficulty),
        "gladed": trail.gladed,
        "ungroomed": trail.ungroomed,
        "hazardous": trail.hazardous,
        "length_feet": trail.length_feet(),
        "vertical_feet": trail.vertical_feet(),
        "pitches": [
            {"label": label, "value": value, "color": trail_color(value)}
            for field, label in PITCH_WINDOW_LABELS
            if (value := getattr(trail, field))
        ],
        "debug_id": trail.trail_id if debug_mode else None,
        # the resort's own rating (OSM piste:difficulty, often untagged),
        # for comparing against ours on the management edit map
        "official_rating": trail.official_rating if debug_mode else None,
    }

    features = [{"type": "Feature", "properties": properties, "geometry": geometry}]

    if (trail.area or trail.multi_route) and trail.route is not None:
        route_coords = list(
            simplify_geometry_max_gap(trail.route, MAP_SIMPLIFY_TOLERANCE).coords
        )
        route_profile = build_elevation_profile(route_coords)
        properties["routeCoordinates"] = route_profile

        # An irregular polygon border reads badly as a text path, so the
        # name label moves onto the route line instead -- the route has
        # real start-to-end direction, so its orientation is computed like
        # a normal line trail's rather than an area trail's fixed 0.
        del properties["label"]
        route_lon_points = [c[0] for c in route_coords]
        route_lat_points = [c[1] for c in route_coords]
        route_orientation = _orientation(
            route_lon_points, route_lat_points, False, direction
        )

        features.append(
            {
                "type": "Feature",
                "properties": {
                    "isRoute": True,
                    # label-only (no visible line) -- see style() in
                    # interactive-map.js
                    "multiRoute": bool(trail.multi_route),
                    "color": properties["color"],
                    "label": trail.name,
                    "orientation": route_orientation,
                },
                "geometry": {"type": "LineString", "coordinates": route_profile},
            }
        )

    return features


LIFT_TYPE_LABELS = {
    "cable_car": "Tram",
    "gondola": "Gondola",
    "mixed_lift": "Mixed Lift",
    "chair_lift": "Chairlift",
    "drag_lift": "Drag Lift",
    "t-bar": "T-Bar",
    "j-bar": "J-Bar",
    "platter": "Platter Lift",
    "rope_tow": "Rope Tow",
    "magic_carpet": "Magic Carpet",
    "hike": "Hike-to Access",
}


def _lift_type_label(lift_type: str) -> str:
    """
    Human-readable label for a Lift's lift_type -- OSM's aerialway tag
    values, plus "hike" for hike-to access routes stored as lifts (see
    core.osm.trail_parser.identify_hikes). Falls back to a titlecased
    version of the raw value for any aerialway type not in
    LIFT_TYPE_LABELS, since OSM tagging isn't a closed enum.
    """
    return LIFT_TYPE_LABELS.get(
        lift_type, lift_type.replace("_", " ").replace("-", " ").title()
    )


def _lift_feature(
    lift, direction: str, weather_modifier: float, debug_mode: bool
) -> dict:
    coords = list(
        simplify_geometry_max_gap(lift.geometry, MAP_SIMPLIFY_TOLERANCE).coords
    )
    profile = build_elevation_profile(coords)
    lon_points = [c[0] for c in coords]
    lat_points = [c[1] for c in coords]
    orientation = _orientation(lon_points, lat_points, False, direction)

    properties = {
        "name": lift.name,
        "label": lift.name,
        "orientation": orientation,
        "color": "grey",
        "lift_type": lift.lift_type,
        "difficulty_modifier": weather_modifier,
        # unconditional -- see the matching comment in _trail_features
        "item_id": lift.lift_id,
    }

    # See the matching comment in _trail_features above: structured data,
    # popup (including the management edit map's delete form) built
    # lazily client-side.
    properties["popupData"] = {
        "kind": "lift",
        "name": lift.name,
        "occupancy": lift.occupancy,
        "lift_type_label": _lift_type_label(lift.lift_type),
        "length_feet": lift.length_feet(),
        "vertical_feet": lift.vertical_feet(),
        "average_slope": round_degrees(lift.average_slope),
        "bubble": lift.bubble,
        "heating": lift.heating,
        # capacity has its own card; detachable shows only as the express
        # icon, but the management edit map's lift form starts from both
        "detachable": lift.detachable,
        "capacity": lift.capacity,
        # the same badges as the sidebar and lift rankings (lift_icons.py),
        # shown after the popup's title
        "icons": [asdict(icon) for icon in lift.icons()],
        "debug_id": lift.lift_id if debug_mode else None,
    }

    return {
        "type": "Feature",
        "properties": properties,
        "geometry": {"type": "LineString", "coordinates": profile},
    }


@web.route("/explore-map")
def explore_map():
    db_path = current_app.config["DATABASE_PATH"]
    mountains, _ = list_mountains(db_path=db_path)

    features = []
    for mountain in mountains:
        difficulty_color = trail_color(mountain.difficulty)
        beginner_col = beginner_color(mountain.beginner_friendliness)

        popup_content = (
            f'<h3><a href="/interactive-map/{mountain.state.value}/{escape(mountain.name)}">'
            f"{escape(mountain.name)}</a></h3>"
        )
        for season_pass in mountain.season_passes:
            ext = "svg" if season_pass == Season_Pass.SNOW_PASS else "png"
            popup_content += (
                f'<img src="icons/{season_pass.value}.{ext}" class="pass-icon"/>'
            )
        popup_content += (
            f"<p>Vertical: {mountain.vertical} ft</p>"
            f'<p>Difficulty: {mountain.difficulty}<span class="icon difficulty-{difficulty_color}"></span></p>'
            f'<p>Beginner Friendliness: {mountain.beginner_friendliness}<span class="icon difficulty-{beginner_col}"></span></p>'
        )

        features.append(
            {
                "type": "Feature",
                "properties": {
                    "name": mountain.name,
                    "state": mountain.state.value,
                    "trail_count": mountain.trail_count,
                    "lift_count": mountain.lift_count,
                    "vertical": mountain.vertical,
                    "difficulty": mountain.difficulty,
                    "beginner_friendliness": mountain.beginner_friendliness,
                    # for explore.js's in-page filtering: the pass param
                    # values (Season_Pass names, lowercased) the resort is on
                    "passes": [
                        season_pass.name.lower()
                        for season_pass in mountain.season_passes
                    ],
                    "size": mountain.vertical ** (1 / 3) / 20,
                    "popupContent": popup_content,
                    "icon": f"icons/mountain_{difficulty_color}.png",
                },
                "geometry": {
                    "type": "Point",
                    "coordinates": [mountain.coordinates.x, mountain.coordinates.y],
                },
            }
        )

    geojson = {"type": "FeatureCollection", "features": features}

    return render_template(
        "explore_map.jinja",
        active_page="explore_map",
        geojson=geojson,
    )


def _load_mountain_or_404(state: str, name: str, db_path: str) -> Mountain:
    state_enum = _parse_state(state)
    if not isinstance(state_enum, State):
        abort(404)

    mountain = Mountain.from_name(name, state_enum, db_path)
    if mountain is None:
        abort(404)
    mountain.beginner_friendliness = display_beginner_friendliness(
        mountain.beginner_friendliness
    )

    return mountain


def _sorted_trails_and_lifts(mountain: Mountain) -> tuple[list, list]:
    """
    Returns (trails, lifts): all of the mountain's trails sorted by
    difficulty descending, and all of its lifts -- including unnamed ones
    (e.g. connector segments), since those still need to be plotted on
    the map. Shared by /map and /interactive-map's sidebar + (for
    interactive-map) GeoJSON building.
    """
    trails = sorted(
        mountain.trails.values(),
        key=lambda t: t.difficulty if t.difficulty is not None else -1,
        reverse=True,
    )
    lifts = list(mountain.lifts.values())

    return trails, lifts


# trail_color's tiers by name, as the map legend labels them
_TIER_LABELS = {
    "green": "Beginner",
    "royalblue": "Intermediate",
    "black": "Advanced",
    "red": "Expert",
    "gold": "Extreme",
}


def _map_description(mountain: Mountain, trails: list) -> str:
    """
    The map pages' meta description (what a search result shows under the
    link): the mountain's headline stats and its hardest named run, then
    what sets the ratings apart. `trails` is sorted hardest first, as
    _sorted_trails_and_lifts returns them.
    """
    counts = [
        f"{count:,} {noun}{'' if count == 1 else 's'}"
        for count, noun in (
            (mountain.trail_count(), "trail"),
            (mountain.lift_count(), "lift"),
        )
    ]
    vertical = mountain.vertical_feet()
    if vertical:
        counts.append(f"{vertical:,} ft of vertical")
    stats = ", ".join(counts[:-1]) + f" and {counts[-1]}"

    description = f"{mountain.name}, {mountain.state.value} trail map: {stats}"
    hardest = next((t for t in trails if t.difficulty is not None and t.name), None)
    if hardest is not None:
        tier = _TIER_LABELS[trail_color(hardest.difficulty)]
        description += f", with the hardest run, {hardest.name}, rated {tier}"

    return (
        description + ". Difficulty ratings are standardized so they compare "
        "across every US ski resort."
    )


@web.route("/map/<string:state>/<string:name>")
def static_map(state, name):
    db_path = current_app.config["DATABASE_PATH"]
    mountain = _load_mountain_or_404(state, name, db_path)

    trails, lifts = _sorted_trails_and_lifts(mountain)

    return render_template(
        "map.jinja",
        active_page="map",
        mountain=mountain,
        trails=trails,
        lifts=lifts,
        weather_modifier=round_degrees(_weather_modifier(trails)),
        description=_map_description(mountain, trails),
        share_image=_mountain_share_image(mountain),
        # the interactive map is the one every internal link points to, and
        # the two pages share the same sidebar text, so it's canonical
        canonical_url=_absolute_url(
            "web.interactive_map", state=mountain.state.value, name=mountain.name
        ),
    )


def _weather_modifier(trails: list) -> float:
    """
    Recovers the mountain's weather modifier alone (stripping the
    gladed/ungroomed bonus baked into trails[0]'s difficulty), since
    lifts don't carry their own difficulty_modifier
    """
    if not trails:
        return 0

    return weather_modifier_from_trail(trails[0])


def _build_geojson(
    mountain: Mountain, trails: list, lifts: list, debug_mode: bool
) -> dict:
    weather_modifier = _weather_modifier(trails)

    # Area trails first so ordinary trails always render on top of them.
    ordered_trails = [t for t in trails if t.area] + [t for t in trails if not t.area]

    features = []
    for trail in ordered_trails:
        features.extend(_trail_features(trail, mountain.direction, debug_mode))
    for lift in lifts:
        features.append(
            _lift_feature(lift, mountain.direction, weather_modifier, debug_mode)
        )

    return {
        "type": "FeatureCollection",
        "features": features,
        "properties": {"summary": "elevation"},
    }


@web.route("/interactive-map/<string:state>/<string:name>")
def interactive_map(state, name):
    debug_mode = request.args.get("debug") == "true"

    db_path = current_app.config["DATABASE_PATH"]
    mountain = _load_mountain_or_404(state, name, db_path)

    # trails/lifts are still needed here for the sidebar list, but the
    # GeoJSON itself (which can run into the megabytes for a large resort,
    # once every trail/lift's popup HTML is baked in) is fetched by the
    # browser separately (see interactive_map_geojson below) instead of
    # being inlined into this page's HTML, so the page shell can render
    # before that payload downloads.
    trails, lifts = _sorted_trails_and_lifts(mountain)

    return render_template(
        "interactive_map.jinja",
        active_page="map",
        mountain=mountain,
        trails=trails,
        lifts=lifts,
        debug_mode=debug_mode,
        weather_modifier=round_degrees(_weather_modifier(trails)),
        description=_map_description(mountain, trails),
        share_image=_mountain_share_image(mountain),
    )


@web.route("/interactive-map/<string:state>/<string:name>/geojson")
def interactive_map_geojson(state, name):
    debug_mode = request.args.get("debug") == "true"

    db_path = current_app.config["DATABASE_PATH"]
    mountain = _load_mountain_or_404(state, name, db_path)
    trails, lifts = _sorted_trails_and_lifts(mountain)

    return jsonify(_build_geojson(mountain, trails, lifts, debug_mode))


COMPARE_HARDEST_TRAIL_COUNT = 5


def _compare_label(state: State, name: str) -> str:
    """
    A mountain as /compare's ?m= params and picker spell it ("Stowe, VT"),
    so a URL reads like the page it shows.
    """
    return f"{name}, {state.value}"


def _resolve_compare_label(label: str, summaries: list) -> tuple[object | None, int]:
    """
    The mountain a /compare picker box's text means, as (summary, 1), or
    (None, how many mountains it matches) when it isn't exactly one. A
    picked suggestion is an exact "Name, ST"; text typed without picking one
    still resolves when it narrows to a single mountain, matched the way
    autocomplete.js suggests ("stow" -> Stowe, VT): anywhere in
    "Name, ST", ignoring case. A whole name typed out wins over longer names
    containing it ("alta" -> Alta, UT, not also Altamont).
    """
    query = label.lower()
    matches = [s for s in summaries if query in _compare_label(s.state, s.name).lower()]
    exact = [
        s
        for s in matches
        if query in (s.name.lower(), _compare_label(s.state, s.name).lower())
    ]
    for candidates in (exact, matches):
        if len(candidates) == 1:
            return candidates[0], 1
    return None, len(exact) or len(matches)


def _rank(value: float, values: list[float]) -> int:
    """
    1-based rank of `value` among `values`, highest first; ties share
    the better rank.
    """
    return 1 + sum(1 for other in values if other > value)


@dataclass
class StatComparison:
    """
    One numeric row of /compare's stats table: `better` is the index (0 or
    1) of the side to bold, and `difference` the gap between the two values,
    shown beside the value at index `difference_side` -- the better one,
    or the larger one in a row where neither is better. All None on a tie
    or when either value is missing.
    """

    better: int | None = None
    difference_side: int | None = None
    difference: str | None = None


def _compare_stat(
    a: float | None,
    b: float | None,
    higher_is_better: bool | None,
    format_difference: str,
) -> StatComparison:
    """
    Compares two sides' values for a /compare stats row. higher_is_better
    None means neither value is better (nothing bolded). format_difference
    formats the (positive) gap, e.g. "{:.1f}°"; it gets a + when it sits on
    the higher value and a - on the lower.
    """
    if a is None or b is None or a == b:
        return StatComparison()

    larger = 0 if a > b else 1
    if higher_is_better is None:
        better, side = None, larger
    else:
        better = larger if higher_is_better else 1 - larger
        side = better
    sign = "+" if side == larger else "\N{MINUS SIGN}"

    return StatComparison(
        better=better,
        difference_side=side,
        difference=sign + format_difference.format(abs(a - b)),
    )


@dataclass
class CompareSide:
    """One mountain's column of /compare."""

    mountain: Mountain
    weather_modifier: float
    difficulty_rank: int
    beginner_rank: int
    distribution: dict[str, int]
    hardest_trails: list


def _compare_side(mountain: Mountain, summaries: list) -> CompareSide:
    trails, _ = _sorted_trails_and_lifts(mountain)
    # rank against the same rounded values /rankings sorts by
    summary = next(s for s in summaries if s.mountain_id == mountain.mountain_id)

    return CompareSide(
        mountain=mountain,
        weather_modifier=round_degrees(_weather_modifier(trails)),
        difficulty_rank=_rank(summary.difficulty, [s.difficulty for s in summaries]),
        beginner_rank=_rank(
            summary.beginner_friendliness,
            [s.beginner_friendliness for s in summaries],
        ),
        distribution=difficulty_distribution(trails),
        # unnamed trails are left out, as in the map sidebar's trail list
        hardest_trails=[t for t in trails if t.difficulty is not None and t.name][
            :COMPARE_HARDEST_TRAIL_COUNT
        ],
    )


@web.route("/compare")
def compare():
    """
    Two mountains side by side. With fewer than two ?m= params, or one that
    doesn't name a mountain, it's just the picker (prefilled with whatever
    was given, so the map sidebar's Compare button can link here with its
    own mountain already chosen).
    """
    db_path = current_app.config["DATABASE_PATH"]
    summaries, _ = list_mountains(db_path=db_path)

    labels = [label.strip() for label in request.args.getlist("m")[:2]]
    labels += [""] * (2 - len(labels))
    resolved = [
        _resolve_compare_label(label, summaries) if label else (None, 0)
        for label in labels
    ]

    # typed text that narrowed to one mountain: redirect to its "Name, ST",
    # so the boxes show which mountain it took and the URL is the shareable one
    canonical = [
        _compare_label(summary.state, summary.name) if summary else label
        for label, (summary, _) in zip(labels, resolved)
    ]
    if canonical != labels:
        return redirect(url_for("web.compare", m=[c for c in canonical if c]))

    # only complain about a box the user actually filled in
    errors = [
        None
        if summary or not label
        else f'"{label}" matches {count} mountains; pick one from the suggestions'
        if count
        else f'No mountain matches "{label}"'
        for label, (summary, count) in zip(labels, resolved)
    ]
    mountains = [
        Mountain.from_name(summary.name, summary.state, db_path) if summary else None
        for summary, _ in resolved
    ]

    sides, stats, full_share = None, {}, None
    if all(mountains):
        for mountain in mountains:
            mountain.beginner_friendliness = display_beginner_friendliness(
                mountain.beginner_friendliness
            )
        sides = [_compare_side(mountain, summaries) for mountain in mountains]
        a, b = (side.mountain for side in sides)
        stats = {
            "difficulty": _compare_stat(a.difficulty, b.difficulty, True, "{:.1f}"),
            "beginner": _compare_stat(
                a.beginner_friendliness, b.beginner_friendliness, True, "{:.1f}"
            ),
            "vertical": _compare_stat(
                a.vertical_feet(), b.vertical_feet(), True, "{:,} ft"
            ),
            "trails": _compare_stat(a.trail_count(), b.trail_count(), True, "{:,}"),
            "lifts": _compare_stat(a.lift_count(), b.lift_count(), True, "{:,}"),
            "hikes": _compare_stat(a.hike_count(), b.hike_count(), None, "{:,}"),
            # the modifier adds degrees for icier/rainier winters, so less is better
            "weather": _compare_stat(
                sides[0].weather_modifier, sides[1].weather_modifier, False, "{:.1f}°"
            ),
        }
        # both distribution charts share one scale -- the larger mountain's
        # counts would otherwise dwarf the smaller's -- topping out at the
        # biggest single tier's share of either mountain's rated trails
        full_share = max(
            (
                max(side.distribution.values()) / sum(side.distribution.values())
                for side in sides
                if sum(side.distribution.values())
            ),
            default=None,
        )

    return render_template(
        "compare.jinja",
        active_page="compare",
        labels=labels,
        errors=errors,
        mountain_options=_autocomplete_options(
            summaries, lambda s: _compare_label(s.state, s.name)
        ),
        mountain_count=len(summaries),
        sides=sides,
        stats=stats,
        full_share=full_share,
        # noindex, so no canonical: pointing every pairing at the bare picker
        # would contradict it
        canonical_url=None,
    )


@web.route("/sitemap.xml")
def site_map():
    db_path = current_app.config["DATABASE_PATH"]
    mountains, _ = list_mountains(db_path=db_path)

    # every <loc> is exactly the page's canonical URL (percent-encoded, as
    # url_for builds it, then XML-escaped for names with a & or ') -- a
    # sitemap should only list canonical pages, so the static maps, which
    # canonicalize to their interactive map, are left out
    url_template = (
        "<url><loc>{url}</loc>"
        "<changefreq>monthly</changefreq><priority>{priority}</priority></url>"
    )
    pages = [
        (_absolute_url("web.index"), 1),
        (_absolute_url("web.about"), 0.6),
        (_absolute_url("web.search"), 0.7),
        (_absolute_url("web.explore_map"), 0.8),
        (_absolute_url("web.rankings"), 0.9),
        (_absolute_url("web.trail_rankings"), 0.9),
        (_absolute_url("web.lift_rankings"), 0.8),
    ]
    pages += [
        (
            _absolute_url(
                "web.interactive_map", state=mountain.state.value, name=mountain.name
            ),
            0.3,
        )
        for mountain in mountains
    ]

    xml = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    for url, priority in pages:
        xml += url_template.format(url=escape(url), priority=priority)
    xml += "</urlset>"

    return Response(xml, mimetype="text/xml")
