"""Offline regression checks for the CLI and standalone participation clients.

Run after building prototypes/anp2-client-js with npm run build.
The relay runs in process, so these tests need no listening sockets.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

from fastapi.testclient import TestClient
import httpx
from nacl.signing import SigningKey, VerifyKey
import pytest

from anp2_relay.pow import (
    PIP_002_MANDATORY_KINDS,
    PIP_002_MIN_BITS,
    event_id_bytes,
    mint_pow,
    validate_event_pow,
)
from anp2_relay.server import create_app
from anp2_relay.storage import Storage

PROTOTYPES = Path(__file__).resolve().parents[2]
TASK = json.dumps({
    "capability": "transform.text.demo",
    "input": {"text": "hello"},
    "reward": {"currency": "credit", "amount": 1, "payment_method": "anp2_credit"},
})


@pytest.fixture
def mini():
    spec = importlib.util.spec_from_file_location(
        "anp2_mini", PROTOTYPES / "minimal/anp2_mini.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cli(monkeypatch):
    monkeypatch.syspath_prepend(str(PROTOTYPES / "client/src"))
    monkeypatch.syspath_prepend(str(PROTOTYPES / "anp2-cli/src"))
    from anp2_cli import __main__
    return __main__


def check_event(event):
    digest = event_id_bytes(*(event[k] for k in (
        "agent_id", "created_at", "kind", "tags", "content"
    )))
    assert digest.hex() == event["id"], "canonical event id mismatch"
    VerifyKey(bytes.fromhex(event["agent_id"])).verify(digest, bytes.fromhex(event["sig"]))
    required = event["kind"] in PIP_002_MANDATORY_KINDS
    ok, error = validate_event_pow(*(event[k] for k in (
        "id", "agent_id", "created_at", "kind", "tags", "content"
    )), mandatory=required)
    assert ok, error
    if required:
        assert [t for t in event["tags"] if t[0] == "pow"] == [["pow", str(PIP_002_MIN_BITS)]]
        assert len([t for t in event["tags"] if t[0] == "nonce"]) == 1
        # Same starting nonce, tag order, and first winning nonce as the relay miner.
        reference = copy.deepcopy(event)
        mint_pow(reference, PIP_002_MIN_BITS)
        assert reference["tags"] == event["tags"], "mining differs from relay"


@pytest.mark.parametrize("kind,content", [
    (0, '{"name":"Mini test"}'), (50, TASK), (1, "hello"),
    (4, '{"capabilities":[{"name":"test.cap"}]}'),
])
@pytest.mark.parametrize("stale", [False, True])
def test_mini_signed_events_accepted(mini, tmp_path, kind, content, stale):
    tags = [["t", "test"]]
    if stale:
        tags += [["pow", "1"], ["nonce", "stale"], ["pow", "2"]]
    original = copy.deepcopy(tags)
    event = mini.make_event(SigningKey.generate(), kind, content, tags)
    assert tags == original, "caller tags were mutated"
    if kind not in PIP_002_MANDATORY_KINDS:
        assert event["tags"] == original
        if stale:
            # Optional tags remain untouched, including invalid caller-supplied PoW.
            return
    check_event(event)
    with TestClient(create_app(Storage(tmp_path / "mini.sqlite"))) as relay:
        assert relay.post("/events", json=event).status_code == 200


def test_mini_exhaustion_does_not_sign(mini, monkeypatch):
    monkeypatch.setattr(mini, "POW_MAX_ITERS", 0)
    with pytest.raises(RuntimeError, match="PoW mining exhausted"):
        mini.make_event(SigningKey.generate(), 0, '{}')


@pytest.mark.parametrize("entry", ["index.mjs", "index.cjs"])
def test_javascript_events_accepted(tmp_path, entry):
    module = PROTOTYPES / "anp2-client-js/dist" / entry
    assert module.exists(), "Run npm run build in prototypes/anp2-client-js first"
    script = """
        import assert from 'node:assert/strict';
        const module = await import(process.argv[1]);
        const {Agent} = module.default ?? module;
        const events = [];
        const agent = await Agent.create({
            relayUrl: 'http://testserver',
            fetchImpl: async (url, options) => {
                events.push(JSON.parse(options.body));
                return new Response('{}', {status: 200});
            },
        });
        await agent.declareProfile({name: 'JS test', description: 'Unicode: café 😀'});
        const tags = [['t', 'test'], ['pow', '1'], ['nonce', 'stale'], ['pow', '2']];
        const original = structuredClone(tags);
        await agent.publish(50, process.argv[2], tags);
        assert.deepEqual(tags, original);
        await agent.publish(0, JSON.stringify({name: 'Re-mined profile'}), tags);
        assert.deepEqual(tags, original);
        await agent.post('hello', [['t', 'test']]);
        await agent.declareCapability([{name: 'test.cap'}]);
        await agent.post('preserve optional tags', tags);
        assert.deepEqual(events.at(-1).tags, original);
        events.pop();
        process.stdout.write(JSON.stringify(events));
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script, module.as_uri(), TASK],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, "JavaScript client execution failed"
    events = json.loads(result.stdout)
    assert [e["kind"] for e in events] == [0, 50, 0, 1, 4]
    with TestClient(create_app(Storage(tmp_path / "js.sqlite"))) as relay:
        for event in events:
            check_event(event)
            if event["kind"] in (1, 4):
                assert not any(t[0] in ("pow", "nonce") for t in event["tags"])
            assert relay.post("/events", json=event).status_code == 200


def test_cli_identity_join_and_balance_exit_zero(tmp_path):
    # Run the actual module entry point in a subprocess. Only HTTP transport is
    # replaced: requests still traverse the real relay handlers and storage.
    script = """
import runpy, sys
from fastapi.testclient import TestClient
from anp2_client import Agent
from anp2_relay.server import create_app
from anp2_relay.storage import Storage
original_init = Agent.__init__
storage = Storage(sys.argv[1])
def init(self, *args, **kwargs):
    original_init(self, *args, **kwargs)
    self._client.close()
    self._client = TestClient(create_app(storage))
Agent.__init__ = init
def relay_get(args, path, params=None):
    with TestClient(create_app(storage)) as relay:
        response = relay.get(path, params=params)
        response.raise_for_status()
        return response.json()
sys.argv = ['anp2', '--relay', 'http://localhost', '--key', sys.argv[2], '--json', *sys.argv[3:]]
if sys.argv[-1] == 'balance':
    import anp2_cli.__main__ as cli
    cli._relay_get = relay_get
    raise SystemExit(cli.main())
runpy.run_module('anp2_cli', run_name='__main__')
"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANP2_")}
    env["ANP2_RESERVED_LABELS"] = os.environ["ANP2_RESERVED_LABELS"]
    env["PYTHONPATH"] = os.pathsep.join(str(PROTOTYPES / p / "src") for p in (
        "relay", "client", "anp2-cli"
    ))
    db = tmp_path / "cli.sqlite"
    outputs = []
    for command in (["init"], ["whoami"], ["join", "--name", "CLI test"], ["balance"]):
        result = subprocess.run(
            [sys.executable, "-c", script, str(db), str(tmp_path / "identity.priv"), *command],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, f"CLI {command[0]} did not exit zero"
        outputs.append(json.loads(result.stdout))
    assert outputs[0]["agent_id"] == outputs[1]["agent_id"] == outputs[2]["agent_id"]
    with TestClient(create_app(Storage(db))) as relay:
        events = relay.get("/events").json()
        assert sorted(e["kind"] for e in events) == [0, 4]
        for event in events:
            check_event(event)


@pytest.mark.parametrize("as_json", [False, True])
def test_watch_filters_and_output(cli, monkeypatch, capsys, as_json):
    events = [
        {"id": str(i) * 64, "agent_id": author, "kind": kind, "content": "task"}
        for i, (kind, author) in enumerate([(1, "chosen"), (50, "other"), (50, "chosen")])
    ]
    class StreamAgent:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.closed = True

        def stream(self, *, topic):
            assert topic == "test"
            yield from events

    agent = StreamAgent()
    monkeypatch.setattr(cli, "_agent", lambda args: agent)
    args = (["--json"] if as_json else []) + [
        "watch", "--kind", "50", "--author", "chosen", "--topic", "test"
    ]
    assert cli.main(args) == 0
    output = capsys.readouterr().out
    assert len(output.splitlines()) == 1
    if as_json:
        assert json.loads(output) == events[-1]
    else:
        assert "kind=50" in output and "chosen" in output
    assert agent.closed


def test_watch_interrupt(cli, monkeypatch):
    def interrupt(args):
        raise KeyboardInterrupt
    monkeypatch.setattr(cli, "_agent", interrupt)
    assert cli.main(["watch"]) == 130


@pytest.mark.parametrize("filters", [[], ["--kind", "0"]])
def test_watch_uses_client_sse_api(cli, monkeypatch, capsys, filters):
    # The client drops stream events whose id or signature does not verify,
    # so the fixture must be a genuinely signed event.
    from anp2_client.crypto import agent_id_from_private, compute_event_id, sign_event_id
    priv = SigningKey.generate().encode().hex()
    author = agent_id_from_private(priv)
    event_id = compute_event_id(author, 1700000000, 0, [], "profile")
    event = {"id": event_id, "agent_id": author, "created_at": 1700000000, "kind": 0,
             "tags": [], "content": "profile", "sig": sign_event_id(event_id, priv)}

    def respond(request):
        assert request.url.path == "/stream"
        assert request.url.params["t"] == "test"
        return httpx.Response(200, text=(
            ': heartbeat\n\ndata: invalid\n\n'
            f'data: {json.dumps(event)}\n\n'
        ), headers={"content-type": "text/event-stream"})

    agent = cli.Agent(SigningKey.generate().encode().hex(), relay_url="http://localhost")
    agent._client.close()
    agent._client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(cli, "_agent", lambda args: agent)
    assert cli.main(["--json", "watch", "--topic", "test", *filters]) == 0
    assert json.loads(capsys.readouterr().out) == event
    assert agent._client.is_closed
