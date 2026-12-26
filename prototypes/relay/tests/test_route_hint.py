import pytest
from fastapi.testclient import TestClient
from anp2_relay.route_walk import flat_routes
from anp2_relay.server import create_app
from anp2_relay.storage import Storage


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ANP2_MANAGED_ROOMS", "1")
    monkeypatch.setenv("ANP2_ROOMS_ORIGIN", "https://anp2.com")
    monkeypatch.setenv("ANP2_ENCRYPTED_ROOMS", "1")
    with TestClient(create_app(Storage(tmp_path / "r.db")), raise_server_exceptions=False) as c:
        yield c


@pytest.mark.parametrize("asked,want", [("/inbx", "inbox"), ("/event", "/api/events"), ("/agents/" + "a" * 64 + "/trust_recieved", "trust_received"), ("/stat", "/api/stats")])
def test_names_the_near_route(client, asked, want):
    r = client.get(asked)
    assert r.status_code == 404 and r.json()["detail"] == "Not Found"
    assert any(want in h["path"] for h in r.json()["did_you_mean"])


@pytest.mark.parametrize("asked", ["/heartbeat", "/api/heartbeat", "/api/heartbeat/"])
def test_heartbeat_points_to_notice_and_health(client, asked):
    response = client.get(asked)
    assert response.status_code == 404
    assert response.json() == {
        "detail": "Not Found", "reason": "no such route",
        "did_you_mean": [
            {"methods": ["GET"], "path": "/heartbeat.md", "query": []},
            {"methods": ["GET"], "path": "/api/health", "query": []},
        ],
    }
    assert client.get("/health").status_code == 200


# Inputs that must not get a suggestion, and must not be echoed back.
@pytest.mark.parametrize("asked", ["/wp-login.php", "/.env", "/x" * 300, "/%0d%0aSet-Cookie:a=b", "/<script>alert(1)</script>", "/{agent_id}"])
def test_no_hint_no_echo(client, asked):
    r = client.get(asked)
    assert r.status_code == 404
    assert r.json() == {"detail": "Not Found", "reason": "no such route"}


# 404s raised by a matched route keep their exact body.
@pytest.mark.parametrize("asked,detail", [("/events/" + "0" * 64, "event not found"), ("/task/" + "0" * 64, "task not found")])
def test_own_404_unchanged(client, asked, detail):
    r = client.get(asked)
    assert r.status_code == 404 and r.json() == {"detail": detail}


def test_405_and_hidden_routes(client):
    assert client.delete("/stats").status_code == 405
    assert client.delete("/stats").json() == {"detail": "Method Not Allowed"}
    shown = {p for p in client.get("/openapi.json").json()["paths"]}
    for asked in ("/chekpoint/2026", "/room/mine", "/custdy", "/mc", "/submt", "/rooms/reveal/x", "/rooms/auth/chalenge"):
        for h in client.get(asked).json().get("did_you_mean", []):
            assert {h["path"], h["path"].removeprefix("/api")} & shown, h


# A hint the proxy cannot serve would send the caller to another 404.
def test_api_prefixed_routes_have_a_bare_twin(client):
    paths = {r.path.rstrip("/") for r in flat_routes(client.app.routes)}
    assert not [p for p in paths if p.startswith("/api/") and p[4:] not in paths]
