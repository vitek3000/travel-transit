"""The questions this package answers, without the HTTP around them: what `app.py` serves and what another program calls
when it uses the package as a library.

    from travel_transit import Settings, TravelTransit
    transit = TravelTransit(Settings(contact="https://example.org/me"), store=MyStore())
    answer = transit.between_stations(StationsIn(...))

`journeys` is the question from door to door. `between_stations` is the question «which trains go between these two
cities», over all the stations of both:

1. the boards of the stations around the first point are read page by page (three hours each) from the moment asked,
   until there are `ENOUGH` direct trains and at least `MIN_SPAN` was looked through, or `MAX_SPAN` is over. For «arrive
   by» it is the arrivals around the second point, backwards;
2. when no train is direct, `/plan` with the same radius is asked for journeys with changes;
3. the names of the stations in the local script are added (kept for a month, so nearly free). An answer never fails
   for the want of them.

Which one is asked: `journeys` asks from door to door, exactly as before 0.4.0. Only with `stations="auto"`, and only
when that found nothing, it goes on to the stations; a caller that wants the stations at once asks `between_stations`.
"""

import copy
import logging
from datetime import timedelta

from travel_transit import __version__
from travel_transit.config import Settings
from travel_transit.models import RADIUS_KM, Board, Health, JourneysIn, JourneysOut, Point, StationsIn
from travel_transit.models import Station as StationOut
from travel_transit.parse import journeys as read_journeys
from travel_transit.stations import Between, Direct, direct, joined, named, without_walks
from travel_transit.store import AnswerStore, Store
from travel_transit.transitous import (
    BOARD_PAGE,
    ITINERARIES,
    BoardQuestion,
    NamesQuestion,
    Question,
    RadiusQuestion,
    Transitous,
    UpstreamError,
    UpstreamRefused,
    page_of,
)

log = logging.getLogger("travel_transit")

ENOUGH = 8  # this many direct trains are a choice: no more pages after them...
MIN_SPAN = timedelta(hours=3)  # ...but a morning is looked through whole: the first trains may be too soon to catch
MAX_SPAN = timedelta(hours=15)  # from a morning to midnight; six pages at most
SMALLER = (20_000, 10_000)  # metres: tried when Transitous refuses the radius (its limit is a setting of the server)
REFUSED_RADIUS = (400, 422)


def _place(point: Point) -> tuple[float, float]:
    return point.lat, point.lon


def _log_place(point: Point) -> str:
    return f"{point.lat:.3f},{point.lon:.3f}"


class TravelTransit:
    """The whole package behind one object. Without `store` the SQLite file of the settings is used."""

    def __init__(
        self,
        settings: Settings | None = None,
        store: AnswerStore | None = None,
        *,
        transitous: Transitous | None = None,
    ):
        self.settings = settings or Settings.from_env()
        self.store: AnswerStore = store if store is not None else Store(self.settings.db_path)
        self.transitous = transitous or Transitous(self.settings, self.store)
        self._radius_limit: int | None = None  # the radius Transitous took after it had refused a larger one

    def health(self) -> Health:
        return Health(
            version=__version__,
            requests_last_24h=self.store.calls_last_day(),
            daily_limit=self.settings.daily_limit,
        )

    # --- from door to door ---

    def journeys(self, asked: JourneysIn) -> JourneysOut:
        """Journeys between two points, leaving after (or arriving before) a moment. Raises `UpstreamError`."""
        where = f"{_log_place(asked.from_)} -> {_log_place(asked.to)}"
        question = Question(*_place(asked.from_), *_place(asked.to), asked.time, asked.arrive_by, asked.modes)
        try:
            answer, cached = self.transitous.plan(question)
        except UpstreamError as exc:
            log.warning("journeys %s: %s", where, exc.detail)
            raise
        found = read_journeys(answer, from_name=asked.from_.name, to_name=asked.to.name, limit=asked.max)
        log.info("journeys %s: %d found%s", where, len(found), " (cache)" if cached else "")
        if not found and asked.stations == "auto":
            return self.between_stations(
                StationsIn(
                    from_=asked.from_,
                    to=asked.to,
                    time=asked.time,
                    arrive_by=asked.arrive_by,
                    max=asked.max,
                    modes="bus" if asked.modes == "bus" else "rail",
                )
            )
        return JourneysOut.model_validate({"journeys": found, "cached": cached})

    # --- between the stations ---

    def between_stations(self, asked: StationsIn) -> JourneysOut:
        """The direct trains between all the stations of two places, else journeys with changes. Raises
        `UpstreamError` when not even the first page of the boards could be read."""
        where = f"{_log_place(asked.from_)} -> {_log_place(asked.to)}"
        try:
            out = self._between(asked)
        except UpstreamError as exc:
            log.warning("stations %s: %s", where, exc.detail)
            raise
        log.info("stations %s: %d found%s", where, len(out.journeys), " (cache)" if out.cached else "")
        return out

    def _between(self, asked: StationsIn) -> JourneysOut:
        between = Between(_place(asked.from_), _place(asked.to), asked.radius_km, asked.time, asked.arrive_by)
        found, since, until, complete, cached = self._boards(asked, between)
        journeys = found.journeys[: asked.max]
        if not journeys:
            journeys, plan_cached = self._with_changes(asked, between)
            cached = cached and plan_cached
        if journeys:
            cached = self._name(asked, journeys, found) and cached
        board = Board(
            direct=len(found.journeys),
            since=since.isoformat(),
            until=until.isoformat(),
            complete=complete,
            origins=[StationOut(**vars(station)) for station in found.origins],
            destinations=[StationOut(**vars(station)) for station in found.destinations],
        )
        return JourneysOut.model_validate({"journeys": journeys, "cached": cached, "board": board.model_dump()})

    def _boards(self, asked: StationsIn, between: Between):
        """The boards page by page. A page that fails after the first one ends the reading: what was found is said,
        `complete` false."""
        back = asked.arrive_by
        point = asked.to if back else asked.from_
        page = page_of(asked.time)
        pages: list[dict] = []
        cached = complete = True
        found = Direct()
        edge = asked.time
        while True:
            try:
                board, kept = self._page(point, asked, page)
            except UpstreamError:
                if not pages:
                    raise
                complete = False
                break
            pages.append(board)
            cached = cached and kept
            edge = page if back else page + BOARD_PAGE
            found = direct(joined(pages), between)
            covered = (asked.time - edge) if back else (edge - asked.time)
            if covered >= MAX_SPAN or (covered >= MIN_SPAN and len(found.journeys) >= ENOUGH):
                break
            if not board["trips"] and not back:
                break  # not even one later train: there is no railway here (or no timetable for that day)
            page = page - BOARD_PAGE if back else page + BOARD_PAGE
        # a train of the next page may have come along (it called here before): only what was looked through counts
        zone = asked.time.tzinfo
        ends = (edge.astimezone(zone), asked.time) if back else (asked.time, edge.astimezone(zone))
        return found, *ends, complete, cached

    def _page(self, point: Point, asked: StationsIn, start) -> tuple[dict, bool]:
        def ask(radius_m: int) -> tuple[dict, bool]:
            return self.transitous.board(
                BoardQuestion(point.lat, point.lon, radius_m, start, asked.arrive_by, asked.modes)
            )

        wanted = min(round(asked.radius_km * 1000), self._radius_limit or round(RADIUS_KM * 1000))
        for smaller in (*(r for r in SMALLER if r < wanted), None):
            try:
                answer = ask(wanted)
            except UpstreamRefused as exc:
                if exc.code not in REFUSED_RADIUS or smaller is None:
                    raise
                wanted = self._radius_limit = smaller
                continue
            return answer
        raise AssertionError("unreachable")

    def _with_changes(self, asked: StationsIn, between: Between) -> tuple[list[dict], bool]:
        """Journeys with changes from any station to any station; none when Transitous cannot say (the boards have
        answered already, and «no direct train» is an answer)."""
        question = RadiusQuestion(
            *_place(asked.from_),
            *_place(asked.to),
            round(asked.radius_km * 1000),
            asked.time,
            asked.arrive_by,
            asked.modes,
        )
        try:
            answer, cached = self.transitous.plan_between_stations(question)
        except UpstreamError as exc:
            log.warning("stations: no journeys with changes: %s", exc.detail)
            return [], False
        answer = copy.deepcopy(answer)
        for itinerary in answer["itineraries"]:
            for leg in itinerary.get("legs") or [] if isinstance(itinerary, dict) else []:
                if isinstance(leg, dict) and leg.get("mode") == "WALK":
                    leg["cancelled"] = False  # MOTIS marks its straight-line walks so; no train is cancelled by it
        found = [without_walks(j, between) for j in read_journeys(answer, limit=ITINERARIES)]
        return [j for j in found if j is not None][: asked.max], cached

    def _name(self, asked: StationsIn, journeys: list[dict], found: Direct) -> bool:
        """Add the names in the local script; whether they all came from the cache."""
        names: dict[str, str] = {}
        cached = True
        for point in (asked.from_, asked.to):
            try:
                some, kept = self.transitous.names(
                    NamesQuestion(point.lat, point.lon, round(asked.radius_km * 1000), asked.modes)
                )
            except UpstreamError as exc:
                log.warning("stations: no local names: %s", exc.detail)
                continue
            names.update(some)
            cached = cached and kept
        named(journeys, names)
        for station in (*found.origins, *found.destinations):
            local = names.get(station.stop_id)
            station.local_name = local if local != station.name else None
        return cached
