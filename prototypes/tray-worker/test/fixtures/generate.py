"""Generate deterministic envelope vectors using the repository relay signer."""
import json
from pathlib import Path

from anp2_relay.crypto import agent_id_from_private, canonical_payload, compute_event_id, sign_event_id

SEED = bytes(range(32)).hex()
KEY = agent_id_from_private(SEED)
TIME = 1797465600

vectors = []
for tags, content in [
    ([["s", "anp2.tray.v0"]], '{"title":"café ☃ 🐈","mode":"public"}'),
    ([["s", "anp2.tray_fetch.v0"], ["e", "ab" * 32]], '{"file_index":0}'),
    ([["s", "anp2.tray_receipt.v0"], ["e", "cd" * 32], ["t", "quote\"\\\n"]],
     '{"file_index":2,"root":"' + "ef" * 32 + '","ok":true,"text":"\u2028\u2029"}'),
    ([["s", "anp2.tray_revoke.v0"], ["e", "12" * 32]], ""),
]:
    args = KEY, TIME, 5, tags, content
    event_id = compute_event_id(*args)
    vectors.append({
        "canonical_utf8": canonical_payload(*args).decode("utf-8"),
        "event": dict(id=event_id, agent_id=KEY, created_at=TIME, kind=5, tags=tags,
                      content=content, sig=sign_event_id(event_id, SEED)),
    })
Path(__file__).with_name("events.json").write_text(
    json.dumps(vectors, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
)
