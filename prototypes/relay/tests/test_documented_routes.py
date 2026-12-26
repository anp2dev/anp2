"""Check that the relay serves its published API routes."""

import json
from collections import defaultdict
from pathlib import Path

import pytest
from starlette.routing import Route

from anp2_relay import server
from anp2_relay.route_walk import flat_routes
from anp2_relay.storage import Storage


OPENAPI = Path(__file__).resolve().parents[3] / "site" / ".well-known" / "openapi.json"
HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
KNOWN_UNROUTED = {
    "/api/e/{event_id}": "served by the production relay, not in this repo's code (2026-12-25)",
    "/api/threads/{event_id}": "served by the production relay, not in this repo's code (2026-12-25)",
}


@pytest.fixture(scope="module")
def documented_paths():
    return json.loads(OPENAPI.read_text(encoding="utf-8"))["paths"]


@pytest.fixture
def app_routes(tmp_path):
    app = server.create_app(Storage(tmp_path / "events.db"))
    routes = defaultdict(set)
    for route in flat_routes(app.routes):
        if isinstance(route, Route):
            routes[route.path].update(route.methods or ())
    return routes


def _matching_paths(path):
    paths = {path, "/api" + path}
    if path == "/api" or path.startswith("/api/"):
        paths.add(path.removeprefix("/api"))
    return paths


def _missing_routes(paths, routes):
    missing = []
    for path, item in paths.items():
        matches = _matching_paths(path) & routes.keys()
        methods = HTTP_METHODS & item.keys()
        if not matches and not methods:
            missing.append(path)
        for method in methods:
            if not any(method.upper() in routes[match] for match in matches):
                missing.append(f"{method.upper()} {path}")
    return sorted(missing)


def test_every_documented_path_is_routed(documented_paths, app_routes):
    paths = {path: item for path, item in documented_paths.items() if path not in KNOWN_UNROUTED}
    missing = _missing_routes(paths, app_routes)
    assert not missing, "Missing documented routes:\n" + "\n".join(missing)


def test_known_unrouted_list_is_current(documented_paths, app_routes):
    undocumented = KNOWN_UNROUTED.keys() - documented_paths.keys()
    routed = [path for path in KNOWN_UNROUTED if _matching_paths(path) & app_routes.keys()]
    assert not (undocumented or routed), (
        f"No longer documented: {sorted(undocumented)}\nNow routed: {sorted(routed)}"
    )


def test_missing_routes_reports_unknown_path_and_wrong_method(app_routes):
    paths = {
        "/api/definitely-not-a-route": {"get": {}},
        "/api/health": {"get": {}, "post": {}},
    }
    assert _missing_routes(paths, app_routes) == [
        "GET /api/definitely-not-a-route",
        "POST /api/health",
    ]
