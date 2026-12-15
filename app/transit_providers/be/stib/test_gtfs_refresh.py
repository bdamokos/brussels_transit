"""Offline tests for STIB static GTFS refresh and fallback."""

import asyncio
import io
import json
import os
import threading
import time
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock

import pytest

from . import StibProvider, api, get_stop_names, gtfs, stop_coordinates

STOPS_HEADER = "stop_id,stop_name,stop_lat,stop_lon\n"
OLD_STOPS = STOPS_HEADER + "old,Old stop,50,4\n"
NEW_STOPS = STOPS_HEADER + "new,New stop,50,4\n"
FEED_URL = "https://example.test/gtfs"


@pytest.fixture
def cache(tmp_path, monkeypatch):
    directory = tmp_path / "gtfs"
    directory.mkdir()
    monkeypatch.setattr(gtfs, "GTFS_DIR", directory)
    monkeypatch.setattr(gtfs, "GTFS_STATIC_FEED_URL", FEED_URL)
    monkeypatch.setattr(gtfs, "GTFS_USED_FILES", ["stops.txt", "routes.txt"])
    monkeypatch.setattr(gtfs, "GTFS_CACHE_DURATION", 86400)
    monkeypatch.setattr(gtfs, "mobility_subscription_headers", lambda: {"Test": "stub"})
    (directory / "stops.txt").write_text(OLD_STOPS)
    (directory / "routes.txt").write_text("old routes")
    return directory


def zip_response(files):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return SimpleNamespace(
        status_code=200,
        headers={"content-type": "application/zip"},
        content=data.getvalue(),
    )


def age_file(path):
    aged = time.time() - 2 * gtfs.GTFS_CACHE_DURATION
    os.utime(path, (aged, aged))


@pytest.mark.parametrize("reason", ["age", "feed_info", "calendar", "calendar_dates"])
def test_stale_feed_is_replaced(cache, monkeypatch, reason):
    yesterday = datetime.now(gtfs.GTFS_TIMEZONE).date() - timedelta(days=1)
    if reason == "age":
        # A newer stops.txt must not hide another required file's age.
        age_file(cache / "routes.txt")
    elif reason == "feed_info":
        (cache / "feed_info.txt").write_text(f"feed_end_date\n{yesterday:%Y%m%d}\n")
    elif reason == "calendar":
        (cache / "calendar.txt").write_text(f"service_id,end_date\nWK,{yesterday:%Y%m%d}\n")
    else:
        (cache / "calendar_dates.txt").write_text(
            f"service_id,date,exception_type\nWK,{yesterday:%Y%m%d},1\n"
        )

    download = Mock(
        return_value=zip_response({"stops.txt": NEW_STOPS, "routes.txt": "new routes"})
    )
    monkeypatch.setattr(gtfs.requests, "get", download)
    assert gtfs.ensure_gtfs_data()
    gtfs.wait_for_background_refresh()
    assert (cache / "stops.txt").read_text() == NEW_STOPS
    assert (cache / "routes.txt").read_text() == "new routes"
    assert not (cache / f"{reason}.txt").exists()
    assert gtfs.ensure_gtfs_data()
    download.assert_called_once()


@pytest.mark.parametrize("source", ["feed_info", "calendar_dates"])
def test_feed_is_usable_through_its_last_service_day(cache, monkeypatch, source):
    today = datetime.now(gtfs.GTFS_TIMEZONE).date()
    if source == "feed_info":
        (cache / "feed_info.txt").write_text(f"feed_end_date\n{today:%Y%m%d}\n")
    else:
        yesterday = today - timedelta(days=1)
        (cache / "calendar.txt").write_text(f"service_id,end_date\nWK,{yesterday:%Y%m%d}\n")
        (cache / "calendar_dates.txt").write_text(
            f"service_id,date,exception_type\nWK,{today:%Y%m%d},1\n"
        )
    download = Mock(side_effect=AssertionError("Unnecessary GTFS download"))
    monkeypatch.setattr(gtfs.requests, "get", download)

    assert gtfs.ensure_gtfs_data()
    download.assert_not_called()


@pytest.mark.parametrize("failure", ["network", "partial_zip", "partial_listing"])
def test_failed_download_preserves_existing_feed(cache, monkeypatch, failure):
    age_file(cache / "stops.txt")
    if failure == "network":
        download = Mock(side_effect=gtfs.requests.exceptions.ConnectionError())
    elif failure == "partial_zip":
        download = Mock(return_value=zip_response({"stops.txt": NEW_STOPS}))
    else:
        listing = SimpleNamespace(
            status_code=200,
            headers={"content-type": "application/json"},
            json=lambda: {
                "results": [
                    {"file": {"filename": name, "url": f"https://example.test/{name}"}}
                    for name in ("stops.txt", "routes.txt")
                ]
            },
        )
        download = Mock(side_effect=[
            listing,
            SimpleNamespace(status_code=200, content=NEW_STOPS.encode()),
            SimpleNamespace(status_code=503),
        ])
    monkeypatch.setattr(gtfs.requests, "get", download)
    original_mtime = (cache / "stops.txt").stat().st_mtime_ns

    assert gtfs.ensure_gtfs_data()
    gtfs.wait_for_background_refresh()
    download.assert_called()
    assert (cache / "stops.txt").read_text() == OLD_STOPS
    assert (cache / "stops.txt").stat().st_mtime_ns == original_mtime
    assert (cache / "routes.txt").read_text() == "old routes"
    assert not list(cache.glob(".gtfs-*"))
    download.reset_mock()
    assert gtfs.ensure_gtfs_data()
    gtfs.wait_for_background_refresh()
    download.assert_not_called()


def test_stop_api_refreshes_static_feed_even_with_derived_cache(cache, monkeypatch):
    monkeypatch.setattr(api, "CACHE_DIR", cache.parent)
    monkeypatch.setattr(api, "GTFS_DIR", cache)
    age_file(cache / "stops.txt")
    api.cache_stops(
        {"old": api.Stop(id="old", name="Old stop", lat=50, lon=4)},
        cache.parent / "stops_gtfs.json",
    )
    download = Mock(
        return_value=zip_response({"stops.txt": NEW_STOPS, "routes.txt": "new routes"})
    )
    monkeypatch.setattr(gtfs.requests, "get", download)

    asyncio.run(api.get_stops())  # serves the cached feed and starts the refresh
    gtfs.wait_for_background_refresh()
    assert list(asyncio.run(api.get_stops())) == ["new"]
    download.assert_called_once()


def test_stale_complete_feed_refreshes_without_blocking(cache, monkeypatch):
    age_file(cache / "stops.txt")
    release = threading.Event()

    def held_download(*_args, **_kwargs):
        assert release.wait(10)
        return zip_response({"stops.txt": NEW_STOPS, "routes.txt": "new routes"})

    monkeypatch.setattr(gtfs.requests, "get", Mock(side_effect=held_download))
    result = []
    caller = threading.Thread(target=lambda: result.append(gtfs.ensure_gtfs_data()))
    try:
        caller.start()
        caller.join(5)
        # The caller finished while the download is still held back.
        assert not caller.is_alive()
        assert result == [True]
        assert (cache / "stops.txt").read_text() == OLD_STOPS
    finally:
        release.set()
        caller.join()
        gtfs.wait_for_background_refresh()
    assert (cache / "stops.txt").read_text() == NEW_STOPS


def test_incomplete_cache_backs_off_after_failed_download(cache, monkeypatch):
    (cache / "routes.txt").unlink()
    download = Mock(side_effect=gtfs.requests.exceptions.ConnectionError())
    monkeypatch.setattr(gtfs.requests, "get", download)

    assert not gtfs.ensure_gtfs_data()
    download.assert_called_once()
    assert not gtfs.ensure_gtfs_data()
    download.assert_called_once()


def test_failed_publication_restores_previous_feed(cache, monkeypatch):
    (cache / "feed_info.txt").write_text("feed_end_date\n20991231\n")
    originals = {name: (cache / name).stat().st_mtime_ns for name in ("stops.txt", "routes.txt")}
    monkeypatch.setattr(
        gtfs.requests,
        "get",
        Mock(return_value=zip_response({"stops.txt": NEW_STOPS, "routes.txt": "new routes"})),
    )
    real_replace = Path.replace

    def failing_replace(self, target):
        # Files publish in name order: routes.txt goes live, then stops.txt fails.
        if self.name == "stops.txt" and self.parent.name.startswith(".gtfs-") and Path(target).parent == cache:
            raise OSError("disk full")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_replace)

    assert not gtfs.download_gtfs_data()
    assert (cache / "stops.txt").read_text() == OLD_STOPS
    assert (cache / "routes.txt").read_text() == "old routes"
    assert (cache / "feed_info.txt").exists()
    assert {name: (cache / name).stat().st_mtime_ns for name in originals} == originals
    assert not list(cache.glob(".gtfs-*"))
    assert not list(cache.glob(".rollback-*"))
    assert not (cache / gtfs.DAMAGED_MARKER).exists()


def full_download(monkeypatch):
    monkeypatch.setattr(
        gtfs.requests,
        "get",
        Mock(return_value=zip_response({"stops.txt": NEW_STOPS, "routes.txt": "new routes"})),
    )


def test_failed_backup_move_keeps_live_files(cache, monkeypatch):
    original = (cache / "stops.txt").stat().st_mtime_ns
    full_download(monkeypatch)
    real_replace = Path.replace

    def failing_replace(self, target):
        # routes.txt is published; moving the live stops.txt aside then fails.
        if self == cache / "stops.txt" and Path(target).parent.name.startswith(".rollback-"):
            raise OSError("disk full")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_replace)

    assert not gtfs.download_gtfs_data()
    assert (cache / "stops.txt").read_text() == OLD_STOPS
    assert (cache / "stops.txt").stat().st_mtime_ns == original
    assert (cache / "routes.txt").read_text() == "old routes"
    assert not (cache / gtfs.DAMAGED_MARKER).exists()
    assert not list(cache.glob(".rollback-*"))
    assert gtfs._cache_state(cache)[0]


def test_failed_restoration_marks_cache_unusable_and_keeps_backups(cache, monkeypatch):
    full_download(monkeypatch)
    real_replace = Path.replace

    def failing_replace(self, target):
        target = Path(target)
        if self.name == "stops.txt" and self.parent.name.startswith(".gtfs-") and target.parent == cache:
            raise OSError("disk full")  # publishing stops.txt fails
        if self.name == "routes.txt" and self.parent.name.startswith(".rollback-") and target.parent == cache:
            raise OSError("disk full")  # restoring routes.txt fails too
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_replace)

    age_file(cache / "routes.txt")  # stale but (before this attempt) complete cache
    assert not gtfs._refresh_locked(cache, False)
    assert (cache / gtfs.DAMAGED_MARKER).exists()
    assert gtfs._cache_state(cache) == (False, False)
    kept = list(cache.glob(".rollback-*"))
    assert len(kept) == 1 and (kept[0] / "routes.txt").read_text() == "old routes"

    # A later complete download clears the damage.
    monkeypatch.setattr(Path, "replace", real_replace)
    assert gtfs.download_gtfs_data()
    assert not (cache / gtfs.DAMAGED_MARKER).exists()
    assert (cache / "routes.txt").read_text() == "new routes"


def test_unwritable_marker_leaves_live_feed_untouched(cache, monkeypatch):
    originals = {name: (cache / name).stat().st_mtime_ns for name in ("stops.txt", "routes.txt")}
    full_download(monkeypatch)
    real_touch = Path.touch

    def failing_touch(self, *args, **kwargs):
        if self.name == gtfs.DAMAGED_MARKER:
            raise OSError("read-only")
        return real_touch(self, *args, **kwargs)

    monkeypatch.setattr(Path, "touch", failing_touch)

    assert not gtfs.download_gtfs_data()
    assert (cache / "stops.txt").read_text() == OLD_STOPS
    assert {name: (cache / name).stat().st_mtime_ns for name in originals} == originals
    assert not list(cache.glob(".rollback-*"))


def test_interrupted_publication_makes_cache_unusable(cache):
    # A process killed mid-publication leaves the marker behind.
    (cache / gtfs.DAMAGED_MARKER).write_text("publication in progress\n")
    assert gtfs._cache_state(cache) == (False, False)


def test_failed_retry_keeps_existing_damage_marker(cache, monkeypatch):
    (cache / gtfs.DAMAGED_MARKER).write_text("previous rollback incomplete\n")
    full_download(monkeypatch)
    real_replace = Path.replace

    def failing_replace(self, target):
        if self.name == "stops.txt" and self.parent.name.startswith(".gtfs-") and Path(target).parent == cache:
            raise OSError("disk full")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_replace)

    assert not gtfs.download_gtfs_data()
    assert (cache / "routes.txt").read_text() == "old routes"  # rollback itself succeeded
    assert (cache / gtfs.DAMAGED_MARKER).exists()
    assert gtfs._cache_state(cache) == (False, False)
    assert not list(cache.glob(".rollback-*"))


def test_failed_marker_preparation_keeps_feed_usable(cache, monkeypatch):
    full_download(monkeypatch)
    real_touch = Path.touch

    def half_touch(self, *args, **kwargs):
        if self.name == gtfs.DAMAGED_MARKER:
            real_touch(self, *args, **kwargs)  # created, then the call fails
            raise OSError("no space left")
        return real_touch(self, *args, **kwargs)

    monkeypatch.setattr(Path, "touch", half_touch)

    assert not gtfs.download_gtfs_data()
    assert not (cache / gtfs.DAMAGED_MARKER).exists()
    assert (cache / "stops.txt").read_text() == OLD_STOPS
    assert gtfs._cache_state(cache)[0]


def test_publication_not_reported_until_marker_cleared(cache, monkeypatch):
    full_download(monkeypatch)
    real_unlink = Path.unlink

    def failing_unlink(self, *args, **kwargs):
        if self.name == gtfs.DAMAGED_MARKER:
            raise OSError("read-only")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)

    assert not gtfs._download_gtfs_data(cache)
    assert (cache / gtfs.DAMAGED_MARKER).exists()
    assert gtfs._cache_state(cache) == (False, False)


def test_dated_feed_without_calendar_replaces_old_feed(cache, monkeypatch):
    """STIB's feed from 18 January 2027: dated services, calendar_dates.txt only."""
    today = datetime.now(gtfs.GTFS_TIMEZONE).date()
    age_file(cache / "stops.txt")
    (cache / "calendar.txt").write_text(f"service_id,end_date\nWK,{today:%Y%m%d}\n")
    (cache / "stop_times.txt").write_text("from an earlier version of this app")
    dates = "service_id,date,exception_type\n" + "".join(
        f"S{day:%Y%m%d},{day:%Y%m%d},1\n"
        for day in (today + timedelta(days=n) for n in range(14))
    )
    monkeypatch.setattr(gtfs.requests, "get", Mock(return_value=zip_response({
        "stops.txt": NEW_STOPS,
        "routes.txt": "new routes",
        "calendar_dates.txt": dates,
        "stop_times.txt": "large and unused",
    })))

    assert gtfs.ensure_gtfs_data()
    gtfs.wait_for_background_refresh()
    assert {path.name for path in cache.glob("*.txt")} == {
        "stops.txt", "routes.txt", "calendar_dates.txt"
    }
    assert gtfs._cache_state(cache) == (True, True)
    assert gtfs._feed_end_date(cache) == today + timedelta(days=13)


@pytest.fixture
def coordinates(cache, monkeypatch):
    monkeypatch.setattr(stop_coordinates, "GTFS_DIR", cache)
    monkeypatch.setattr(stop_coordinates, "STOPS_CACHE_FILE", cache.parent / "stops_gtfs.json")
    monkeypatch.setattr(gtfs.requests, "get", Mock(side_effect=AssertionError("No download expected")))

    def publish(*rows):
        (cache / "stops.txt").write_text(STOPS_HEADER + "".join(f"{row}\n" for row in rows))
        later = time.time() + publish.calls  # distinct mtimes, whatever the clock resolution
        publish.calls += 1
        os.utime(cache / "stops.txt", (later, later))

    publish.calls = 1
    return publish


def test_temporary_stop_follows_the_current_feed(coordinates):
    lookup = lambda stop_id: stop_coordinates.get_stop_coordinates(stop_id)["coordinates"]
    coordinates("1040,Regular,50.1,4.1", "1040Z,Temporary,50.2,4.2")
    assert lookup("1040Z") == {"lat": 50.2, "lon": 4.2}
    assert lookup("1040") == {"lat": 50.1, "lon": 4.1}

    cached = stop_coordinates.get_cached_coordinates()
    cached["5054F"] = stop_coordinates.StopCoordinates(50.5, 4.5, "api")
    stop_coordinates.cache_coordinates(cached)
    coordinates("1040,Regular,50.1,4.1", "1040Z,Moved,50.3,4.3")
    assert lookup("1040Z") == {"lat": 50.3, "lon": 4.3}
    assert lookup("5054F") == {"lat": 50.5, "lon": 4.5}  # only the API knows this stop

    coordinates("1040,Regular,50.1,4.1")
    assert lookup("1040Z") == {"lat": 50.1, "lon": 4.1}


def test_feed_published_during_a_lookup_is_used_by_the_next(coordinates, monkeypatch):
    coordinates("1040Z,Temporary,50.2,4.2")
    read = stop_coordinates.ingest_gtfs_stops

    def overtaken(path):
        stops = read(path)
        coordinates("1040Z,Moved,50.3,4.3")
        return stops

    monkeypatch.setattr(stop_coordinates, "ingest_gtfs_stops", overtaken)
    assert stop_coordinates.get_stop_coordinates("1040Z")["coordinates"]["lat"] == 50.2
    monkeypatch.setattr(stop_coordinates, "ingest_gtfs_stops", read)
    assert stop_coordinates.get_stop_coordinates("1040Z")["coordinates"]["lat"] == 50.3


@pytest.fixture
def stop_api(coordinates, monkeypatch):
    """The stop details API, answering with the given (id, name, lat, lon) records it is asked for."""
    names = get_stop_names
    monkeypatch.setattr(names, "cached_stops", {})
    monkeypatch.setattr(names, "STOPS_CACHE_FILE", stop_coordinates.STOPS_CACHE_FILE.with_name("stops.json"))
    monkeypatch.setattr(names, "STOPS_API_URL", "https://example.test/stops")
    monkeypatch.setattr(names, "get_stop_info_from_gtfs", lambda stop_id: None)
    monkeypatch.setattr(names, "mobility_subscription_headers", lambda: {"Ocp-Apim-Subscription-Key": "stub"})

    def answer(*records):
        def get(_url, params, **_kwargs):
            results = [
                {
                    "id": stop_id,
                    "name": json.dumps({"fr": name, "nl": name}),
                    "gpscoordinates": json.dumps({"latitude": lat, "longitude": lon}),
                }
                for stop_id, name, lat, lon in records
                if f'id="{stop_id}"' in params["where"]
            ]
            return SimpleNamespace(
                status_code=200, json=lambda: {"results": results}, raise_for_status=lambda: None
            )

        monkeypatch.setattr(names.requests, "get", get)

    return answer


def test_api_data_of_regular_stop_does_not_move_temporary_stop(coordinates, stop_api):
    coordinates("1040,REGULAR,50.1,4.1", "1040Z,REGULAR,50.2,4.2")
    stop_api(("1040", "Arret", 50.1, 4.1))

    stop = get_stop_names.get_stop_names(["1040Z"])["1040Z"]
    assert stop["name"] == "Arret"
    assert stop["coordinates"] == {"lat": 50.2, "lon": 4.2}
    assert stop_coordinates.get_stop_coordinates("1040Z")["coordinates"] == {"lat": 50.2, "lon": 4.2}


@pytest.mark.parametrize("requested", [["1040", "1040Z"], ["1040Z", "1040"]])
def test_regular_and_temporary_stop_keep_their_own_api_data(coordinates, stop_api, requested):
    coordinates("9999,OTHER,50.9,4.9")  # the feed knows neither
    stop_api(("1040Z", "Temporary", 50.2, 4.2), ("1040", "Regular", 50.1, 4.1))

    stops = get_stop_names.get_stop_names(requested)
    assert stops["1040"]["name"] == "Regular"
    assert stops["1040"]["coordinates"] == {"lat": 50.1, "lon": 4.1}
    assert stops["1040Z"]["name"] == "Temporary"
    assert stops["1040Z"]["coordinates"] == {"lat": 50.2, "lon": 4.2}


def test_feed_overrides_api_position_of_temporary_stop(coordinates, stop_api):
    coordinates("9999,OTHER,50.9,4.9")
    stop_api(("1040Z", "Temporary", 50.2, 4.2))
    get_stop_names.get_stop_names(["1040Z"])
    position = lambda: stop_coordinates.get_stop_coordinates("1040Z")["coordinates"]["lat"]
    assert position() == 50.2  # only the API has it
    coordinates("1040Z,TEMPORARY,50.3,4.3")
    assert position() == 50.3


def test_name_lookup_drops_position_of_temporary_stop_gone_from_the_feed(coordinates, stop_api):
    coordinates("1040,REGULAR,50.1,4.1")
    stop_api()
    get_stop_names.cached_stops["1040Z"] = {
        "names": {"fr": "Arret", "nl": "Halte"},
        "coordinates": {"lat": 50.2, "lon": 4.2},
        "_metadata": {"source": "gtfs"},
    }
    stop = get_stop_names.get_stop_names(["1040Z"])["1040Z"]
    assert stop["coordinates"] == {"lat": 50.1, "lon": 4.1}


def test_api_position_outlives_the_feed_also_with_names_from_gtfs(coordinates, stop_api):
    coordinates("1040,REGULAR,50.1,4.1")
    stop_api(("1040Z", "Temporary", 50.2, 4.2))
    get_stop_names.cached_stops["1040Z"] = {
        "names": {"fr": "Arret", "nl": "Arret"},
        "coordinates": {"lat": None, "lon": None},
        "_metadata": {"source": "gtfs"},
    }
    stop = get_stop_names.get_stop_names(["1040Z"])["1040Z"]
    assert stop["name"] == "Arret"
    assert stop["coordinates"] == {"lat": 50.2, "lon": 4.2}


def test_coordinates_endpoint_prefers_the_regular_stop(coordinates, stop_api):
    coordinates("1040Z,TEMPORARY,50.2,4.2")
    names_cache = get_stop_names.STOPS_CACHE_FILE
    old_names = json.dumps({"1040Z": {"coordinates": {"lat": 50.4, "lon": 4.4}}})
    names_cache.write_text(old_names)
    provider = object.__new__(StibProvider)
    provider.config = {"STOPS_CACHE_FILE": names_cache}
    lookup = lambda stop_id: asyncio.run(provider.get_stop_coordinates(stop_id))["coordinates"]

    stop_api(("1040", "Regular", 50.1, 4.1))
    assert lookup("1040") == {"lat": 50.1, "lon": 4.1}
    names_cache.write_text(old_names)
    get_stop_names.cached_stops.clear()
    stop_coordinates.STOPS_CACHE_FILE.unlink()
    stop_api()
    assert lookup("1040") == {"lat": 50.2, "lon": 4.2}  # nothing but the temporary stop is left
    assert lookup("1040Z") == {"lat": 50.2, "lon": 4.2}  # from the feed, not the old names cache
