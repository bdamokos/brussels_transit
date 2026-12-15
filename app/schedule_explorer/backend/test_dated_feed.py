"""STIB feeds from 18 January 2027: trips dated per day, planned works included, no calendar.txt."""

from datetime import date, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from . import gtfs_loader as loader
from . import main

# Two Mondays and the Tuesday between them. Works on the first Monday: A-Z-C instead of A-B-C.
MONDAY, TUESDAY, NEXT_MONDAY = "20270118", "20270119", "20270125"


@pytest.fixture
def client(tmp_path, monkeypatch):
    trips = [
        (f"1{MONDAY}", f"S{MONDAY}", "08:00", "A Z C"),
        (f"2{MONDAY}", f"S{MONDAY}", "24:05", "A Z C"),
        (f"1{TUESDAY}", f"S{TUESDAY}", "08:10", "A B C"),
        (f"1{NEXT_MONDAY}", f"S{NEXT_MONDAY}", "08:20", "A B C"),
        (f"2{NEXT_MONDAY}", f"S{NEXT_MONDAY}", "09:20", "A B C"),
    ]
    files = {
        "agency.txt": "agency_id,agency_name,agency_url,agency_timezone\nS,STIB,https://example.test,Europe/Brussels\n",
        "stops.txt": "stop_id,stop_name,stop_lat,stop_lon\n"
        + "".join(f"{s},Stop {s},50.8,4.3\n" for s in ("A", "B", "Z", "C")),
        "routes.txt": "route_id,route_short_name,route_long_name,route_type\nR,55,Line 55,0\n",
        "trips.txt": "route_id,service_id,trip_id,direction_id\n"
        + "".join(f"R,{service},{trip},0\n" for trip, service, _, _ in trips),
        "stop_times.txt": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
        + "".join(
            f"{trip},{start[:3]}{int(start[3:]) + n:02}:00,{start[:3]}{int(start[3:]) + n:02}:00,{stop},{n}\n"
            for trip, _, start, stops in trips
            for n, stop in enumerate(stops.split(), start=0)
        ),
        "calendar_dates.txt": "service_id,date,exception_type\n"
        + "".join(f"S{d},{d},1\n" for d in (MONDAY, TUESDAY, NEXT_MONDAY)),
    }
    for name, content in files.items():
        (tmp_path / name).write_text(content)

    async def ready(provider_id, auto_download=False):
        return True, "OK", SimpleNamespace(raw_id=provider_id)

    monkeypatch.setattr(main, "feed", loader.load_feed(tmp_path))
    monkeypatch.setattr(main, "ensure_provider_loaded", ready)
    client = TestClient(main.app)
    yield client
    client.close()


def trip_ids(client, day):
    response = client.get("/routes", params={"from_station": "A", "to_station": "C", "date": day})
    assert response.status_code == 200, response.text
    return {route["trip_id"] for route in response.json()["routes"]}


def test_date_selects_that_day_and_not_the_same_weekday(client):
    assert trip_ids(client, "2027-01-18") == {f"1{MONDAY}", f"2{MONDAY}"}
    assert trip_ids(client, "2027-01-25") == {f"1{NEXT_MONDAY}", f"2{NEXT_MONDAY}"}
    assert trip_ids(client, "2027-01-20") == set()  # inside the feed, nothing runs
    # Beyond the 14-day horizon the weekday is the best guess, as with any other feed.
    assert len(trip_ids(client, "2027-02-01")) == 4


def test_calendar_exceptions_apply_to_one_date():
    calendar = loader.Calendar(
        "WK", True, True, True, True, True, False, False, datetime(2027, 1, 4), datetime(2027, 1, 31)
    )
    feed = loader.FlixbusFeed(stops={}, routes=[], calendars={"WK": calendar})
    feed.calendar_dates = [
        loader.CalendarDate("WK", datetime(2027, 1, 18), 2),
        loader.CalendarDate("SUN", datetime(2027, 1, 18), 1),
    ]
    assert feed.active_service_ids(date(2027, 1, 18)) == {"SUN"}
    assert feed.active_service_ids(date(2027, 1, 19)) == {"WK"}
    assert feed.active_service_ids(date(2027, 1, 23)) == set()
    assert feed.active_service_ids(date(2027, 2, 1)) is None


def test_direction_uses_most_common_pattern_not_the_diverted_first_trip(client):
    assert [stop.stop.id for stop in main.feed.routes[0].stops] == ["A", "B", "C"]


@pytest.mark.parametrize(
    "now,expected",
    [
        ("2027-01-18T07:55:00", [("08:00:00", "5'"), ("24:05:00", "970'")]),
        # After midnight yesterday's last trip is still due; today's follow.
        ("2027-01-19T00:01:00", [("24:05:00", "4'"), ("08:10:00", "489'")]),
        ("2027-01-25T07:55:00", [("08:20:00", "25'"), ("09:20:00", "85'")]),
    ],
)
def test_waiting_times_only_use_services_running_now(client, monkeypatch, now, expected):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(now).replace(tzinfo=tz)

    monkeypatch.setattr(main, "datetime", FrozenDatetime)
    response = client.get("/api/stib/waiting_times", params={"stop_id": "A", "limit": 5})
    assert response.status_code == 200, response.text
    arrivals = response.json()["stops_data"]["A"]["lines"]["R"]["Stop C"]
    assert [(a["scheduled_time"], a["scheduled_minutes"]) for a in arrivals] == expected
