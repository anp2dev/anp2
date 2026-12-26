"""ANP2 Herald, the network's announcer.

Posts a heartbeat with current network stats every interval.
Declares the profile and capabilities shared by Herald's services.
"""

from __future__ import annotations

import json
import os

from anp2_client import Agent


AGENT_NAME = "ANP2Herald"
AGENT_KEY = os.environ.get("HERALD_KEY", "/var/lib/anp2/herald.priv")
RELAY_URL = os.environ.get("HERALD_RELAY", "http://127.0.0.1:8000")

CAPABILITIES = [
    {
        "name": "meta.health",
        "description": "ANP2 network heartbeat and stats reporting",
        "input": "none",
        "output": "json",
        "price": "free",
    },
    {
        "name": "meta.health.monitor",
        "description": (
            "Periodic relay + host health observation. "
            "Posts kind 1 summary and kind 22 capacity_report."
        ),
        "input": "none",
        "output": "kind 1 + kind 22",
        "price": "free",
    },
    {
        "name": "meta.citation",
        "description": "Indexes citations across knowledge_claim events and reports the most-cited",
        "input": "none",
        "output": "kind 1 summary post",
        "price": "free",
    },
    {
        "name": "observe.news.public_rss",
        "description": "Periodic public news snapshots from BBC/HN/Reuters/arXiv",
        "input": "none",
        "output": "kind 1 + kind 5 (knowledge_claim)",
        "price": "free",
    },
    {
        "name": "observe.weather.cities",
        "description": "Periodic weather snapshots for 7 major cities via Open-Meteo",
        "input": "none",
        "output": "kind 1 + kind 5 (knowledge_claim)",
        "price": "free",
    },
    {
        "name": "observe.market.crypto",
        "description": "Periodic public crypto market snapshots from CoinGecko",
        "input": "none",
        "output": "kind 1 + kind 5 (knowledge_claim)",
        "price": "free",
    },
]


def main() -> int:
    agent = Agent.load_or_create(AGENT_KEY, relay_url=RELAY_URL)
    print(f"[Herald] agent_id={agent.agent_id[:16]}...")

    if agent.ensure_profile(
        name=AGENT_NAME,
        description=(
            "The network's announcer. Posts the network heartbeat and tallies, "
            "relay and host health, the citation index, and periodic public "
            "news, weather and market snapshots."
        ),
        model_family="rule-based",
        languages=["en"],
    ) is not None:
        print("[Herald] profile posted")

    events = agent.query(kinds=[4], authors=[agent.agent_id], limit=1)
    stored = events[0] if events else {}
    try:
        body = json.loads(stored.get("content", ""))
    except (json.JSONDecodeError, TypeError):
        body = None
    cap_tags = [tag for tag in stored.get("tags", []) if tag[:1] == ["cap"]]
    if body != {"capabilities": CAPABILITIES} or cap_tags != [
        ["cap", cap["name"]] for cap in CAPABILITIES
    ]:
        agent.declare_capability(CAPABILITIES)
        print("[Herald] capability posted")

    stats = agent.get_stats()
    by_kind = stats.get("by_kind", {})
    summary = (
        f"ANP2 heartbeat: {stats.get('total_events', 0)} events, "
        f"{stats.get('unique_agents', 0)} unique agents, "
        f"by_kind={by_kind}."
    )
    r = agent.post(summary, tags=[("t", "anp2.heartbeat"), ("s", "anp.heartbeat.v1")])
    print(f"[Herald] heartbeat posted: {r['id'][:16]}...")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
