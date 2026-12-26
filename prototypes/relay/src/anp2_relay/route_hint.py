"""Name the nearest documented route when a request matches no route at all."""
from __future__ import annotations

from difflib import SequenceMatcher

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException

PUBLIC_PREFIX = "/api"
MAX_PATH = 160
MAX_HINTS = 3
MIN_SCORE = 0.75
# Public GET destinations, including files served outside the relay.
COMMON_MISSES = {"/api/heartbeat": ("/heartbeat.md", "/api/health")}


def public_path(path: str) -> str:
    # The proxy strips one /api, and routes registered as /api/... also exist without it.
    return path if path.startswith(PUBLIC_PREFIX + "/") else PUBLIC_PREFIX + path


def _words(path: str) -> list[str]:
    return [part for part in path.lower().split("/") if part and not part.startswith("{")]


def _score(asked: list[str], route: list[str]) -> float:
    if not asked or not route:
        return 0.0
    best = [max(SequenceMatcher(None, word, other).ratio() for other in route) for word in asked]
    near = [ratio for ratio in best if ratio >= MIN_SCORE]
    # Most asked words must have a counterpart; ids and extra words cost a little.
    if 2 * len(near) <= len(asked):
        return 0.0
    return sum(near) / len(near) - 0.05 * (len(asked) - len(near)) - 0.02 * abs(len(route) - len(near))


def nearest_routes(app: FastAPI, path: str) -> list[dict]:
    if len(path) > MAX_PATH:
        return []
    destinations = COMMON_MISSES.get(public_path(path.rstrip("/")))
    if destinations:
        return [{"methods": ["GET"], "path": target, "query": []} for target in destinations]
    asked = [word for word in _words(path)[:6] if word != "api"]
    found = {}
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.include_in_schema:
            continue
        shown = public_path(route.path)
        score = _score(asked, [word for word in _words(shown) if word != "api"])
        if score >= MIN_SCORE - 0.05:
            methods = sorted(route.methods)
            found[(-score, shown, *methods)] = {
                "methods": methods,
                "path": shown,
                "query": [param.alias for param in route.dependant.query_params],
            }
    return [found[key] for key in sorted(found)[:MAX_HINTS]]


def install(app: FastAPI) -> None:
    @app.exception_handler(HTTPException)
    async def unknown_route(request: Request, error: HTTPException):
        # A matched route sets "endpoint"; its own 404 keeps its own body.
        if error.status_code != 404 or error.detail != "Not Found" or "endpoint" in request.scope:
            return await http_exception_handler(request, error)
        body = {"detail": "Not Found", "reason": "no such route"}
        hints = nearest_routes(app, request.scope["path"])
        if hints:
            body["did_you_mean"] = hints
        return JSONResponse(body, status_code=404)
