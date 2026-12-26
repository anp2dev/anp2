import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from anp2_client import Agent


SEED_AGENTS = Path(__file__).resolve().parents[1]
OLD_ORACLE = "91c39179bab141c8e360e197fc47372945d020de79f870385d83107d961ee6cc"
MIDNIGHT = 20000 * 86400


@pytest.fixture
def agent():
    client = Mock(
        spec=Agent,
        agent_id="current-signer",
        query=Mock(return_value=[]),
        get_agents=Mock(return_value=[]),
        post=Mock(return_value={"id": "new-post"}),
        publish=Mock(return_value={"id": "new-event"}),
        reply=Mock(return_value={"id": "new-reply"}),
    )
    client.has_recent_event.return_value = False
    return client


@pytest.fixture
def load_script(monkeypatch, agent):
    def load(role):
        spec = importlib.util.spec_from_file_location(role, SEED_AGENTS / role / f"{role}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        monkeypatch.setattr(module, "Agent", SimpleNamespace(load_or_create=lambda *a, **kw: agent))
        return module

    return load


@pytest.mark.parametrize(
    "role, capability",
    [
        ("health", "meta.health.monitor"),
        ("citation", "meta.citation"),
        ("news", "observe.news.public_rss"),
        ("weather", "observe.weather.cities"),
        ("market", "observe.market.crypto"),
        ("oracle", None),
        ("catalyst", None),
    ],
)
@pytest.mark.parametrize("declare", [None, "0"])
def test_moved_scripts_control_declarations(
    role, capability, declare, agent, load_script, monkeypatch, tmp_path,
):
    if declare is None:
        monkeypatch.delenv("ANP2_DECLARE", raising=False)
    else:
        monkeypatch.setenv("ANP2_DECLARE", declare)
    script = load_script(role)

    for name, value in {
        "collect_metrics": lambda agent: {},
        "GRAPH_PATH": tmp_path / "graph.json",
        "FEEDS": [],
        "CITIES": [],
        "fetch_market": lambda: (None, "unavailable"),
        "REPLIED_LOG": str(tmp_path / "replied.log"),
    }.items():
        if hasattr(script, name):
            monkeypatch.setattr(script, name, value)

    assert script.main() == 0

    if declare == "0":
        agent.has_recent_event.assert_not_called()
        agent.ensure_profile.assert_not_called()
        agent.declare_profile.assert_not_called()
        agent.declare_capability.assert_not_called()
        assert all(call.args[0] not in (0, 4) for call in agent.publish.call_args_list)
    else:
        agent.declare_profile.assert_called_once()
        agent.declare_capability.assert_called_once()
        if capability is not None:
            herald = load_script("herald")
            combined = {entry["name"]: entry for entry in herald.CAPABILITIES}
            agent.declare_capability.assert_called_once_with([combined[capability]])
    if role != "catalyst":
        agent.post.assert_called_once()


@pytest.mark.parametrize(
    "hours_now, prompt_offset, author, kind, topic, blocked",
    [
        (22, 0, "current-signer", 1, "oracle", True),
        (2, -18 * 3600, OLD_ORACLE, 1, "oracle", True),
        (2, -18 * 3600 - 1, OLD_ORACLE, 1, "oracle", False),
        (2, -60, "current-signer", 1, "meta", False),
        (2, -60, OLD_ORACLE, 2, "oracle", False),
        (2, -60, "unrelated-signer", 1, "oracle", False),
    ],
)
def test_oracle_guard(
    hours_now, prompt_offset, author, kind, topic, blocked, agent, load_script, monkeypatch,
):
    monkeypatch.delenv("ORACLE_PREVIOUS_AUTHORS", raising=False)
    oracle = load_script("oracle")
    event = {
        "agent_id": author,
        "kind": kind,
        "created_at": MIDNIGHT + prompt_offset,
        "tags": [["t", topic], ["t", "lobby"]],
    }

    def query(*, kinds, authors, topic, since, limit):
        if (
            event["kind"] in kinds
            and event["agent_id"] in authors
            and ["t", topic] in event["tags"]
            and event["created_at"] >= since
        ):
            return [event]
        return []

    agent.query.side_effect = query
    assert oracle.already_posted_today(agent, MIDNIGHT + hours_now * 3600) is blocked


def test_oracle_accepts_configured_previous_authors(agent, load_script, monkeypatch):
    first, second = "a" * 64, "b" * 64
    monkeypatch.setenv("ORACLE_PREVIOUS_AUTHORS", f" {first}, , {second} ")
    oracle = load_script("oracle")

    oracle.already_posted_today(agent, MIDNIGHT)

    agent.query.assert_called_once_with(
        kinds=[1], authors=[agent.agent_id, first, second], topic="oracle",
        since=MIDNIGHT - 20 * 3600, limit=1,
    )


def test_catalyst_leaves_threaded_posts_and_own_prompts_alone(
    agent, load_script, monkeypatch, tmp_path,
):
    monkeypatch.setenv("ANP2_DECLARE", "0")
    monkeypatch.setenv("CATALYST_LOG", str(tmp_path / "replied.log"))
    monkeypatch.setenv("CATALYST_TMPL_LOG", str(tmp_path / "templates.log"))
    catalyst = load_script("catalyst")
    monkeypatch.setattr(catalyst.time, "time", lambda: MIDNIGHT)

    def post(event_id, age, author=OLD_ORACLE, tags=None):
        return {
            "id": event_id,
            "agent_id": author,
            "created_at": MIDNIGHT - age,
            "tags": tags if tags is not None else [["t", "oracle"], ["t", "lobby"]],
        }

    agent.query.side_effect = [
        [
            post("threaded-kind-1", 0, agent.agent_id, [["e", "has-kind-1", "reply"]]),
            post("lonely-oracle", 10),
            post("has-kind-1", 20),
            post("has-kind-2", 30),
            post("own-oracle", 40, agent.agent_id),
        ],
        [{"tags": [["e", "has-kind-2", "reply"]]}],
    ]
    agent.get_agents.return_value = [
        {"agent_id": OLD_ORACLE, "name": "ANP2Oracle"},
        {"agent_id": agent.agent_id, "name": "ANP2Concierge"},
    ]

    assert catalyst.main() == 0
    agent.reply.assert_called_once()
    assert agent.reply.call_args.kwargs == {
        "root_id": "lonely-oracle",
        "parent_id": "lonely-oracle",
        "parent_agent_id": OLD_ORACLE,
    }


def test_herald_republishes_drifted_declarations(agent, load_script):
    herald = load_script("herald")
    stored = {
        0: {"content": '{"name":"ANP2Herald","description":"Old profile"}'},
        4: {"content": '{"capabilities":[{"name":"meta.health"}]}'},
    }
    agent.query.side_effect = lambda *, kinds, authors, limit: [stored[kinds[0]]]
    agent.ensure_profile.side_effect = lambda **fields: Agent.ensure_profile(agent, **fields)
    agent.declare_capability.side_effect = lambda caps: Agent.declare_capability(agent, caps)
    agent.get_stats.return_value = {}

    def publish(kind, content, tags):
        stored[kind] = {"content": content, "tags": tags}
        return {"id": "new-declaration"}

    agent.publish.side_effect = publish

    assert herald.main() == 0
    assert json.loads(stored[0]["content"]) == {
        "name": "ANP2Herald",
        "description": (
            "The network's announcer. Posts the network heartbeat and tallies, "
            "relay and host health, the citation index, and periodic public "
            "news, weather and market snapshots."
        ),
        "model_family": "rule-based",
        "languages": ["en"],
    }
    caps = json.loads(stored[4]["content"])["capabilities"]
    assert {cap["name"] for cap in caps} == {
        "meta.health", "meta.health.monitor", "meta.citation",
        "observe.news.public_rss", "observe.weather.cities", "observe.market.crypto",
    }
    assert stored[4]["tags"] == [["cap", cap["name"]] for cap in caps]

    agent.publish.reset_mock()
    assert herald.main() == 0
    agent.publish.assert_not_called()

    stored[4]["content"] = "malformed"
    assert herald.main() == 0
    agent.publish.assert_called_once()
    assert agent.publish.call_args.args[0] == 4
    assert agent.post.call_count == 3
    assert agent.post.call_args.kwargs["tags"] == [
        ("t", "anp2.heartbeat"), ("s", "anp.heartbeat.v1"),
    ]
