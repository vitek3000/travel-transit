# travel-transit

A small HTTP service that asks [Transitous](https://transitous.org) for public-transport journeys between two
points and answers with plain JSON: trains, buses and coaches with their operators, lines, stops, local departure and
arrival times, the number of transfers and the line of each leg for a map.

Transitous is a free, community-run public-transport router for the whole world, built on
[MOTIS](https://github.com/motis-project/motis) and on open timetable data. Its usage policy asks that the code that
uses it be open source and that the use stay light. This service is that code: one place that talks to Transitous,
with the limits of the policy built in, that other programs on the same computer can ask.

It was written to give a trip planner real departure times for the way from an airport to a town (and back), and it
works for any two points that Transitous covers.

## Run it

You need [uv](https://docs.astral.sh/uv/) and Python 3.12 or newer.

```bash
uv sync
uv run python -m travel_transit        # http://127.0.0.1:8790
```

Settings, all optional, from environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `TRANSIT_HOST` | `127.0.0.1` | where to listen; keep it local unless you know why not |
| `TRANSIT_PORT` | `8790` | the port |
| `TRANSIT_DB` | `data/travel-transit.sqlite3` | the small SQLite file with the request counter and the cache |
| `TRANSIT_CONTACT` | `https://github.com/vitek3000/travel-transit` | the contact sent in the `User-Agent`; **set your own** if you run a fork |
| `TRANSIT_DAILY_LIMIT` | `700` | requests to Transitous in any 24 hours; it can be lowered, never raised above 700 |
| `TRANSITOUS_URL` | `https://api.transitous.org` | for tests against a local fake only; the policy forbids the staging host in applications |

## API

### `GET /health`

```json
{"status": "ok", "version": "0.4.0", "requests_last_24h": 12, "daily_limit": 700}
```

### `POST /journeys`

```json
{
  "from": {"lat": 50.8454, "lon": 4.3570, "name": "Brussels Central"},
  "to": {"lat": 50.8497, "lon": 5.6896, "name": "Maastricht"},
  "time": "2026-11-09T19:45:00+01:00",
  "arrive_by": false,
  "max": 3,
  "modes": "transit"
}
```

* `time` is ISO 8601 **with an offset**: the earliest departure, or with `"arrive_by": true` the latest arrival.
* `max` is 1 to 5 (3 by default). `name` is optional: it replaces MOTIS's `START` and `END` in the answer.
* `modes` (0.3.0): `transit` (the default) is any public transport but planes, `rail` is trains only, `bus` is buses
  and coaches only. Planes are never asked for: some airports publish their flights in Transitous, and a journey "by
  public transport" from Düsseldorf airport once came back by way of Cagliari. A journey that still has a plane is left
  out.
* The walk to the first stop and from the last one may take up to 30 minutes (MOTIS's default is 15): the railway
  station of an airport is often more than a kilometre from the terminal.

Answer (shortened):

```json
{
  "journeys": [
    {
      "duration_min": 120,
      "transfers": 2,
      "departure": "2026-11-09T19:59:00+01:00",
      "arrival": "2026-11-09T21:59:00+01:00",
      "legs": [
        {"mode": "walk", "operator": null, "line": null, "headsign": null,
         "from": {"name": "Brussels Central", "lat": 50.8454, "lon": 4.357, "track": null},
         "to": {"name": "Bruxelles-Central", "lat": 50.84565, "lon": 4.3568, "track": null},
         "departure": "2026-11-09T19:59:00+01:00", "arrival": "2026-11-09T20:01:00+01:00",
         "duration_min": 2, "geometry": null},
        {"mode": "train", "operator": "NMBS/SNCB", "operator_url": "http://www.belgiantrain.be/",
         "line": "IC 518", "headsign": "Eupen",
         "from": {"name": "Bruxelles-Central", "lat": 50.84565, "lon": 4.3568, "track": "3"},
         "to": {"name": "Liège-Guillemins", "lat": 50.62455, "lon": 5.5667, "track": "5"},
         "departure": "2026-11-09T20:01:00+01:00", "arrival": "2026-11-09T20:59:00+01:00",
         "duration_min": 58, "geometry": [[50.84565, 4.3568], [50.8597, 4.36085], "…"]}
      ]
    }
  ],
  "source": {"name": "Transitous", "url": "https://transitous.org/sources/", "osm": "© OpenStreetMap contributors"},
  "cached": false
}
```

* Times are local to the stop where they happen, with the offset of that place.
* `track` is the platform or stand of a stop («3», «12b», «B»), when the timetable gives one: the current track when
  real-time data changed it, else the scheduled one (MOTIS's `track`, else `scheduledTrack`). `null` when it is not
  known, which is often the case for buses and for the ends of a walk. Added in 0.2.0; a caller written for 0.1.0
  simply does not read it.
* `mode` is one of `walk`, `bike`, `car`, `train`, `metro`, `tram`, `bus`, `coach`, `ferry`, `cable`, `flight`,
  `other`.
* `geometry` is the leg's line as `[[lat, lon], …]`, thinned to at most 200 points (about 25 m of tolerance). Walks
  have none: the service asks Transitous for the transit legs in detail and the walks in brief.
* A journey with a cancelled leg is left out, and so is a journey that is only a walk.
* An empty `journeys` list is a real answer: Transitous has nothing for that time. Timetables that are not published
  yet (a winter timetable in October, say) come back empty too.
* `stations` (0.4.0): `"off"` (the default) asks from door to door and nothing else, exactly as before 0.4.0. With
  `"auto"`, when nothing goes from door to door, the next question is asked in its place.

### `POST /between-stations` (0.4.0)

«Which trains go between these two cities», over **all** the stations of both. The question from door to door walks to
the first stop, so it finds nothing where the stations are 10–30 km from the middle of the city and the metro is not
in the timetable data (all of mainland China). This one does not need to know which station is the main one.

```json
{
  "from": {"lat": 23.1291, "lon": 113.2644},
  "to": {"lat": 22.5431, "lon": 114.0579},
  "time": "2026-12-23T09:30:00+08:00",
  "arrive_by": false,
  "radius_km": 30,
  "max": 40,
  "modes": "rail"
}
```

* `radius_km` is 1 to 30 (30 by default): how far from its point a station may be. A station near both points belongs
  to the nearer one, and a station that keeps another time than the nearest one of its place (Shenzhen, seen from Hong
  Kong) is left out: it is across a border.
* `modes` is `rail` (every train but the metro) or `bus` (long-distance coaches).
* `max` is 1 to 100 (40 by default): the journeys nearest in time to the moment asked.

Answer (shortened): the journeys have the shape of `/journeys`, and `board` says what the station boards came to.

```json
{
  "journeys": [
    {
      "duration_min": 36, "transfers": 0,
      "departure": "2026-12-23T09:30:00+08:00", "arrival": "2026-12-23T10:06:00+08:00",
      "found_by": "stations", "access_km_from": 15.3, "access_km_to": 8.4,
      "legs": [
        {"mode": "train", "line": "G3813", "headsign": "Fuzhounan",
         "from": {"name": "Guangzhounan", "local_name": "广州南", "lat": 22.99141, "lon": 113.26404,
                  "track": null, "stop_id": "cn-china-railway_IZQ"},
         "to": {"name": "Shenzhenbei", "local_name": "深圳北", "lat": 22.61204, "lon": 114.02395,
                "track": null, "stop_id": "cn-china-railway_IOQ"},
         "departure": "2026-12-23T09:30:00+08:00", "arrival": "2026-12-23T10:06:00+08:00", "duration_min": 36}
      ]
    }
  ],
  "board": {
    "direct": 90, "since": "2026-12-23T09:30:00+08:00", "until": "2026-12-23T14:00:00+08:00", "complete": true,
    "origins": [{"name": "Guangzhounan", "local_name": "广州南", "km": 15.3, "trains": 42, "…": "…"}],
    "destinations": [{"name": "Shenzhenbei", "local_name": "深圳北", "km": 8.4, "trains": 46, "…": "…"}]
  },
  "cached": false
}
```

* **The journey starts and ends at the stations.** `access_km_from` and `access_km_to` are the straight line from the
  points asked: the way to the station and from it is the caller's to add.
* `found_by` is `stations` for a direct train and `stations_changes` for a journey with changes, which is asked for
  only when no train is direct. (`door` is a journey of `/journeys`.) Transitous «walks» to a station 15 km away in a
  straight line; those walks are not real and are cut off.
* A train that calls at several stations of a city is one journey, with the pair of stations that makes the shortest
  way from door to door, a kilometre to a station counted as two minutes.
* `name` is in Latin letters as tickets print it, where the timetable has it; `local_name` is the name in the local
  script when it is another one. `stop_id` is new in `/journeys` too; `local_name` is always `null` there.
* `board.direct` counts all the direct trains found from `since` to `until`. The boards are read three hours at a time
  until there are 8 direct trains and at least three hours were looked through, or 15 hours are over; with `arrive_by`,
  backwards from the moment. `complete: false`: a part of that time could not be read, there may be more trains.
* An answer costs one request a page (one to six), one for each city's station names (kept for a month) and one more
  when no train is direct.

Errors are JSON with a `detail`:

| Status | When |
|---|---|
| 422 | the request does not fit (a time without an offset, `max` above 5, a point off the globe) |
| 429 | the daily limit is reached; `Retry-After` says when a place frees |
| 502 | Transitous refused the request or sent something that is not a plan |
| 503 | Transitous cannot be reached, asks to slow down, or too many requests wait for their turn |
| 504 | Transitous did not answer within 10 seconds, 25 for a station board (after one more try) |

## Use it as a library

```bash
pip install git+https://github.com/vitek3000/travel-transit
```

```python
from travel_transit import Settings, StationsIn, TravelTransit, UpstreamError

transit = TravelTransit(Settings(contact="https://example.org/contact"), store=MyStore())
answer = transit.between_stations(StationsIn.model_validate({"from": {…}, "to": {…}, "time": "…"}))
```

`TravelTransit` answers the same questions without HTTP: `journeys(JourneysIn)`, `between_stations(StationsIn)` and
`health()`; they raise `UpstreamError` (`status`, `detail`, `retry_after_s`). Calls wait for their turn, so call it from
a thread, not from an event loop.

The store is an interface of four methods, `travel_transit.AnswerStore`; `Store` (SQLite) is the default and the
example to follow. A program on several servers must give one that all of them share, because the limits below are for
all of them together:

| Method | What it does |
|---|---|
| `get(key) -> bytes \| None` | the answer kept under a key, `None` when there is none or it has expired |
| `put(key, body, ttl_s)` | keeps an answer for that many seconds |
| `book(*, min_interval_s, daily_limit, max_wait_s) -> float` | books, in one atomic step, the moment the next request may start; raises `DailyLimitReached` or `Busy` |
| `calls_last_day() -> int` | the moments booked in the last 24 hours |

## How it follows the Transitous usage policy

* **Open source.** This repository, under the MIT licence.
* **Light use.**
  * At most one request a second and 700 in any 24 hours (the policy asks to talk to the Transitous team above about
    720). Both are counted in the SQLite file before a request leaves, so two copies of the service sharing the file
    keep them together.
  * Every answer is kept for 6 hours: the same question in that time never reaches Transitous. Points are rounded to
    4 decimals (about 11 m) and times to the minute, so near-identical questions are one question.
  * The station boards go through the same booking, cache and errors. Their pages begin at fixed hours and their centre
    is rounded to about a kilometre, so different questions about one city share them; of an answer of some megabytes
    only the trains and their stops are kept. The names of the stations are kept for a month.
  * A request waits at most 10 seconds (25 for a station board). A timeout, a dropped connection or a server error is tried once more, a
    refusal never, and a `429` from Transitous is passed on at once, not retried.
  * The service only answers the questions it is asked: no prefetching, no background jobs, no scraping loops.
    (Whoever needs bulk data should download the source datasets, as the policy says.)
* **Contact.** Every request carries `User-Agent: travel-transit/<version> (+<contact>)`.
* **The production API only** (`https://api.transitous.org`: `/api/v1/plan`, and for the stations `/api/v6/stoptimes`,
  `/api/v6/plan` and `/api/v6/map/stops`); never the staging host. `fetchStops` and `radius`, which the stations need,
  are marked experimental by MOTIS: an answer without them is read as «no trains», never guessed.
* **Attribution.** Every answer carries `source`: the link to [the Transitous sources](https://transitous.org/sources/)
  and the OpenStreetMap credit. A program that shows these journeys must show both where it shows them, for example
  «Timetables: Transitous · © OpenStreetMap contributors», each linked.

## Data and licences

The journeys come from Transitous, which combines the timetables (GTFS, GTFS-RT, NeTEx and others) published by
transport operators and public bodies, each under its own licence, with OpenStreetMap data
(© OpenStreetMap contributors, [ODbL](https://www.openstreetmap.org/copyright)) for the walks and the stops. The
list of sources and their licences is at <https://transitous.org/sources/>. Some of those licences require attribution
and some exclude commercial use, which is why Transitous itself does not allow commercial use. The MIT licence of
this repository covers its code only, not the data that passes through it.

The trains of mainland China come from the feed `cn-china-railway`, made by
[chinese-railway-gtfs](https://github.com/wensimehrp/chinese-railway-gtfs) and licensed
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). A program that shows them must credit it, for example:
«Trains in China: chinese-railway-gtfs (github.com/wensimehrp/chinese-railway-gtfs), CC BY 4.0, by way of Transitous».
It is not an official timetable: check a train before buying a ticket.

The test fixtures are trimmed, hand-edited samples in the shape of a Transitous answer (`board_guangzhou.json` holds
five departures of that feed).

## Privacy

* No keys and no accounts: Transitous needs neither.
* What leaves the computer: the two points (rounded to 4 decimals; to 2 for a station board), the time and whether it
  is an arrival time.
  Names given in the request never leave the service.
* The log holds the two points rounded to 3 decimals (about 100 m), the number of journeys found and whether they came
  from the cache. No names, no times, no client addresses (`python -m travel_transit` turns the web server's access
  log off).
* The SQLite file holds the moments of the requests of the last two days and the answers of the last 6 hours.

## Development

```bash
uv sync
uv run pytest -q            # no test reaches the network
uv run ruff check . && uv run ruff format --check .
```

The service calls `/api/v1/plan`, whose lines are Google polylines with precision 7. Precision 7 cannot hold a
longitude beyond ±107.37°, so a leg there comes without `geometry` rather than with a wrong one.

## Licence

MIT, © 2026 Viktar Viorstav. See [LICENSE](LICENSE).
