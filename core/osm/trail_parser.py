# Typographic punctuation folded to its plain ASCII form. Different OSM
# editors (or the same trail edited years apart) spell the same name with
# curly vs. straight quotes, and since names gate trail merging an exact
# string mismatch would leave two segments of one run split apart.
_NAME_PUNCTUATION = str.maketrans(
    {
        "\u2018": "'",  # left single quote
        "\u2019": "'",  # right single quote / apostrophe
        "\u201b": "'",  # single high-reversed-9 quote
        "\u2032": "'",  # prime
        "\u00b4": "'",  # acute accent, misused as an apostrophe
        "`": "'",  # backtick, misused as an apostrophe
        "\u201c": '"',  # left double quote
        "\u201d": '"',  # right double quote
        "\u2033": '"',  # double prime
        "\u2013": "-",  # en dash
        "\u2014": "-",  # em dash
        "\u2010": "-",  # hyphen
        "\u2011": "-",  # non-breaking hyphen
        "\u00a0": " ",  # non-breaking space
    }
)


def normalize_name(name: str | None) -> str:
    """
    Canonicalizes an OSM name: typographic quotes/dashes become their ASCII
    equivalents and runs of whitespace collapse to a single space, so names
    that differ only in punctuation style compare equal. None becomes "".
    """
    if not name:
        return ""
    return " ".join(name.translate(_NAME_PUNCTUATION).split())


def piste_types(tags: dict) -> set[str]:
    """
    The set of values in a feature's piste:type tag. OSM uses ";" to list
    several uses of one way (e.g. "nordic;downhill" for a run that's also
    part of a cross-country loop), so the raw string can't be compared
    against a single type directly.
    """
    return {value.strip() for value in tags.get("piste:type", "").split(";")} - {""}


# piste:type values that make a way a downhill trail
TRAIL_PISTE_TYPES = {"downhill", "traverse", "snow_park", "yes"}

# piste:type values that unambiguously mean lift-served skiing, as opposed
# to "traverse"/"yes", which nordic tracks are sometimes tagged with too
DOWNHILL_PISTE_TYPES = {"downhill", "snow_park"}


def identify_trails(ways, relations):
    """
    Accepts a dict of ways and relations and identifies the valid trails.
    Returns a dict containing the valid trails and relations.
    """
    trails = {}

    invalid_name_substrings = ["tubing", "closed", "bike trail"]
    excluded_tags = {"disused", "abandoned", "proposed"}
    # cross-country grooming -- marks a nordic track, unless the way is
    # explicitly downhill too (a run shared with a nordic loop, where the
    # grooming tag describes the nordic use)
    nordic_grooming = {"skating", "scooter"}
    ungroomed_grooming = {"backcountry", "mogul", "no"}

    for way_id, way_values in ways.items():
        tags = way_values.get("tags", {})

        trail = {"id": way_id, "nodes": way_values.get("nodes")}

        # Validation: skip ways with no downhill piste type
        types = piste_types(tags)
        if not types & TRAIL_PISTE_TYPES:
            continue

        # Skip irrelevant features. A dual-tagged bike/ski trail
        # (mtb:scale:imba alongside piste:type) is only trusted as a real
        # ski trail if it also carries piste:difficulty or piste:name --
        # otherwise the piste:type is assumed incidental to a trail that's
        # really just mapped for mountain biking.
        is_untrusted_bike_trail = "mtb:scale:imba" in tags and not (
            tags.get("piste:difficulty") or tags.get("piste:name")
        )
        if (
            is_untrusted_bike_trail
            or tags.get("landuse") == "grass"
            or excluded_tags.intersection(tags)
        ):
            continue

        # Extract name

        name = normalize_name(tags.get("piste:name") or tags.get("name"))
        if name and any(substr in name.lower() for substr in invalid_name_substrings):
            continue
        trail["name"] = name

        # Official rating
        trail["official_rating"] = tags.get("piste:difficulty")

        # Gladed and area detection
        natural = tags.get("natural", "")
        leaf_type = "leaf:type" in tags

        if tags.get("gladed") == "yes" or "wood" in natural or leaf_type:
            trail["gladed"] = True
        else:
            trail["gladed"] = False

        if "wood" in natural or leaf_type or tags.get("area") == "yes":
            trail["area"] = True
        else:
            trail["area"] = False

        # Ungroomed
        grooming = tags.get("piste:grooming", "")
        if not types & DOWNHILL_PISTE_TYPES and any(
            g in grooming for g in nordic_grooming
        ):
            continue
        elif any(g in grooming for g in ungroomed_grooming):
            trail["ungroomed"] = True
        else:
            trail["ungroomed"] = False

        # Park
        trail["park"] = "snow_park" in types or "piste:halfpipe" in tags.get(
            "man_made", ""
        )

        # Hazardous is never OSM-derived -- only set manually from the
        # management edit-resort popup, so every freshly parsed trail starts
        # unflagged
        trail["hazardous"] = False

        # multi_route is never OSM-derived either -- it's set by
        # OSMProcessor._merge_multi_route_clusters when a branch/rejoin is
        # detected across several ways, so every freshly parsed (single-way)
        # trail starts False
        trail["multi_route"] = False

        # if both gladed and ungroomed, only keep gladed
        if trail["gladed"] and trail["ungroomed"]:
            trail["ungroomed"] = False

        trails[way_id] = trail

    trail_relations = {}
    for relation_id, relation_values in relations.items():
        tags = relation_values.get("tags", {})
        trail_relation = {
            "id": relation_id,
            "members": relation_values.get("members"),
            "type": tags.get("type"),
        }

        if not piste_types(tags) & TRAIL_PISTE_TYPES:
            continue

        trail_relations[relation_id] = trail_relation

    return {"trails": trails, "relations": trail_relations}


def identify_hikes(ways, relations):
    """
    Accepts a dict of ways and relations and identifies hike-to access
    routes (piste:type=hike -- bootpacks, ridge walks, backcountry gate
    access, etc). Returns a dict containing the valid hikes and relations.

    Hikes are deliberately shaped like lift dicts (id, nodes, name,
    lift_type, occupancy/capacity/detachable/bubble/heating), not trail
    dicts -- they carry no difficulty rating or ski-specific metadata, and
    are assembled into Lift objects (lift_type="hike") alongside real lifts.
    """
    hikes = {}

    excluded_tags = {"disused", "abandoned", "proposed"}
    invalid_name_substrings = ["closed"]

    for way_id, way_values in ways.items():
        tags = way_values.get("tags", {})

        if tags.get("piste:type") != "hike":
            continue

        if excluded_tags.intersection(tags):
            continue

        name = normalize_name(tags.get("piste:name") or tags.get("name"))
        if name and any(substr in name.lower() for substr in invalid_name_substrings):
            continue

        hikes[way_id] = {
            "id": way_id,
            "nodes": way_values.get("nodes"),
            "name": name,
            "lift_type": "hike",
            "occupancy": None,
            "capacity": None,
            "detachable": None,
            "bubble": None,
            "heating": None,
        }

    hike_relations = {}
    for relation_id, relation_values in relations.items():
        tags = relation_values.get("tags", {})

        if tags.get("piste:type") != "hike":
            continue

        hike_relations[relation_id] = {
            "id": relation_id,
            "members": relation_values.get("members"),
            "type": tags.get("type"),
        }

    return {"hikes": hikes, "relations": hike_relations}


# lowercase, hyphens as spaces: a lift whose name contains one of these is
# taken to be detachable even when OSM doesn't tag it aerialway:detachable
DETACHABLE_NAME_HINTS = ("express", "high speed")


def identify_lifts(ways):
    """
    Accepts a dict of ways and identifies the valid trails.
    Returns a dict containing the valid lifts.
    """
    lifts = {}

    invalid_types = {
        "goods",
        "station",
        "zip_line",
        "explosive",
        "abandoned",
        "pylon",
        "disused",
        "proposed",
        "no",
    }

    excluded_tags = {"disused", "abandoned", "proposed"}

    for way_id, way_values in ways.items():
        tags = way_values.get("tags", {})
        lift = {
            "id": way_id,
            "nodes": way_values.get("nodes"),
            "name": normalize_name(tags.get("name")),
        }

        # Check Validity
        if excluded_tags.intersection(tags):
            continue

        if "aerialway" not in tags:
            continue
        lift_type = tags.get("aerialway")

        if lift_type in invalid_types:
            continue

        lift["lift_type"] = lift_type

        # OSM tag values are free-form; a non-integer ("4;6", "quad", ...)
        # becomes None rather than raising and aborting the mountain ingest
        occupancy = tags.get("aerialway:occupancy")
        lift["occupancy"] = (
            int(occupancy) if occupancy and occupancy.isdigit() else None
        )
        capacity = tags.get("aerialway:capacity")
        capacity = int(capacity) if capacity and capacity.isdigit() else None
        # if hourly capacity is unrealisticly low,
        # assume that it is mixed up with occupancy
        if capacity and capacity < 150:
            lift["occupancy"] = capacity
            capacity = None
        lift["capacity"] = capacity

        # many detachable lifts aren't tagged as such, but their name gives
        # it away ("Express", "High Speed"/"High-Speed"), whatever the case
        name = (lift["name"] or "").lower().replace("-", " ")
        if tags.get("aerialway:detachable") == "yes" or any(
            hint in name for hint in DETACHABLE_NAME_HINTS
        ):
            lift["detachable"] = True
        else:
            lift["detachable"] = False

        if tags.get("aerialway:bubble") == "yes":
            lift["bubble"] = True
        else:
            lift["bubble"] = False

        if tags.get("aerialway:heating") == "yes":
            lift["heating"] = True
        else:
            lift["heating"] = False

        lifts[way_id] = lift

    return {"lifts": lifts}
