import pytest
import requests

from core.connectors import osm_api
from core.connectors.osm_api import OSM, OSMFetchError

EXTRACT = b'<osm><node id="1"/><way id="2"><nd ref="1"/></way></osm>'
BBOX = "-72.7,43.3,-72.6,43.4"


class FakeOSMResponse:
    def __init__(self, status_code=200, content=EXTRACT):
        self.status_code = status_code
        self.content = content


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    """Records retry pauses instead of actually sleeping."""
    slept = []
    monkeypatch.setattr(osm_api.time, "sleep", slept.append)
    return slept


def fake_posts(monkeypatch, *outcomes):
    """
    Replaces requests.post with one that plays back outcomes in order (a
    FakeOSMResponse is returned, an exception is raised); returns the call
    log.
    """
    calls = []
    remaining = list(outcomes)

    def fake_post(url, data=None, timeout=None, headers=None):
        calls.append(data)
        outcome = remaining.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(requests, "post", fake_post)
    return calls


def test_get_returns_content_on_success(monkeypatch):
    def fake_post(url, data=None, timeout=None, headers=None):
        assert url == OSM.BASE_URL
        assert headers == OSM.HEADERS
        # bbox reordered from min_lon,min_lat,max_lon,max_lat to Overpass
        # QL's south,west,north,east
        assert "(43.3,-72.7,43.4,-72.6)" in data["data"]
        assert 'way["piste:type"]' in data["data"]
        assert 'way["aerialway"]' in data["data"]
        assert 'relation["piste:type"]' in data["data"]
        return FakeOSMResponse(200)

    monkeypatch.setattr(requests, "post", fake_post)

    assert OSM().get(BBOX) == EXTRACT


def test_get_raises_on_non_retryable_failure(monkeypatch):
    calls = fake_posts(monkeypatch, FakeOSMResponse(500))

    with pytest.raises(OSMFetchError, match="HTTP 500"):
        OSM().get(BBOX)
    assert len(calls) == 1


def test_get_explains_rate_limit(monkeypatch):
    fake_posts(monkeypatch, FakeOSMResponse(429))

    with pytest.raises(OSMFetchError, match="rate limit"):
        OSM().get(BBOX)


def test_get_retries_on_504_then_succeeds(monkeypatch):
    fake_posts(
        monkeypatch, FakeOSMResponse(504), FakeOSMResponse(504), FakeOSMResponse(200)
    )

    assert OSM().get(BBOX) == EXTRACT


def test_get_gives_up_after_three_504s(monkeypatch):
    calls = fake_posts(monkeypatch, *[FakeOSMResponse(504)] * 3)

    with pytest.raises(OSMFetchError, match=r"HTTP 504.*3 attempts"):
        OSM().get(BBOX)
    assert len(calls) == 3


def test_get_retries_client_timeouts_and_connection_errors(monkeypatch):
    fake_posts(
        monkeypatch,
        requests.Timeout(),
        requests.ConnectionError(),
        FakeOSMResponse(200),
    )

    assert OSM().get(BBOX) == EXTRACT


def test_get_gives_up_after_repeated_timeouts(monkeypatch):
    fake_posts(monkeypatch, *[requests.Timeout()] * 3)

    with pytest.raises(OSMFetchError, match="no response"):
        OSM().get(BBOX)


def test_get_raises_on_overpass_runtime_error_remark(monkeypatch):
    # Overpass reports a server-side timeout as a 200 with a <remark>,
    # truncated wherever it gave up
    body = (
        b'<osm><way id="2"><nd ref="1"/></way>'
        b'<remark> runtime error: Query timed out in "recurse" at line 1 '
        b"after 61 seconds. </remark></osm>"
    )
    fake_posts(monkeypatch, FakeOSMResponse(200, body))

    with pytest.raises(OSMFetchError, match="Query timed out"):
        OSM().get(BBOX)


def test_get_raises_on_empty_extract(monkeypatch):
    fake_posts(monkeypatch, FakeOSMResponse(200, b"<osm></osm>"))

    with pytest.raises(OSMFetchError, match="no trails or lifts"):
        OSM().get(BBOX)


@pytest.mark.parametrize("status", [502, 503])
def test_get_retries_on_502_and_503(monkeypatch, sleeps, status):
    calls = fake_posts(monkeypatch, FakeOSMResponse(status), FakeOSMResponse(200))

    assert OSM().get(BBOX) == EXTRACT
    assert len(calls) == 2
    assert sleeps == [OSM.RETRY_DELAYS[0]]


def test_get_gives_up_after_three_502s_with_backoff(monkeypatch, sleeps):
    calls = fake_posts(monkeypatch, *[FakeOSMResponse(502)] * 3)

    with pytest.raises(OSMFetchError, match=r"down or restarting.*3 attempts"):
        OSM().get(BBOX)
    assert len(calls) == 3
    # paused before each retry, never before the first try or after the last
    assert sleeps == list(OSM.RETRY_DELAYS)


def test_get_does_not_pause_on_first_try_success(monkeypatch, sleeps):
    fake_posts(monkeypatch, FakeOSMResponse(200))

    OSM().get(BBOX)

    assert sleeps == []
