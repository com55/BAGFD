"""The announced Japan maintenance window: reading it, deferring by it, and telling the caller."""
import copy
import pickle
from datetime import datetime, timedelta, timezone

import pytest
import requests

from bagfd import BlueArchiveGameFilesDownloader, ResourceUnavailableError, fetchers, yostar
from bagfd.database import get_stored_version, init_database, set_cached_japan_api_url, update_version
from bagfd.maintenance import MAX_DEFER, defer_after_failure, japan_maintenance_end

JST = timezone(timedelta(hours=9))
INFO_URL = "https://info.test/server.json"
NOTICE_URL = "https://notice.test/index.json"
ROOT = "https://cdn.test/root"
SERVER_INFO = {"ConnectionGroups": [{
    "ManagementDataUrl": NOTICE_URL,
    "OverrideConnectionGroups": [{}, {"AddressablesCatalogUrlRoot": ROOT}],
}]}


class Response:
    def __init__(self, data=None, status=200):
        self._data, self.status_code = data, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error")

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


class Session:
    """Answers from a table; every other address is refused like the closed CDN does."""

    def __init__(self, pages):
        self.pages, self.asked = pages, []

    def get(self, url, **_kwargs):
        self.asked.append(url)
        return self.pages.get(url, Response(status=403))


def naive_japan(offset):
    """As the game writes it: Japan time, no zone."""
    return (datetime.now(JST) + offset).replace(tzinfo=None).isoformat(timespec="seconds")


def notice(start, end):
    return Response({"Maintenance": {"StartDate": naive_japan(start), "EndDate": naive_japan(end), "Text": "x"}})


HOUR = timedelta(hours=1)


def test_the_window_is_read_as_japan_time():
    session = Session({INFO_URL: Response(SERVER_INFO), NOTICE_URL: notice(-HOUR, 3 * HOUR)})
    end = japan_maintenance_end(session, server_info_url=INFO_URL)
    assert end.tzinfo is timezone.utc
    assert abs(end - datetime.now(timezone.utc) - 3 * HOUR) < timedelta(seconds=5)
    assert japan_maintenance_end(session, server_info=SERVER_INFO) == end


@pytest.mark.parametrize("start, end", [(-3 * HOUR, -HOUR), (HOUR, 3 * HOUR)])
def test_a_past_or_coming_maintenance_is_not_one(start, end):
    assert japan_maintenance_end(Session({NOTICE_URL: notice(start, end)}), server_info=SERVER_INFO) is None


@pytest.mark.parametrize("page", [
    Response(status=403), Response(ValueError("not JSON")), Response([]), Response({}), Response({"Maintenance": None}),
    Response({"Maintenance": {"StartDate": "soon", "EndDate": "later"}}),
])
def test_anything_unreadable_confirms_nothing(page):
    assert japan_maintenance_end(Session({NOTICE_URL: page}), server_info=SERVER_INFO) is None
    assert japan_maintenance_end(Session({INFO_URL: page}), server_info_url=INFO_URL) is None
    assert japan_maintenance_end(Session({}), server_info_url=None) is None


def test_the_wait_follows_the_announcement_but_looks_again_within_an_hour():
    default, now = timedelta(minutes=10), datetime.now(timezone.utc)
    assert defer_after_failure(None, default) == default
    assert defer_after_failure(now + 5 * HOUR, default) == MAX_DEFER
    assert timedelta(minutes=24) < defer_after_failure(now + timedelta(minutes=25), default) <= timedelta(minutes=25)


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "catalog.db"
    init_database(path)
    set_cached_japan_api_url(path, "1.0", INFO_URL)
    monkeypatch.setattr(yostar, "get_yostar_base_config", lambda session: {"game_latest_version": "1.0"})
    monkeypatch.setattr(yostar, "japan_build_version", lambda config: "1.0")
    return path


def defer_minutes(path, target):
    import sqlite3
    with sqlite3.connect(path) as conn:
        value = conn.execute("SELECT defer_until FROM target_versions WHERE platform = ?", (target,)).fetchone()[0]
    return (datetime.fromisoformat(value) - datetime.now()).total_seconds() / 60


@pytest.mark.parametrize("pages, minutes", [
    ({NOTICE_URL: notice(-HOUR, 5 * HOUR)}, 60),
    ({NOTICE_URL: notice(-HOUR, timedelta(minutes=30))}, 30),
    ({}, 10),
])
def test_a_refused_catalog_is_deferred_by_the_announcement_asked_once(db, pages, minutes):
    targets = ["japan-android", "japan-ios", "japan-windows"]
    for target in targets:
        update_version(db, target, "0.9")
    session = Session({INFO_URL: Response(SERVER_INFO), **pages})
    fetchers.fetch_japan_servers(session, db, check_interval=timedelta(0), requested_targets=targets)
    for target in targets:
        assert defer_minutes(db, target) == pytest.approx(minutes, abs=1)
        assert get_stored_version(db, target) == "0.9"
    assert session.asked.count(NOTICE_URL) == 1


def test_a_first_fetch_during_maintenance_says_until_when(db):
    session = Session({INFO_URL: Response(SERVER_INFO), NOTICE_URL: notice(-HOUR, 2 * HOUR)})
    with pytest.raises(ResourceUnavailableError) as raised:
        fetchers.fetch_japan_servers(session, db, requested_targets=["japan-ios"])
    assert raised.value.maintenance_until is not None and "under maintenance until" in str(raised.value)


def test_the_error_is_plain_without_a_window_and_survives_copying():
    assert ResourceUnavailableError("x").maintenance_until is None and str(ResourceUnavailableError("x")) == "x"
    error = ResourceUnavailableError("x", maintenance_until=datetime(2026, 12, 23, 21, tzinfo=JST))
    for twin in (copy.copy(error), pickle.loads(pickle.dumps(error))):
        assert (str(twin), twin.maintenance_until) == (str(error), error.maintenance_until)
        assert str(twin).count("under maintenance") == 1


def test_the_message_uses_the_machines_own_time(monkeypatch):
    import time
    monkeypatch.setenv("TZ", "Asia/Bangkok")
    time.tzset()
    try:
        error = ResourceUnavailableError("x", maintenance_until=datetime(2026, 12, 23, 12, tzinfo=timezone.utc))
        assert "until 2026-12-23 19:00 +07" in str(error)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_the_client_answers_for_japan_and_has_no_source_for_global(tmp_path):
    client = BlueArchiveGameFilesDownloader(data_dir=tmp_path)
    client.session = Session({INFO_URL: Response(SERVER_INFO), NOTICE_URL: notice(-HOUR, HOUR)})
    assert client.get_maintenance_end("japan") is None  # no server info known yet
    set_cached_japan_api_url(client.db_path, "1.0", INFO_URL)
    assert client.get_maintenance_end("japan") > datetime.now(timezone.utc)
    asked = len(client.session.asked)
    assert client.get_maintenance_end("global") is None and len(client.session.asked) == asked
    with pytest.raises(ValueError):
        client.get_maintenance_end("korea")
