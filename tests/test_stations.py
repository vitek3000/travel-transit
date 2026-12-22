"""The trains between all the stations of two places: the boards, the pages, the radius, the fallback, the names."""

import json
from datetime import UTC, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeOpener, fixture, fixture_bytes
from travel_transit import AnswerStore, Settings, StationsIn, Store, TravelTransit, __version__
from travel_transit.app import create_app
from travel_transit.stations import Between, direct, joined, slim, stop_names
from travel_transit.transitous import (
    BoardQuestion,
    LimitReached,
    NamesQuestion,
    RadiusQuestion,
    Transitous,
    UpstreamRefused,
    UpstreamTimeout,
    page_of,
)

CST = timezone(timedelta(hours=8))
GUANGZHOU, SHENZHEN, HONG_KONG = (23.1291, 113.2644), (22.5431, 114.0579), (22.2793, 114.1628)
EIGHT = datetime(2026, 12, 23, 8, 0, tzinfo=CST)
BOARD = fixture_bytes("board_guangzhou.json")
NOTHING = b'{"stopTimes": []}'
NO_NAMES = b"[]"
NO_PLAN = b'{"itineraries": []}'


def between(at=EIGHT, a=GUANGZHOU, b=SHENZHEN, radius=30.0, arrive_by=False) -> Between:
    return Between(a, b, radius, at, arrive_by)


def event(trip: str, leaves: str, arrives: str, line: str = "G1", **change) -> dict:
    """A departure of Guangzhounan that calls at Shenzhenbei; the times are UTC."""
    raw = json.loads(json.dumps(fixture("board_guangzhou.json")["stopTimes"][0]))
    raw |= {"tripId": trip, "tripShortName": line} | change
    raw["place"]["departure"] = leaves
    raw["nextStops"][0]["arrival"] = arrives
    return raw


def page(*events: dict) -> bytes:
    return json.dumps({"stopTimes": list(events)}).encode()


def many(count: int, hour: int) -> bytes:
    return page(
        *(
            event(f"t{hour}-{n}", f"2026-12-23T{hour:02d}:{n:02d}:00Z", f"2026-12-23T{hour:02d}:{n + 30:02d}:00Z")
            for n in range(count)
        )
    )


@pytest.fixture
def make(settings, store, clock):
    def make(*replies, settings_=None, **kw):
        opener = FakeOpener(*replies, **kw)
        used = settings_ or settings
        transitous = Transitous(used, store, opener=opener, sleep=clock.sleep, clock=clock)
        return TravelTransit(used, store, transitous=transitous), opener

    return make


def ask(**change) -> StationsIn:
    body = {
        "from": {"lat": GUANGZHOU[0], "lon": GUANGZHOU[1]},
        "to": {"lat": SHENZHEN[0], "lon": SHENZHEN[1]},
        "time": EIGHT.isoformat(),
    }
    return StationsIn.model_validate(body | change)


def query(opener, index: int) -> tuple[str, dict[str, str]]:
    url = urlsplit(opener.requests[index].full_url)
    return url.path, {name: values[0] for name, values in parse_qs(url.query).items()}


# --- the board ---


def test_every_direct_train_of_every_station_is_found_once_with_its_number_and_stations():
    found = direct(slim(fixture("board_guangzhou.json")), between())
    said = [
        (j["legs"][0]["line"], j["legs"][0]["from"]["name"], j["legs"][0]["to"]["name"], j["duration_min"])
        for j in found.journeys
    ]
    # C7017 calls at two stations of Guangzhou and is on the board twice; the train to Zhuhai does not go there
    assert said == [
        ("G3809", "Guangzhounan", "Shenzhenbei", 40),
        ("G6517", "Guangzhounan", "Futian", 51),
        ("C7017", "Guangzhoudong", "Shenzhen", 72),
    ]
    assert all(j["found_by"] == "stations" and j["transfers"] == 0 for j in found.journeys)


def test_a_leg_has_local_times_the_track_the_ids_and_the_end_of_the_line_in_latin_letters():
    train = direct(slim(fixture("board_guangzhou.json")), between()).journeys[1]
    leg = train["legs"][0]
    assert (leg["departure"], leg["arrival"]) == ("2026-12-23T08:15:00+08:00", "2026-12-23T09:06:00+08:00")
    assert leg["from"]["track"] == "7" and leg["from"]["stop_id"] == "cn-china-railway_IZQ"
    assert leg["headsign"] == "Hkwestkowloon" and leg["mode"] == "train"
    assert (train["access_km_from"], train["access_km_to"]) == (15.3, 0.7)


def test_the_stations_are_counted_the_busiest_first():
    found = direct(slim(fixture("board_guangzhou.json")), between())
    assert [(s.name, s.trains) for s in found.origins] == [("Guangzhounan", 2), ("Guangzhoudong", 1)]
    assert {s.name for s in found.destinations} == {"Shenzhenbei", "Futian", "Shenzhen"}


def test_only_the_stations_within_the_radius_count():
    found = direct(slim(fixture("board_guangzhou.json")), between(radius=10.0))  # Guangzhounan is 15 km away
    assert [j["legs"][0]["line"] for j in found.journeys] == ["C7017"]


def test_a_station_near_both_places_belongs_to_the_nearer_one():
    found = direct(slim(fixture("board_guangzhou.json")), between(b=HONG_KONG))
    ends = {j["legs"][0]["line"]: j["legs"][0]["to"]["name"] for j in found.journeys}
    assert ends["G6517"] == "Hkwestkowloon"
    here = direct(slim(fixture("board_guangzhou.json")), between(a=SHENZHEN, b=HONG_KONG)).journeys
    assert [(j["legs"][0]["from"]["name"], j["legs"][0]["to"]["name"]) for j in here] == [("Futian", "Hkwestkowloon")]


def test_a_station_across_a_border_is_not_a_station_of_the_city():
    found = direct(slim(fixture("board_guangzhou.json")), between(b=HONG_KONG))
    # G3809 and C7017 end in Shenzhen, within 30 km of Hong Kong but on another clock
    assert [(j["legs"][0]["line"], j["legs"][0]["to"]["name"]) for j in found.journeys] == [("G6517", "Hkwestkowloon")]


def test_a_train_that_left_before_the_moment_is_not_offered_unless_it_can_be_caught_at_a_later_station():
    found = direct(slim(fixture("board_guangzhou.json")), between(EIGHT + timedelta(minutes=17)))
    assert [(j["legs"][0]["line"], j["legs"][0]["from"]["name"]) for j in found.journeys] == [
        ("C7017", "Guangzhoudong")
    ]


def test_arriving_by_a_time_the_latest_train_comes_first():
    by = datetime(2026, 12, 23, 9, 0, tzinfo=CST)
    found = direct(slim(fixture("board_guangzhou.json")), between(by, arrive_by=True))
    assert [(j["legs"][0]["line"], j["arrival"][11:16]) for j in found.journeys] == [
        ("G6517", "08:51"),
        ("G3809", "08:41"),
    ]


def test_a_cancelled_train_a_closed_door_and_an_unreadable_row_are_left_out():
    good = event("ok", "2026-12-23T00:10:00Z", "2026-12-23T00:40:00Z", "G5")
    closed = event("closed", "2026-12-23T00:11:00Z", "2026-12-23T00:41:00Z")
    closed["place"]["pickupType"] = "NOT_ALLOWED"
    skipped = event("skipped", "2026-12-23T00:12:00Z", "2026-12-23T00:42:00Z")
    skipped["nextStops"][0]["cancelled"] = True
    broken = event("broken", "2026-12-23T00:13:00Z", "2026-12-23T00:43:00Z")
    del broken["place"]["lat"]
    gone = event("gone", "2026-12-23T00:14:00Z", "2026-12-23T00:44:00Z", tripCancelled=True)
    board = slim({"stopTimes": [good, closed, skipped, broken, gone, "nonsense"]})
    assert [j["legs"][0]["line"] for j in direct(board, between()).journeys] == ["G5"]


def test_two_pages_are_one_board():
    first = slim(json.loads(page(event("a", "2026-12-23T00:10:00Z", "2026-12-23T00:40:00Z", "G1"))))
    second = slim(json.loads(page(event("b", "2026-12-23T03:10:00Z", "2026-12-23T03:40:00Z", "G2"))))
    assert len(direct(joined([first, second, first]), between()).journeys) == 2


# --- the questions ---


def test_a_board_is_asked_by_a_rounded_centre_and_a_page_of_three_hours():
    start = page_of(datetime(2026, 12, 23, 9, 30, tzinfo=CST))
    assert start == datetime(2026, 12, 23, 0, 0, tzinfo=UTC)
    params = BoardQuestion(23.1291, 113.2644, 30_000, start).params
    assert params["center"] == "23.13,113.26" and params["radius"] == "30000" and params["exactRadius"] == "true"
    assert params["time"] == "2026-12-23T00:00:00Z" and params["window"] == "10800"
    assert params["fetchStops"] == "true" and params["language"] == "en"
    assert "HIGHSPEED_RAIL" in params["mode"] and "BUS" not in params["mode"] and "AIRPLANE" not in params["mode"]


def test_questions_that_differ_have_different_keys_of_the_cache_and_near_ones_the_same():
    start = page_of(EIGHT)
    base = BoardQuestion(23.1291, 113.2644, 30_000, start)
    others = [
        BoardQuestion(23.1291, 113.2644, 20_000, start),
        BoardQuestion(23.1291, 113.2644, 30_000, start + timedelta(hours=3)),
        BoardQuestion(23.1291, 113.2644, 30_000, start, arrivals=True),
        BoardQuestion(23.1291, 113.2644, 30_000, start, modes="bus"),
        BoardQuestion(22.5431, 114.0579, 30_000, start),
        RadiusQuestion(*GUANGZHOU, *SHENZHEN, 30_000, EIGHT),
        RadiusQuestion(*GUANGZHOU, *SHENZHEN, 20_000, EIGHT),
        NamesQuestion(*GUANGZHOU, 30_000),
        NamesQuestion(*SHENZHEN, 30_000),
    ]
    assert len({base.key, *(q.key for q in others)}) == 1 + len(others)
    assert BoardQuestion(23.1302, 113.2612, 30_000, start).key == base.key
    assert all(len(q.key) < 250 for q in (base, *others))


# --- the pages ---


def test_eight_trains_in_three_hours_are_enough_and_the_names_are_added(make):
    names = json.dumps(
        [{"stopId": "cn-china-railway_IZQ", "name": "广州南"}, {"stopId": "cn-china-railway_IOQ", "name": "深圳北"}]
    )
    transit, opener = make(many(9, 0), names.encode(), NO_NAMES)
    out = transit.between_stations(ask(max=5))
    assert [query(opener, i)[0] for i in range(3)] == ["/api/v6/stoptimes", "/api/v6/map/stops", "/api/v6/map/stops"]
    assert len(out.journeys) == 5 and out.board.direct == 9 and out.board.complete and not out.cached
    first = out.journeys[0].legs[0]
    assert (first.from_.name, first.from_.local_name) == ("Guangzhounan", "广州南")
    assert (first.to.name, first.to.local_name) == ("Shenzhenbei", "深圳北")
    assert (out.board.origins[0].local_name, out.board.origins[0].trains) == ("广州南", 9)
    assert (out.board.since, out.board.until) == ("2026-12-23T08:00:00+08:00", "2026-12-23T11:00:00+08:00")


def test_with_few_trains_the_next_pages_are_read_a_second_apart(make, clock):
    transit, opener = make(many(2, 0), many(3, 3), many(4, 6), NO_NAMES, NO_NAMES)
    out = transit.between_stations(ask())
    assert out.board.direct == 9 and len(opener.requests) == 5
    assert [query(opener, i)[1]["time"][11:16] for i in range(3)] == ["00:00", "03:00", "06:00"]
    assert clock.slept == [1.0] * 4


def test_a_day_is_looked_through_and_no_more(make):
    transit, opener = make(*[many(1, h) for h in (0, 3, 6, 9, 12)], NO_NAMES, NO_NAMES)
    out = transit.between_stations(ask())
    assert out.board.direct == 5 and len(opener.requests) == 7  # 15 hours are five pages, then the names


def test_the_same_question_again_costs_nothing_and_another_city_shares_the_board(make):
    transit, opener = make(many(9, 0), NO_NAMES, NO_NAMES, NO_NAMES)
    transit.between_stations(ask())
    assert transit.between_stations(ask()).cached is True and len(opener.requests) == 3
    # Hong Kong: the board of Guangzhou is in hand (G6517 is not in it, so nothing is found on its first page)
    north = {"lat": 22.62, "lon": 114.03}
    assert transit.between_stations(ask(to=north)).board.direct == 9 and len(opener.requests) == 4


def test_the_names_of_the_stations_are_kept_for_a_month(make, clock):
    transit, opener = make(many(9, 0), NO_NAMES, NO_NAMES, many(9, 0))
    transit.between_stations(ask())
    clock.now += 7 * 3600
    assert transit.between_stations(ask()).board.direct == 9 and len(opener.requests) == 4


def test_arrive_by_reads_the_arrivals_of_the_second_place_backwards(make):
    raw = event("late", "2026-12-23T00:10:00Z", "2026-12-23T00:40:00Z", "G9")
    arrival = raw | {"place": raw["nextStops"][0], "previousStops": [raw["place"]], "nextStops": []}
    transit, opener = make(*[page(arrival)] * 6, NO_NAMES, NO_NAMES)
    out = transit.between_stations(ask(time="2026-12-23T10:00:00+08:00", arrive_by=True))
    path, params = query(opener, 0)
    assert params["arriveBy"] == "true" and params["center"] == "22.54,114.06" and params["direction"] == "LATER"
    assert query(opener, 1)[1]["time"] == "2026-12-22T21:00:00Z"
    assert [j.legs[0].line for j in out.journeys] == ["G9"]
    assert out.board.until == "2026-12-23T10:00:00+08:00" and out.board.since < out.board.until


def test_a_page_that_fails_after_the_first_leaves_what_was_found_and_says_so(make):
    transit, _ = make(many(2, 0), TimeoutError(), TimeoutError(), NO_NAMES, NO_NAMES)
    out = transit.between_stations(ask())
    assert out.board.direct == 2 and out.board.complete is False
    assert out.board.until == "2026-12-23T11:00:00+08:00"


def test_a_first_page_that_fails_is_an_error(make):
    transit, _ = make(TimeoutError(), TimeoutError())
    with pytest.raises(UpstreamTimeout):
        transit.between_stations(ask())


def test_names_that_do_not_come_do_not_cost_the_trains(make):
    transit, _ = make(many(9, 0), (400, b"{}"), (400, b"{}"))
    out = transit.between_stations(ask())
    assert out.board.direct == 9 and out.journeys[0].legs[0].from_.local_name is None


def test_a_radius_that_is_refused_is_asked_smaller_and_remembered(make):
    transit, opener = make((422, b'{"error": "radius"}'), many(9, 0), NO_NAMES, NO_NAMES, NOTHING, NO_PLAN)
    transit.between_stations(ask())
    assert [query(opener, i)[1]["radius"] for i in (0, 1)] == ["30000", "20000"]
    transit.between_stations(ask(time="2026-12-24T08:00:00+08:00"))  # another day: straight with the radius that works
    assert query(opener, 4)[1]["radius"] == "20000"


def test_a_radius_refused_to_the_end_is_a_refusal(make):
    transit, opener = make(*[(400, b"{}")] * 3)
    with pytest.raises(UpstreamRefused):
        transit.between_stations(ask())
    assert [query(opener, i)[1]["radius"] for i in range(3)] == ["30000", "20000", "10000"]


def test_the_boards_are_under_the_same_daily_limit(make, settings):
    gentle = Settings(db_path=settings.db_path, transitous_url=settings.transitous_url, daily_limit=1)
    transit, opener = make(many(9, 0), settings_=gentle)
    out = transit.between_stations(ask())  # the names are over the limit: the trains stay
    assert out.board.direct == 9 and len(opener.requests) == 1
    with pytest.raises(LimitReached):
        transit.between_stations(ask(time="2026-12-24T08:00:00+08:00"))


def test_a_429_is_not_retried_here_either(make):
    transit, opener = make((429, b"{}"))
    with pytest.raises(Exception) as caught:
        transit.between_stations(ask())
    assert caught.value.status == 503 and len(opener.requests) == 1


# --- journeys with changes ---


def walk(a: str, b: str, start: str, end: str) -> dict:
    there = {"name": a, "lat": 23.13, "lon": 113.26, "tz": "Asia/Shanghai"}
    here = {"name": b, "lat": 23.13, "lon": 113.26, "tz": "Asia/Shanghai"}
    return {"mode": "WALK", "from": there, "to": here, "startTime": start, "endTime": end, "cancelled": True}


def ride(a: dict, b: dict, start: str, end: str, line: str) -> dict:
    return {"mode": "HIGHSPEED_RAIL", "from": a, "to": b, "startTime": start, "endTime": end, "tripShortName": line}


def test_without_a_direct_train_the_journeys_with_changes_are_asked_and_marked(make):
    south = {"name": "Guangzhounan", "stopId": "IZQ", "lat": 22.9914, "lon": 113.264, "tz": "Asia/Shanghai"}
    middle = {"name": "Humen", "stopId": "HUM", "lat": 22.86, "lon": 113.67, "tz": "Asia/Shanghai"}
    north = {"name": "Shenzhenbei", "stopId": "IOQ", "lat": 22.612, "lon": 114.0239, "tz": "Asia/Shanghai"}
    plan = {
        "itineraries": [
            {
                "startTime": "2026-12-23T00:00:00Z",
                "endTime": "2026-12-23T05:00:00Z",
                "transfers": 1,
                "legs": [
                    walk("START", "Guangzhounan", "2026-12-23T00:00:00Z", "2026-12-23T02:50:00Z"),
                    ride(south, middle, "2026-12-23T02:50:00Z", "2026-12-23T03:10:00Z", "G1"),
                    walk("Humen", "Humen", "2026-12-23T03:10:00Z", "2026-12-23T03:25:00Z"),
                    ride(middle, north, "2026-12-23T03:30:00Z", "2026-12-23T03:50:00Z", "G2"),
                    walk("Shenzhenbei", "END", "2026-12-23T03:50:00Z", "2026-12-23T05:00:00Z"),
                ],
            }
        ]
    }
    transit, opener = make(NOTHING, json.dumps(plan).encode(), NO_NAMES, NO_NAMES)
    out = transit.between_stations(ask())
    path, params = query(opener, 1)
    assert path == "/api/v6/plan" and params["radius"] == "30000" and int(params["maxPreTransitTime"]) > 3600
    assert "SUBWAY" not in params["transitModes"] and params["minTransferTime"] == "15"
    (journey,) = out.journeys
    assert journey.found_by == "stations_changes" and out.board.direct == 0
    assert [leg.line for leg in journey.legs] == ["G1", "G2"]  # no walk of three hours, no walk inside a station
    assert (journey.departure, journey.duration_min, journey.transfers) == ("2026-12-23T10:50:00+08:00", 60, 1)
    assert (journey.access_km_from, journey.access_km_to) == (15.3, 8.4)


def test_a_place_without_trains_is_an_empty_answer_after_one_board(make):
    transit, opener = make(NOTHING, NO_PLAN)
    out = transit.between_stations(ask())
    assert out.journeys == [] and out.board.direct == 0 and len(opener.requests) == 2


def test_changes_that_cannot_be_asked_leave_no_direct_train_as_the_answer(make):
    transit, _ = make(NOTHING, (400, b"{}"))
    assert transit.between_stations(ask()).journeys == []


# --- the HTTP, and which question is asked ---


def client(transit: TravelTransit) -> TestClient:
    return TestClient(create_app(transit.settings, store=transit.store, transitous=transit.transitous))


BODY = {
    "from": {"lat": GUANGZHOU[0], "lon": GUANGZHOU[1]},
    "to": {"lat": SHENZHEN[0], "lon": SHENZHEN[1]},
    "time": "2026-12-23T08:00:00+08:00",
}


def test_the_door_to_door_question_stays_alone_unless_the_stations_are_asked_for(make):
    transit, opener = make(NO_PLAN)
    answer = client(transit).post("/journeys", json=BODY).json()
    assert answer["journeys"] == [] and answer["board"] is None and len(opener.requests) == 1


def test_with_auto_the_stations_are_asked_only_when_nothing_goes_from_door_to_door(make):
    transit, opener = make(NO_PLAN, many(9, 0), NO_NAMES, NO_NAMES)
    answer = client(transit).post("/journeys", json={**BODY, "stations": "auto"}).json()
    assert len(answer["journeys"]) == 3 and answer["board"]["direct"] == 9
    transit, opener = make(fixture_bytes("plan_bru_mst.json"))
    tomorrow = {**BODY, "time": "2026-12-24T08:00:00+08:00", "stations": "auto"}
    answer = client(transit).post("/journeys", json=tomorrow).json()
    assert {j["found_by"] for j in answer["journeys"]} == {"door"} and len(opener.requests) == 1


def test_between_stations_over_http_and_its_checks(make):
    transit, _ = make(many(9, 0), NO_NAMES, NO_NAMES)
    http = client(transit)
    answer = http.post("/between-stations", json=BODY).json()
    leg = answer["journeys"][0]["legs"][0]
    assert leg["from"]["name"] == "Guangzhounan" and answer["source"]["name"] == "Transitous"
    for change in ({"radius_km": 31}, {"max": 101}, {"modes": "transit"}, {"time": "2026-12-23T08:00:00"}):
        assert http.post("/between-stations", json={**BODY, **change}).status_code == 422


# --- the package as a library ---


class Memory:
    """A store of somebody else's: the four things of `AnswerStore`."""

    def __init__(self):
        self.kept: dict[str, bytes] = {}
        self.calls = 0

    def get(self, key: str) -> bytes | None:
        return self.kept.get(key)

    def put(self, key: str, body: bytes, ttl_s: float) -> None:
        self.kept[key] = body

    def book(self, *, min_interval_s: float, daily_limit: int, max_wait_s: float) -> float:
        self.calls += 1
        return 0.0

    def calls_last_day(self) -> int:
        return self.calls


def test_another_store_serves_as_well_and_no_file_is_made(tmp_path):
    mine: AnswerStore = Memory()
    settings = Settings(db_path=tmp_path / "none.sqlite3", transitous_url="https://transitous.test")
    opener = FakeOpener(many(9, 0), NO_NAMES, NO_NAMES)
    transit = TravelTransit(settings, mine, transitous=Transitous(settings, mine, opener=opener))
    assert transit.between_stations(ask()).board.direct == 9
    assert transit.health().requests_last_24h == 3 and transit.health().version == __version__
    assert transit.between_stations(ask()).cached and not (tmp_path / "none.sqlite3").exists()


def test_what_is_kept_of_a_board_is_small(make, store):
    transit, _ = make(BOARD, *[NOTHING] * 1, NO_NAMES, NO_NAMES)
    transit.between_stations(ask())
    kept = store.get(BoardQuestion(*GUANGZHOU, 30_000, page_of(EIGHT)).key)
    assert kept is not None and len(kept) < len(BOARD) / 2


def test_the_names_of_the_library_and_of_a_list_of_stops():
    import travel_transit

    assert all(getattr(travel_transit, name) is not None for name in travel_transit.__all__)
    assert travel_transit.Store is Store
    with pytest.raises(AttributeError):
        _ = travel_transit.nothing
    assert stop_names([{"stopId": "a", "name": "甲"}, {"name": "no id"}, 5]) == {"a": "甲"}
