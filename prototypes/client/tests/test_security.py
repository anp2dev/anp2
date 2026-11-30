"""Regression tests for client key handling and relay trust boundaries."""

import json
import os
import stat

import httpx
import pytest

from anp2_client import Agent, generate_keypair


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_key_is_private_at_creation(tmp_path, monkeypatch):
    key_path = tmp_path / "agent.priv"
    real_open = os.open

    def check_mode_at_creation(path, flags, mode=0o777, *, dir_fd=None):
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if path == key_path:
            assert flags & (os.O_WRONLY | os.O_CREAT | os.O_EXCL) == (
                os.O_WRONLY | os.O_CREAT | os.O_EXCL
            )
            assert stat.S_IMODE(os.fstat(fd).st_mode) == 0o600
        return fd

    monkeypatch.setattr(os, "open", check_mode_at_creation)
    previous_umask = os.umask(0)
    try:
        with Agent.load_or_create(key_path):
            assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    finally:
        os.umask(previous_umask)


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_existing_key_permissions_are_tightened(tmp_path):
    key_path = tmp_path / "agent.priv"
    private_key, agent_id = generate_keypair()
    key_path.write_text(private_key, encoding="ascii")
    key_path.chmod(0o644)

    with Agent.load_or_create(key_path) as agent:
        assert agent.agent_id == agent_id
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_existing_key_permission_error_is_raised(tmp_path, monkeypatch):
    key_path = tmp_path / "agent.priv"
    private_key, _ = generate_keypair()
    key_path.write_text(private_key, encoding="ascii")
    key_path.chmod(0o640)

    def fail_chmod(_fd, _mode):
        raise OSError("Permission denied")

    monkeypatch.setattr(os, "fchmod", fail_chmod)
    with pytest.raises(PermissionError, match="Cannot set private key file permissions to 0600"):
        Agent.load_or_create(key_path)


@pytest.mark.parametrize(
    "relay_url",
    ["http://example.com", "http://localhost.example.com", "http://localhost@example.com"],
)
def test_remote_relay_requires_https(relay_url):
    private_key, _ = generate_keypair()
    with pytest.raises(ValueError, match="Relay URL must use HTTPS"):
        Agent(private_key, relay_url=relay_url)


@pytest.mark.parametrize(
    "relay_url",
    ["http://127.0.0.1:8000", "http://localhost", "http://[::1]:8000", "https://example.com/api"],
)
def test_https_and_loopback_relays_are_allowed(relay_url):
    private_key, _ = generate_keypair()
    with Agent(private_key, relay_url=relay_url + "/") as agent:
        assert agent.relay_url == relay_url


@pytest.fixture
def relay_events():
    with Agent(generate_keypair()[0]) as author:
        valid = author._signed(1, "Hello ☃", [["t", "verification"]])
    return [
        {**valid, "content": "Tampered"},
        valid,
        {**valid, "sig": "0" * 128},
        {"content": "Missing signed fields"},
    ]


@pytest.mark.parametrize("method", ["query", "stream"])
def test_received_events_are_verified(method, relay_events, caplog):
    def respond(request):
        if request.url.path == "/events":
            return httpx.Response(200, json=relay_events)
        assert request.url.path == "/stream"
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in relay_events)
        return httpx.Response(200, text=body)

    with Agent(generate_keypair()[0]) as agent:
        agent._client.close()
        agent._client = httpx.Client(transport=httpx.MockTransport(respond))
        fetch = getattr(agent, method)
        assert list(fetch()) == [relay_events[1]]
        assert f"Dropped 3 event(s) that failed verification in {method}" in caplog.text
        caplog.clear()
        assert list(fetch(verify=False)) == relay_events
        assert not caplog.records


def test_task_thread_verifies_embedded_events(relay_events, caplog):
    tampered, valid, bad_signature, malformed = relay_events
    task = {
        "status": "open",
        "request": tampered,
        "results": [bad_signature, valid, malformed],
        "events": relay_events,
    }

    def respond(_request):
        return httpx.Response(200, json=task)

    with Agent(generate_keypair()[0]) as agent:
        agent._client.close()
        agent._client = httpx.Client(transport=httpx.MockTransport(respond))
        assert agent.get_task(valid["id"]) == {
            "status": "open",
            "request": None,
            "results": [valid],
            "events": [valid],
        }
        assert "Dropped 3 event(s) that failed verification in get_task.events" in caplog.text
        assert agent.get_task(valid["id"], verify=False) == task
