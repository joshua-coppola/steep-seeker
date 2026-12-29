import re
import time
from typing import ClassVar

import requests


class OSMFetchError(Exception):
    """
    Raised when Overpass doesn't hand back a usable extract. The message is
    a short, human-readable reason meant to be shown directly to an admin
    (e.g. on the management edit-resort page).
    """


# Overpass reports query-time failures (timeouts, out of memory) as a
# <remark> inside an otherwise well-formed 200 response, rather than via
# the HTTP status -- the response is truncated at the point it failed
_REMARK = re.compile(rb"<remark>\s*(.*?)\s*</remark>", re.DOTALL)


class OSM:
    """Fetches raw OSM XML extracts from the Overpass API."""

    BASE_URL = "https://overpass-api.de/api/interpreter"
    HEADERS: ClassVar[dict[str, str]] = {
        "User-Agent": "SteepSeeker/1.0 (+https://steepseeker.com)"
    }
    ATTEMPTS = 3
    # seconds to wait before each retry -- long enough for a busy or
    # restarting server to recover, without stalling a refresh for minutes
    RETRY_DELAYS = (5, 15)
    # transient server-side failures, worth another try: 502/503 come from
    # the proxy in front of Overpass when the backend is overloaded or
    # restarting, 504 is Overpass's own "server busy / query timed out"
    RETRYABLE_STATUSES: ClassVar[dict[int, str]] = {
        502: "Overpass's server is down or restarting (HTTP 502)",
        503: "Overpass's server is unavailable (HTTP 503)",
        504: "Overpass timed out (HTTP 504)",
    }

    def __init__(self, timeout: int = 60):
        self.timeout = timeout

    def get(self, bounding_box: str) -> bytes:
        """
        Fetch a raw OSM XML extract for the given bounding box
        ("min_lon,min_lat,max_lon,max_lat"), filtered server-side to just
        piste (trail) and aerialway (lift) ways/relations plus their
        referenced nodes -- osm.trail_parser never reads any other tag,
        and everything else OSM has mapped in a resort's bounding box
        (roads, buildings, land use, etc.) is the large majority of a
        full bounding-box dump by both way count and download size.
        Verified against real resorts (including one with relation-merged
        trails): identical parsed trails/lifts, 16-27x smaller download.

        Makes up to ATTEMPTS tries, pausing RETRY_DELAYS between them, on
        a RETRYABLE_STATUSES response (502/503/504) or a client-side
        timeout / dropped connection, and gives up immediately on any other
        non-200 status. Raises OSMFetchError, with the reason, if no usable extract
        came back -- including a 200 whose body carries an Overpass runtime
        error, or one with no ways in it at all.
        """
        min_lon, min_lat, max_lon, max_lat = bounding_box.split(",")
        # Overpass QL's (bbox) filter is (south,west,north,east), unlike
        # the "min_lon,min_lat,max_lon,max_lat" convention used elsewhere
        # in this codebase (get_bounding_box, the old /api/map bbox param)
        overpass_bbox = f"{min_lat},{min_lon},{max_lat},{max_lon}"
        query = (
            f"[out:xml][timeout:{self.timeout}];"
            f'(way["piste:type"]({overpass_bbox});'
            f'way["aerialway"]({overpass_bbox});'
            f'relation["piste:type"]({overpass_bbox}););'
            "(._;>;);"
            "out body;"
        )

        last_failure = ""
        for attempt in range(self.ATTEMPTS):
            if attempt:
                time.sleep(self.RETRY_DELAYS[min(attempt, len(self.RETRY_DELAYS)) - 1])
            try:
                response = requests.post(
                    self.BASE_URL,
                    data={"data": query},
                    # a little longer than the server-side [timeout:], so
                    # Overpass gets to report its own timeout first
                    timeout=self.timeout + 10,
                    headers=self.HEADERS,
                )
            except requests.Timeout:
                last_failure = f"no response from Overpass within {self.timeout + 10}s"
                continue
            except requests.ConnectionError as exc:
                last_failure = (
                    f"couldn't connect to Overpass ({exc.__class__.__name__})"
                )
                continue

            if response.status_code in self.RETRYABLE_STATUSES:
                last_failure = self.RETRYABLE_STATUSES[response.status_code]
                continue
            if response.status_code != 200:
                raise OSMFetchError(self._status_reason(response))

            return self._check_content(response.content)

        raise OSMFetchError(f"{last_failure}, gave up after {self.ATTEMPTS} attempts")

    @staticmethod
    def _status_reason(response) -> str:
        if response.status_code == 429:
            return "Overpass rate limit hit (HTTP 429) -- wait a minute and try again"
        if response.status_code == 400:
            return "Overpass rejected the query (HTTP 400) -- check the bounding box"
        return f"Overpass returned HTTP {response.status_code}"

    @staticmethod
    def _check_content(content: bytes) -> bytes:
        remark = _REMARK.search(content)
        if remark and b"error" in remark.group(1).lower():
            detail = remark.group(1).decode("utf-8", "replace")
            raise OSMFetchError(f"Overpass reported an error: {detail}")
        if b"<way " not in content:
            raise OSMFetchError(
                "the extract has no trails or lifts -- is the bounding box right?"
            )
        return content
