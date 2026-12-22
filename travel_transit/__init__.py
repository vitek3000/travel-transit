"""travel-transit: a small, polite service that asks Transitous for public-transport journeys.

It runs as an HTTP service (`python -m travel_transit`), and another program may call it in its own process: see
`service.TravelTransit` and `store.AnswerStore`. The names below are the library's; the rest is its own business.
"""

from typing import TYPE_CHECKING, Any

__version__ = "0.4.0"

if TYPE_CHECKING:
    from travel_transit.config import Settings
    from travel_transit.models import JourneysIn, JourneysOut, StationsIn
    from travel_transit.service import TravelTransit
    from travel_transit.store import AnswerStore, Busy, DailyLimitReached, Store
    from travel_transit.transitous import UpstreamError

__all__ = [
    "AnswerStore",
    "Busy",
    "DailyLimitReached",
    "JourneysIn",
    "JourneysOut",
    "Settings",
    "StationsIn",
    "Store",
    "TravelTransit",
    "UpstreamError",
    "__version__",
]

_HOMES = {
    "AnswerStore": "store",
    "Busy": "store",
    "DailyLimitReached": "store",
    "Store": "store",
    "JourneysIn": "models",
    "JourneysOut": "models",
    "StationsIn": "models",
    "Settings": "config",
    "TravelTransit": "service",
    "UpstreamError": "transitous",
}


def __getattr__(name: str) -> Any:
    """The names are found when they are asked for: `config` itself reads `__version__` from here."""
    if name in _HOMES:
        from importlib import import_module

        return getattr(import_module(f"travel_transit.{_HOMES[name]}"), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
