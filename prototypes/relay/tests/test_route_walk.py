from types import SimpleNamespace

from anp2_relay.route_walk import flat_routes


def _route(path):
    return SimpleNamespace(path=path)


def _included(*routes):
    # Newer FastAPI: one entry, no path, the real routes under original_router.
    return SimpleNamespace(original_router=SimpleNamespace(routes=list(routes)))


def test_flat_list_is_returned_as_is():
    routes = [_route("/events"), _route("/rooms/join")]
    assert [r.path for r in flat_routes(routes)] == ["/events", "/rooms/join"]


def test_included_router_entries_are_walked_in_order():
    routes = [_route("/events"), _included(_route("/rooms/join"), _included(_route("/rooms/keys"))), _route("/stream")]
    assert [r.path for r in flat_routes(routes)] == ["/events", "/rooms/join", "/rooms/keys", "/stream"]


def test_included_router_entry_itself_is_never_yielded():
    wrapper = _included(_route("/rooms/join"))
    yielded = list(flat_routes([wrapper]))
    assert wrapper not in yielded
    assert all(hasattr(r, "path") for r in yielded)
