from dataclasses import dataclass, field, asdict
from collections import Counter
from datetime import date, datetime, timedelta
from typing import List, Optional, Dict, Iterable, Set, Callable
import pandas as pd
from pathlib import Path
import os
import hashlib
import logging
import msgpack
import psutil
import time
from .memory_util import check_memory_for_file
import subprocess
from threading import Thread
from queue import Queue, Empty
from collections.abc import Mapping


def bytes_to_mb(bytes: int, precision: int = 2) -> int:
    """Convert bytes to megabytes."""
    return round(bytes / (1024 * 1024), precision)


logger = logging.getLogger("schedule_explorer.gtfs_loader")

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _stop_time_day_offset(time_str: Optional[str]) -> Optional[int]:
    """Return the calendar-day offset for a GTFS HH:MM:SS time (e.g. 24:30:00 -> 1)."""
    if not time_str or not isinstance(time_str, str):
        return None
    hours_part = time_str.split(":", 1)[0].strip()
    if not hours_part:
        return None
    try:
        hours = int(hours_part)
    except ValueError:
        return None
    if hours < 0:
        return None
    return hours // 24


def _trip_day_offsets(trip: "Trip", feed: Optional["FlixbusFeed"]) -> Set[int]:
    """Return the calendar-day offsets present in a trip's stop times."""
    stop_times = trip.stop_times
    if not stop_times and feed is not None:
        stop_times = feed.stop_times_dict.get(trip.id, ())
    offsets: Set[int] = set()
    for stop_time in stop_times:
        for field_name in ("arrival_time", "departure_time"):
            offset = _stop_time_day_offset(stop_time.get(field_name))
            if offset is not None:
                offsets.add(offset)
    return offsets or {0}


def _optional_gtfs_id(value: str) -> Optional[str]:
    """Preserve literal IDs such as NA and 0007; only an empty field is unset.

    Use CSV converters for identifiers: dtype=str alone still applies pandas'
    missing-value coercion. Other columns retain their usual nullable parsing.
    """
    return value or None


@dataclass
class Translation:
    """
    Represents a translation from translations.txt (STIB specific)
    trans_id/record_id, translation, lang
    """

    record_id: str
    translation: str
    language: str


@dataclass
class Stop:
    """
    Represents a stop from stops.txt
    STIB: stop_id, stop_name, stop_lat, stop_lon, location_type, parent_station
    Flixbus: stop_id, stop_name, stop_lat, stop_lon, stop_timezone, platform_code
    """

    id: str
    name: str
    lat: float
    lon: float
    translations: Dict[str, str] = field(
        default_factory=dict
    )  # language -> translated name
    location_type: Optional[int] = None
    parent_station: Optional[str] = None
    platform_code: Optional[str] = None
    timezone: Optional[str] = None


@dataclass
class RouteStop:
    stop: Stop
    arrival_time: str
    departure_time: str
    stop_sequence: int


@dataclass
class Shape:
    shape_id: str
    points: List[List[float]]


@dataclass(slots=True)
class StopTime(Mapping):
    """
    Represents a stop time from stop_times.txt
    STIB: trip_id, arrival_time, departure_time, stop_id, stop_sequence
    Flixbus: trip_id, stop_id, arrival_time, departure_time, stop_sequence
    """

    trip_id: str
    stop_id: str
    arrival_time: str
    departure_time: str
    stop_sequence: int

    # Preserve keyed access and the cache schema without a dictionary per row.
    _fields = ("trip_id", "stop_id", "arrival_time", "departure_time", "stop_sequence")

    def __getitem__(self, key):
        if key not in self._fields:
            raise KeyError(key)
        return getattr(self, key)

    def __iter__(self):
        return iter(self._fields)

    def __len__(self):
        return len(self._fields)


class _StopTimeBuilder:
    """Share repeated strings only while loading one feed.

    The msgpack object hook prevents expanded row dictionaries and repeated
    strings accumulating in memory. Its temporary pool is released after the
    load, so it cannot retain values from previously selected feeds.
    """

    def __init__(self):
        self.strings = {}

    def __call__(self, row):
        if len(row) != len(StopTime._fields) or not all(
            k in row for k in StopTime._fields
        ):
            return row
        values = {}
        for key in StopTime._fields:
            value = row[key]
            values[key] = (
                self.strings.setdefault(value, value)
                if isinstance(value, str) else value
            )
        return StopTime(**values)


def _pack_stop_time(value):
    """Write the existing msgpack schema, including for old cache readers."""
    if isinstance(value, StopTime):
        return dict(value)
    raise TypeError(f"Cannot serialize {type(value).__name__}")


@dataclass
class Trip:
    """
    Represents a trip from trips.txt
    STIB: route_id, service_id, trip_id, trip_headsign, direction_id, block_id, shape_id
    Flixbus: route_id, trip_id, service_id, trip_headsign, block_id, shape_id
    """

    id: str
    route_id: str
    service_id: str
    headsign: Optional[str] = None
    direction_id: Optional[str] = None
    block_id: Optional[str] = None
    shape_id: Optional[str] = None
    stop_times: List[StopTime] = field(default_factory=list)


@dataclass
class Calendar:
    """
    Represents a service calendar from calendar.txt
    Both: service_id, monday-sunday (0/1), start_date, end_date
    """

    service_id: str
    monday: bool
    tuesday: bool
    wednesday: bool
    thursday: bool
    friday: bool
    saturday: bool
    sunday: bool
    start_date: datetime
    end_date: datetime


@dataclass
class CalendarDate:
    """
    Represents a calendar exception from calendar_dates.txt
    Both: service_id, date, exception_type (1=added, 2=removed)
    """

    service_id: str
    date: datetime
    exception_type: int  # 1 = service added, 2 = service removed


@dataclass
class Agency:
    """
    Represents an agency from agency.txt
    Required fields: agency_id, agency_name, agency_url, agency_timezone
    Optional fields: agency_lang, agency_phone, agency_fare_url, agency_email
    """

    agency_id: str
    agency_name: str
    agency_url: str
    agency_timezone: str
    agency_lang: Optional[str] = None
    agency_phone: Optional[str] = None
    agency_fare_url: Optional[str] = None
    agency_email: Optional[str] = None


@dataclass
class Route:
    route_id: str
    route_name: str
    trip_id: str
    stops: List[RouteStop]
    service_days: List[str]
    shape: Optional[Shape] = None
    short_name: Optional[str] = None
    long_name: Optional[str] = None
    route_type: Optional[int] = None
    color: Optional[str] = None
    text_color: Optional[str] = None
    agency_id: Optional[str] = None
    headsigns: Dict[str, str] = field(default_factory=dict)  # direction_id -> headsign
    service_ids: List[str] = field(
        default_factory=list
    )  # List of all service IDs for this route
    direction_id: Optional[str] = None  # Direction of this route variant
    route_desc: Optional[str] = None  # Description of the route
    route_url: Optional[str] = None  # URL of a web page about the route
    route_sort_order: Optional[int] = None  # Order in which routes should be displayed
    continuous_pickup: Optional[int] = None  # Flag stop behavior for pickup (0-3)
    continuous_drop_off: Optional[int] = None  # Flag stop behavior for drop-off (0-3)
    trips: List[Trip] = field(default_factory=list)  # List of trips for this route
    _feed: Optional["FlixbusFeed"] = field(
        default=None, repr=False, compare=False, hash=False
    )
    _service_info_calculated: bool = field(
        default=False, repr=False, compare=False, hash=False
    )
    # New debug and service calendar fields
    service_days_explicit: List[str] = field(
        default_factory=list
    )  # Days from calendar.txt
    calendar_dates_additions: List[datetime] = field(
        default_factory=list
    )  # Days added via exceptions
    calendar_dates_removals: List[datetime] = field(
        default_factory=list
    )  # Days removed via exceptions
    valid_calendar_days: List[datetime] = field(
        default_factory=list
    )  # All valid service days
    service_calendar: Optional[str] = None  # Human readable service calendar

    def __post_init__(self):
        """Calculate service days after initialization"""
        if not self.service_days and self.trips and self._feed:
            self.calculate_service_info()

    @property
    def computed_service_days(self) -> List[str]:
        """DEPRECATED: Use calculate_service_info() instead"""
        logger.warning(
            f"Route {self.route_id}: Using deprecated computed_service_days property, should use calculate_service_info() instead"
        )
        if not self.trips or not self._feed:
            return []

        # Get unique service IDs from all trips
        service_ids = {trip.service_id for trip in self.trips}

        # Get days from both regular calendars and calendar dates
        days = set()

        # First check calendar_dates for type 1 exceptions (added service)
        # Create a map of service_id -> set of weekdays it operates on
        service_days = {}
        for cal_date in self._feed.calendar_dates:
            if cal_date.service_id in service_ids:
                weekday = cal_date.date.strftime("%A").lower()
                if cal_date.service_id not in service_days:
                    service_days[cal_date.service_id] = set()
                if cal_date.exception_type == 1:  # Service added
                    service_days[cal_date.service_id].add(weekday)

        # Add all days from calendar exceptions
        for weekdays in service_days.values():
            days.update(weekdays)

        # Then check regular calendars if they exist
        has_regular_calendar = False
        for service_id in service_ids:
            if service_id in self._feed.calendars:
                calendar = self._feed.calendars[service_id]
                # Only consider this calendar if it has at least one day set to 1
                if any(
                    getattr(calendar, day)
                    for day in [
                        "monday",
                        "tuesday",
                        "wednesday",
                        "thursday",
                        "friday",
                        "saturday",
                        "sunday",
                    ]
                ):
                    has_regular_calendar = True
                    for day in [
                        "monday",
                        "tuesday",
                        "wednesday",
                        "thursday",
                        "friday",
                        "saturday",
                        "sunday",
                    ]:
                        if getattr(calendar, day):
                            days.add(day)

        if has_regular_calendar:
            # If we have regular calendars, check for type 2 exceptions (removals)
            # Group exceptions by weekday to see if any day is completely removed
            removals_by_day = {}
            for cal_date in self._feed.calendar_dates:
                if cal_date.service_id in service_ids and cal_date.exception_type == 2:
                    weekday = cal_date.date.strftime("%A").lower()
                    if weekday not in removals_by_day:
                        removals_by_day[weekday] = set()
                    removals_by_day[weekday].add(cal_date.service_id)

            # Remove days that are completely excluded by type 2 exceptions
            for day, removed_services in removals_by_day.items():
                if (
                    removed_services == service_ids
                ):  # All services have this day removed
                    days.discard(day)

        return sorted(list(days))

    def calculate_service_info(
        self,
        *,
        _route_trips: Optional[List[Trip]] = None,
        _exceptions_by_service: Optional[Dict[str, List[CalendarDate]]] = None,
        _service_dates_cache: Optional[Dict[str, Set[datetime]]] = None,
    ) -> None:
        """Calculate service calendar information across all trips of this route.

        Accounts for GTFS stop times >= 24:00:00 so post-midnight service is
        attributed to the calendar day(s) on which stops are actually served.
        """
        if not self._feed:
            logger.error(f"Route {self.route_id}: No feed available")
            return
        self._service_info_calculated = True

        if _route_trips is not None:
            trips = _route_trips
        else:
            feed_trips = [
                trip
                for trip in self._feed.trips.values()
                if trip.route_id == self.route_id
            ]
            trips = feed_trips or self.trips

        if not trips:
            logger.error(f"Route {self.route_id}: No trips available")
            return

        # Pair each service_id with the calendar-day offsets of trips using it.
        offsets_by_service: Dict[str, Set[int]] = {}
        for trip in trips:
            offsets_by_service.setdefault(trip.service_id, set()).update(
                _trip_day_offsets(trip, self._feed)
            )
        service_ids = set(offsets_by_service)

        # Calculate service_days_explicit from calendar.txt
        explicit_days: Set[str] = set()
        for service_id in service_ids:
            calendar = self._feed.calendars.get(service_id)
            if calendar is not None:
                for day in WEEKDAYS:
                    if getattr(calendar, day):
                        explicit_days.add(day.capitalize())
        self.service_days_explicit = sorted(explicit_days)

        # Calculate calendar_dates_additions and calendar_dates_removals
        exceptions_by_service = (
            _exceptions_by_service
            if _exceptions_by_service is not None
            else self._feed._calendar_dates_by_service()
        )
        additions: List[datetime] = []
        removals: List[datetime] = []
        for service_id in service_ids:
            for cal_date in exceptions_by_service.get(service_id, ()):
                if cal_date.exception_type == 1:
                    additions.append(cal_date.date)
                elif cal_date.exception_type == 2:
                    removals.append(cal_date.date)
        self.calendar_dates_additions = additions
        self.calendar_dates_removals = removals

        # Shift each service's active GTFS dates by its trips' stop-time day offsets.
        operating_dates: Set[datetime] = set()
        for service_id, offsets in offsets_by_service.items():
            if _service_dates_cache is not None and service_id in _service_dates_cache:
                base_dates = _service_dates_cache[service_id]
            else:
                base_dates = self._feed.service_dates(service_id, exceptions_by_service)
                if _service_dates_cache is not None:
                    _service_dates_cache[service_id] = base_dates
            if not base_dates:
                continue
            for offset in offsets:
                if offset == 0:
                    operating_dates.update(base_dates)
                else:
                    delta = timedelta(days=offset)
                    operating_dates.update(d + delta for d in base_dates)

        self.valid_calendar_days = sorted(operating_dates)

        # Create human-readable service calendar and derive operating weekdays.
        if self.valid_calendar_days:
            date_ranges = []
            current_range = [self.valid_calendar_days[0]]
            for current_day in self.valid_calendar_days[1:]:
                if current_day - current_range[-1] <= timedelta(days=1):
                    current_range.append(current_day)
                else:
                    date_ranges.append([current_range[0], current_range[-1]])
                    current_range = [current_day]
            date_ranges.append([current_range[0], current_range[-1]])

            formatted_ranges = [
                start_date.strftime("%Y-%m-%d")
                if start_date == end_date
                else f"{start_date.strftime('%Y-%m-%d')} to {end_date.strftime('%Y-%m-%d')}"
                for start_date, end_date in date_ranges
            ]
            self.service_calendar = "; ".join(formatted_ranges)
            weekdays = {WEEKDAYS[d.weekday()] for d in self.valid_calendar_days}
            self.service_days = sorted(weekdays, key=WEEKDAYS.index)
        else:
            self.service_calendar = None
            self.service_days = []
            logger.error(
                f"Route {self.route_id}: No service_days (no valid calendar days)"
            )

    def operates_on(self, date: datetime) -> bool:
        """Check if this route operates on a specific date"""
        if not self._feed:
            logger.info(
                f"Route {self.route_id}: No feed available for operates_on check"
            )
            return False

        # Check each service ID for this route
        for service_id in self.service_ids:
            operates = False
            has_exception = False

            # First check calendar_dates exceptions
            for cal_date in self._feed.calendar_dates:
                if (
                    cal_date.service_id == service_id
                    and cal_date.date.date() == date.date()
                ):
                    has_exception = True
                    if cal_date.exception_type == 1:  # Service added
                        operates = True
                        # logger.info(
                        #     f"Route {self.route_id}: Service {service_id} added on {date.strftime('%Y-%m-%d')} via exception"
                        # )
                        break
                    elif cal_date.exception_type == 2:  # Service removed
                        operates = False
                        # logger.info(
                        #     f"Route {self.route_id}: Service {service_id} removed on {date.strftime('%Y-%m-%d')} via exception"
                        # )
                        break

            # If no exception found and we have a regular calendar, check it
            if not has_exception and service_id in self._feed.calendars:
                calendar = self._feed.calendars[service_id]
                if (
                    calendar.start_date.date()
                    <= date.date()
                    <= calendar.end_date.date()
                ):
                    weekday = date.strftime("%A").lower()
                    operates = getattr(calendar, weekday)
                    # if operates:
                    #     logger.info(
                    #         f"Route {self.route_id}: Service {service_id} operates on {date.strftime('%Y-%m-%d')} ({weekday}) via regular calendar"
                    #     )
                    # else:
                    #     logger.info(
                    #         f"Route {self.route_id}: Service {service_id} does not operate on {date.strftime('%Y-%m-%d')} ({weekday}) via regular calendar"
                    #     )
            elif not has_exception and not self._feed.calendars:
                # If we only have calendar_dates.txt, treat no exception as not operating
                operates = False
                # logger.info(
                #     f"Route {self.route_id}: Service {service_id} does not operate on {date.strftime('%Y-%m-%d')} (no calendar.txt and no exception)"
                # )

            # If any service ID operates on this date, the route operates
            if operates:
                return True

        # logger.info(
        #     f"Route {self.route_id}: No service operates on {date.strftime('%Y-%m-%d')}"
        # )
        return False

    def get_stop_by_id(self, stop_id: str) -> Optional[RouteStop]:
        """Get a stop in this route by its ID"""
        return next((stop for stop in self.stops if stop.stop.id == stop_id), None)

    def get_stops_between(
        self, start_id: Optional[str], end_id: Optional[str]
    ) -> List[RouteStop]:
        """Get all stops between (and including) the start and end stops"""
        if start_id is None and end_id is None:
            return []

        if start_id is None:
            # Find the end stop and return all stops up to it
            end_seq = next(
                (s.stop_sequence for s in self.stops if s.stop.id == end_id), None
            )
            if end_seq is None:
                return []
            return [s for s in self.stops if s.stop_sequence <= end_seq]

        if end_id is None:
            # Find the start stop and return all stops after it
            start_seq = next(
                (s.stop_sequence for s in self.stops if s.stop.id == start_id), None
            )
            if start_seq is None:
                return []
            return [s for s in self.stops if s.stop_sequence >= start_seq]

        # Both stops are specified
        start_seq = next(
            (s.stop_sequence for s in self.stops if s.stop.id == start_id), None
        )
        end_seq = next(
            (s.stop_sequence for s in self.stops if s.stop.id == end_id), None
        )

        if start_seq is None or end_seq is None:
            return []

        # Handle both directions
        if start_seq <= end_seq:
            return [s for s in self.stops if start_seq <= s.stop_sequence <= end_seq]
        else:
            # For reverse direction, return stops in the original order
            return [s for s in self.stops if end_seq <= s.stop_sequence <= start_seq]

    def calculate_duration(self, start_id: str, end_id: str) -> Optional[timedelta]:
        """Calculate duration between any two stops in the route"""
        start_stop = self.get_stop_by_id(start_id)
        end_stop = self.get_stop_by_id(end_id)

        if not (start_stop and end_stop):
            return None

        def parse_time(time_str: str) -> datetime:
            hours, minutes, seconds = map(int, time_str.split(":"))
            base_date = datetime.today().replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            return base_date + timedelta(hours=hours, minutes=minutes, seconds=seconds)

        departure = parse_time(start_stop.departure_time)
        arrival = parse_time(end_stop.arrival_time)

        if arrival < departure:  # Handle overnight routes
            arrival += timedelta(days=1)

        return arrival - departure


@dataclass
class FlixbusFeed:
    stops: Dict[str, Stop]
    routes: List[Route]
    calendars: Dict[str, Calendar] = field(default_factory=dict)
    calendar_dates: List[CalendarDate] = field(default_factory=list)
    trips: Dict[str, Trip] = field(default_factory=dict)
    stop_times_dict: Dict[str, List[Mapping]] = field(
        default_factory=dict
    )  # trip_id -> list of stop times
    agencies: Dict[str, Agency] = field(default_factory=dict)  # agency_id -> Agency
    shapes: Dict[str, Shape] = field(default_factory=dict)  # shape_id -> Shape
    _feed: Optional["FlixbusFeed"] = field(default=None, repr=False)
    # (route_id, direction) -> stops of all its trips, see routes_serving
    _served_stops: Optional[Dict[tuple, Set[str]]] = field(
        default=None, init=False, repr=False, compare=False
    )

    def __post_init__(self):
        """Set feed reference on all routes"""
        for route in self.routes:
            route._feed = self

    def routes_serving(self, stop_ids: Iterable[str]) -> List[Route]:
        """One route object per route_id with a trip calling at any of these stops.

        A direction whose displayed pattern has the stop comes first; otherwise any trip
        counts, so that a stop only used by a diversion or a short run is found too.
        """
        wanted = set(stop_ids)
        chosen = {}
        for route in self.routes:
            if any(stop.stop.id in wanted for stop in route.stops):
                chosen.setdefault(route.route_id, route)
        if self._served_stops is None:
            served = {}
            for trip in self.trips.values():
                direction = "0" if trip.direction_id is None else str(trip.direction_id)
                served.setdefault((trip.route_id, direction), set()).update(
                    stop_time["stop_id"]
                    for stop_time in self.stop_times_dict.get(trip.id, ())
                )
            self._served_stops = served
        for route in self.routes:
            if route.stops and wanted & self._served_stops.get(
                (route.route_id, route.direction_id), set()
            ):
                chosen.setdefault(route.route_id, route)
        return [route for route in self.routes if chosen.get(route.route_id) is route]

    def find_routes_between_stations(self, start_id: str, end_id: str) -> List[Route]:
        """Find all routes between two stations in any direction (start_id → end_id or end_id → start_id)"""
        routes = []

        # Group routes by route_id to check all variants
        routes_by_id = {}
        for route in self.routes:
            if route.route_id not in routes_by_id:
                routes_by_id[route.route_id] = []
            routes_by_id[route.route_id].append(route)

        # Check each route group
        for route_variants in routes_by_id.values():
            for route in route_variants:
                # Get all stops in sequence
                stop_sequences = [
                    (stop.stop.id, idx) for idx, stop in enumerate(route.stops)
                ]

                # Find positions of our target stops
                start_positions = [
                    idx for sid, idx in stop_sequences if sid == start_id
                ]
                end_positions = [idx for sid, idx in stop_sequences if sid == end_id]

                # Skip if either stop is not in this route
                if not start_positions or not end_positions:
                    continue

                # Check if we have a valid sequence
                for start_idx in start_positions:
                    for end_idx in end_positions:
                        # Check if the stops appear in sequence (either direction)
                        if start_idx < end_idx:  # Forward direction
                            # Verify no other occurrence of start_id or end_id between these positions
                            intermediate_stops = stop_sequences[start_idx + 1 : end_idx]
                            if not any(
                                sid in (start_id, end_id)
                                for sid, _ in intermediate_stops
                            ):
                                routes.append(route)
                                break
                        elif start_idx > end_idx:  # Reverse direction
                            # Verify no other occurrence of start_id or end_id between these positions
                            intermediate_stops = stop_sequences[end_idx + 1 : start_idx]
                            if not any(
                                sid in (start_id, end_id)
                                for sid, _ in intermediate_stops
                            ):
                                reversed_direction_id = (
                                    "1" if route.direction_id == "0" else "0"
                                )
                                opposite_route = next(
                                    (
                                        variant
                                        for variant in route_variants
                                        if variant.direction_id == reversed_direction_id
                                    ),
                                    None,
                                )
                                reversed_shape = (
                                    opposite_route.shape
                                    if opposite_route and opposite_route.shape is not None
                                    else route.shape
                                )
                                # Create a new route object with reversed direction_id
                                reversed_route = Route(
                                    route_id=route.route_id,
                                    route_name=route.route_name,
                                    trip_id=route.trip_id,
                                    service_days=route.service_days,
                                    stops=route.stops,
                                    shape=reversed_shape,
                                    short_name=route.short_name,
                                    long_name=route.long_name,
                                    route_type=route.route_type,
                                    color=route.color,
                                    text_color=route.text_color,
                                    agency_id=route.agency_id,
                                    headsigns=route.headsigns,
                                    service_ids=route.service_ids,
                                    direction_id=reversed_direction_id,
                                    trips=route.trips,  # Copy trips list
                                    _feed=route._feed,  # Copy feed reference
                                )
                                routes.append(reversed_route)
                                break
                    if (
                        route in routes
                    ):  # Skip checking more positions if we already added this route
                        break

        return routes

    def get_stop_name(
        self, stop_id: str, language: Optional[str] = None
    ) -> Optional[str]:
        """Get the stop name in the specified language if available, otherwise return the default name."""
        stop = self.stops.get(stop_id)
        if not stop:
            return None
        if language and stop.translations and language in stop.translations:
            return stop.translations[language]
        return stop.name

    def _calendar_dates_by_service(self) -> Dict[str, List[CalendarDate]]:
        grouped: Dict[str, List[CalendarDate]] = {}
        for cal_date in self.calendar_dates:
            grouped.setdefault(cal_date.service_id, []).append(cal_date)
        return grouped

    def service_dates(
        self,
        service_id: str,
        _exceptions_by_service: Optional[Dict[str, List[CalendarDate]]] = None,
    ) -> Set[datetime]:
        """Return all GTFS service dates (midnight datetimes) when service_id runs."""
        dates: Set[datetime] = set()
        calendar = self.calendars.get(service_id)
        if calendar is not None:
            active_weekdays = {
                idx for idx, day in enumerate(WEEKDAYS) if getattr(calendar, day)
            }
            if active_weekdays:
                current = calendar.start_date
                while current <= calendar.end_date:
                    if current.weekday() in active_weekdays:
                        dates.add(current)
                    current += timedelta(days=1)

        exceptions = (
            _exceptions_by_service.get(service_id, ())
            if _exceptions_by_service is not None
            else (cd for cd in self.calendar_dates if cd.service_id == service_id)
        )
        for exception in exceptions:
            if exception.exception_type == 1:
                dates.add(exception.date)
            elif exception.exception_type == 2:
                dates.discard(exception.date)
        return dates

    def service_ids_for_weekday(self, weekday: str) -> Set[str]:
        """Return service IDs whose GTFS service dates include the given weekday name."""
        target_weekday = WEEKDAYS.index(weekday.lower())
        exceptions_by_service = self._calendar_dates_by_service()
        all_service_ids = set(self.calendars) | set(exceptions_by_service)
        matching: Set[str] = set()
        for service_id in all_service_ids:
            dates = self.service_dates(service_id, exceptions_by_service)
            if any(d.weekday() == target_weekday for d in dates):
                matching.add(service_id)
        return matching

    def active_service_ids(self, day: date) -> Optional[Set[str]]:
        """Services running on a date, or None when the feed does not cover that date."""
        covered = False
        active = set()
        for service_id, calendar in self.calendars.items():
            if calendar.start_date.date() <= day <= calendar.end_date.date():
                covered = True
                if getattr(calendar, WEEKDAYS[day.weekday()]):
                    active.add(service_id)
        first = last = None
        for exception in self.calendar_dates:
            exception_day = exception.date.date()
            if exception.exception_type == 1:
                first = exception_day if first is None else min(first, exception_day)
                last = exception_day if last is None else max(last, exception_day)
            if exception_day == day:
                if exception.exception_type == 1:
                    active.add(exception.service_id)
                else:
                    active.discard(exception.service_id)
        if not covered and (first is None or not first <= day <= last):
            return None
        return active

    def find_trips_between_stations(
        self, start_id: str, end_id: str, service_ids: Optional[Set[str]] = None
    ) -> List[Route]:
        """Find all trips/services between two stations, including duplicates for different times.

        Pass service_ids to keep only the trips of those services (e.g. one date's).
        """
        routes = []

        # Group trips by route_id to check all variants
        trips_by_route = {}
        for trip_id, trip in self.trips.items():
            if service_ids is not None and trip.service_id not in service_ids:
                continue
            if trip.route_id not in trips_by_route:
                trips_by_route[trip.route_id] = []
            trips_by_route[trip.route_id].append(trip)

        # Index routes by route_id and direction, and shapes by shape_id so each
        # matched trip uses its own shape (or its direction's shape) rather than
        # always falling back to the first direction in self.routes.
        routes_by_id: Dict[str, List[Route]] = {}
        routes_by_direction: Dict[tuple, Route] = {}
        shapes_by_id: Dict[str, Shape] = dict(self.shapes)
        for route in self.routes:
            routes_by_id.setdefault(route.route_id, []).append(route)
            direction = "0" if route.direction_id is None else str(route.direction_id)
            routes_by_direction.setdefault((route.route_id, direction), route)
            if route.shape and route.shape.shape_id not in shapes_by_id:
                shapes_by_id[route.shape.shape_id] = route.shape

        # Check each route's trips
        for route_id, trips in trips_by_route.items():
            route_variants = routes_by_id.get(route_id)
            if not route_variants:
                continue
            fallback_route = route_variants[0]

            # Reuse the route's overall service days so /routes matches stop explorer.
            if (
                not fallback_route._service_info_calculated
                and not fallback_route.service_days
                and fallback_route.service_calendar is None
                and (self.calendars or self.calendar_dates)
            ):
                fallback_route._feed = self
                fallback_route.calculate_service_info()
            route_service_days = fallback_route.service_days

            for trip in trips:
                trip_direction = (
                    "0" if trip.direction_id is None else str(trip.direction_id)
                )
                base_route = routes_by_direction.get(
                    (route_id, trip_direction), fallback_route
                )
                # Get stop times for this trip
                stop_times = sorted(trip.stop_times, key=lambda x: x.stop_sequence)
                if (
                    not stop_times
                ):  # If no stop times in trip object, get from dictionary
                    stop_times = [
                        st if isinstance(st, StopTime) else StopTime(
                            trip_id=trip.id,
                            stop_id=st["stop_id"],
                            arrival_time=st["arrival_time"],
                            departure_time=st["departure_time"],
                            stop_sequence=st["stop_sequence"],
                        )
                        for st in sorted(
                            self.stop_times_dict.get(trip.id, []),
                            key=lambda x: x["stop_sequence"],
                        )
                    ]

                # Find positions of our target stops
                start_pos = next(
                    (i for i, st in enumerate(stop_times) if st.stop_id == start_id),
                    None,
                )
                end_pos = next(
                    (i for i, st in enumerate(stop_times) if st.stop_id == end_id), None
                )

                # Skip if either stop is not in this trip
                if start_pos is None or end_pos is None:
                    continue

                # Check if stops appear in sequence (either direction)
                if start_pos < end_pos:  # Forward direction
                    relevant_stops = stop_times[start_pos : end_pos + 1]
                elif start_pos > end_pos:  # Reverse direction
                    relevant_stops = stop_times[end_pos : start_pos + 1]
                    relevant_stops.reverse()  # Reverse to maintain from -> to order
                else:
                    continue  # Same stop

                # Create RouteStop objects
                route_stops = [
                    RouteStop(
                        stop=self.stops[st.stop_id],
                        arrival_time=st.arrival_time,
                        departure_time=st.departure_time,
                        stop_sequence=st.stop_sequence,
                    )
                    for st in relevant_stops
                ]

                trip_shape = (
                    shapes_by_id.get(trip.shape_id)
                    if trip.shape_id is not None
                    else None
                )
                if trip_shape is None:
                    trip_shape = base_route.shape

                # Create a new route object with this trip's specific times
                route = Route(
                    route_id=base_route.route_id,
                    route_name=base_route.route_name,
                    trip_id=trip.id,
                    service_days=list(route_service_days),
                    stops=route_stops,
                    shape=trip_shape,
                    short_name=base_route.short_name,
                    long_name=base_route.long_name,
                    route_type=base_route.route_type,
                    color=base_route.color,
                    text_color=base_route.text_color,
                    agency_id=base_route.agency_id,
                    headsigns=base_route.headsigns,
                    service_ids=[
                        trip.service_id
                    ],  # Set service_ids to this trip's service_id
                    direction_id=trip.direction_id,
                    trips=[trip],  # Add the trip to the trips list
                    _feed=None,  # Avoid redundant __post_init__ recalculation
                    _service_info_calculated=True,
                    service_days_explicit=fallback_route.service_days_explicit,
                    calendar_dates_additions=fallback_route.calendar_dates_additions,
                    calendar_dates_removals=fallback_route.calendar_dates_removals,
                    valid_calendar_days=fallback_route.valid_calendar_days,
                    service_calendar=fallback_route.service_calendar,
                )
                route._feed = self
                routes.append(route)

        return routes


def calculate_gtfs_hash(data_path: Path) -> str:
    """Calculate a hash of the GTFS files to determine if cache is valid."""
    hasher = hashlib.sha256()

    # Include every consumed table, including both regular service and exceptions.
    files_to_hash = [
        "agency.txt",
        "stops.txt",
        "routes.txt",
        "trips.txt",
        "stop_times.txt",
        "calendar.txt",
        "calendar_dates.txt",
        "shapes.txt",
        "translations.txt",
    ]

    # Calculate hash
    for filename in sorted(files_to_hash):
        file_path = data_path / filename
        if file_path.exists():
            hasher.update(filename.encode("utf-8") + b"\0")
            hasher.update(file_path.read_bytes())

    return hasher.hexdigest()


def process_trip_batch(args):
    """Process a batch of trips in parallel."""
    (
        trips_batch,
        stops,
        shapes,
        routes_dict,
        calendar_dict,
        stop_times_dict,
        use_calendar_dates,
    ) = args

    routes = []
    for trip in trips_batch:
        route_id = trip["route_id"]
        trip_id = trip["trip_id"]

        # Get route name from the routes dictionary, handle NaN values
        route_info = routes_dict.get(route_id, {})
        route_name = route_info.get("route_long_name", "")
        if pd.isna(route_name):
            route_name = route_info.get("route_short_name", "") or f"Route {route_id}"

        # Get service days based on calendar type
        if use_calendar_dates:
            # For calendar_dates.txt, group by service_id and get unique dates
            service_dates = calendar_dict.get(trip["service_id"], [])
            # Convert dates to days of the week
            service_days = list(
                set(
                    datetime.strptime(date, "%Y%m%d").strftime("%A").lower()
                    for date in service_dates
                )
            )
        else:
            # For calendar.txt, use the existing logic
            service = calendar_dict.get(trip["service_id"], {})
            service_days = [
                day
                for day in [
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                ]
                if service.get(day, 0) == 1
            ]

        # Get stops for this trip from the dictionary
        trip_stops = stop_times_dict.get(trip_id, [])
        route_stops = []

        for stop_time in sorted(trip_stops, key=lambda x: x["stop_sequence"]):
            stop_id = str(stop_time["stop_id"])
            if stop_id in stops:
                route_stops.append(
                    RouteStop(
                        stop=stops[stop_id],
                        arrival_time=stop_time["arrival_time"],
                        departure_time=stop_time["departure_time"],
                        stop_sequence=stop_time["stop_sequence"],
                    )
                )

        # Get shape for this trip if available
        shape = None
        if "shape_id" in trip and trip["shape_id"] in shapes:
            shape = shapes[trip["shape_id"]]

        routes.append(
            Route(
                route_id=route_id,
                route_name=route_name,
                trip_id=trip_id,
                service_days=service_days,
                stops=route_stops,
                shape=shape,
                short_name=route_info.get("route_short_name"),
                color=route_info.get("route_color"),
                text_color=route_info.get("route_text_color"),
            )
        )

    return routes


def load_translations(gtfs_dir: str) -> dict[str, dict[str, str]]:
    """Load translations from translations.txt file.

    Handles both translation formats:
    1. Simple format: trans_id,translation,lang
    2. Table-based format: table_name,field_name,language,translation,record_id[,record_sub_id,field_value]

    Returns a dictionary mapping stop_id to a dictionary of language codes to translations.
    """
    translations_file = os.path.join(gtfs_dir, "translations.txt")
    if not os.path.exists(translations_file):
        logger.warning(f"No translations file found at {translations_file}")
        return {}

    # First, determine which format we're dealing with by reading the header
    with open(translations_file, "r", encoding="utf-8") as f:
        header = f.readline().strip().split(",")

    # Create a mapping of stop IDs to translations
    translations = {}

    if "table_name" in header:  # Table-based format
        logger.info("Using table-based format for translations")

        # Read translations file
        df = pd.read_csv(translations_file)

        # Filter for stop name translations only
        stop_translations = df[
            (df["table_name"] == "stops") & (df["field_name"] == "stop_name")
        ]

        # Load stops.txt to get the mapping between stop_id and stop_name
        stops_df = pd.read_csv(
            os.path.join(gtfs_dir, "stops.txt"), converters={"stop_id": str}
        )

        # Create a mapping of stop_name to stop_id
        # Some stops might share the same name, so we need to handle that
        name_to_ids = {}
        for _, stop in stops_df.iterrows():
            stop_name = stop["stop_name"]
            stop_id = str(stop["stop_id"])
            if stop_name not in name_to_ids:
                name_to_ids[stop_name] = []
            name_to_ids[stop_name].append(stop_id)

        # Process each translation
        for _, row in stop_translations.iterrows():
            # Get the original stop name either from record_id or field_value
            original_name = row.get("field_value", row.get("record_id"))
            if pd.isna(original_name):
                continue

            # Find all stop IDs that match this name
            stop_ids = name_to_ids.get(original_name, [])
            if not stop_ids:
                continue

            # Add translation for each matching stop ID
            for stop_id in stop_ids:
                if stop_id not in translations:
                    translations[stop_id] = {}
                translations[stop_id][row["language"]] = row["translation"]

    else:  # Simple format (trans_id,translation,lang)
        logger.info("Using simple format for translations")

        # Read translations file
        df = pd.read_csv(translations_file)

        # Load stops.txt to get the mapping between stop_id and stop_name
        stops_df = pd.read_csv(
            os.path.join(gtfs_dir, "stops.txt"), converters={"stop_id": str}
        )

        # Create a mapping of stop names to translations
        name_translations = {}
        for _, row in df.iterrows():
            trans_id = row["trans_id"]
            if trans_id not in name_translations:
                name_translations[trans_id] = {}
            name_translations[trans_id][row["lang"]] = row["translation"]

        # Map translations to stop IDs
        for _, stop in stops_df.iterrows():
            stop_id = str(stop["stop_id"])
            stop_name = stop["stop_name"]
            if stop_name in name_translations:
                translations[stop_id] = name_translations[stop_name]

    logger.info(f"Created translations map with {len(translations)} entries")
    return translations


# Rebuild caches written before shapes and post-midnight service_days were stored on the feed.
CACHE_VERSION = "4.0.0.6"


def serialize_gtfs_data(feed: "FlixbusFeed") -> bytes:
    """Serialize GTFS feed data using msgpack."""
    try:
        logger.info("Starting GTFS feed serialization")
        t00 = time.time()
        # Create a custom dictionary without _feed references
        data = {
            "stops": {stop_id: asdict(stop) for stop_id, stop in feed.stops.items()},
            "routes": [],
            "calendars": {
                cal_id: asdict(cal) for cal_id, cal in feed.calendars.items()
            },
            "calendar_dates": [asdict(cal_date) for cal_date in feed.calendar_dates],
            "trips": {trip_id: asdict(trip) for trip_id, trip in feed.trips.items()},
            "stop_times_dict": feed.stop_times_dict,
            "agencies": {
                agency_id: asdict(agency) for agency_id, agency in feed.agencies.items()
            },
            "shapes": {
                shape_id: asdict(shape) for shape_id, shape in feed.shapes.items()
            },
        }

        # Handle routes separately to avoid _feed recursion
        for route in feed.routes:
            route_dict = {
                "route_id": route.route_id,
                "route_name": route.route_name,
                "trip_id": route.trip_id,
                "service_days": route.service_days,
                "stops": [
                    {
                        "stop": asdict(rs.stop),
                        "arrival_time": rs.arrival_time,
                        "departure_time": rs.departure_time,
                        "stop_sequence": rs.stop_sequence,
                    }
                    for rs in route.stops
                ],
                "shape": asdict(route.shape) if route.shape else None,
                "short_name": route.short_name,
                "long_name": route.long_name,
                "route_type": route.route_type,
                "color": route.color,
                "text_color": route.text_color,
                "agency_id": route.agency_id,
                "headsigns": route.headsigns,
                "service_ids": route.service_ids,
                "direction_id": route.direction_id,
                "route_desc": route.route_desc,
                "route_url": route.route_url,
                "route_sort_order": route.route_sort_order,
                "continuous_pickup": route.continuous_pickup,
                "continuous_drop_off": route.continuous_drop_off,
                "trip_ids": [trip.id for trip in route.trips],  # Store only trip IDs
                # Add service calendar fields
                "service_days_explicit": route.service_days_explicit,
                "calendar_dates_additions": [
                    d.isoformat() for d in route.calendar_dates_additions
                ],
                "calendar_dates_removals": [
                    d.isoformat() for d in route.calendar_dates_removals
                ],
                "valid_calendar_days": [
                    d.isoformat() for d in route.valid_calendar_days
                ],
                "service_calendar": route.service_calendar,
            }
            data["routes"].append(route_dict)

        # Convert datetime objects to ISO format strings
        if "calendars" in data:
            for calendar in data["calendars"].values():
                calendar["start_date"] = calendar["start_date"].isoformat()
                calendar["end_date"] = calendar["end_date"].isoformat()

        if "calendar_dates" in data:
            for cal_date in data["calendar_dates"]:
                cal_date["date"] = cal_date["date"].isoformat()

        # Pack with msgpack
        logger.info("Packing data with msgpack")
        t0 = time.time()
        packed_data = msgpack.packb(data, use_bin_type=True, default=_pack_stop_time)
        logger.info(
            f"Packed data size: {bytes_to_mb(len(packed_data))} MB in {time.time() - t0:.2f}s"
        )

        logger.info(
            f"GTFS feed serialization completed successfully in {time.time() - t00:.2f}s"
        )

        return packed_data
    except Exception as e:
        logger.error(f"Error serializing GTFS data: {e}", exc_info=True)
        raise


def deserialize_gtfs_data(data: bytes) -> "FlixbusFeed":
    """Deserialize GTFS feed data from msgpack."""
    try:
        start_time = time.time()
        logger.info("Starting GTFS feed deserialization")

        # Unpack with msgpack
        logger.info("Unpacking data with msgpack")
        t0 = time.time()
        raw_data = msgpack.unpackb(data, raw=False, object_hook=_StopTimeBuilder())
        logger.info(f"Msgpack unpacking took {time.time() - t0:.2f} seconds")

        # Convert back to objects
        logger.info("Converting back to objects")
        t0 = time.time()

        # Convert stops
        stops = {}
        for stop_id, stop_data in raw_data["stops"].items():
            stops[stop_id] = Stop(**stop_data)

        # Convert calendars
        calendars = {}
        if "calendars" in raw_data:
            for cal_id, cal_data in raw_data["calendars"].items():
                cal_data["start_date"] = datetime.fromisoformat(cal_data["start_date"])
                cal_data["end_date"] = datetime.fromisoformat(cal_data["end_date"])
                calendars[cal_id] = Calendar(**cal_data)

        # Convert calendar dates
        calendar_dates = []
        if "calendar_dates" in raw_data:
            for cal_date in raw_data["calendar_dates"]:
                cal_date["date"] = datetime.fromisoformat(cal_date["date"])
                calendar_dates.append(CalendarDate(**cal_date))

        # Convert trips
        trips = {}
        if "trips" in raw_data:
            for trip_id, trip_data in raw_data["trips"].items():
                # Convert stop times
                stop_times = []
                for stop_time_data in trip_data.get("stop_times", []):
                    stop_time_data = dict(stop_time_data)
                    stop_time_data["trip_id"] = trip_id  # Add trip_id to the data
                    stop_times.append(StopTime(**stop_time_data))
                trip_data["stop_times"] = stop_times
                trips[trip_id] = Trip(**trip_data)

        # Convert agencies
        agencies = {}
        if "agencies" in raw_data:
            for agency_id, agency_data in raw_data["agencies"].items():
                agencies[agency_id] = Agency(**agency_data)

        # Convert shapes
        shapes = {}
        if "shapes" in raw_data:
            for shape_id, shape_data in raw_data["shapes"].items():
                shapes[shape_id] = Shape(**shape_data)

        # Convert routes
        routes = []
        for route_data in raw_data["routes"]:
            # Convert route stops
            route_stops = [
                RouteStop(
                    stop=stops[stop_data["stop"]["id"]],
                    arrival_time=stop_data["arrival_time"],
                    departure_time=stop_data["departure_time"],
                    stop_sequence=stop_data["stop_sequence"],
                )
                for stop_data in route_data["stops"]
            ]
            route_data["stops"] = route_stops

            # Convert shape if present, sharing the deserialized Shape object from feed.shapes
            if route_data.get("shape"):
                shape_data = route_data["shape"]
                shape_id = shape_data.get("shape_id")
                route_data["shape"] = (
                    shapes.get(shape_id) if shape_id is not None else None
                ) or Shape(**shape_data)

            # Add trips to route
            route_trips = []
            for trip_id in route_data.get("trip_ids", []):
                if trip_id in trips:
                    route_trips.append(trips[trip_id])
            route_data["trips"] = route_trips

            # Remove trip_ids as it's not a field in the Route class
            route_data.pop("trip_ids", None)

            # Convert datetime fields back from ISO format
            if "calendar_dates_additions" in route_data:
                route_data["calendar_dates_additions"] = [
                    datetime.fromisoformat(d)
                    for d in route_data["calendar_dates_additions"]
                ]
            if "calendar_dates_removals" in route_data:
                route_data["calendar_dates_removals"] = [
                    datetime.fromisoformat(d)
                    for d in route_data["calendar_dates_removals"]
                ]
            if "valid_calendar_days" in route_data:
                route_data["valid_calendar_days"] = [
                    datetime.fromisoformat(d) for d in route_data["valid_calendar_days"]
                ]

            route = Route(**route_data)
            route._service_info_calculated = True
            routes.append(route)

        # Create feed instance
        feed = FlixbusFeed(
            stops=stops,
            routes=routes,
            calendars=calendars,
            calendar_dates=calendar_dates,
            trips=trips,
            stop_times_dict=raw_data["stop_times_dict"],
            agencies=agencies,
            shapes=shapes,
        )

        logger.info(
            f"Deserialization completed in {time.time() - start_time:.2f} seconds"
        )
        return feed
    except Exception as e:
        logger.error(f"Error deserializing GTFS data: {e}", exc_info=True)
        raise


def load_stop_times(data_path: Path, cpu_check_fn=None) -> Dict[str, List[Mapping]]:
    """
    Load stop times from stop_times.txt using the C implementation.
    Falls back to Python implementation if C implementation fails.
    Returns a dictionary mapping trip_id to a list of stop times.
    """
    txt_path = data_path / "stop_times.txt"
    if not txt_path.exists():
        logger.error(f"stop_times.txt not found in {data_path}")
        raise FileNotFoundError(f"stop_times.txt not found in {data_path}")

    # Get the directory containing this script
    script_dir = Path(__file__).parent.absolute()
    logger.debug(f"Script directory: {script_dir}")
    
    # Path to the C executable
    gtfs_precache = script_dir / "gtfs_precache"
    logger.debug(f"Looking for gtfs_precache at: {gtfs_precache}")
    logger.debug(f"gtfs_precache exists: {gtfs_precache.exists()}")
    
    # Try C implementation first if available
    if gtfs_precache.exists():
        try:
            # Create a temporary file for the msgpack output
            temp_msgpack_path = txt_path.with_suffix('.msgpack.tmp')
            logger.debug(f"Temporary msgpack path: {temp_msgpack_path}")
            
            try:
                # Clean up any existing tmp file
                if temp_msgpack_path.exists():
                    try:
                        temp_msgpack_path.unlink()
                        logger.debug("Cleaned up existing temporary file")
                    except Exception as e:
                        logger.warning(f"Failed to clean up existing temporary file: {e}")
                
                # Run the C program to convert to msgpack
                logger.info("Running C program to convert stop_times.txt...")
                import subprocess
                cmd = [str(gtfs_precache), str(txt_path), str(temp_msgpack_path)]
                logger.debug(f"Running command: {' '.join(cmd)}")
                
                # First check the version
                version_cmd = [str(gtfs_precache), "--version"]
                try:
                    version_result = subprocess.run(
                        version_cmd,
                        capture_output=True,
                        text=True,
                        timeout=5
                    )
                    logger.info(f"gtfs_precache version: {version_result.stdout.strip()}")
                except subprocess.TimeoutExpired:
                    logger.error("Version check timed out after 5 seconds")
                except Exception as e:
                    logger.error(f"Version check failed: {e}")
                
                # Now run the actual conversion
                # Use Popen with threads to handle output
                def enqueue_output(out, queue):
                    for line in iter(out.readline, ''):
                        queue.put(line)
                    out.close()
                
                process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,  # Line buffered
                    universal_newlines=True
                )
                
                # Create queues and threads for stdout and stderr
                stdout_q = Queue()
                stderr_q = Queue()
                stdout_t = Thread(target=enqueue_output, args=(process.stdout, stdout_q))
                stderr_t = Thread(target=enqueue_output, args=(process.stderr, stderr_q))
                stdout_t.daemon = True
                stderr_t.daemon = True
                stdout_t.start()
                stderr_t.start()
                
                # Read output from both streams
                while process.poll() is None:
                    # Check stdout
                    try:
                        while True:  # Read all available stdout lines
                            line = stdout_q.get_nowait()
                            logger.info(f"gtfs_precache output: {line.strip()}")
                    except Empty:
                        pass
                        
                    # Check stderr
                    try:
                        while True:  # Read all available stderr lines
                            line = stderr_q.get_nowait()
                            logger.warning(f"gtfs_precache stderr: {line.strip()}")
                    except Empty:
                        pass
                        
                    time.sleep(0.1)  # Short sleep to prevent busy waiting
                
                # Get the return code
                return_code = process.wait()
                
                # Read any remaining output
                try:
                    while True:
                        line = stdout_q.get_nowait()
                        logger.info(f"gtfs_precache output: {line.strip()}")
                except Empty:
                    pass
                    
                try:
                    while True:
                        line = stderr_q.get_nowait()
                        logger.warning(f"gtfs_precache stderr: {line.strip()}")
                except Empty:
                    pass
                
                if return_code != 0:
                    logger.error(f"C program failed with return code {return_code}")
                    raise RuntimeError("Failed to convert stop_times.txt")
                
                # Load the msgpack data
                logger.info("Loading msgpack data...")
                if not temp_msgpack_path.exists():
                    logger.error("Temporary msgpack file was not created")
                    raise RuntimeError("Temporary msgpack file was not created")
                    
                file_size = temp_msgpack_path.stat().st_size
                logger.debug(f"Temporary msgpack file size: {file_size} bytes")
                if file_size == 0:
                    logger.error("Temporary msgpack file is empty")
                    raise RuntimeError("Temporary msgpack file is empty")
                    
                with open(temp_msgpack_path, 'rb') as f:
                    data = msgpack.unpackb(f.read(), raw=False, object_hook=_StopTimeBuilder())
                
                # Verify data structure
                logger.debug(f"Msgpack data type: {type(data)}")
                if not isinstance(data, dict):
                    logger.error(f"Invalid msgpack data format: not a dictionary (got {type(data)})")
                    raise RuntimeError("Invalid msgpack data format")
                    
                if 'stop_times' not in data:
                    logger.error(f"Invalid msgpack data format: missing 'stop_times' key (keys: {list(data.keys())})")
                    raise RuntimeError("Invalid msgpack data format")
                
                stop_times = data['stop_times']
                logger.debug(f"Stop times type: {type(stop_times)}")
                if not isinstance(stop_times, list):
                    logger.error(f"Invalid stop_times format: not a list (got {type(stop_times)})")
                    raise RuntimeError("Invalid stop_times format")
                
                logger.debug(f"Number of stop times: {len(stop_times)}")
                if not stop_times:
                    logger.error("No stop times found in msgpack data")
                    raise RuntimeError("No stop times found in msgpack data")
                    
                # Group stop times by trip_id
                result = {}
                for stop_time in stop_times:
                    trip_id = stop_time['trip_id']
                    if trip_id not in result:
                        result[trip_id] = []
                    result[trip_id].append(stop_time)
                
                # Sort each trip's stop times by stop_sequence
                for trip_id in result:
                    result[trip_id].sort(key=lambda x: x['stop_sequence'])
                
                logger.info(f"Successfully loaded {len(stop_times)} stop times for {len(result)} trips using C implementation")
                return result
            
            finally:
                # Clean up temporary file
                if temp_msgpack_path.exists():
                    try:
                        temp_msgpack_path.unlink()
                        logger.debug("Cleaned up temporary file")
                    except Exception as e:
                        logger.error(f"Failed to clean up temporary file: {e}")
                        pass
        except Exception as e:
            logger.warning(f"C implementation failed, falling back to Python: {e}")
            # Fall through to Python implementation
    else:
        logger.info("C implementation not available, using Python implementation")

    # Python implementation
    logger.info("Loading stop times using Python implementation...")
    try:
        # Calculate optimal chunk size based on available memory
        available_memory = psutil.virtual_memory().available
        estimated_row_size = 200  # bytes per row
        optimal_chunk_size = min(
            100000,  # max chunk size
            max(1000, available_memory // (estimated_row_size * 2)),  # ensure buffer
        )
        logger.info(f"Using chunk size of {optimal_chunk_size} based on available memory")

        result = {}
        make_stop_time = _StopTimeBuilder()
        total_rows = 0
        for chunk in pd.read_csv(
            txt_path,
            chunksize=optimal_chunk_size,
            keep_default_na=False,
            dtype={
                "trip_id": str,
                "arrival_time": str,
                "departure_time": str,
                "stop_id": str,
                "stop_sequence": int,
            },
        ):
            for _, row in chunk.iterrows():
                trip_id = str(row["trip_id"])
                if trip_id not in result:
                    result[trip_id] = []
                result[trip_id].append(make_stop_time({
                    "trip_id": trip_id,
                    "arrival_time": row["arrival_time"],
                    "departure_time": row["departure_time"],
                    "stop_id": str(row["stop_id"]),
                    "stop_sequence": int(row["stop_sequence"]),
                }))
                total_rows += 1

                if cpu_check_fn and total_rows % 10000 == 0:
                    cpu_check_fn()

        # Sort each trip's stop times by stop_sequence
        for trip_id in result:
            result[trip_id].sort(key=lambda x: x["stop_sequence"])

        logger.info(f"Successfully loaded {total_rows} stop times for {len(result)} trips using Python implementation")
        return result

    except Exception as e:
        logger.error(f"Error in Python implementation of load_stop_times: {e}", exc_info=True)
        raise


def load_feed(
    data_dir: str | Path = None, 
    target_stops: Set[str] = None,
    cpu_check_fn: Optional[Callable] = None
) -> FlixbusFeed:
    """
    Load GTFS feed from the specified directory.
    If target_stops is provided, only loads routes that contain those stops.
    
    Args:
        data_dir: Path to the GTFS data directory. Can be either a string or Path object.
        target_stops: Optional set of stop IDs to filter routes by.
        cpu_check_fn: Optional function to check CPU usage and throttle if needed
        
    Returns:
        GTFSFeed object containing the loaded GTFS data.

    Raises:
        ValueError: If data_dir is None or does not exist.
    """
    start_time = time.time()
    if not data_dir:
        raise ValueError("No data directory provided to load_feed()")
    
    # Convert data_dir to Path if it's a string
    data_path = Path(data_dir)

    if not data_path.exists():
        raise ValueError(f"Data directory does not exist: {data_path}")

    logger.info(f"Loading GTFS feed from: {data_path}")

    # Check if we have a valid cache
    cache_file = data_path / ".gtfs_cache"
    hash_file = data_path / ".gtfs_cache_hash"
    current_hash = f"{CACHE_VERSION}_{calculate_gtfs_hash(data_path)}"

    if cache_file.exists() and hash_file.exists():
        stored_hash = hash_file.read_text().strip()
        if stored_hash == current_hash:
            logger.info(f"Loading from cache... {current_hash}")
            try:
                with open(cache_file, "rb") as f:
                    return deserialize_gtfs_data(f.read())
            except Exception as e:
                logger.warning(f"Failed to load cache: {e}")
                # Delete corrupted cache files
                try:
                    cache_file.unlink()
                    hash_file.unlink()
                except:
                    pass

    # Load agencies first
    t0 = time.time()
    logger.info("Loading agencies...")
    agencies = {}
    try:
        agencies_df = pd.read_csv(
            data_path / "agency.txt",
            converters={"agency_id": str},
            dtype={
                "agency_name": str,
                "agency_url": str,
                "agency_timezone": str,
                # Optional fields
                "agency_lang": str,
                "agency_phone": str,
                "agency_fare_url": str,
                "agency_email": str,
            },
        )
        for _, row in agencies_df.iterrows():
            agency = Agency(
                agency_id=str(row["agency_id"]),
                agency_name=row["agency_name"],
                agency_url=row["agency_url"],
                agency_timezone=row["agency_timezone"],
                agency_lang=(
                    row["agency_lang"]
                    if "agency_lang" in row and pd.notna(row["agency_lang"])
                    else None
                ),
                agency_phone=(
                    row["agency_phone"]
                    if "agency_phone" in row and pd.notna(row["agency_phone"])
                    else None
                ),
                agency_fare_url=(
                    row["agency_fare_url"]
                    if "agency_fare_url" in row and pd.notna(row["agency_fare_url"])
                    else None
                ),
                agency_email=(
                    row["agency_email"]
                    if "agency_email" in row and pd.notna(row["agency_email"])
                    else None
                ),
            )
            agencies[agency.agency_id] = agency
        logger.info(
            f"Loaded {len(agencies)} agencies in {time.time() - t0:.2f} seconds"
        )
    except FileNotFoundError:
        logger.warning("No agency.txt found")

    # Calculate optimal chunk size based on available memory
    available_memory = psutil.virtual_memory().available
    estimated_row_size = 200  # bytes per row
    optimal_chunk_size = min(
        100000,  # max chunk size
        max(1000, available_memory // (estimated_row_size * 2)),  # ensure buffer
    )
    logger.info(f"Using chunk size of {optimal_chunk_size} based on available memory")

    # Load translations first
    t0 = time.time()
    translations = load_translations(data_path)
    logger.info(f"Loaded translations in {time.time() - t0:.2f} seconds")

    # Load stops
    t0 = time.time()
    logger.info("Loading stops...")
    stops = {}
    for chunk in pd.read_csv(
        data_path / "stops.txt",
        chunksize=optimal_chunk_size,
        converters={"stop_id": str, "parent_station": _optional_gtfs_id},
        dtype={"stop_name": str, "stop_lat": float, "stop_lon": float},
    ):
        for _, row in chunk.iterrows():
            stop = Stop(
                id=str(row["stop_id"]),
                name=row["stop_name"],
                lat=row["stop_lat"],
                lon=row["stop_lon"],
                translations=translations.get(str(row["stop_id"]), {}),
                parent_station=row.get("parent_station"),
            )
            stops[stop.id] = stop
            # if stop.translations:
            #     logger.info(
            #         f"Stop {stop.id} ({stop.name}) has translations: {stop.translations}"
            #     )
    logger.info(f"Loaded {len(stops)} stops in {time.time() - t0:.2f} seconds")

    # Load shapes if available
    t0 = time.time()
    shapes = {}
    try:
        logger.info("Loading shapes...")
        shapes_df = pd.read_csv(
            data_path / "shapes.txt",
            converters={"shape_id": str},
            dtype={
                "shape_pt_lat": float,
                "shape_pt_lon": float,
                "shape_pt_sequence": int,
                # Optional fields
                "shape_dist_traveled": float,
            },
        )
        # Group by shape_id and sort by sequence
        for shape_id, group in shapes_df.groupby("shape_id"):
            sorted_points = group.sort_values("shape_pt_sequence")[
                ["shape_pt_lat", "shape_pt_lon"]
            ].values.tolist()
            shapes[shape_id] = Shape(shape_id=str(shape_id), points=sorted_points)
        logger.info(f"Loaded {len(shapes)} shapes in {time.time() - t0:.2f} seconds")
    except FileNotFoundError:
        logger.warning("No shapes.txt found, routes will use stop coordinates")

    # Load routes and other data
    t0 = time.time()
    logger.info("Loading routes, trips, stop times, and calendar...")
    routes_df = pd.read_csv(
        data_path / "routes.txt",
        converters={"route_id": str, "agency_id": _optional_gtfs_id},
        dtype={
            "route_long_name": str,
            "route_short_name": str,
            "route_color": str,
            "route_text_color": str,
            "route_type": int,
            # Optional fields
            "route_desc": str,
            "route_url": str,
            "route_sort_order": "Int64",  # Nullable integer for route ordering
            "continuous_pickup": "Int64",  # Nullable integer enum (0-3)
            "continuous_drop_off": "Int64",  # Nullable integer enum (0-3)
        },
    )

    # GTFS permits either route name to be empty or omitted. Keep missing text
    # out of the route model and persisted cache instead of retaining pandas NaN.
    for column in ("route_long_name", "route_short_name", "route_color", "route_text_color"):
        routes_df[column] = routes_df[column].fillna("") if column in routes_df else ""

    # Convert routes to dictionary early to free memory
    routes_dict = {
        row.route_id: {
            "route_long_name": row.route_long_name,
            "route_short_name": row.route_short_name,
            "color": getattr(row, "route_color", None),
            "text_color": getattr(row, "route_text_color", None),
            "route_type": int(row.route_type),
            "agency_id": (
                str(row.agency_id)
                if hasattr(row, "agency_id") and pd.notna(row.agency_id)
                else None
            ),
            "route_desc": (
                str(row.route_desc)
                if hasattr(row, "route_desc") and pd.notna(row.route_desc)
                else None
            ),
            "route_url": (
                str(row.route_url)
                if hasattr(row, "route_url") and pd.notna(row.route_url)
                else None
            ),
            "route_sort_order": (
                int(row.route_sort_order)
                if hasattr(row, "route_sort_order") and pd.notna(row.route_sort_order)
                else None
            ),
            "continuous_pickup": (
                int(row.continuous_pickup)
                if hasattr(row, "continuous_pickup") and pd.notna(row.continuous_pickup)
                else None
            ),
            "continuous_drop_off": (
                int(row.continuous_drop_off)
                if hasattr(row, "continuous_drop_off")
                and pd.notna(row.continuous_drop_off)
                else None
            ),
        }
        for row in routes_df.itertuples()
    }
    del routes_df
    logger.info(
        f"Loaded routes, trips, stop times, and calendar in {time.time() - t0:.2f} seconds"
    )
    use_low_memory = check_memory_for_file(data_path / "trips.txt")
    # Load trips with correct dtypes
    trips_df = pd.read_csv(
        data_path / "trips.txt",
        converters={
            "route_id": str,
            "service_id": str,
            "trip_id": str,
            "block_id": _optional_gtfs_id,
            "shape_id": _optional_gtfs_id,
        },
        dtype={
            # Optional fields
            "trip_headsign": str,
            "trip_short_name": str,
            "direction_id": "Int64",  # Nullable integer (0 or 1)
            "wheelchair_accessible": "Int64",  # Nullable integer enum (0-2)
            "bikes_allowed": "Int64",  # Nullable integer enum (0-2)
        },
        low_memory=use_low_memory,
    )

    # Load stop times
    stop_times_dict = load_stop_times(data_path, cpu_check_fn)

    # Try to load calendar.txt first, fall back to calendar_dates.txt
    t0 = time.time()
    try:
        logger.info("Loading calendar.txt...")
        calendar_df = pd.read_csv(
            data_path / "calendar.txt",
            converters={"service_id": str},
            dtype={
                "monday": int,
                "tuesday": int,
                "wednesday": int,
                "thursday": int,
                "friday": int,
                "saturday": int,
                "sunday": int,
                "start_date": str,
                "end_date": str,
            },
        )
        use_calendar_dates = False
        calendars = {}
        logger.info(f"Found {len(calendar_df)} entries in calendar.txt")
        for _, row in calendar_df.iterrows():
            service_id = str(row["service_id"])
            calendars[service_id] = Calendar(
                service_id=service_id,
                monday=bool(row["monday"]),
                tuesday=bool(row["tuesday"]),
                wednesday=bool(row["wednesday"]),
                thursday=bool(row["thursday"]),
                friday=bool(row["friday"]),
                saturday=bool(row["saturday"]),
                sunday=bool(row["sunday"]),
                start_date=datetime.strptime(str(row["start_date"]), "%Y%m%d"),
                end_date=datetime.strptime(str(row["end_date"]), "%Y%m%d"),
            )
            if cpu_check_fn and len(calendars) % 1000 == 0:
                cpu_check_fn()

        del calendar_df
        logger.info(
            f"Loaded calendar.txt with {len(calendars)} services in {time.time() - t0:.2f} seconds"
        )
    except FileNotFoundError:
        logger.info("calendar.txt not found, trying calendar_dates.txt...")
        calendar_df = pd.read_csv(
            data_path / "calendar_dates.txt",
            converters={"service_id": str},
            dtype={"date": str, "exception_type": int},
        )
        use_calendar_dates = True
        calendars = {}
        calendar_dates = []
        logger.info(f"Found {len(calendar_df)} entries in calendar_dates.txt")
        for _, row in calendar_df.iterrows():
            service_id = str(row["service_id"])
            date = datetime.strptime(str(row["date"]), "%Y%m%d")
            exception_type = int(row["exception_type"])
            calendar_dates.append(
                CalendarDate(
                    service_id=service_id,
                    date=date,
                    exception_type=exception_type,
                )
            )
            if cpu_check_fn and len(calendar_dates) % 1000 == 0:
                cpu_check_fn()

        del calendar_df
        logger.info(
            f"Loaded calendar_dates.txt with {len(calendar_dates)} exceptions in {time.time() - t0:.2f} seconds"
        )

    # Load calendar_dates.txt for exceptions if we have regular calendars
    if not use_calendar_dates:
        t0 = time.time()
        try:
            logger.info("Loading calendar_dates.txt for exceptions...")
            calendar_dates_df = pd.read_csv(
                data_path / "calendar_dates.txt",
                converters={"service_id": str},
                dtype={"date": str, "exception_type": int},
            )
            calendar_dates = []
            logger.info(f"Found {len(calendar_dates_df)} exception entries")
            for _, row in calendar_dates_df.iterrows():
                service_id = str(row["service_id"])
                date = datetime.strptime(str(row["date"]), "%Y%m%d")
                exception_type = int(row["exception_type"])
                calendar_dates.append(
                    CalendarDate(
                        service_id=service_id,
                        date=date,
                        exception_type=exception_type,
                    )
                )
                if cpu_check_fn and len(calendar_dates) % 1000 == 0:
                    cpu_check_fn()

            del calendar_dates_df
            logger.info(
                f"Loaded calendar_dates.txt for exceptions with {len(calendar_dates)} entries in {time.time() - t0:.2f} seconds"
            )
        except FileNotFoundError:
            logger.info("No calendar_dates.txt found")
            calendar_dates = []

    # If we have target stops, pre-filter the trips that contain them
    if target_stops:
        t0 = time.time()
        logger.info(f"Pre-filtering trips containing stops: {target_stops}")
        # Get trips that contain any of our target stops
        relevant_trips = set()
        for trip_id, stops_list in stop_times_dict.items():
            if any(str(stop["stop_id"]) in target_stops for stop in stops_list):
                relevant_trips.add(trip_id)
        trips_df = trips_df[trips_df["trip_id"].isin(relevant_trips)]
        logger.info(f"Found {len(trips_df)} relevant trips")
        logger.info(f"Pre-filtered trips in {time.time() - t0:.2f} seconds")

    # Convert trips DataFrame to dictionary
    t0 = time.time()
    trips = {}
    # First, group trips by route_id to collect all service_ids and headsigns
    route_service_ids = {}  # route_id -> set of service_ids
    route_headsigns = {}  # route_id -> dict of direction_id -> headsign
    for _, row in trips_df.iterrows():
        trip_id = str(row["trip_id"])
        route_id = str(row["route_id"])
        service_id = str(row["service_id"])
        raw_direction = row["direction_id"] if "direction_id" in row else None
        direction_id = str(raw_direction) if pd.notna(raw_direction) else "0"
        headsign = getattr(row, "trip_headsign", None)

        # Collect service IDs for each route
        if route_id not in route_service_ids:
            route_service_ids[route_id] = set()
        route_service_ids[route_id].add(service_id)

        # Collect headsigns for each route direction
        if headsign:
            if route_id not in route_headsigns:
                route_headsigns[route_id] = {}
            route_headsigns[route_id][direction_id] = headsign

        # Store trip information
        trips[trip_id] = Trip(
            id=trip_id,
            route_id=route_id,
            service_id=service_id,
            headsign=headsign,
            direction_id=direction_id,
            shape_id=(
                str(row["shape_id"])
                if "shape_id" in row and pd.notna(row["shape_id"])
                else None
            ),
        )
    del trips_df
    logger.info(f"Processed {len(trips)} trips in {time.time() - t0:.2f} seconds")

    # Process routes
    t0 = time.time()
    routes = []
    for route_id, route_info in routes_dict.items():
        # Get all trips for this route
        route_trips = [trip for trip in trips.values() if trip.route_id == route_id]
        if not route_trips:
            continue

        # Group trips by direction
        trips_by_direction = {}
        for trip in route_trips:
            direction = str(trip.direction_id) if trip.direction_id is not None else "0"
            if direction not in trips_by_direction:
                trips_by_direction[direction] = []
            trips_by_direction[direction].append(trip)

        # Create a route object for each direction
        for direction, direction_trips in trips_by_direction.items():
            # The most common stop pattern stands for the direction: the first trip in the
            # file can be a short run or a one-day diversion that skips most of the stops.
            patterns = [
                tuple(st["stop_id"] for st in stop_times_dict.get(trip.id, ()))
                for trip in direction_trips
            ]
            pattern_counts = Counter(filter(None, patterns))
            if not pattern_counts:
                continue
            common_pattern = pattern_counts.most_common(1)[0][0]
            reference_trip = direction_trips[patterns.index(common_pattern)]

            # Get stop times for this trip
            stop_times = stop_times_dict.get(reference_trip.id, [])
            if not stop_times:
                continue

            # Sort stop times by sequence
            stop_times.sort(key=lambda x: x["stop_sequence"])

            # Create RouteStop objects
            route_stops = []
            for stop_time in stop_times:
                stop_id = stop_time["stop_id"]
                if stop_id not in stops:
                    continue
                route_stops.append(
                    RouteStop(
                        stop=stops[stop_id],
                        arrival_time=stop_time["arrival_time"],
                        departure_time=stop_time["departure_time"],
                        stop_sequence=stop_time["stop_sequence"],
                    )
                )

            # Create the route object (service_days is computed below via calculate_service_info)
            route = Route(
                route_id=route_id,
                route_name=route_info["route_long_name"] or f"Route {route_id}",
                trip_id=reference_trip.id,
                service_days=[],
                stops=route_stops,
                shape=(
                    shapes.get(reference_trip.shape_id)
                    if reference_trip.shape_id
                    else None
                ),
                short_name=route_info["route_short_name"],
                long_name=route_info["route_long_name"],
                color=route_info["color"],
                text_color=route_info["text_color"],
                headsigns=route_headsigns.get(route_id, {}),
                service_ids=list(route_service_ids[route_id]),
                direction_id=direction,
                route_type=route_info["route_type"],
                agency_id=route_info["agency_id"],
                route_desc=route_info["route_desc"],
                route_url=route_info["route_url"],
                route_sort_order=route_info["route_sort_order"],
                continuous_pickup=route_info["continuous_pickup"],
                continuous_drop_off=route_info["continuous_drop_off"],
                trips=direction_trips,  # Add all trips for this direction
            )
            routes.append(route)

    logger.info(f"Created {len(routes)} routes in {time.time() - t0:.2f} seconds")

    # Create feed object
    t0 = time.time()
    feed = FlixbusFeed(
        stops=stops,
        routes=routes,
        calendars=calendars,
        calendar_dates=calendar_dates,
        trips=trips,
        stop_times_dict=stop_times_dict,
        agencies=agencies,
        shapes=shapes,
    )
    logger.info(f"Created feed object in {time.time() - t0:.2f} seconds")

    # Calculate service info for all routes
    t0 = time.time()
    logger.info("Calculating service info for all routes...")
    trips_by_route: Dict[str, List[Trip]] = {}
    for trip in feed.trips.values():
        trips_by_route.setdefault(trip.route_id, []).append(trip)
    exceptions_by_service = feed._calendar_dates_by_service()
    service_dates_cache: Dict[str, Set[datetime]] = {}
    for route in feed.routes:
        route.calculate_service_info(
            _route_trips=trips_by_route.get(route.route_id),
            _exceptions_by_service=exceptions_by_service,
            _service_dates_cache=service_dates_cache,
        )
    logger.info(
        f"Calculated service info for {len(feed.routes)} routes in {time.time() - t0:.2f} seconds"
    )

    # Save to cache
    t0 = time.time()
    logger.info(f"Saving to cache... with hash {current_hash}")
    try:
        serialized_data = serialize_gtfs_data(feed)
        with open(cache_file, "wb") as f:
            f.write(serialized_data)
        hash_file.write_text(current_hash)
    except Exception as e:
        logger.warning(f"Failed to save cache: {e}")
        # Clean up failed cache files
        try:
            cache_file.unlink()
            hash_file.unlink()
        except:
            pass
    logger.info(f"Saved to cache in {time.time() - t0:.2f} seconds")

    logger.info(f"Total time taken: {time.time() - start_time:.2f} seconds")
    return feed
