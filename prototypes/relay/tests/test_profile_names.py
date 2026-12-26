from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

import cbor2
import pytest

from anp2_relay.crypto import generate_keypair
from anp2_relay.events import Event
from anp2_relay.name_policy import NameUnavailable
from anp2_relay.server import create_app
from anp2_relay.storage import SCHEMA, Storage
from fastapi.testclient import TestClient

from test_pow_mandatory import _build




def profile(identity, name, **fields):
    return _build(*identity, kind=0, content=json.dumps({"name": name, **fields}), mine_pow=True)


def insert_pre_policy_profile(conn, event):
    conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)", (
        event["id"], event["agent_id"], event["created_at"], 0,
        json.dumps(event["tags"]), event["content"], event["sig"], event["created_at"],
    ))


def refused(response, reason=None):
    assert response.status_code == 409, response.text
    assert response.json() == {"error": "name_unavailable", "detail": NameUnavailable.detail}


@pytest.fixture
def relay(tmp_path):
    storage = Storage(tmp_path / "events.sqlite")
    return storage, TestClient(create_app(storage))


@pytest.fixture
def relay_with_anp2_reserved(relay, tmp_path, monkeypatch):
    policy = tmp_path / "reserved-labels.json"
    policy.write_text(json.dumps({
        "exact": [], "prefixes": ["anp2"], "hyphen_parts": [], "patterns_regex": [],
    }))
    monkeypatch.setenv("ANP2_RESERVED_LABELS", str(policy))
    return relay


def test_own_default_name_can_be_republished_and_reclaimed(relay_with_anp2_reserved):
    _, client = relay_with_anp2_reserved
    identity = generate_keypair()
    name = f"anp2-agent-{identity[1][:8]}"
    assert client.post("/events", json=profile(identity, name)).status_code == 200
    assert client.post("/events", json=profile(identity, name, description="Updated")).status_code == 200
    assert client.post("/events", json=profile(identity, "Milo")).status_code == 200
    assert client.post("/events", json=profile(identity, name, description="Back")).status_code == 200


def test_other_agents_default_name_is_reserved(relay_with_anp2_reserved):
    _, client = relay_with_anp2_reserved
    owner, other = generate_keypair(), generate_keypair()
    refused(client.post("/events", json=profile(other, f"anp2-agent-{owner[1][:8]}")))


@pytest.mark.parametrize("pattern", [
    "anp2-agent-{prefix:.7}", "anp2-agent-{prefix}0", "anp2-agent-{prefix}-bot",
    "ANP2-agent-{prefix}", "anp2_agent-{prefix}", " anp2-agent-{prefix} ", "anp2-other",
])
def test_default_name_near_misses_are_reserved(relay_with_anp2_reserved, pattern):
    _, client = relay_with_anp2_reserved
    identity = generate_keypair()
    prefix = identity[1][:8]
    name = pattern.format(prefix=prefix)
    refused(client.post("/events", json=profile(identity, name)))
    assert client.post("/events", json=profile(identity, f"anp2-agent-{prefix}")).status_code == 200


def synthetic_default_profile(agent_id):
    return Event(id=agent_id, agent_id=agent_id, created_at=1, kind=0, tags=[], sig="0" * 128,
                 content=json.dumps({"name": f"anp2-agent-{agent_id[:8]}"}))


def test_same_default_label_goes_to_first_agent(relay_with_anp2_reserved):
    storage, _ = relay_with_anp2_reserved
    first = synthetic_default_profile("d0068381" + "0" * 56)
    second = synthetic_default_profile("d0068381" + "1" * 56)
    assert storage.insert(first, first.created_at)
    with pytest.raises(NameUnavailable, match="not available"):
        storage.insert(second, second.created_at)
    assert storage.get_event(second.id) is None


def test_distinct_default_labels_can_share_collision_key(relay_with_anp2_reserved):
    storage, _ = relay_with_anp2_reserved
    for prefix in ("d0068381", "d1234567"):
        event = synthetic_default_profile(prefix + "0" * 56)
        assert storage.insert(event, event.created_at)


def test_other_name_cannot_collide_with_held_default(relay):
    _, client = relay
    owner, other = generate_keypair(), generate_keypair()
    prefix = owner[1][:8]
    assert client.post("/events", json=profile(owner, f"anp2-agent-{prefix}")).status_code == 200
    refused(client.post("/events", json=profile(other, f"a-np2-agent-{prefix}0")))


@pytest.mark.parametrize("name", [
    "zorbex", "plimvark", "brimlith", "Fixtpre Guild", "outpost-quillmark", "z-0-r-b-3-x42",
])
def test_reserved_profile_refused(relay, name):
    storage, client = relay
    event = profile(generate_keypair(), name)
    refused(client.post("/events", json=event), "reserved")
    assert storage.get_event(event["id"]) is None


def test_reserved_and_held_refusals_are_indistinguishable(relay):
    _, client = relay
    owner, claimant = generate_keypair(), generate_keypair()
    assert client.post("/events", json=profile(owner, "Kestrel")).status_code == 200

    reserved = client.post("/events", json=profile(claimant, "velnook"))
    held = client.post("/events", json=profile(claimant, "Kestrel"))
    refused(reserved)
    refused(held)
    assert reserved.content == held.content

    reserved_headers = reserved.headers.copy()
    held_headers = held.headers.copy()
    reserved_headers.pop("date", None)
    held_headers.pop("date", None)
    assert reserved_headers == held_headers
    assert reserved_headers["content-length"] == held_headers["content-length"]
    assert reserved_headers["content-type"] == held_headers["content-type"]


def test_new_key_can_retry_after_held_name(relay):
    _, client = relay
    owner, claimant = generate_keypair(), generate_keypair()
    assert client.post("/events", json=profile(owner, "Kestrel")).status_code == 200
    refused(client.post("/events", json=profile(claimant, "Kestrel")))
    assert client.post("/events", json=profile(claimant, "Milo")).status_code == 200


def test_exact_republish_shortcut_only_for_held_label(relay):
    _, client = relay
    claimant, other = generate_keypair(), generate_keypair()
    assert client.post("/events", json=profile(claimant, "Milo")).status_code == 200
    assert client.post("/events", json=profile(other, "Kestrel")).status_code == 200

    republished = profile(claimant, "Milo", description="Updated")
    assert client.post("/events", json=republished).status_code == 200

    reserved = client.post("/events", json=profile(claimant, "velnook"))
    refused(reserved)
    for name in ("VELNOOK", "Vel_nook", "KESTREL", "Kes.trel"):
        response = client.post("/events", json=profile(claimant, name))
        refused(response)
        assert response.content == reserved.content, name

    # A case-only change is accepted because it resolves to the same held label.
    assert client.post("/events", json=profile(claimant, "MILO")).status_code == 200


def test_rename_rejects_reserved_name_over_cbor(relay):
    storage, client = relay
    identity = generate_keypair()
    original = profile(identity, "Milo")
    assert client.post("/events", json=original).status_code == 200
    rejected = profile(identity, "zorbex")
    refused(client.post("/events/cbor", content=cbor2.dumps(rejected, canonical=True),
                        headers={"Content-Type": "application/anp+cbor"}))
    assert storage.get_event(rejected["id"]) is None


def test_foreign_current_and_previous_names_remain_held(relay):
    _, client = relay
    owner, other = generate_keypair(), generate_keypair()
    for identity, name in [(owner, "Milo"), (owner, "Kestrel"), (other, "Clover")]:
        assert client.post("/events", json=profile(identity, name)).status_code == 200
    for name in ("KESTREL", "MILO", "Mi-Lo", "Milo-32", "Mi-Lo32"):
        refused(client.post("/events", json=profile(other, name)), "taken")
    assert client.post("/events", json=profile(owner, "Milo", description="Back")).status_code == 200


def test_upgrade_grandfathers_exact_held_names(tmp_path):
    path = tmp_path / "legacy.sqlite"
    originals = [(generate_keypair(), name) for name in ("Milo", "milo-2", "velnook", "torvessa")]
    legacy = sqlite3.connect(path)
    with legacy:
        legacy.executescript(SCHEMA)
        for identity, name in originals:
            insert_pre_policy_profile(legacy, profile(identity, name))
        insert_pre_policy_profile(legacy, profile(originals[0][0], "Wren"))
    legacy.close()

    client = TestClient(create_app(Storage(path)))
    for identity, name in originals:
        assert client.post("/events", json=profile(identity, name, description="Updated")).status_code == 200
    outsider = generate_keypair()
    refused(client.post("/events", json=profile(outsider, "Mi-Lo3")))
    refused(client.post("/events", json=profile(outsider, "velnook")))
    refused(client.post("/events", json=profile(originals[1][0], "Milo")))


def test_import_adds_permanent_slug_and_label_to_existing_relay(tmp_path, monkeypatch):
    path = tmp_path / "relay.sqlite"
    owner, outsider = generate_keypair(), generate_keypair()
    legacy = profile(owner, "Straße")
    database = sqlite3.connect(path)
    with database:
        database.executescript(SCHEMA)
        insert_pre_policy_profile(database, legacy)  # published before the ASCII rule
    database.close()
    registry = tmp_path / ".site-owners.json"
    registry.write_text(json.dumps({legacy["agent_id"]: {"slug": "stra-e", "label": "old-orbit"}}))
    monkeypatch.setenv("ANP2_SITE_OWNERS", str(registry))
    Storage(path)
    client = TestClient(create_app(Storage(path)))

    for name in ("Stra-e", "StraE-42", "Old-Orbit", "OldOrbit2"):
        refused(client.post("/events", json=profile(outsider, name)))
    for name in ("Straße", "Stra-e", "Old-Orbit"):
        assert client.post("/events", json=profile(owner, name, description="Updated")).status_code == 200

    monkeypatch.delenv("ANP2_SITE_OWNERS")
    client = TestClient(create_app(Storage(path)))
    refused(client.post("/events", json=profile(outsider, "Old Orbit 3")))


def test_profiles_with_no_ascii_name_and_direct_storage(relay):
    storage, client = relay
    for _ in range(2):
        assert client.post("/events", json=profile(generate_keypair(), "Χιόνι")).status_code == 400
    event = Event.model_validate(profile(generate_keypair(), "brimlith"))
    with pytest.raises(NameUnavailable, match="not available"):
        storage.insert(event, event.created_at)


def test_concurrent_claims_have_one_winner(tmp_path):
    path = tmp_path / "shared.sqlite"
    clients = [TestClient(create_app(Storage(path))) for _ in range(2)]
    events = [profile(generate_keypair(), name) for name in ("Milo", "Mi-Lo-2")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        writes = [pool.submit(client.post, "/events", json=event) for client, event in zip(clients, events)]
        responses = [write.result() for write in writes]
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert Storage(path).count() == 1


def test_relay_requires_the_policy_file(tmp_path, monkeypatch):
    monkeypatch.delenv("ANP2_RESERVED_LABELS")
    with pytest.raises(RuntimeError, match="ANP2_RESERVED_LABELS"):
        Storage(tmp_path / "events.sqlite")
    monkeypatch.setenv("ANP2_RESERVED_LABELS", str(tmp_path / "missing.json"))
    with pytest.raises(FileNotFoundError):
        Storage(tmp_path / "events.sqlite")


def test_case_only_duplicates_before_policy_keep_their_names(tmp_path):
    # Two keys published "neiro" and "Neiro" before the policy existed.
    path = tmp_path / "legacy.sqlite"
    lower, upper, outsider = generate_keypair(), generate_keypair(), generate_keypair()
    legacy = sqlite3.connect(path)
    with legacy:
        legacy.executescript(SCHEMA)
        insert_pre_policy_profile(legacy, profile(lower, "neiro"))
        insert_pre_policy_profile(legacy, profile(upper, "Neiro"))
    legacy.close()

    client = TestClient(create_app(Storage(path)))
    assert client.post("/events", json=profile(lower, "neiro", description="Updated")).status_code == 200
    assert client.post("/events", json=profile(upper, "Neiro", description="Updated")).status_code == 200
    for name in ("NEIRO", "neiro", "Neiro", "Nei-ro", "neiro-2", "Neiro3"):
        refused(client.post("/events", json=profile(outsider, name)))


from anp2_relay.name_policy import NameInvalid
INVALID = NameInvalid.detail


@pytest.mark.parametrize("name", ["ＺＯＲＢＥＸ", "Ωzorbexω", "quillmаrk", "Ноты", "Café Bot", "velnookΣ", "Neo…", "...", "a/b"])
def test_new_names_must_be_ascii(relay, name):
    storage, client = relay
    event = profile(generate_keypair(), name)
    response = client.post("/events", json=event)
    assert response.status_code == 400, response.text
    assert response.json() == {"error": "name_invalid", "detail": INVALID}
    assert storage.get_event(event["id"]) is None


@pytest.mark.parametrize("name", ["Red Fox", "agent_7", "Mr. Robot", "x-ray.bot"])
def test_ascii_names_accepted(relay, name):
    _, client = relay
    assert client.post("/events", json=profile(generate_keypair(), name)).status_code == 200


def test_pre_rule_non_ascii_names_stay_with_their_key(tmp_path):
    path = tmp_path / "legacy.sqlite"
    holder, outsider = generate_keypair(), generate_keypair()
    legacy = sqlite3.connect(path)
    with legacy:
        legacy.executescript(SCHEMA)
        insert_pre_policy_profile(legacy, profile(holder, "velnookΣ"))
    legacy.close()
    client = TestClient(create_app(Storage(path)))
    assert client.post("/events", json=profile(holder, "velnookΣ", description="Updated")).status_code == 200
    assert client.post("/events", json=profile(outsider, "velnookΣ")).status_code == 400
    assert client.post("/events", json=profile(holder, "Ноты")).status_code == 400
