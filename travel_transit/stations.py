"""Station boards of MOTIS → the direct trains between all the stations of two places.

A question by coordinates (`/plan`) walks to the first stop, so it finds nothing where the stations are 10–30 km from
the middle of a city and the metro is not in the timetable data. A station board (`/stoptimes` with a centre and a
radius) has no such blind spot: it lists every departure of every station around a point, each with the stops that
follow. A train that later calls near the second point is a direct train between the two places, whichever stations it
uses — so nothing depends on which station is «the main one».

* `slim` keeps of a board only what is needed here (a board of a big city is megabytes), and joins the several
  departures of one train (it may call at three stations of one city) into one trip with all its calls;
* `direct` picks the trips that go from the one place to the other after (or before) a moment. A train that calls at
  several stations of a city is one journey: the pair of stations with the shortest way from door to door, the road to
  a station guessed from the straight line (`ROAD_MIN_PER_KM`);
* a station that lies within the radius of both places (Hong Kong and Shenzhen are 30 km apart) belongs to the nearer,
  and one that keeps another time than the nearest station of a place is across a border: it is not a station of it.

Pure code: no network, no clock.
"""

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from travel_transit.parse import MODES, _number, _text, _track, line_name, local_time

Point = tuple[float, float]

ROAD_MIN_PER_KM = 2.0  # a kilometre of straight line to a station: about 30 km/h from door to door in a city
NOT_ALLOWED = "NOT_ALLOWED"  # MOTIS: one may not get on (or off) there


def distance_km(a: Point, b: Point) -> float:
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    half = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(half))


# --- a board, made small ---


def _call(raw: dict, stops: dict[str, dict]) -> list | None:
    """One call of a train as [stop, arrival, departure, track, may get on, may get off]; the stop goes to `stops`."""
    if raw.get("cancelled") is True:
        return None
    lat, lon = round(_number(raw["lat"]), 5), round(_number(raw["lon"]), 5)
    name = _text(raw.get("name")) or "?"
    stop_id = _text(raw.get("stopId")) or f"{lat},{lon}"
    if stop_id not in stops:
        stops[stop_id] = {"name": name, "lat": lat, "lon": lon, "tz": _text(raw.get("tz"))}
    return [
        stop_id,
        _text(raw.get("arrival")),
        _text(raw.get("departure")),
        _track(raw),
        raw.get("pickupType") != NOT_ALLOWED,
        raw.get("dropoffType") != NOT_ALLOWED,
    ]


def _trip(raw: dict, stops: dict[str, dict]) -> dict | None:
    if raw.get("cancelled") is True or raw.get("tripCancelled") is True:
        return None
    around = [*(raw.get("previousStops") or []), raw["place"], *(raw.get("nextStops") or [])]
    calls = [call for stop in around if (call := _call(stop, stops)) is not None]
    if len(calls) < 2:
        return None
    end = raw.get("tripTo")
    url = _text(raw.get("agencyUrl"))
    return {
        "mode": MODES.get(str(raw.get("mode")), "other"),
        # the short name first: «G3809», where the display name is «G3809/G3812» (the number changes on the way)
        "line": _text(raw.get("tripShortName")) or line_name(raw),
        "operator": _text(raw.get("agencyName")),
        "url": url if url and url.startswith(("https://", "http://")) else None,
        # the last stop in the language asked; the board's own headsign is never translated
        "headsign": (_text(end.get("name")) if isinstance(end, dict) else None) or _text(raw.get("headsign")),
        "calls": calls,
    }


def slim(answer: dict) -> dict:
    """What is kept of a board: {"stops": {id: name, point, zone}, "trips": {id: line, …, calls}}. A departure that
    cannot be read is skipped, not guessed."""
    stops: dict[str, dict] = {}
    trips: dict[str, dict] = {}
    for raw in answer.get("stopTimes") or []:
        try:
            trip = _trip(raw, stops)
            trip_id = _text(raw.get("tripId"))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if trip is not None and trip_id is not None:
            _add(trips, trip_id, trip)
    return {"stops": stops, "trips": trips}


def _add(trips: dict[str, dict], trip_id: str, trip: dict) -> None:
    """A train is on the board once for each station of the city it calls at: the entry with the most calls has all
    the others in it (the first of its departures, the last of its arrivals)."""
    kept = trips.get(trip_id)
    if kept is None or len(trip["calls"]) > len(kept["calls"]):
        trips[trip_id] = trip


def joined(boards: Iterable[dict]) -> dict:
    """Several pages of one board as one."""
    stops: dict[str, dict] = {}
    trips: dict[str, dict] = {}
    for board in boards:
        stops.update(board["stops"])
        for trip_id, trip in board["trips"].items():
            _add(trips, trip_id, trip)
    return {"stops": stops, "trips": trips}


def stop_names(answer: Any) -> dict[str, str]:
    """`/map/stops` → {stop id: name}, the names as the timetable itself writes them."""
    out: dict[str, str] = {}
    for raw in answer if isinstance(answer, list) else []:
        if isinstance(raw, dict) and (stop_id := _text(raw.get("stopId"))) and (name := _text(raw.get("name"))):
            out[stop_id] = name
    return out


# --- the direct trains ---


@dataclass(frozen=True)
class Between:
    """The two places, how far their stations may be, and the moment."""

    a: Point
    b: Point
    radius_km: float
    at: datetime  # aware
    arrive_by: bool = False


@dataclass
class Station:
    """A station of one of the places, and how many of the trains found use it."""

    stop_id: str
    name: str
    lat: float
    lon: float
    km: float
    trains: int = 0
    local_name: str | None = None


@dataclass
class Direct:
    journeys: list[dict] = field(default_factory=list)  # in the order of time
    origins: list[Station] = field(default_factory=list)  # the busiest first
    destinations: list[Station] = field(default_factory=list)


def _sides(stops: Mapping[str, dict], asked: Between) -> tuple[dict[str, float], dict[str, float]]:
    """The stations of the first place and of the second one: {stop id: km from the point asked}."""
    first: dict[str, float] = {}
    second: dict[str, float] = {}
    for stop_id, stop in stops.items():
        point = (stop["lat"], stop["lon"])
        to_a, to_b = distance_km(asked.a, point), distance_km(asked.b, point)
        if to_a <= asked.radius_km and to_a <= to_b:
            first[stop_id] = to_a
        elif to_b <= asked.radius_km:
            second[stop_id] = to_b
    return _same_clock(first, stops), _same_clock(second, stops)


def _same_clock(side: dict[str, float], stops: Mapping[str, dict]) -> dict[str, float]:
    """Only the stations that keep the clock of the nearest one: Shenzhen is 30 km from Hong Kong, but behind a
    border, and its stations are not stations of Hong Kong."""
    if not side:
        return side
    clock = stops[min(side, key=lambda stop_id: side[stop_id])].get("tz")
    return {stop_id: km for stop_id, km in side.items() if stops[stop_id].get("tz") == clock}


def _best_pair(trip: dict, stops: Mapping[str, dict], first: dict, second: dict, asked: Between) -> tuple | None:
    """Where to get on and off this train: the pair with the shortest way from door to door, or None when it does not
    go from the one place to the other at the right time."""
    best: tuple | None = None
    calls = trip["calls"]
    for i, on in enumerate(calls):
        if on[0] not in first or not on[4] or on[2] is None:
            continue
        leaves = local_time(on[2], stops[on[0]]["tz"])
        if not asked.arrive_by and leaves < asked.at:
            continue
        for off in calls[i + 1 :]:
            if off[0] not in second or not off[5] or off[1] is None:
                continue
            arrives = local_time(off[1], stops[off[0]]["tz"])
            if arrives < leaves or (asked.arrive_by and arrives > asked.at):
                continue
            minutes = (arrives - leaves).total_seconds() / 60
            door = minutes + ROAD_MIN_PER_KM * (first[on[0]] + second[off[0]])
            if best is None or door < best[0]:
                best = (door, on, off, leaves, arrives)
    return best


def _stop(call: list, stops: Mapping[str, dict]) -> dict:
    stop = stops[call[0]]
    out = {"name": stop["name"], "lat": stop["lat"], "lon": stop["lon"], "stop_id": call[0]}
    if call[3]:
        out["track"] = call[3]
    return out


def direct(board: dict, asked: Between) -> Direct:
    """The trains of `board` that go from a station of the first place to one of the second, each once."""
    stops = board["stops"]
    first, second = _sides(stops, asked)
    found = Direct()
    ends: tuple[dict[str, Station], dict[str, Station]] = ({}, {})
    for trip in board["trips"].values():
        try:
            pair = _best_pair(trip, stops, first, second, asked)
        except (KeyError, TypeError, ValueError):
            continue
        if pair is None:
            continue
        _, on, off, leaves, arrives = pair
        minutes = max(0, round((arrives - leaves).total_seconds() / 60))
        leg = {
            "mode": trip["mode"],
            "operator": trip["operator"],
            "line": trip["line"],
            "headsign": trip["headsign"],
            "from": _stop(on, stops),
            "to": _stop(off, stops),
            "departure": leaves.isoformat(),
            "arrival": arrives.isoformat(),
            "duration_min": minutes,
        }
        if trip["url"]:
            leg["operator_url"] = trip["url"]
        found.journeys.append(
            {
                "duration_min": minutes,
                "transfers": 0,
                "departure": leg["departure"],
                "arrival": leg["arrival"],
                "legs": [leg],
                "found_by": "stations",
                "access_km_from": round(first[on[0]], 1),
                "access_km_to": round(second[off[0]], 1),
            }
        )
        for side, call, km in ((ends[0], on, first), (ends[1], off, second)):
            stop = stops[call[0]]
            station = side.setdefault(
                stop["name"], Station(call[0], stop["name"], stop["lat"], stop["lon"], round(km[call[0]], 1))
            )
            station.trains += 1
    moment = "arrival" if asked.arrive_by else "departure"
    found.journeys.sort(key=lambda j: datetime.fromisoformat(j[moment]), reverse=asked.arrive_by)
    found.origins, found.destinations = (sorted(side.values(), key=lambda s: (-s.trains, s.km)) for side in ends)
    return found


# --- journeys with changes, found by `/plan` with a radius ---


def without_walks(journey: dict, asked: Between) -> dict | None:
    """A journey of `/plan` with a radius, from its first station to its last: the «walks» at its ends are a straight
    line at walking speed (an hour for a station 6 km away), so they are not a way anybody goes and are cut off."""
    legs = journey["legs"]
    rides = [i for i, leg in enumerate(legs) if leg["mode"] not in ("walk", "bike", "car", "other")]
    if not rides:
        return None
    legs = [
        leg
        for i, leg in enumerate(legs[rides[0] : rides[-1] + 1], start=rides[0])
        if i in rides or leg["from"]["name"] != leg["to"]["name"]  # the time to change inside one station is no walk
    ]
    start, end = legs[0], legs[-1]
    leaves, arrives = datetime.fromisoformat(start["departure"]), datetime.fromisoformat(end["arrival"])
    if (arrives > asked.at) if asked.arrive_by else (leaves < asked.at):
        return None
    return {
        **journey,
        "legs": legs,
        "departure": start["departure"],
        "arrival": end["arrival"],
        "duration_min": max(0, round((arrives - leaves).total_seconds() / 60)),
        "found_by": "stations_changes",
        "access_km_from": round(distance_km(asked.a, (start["from"]["lat"], start["from"]["lon"])), 1),
        "access_km_to": round(distance_km(asked.b, (end["to"]["lat"], end["to"]["lon"])), 1),
    }


def named(journeys: Iterable[dict], names: Mapping[str, str]) -> None:
    """Add to every stop its name in the local script, when it differs from the one it has."""
    for journey in journeys:
        for leg in journey["legs"]:
            for stop in (leg["from"], leg["to"]):
                local = names.get(stop.get("stop_id") or "")
                if local and local != stop["name"]:
                    stop["local_name"] = local
