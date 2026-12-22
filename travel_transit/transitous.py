"""The one place that talks to Transitous, politely: `/plan` (a journey between two points), `/stoptimes` (the board of
every station around a point) and `/map/stops` (the names of the stations).

* every request says who is asking (`User-Agent: travel-transit/<version> (+<contact>)`);
* at most one request a second and `daily_limit` (700) in any 24 hours, booked in the SQLite store;
* answers are kept 6 hours: the same question within that time does not reach Transitous;
* a request waits at most 10 seconds; a timeout, a dropped connection or a 5xx is tried once more, nothing else is;
* a 429 from Transitous is never retried: the caller hears «slow down» at once.

Every kind of question goes through `Transitous.ask`, so the pace, the daily count, the cache and the errors are the
same for all of them.

Only the points (rounded to 4 decimals, about 11 m; the centre of a station board to 2, about a kilometre), the time,
the direction and the kinds of transport leave the computer. Planes are never asked for, and the walk to the first stop
and from the last one may take half an hour.
"""

import json
import logging
import math
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from travel_transit.config import BOARD_PATH, PLAN_PATH, STATIONS_PLAN_PATH, STOPS_PATH, Settings
from travel_transit.stations import slim, stop_names
from travel_transit.store import AnswerStore, Busy, DailyLimitReached

log = logging.getLogger("travel_transit")

MAX_BODY = 20_000_000
DETAIL_CHARS = 200
ITINERARIES = 5  # asked every time: the cache then serves any `max` up to 5
# Transitous's timetables include flights (some airports publish them): a journey by public transport on the ground
# never takes a plane. RAIL is every kind of train, from the S-Bahn to the long-distance ones.
TRANSIT_MODES = {
    "transit": "RAIL,BUS,COACH,TRAM,SUBWAY,FERRY,FUNICULAR,AERIAL_LIFT",
    "rail": "RAIL",
    "bus": "BUS,COACH",
}
# The walk to the first stop and from the last one may take half an hour (MOTIS's default is 15 minutes): the railway
# station of an airport is often more than a kilometre from the terminal, as in Düsseldorf
STREET_LEG_S = 1800

# --- the stations of a city ---
# A board is asked in pages of three hours that begin at fixed hours (00, 03, 06… UTC), and its centre is rounded to
# about a kilometre: the questions «Guangzhou → Shenzhen at 9:20» and «Guangzhou → Guilin at 10:05» then share a page.
BOARD_PAGE = timedelta(hours=3)
BOARD_TIMEOUT_S = 25.0  # a page of a very big city is some megabytes
NAMES_TTL_S = 30 * 24 * 3600  # the names of the stations of a city do not change in a month
BOARD_MODES = {
    # every train, named one by one: RAIL would bring the metro too, whose trains never leave the city
    "rail": "HIGHSPEED_RAIL,LONG_DISTANCE,NIGHT_RAIL,REGIONAL_RAIL,REGIONAL_FAST_RAIL,SUBURBAN",
    "bus": "COACH",  # between cities; the town buses within 30 km would be tens of thousands of departures
}
CHANGE_AT_STATION_MIN = 15  # changing trains in a big station (and going through its check again) takes this long
RADIUS_WALK_S = 6 * 3600  # with a radius MOTIS «walks» to every station in it, 30 km included, at walking speed
LANGUAGE = "en"  # the names in Latin letters where the timetable has them («Guangzhounan», as tickets print it)
KM_PER_DEGREE = 111.0


class UpstreamError(Exception):
    """Transitous gave no usable answer. `status` is what this service answers its own caller."""

    status = 502

    def __init__(self, detail: str, retry_after_s: float | None = None):
        self.detail = detail
        self.retry_after_s = retry_after_s
        super().__init__(detail)


class UpstreamRefused(UpstreamError):
    """`code` is the HTTP status of the refusal, None for an answer that makes no sense."""

    status = 502

    def __init__(self, detail: str, retry_after_s: float | None = None, code: int | None = None):
        super().__init__(detail, retry_after_s)
        self.code = code


class UpstreamUnavailable(UpstreamError):
    status = 503


class UpstreamTimeout(UpstreamError):
    status = 504


class LimitReached(UpstreamError):
    status = 429


class _Transient(Exception):
    """Worth one more try: a timeout, a dropped connection, the server's own trouble."""

    def __init__(self, final: UpstreamError):
        self.final = final
        super().__init__(final.detail)


@dataclass(frozen=True)
class Question:
    """One question to Transitous. The points are rounded to 4 decimals and the time to the minute, so that the same
    question asked twice is the same key of the cache."""

    from_lat: float
    from_lon: float
    to_lat: float
    to_lon: float
    time: datetime  # aware
    arrive_by: bool = False
    modes: str = "transit"  # a key of TRANSIT_MODES

    @property
    def params(self) -> dict[str, str]:
        moment = self.time.astimezone(UTC).replace(second=0, microsecond=0)
        return {
            "fromPlace": f"{self.from_lat:.4f},{self.from_lon:.4f}",
            "toPlace": f"{self.to_lat:.4f},{self.to_lon:.4f}",
            "time": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "arriveBy": "true" if self.arrive_by else "false",
            "numItineraries": str(ITINERARIES),
            "transitModes": TRANSIT_MODES[self.modes],
            "maxPreTransitTime": str(STREET_LEG_S),
            "maxPostTransitTime": str(STREET_LEG_S),
            "detailedTransfers": "false",  # no turn-by-turn walks: smaller answers, less work for the server
        }

    @property
    def key(self) -> str:
        p = self.params
        return f"{PLAN_PATH}|{p['fromPlace']}|{p['toPlace']}|{p['time']}|{p['arriveBy']}|{self.modes}"


@dataclass(frozen=True)
class BoardQuestion:
    """A page of the board of every station within `radius_m` of a point: what leaves them (or, with `arrivals`, what
    comes in) in the three hours from `start`, each train with the stops after (before) it."""

    lat: float
    lon: float
    radius_m: int
    start: datetime  # aware, at the beginning of a page (`page_of`)
    arrivals: bool = False
    modes: str = "rail"  # a key of BOARD_MODES

    @property
    def params(self) -> dict[str, str]:
        return {
            "center": f"{self.lat:.2f},{self.lon:.2f}",
            "radius": str(self.radius_m),
            "exactRadius": "true",
            "time": self.start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "arriveBy": "true" if self.arrivals else "false",
            "direction": "LATER",  # from `time` on, for arrivals too
            "window": str(int(BOARD_PAGE.total_seconds())),
            "n": "1",  # the window decides; with nothing in it the next train of all still comes
            "mode": BOARD_MODES[self.modes],
            "fetchStops": "true",
            "withAlerts": "false",
            "language": LANGUAGE,
        }

    @property
    def key(self) -> str:
        p = self.params
        return f"{BOARD_PATH}|{p['center']}|{p['radius']}|{p['time']}|{p['arriveBy']}|{self.modes}"


@dataclass(frozen=True)
class RadiusQuestion:
    """`/plan` between every station around one point and every station around another: for journeys with changes."""

    from_lat: float
    from_lon: float
    to_lat: float
    to_lon: float
    radius_m: int
    time: datetime  # aware
    arrive_by: bool = False
    modes: str = "rail"

    @property
    def params(self) -> dict[str, str]:
        near = Question(
            self.from_lat, self.from_lon, self.to_lat, self.to_lon, self.time, self.arrive_by, self.modes
        ).params
        return {
            **near,
            "transitModes": BOARD_MODES[self.modes],  # no metro: it is a way to the station, not one between cities
            "radius": str(self.radius_m),
            "maxPreTransitTime": str(RADIUS_WALK_S),
            "maxPostTransitTime": str(RADIUS_WALK_S),
            "minTransferTime": str(CHANGE_AT_STATION_MIN),
            "language": LANGUAGE,
        }

    @property
    def key(self) -> str:
        p = self.params
        where = f"{p['fromPlace']}|{p['toPlace']}|{p['radius']}"
        return f"{STATIONS_PLAN_PATH}|{where}|{p['time']}|{p['arriveBy']}|{self.modes}"


@dataclass(frozen=True)
class NamesQuestion:
    """The stations in a square around a point with the names the timetable itself uses (no language asked)."""

    lat: float
    lon: float
    radius_m: int
    modes: str = "rail"

    @property
    def params(self) -> dict[str, str]:
        lat, lon = round(self.lat, 2), round(self.lon, 2)
        up = self.radius_m / 1000 / KM_PER_DEGREE
        aside = min(180.0, up / max(0.01, math.cos(math.radians(lat))))
        return {
            # MOTIS wants the lower right corner first, then the upper left one
            "min": f"{max(-90.0, lat - up):.3f},{min(180.0, lon + aside):.3f}",
            "max": f"{min(90.0, lat + up):.3f},{max(-180.0, lon - aside):.3f}",
            "modes": BOARD_MODES[self.modes],
        }

    @property
    def key(self) -> str:
        p = self.params
        return f"{STOPS_PATH}|{p['min']}|{p['max']}|{self.modes}"


def page_of(moment: datetime) -> datetime:
    """The beginning of the page of a board that holds `moment`."""
    utc = moment.astimezone(UTC)
    midnight = utc.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + BOARD_PAGE * ((utc - midnight) // BOARD_PAGE)


def _a_plan(answer: Any) -> dict:
    if not isinstance(answer, dict) or not isinstance(answer.get("itineraries"), list):
        raise UpstreamRefused("Transitous sent an answer without itineraries.")
    return answer


def _a_board(answer: Any) -> dict:
    if not isinstance(answer, dict) or not isinstance(answer.get("stopTimes"), list):
        raise UpstreamRefused("Transitous sent an answer without a station board.")
    return slim(answer)


def _names(answer: Any) -> dict[str, str]:
    if not isinstance(answer, list):
        raise UpstreamRefused("Transitous sent an answer without stops.")
    return stop_names(answer)


def _error_text(body: bytes) -> str:
    try:
        data = json.loads(body)
    except ValueError:
        return ""
    text = data.get("error") if isinstance(data, dict) else None
    return text[:DETAIL_CHARS] if isinstance(text, str) else ""


def _retry_after(exc: HTTPError) -> float | None:
    value = exc.headers.get("Retry-After") if exc.headers else None
    try:
        return max(1.0, float(value)) if value else None
    except ValueError:
        return None


class Transitous:
    def __init__(
        self,
        settings: Settings,
        store: AnswerStore,
        *,
        opener: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ):
        self._settings = settings
        self._store = store
        self._opener = opener if opener is not None else urllib.request.build_opener()
        self._sleep = sleep
        self._clock = clock

    def plan(self, question: Question) -> tuple[dict, bool]:
        """The answer of `/plan` for a question and whether it came from the cache."""
        return self.ask(PLAN_PATH, question.params, question.key, _a_plan)

    def board(self, question: BoardQuestion) -> tuple[dict, bool]:
        """A page of the board of the stations around a point, made small (`stations.slim`)."""
        return self.ask(BOARD_PATH, question.params, question.key, _a_board, timeout_s=BOARD_TIMEOUT_S)

    def plan_between_stations(self, question: RadiusQuestion) -> tuple[dict, bool]:
        """`/plan` from any station around one point to any station around another."""
        return self.ask(STATIONS_PLAN_PATH, question.params, question.key, _a_plan, timeout_s=BOARD_TIMEOUT_S)

    def names(self, question: NamesQuestion) -> tuple[dict, bool]:
        """{stop id: its name in the local script} for the stations around a point; kept for a month."""
        return self.ask(STOPS_PATH, question.params, question.key, _names, ttl_s=NAMES_TTL_S)

    def ask(
        self,
        path: str,
        params: dict[str, str],
        key: str,
        read: Callable[[Any], Any],
        *,
        ttl_s: float | None = None,
        timeout_s: float | None = None,
    ) -> tuple[Any, bool]:
        """One question of any kind: from the cache, else in its turn from Transitous. `read` checks the answer
        (raising UpstreamRefused) and says what of it is kept. (what is kept, whether it came from the cache)"""
        kept = self._store.get(key)
        if kept is not None:
            try:
                return json.loads(kept), True
            except ValueError:  # a broken row is asked again
                pass
        body = self._fetch(path, params, timeout_s or self._settings.timeout_s)
        try:
            answer = json.loads(body)
        except ValueError:
            raise UpstreamRefused("Transitous sent an answer that is not JSON.") from None
        value = read(answer)
        packed = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        self._store.put(key, packed, self._settings.cache_ttl_s if ttl_s is None else ttl_s)
        return value, False

    def _fetch(self, path: str, params: dict[str, str], timeout_s: float) -> bytes:
        url = f"{self._settings.transitous_url}{path}?{urlencode(params)}"
        tries = 2  # the first one and one more for a transient failure
        for attempt in range(1, tries + 1):
            self._wait_turn()
            try:
                return self._once(url, timeout_s)
            except _Transient as exc:
                log.warning("transitous: %s (try %d of %d)", exc.final.detail, attempt, tries)
                if attempt == tries:
                    raise exc.final from None
        raise AssertionError("unreachable")

    def _wait_turn(self) -> None:
        """Book the next moment a request may go out and wait for it."""
        s = self._settings
        try:
            slot = self._store.book(min_interval_s=s.min_interval_s, daily_limit=s.daily_limit, max_wait_s=s.max_wait_s)
        except DailyLimitReached as exc:
            raise LimitReached(
                f"The daily limit of {s.daily_limit} requests to Transitous is reached. Try again later.",
                exc.retry_after_s,
            ) from None
        except Busy as exc:
            raise UpstreamUnavailable(
                "Too many requests are waiting for their turn. Try again soon.", exc.retry_after_s
            ) from None
        wait = slot - self._clock()
        if wait > 0:
            self._sleep(wait)

    def _once(self, url: str, timeout_s: float) -> bytes:
        request = urllib.request.Request(
            url, headers={"User-Agent": self._settings.user_agent, "Accept": "application/json"}
        )
        try:
            with self._opener.open(request, timeout=timeout_s) as response:
                body = response.read(MAX_BODY + 1)
        except HTTPError as exc:  # before URLError, which it extends
            try:
                detail = _error_text(exc.read(MAX_BODY + 1))
            except OSError:
                detail = ""
            if exc.code == 429:
                raise UpstreamUnavailable("Transitous asks to slow down. Try again later.", _retry_after(exc)) from None
            if exc.code >= 500:
                raise _Transient(UpstreamUnavailable(f"Transitous is in trouble (HTTP {exc.code}).")) from None
            said = f": {detail}" if detail else ""
            raise UpstreamRefused(f"Transitous refused the request (HTTP {exc.code}){said}", code=exc.code) from None
        except TimeoutError:
            raise _Transient(UpstreamTimeout("Transitous did not answer in time.")) from None
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise _Transient(UpstreamTimeout("Transitous did not answer in time.")) from None
            raise _Transient(UpstreamUnavailable("Transitous cannot be reached.")) from None
        except OSError:
            raise _Transient(UpstreamUnavailable("The connection to Transitous broke.")) from None
        if len(body) > MAX_BODY:
            raise UpstreamRefused("Transitous sent an answer that is too large.")
        return body
