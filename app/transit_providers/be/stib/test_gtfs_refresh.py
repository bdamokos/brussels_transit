"""Offline tests for STIB static GTFS refresh and fallback."""

import asyncio
import io
import os
import time
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from . import api, gtfs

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
    download.assert_called()
    assert (cache / "stops.txt").read_text() == OLD_STOPS
    assert (cache / "stops.txt").stat().st_mtime_ns == original_mtime
    assert (cache / "routes.txt").read_text() == "old routes"
    assert not list(cache.glob(".gtfs-*"))
    download.reset_mock()
    assert gtfs.ensure_gtfs_data()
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

    assert list(asyncio.run(api.get_stops())) == ["new"]
    download.assert_called_once()
