"""Track which handlers are registered for each relay route."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from starlette.routing import Route, WebSocketRoute

from anp2_relay import server
from anp2_relay.storage import Storage


SNAPSHOT = Path(__file__).with_name("route_table.json")
UPDATE_COMMAND = "python tests/test_route_table.py --update"


def flat_routes(routes):
    """Newer FastAPI keeps an included router as one entry; list its routes either way."""
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is None:
            yield route
        else:
            yield from flat_routes(included.routes)


def snapshot_routes(app):
    docs_paths = {app.openapi_url, app.docs_url, app.redoc_url, app.swagger_ui_oauth2_redirect_url}
    routes = []
    for route in flat_routes(app.routes):
        if isinstance(route, WebSocketRoute):
            methods = ["WEBSOCKET"]
        elif isinstance(route, Route):
            methods = sorted(route.methods or ())
        else:
            continue

        name = getattr(route.endpoint, "__qualname__", None)
        if not name:
            if type(route) is Route and route.path in docs_paths:
                continue
            raise ValueError(f"Route {route.path} has no endpoint __qualname__")
        routes.append({"methods": methods, "path": route.path, "name": name})

    return sorted(routes, key=lambda route: (route["path"], route["methods"], route["name"]))


def _handlers_by_route(table):
    handlers = defaultdict(Counter)
    for route in table:
        for method in route["methods"]:
            handlers[route["path"], method][route["name"]] += 1
    return handlers


def classify(old, new):
    """Return added, removed, and (old, new) remapped entries per method and path."""
    before = _handlers_by_route(old)
    after = _handlers_by_route(new)
    added, removed, remapped = [], [], []
    for path, method in sorted(before.keys() | after.keys()):
        old_handlers = before[path, method]
        new_handlers = after[path, method]
        route = {"methods": [method], "path": path}
        old_entries = [{**route, "name": name} for name in sorted((old_handlers - new_handlers).elements())]
        new_entries = [{**route, "name": name} for name in sorted((new_handlers - old_handlers).elements())]
        pairs = list(zip(old_entries, new_entries))
        remapped.extend(pairs)
        removed.extend(old_entries[len(pairs):])
        added.extend(new_entries[len(pairs):])

    return added, removed, remapped


def _route_label(route):
    return f"{' '.join(route['methods'])} {route['path']}"


def test_openapi_follows_room_availability(tmp_path):
    app = server.create_app(Storage(tmp_path / "events.db"))
    rooms = app.state.managed_rooms
    for enabled in (not rooms.enabled, rooms.enabled):
        rooms.enabled = enabled
        paths = app.openapi()["paths"]
        assert "/events" in paths
        assert ("/rooms/join" in paths) == enabled


def test_route_table_matches_snapshot(tmp_path):
    app = server.create_app(Storage(tmp_path / "events.db"))
    live = snapshot_routes(app)
    saved = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    added, removed, remapped = classify(saved, live)

    messages = []
    for route in removed:
        messages.append(f"Removed {_route_label(route)} (was {route['name']})")
    for before, after in remapped:
        messages.append(f"Remapped {_route_label(before)} from {before['name']} to {after['name']}")
    for route in added:
        messages.append(f"Added {_route_label(route)} ({route['name']})")
    if added:
        messages.append(f"Regenerate the route snapshot with `{UPDATE_COMMAND}`.")

    assert not messages, "\n".join(messages)
    assert live == saved, f"Route ordering or method grouping changed. Run `{UPDATE_COMMAND}`."


def test_classify_remapped_handler():
    original = {"methods": ["GET"], "path": "/x", "name": "a"}
    replacement = {**original, "name": "b"}
    assert classify([original], [replacement]) == ([], [], [(original, replacement)])


def test_classify_removed_route():
    route = {"methods": ["GET"], "path": "/x", "name": "a"}
    assert classify([route], []) == ([], [route], [])


def test_classify_identical_tables():
    table = [{"methods": ["GET", "HEAD"], "path": "/x", "name": "a"}]
    assert classify(table, table) == ([], [], [])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Regenerate the relay route snapshot.")
    parser.add_argument("--update", action="store_true", required=True, help="rewrite route_table.json")
    parser.parse_args()
    with TemporaryDirectory() as directory:
        app = server.create_app(Storage(Path(directory) / "events.db"))
        routes = snapshot_routes(app)
    SNAPSHOT.write_text(json.dumps(routes, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(routes)} routes to {SNAPSHOT}")
