"""What the service takes and gives: the request of `POST /journeys` and `POST /between-stations`, and their answers."""

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

Mode = Literal["walk", "bike", "car", "train", "metro", "tram", "bus", "coach", "ferry", "cable", "flight", "other"]
# How a journey was found: from door to door; a direct train on the station boards of the two places; or a journey with
# changes from any station of the one place to any station of the other
FoundBy = Literal["door", "stations", "stations_changes"]

RADIUS_KM = 30.0  # the high-speed stations of a big city are up to this far from its middle; Transitous allows it
MIN_RADIUS_KM = 1.0
MAX_TRAINS = 100


class Point(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    name: str | None = Field(default=None, max_length=120, description="shown instead of MOTIS's START / END")


class JourneysIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: Point = Field(alias="from")
    to: Point
    time: AwareDatetime = Field(description="ISO 8601 with an offset: «2026-11-09T19:00:00+01:00»")
    arrive_by: bool = Field(default=False, description="`time` is the latest arrival, not the earliest departure")
    max: int = Field(default=3, ge=1, le=5, description="at most this many journeys")
    modes: Literal["transit", "rail", "bus"] = Field(
        default="transit",
        description="`transit`: any public transport but planes; `rail`: trains only; `bus`: buses and coaches only",
    )
    stations: Literal["off", "auto"] = Field(
        default="off",
        description="`auto`: when nothing goes from door to door, the trains between all the stations of both places",
    )


class StationsIn(BaseModel):
    """`POST /between-stations`: the trains between all the stations of two places."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: Point = Field(alias="from")
    to: Point
    time: AwareDatetime
    arrive_by: bool = False
    max: int = Field(default=40, ge=1, le=MAX_TRAINS, description="at most this many journeys, the nearest in time")
    modes: Literal["rail", "bus"] = Field(default="rail", description="`rail`: trains; `bus`: long-distance coaches")
    radius_km: float = Field(
        default=RADIUS_KM, ge=MIN_RADIUS_KM, le=RADIUS_KM, description="how far from its point a station may be"
    )


class Stop(BaseModel):
    name: str
    lat: float
    lon: float
    track: str | None = Field(default=None, description="the platform or stand («3», «B»), when the timetable has it")
    stop_id: str | None = Field(default=None, description="the stop in the timetable's own words (0.4.0)")
    local_name: str | None = Field(
        default=None, description="the name in the local script, when `name` is another: «广州南» (0.4.0)"
    )


class Leg(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True, populate_by_name=True)

    mode: Mode
    operator: str | None = None
    operator_url: str | None = None
    line: str | None = None
    headsign: str | None = None
    from_: Stop = Field(alias="from")
    to: Stop
    departure: str = Field(description="local time of the stop, with its offset")
    arrival: str
    duration_min: int
    geometry: list[list[float]] | None = Field(default=None, description="[[lat, lon], …], thinned")


class Journey(BaseModel):
    duration_min: int
    transfers: int
    departure: str
    arrival: str
    legs: list[Leg]
    found_by: FoundBy = "door"
    # a journey between stations starts and ends at them: the straight line from the points asked, in km. The caller
    # adds the road. None: the journey starts and ends at the points themselves
    access_km_from: float | None = None
    access_km_to: float | None = None


class Station(BaseModel):
    name: str
    local_name: str | None = None
    stop_id: str
    lat: float
    lon: float
    km: float = Field(description="from the point asked, in a straight line")
    trains: int = Field(description="how many of the direct trains found use it")


class Board(BaseModel):
    """What the station boards came to: how many direct trains there are, in what time, and from which stations."""

    direct: int = Field(description="all the direct trains found, those past `max` too")
    since: str = Field(description="the time that was looked through, ISO 8601")
    until: str
    complete: bool = Field(description="false: a part of that time could not be asked, there may be more trains")
    origins: list[Station]
    destinations: list[Station]


class Source(BaseModel):
    name: str = "Transitous"
    url: str = "https://transitous.org/sources/"
    osm: str = "© OpenStreetMap contributors"


class JourneysOut(BaseModel):
    journeys: list[Journey]
    source: Source = Field(default_factory=Source)
    cached: bool
    board: Board | None = Field(default=None, description="only when the station boards were asked (0.4.0)")


class Health(BaseModel):
    status: Literal["ok"] = "ok"
    version: str
    requests_last_24h: int
    daily_limit: int
