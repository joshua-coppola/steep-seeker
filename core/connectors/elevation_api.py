import time
from math import ceil

import requests
from rich.progress import track

from core.connectors.database import CACHE_DB_PATH, cursor
from core.datamodels.database import CacheTable

# Stays under SQLite's lowest default bound-variable limit (32766 since
# 3.32), however many points a resort's prefetch batch holds
CACHE_QUERY_CHUNK = 30000


def _coord_text(value: float) -> str:
    """
    A coordinate written the way shapely's WKT writes it: Python's
    shortest round-trip repr, minus a trailing ".0" (shapely writes
    -105.0 as "-105"). float() first, since repr(np.float64) is
    "np.float64(...)" on numpy 2. Only exact for the plain-decimal range
    (no exponent notation), which every coordinate rounded to 6 places
    and between 1e-4 and 1e16 in magnitude is -- i.e. all of them here.
    """
    text = repr(float(value))
    return text.removesuffix(".0")


def cache_key(lon: float, lat: float) -> str:
    """
    The CachedPoints key for an already-rounded coordinate -- byte-for-byte
    str(shapely.Point(lon, lat)), which is how every existing row was
    keyed, but ~20x faster to build. Building a shapely Point per lookup
    used to dominate a resort refresh (~170k of them for a large resort).
    """
    return f"POINT ({_coord_text(lon)} {_coord_text(lat)})"


class Elevation:
    last_called = 0.0
    # rich only allows one live display at a time; a caller that already has
    # its own progress bar running (e.g. management_routes._bulk_refresh)
    # sets this False for the duration so this inner one doesn't collide
    show_progress = True

    def __init__(self, timeout: int = 30):
        self.timeout = timeout
        # (lon, lat) -> elevation for every point this instance has already
        # resolved. OSMProcessor prefetches a resort's points in one batch
        # and then asks again per trail while assembling; those repeat asks
        # are answered from here instead of re-querying the cache DB.
        self._resolved: dict[tuple[float, float], float] = {}

    def get(
        self,
        nodes: list[tuple[float, float]],
        spacing: int = 100,
    ) -> list[tuple[float, float, float]] | None:
        """
        Takes in a list of [lon, lat] nodes and queries the elevation API to get
        an elevation for each node. Returns a list of [lon, lat, elevation].
        Uses this instance's already-resolved points, then the cache DB,
        and only then the API.
        """
        if not nodes:
            return []

        # Round before using as a cache key; float() so numpy coordinates
        # come back as plain floats either way
        nodes = [(float(round(lon, 6)), float(round(lat, 6))) for lon, lat in nodes]

        # deduplicated but in input order, so API requests go out in the
        # order the points were given
        unresolved = list(
            dict.fromkeys(node for node in nodes if node not in self._resolved)
        )
        if unresolved:
            self._resolve(unresolved, spacing)

        return [[lon, lat, self._resolved.get((lon, lat))] for lon, lat in nodes]

    def _resolve(self, nodes: list[tuple[float, float]], spacing: int) -> None:
        """
        Looks nodes up in the cache DB, fetches any still missing from the
        API (caching them), and records them all in self._resolved.
        """
        keyed = {cache_key(lon, lat): (lon, lat) for lon, lat in nodes}
        keys = list(keyed)

        found: set[str] = set()
        with cursor(CACHE_DB_PATH, dict_cursor=False) as cur:
            for start in range(0, len(keys), CACHE_QUERY_CHUNK):
                chunk = keys[start : start + CACHE_QUERY_CHUNK]
                placeholders = ",".join("?" * len(chunk))
                query = f"SELECT {CacheTable.point}, {CacheTable.elevation} FROM CachedPoints WHERE {CacheTable.point} IN ({placeholders})"
                for point_str, elevation in cur.execute(query, chunk):
                    self._resolved[keyed[point_str]] = elevation
                    found.add(point_str)

        uncached_nodes = [keyed[key] for key in keys if key not in found]
        if not uncached_nodes:
            return

        api_data = self._query_api(uncached_nodes, spacing)
        with cursor(CACHE_DB_PATH, dict_cursor=False) as cur:
            cache_data = []
            for lon, lat, elevation in api_data:
                self._resolved[(lon, lat)] = elevation
                cache_data.append((cache_key(lon, lat), elevation))

            cur.executemany(
                f"INSERT OR REPLACE INTO CachedPoints ({CacheTable.point}, {CacheTable.elevation}) VALUES (?, ?)",
                cache_data,
            )

    def _query_api(
        self, nodes: list[tuple[float, float]], spacing: int = 100
    ) -> list[tuple[float, float, float]]:
        """
        Internal method to query the elevation API.
        """

        def divide_chunks(full_list, n):
            for i in range(0, len(full_list), n):
                yield full_list[i : i + n]

        url = "https://api.opentopodata.org/v1/ned10m?locations={}"
        results: list[tuple[float, float, float]] = []

        for chunk in track(
            divide_chunks(nodes, spacing),
            total=ceil(len(nodes) / spacing),
            description=f"Fetching elevation for {len(nodes)} points",
            disable=not Elevation.show_progress,
        ):
            # Build location string like "lat,lon|lat,lon|..."
            coords_str = "|".join(f"{lat},{lon}" for lon, lat in chunk)

            # Respect 1 req/s rate limit
            elapsed = time.monotonic() - Elevation.last_called
            if elapsed < 1.0:
                time.sleep(1.0 - elapsed)

            response = requests.get(url.format(coords_str), timeout=self.timeout)
            Elevation.last_called = time.monotonic()

            if response.status_code != 200:
                raise RuntimeError(
                    f"Elevation API call failed with {response.status_code}: {response.text}"
                )

            data = response.json()["results"]

            # Pair back to (lat, lon) from chunk
            for (lon, lat), entry in zip(chunk, data):
                results.append([lon, lat, entry["elevation"]])

        return results
