import json
import os
from pathlib import Path
import re

import pytest

from anp2_relay.events import Event
from anp2_relay.name_policy import NameInvalid, NameUnavailable, load_policy
from anp2_relay.storage import Storage


SPECIMENS = json.loads(
    (Path(__file__).parent / "fixtures" / "shipped_default_names.json").read_text(encoding="utf-8")
)
OWNER_KEY = "0123456789abcdef" * 4
OTHER_KEY = "fedcba9876543210" * 4


@pytest.fixture(autouse=True)
def name_policy_fixture(monkeypatch):
    # Override the autouse conftest fixture for this module so it cannot select the synthetic policy.
    configured = os.environ.get("ANP2_RESERVED_LABELS")
    # The real list is private; without it the corpus cannot be judged, which is not a pass.
    policy = Path(configured) if configured else None
    if policy is None or not policy.is_file():
        pytest.skip("corpus_incomplete: reserved list not available")
    monkeypatch.setenv("ANP2_RESERVED_LABELS", str(policy))
    try:
        load_policy()
    except (OSError, ValueError, re.error):
        pytest.fail("Could not load the private reserved-label policy", pytrace=False)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.delenv("ANP2_SITE_OWNERS", raising=False)
    return Storage(tmp_path / "events.sqlite")


def profile_event(agent_id, name):
    # Storage receives the signer ID after signature and proof-of-work verification.
    return Event(
        id=agent_id, agent_id=agent_id, created_at=1, kind=0, tags=[], sig="0" * 128,
        content=json.dumps({"name": name}),
    )


@pytest.mark.parametrize(
    "specimen", SPECIMENS,
    ids=[f"{item['generator']}@{item['release']} ({item['template']})" for item in SPECIMENS],
)
def test_shipped_default_name_is_accepted(storage, specimen):
    event = profile_event(specimen["example_key"], specimen["example_name"])
    source = f"{specimen['generator']} ({specimen['release']})"
    try:
        accepted = storage.insert(event, event.created_at)
    except (NameInvalid, NameUnavailable):
        accepted = False
    if specimen.get("state") == "refused_known":
        # Kept in the corpus so the refusal stays visible; flips loudly once it is accepted.
        assert not accepted, f"{source}: now accepted, update its state in the fixture"
        pytest.xfail(f"{source}: known refusal, decision open")
    assert accepted, f"{source}: shipped default profile name refused"


@pytest.mark.parametrize("name", ["anp2-agent-deadbeef", "ANP2 Concierge", "anp2"])
def test_impersonator_name_is_refused(storage, name):
    event = profile_event(OWNER_KEY, name)
    with pytest.raises(NameUnavailable):
        storage.insert(event, event.created_at)


def test_other_signers_default_name_is_refused(storage):
    name = f"anp2-agent-{OWNER_KEY[:8]}"
    owner = profile_event(OWNER_KEY, name)
    assert storage.insert(owner, owner.created_at)

    impersonator = profile_event(OTHER_KEY, name)
    with pytest.raises(NameUnavailable):
        storage.insert(impersonator, impersonator.created_at)
