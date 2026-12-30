"""Regression tests for matching trip and direction shapes on the routes view."""

import csv
from types import SimpleNamespace
from unittest.mock import Mock

import msgpack
import pytest
from fastapi.testclient import TestClient

from . import gtfs_loader, main, precache_gtfs
from .gtfs_loader import FlixbusFeed, Route, RouteStop, Shape, Stop, StopTime, Trip


DIR0_POINTS = [[50.850, 4.350], [50.855, 4.352], [50.860, 4.355]]
DIR1_POINTS = [[50.860, 4.380], [50.855, 4.382], [50.850, 4.385]]
DIR1_DIVERSION_POINTS = [[50.860, 4.380], [50.856, 4.395], [50.850, 4.385]]


def write_table(directory, name, rows):
    with (directory / f"{name}.txt").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def write_directional_feed(directory, *, include_diversion=False, omit_direction_id=False):
    write_table(
        directory,
        "agency",
        [
            {
                "agency_id": "STIB",
                "agency_name": "STIB/MIVB",
                "agency_url": "https://example.test",
                "agency_timezone": "Europe/Brussels",
            }
        ],
    )
    write_table(
        directory,
        "stops",
        [
            {"stop_id": "1129", "stop_name": "Stop A", "stop_lat": 50.850, "stop_lon": 4.350},
            {"stop_id": "1501", "stop_name": "Stop B", "stop_lat": 50.860, "stop_lon": 4.355},
            {"stop_id": "1128", "stop_name": "Stop B", "stop_lat": 50.860, "stop_lon": 4.380},
            {"stop_id": "1500", "stop_name": "Stop A", "stop_lat": 50.850, "stop_lon": 4.385},
        ],
    )
    write_table(
        directory,
        "routes",
        [
            {
                "route_id": "R1",
                "agency_id": "STIB",
                "route_short_name": "64",
                "route_long_name": "Stop A - Stop B",
                "route_type": 3,
                "route_color": "AA0000",
                "route_text_color": "FFFFFF",
            }
        ],
    )
    trips = [
        {
            "route_id": "R1",
            "service_id": "DAILY",
            "trip_id": "t_dir0_1",
            "trip_headsign": "Stop B",
            "direction_id": "" if omit_direction_id else 0,
            "shape_id": "shape_dir0",
        },
        {
            "route_id": "R1",
            "service_id": "DAILY",
            "trip_id": "t_dir1_1",
            "trip_headsign": "Stop A",
            "direction_id": "" if omit_direction_id else 1,
            "shape_id": "shape_dir1",
        },
        {
            "route_id": "R1",
            "service_id": "DAILY",
            "trip_id": "t_dir1_2",
            "trip_headsign": "Stop A",
            "direction_id": "" if omit_direction_id else 1,
            "shape_id": "shape_dir1",
        },
    ]
    stop_times = [
        {"trip_id": "t_dir0_1", "stop_id": "1129", "arrival_time": "08:00:00", "departure_time": "08:00:00", "stop_sequence": 1},
        {"trip_id": "t_dir0_1", "stop_id": "1501", "arrival_time": "08:15:00", "departure_time": "08:15:00", "stop_sequence": 2},
        {"trip_id": "t_dir1_1", "stop_id": "1128", "arrival_time": "08:05:00", "departure_time": "08:05:00", "stop_sequence": 1},
        {"trip_id": "t_dir1_1", "stop_id": "1500", "arrival_time": "08:20:00", "departure_time": "08:20:00", "stop_sequence": 2},
        {"trip_id": "t_dir1_2", "stop_id": "1128", "arrival_time": "08:25:00", "departure_time": "08:25:00", "stop_sequence": 1},
        {"trip_id": "t_dir1_2", "stop_id": "1500", "arrival_time": "08:40:00", "departure_time": "08:40:00", "stop_sequence": 2},
    ]
    shapes = [
        {"shape_id": "shape_dir0", "shape_pt_lat": lat, "shape_pt_lon": lon, "shape_pt_sequence": idx}
        for idx, (lat, lon) in enumerate(DIR0_POINTS, start=1)
    ] + [
        {"shape_id": "shape_dir1", "shape_pt_lat": lat, "shape_pt_lon": lon, "shape_pt_sequence": idx}
        for idx, (lat, lon) in enumerate(DIR1_POINTS, start=1)
    ]
    if include_diversion:
        trips.append(
            {
                "route_id": "R1",
                "service_id": "DAILY",
                "trip_id": "t_dir1_diversion",
                "trip_headsign": "Stop A",
                "direction_id": "" if omit_direction_id else 1,
                "shape_id": "shape_dir1_diversion",
            }
        )
        stop_times.extend(
            [
                {"trip_id": "t_dir1_diversion", "stop_id": "1128", "arrival_time": "09:05:00", "departure_time": "09:05:00", "stop_sequence": 1},
                {"trip_id": "t_dir1_diversion", "stop_id": "1500", "arrival_time": "09:22:00", "departure_time": "09:22:00", "stop_sequence": 2},
            ]
        )
        shapes.extend(
            [
                {"shape_id": "shape_dir1_diversion", "shape_pt_lat": lat, "shape_pt_lon": lon, "shape_pt_sequence": idx}
                for idx, (lat, lon) in enumerate(DIR1_DIVERSION_POINTS, start=1)
            ]
        )
    write_table(directory, "trips", trips)
    write_table(directory, "stop_times", stop_times)
    write_table(directory, "shapes", shapes)
    write_table(
        directory,
        "calendar",
        [
            {
                "service_id": "DAILY",
                "monday": 1,
                "tuesday": 1,
                "wednesday": 1,
                "thursday": 1,
                "friday": 1,
                "saturday": 1,
                "sunday": 1,
                "start_date": "20260101",
                "end_date": "20261231",
            }
        ],
    )


@pytest.fixture
def routes_client(monkeypatch):
    async def ready(*args, **kwargs):
        return True, "OK", SimpleNamespace(raw_id="stib")

    monkeypatch.setattr(main, "handle_provider_request", ready)
    monkeypatch.setattr(main, "ensure_provider_loaded", ready)
    client = TestClient(main.app)
    yield client
    client.close()


@pytest.mark.parametrize("cache_mode", ["cold", "warm", "precache"])
def test_routes_endpoint_matches_trip_direction_shape(
    tmp_path, monkeypatch, routes_client, cache_mode
):
    write_directional_feed(tmp_path)
    if cache_mode == "precache":
        monkeypatch.setattr(precache_gtfs, "create_cpu_limiter", lambda *args: lambda: None)
        precache_gtfs.precache_gtfs(tmp_path)
        monkeypatch.setattr(
            gtfs_loader.pd,
            "read_csv",
            Mock(side_effect=AssertionError("Precached load must reuse the cache")),
        )
    elif cache_mode == "warm":
        gtfs_loader.load_feed(tmp_path)
        monkeypatch.setattr(
            gtfs_loader.pd,
            "read_csv",
            Mock(side_effect=AssertionError("Warm load must reuse the cache")),
        )

    feed = gtfs_loader.load_feed(tmp_path)
    for route in feed.routes:
        assert route.shape is not None
        assert route.shape is feed.shapes[route.shape.shape_id]
    monkeypatch.setattr(main, "feed", feed)

    # Direction 1 is second in feed.routes; previously /routes returned direction 0's shape.
    dir1 = routes_client.get(
        "/routes", params={"from_station": "1128", "to_station": "1500"}
    )
    assert dir1.status_code == 200, dir1.text
    dir1_routes = dir1.json()["routes"]
    assert {r["trip_id"] for r in dir1_routes} == {"t_dir1_1", "t_dir1_2"}
    for route in dir1_routes:
        assert route["shape"] == {"shape_id": "shape_dir1", "points": DIR1_POINTS}

    # Direction 0 still returns direction 0's shape.
    dir0 = routes_client.get(
        "/api/stib/routes", params={"from_station": "1129", "to_station": "1501"}
    )
    assert dir0.status_code == 200, dir0.text
    dir0_routes = dir0.json()["routes"]
    assert [r["trip_id"] for r in dir0_routes] == ["t_dir0_1"]
    assert dir0_routes[0]["shape"] == {"shape_id": "shape_dir0", "points": DIR0_POINTS}


@pytest.mark.parametrize("warm_cache", [False, True], ids=["cold", "warm"])
def test_routes_endpoint_preserves_trip_specific_variant_shape(
    tmp_path, monkeypatch, routes_client, warm_cache
):
    write_directional_feed(tmp_path, include_diversion=True)
    if warm_cache:
        gtfs_loader.load_feed(tmp_path)
        monkeypatch.setattr(
            gtfs_loader.pd,
            "read_csv",
            Mock(side_effect=AssertionError("Warm load must reuse the cache")),
        )
    monkeypatch.setattr(main, "feed", gtfs_loader.load_feed(tmp_path))

    response = routes_client.get(
        "/routes", params={"from_station": "1128", "to_station": "1500"}
    )
    assert response.status_code == 200, response.text
    shapes_by_trip = {r["trip_id"]: r["shape"] for r in response.json()["routes"]}
    assert shapes_by_trip == {
        "t_dir1_1": {"shape_id": "shape_dir1", "points": DIR1_POINTS},
        "t_dir1_2": {"shape_id": "shape_dir1", "points": DIR1_POINTS},
        "t_dir1_diversion": {
            "shape_id": "shape_dir1_diversion",
            "points": DIR1_DIVERSION_POINTS,
        },
    }


def test_blank_direction_id_still_matches_trip_shape(tmp_path, monkeypatch, routes_client):
    write_directional_feed(tmp_path, omit_direction_id=True)
    feed = gtfs_loader.load_feed(tmp_path)
    assert all(trip.direction_id == "0" for trip in feed.trips.values())
    monkeypatch.setattr(main, "feed", feed)

    response = routes_client.get(
        "/routes", params={"from_station": "1128", "to_station": "1500"}
    )
    assert response.status_code == 200, response.text
    for route in response.json()["routes"]:
        assert route["shape"] == {"shape_id": "shape_dir1", "points": DIR1_POINTS}


def test_direction_route_fallback_without_feed_shapes_and_no_cross_direction_leak():
    a0 = Stop("a0", "A", 50.85, 4.35)
    b0 = Stop("b0", "B", 50.86, 4.36)
    a1 = Stop("a1", "B", 50.86, 4.38)
    b1 = Stop("b1", "A", 50.85, 4.39)
    shape0 = Shape("s0", DIR0_POINTS)
    shape1 = Shape("s1", DIR1_POINTS)
    t0 = Trip(
        "t0",
        "R1",
        "S",
        direction_id="0",
        shape_id=None,
        stop_times=[
            StopTime("t0", "a0", "08:00:00", "08:00:00", 1),
            StopTime("t0", "b0", "08:10:00", "08:10:00", 2),
        ],
    )
    t1 = Trip(
        "t1",
        "R1",
        "S",
        direction_id="1",
        shape_id=None,
        stop_times=[
            StopTime("t1", "a1", "08:05:00", "08:05:00", 1),
            StopTime("t1", "b1", "08:15:00", "08:15:00", 2),
        ],
    )
    r0 = Route(
        route_id="R1",
        route_name="Line 1",
        trip_id="t0",
        stops=[
            RouteStop(a0, "08:00:00", "08:00:00", 1),
            RouteStop(b0, "08:10:00", "08:10:00", 2),
        ],
        service_days=["monday"],
        shape=shape0,
        direction_id="0",
        trips=[t0],
    )
    r1 = Route(
        route_id="R1",
        route_name="Line 1",
        trip_id="t1",
        stops=[
            RouteStop(a1, "08:05:00", "08:05:00", 1),
            RouteStop(b1, "08:15:00", "08:15:00", 2),
        ],
        service_days=["monday"],
        shape=shape1,
        direction_id="1",
        trips=[t1],
    )
    feed = FlixbusFeed(
        stops={s.id: s for s in (a0, b0, a1, b1)},
        routes=[r0, r1],
        trips={"t0": t0, "t1": t1},
    )

    matched = feed.find_trips_between_stations("a1", "b1")
    assert len(matched) == 1
    assert matched[0].shape == shape1

    # If direction 1 has no shape, it must not inherit direction 0's shape.
    r1.shape = None
    matched_no_shape = feed.find_trips_between_stations("a1", "b1")
    assert len(matched_no_shape) == 1
    assert matched_no_shape[0].shape is None


def test_find_routes_between_stations_reverse_uses_opposite_direction_shape():
    a = Stop("A", "Stop A", 50.85, 4.35)
    b = Stop("B", "Stop B", 50.86, 4.36)
    shape0 = Shape("s0", DIR0_POINTS)
    shape1 = Shape("s1", DIR1_POINTS)
    r0 = Route(
        route_id="R1",
        route_name="Line 1",
        trip_id="t0",
        stops=[
            RouteStop(a, "08:00:00", "08:00:00", 1),
            RouteStop(b, "08:10:00", "08:10:00", 2),
        ],
        service_days=["monday"],
        shape=shape0,
        direction_id="0",
    )
    r1 = Route(
        route_id="R1",
        route_name="Line 1",
        trip_id="t1",
        stops=[],
        service_days=["monday"],
        shape=shape1,
        direction_id="1",
    )
    feed = FlixbusFeed(stops={"A": a, "B": b}, routes=[r0, r1])

    reversed_matches = feed.find_routes_between_stations("B", "A")
    assert len(reversed_matches) == 1
    assert reversed_matches[0].direction_id == "1"
    assert reversed_matches[0].shape == shape1


def test_legacy_cache_without_shapes_deserializes_and_rebuilds(tmp_path):
    write_directional_feed(tmp_path, include_diversion=True)
    feed = gtfs_loader.load_feed(tmp_path)

    # Simulate a pre-4.0.0.5 cache blob without the top-level "shapes" key.
    raw = msgpack.unpackb(gtfs_loader.serialize_gtfs_data(feed), raw=False)
    raw.pop("shapes", None)
    legacy_bytes = msgpack.packb(raw, use_bin_type=True)

    restored = gtfs_loader.deserialize_gtfs_data(legacy_bytes)
    assert restored.shapes == {}
    # Direction lookup still matches direction 1's shape from feed.routes.
    matched = restored.find_trips_between_stations("1128", "1500")
    assert {r.shape.shape_id for r in matched} == {"shape_dir1"}

    # Writing an old cache version triggers a rebuild with all per-trip shapes.
    source_hash = gtfs_loader.calculate_gtfs_hash(tmp_path)
    (tmp_path / ".gtfs_cache").write_bytes(legacy_bytes)
    (tmp_path / ".gtfs_cache_hash").write_text(f"4.0.0.4_{source_hash}")

    rebuilt = gtfs_loader.load_feed(tmp_path)
    assert set(rebuilt.shapes) == {"shape_dir0", "shape_dir1", "shape_dir1_diversion"}
    assert (
        tmp_path / ".gtfs_cache_hash"
    ).read_text().strip() == f"{gtfs_loader.CACHE_VERSION}_{source_hash}"
