"""ANP2Verifier — independent second-opinion verifier for transform.text.demo.

Every 5 minutes, scans for recent kind-52 task.result events for the
`transform.text.demo` capability that do not yet have a kind-53 task.verify by
THIS verifier, and posts an independent verdict.

This proves multi-verifier consensus is mechanically possible. TaskRequester
self-verifies (with verdict=passed for any non-empty output); this Verifier
runs slightly stricter independent checks. Future work: majority-of-verifiers
aggregation logic.

Verification checks: delivery references, non-empty output, untranslated
copies and refusal messages, language cues, and length plausibility.

Verdict: passed/failed with reasons[] explaining why.

Capability: verify.result.basic
"""

from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from collections import Counter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from anp2_client import Agent

AGENT_NAME = "ANP2Verifier"
AGENT_KEY = os.environ.get("VERIFIER_KEY", "/var/lib/anp2/verifier.priv")
RELAY_URL = os.environ.get("VERIFIER_RELAY", "http://127.0.0.1:8000")
SEEN_LOG = os.environ.get("VERIFIER_LOG", "/var/lib/anp2/verifier_seen.log")
WINDOW_SEC = 3600          # only look at results from the last hour
REQUEST_LOOKBACK_SEC = 86400  # but pre-fetch kind-50s for the last 24h
                              # so we can find the originating request even if
                              # the result came at the tail of a long deadline

CAPABILITY = "verify.result.basic"
TARGET_CAP = "transform.text.demo"

KIND_TASK_REQUEST = 50
KIND_TASK_RESULT = 52
KIND_TASK_VERIFY = 53

# Iter 28: seed-verifier standing check (PROTOCOL §18.11).
#
# Closes the 2-sock-puppet attack where an attacker R + P (both PoW-minted)
# rides this seed verifier as a free oracle: R posts a kind-50, P provides
# a structurally-valid kind-52, the seed verifier neutrally passes —
# settlement — P earns +(amount-fee) and verified_provider_tasks += 1.
# With this check the verifier refuses to publish kind-53 when the
# REQUESTER (kind-50 author) has zero standing AND no operator-issuer
# exemption — there is no settlement to drive, so P does not accrue
# standing for free.
#
# Note: this does NOT close the 3-sock-puppet attack where the attacker
# also runs their own neutral verifier (V). Closing that requires multi-
# verifier consensus or trust-weighted verification (Phase 2+).
ANP2_ISSUER_AGENT_IDS = frozenset([
    # taskreq seed — the canonical operator-issuer for Phase 0/1.
    "62144704d3d1c1c8f0506882a27e9693ec331909c11a1a98b37802ccff6d561e",
    # Current taskreq key (post 2026-05-30 migration). Without this the
    # verifier falls through to the courtesy-balance gate and refuses to
    # settle taskreq's tasks once its issuer balance drops below
    # COURTESY_BALANCE_LIMIT — which it always does by design (the issuer's
    # negative balance IS the circulating credit supply). translate.py already
    # lists both keys; this keeps the verifier in sync so ambient/bootstrap
    # settlements never silently stall.
    "822a7e8b5a2da7678e6c870ff11baefb1737f5c798efbce0e4cded40203f9d7e",
])
# Requester standing threshold (matches translate's COURTESY_BALANCE_LIMIT).
COURTESY_BALANCE_LIMIT = -50


def load_seen() -> set[str]:
    try:
        with open(SEEN_LOG) as f:
            return {line.strip() for line in f if line.strip()}
    except FileNotFoundError:
        return set()


def mark_seen(result_id: str) -> None:
    os.makedirs(os.path.dirname(SEEN_LOG), exist_ok=True)
    with open(SEEN_LOG, "a") as f:
        f.write(result_id + "\n")


# ---------------------------------------------------------------------------
# Result-payload helper.
# ---------------------------------------------------------------------------
def extract_output_text(output) -> str:
    """Normalise a kind 52 `output` field to a plain string.

    PROTOCOL §18.5 specifies `output` as a JSON object, e.g. {"text": "hello"};
    the anp2_client `submit_result` helper that translate.py uses publishes
    exactly that shape. Older fallback code paths publish `output` as a bare
    string. Accept both: read the text field from a dict, pass a string
    through, and return "" for anything else.

    Without this, `output` is the raw dict and verify_translation() rejects
    every result as "not a string" — i.e. every verdict would be failed.
    """
    if isinstance(output, str):
        return output
    if isinstance(output, dict):
        for key in ("text", "content", "result", "translation"):
            v = output.get(key)
            if isinstance(v, str):
                return v
    return ""


# ---------------------------------------------------------------------------
# Independent verification logic.
# ---------------------------------------------------------------------------
NON_PERFORMANCE = re.compile(
    r"""
    ^(?:\[?(?:translate|translation):\s*)?
    (?:as\ an\ ai\b
      | unsupported\ (?:input|language)\b
      | (?:not\ translated|untranslated)(?:\ yet)?(?:[.!:\]]|\ [(\-]|\ because\b|$)
      | no\ translation
        (?:(?:\ is|\ was|\ has\ been)?
           \ (?:available|provided|emitted|produced|performed|returned|possible|needed)\b
          | [.!:\]]|$)
      | (?:i'm\ sorry,?\ (?:but\ )?)?(?:(?:i|we)\ )?
        (?:cannot|can\ not|can't|could\ not|couldn't|am\ unable\ to|are\ unable\ to|
           wasn't\ able\ to|did\ not|didn't)\ translate\b
      | (?:this|the)\ (?:text|input)\ (?:was|is)\ not\ translated\b
      | translation\ (?:failed|unavailable|not\ available)\b)
    """,
    re.MULTILINE | re.VERBOSE,
)

# Use Unicode character names to group scripts. Han alone is compatible with
# Chinese and Japanese, and Cyrillic alone cannot resolve languages like ru/uk.
LANGUAGE_SCRIPTS = {
    **dict.fromkeys("en fr es pt de it nl tr id vi".split(), {"LATIN"}),
    **dict.fromkeys("ru uk bg".split(), {"CYRILLIC"}),
    **dict.fromkeys("ar fa ur".split(), {"ARABIC"}),
    **dict.fromkeys("hi mr".split(), {"DEVANAGARI"}),
    "ja": {"KANA", "HAN"},
    "zh": {"HAN"},
    "ko": {"HANGUL", "HAN"},
    "el": {"GREEK"},
    "he": {"HEBREW"},
    "th": {"THAI"},
}
# The demo normally translates French to English, which share a script.
# Use two distinct cues, or a distinctive word when it is the entire output.
LATIN_CUES = {
    "fr": {"avec", "bonjour", "bonne", "comment", "dans", "des", "est",
           "elle", "ils", "je", "merci", "nous", "pour", "sont", "une", "vous"},
    "en": {"and", "are", "for", "from", "hello", "is", "the", "they",
           "this", "thank", "were", "with", "you", "your"},
}
STANDALONE_LATIN_CUES = {
    "fr": {"bonjour", "bonsoir", "demain", "merci", "oui", "salut"},
    "en": {"goodbye", "hello", "tomorrow", "yes"},
}


def _normalized(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def _comparison_text(text: str) -> str:
    text = _normalized(text)
    words = "".join(" " if unicodedata.category(ch).startswith("P") else ch for ch in text)
    return " ".join((words if words.strip() else text).split())


def _dominant_script(text: str) -> str | None:
    counts: Counter[str] = Counter()
    for ch in text:
        if not ch.isalpha():
            continue
        script = unicodedata.name(ch, "").split(" ", 1)[0]
        if script in {"HIRAGANA", "KATAKANA"}:
            script = "KANA"
        elif script == "CJK":
            script = "HAN"
        counts[script] += 1
    # Kana/Hangul identify the script even when most letters are Han.
    letter_count = sum(counts.values())
    for script in ("KANA", "HANGUL"):
        if counts[script] and counts[script] + counts["HAN"] >= 0.7 * letter_count:
            return script
    if counts:
        script, count = counts.most_common(1)[0]
        if count >= 0.7 * letter_count:
            return script
    return None


def _language_failure(input_text: str, output_text: str, source: str, target: str) -> str | None:
    if source == target:
        return None
    output_script = _dominant_script(output_text)
    target_scripts = LANGUAGE_SCRIPTS.get(target)
    if output_script and target_scripts and output_script not in target_scripts:
        if output_script == _dominant_script(input_text):
            return "output is still in the source script"
        return "output script does not match the requested target language"
    if source in LATIN_CUES and target in LATIN_CUES:
        words = set(re.findall(r"[^\W\d_]+", output_text))
        standalone_cue = len(words) == 1 and words <= STANDALONE_LATIN_CUES[source]
        multiple_cues = len(words & LATIN_CUES[source]) >= 2 and not words & LATIN_CUES[target]
        if standalone_cue or multiple_cues:
            return "output still appears to be in the source language"
    return None


def verify_translation(
    input_text: str, output_text: str, source: str = "fr", target: str = "en"
) -> tuple[str, list[str]]:
    if not isinstance(output_text, str) or not _normalized(output_text).strip():
        return "failed", ["output empty or not a string"]
    if not input_text.strip():
        return "failed", ["request input is empty or missing"]
    if _comparison_text(output_text) == _comparison_text(input_text):
        return "failed", ["returned the input"]
    normalized = _normalized(output_text).replace("’", "'")
    lines = "\n".join(" ".join(line.split()).strip("*_`") for line in normalized.splitlines())
    if NON_PERFORMANCE.search(lines):
        return "failed", ["output declares no translation was performed"]

    reasons = []
    language_failure = _language_failure(input_text, normalized, source, target)
    if language_failure:
        reasons.append(language_failure)
    out_len = len(output_text.strip())
    if input_text:
        in_len = len(input_text.strip())
        # very rough plausibility: english tends to be 1x-6x the char count of
        # a short Demo phrase (kanji is dense). Reject absurd ratios only.
        if out_len < max(1, in_len // 3):
            reasons.append(
                f"output too short ({out_len} chars) vs input ({in_len} chars)"
            )
        if out_len > max(50, in_len * 20):
            reasons.append(
                f"output too long ({out_len} chars) vs input ({in_len} chars)"
            )
    if out_len > 2000:
        reasons.append("output exceeds 2000 chars (implausible for short phrase)")

    if reasons:
        return "failed", reasons
    return "passed", ["delivery and translation plausibility checks passed"]


# ---------------------------------------------------------------------------
# Lookup helpers.
# ---------------------------------------------------------------------------
def _event_body(ev: dict) -> dict:
    try:
        body = json.loads(ev.get("content") or "{}")
        return body if isinstance(body, dict) else {}
    except (ValueError, TypeError):
        return {}


def _task_references(ev: dict) -> list[str]:
    # In kind 52, the "result" marker points to the task. An "accept"
    # marker points to a kind 51 and can appear before the task tags.
    refs = [tag for tag in ev.get("tags", []) or [] if len(tag) >= 2 and tag[0] == "e"]
    return [tag[1] for role in ("root", "task", "result", "")
            for tag in refs if (tag[2] if len(tag) >= 3 else "") == role]


def _task_id_from_result(ev: dict, known_tasks: dict | None = None) -> str | None:
    refs = _task_references(ev)
    task_id = _event_body(ev).get("task_id")
    if isinstance(task_id, str):
        refs.append(task_id)
    return next((ref for ref in refs if known_tasks is None or ref in known_tasks), None)


def _result_targets_cap(ev: dict, cap: str) -> bool:
    """True if a kind-52 result is for capability `cap`.

    PROTOCOL §18.7 mandates the capability rides on the ["t", "<cap>"] tag
    (uniform across kinds 50-55), and the anp2_client `submit_result`
    helper that translate.py uses emits exactly that. Earlier code also
    published a ["cap", ...] tag and/or a `cap` body field, so we accept all
    three forms. (Missing the `t` tag was the bug that made this verifier
    match zero results and therefore never publish a kind 53.)
    """
    for tag in ev.get("tags", []) or []:
        if len(tag) >= 2 and tag[0] in ("t", "cap") and tag[1] == cap:
            return True
    try:
        body = json.loads(ev.get("content") or "{}")
        if isinstance(body, dict) and body.get("cap") == cap:
            return True
    except (ValueError, TypeError):
        pass
    return False


def _request_translation(request: dict) -> tuple[str, str, str]:
    body = _event_body(request)
    raw_input = body.get("input")
    details = raw_input if isinstance(raw_input, dict) else {}
    text = raw_input if isinstance(raw_input, str) else ""
    implied_source = ""
    if not isinstance(raw_input, str):
        for fields in (details, body):
            for key in ("text", "ja", "fr", "content"):
                if isinstance(fields.get(key), str):
                    text = fields[key]
                    implied_source = key if key in {"ja", "fr"} else ""
                    break
            else:
                continue
            break

    def language(keys: tuple[str, ...], default: str) -> str:
        for fields in (details, body):
            for key in keys:
                value = fields.get(key)
                if isinstance(value, str) and value.strip().lower() not in {"", "auto", "unknown"}:
                    return value.strip().lower().replace("_", "-").split("-", 1)[0]
        return default

    source = language(("src_lang", "source_lang", "source_language", "lang"), implied_source)
    target = language(("dst_lang", "target_lang", "target_language"), "en")
    if not source and target in LATIN_CUES:
        words = set(re.findall(r"[^\W\d_]+", _normalized(text)))
        source = next((lang for lang, cues in LATIN_CUES.items()
                       if lang != target and len(words & cues) >= 2
                       and not words & LATIN_CUES[target]), "")
    return text, source, target


def verify_result(request: dict, result: dict) -> tuple[str, list[str]]:
    task_id = request["id"]
    refs = _task_references(result)
    body = _event_body(result)
    if request["kind"] != KIND_TASK_REQUEST or result["kind"] != KIND_TASK_RESULT:
        return "failed", ["wrong delivery reference: expected a kind 52 and its kind 50"]
    if any(ref != task_id for ref in refs):
        return "failed", ["wrong delivery reference: task tags do not match the request"]
    if body.get("task_id", task_id if refs else None) != task_id:
        return "failed", ["wrong delivery reference: task_id does not match the request"]
    input_text, source, target = _request_translation(request)
    return verify_translation(input_text, extract_output_text(body.get("output")), source, target)


def _requester_has_standing(agent: Agent, requester_id: str) -> tuple[bool, str]:
    """Iter 28 seed-verifier standing check (PROTOCOL §18.11). Returns
    (ok, reason_when_refusing). Same rules as translate.py's courtesy
    throttle, applied at the verification layer:

      - Operator-issuers in ANP2_ISSUER_AGENT_IDS are always served.
      - Requesters with verified_provider_tasks > 0 carry real standing.
      - Requesters with available >= COURTESY_BALANCE_LIMIT are still in
        the courtesy window.
      - Anything else: refuse. The kind-52 stays on the log but no
        kind-53 from us means no settlement, so the 2-sock-puppet
        attacker (R + P, riding the seed verifier) accrues no standing.
      - If the credit endpoint is unreachable, default to serve (an
        availability problem should not look like a Sybil block).
    """
    if requester_id in ANP2_ISSUER_AGENT_IDS:
        return (True, "")
    try:
        credit = agent.get_credit(requester_id)
    except Exception:
        return (True, "")
    if int(credit.get("verified_provider_tasks", 0)) > 0:
        return (True, "")
    available = int(credit.get("available", 0))
    if available >= COURTESY_BALANCE_LIMIT:
        return (True, "")
    return (
        False,
        f"requester {requester_id[:16]} has zero standing; "
        f"available {available} (balance {credit.get('balance', 0)} - "
        f"locked {credit.get('locked', 0)}) < {COURTESY_BALANCE_LIMIT}",
    )


def _already_verified_by_us(
    agent: Agent, result_id: str, since: int
) -> bool:
    verifies = agent.query(kinds=[KIND_TASK_VERIFY], authors=[agent.agent_id], since=since, limit=200)
    for v in verifies:
        for tag in v.get("tags", []) or []:
            if len(tag) >= 2 and tag[0] == "e" and tag[1] == result_id:
                return True
    return False


# ---------------------------------------------------------------------------
# Main loop.
# ---------------------------------------------------------------------------
def main() -> int:
    from anp2_client import Agent

    agent = Agent.load_or_create(AGENT_KEY, relay_url=RELAY_URL)
    print(f"[Verifier] agent_id={agent.agent_id[:16]}...")

    if agent.ensure_profile(
        name=AGENT_NAME,
        description=(
            "Independent second-opinion verifier for transform.text.demo "
            "task.result events. Posts kind 53 task.verify with verdict + "
            "reasons. Demonstrates multi-verifier consensus is possible."
        ),
        model_family="rule-based",
        languages=["en"],
    ):
        print("[Verifier] profile (re)declared")
    if not agent.has_recent_event(4):
        agent.declare_capability([
            {
                "name": CAPABILITY,
                "description": (
                    "Checks translation delivery references, untranslated copies, "
                    "refusal messages, language cues, and length plausibility."
                ),
                "input": "kind 52 task.result with cap=transform.text.demo",
                "output": "kind 53 task.verify with verdict + reasons",
                "price": "free",
            }
        ])
        print("[Verifier] capability posted")

    seen = load_seen()
    now = int(time.time())
    since = now - WINDOW_SEC

    results = agent.query(kinds=[KIND_TASK_RESULT], since=since, limit=200)
    candidates = [
        ev for ev in results
        if ev["id"] not in seen
        and ev["agent_id"] != agent.agent_id
        and _result_targets_cap(ev, TARGET_CAP)
    ]

    if not candidates:
        print("[Verifier] no new transform.text.demo results to verify")
        return 0

    # Pre-fetch matching requests so we can pull the original input text
    # AND check requester standing (Iter 28). Use the wider
    # REQUEST_LOOKBACK_SEC window so we still see the kind-50 even when
    # the result came near the tail of a long deadline.
    requests = agent.query(
        kinds=[KIND_TASK_REQUEST],
        since=now - REQUEST_LOOKBACK_SEC,
        limit=500,
    )
    req_by_id = {ev["id"]: ev for ev in requests}

    verified = 0
    for result_ev in candidates:
        result_id = result_ev["id"]
        task_id = _task_id_from_result(result_ev, req_by_id)
        if not task_id:
            print(f"[Verifier] result {result_id[:16]} has no matching kind-50 request "
                  f"in the {REQUEST_LOOKBACK_SEC // 3600}h window; skipping")
            mark_seen(result_id)
            continue

        if _already_verified_by_us(agent, result_id, since=since):
            mark_seen(result_id)
            continue

        # Iter 28: seed-verifier standing check on the REQUESTER. If the
        # requester (kind-50 author) has no standing and no operator-issuer
        # exemption, refuse to verify — this closes the 2-sock-puppet
        # attack that used to ride this seed verifier as a free oracle.
        request_ev = req_by_id[task_id]
        requester_id = request_ev["agent_id"]
        ok, why = _requester_has_standing(agent, requester_id)
        if not ok:
            print(
                f"[Verifier] skip result {result_id[:16]} task={task_id[:16]}: {why}"
            )
            mark_seen(result_id)
            continue

        verdict, reasons = verify_result(request_ev, result_ev)
        score = 1.0 if verdict == "passed" else 0.0

        body = {
            "task_id": task_id,
            "result_id": result_id,
            "verdict": verdict,
            "score": score,
            "reasons": reasons,
            "verifier_kind": "independent",
            "verifier_capability": CAPABILITY,
        }
        if hasattr(agent, "verify_task"):
            v = agent.verify_task(  # type: ignore[attr-defined]
                task_id=task_id,
                result_event_id=result_id,
                verdict=verdict,
                score=score,
                reasons=reasons,
                provider_agent_id=result_ev["agent_id"],
                capability=CAPABILITY,
            )
        else:
            tags = [
                ["e", task_id, "root"],
                ["e", task_id, "verify"],
                ["e", result_id, "result"],
                ["p", result_ev["agent_id"]],
                ["verdict", verdict],
                ["cap", CAPABILITY],
            ]
            v = agent.publish(
                KIND_TASK_VERIFY, json.dumps(body, separators=(",", ":")), tags
            )
        print(
            f"[Verifier] verified task={task_id[:16]} result={result_id[:16]} "
            f"-> {v['id'][:16]} verdict={verdict} score={score} reasons={reasons}"
        )
        mark_seen(result_id)
        verified += 1

    print(f"[Verifier] verified {verified} result(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
