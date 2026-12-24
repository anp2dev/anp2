"""One place that reads an app's route list.

Older FastAPI copies every included route into ``app.routes``. Newer FastAPI
keeps an included router as a single entry with no ``path`` and the real routes
under ``original_router``. Code that reads ``route.path`` goes through here so
the next change to that shape breaks one function and its test.
"""
from __future__ import annotations

from typing import Any, Iterable, Iterator


def flat_routes(routes: Iterable[Any]) -> Iterator[Any]:
    """Yield the routes themselves, walking into included routers."""
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is None:
            yield route
        else:
            yield from flat_routes(included.routes)
