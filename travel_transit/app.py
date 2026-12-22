"""The HTTP service: `GET /health`, `POST /journeys` and `POST /between-stations`, over `service.TravelTransit`.

Errors are JSON with a `detail` (FastAPI's own shape): 422 for a request that does not fit, 429 when the daily limit
is reached, 502 when Transitous refused or sent nonsense, 503 when it cannot be reached or asks to slow down, 504
when it did not answer in time. A `Retry-After` header says when to come back, when that is known.

The log holds the two points rounded to 3 decimals (about 100 m), how many journeys were found and whether they came
from the cache: no names, no times, nothing else of the request.
"""

import math

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from travel_transit import __version__
from travel_transit.config import Settings
from travel_transit.models import Health, JourneysIn, JourneysOut, StationsIn
from travel_transit.service import TravelTransit
from travel_transit.store import AnswerStore
from travel_transit.transitous import Transitous, UpstreamError


def create_app(
    settings: Settings | None = None, *, store: AnswerStore | None = None, transitous: Transitous | None = None
) -> FastAPI:
    """The service. Tests hand in their own store and client (a fake clock, a fake network)."""
    service = TravelTransit(settings, store, transitous=transitous)
    app = FastAPI(
        title="travel-transit",
        version=__version__,
        description="Public-transport journeys from Transitous (https://transitous.org), asked politely.",
    )
    app.state.settings = service.settings
    app.state.store = service.store
    app.state.transitous = service.transitous

    @app.exception_handler(UpstreamError)
    def upstream_error(request: Request, exc: UpstreamError) -> JSONResponse:
        headers = {"Retry-After": str(math.ceil(exc.retry_after_s))} if exc.retry_after_s else None
        return JSONResponse({"detail": exc.detail}, status_code=exc.status, headers=headers)

    @app.get("/health")
    def health() -> Health:
        return service.health()

    @app.post("/journeys")
    def journeys(body: JourneysIn) -> JourneysOut:
        """Journeys by public transport between two points, leaving after (or arriving before) a moment."""
        return service.journeys(body)

    @app.post("/between-stations")
    def between_stations(body: StationsIn) -> JourneysOut:
        """The trains between all the stations of two places, whichever station of a city they use."""
        return service.between_stations(body)

    return app
