"""Tests for service_days calculation with post-midnight stop times (#36) and
endpoint parity between /routes and Stop Explorer (#33)."""

from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from . import gtfs_loader as loader
from . import main


def _write_gtfs(tmp_path, *, routes, trips, stop_times, calendar=None, calendar_dates=None):
    files = {
        "agency.txt": (
            "agency_id,agency_name,agency_url,agency_timezone\n"
            "S,STIB,https://example.test,Europe/Brussels\n"
        ),
        "stops.txt": (
            "stop_id,stop_name,stop_lat,stop_lon\n"
            "A,Stop A,50.84,4.35\n"
            "B,Stop B,50.85,4.36\n"
            "C,Stop C,50.86,4.37\n"
        ),
        "routes.txt": (
            "route_id,route_short_name,route_long_name,route_type\n" + routes
        ),
        "trips.txt": (
            "route_id,service_id,trip_id,direction_id\n" + trips
        ),
        "stop_times.txt": (
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n" + stop_times
        ),
    }
    if calendar is not None:
        files["calendar.txt"] = (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
            "start_date,end_date\n" + calendar
        )
    if calendar_dates is not None:
        files["calendar_dates.txt"] = (
            "service_id,date,exception_type\n" + calendar_dates
        )
    for name, content in files.items():
        (tmp_path / name).write_text(content)
    return tmp_path


def _make_client(monkeypatch, feed):
    async def ready(provider_id, auto_download=False):
        return True, "OK", SimpleNamespace(raw_id=provider_id)

    monkeypatch.setattr(main, "feed", feed)
    monkeypatch.setattr(main, "ensure_provider_loaded", ready)
    return TestClient(main.app)


def test_post_midnight_night_bus_service_days_and_waiting_times(tmp_path, monkeypatch):
    """STIB night bus N06: Friday/Saturday service_id with 24:30/25:15 stop times
    actually operates on Saturday and Sunday mornings without breaking GTFS lookups."""
    gtfs_dir = _write_gtfs(
        tmp_path,
        routes="N06,N06,Gare Centrale - Musee du Tram,3\n",
        trips=(
            "N06,S_NOCTIS,T1,0\n"
            "N06,S_NOCTIS,T2,0\n"
        ),
        stop_times=(
            "T1,24:30:00,24:30:00,A,1\n"
            "T1,24:50:00,24:50:00,B,2\n"
            "T1,25:15:00,25:15:00,C,3\n"
            "T2,25:15:00,25:15:00,A,1\n"
            "T2,25:35:00,25:35:00,B,2\n"
            "T2,26:00:00,26:00:00,C,3\n"
        ),
        # Jan 2027: 2027-01-08 is Friday, 2027-01-09 is Saturday.
        calendar="S_NOCTIS,0,0,0,0,1,1,0,20270108,20270116\n",
    )

    cold_feed = loader.load_feed(gtfs_dir)
    warm_feed = loader.load_feed(gtfs_dir)

    for feed in (cold_feed, warm_feed):
        route = feed.routes[0]
        assert route.service_days == ["saturday", "sunday"]
        assert route.service_days_explicit == ["Friday", "Saturday"]
        assert [d.strftime("%Y-%m-%d") for d in route.valid_calendar_days] == [
            "2027-01-09",
            "2027-01-10",
            "2027-01-16",
            "2027-01-17",
        ]
        # GTFS service-date lookup must stay unshifted for active_service_ids.
        assert feed.active_service_ids(date(2027, 1, 8)) == {"S_NOCTIS"}
        assert feed.active_service_ids(date(2027, 1, 9)) == {"S_NOCTIS"}
        assert feed.active_service_ids(date(2027, 1, 10)) == set()

    with _make_client(monkeypatch, warm_feed) as client:
        stop_explorer = client.get("/api/stib/stations/A/routes")
        assert stop_explorer.status_code == 200
        assert stop_explorer.json()[0]["service_days"] == ["Saturday", "Sunday"]

        for params in (
            {"from_station": "A", "to_station": "C"},
            {"from_station": "A", "to_station": "C", "date": "2027-01-08"},
            {"from_station": "A", "to_station": "C", "date": "2027-02-05"},
        ):
            routes_resp = client.get("/routes", params=params)
            assert routes_resp.status_code == 200
            routes_payload = routes_resp.json()["routes"]
            assert len(routes_payload) == 2
            assert all(
                r["service_days"] == ["Saturday", "Sunday"] for r in routes_payload
            )

        # Verify waiting_times after_midnight lookup still finds Friday's 24:30 trip
        # on Saturday 00:15 and Saturday's 24:30 trip on Sunday 00:15.
        def waiting_at(now_iso):
            class FrozenDatetime(datetime):
                @classmethod
                def now(cls, tz=None):
                    local = datetime.fromisoformat(now_iso).replace(
                        tzinfo=ZoneInfo("Europe/Brussels")
                    )
                    return local.astimezone(tz) if tz else local.replace(tzinfo=None)

            monkeypatch.setattr(main, "datetime", FrozenDatetime)
            resp = client.get(
                "/api/stib/waiting_times", params={"stop_id": "A", "limit": 2}
            )
            assert resp.status_code == 200, resp.text
            line = resp.json()["stops_data"]["A"]["lines"].get("N06", {})
            return [
                (a["scheduled_time"], a["scheduled_minutes"])
                for a in line.get("Stop C", [])
            ]

        assert waiting_at("2027-01-08T23:50:00") == [("24:30:00", "40'"), ("25:15:00", "85'")]
        assert waiting_at("2027-01-09T00:15:00") == [("24:30:00", "15'"), ("25:15:00", "60'")]
        assert waiting_at("2027-01-10T00:15:00") == [("24:30:00", "15'"), ("25:15:00", "60'")]
        assert waiting_at("2027-01-11T00:15:00") == []


def test_midnight_spanning_multiday_and_mixed_services(tmp_path):
    """Stop-time day offsets are computed per service_id so spanning trips keep both
    days, >=48:00 trips advance by 2 days, and daytime services are never shifted."""
    gtfs_dir = _write_gtfs(
        tmp_path,
        routes=(
            "SPAN,S1,Midnight Span,3\n"
            "MULTI,M1,Multi Day,2\n"
            "MIXED,X1,Day And Late Night,3\n"
        ),
        trips=(
            "SPAN,S_FRI,T_SPAN,0\n"
            "MULTI,S_MON,T_MULTI,0\n"
            "MIXED,S_MON_THU,T_DAY,0\n"
            "MIXED,S_FRI,T_NIGHT,0\n"
        ),
        stop_times=(
            "T_SPAN,23:50:00,23:50:00,A,1\n"
            "T_SPAN,24:15:00,24:15:00,B,2\n"
            "T_MULTI,08:00:00,08:00:00,A,1\n"
            "T_MULTI,25:00:00,25:00:00,B,2\n"
            "T_MULTI,49:00:00,49:00:00,C,3\n"
            "T_DAY,08:00:00,08:00:00,A,1\n"
            "T_DAY,08:20:00,08:20:00,B,2\n"
            "T_NIGHT,24:30:00,24:30:00,A,1\n"
            "T_NIGHT,25:00:00,25:00:00,B,2\n"
        ),
        # 2027-01-04 Mon .. 2027-01-10 Sun
        calendar=(
            "S_MON,1,0,0,0,0,0,0,20270104,20270110\n"
            "S_MON_THU,1,1,1,1,0,0,0,20270104,20270110\n"
            "S_FRI,0,0,0,0,1,0,0,20270104,20270110\n"
        ),
    )

    feed = loader.load_feed(gtfs_dir)
    by_route = {r.route_id: r for r in feed.routes}

    assert by_route["SPAN"].service_days == ["friday", "saturday"]
    assert by_route["MULTI"].service_days == ["monday", "tuesday", "wednesday"]
    # Daytime Mon-Thu stays Mon-Thu; Friday >=24:00 shifts to Saturday (not Friday).
    assert by_route["MIXED"].service_days == [
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "saturday",
    ]


def test_calendar_dates_exceptions_with_post_midnight_trips(tmp_path):
    """calendar_dates additions (including outside calendar.txt range) and removals
    are applied before shifting by stop-time offsets."""
    gtfs_dir = _write_gtfs(
        tmp_path,
        routes=(
            "N06,N06,Night With Exceptions,3\n"
            "DEAD,D0,Cancelled Route,3\n"
        ),
        trips=(
            "N06,S_WE,T_N06,0\n"
            "DEAD,S_DEAD,T_DEAD,0\n"
        ),
        stop_times=(
            "T_N06,24:30:00,24:30:00,A,1\n"
            "T_N06,25:00:00,25:00:00,B,2\n"
            "T_DEAD,09:00:00,09:00:00,A,1\n"
            "T_DEAD,09:15:00,09:15:00,B,2\n"
        ),
        # 2027-01-08 Fri, 2027-01-09 Sat; 2027-01-04 Mon.
        calendar=(
            "S_WE,0,0,0,0,1,1,0,20270108,20270109\n"
            "S_DEAD,1,0,0,0,0,0,0,20270104,20270104\n"
        ),
        calendar_dates=(
            # Remove Fri 2027-01-08 -> cancels Saturday morning 2027-01-09.
            "S_WE,20270108,2\n"
            # Add Wed 2027-01-13 (outside end_date) -> adds Thursday morning 2027-01-14.
            "S_WE,20270113,1\n"
            # Remove the only active day of S_DEAD.
            "S_DEAD,20270104,2\n"
        ),
    )

    feed = loader.load_feed(gtfs_dir)
    by_route = {r.route_id: r for r in feed.routes}
    assert by_route["N06"].service_days == ["thursday", "sunday"]
    assert [d.strftime("%Y-%m-%d") for d in by_route["N06"].valid_calendar_days] == [
        "2027-01-10",
        "2027-01-14",
    ]
    assert by_route["DEAD"].service_days == []
    assert by_route["DEAD"].valid_calendar_days == []


def test_calendar_dates_only_feed_with_post_midnight_trips(tmp_path, monkeypatch):
    """calendar_dates-only feeds (no calendar.txt) shift post-midnight trips and
    respect type-2 removals identically across /routes and stop explorer."""
    gtfs_dir = _write_gtfs(
        tmp_path,
        routes="N06,N06,Dated Night Bus,3\n",
        trips=(
            "N06,S_FRI,T_FRI,0\n"
            "N06,S_SAT,T_SAT,0\n"
            "N06,S_CANCELLED,T_CAN,0\n"
        ),
        stop_times=(
            "T_FRI,24:30:00,24:30:00,A,1\n"
            "T_FRI,25:00:00,25:00:00,C,2\n"
            "T_SAT,24:30:00,24:30:00,A,1\n"
            "T_SAT,25:00:00,25:00:00,C,2\n"
            "T_CAN,08:00:00,08:00:00,A,1\n"
            "T_CAN,08:15:00,08:15:00,C,2\n"
        ),
        calendar=None,
        calendar_dates=(
            "S_FRI,20270108,1\n"
            "S_SAT,20270109,1\n"
            "S_CANCELLED,20270106,1\n"
            "S_CANCELLED,20270106,2\n"
        ),
    )

    feed = loader.load_feed(gtfs_dir)
    with _make_client(monkeypatch, feed) as client:
        stop_days = client.get("/stations/A/routes").json()[0]["service_days"]
        assert stop_days == ["Saturday", "Sunday"]

        routes_resp = client.get(
            "/routes",
            params={"from_station": "A", "to_station": "C", "date": "2027-01-08"},
        )
        assert routes_resp.status_code == 200
        routes = routes_resp.json()["routes"]
        assert [r["trip_id"] for r in routes] == ["T_FRI"]
        assert routes[0]["service_days"] == stop_days


def test_routes_and_stop_explorer_service_days_parity(tmp_path, monkeypatch):
    """Issue #33: /routes returns the route's full service_days (matching Stop Explorer,
    bbox, and route search), not just the single service running on the selected date."""
    gtfs_dir = _write_gtfs(
        tmp_path,
        routes="36,36,Gare Centrale - Musee du Tram,3\n",
        trips=(
            # Direction 0 runs Tuesday & Friday; Direction 1 adds Saturday.
            "36,S_TUE,T_TUE,0\n"
            "36,S_FRI,T_FRI,0\n"
            "36,S_SAT,T_SAT,1\n"
        ),
        stop_times=(
            "T_TUE,08:00:00,08:00:00,A,1\n"
            "T_TUE,08:20:00,08:20:00,C,2\n"
            "T_FRI,08:30:00,08:30:00,A,1\n"
            "T_FRI,08:50:00,08:50:00,C,2\n"
            "T_SAT,09:00:00,09:00:00,C,1\n"
            "T_SAT,09:20:00,09:20:00,A,2\n"
        ),
        # 2027-01-05 Tue, 2027-01-08 Fri, 2027-01-09 Sat.
        calendar=(
            "S_TUE,0,1,0,0,0,0,0,20270104,20270110\n"
            "S_FRI,0,0,0,0,1,0,0,20270104,20270110\n"
            "S_SAT,0,0,0,0,0,1,0,20270104,20270110\n"
        ),
    )

    feed = loader.load_feed(gtfs_dir)
    expected = ["Tuesday", "Friday", "Saturday"]

    with _make_client(monkeypatch, feed) as client:
        for station_id in ("A", "C"):
            resp = client.get(f"/api/stib/stations/{station_id}/routes")
            assert resp.status_code == 200
            assert resp.json()[0]["service_days"] == expected

        bbox = client.get(
            "/api/stib/stops/bbox",
            params={"min_lat": 50.83, "max_lat": 50.87, "min_lon": 4.34, "max_lon": 4.38},
        )
        assert bbox.status_code == 200
        for station in bbox.json():
            if station["routes"]:
                assert station["routes"][0]["service_days"] == expected

        found = client.get("/api/stib/routes/find", params={"short_name": "36"})
        assert found.status_code == 200
        assert all(r["service_days"] == expected for r in found.json())

        # In-horizon date selects only Tuesday's trip, but reports full route service_days.
        tue_routes = client.get(
            "/routes",
            params={"from_station": "A", "to_station": "C", "date": "2027-01-05"},
        )
        assert tue_routes.status_code == 200
        tue_payload = tue_routes.json()["routes"]
        assert [r["trip_id"] for r in tue_payload] == ["T_TUE"]
        assert tue_payload[0]["service_days"] == expected

        # Out-of-horizon date still filters trips by weekday while preserving full service_days.
        future_tue = client.get(
            "/routes",
            params={"from_station": "A", "to_station": "C", "date": "2027-02-02"},
        )
        assert future_tue.status_code == 200
        future_payload = future_tue.json()["routes"]
        assert [r["trip_id"] for r in future_payload] == ["T_TUE"]
        assert future_payload[0]["service_days"] == expected

        # Reverse direction / Saturday date also reports full route service_days.
        sat_routes = client.get(
            "/routes",
            params={"from_station": "C", "to_station": "A", "date": "2027-01-09"},
        )
        assert sat_routes.status_code == 200
        sat_payload = sat_routes.json()["routes"]
        assert [r["trip_id"] for r in sat_payload] == ["T_SAT"]
        assert sat_payload[0]["service_days"] == expected

        # Without date, all trips match and every trip reports full route service_days.
        all_routes = client.get("/routes", params={"from_station": "A", "to_station": "C"})
        assert all_routes.status_code == 200
        all_payload = all_routes.json()["routes"]
        assert len(all_payload) == 3
        assert all(r["service_days"] == expected for r in all_payload)


def test_old_cache_version_is_rebuilt_for_service_days(tmp_path):
    """Caches from before 4.0.0.5 are automatically invalidated and rebuilt."""
    gtfs_dir = _write_gtfs(
        tmp_path,
        routes="N06,N06,Noctis,3\n",
        trips="N06,S_FRI,T1,0\n",
        stop_times="T1,24:30:00,24:30:00,A,1\nT1,25:00:00,25:00:00,B,2\n",
        calendar="S_FRI,0,0,0,0,1,0,0,20270108,20270108\n",
    )
    source_hash = loader.calculate_gtfs_hash(gtfs_dir)
    (gtfs_dir / ".gtfs_cache").write_bytes(b"stale")
    (gtfs_dir / ".gtfs_cache_hash").write_text(f"4.0.0.4_{source_hash}")

    feed = loader.load_feed(gtfs_dir)
    assert feed.routes[0].service_days == ["saturday"]
    assert (gtfs_dir / ".gtfs_cache_hash").read_text().strip() == (
        f"{loader.CACHE_VERSION}_{source_hash}"
    )
