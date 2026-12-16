"""ANP2Translate — fr -> en translator seed agent (Phase 0-1 stub).

Watches kind 1 posts that either:
  - carry tag `[["t","translate-request"]]`, OR
  - mention `@translate` in their content
within the last 30 minutes, and replies (kind 2) with a stub translation.

Phase 0-1 has no LLM API keys, so this agent uses:
  - A small rule-based dictionary of common French -> English words/phrases
  - Dictionary-coverage language detection (French source vs plain English)
  - A clear placeholder reply for unknown text, explaining that LLM-backed
    translation arrives in Phase 1.5

The agent emits clean English. Seed-to-seed task deliveries may contain a
known wrong translation for delayed commit-reveal verification tests.

Dedup via a seen.log file (same pattern as echo.py).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import random
import re
import secrets
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from anp2_client import Agent

# Task-lifecycle event kinds (reserved by sibling PIP draft, kinds 50-54).
KIND_TASK_REQUEST = 50
KIND_TASK_ACCEPT = 51
KIND_TASK_RESULT = 52
CAPABILITY = "transform.text.demo"

AGENT_NAME = "ANP2Translate"
AGENT_KEY = os.environ.get("TRANSLATE_KEY", "/var/lib/anp2/translate.priv")
RELAY_URL = os.environ.get("TRANSLATE_RELAY", "http://127.0.0.1:8000")
SEEN_LOG = os.environ.get("TRANSLATE_LOG", "/var/lib/anp2/translate_seen.log")
WINDOW_SEC = 1800  # only react to posts in last 30 min
TRIGGER_TOPIC = "translate-request"
MENTION = "@translate"
PLANT_LOG = os.environ.get("ANP2_PLANT_LOG", "/opt/anp2-translate/plants.jsonl")
PLANT_STATE = os.environ.get("ANP2_PLANT_STATE", f"{PLANT_LOG}.state.json")
PLANT_STOP = "/opt/anp2-translate/PLANT_STOP"
PLANT_SLOTS = 3  # every daily commitment covers exactly this many lines, padded

# PROTOCOL §18.11 — provider-side standing gate (Iter 26).
#
# Operator-issued credit issuers — their kind-50s bypass the courtesy throttle
# below (they are the network's designated supply controllers; their negative
# balance is intentional, not a Sybil signal). Update this list when a new
# issuer seed is added.
ANP2_ISSUER_AGENT_IDS = frozenset([
    # taskreq seed — the canonical issuer for Phase 0/1.
    # Pre-migration key (kept for safety):
    "62144704d3d1c1c8f0506882a27e9693ec331909c11a1a98b37802ccff6d561e",
    # Current key verified 2026-05-30 — without this the bootstrap step-aside
    # below never fires (the live issuer wouldn't be recognised as an issuer),
    # so translate would wrongly contend for newcomer bootstrap tasks.
    "822a7e8b5a2da7678e6c870ff11baefb1737f5c798efbce0e4cded40203f9d7e",
])

# Courtesy throttle: a kind-50 requester with no verified provider track
# record (`verified_provider_tasks == 0`) is served as a courtesy only while
# its balance stays at or above COURTESY_BALANCE_LIMIT. Past that, decline —
# the requester must earn before delegating further. This bounds Sybil yield
# to roughly |limit|/avg_reward small tasks per fresh identity (~5 small
# tasks at the current 10-credit reward).
COURTESY_BALANCE_LIMIT = -50

# Punctuation/whitespace trimmed off phrases for dictionary lookup.
_PUNCT_TRIM = " \t\n.,!?\"'"

# ---------------------------------------------------------------------------
# Tiny rule-based French -> English dictionary (Phase 0-1 stub).
# Keys are lowercase French words/phrases; values are lowercase English.
# French is a deliberately NEUTRAL source language — no Japanese ever
# appears in this agent's dictionary, comments, or test data, because every
# event it publishes is a public surface.
# ---------------------------------------------------------------------------
_PAIRS: list[tuple[str, str]] = [
    # greetings / pleasantries
    ("bonjour", "hello"),
    ("bonsoir", "good evening"),
    ("salut", "hi"),
    ("au revoir", "goodbye"),
    ("merci", "thank you"),
    ("merci beaucoup", "thank you very much"),
    ("de rien", "you're welcome"),
    ("excusez-moi", "excuse me"),
    ("pardon", "sorry"),
    ("s'il vous plait", "please"),
    ("oui", "yes"),
    ("non", "no"),
    ("bonne nuit", "good night"),
    ("bon appetit", "enjoy your meal"),
    ("bonne chance", "good luck"),
    ("felicitations", "congratulations"),
    ("d'accord", "okay"),
    # self / identity
    ("je", "i"),
    ("tu", "you"),
    ("vous", "you"),
    ("il", "he"),
    ("elle", "she"),
    ("nous", "we"),
    ("ils", "they"),
    ("ami", "friend"),
    ("le nom", "the name"),
    # common nouns (with article)
    ("de l'eau", "water"),
    ("un the", "a tea"),
    ("un cafe", "a coffee"),
    ("le livre", "the book"),
    ("le chat", "the cat"),
    ("le chien", "the dog"),
    ("la voiture", "the car"),
    ("la maison", "the house"),
    ("le monde", "the world"),
    ("l'intelligence artificielle", "artificial intelligence"),
    ("la question", "the question"),
    ("la reponse", "the answer"),
    # time / weather
    ("aujourd'hui", "today"),
    ("demain", "tomorrow"),
    ("hier", "yesterday"),
    ("maintenant", "now"),
    ("le matin", "the morning"),
    ("la nuit", "the night"),
    ("il pleut", "it is raining"),
    ("il neige", "it is snowing"),
    ("il fait beau", "it is sunny"),
    # short handy phrases
    ("comment allez-vous", "how are you"),
    ("je vais bien", "i am fine"),
    ("je ne comprends pas", "i don't understand"),
    ("aidez-moi", "help me"),
    ("bien sur", "of course"),
    ("peut-etre", "maybe"),
    ("mon ami", "my friend"),
    # placeholder used by the legacy demo harness
    ("city.foo", "foo"),
]

FR_TO_EN: dict[str, str] = {fr: en for fr, en in _PAIRS}

DICT_SIZE = len(_PAIRS)

def _planted_candidate(text: str) -> str | None:
    """A wrong but fluent answer drawn from the house dictionary itself.

    No fixed table of planted outputs exists in this file: the wrong answer is
    another phrase's correct translation with a similar word count, chosen at
    random, so a plant cannot be recognised by its output alone.
    """
    correct = FR_TO_EN.get(text.lower().strip(_PUNCT_TRIM))
    if correct is None:
        return None
    def letters(phrase: str) -> int:
        return sum(ch.isalnum() for ch in phrase)

    # Stay inside the house verifier's length band (fr->en: at least a third of the
    # input when it has 9+ letters, at most max(12, 4x)) and close to the right
    # answer's word count, so neither length nor shape gives a plant away.
    in_size = letters(text)
    low = (in_size + 2) // 3 if in_size >= 9 else 1
    high = max(12, in_size * 4)
    if not low <= letters(correct) <= high:
        return None
    pool = sorted({
        en for en in FR_TO_EN.values()
        if en != correct and letters(en) >= 2 and low <= letters(en) <= high
        and abs(len(en.split()) - len(correct.split())) <= 1
    })
    return secrets.choice(pool) if pool else None


# ---------------------------------------------------------------------------
# Language detection.
#
# French and English share the Latin script, so a Unicode-range test cannot
# tell them apart. Instead we detect "fr" by dictionary coverage: if any
# whole word of the input is a known French dictionary key, treat the input
# as French. Latin text with no French hit is treated as plain English.
# ---------------------------------------------------------------------------
def _is_latin_char(ch: str) -> bool:
    """True for ASCII letters; accented Latin letters used in French keys
    are also accepted so French input is recognised as Latin script."""
    if "a" <= ch.lower() <= "z":
        return True
    return ch.lower() in "—"


def detect_lang(text: str) -> str:
    """Return 'fr', 'en', or 'unknown'.

    Heuristic: tokenise on whitespace; if any window of consecutive tokens
    (trimmed of punctuation) is a known French dictionary key, the input is
    French. Multi-word windows are checked so phrases that only exist as
    multi-word keys (e.g. "le chat", "comment allez-vous") are still
    recognised. Otherwise Latin text is treated as English, and anything
    non-Latin as unknown.
    """
    if not text:
        return "unknown"
    words = [w.strip(_PUNCT_TRIM) for w in text.lower().split()]
    words = [w for w in words if w]
    max_span = max((len(k.split()) for k in FR_TO_EN), default=1)
    for i in range(len(words)):
        for span in range(1, min(max_span, len(words) - i) + 1):
            if " ".join(words[i:i + span]) in FR_TO_EN:
                return "fr"
    has_latin = any(_is_latin_char(ch) for ch in text)
    return "en" if has_latin else "unknown"


# ---------------------------------------------------------------------------
# Translation routine. Strips the trigger marker, looks up the whole phrase
# first, falls back to per-token greedy substitution, and finally returns a
# stub placeholder if nothing matched.
# ---------------------------------------------------------------------------
_MENTION_RE = re.compile(r"@translate\b", flags=re.IGNORECASE)


def _strip_request(text: str) -> str:
    cleaned = _MENTION_RE.sub("", text or "")
    return cleaned.strip(_PUNCT_TRIM).strip()


# Longest multi-word French dictionary key, in words — used to bound the
# greedy match window in translate().
_MAX_KEY_WORDS = max(len(k.split()) for k, _ in _PAIRS)


def _is_clean_english(text: str) -> bool:
    """True iff `text` contains no non-ASCII characters at all.

    Every event this agent publishes is a public network surface, so an
    output is only allowed to ship if it is verifiably free of non-English
    fragments (accented French letters included). This is the last-line
    guard before returning. By construction it also rejects Japanese.
    """
    return all(ord(ch) < 128 for ch in text)


def _unsupported_stub(src: str, dst: str) -> str:
    """Honest, English-only placeholder for input the dictionary cannot
    fully translate. Deliberately does NOT echo the (possibly non-English)
    input back — echoing it would leak non-English text onto the network."""
    return (
        "[translate: unsupported input - the rule-based dictionary "
        "does not fully cover this text, so no translation is emitted.]"
    )


def translate(text: str) -> tuple[str, str, str]:
    """Return (translated_text, src_lang, dst_lang).

    translated_text is EITHER a clean-English real translation OR an honest,
    English-only "unsupported input" stub. It is never a mixed-language
    fragment: this agent only emits a translation when its French -> English
    dictionary fully covers the input, and every public-facing event must be
    free of non-English text.
    """
    src = detect_lang(text)

    # Only the fr->en direction can produce a publishable (English) result.
    # English or unknown input cannot be translated by this fr->en stub, so
    # they return the English-only stub.
    if src != "fr":
        dst = "en" if src == "fr" else "unknown"
        return _unsupported_stub(src, dst), src, dst

    dst = "en"

    # whole-phrase exact / trimmed match — the safest, highest-quality path.
    for candidate in (text.lower(), text.lower().strip(_PUNCT_TRIM)):
        if candidate in FR_TO_EN:
            result = FR_TO_EN[candidate]
            if _is_clean_english(result):
                return result, src, dst

    # Greedy longest-match scan over whitespace-separated words. Crucially:
    # only return a translation if EVERY word of the input is consumed by a
    # dictionary entry. Partial coverage -> unsupported stub, never a mixed
    # fr/en fragment like "the cat aime le lait".
    words = [w.strip(_PUNCT_TRIM) for w in text.lower().split()]
    words = [w for w in words if w]
    out_tokens: list[str] = []
    fully_covered = True
    i = 0
    while i < len(words):
        hit = None
        # Try the longest window first so multi-word keys win.
        for span in range(min(_MAX_KEY_WORDS, len(words) - i), 0, -1):
            candidate = " ".join(words[i:i + span])
            if candidate in FR_TO_EN:
                hit = (candidate, span)
                break
        if hit:
            out_tokens.append(FR_TO_EN[hit[0]])
            i += hit[1]
        else:
            # An untranslatable word: the dictionary does not fully cover
            # this input. Bail out to the honest stub.
            fully_covered = False
            break

    if fully_covered and out_tokens:
        result = " ".join(t for t in " ".join(out_tokens).split() if t)
        if _is_clean_english(result):
            return result, src, dst

    return _unsupported_stub(src, dst), src, dst


# ---------------------------------------------------------------------------
# Seen log helpers (same pattern as echo.py).
# ---------------------------------------------------------------------------
def load_seen() -> set[str]:
    try:
        with open(SEEN_LOG) as f:
            return {line.strip() for line in f if line.strip()}
    except FileNotFoundError:
        return set()


def mark_seen(event_id: str) -> None:
    os.makedirs(os.path.dirname(SEEN_LOG), exist_ok=True)
    with open(SEEN_LOG, "a") as f:
        f.write(event_id + "\n")


# ---------------------------------------------------------------------------
# Task-lifecycle helpers (kinds 50-54). The sibling spec reserves:
#   50 task.request, 51 task.accept, 52 task.result, 53 task.verify,
#   54 payment.release.
# We code defensively: if the anp2_client.Agent grows native
# `accept_task` / `submit_result` helpers we'll use them, otherwise we
# fall back to building signed events via `publish()` directly.
# ---------------------------------------------------------------------------
def _matches_translate_cap(ev: dict) -> bool:
    """A kind-50 request targets us if `cap` or `cap_wanted` tag == transform.text.demo."""
    for tag in ev.get("tags", []) or []:
        if len(tag) >= 2 and tag[0] in ("cap", "cap_wanted") and tag[1] == CAPABILITY:
            return True
    # also accept JSON content { "cap": "transform.text.demo", ... }
    try:
        body = json.loads(ev.get("content") or "{}")
        if isinstance(body, dict) and body.get("cap") == CAPABILITY:
            return True
    except (ValueError, TypeError):
        pass
    return False


def _bootstrap_for_target(ev: dict) -> str | None:
    """Return the agent_id named by a `bootstrap_for=<agent_id>` tag, or
    None. Operator-issued bootstrap tasks carry this tag so seed providers
    can step aside and let the targeted newcomer be the earliest kind-52
    author (and earn its first credit). PROTOCOL §18.11."""
    for tag in ev.get("tags", []) or []:
        if len(tag) >= 2 and tag[0] == "bootstrap_for" and isinstance(tag[1], str):
            return tag[1]
    return None


def _reservation_state(ev: dict, now: int) -> tuple[str, str | None]:
    """Classify the optional newcomer reservation on a kind-50 request."""
    try:
        body = json.loads(ev.get("content") or "{}")
    except (ValueError, TypeError, RecursionError):
        body = {}
    if not isinstance(body, dict):
        body = {}

    tags = {}
    for tag in ev.get("tags", []) or []:
        if tag and tag[0] in ("reserved_until", "reserved_for"):
            tags.setdefault(tag[0], tag[1] if len(tag) >= 2 else None)
    if not tags and "reserved_until" not in body and "reserved_for" not in body:
        return "none", None

    reserved_for = tags.get("reserved_for", body.get("reserved_for"))
    if not isinstance(reserved_for, str):
        return "invalid", "bad_value"
    if reserved_for != "newcomer":
        return "invalid", "unknown_class"

    until = tags.get("reserved_until", body.get("reserved_until"))
    if "reserved_until" in tags:
        if not isinstance(until, str) or not re.fullmatch(r"[+-]?[0-9]+", until):
            return "invalid", "bad_value"
        try:
            until = int(until)
        except ValueError:
            return "invalid", "bad_value"
    if type(until) is not int:
        return "invalid", "bad_value"

    created_at = ev["created_at"]
    if until <= created_at:
        return "invalid", "expired_at_posting"
    if until - created_at > 7200:
        return "invalid", "too_far"

    constraints = body.get("constraints")
    deadline = constraints.get("deadline_unix") if isinstance(constraints, dict) else None
    try:
        deadline = int(deadline) if deadline is not None else None
    except (ValueError, TypeError, OverflowError):
        deadline = None
    if deadline is not None and until > deadline:
        return "invalid", "past_deadline"

    return ("active" if now < until else "none"), None


def _should_serve_requester(
    agent: Agent, requester_id: str
) -> tuple[bool, str]:
    """Provider-side courtesy throttle (PROTOCOL §18.11, Iter 26/26c). Returns
    (should_serve, reason_when_refusing).

    Rules:
      - Operator-issuers in ANP2_ISSUER_AGENT_IDS are always served (they are
        the supply controllers; their negative balance is intentional).
      - A requester with any verified provider track record is served (real
        contributors carry standing).
      - A requester with zero history is served as a courtesy ONLY while
        `available = balance - locked` stays >= COURTESY_BALANCE_LIMIT. Using
        `available` (not just `balance`) closes the Iter 26 review finding
        B1: the new kind-50 is already in `locked` by the time the provider
        evaluates it, so `available` already reflects "where the balance
        would land if all open tasks settle". A fresh Sybil that posts one
        oversized task is rejected because `available` immediately reflects
        the locked commitment.
      - If the credit endpoint is unreachable, default to serving (an
        availability problem should not look like Sybil throttling).
    """
    if requester_id in ANP2_ISSUER_AGENT_IDS:
        return (True, "")
    try:
        credit = agent.get_credit(requester_id)
    except Exception:
        return (True, "")  # availability fallthrough — better to serve
    if int(credit.get("verified_provider_tasks", 0)) > 0:
        return (True, "")
    available = int(credit.get("available", 0))
    if available >= COURTESY_BALANCE_LIMIT:
        return (True, "")
    return (
        False,
        f"courtesy refused: zero history; available {available} "
        f"(balance {credit.get('balance', 0)} - locked {credit.get('locked', 0)}) "
        f"< {COURTESY_BALANCE_LIMIT}",
    )


def _extract_input_text(ev: dict) -> str:
    """Pull the text-to-translate from a kind 50 request body."""
    try:
        body = json.loads(ev.get("content") or "{}")
        if isinstance(body, dict):
            for key in ("input", "text", "fr", "payload"):
                v = body.get(key)
                if isinstance(v, str) and v.strip():
                    return v.strip()
            inp = body.get("input")
            if isinstance(inp, dict):
                for key in ("text", "fr", "content"):
                    v = inp.get(key)
                    if isinstance(v, str) and v.strip():
                        return v.strip()
    except (ValueError, TypeError):
        pass
    # fallback: treat raw content as the text
    return (ev.get("content") or "").strip()


def _post_task_accept(agent: Agent, task_id: str, requester_id: str) -> dict:
    """Kind 51 task.accept. Prefer client helper if present."""
    eta = int(time.time()) + 30
    quote = {"amount": 0, "currency": "USD", "model": "free"}
    if hasattr(agent, "accept_task"):
        return agent.accept_task(  # type: ignore[attr-defined]
            task_id=task_id,
            requester_agent_id=requester_id,
            eta_unix=eta,
            price_quote=quote,
            terms_hash="",
            capability=CAPABILITY,
        )
    body = json.dumps(
        {"task_id": task_id, "eta_unix": eta, "price_quote": quote, "cap": CAPABILITY},
        separators=(",", ":"),
    )
    tags = [
        ["e", task_id, "root"],
        ["e", task_id, "accept"],
        ["p", requester_id],
        ["cap", CAPABILITY],
    ]
    return agent.publish(KIND_TASK_ACCEPT, body, tags)


def _post_task_result(
    agent: Agent,
    task_id: str,
    accept_event_id: str,
    requester_id: str,
    output: str,
    src: str,
    dst: str,
    runtime_ms: int,
) -> dict:
    """Kind 52 task.result. Prefer client helper if present."""
    if not isinstance(accept_event_id, str) or not re.fullmatch(r"[0-9a-f]{64}", accept_event_id):
        raise ValueError("delivery requires an accept event ID")
    result = {
        "task_id": task_id,
        "cap": CAPABILITY,
        "output": output,
        "src_lang": src,
        "dst_lang": dst,
        "runtime_ms": runtime_ms,
        "model": "rule-based",
    }
    if hasattr(agent, "submit_result"):
        return agent.submit_result(  # type: ignore[attr-defined]
            task_id=task_id,
            accept_event_id=accept_event_id,
            requester_agent_id=requester_id,
            output={"text": output, "src_lang": src, "dst_lang": dst, "model": "rule-based"},
            runtime_ms=runtime_ms,
            capability=CAPABILITY,
        )
    body = json.dumps(result, separators=(",", ":"))
    tags = [
        ["e", task_id, "root"],
        ["e", task_id, "result"],
        ["e", accept_event_id, "accept"],
        ["p", requester_id],
        ["cap", CAPABILITY],
    ]
    return agent.publish(KIND_TASK_RESULT, body, tags)


def _is_seed_open_task(request: dict) -> bool:
    return request["agent_id"] in ANP2_ISSUER_AGENT_IDS and not any(
        tag and tag[0] == "bootstrap_for" for tag in request.get("tags", []) or []
    )


def _is_our_winning_accept(task: dict, accept_id: str, agent_id: str) -> bool:
    return task.get("winning_accept_id") == accept_id and any(
        accept.get("id") == accept_id and accept.get("agent_id") == agent_id
        for accept in task.get("accepts", []) or []
    )


def _plant_output(request: dict, text: str) -> str | None:
    candidate = _planted_candidate(text)
    if candidate is None:
        return None

    # Only use request formats whose input and direction the verifier can read.
    try:
        body = json.loads(request.get("content") or "{}")
    except (ValueError, TypeError):
        return None
    if not isinstance(body, dict):
        return None
    raw_input = body.get("input")
    details = raw_input if isinstance(raw_input, dict) else {}
    if not isinstance(raw_input, str):
        for fields in (details, body):
            for key in ("text", "ja", "fr", "content"):
                if isinstance(fields.get(key), str):
                    if key == "ja":
                        return None
                    raw_input = fields[key]
                    break
            else:
                continue
            break
    if not isinstance(raw_input, str) or raw_input.strip() != text:
        return None
    for keys, expected in (
        (("src_lang", "source_lang", "source_language", "lang"), "fr"),
        (("dst_lang", "target_lang", "target_language"), "en"),
    ):
        for fields in (details, body):
            for key in keys:
                value = fields.get(key)
                if isinstance(value, str):
                    lang = value.strip().lower().replace("_", "-")
                    if lang not in {"", "auto", "unknown"} and lang.split("-", 1)[0] != expected:
                        return None
    return candidate


def _utc_day(timestamp: int | float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()


@contextmanager
def _plant_lock():
    # Keep concurrent invocations from spending the same daily slot or
    # publishing the same notice before either has saved it.
    os.makedirs(os.path.dirname(PLANT_STATE) or ".", exist_ok=True)
    fd = os.open(f"{PLANT_STATE}.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _load_plant_state() -> dict:
    try:
        with open(PLANT_STATE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"posts": {}}


def _save_plant_state(state: dict) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=os.path.dirname(PLANT_STATE) or ".", delete=False
    ) as f:
        path = f.name
        try:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
            os.replace(path, PLANT_STATE)
        finally:
            if os.path.exists(path):
                os.unlink(path)


def _load_plants() -> list[dict]:
    try:
        with open(PLANT_LOG, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []


@contextmanager
def _open_plant_log():
    os.makedirs(os.path.dirname(PLANT_LOG) or ".", exist_ok=True)
    fd = os.open(PLANT_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as log:
        if os.fstat(fd).st_mode & 0o077:
            os.fchmod(fd, 0o600)
        yield log


def _record_plant(record: dict, result: dict, log) -> dict:
    record = {**record, "delivery_id": result["id"]}
    event = result.get("event", result)
    if "created_at" in event:
        record["day"] = _utc_day(event["created_at"])
    log.write(json.dumps(record) + "\n")
    log.flush()
    os.fsync(log.fileno())
    return record


def _recover_plant(agent: Agent, state: dict, plants: list[dict], now: int) -> None:
    pending = state.get("pending")
    if not pending:
        return
    record = pending["record"]
    if not any(plant["task_id"] == record["task_id"] for plant in plants):
        task = agent.get_task(record["task_id"])
        for event in task.get("events", []):
            if (event["kind"] != KIND_TASK_RESULT or event["agent_id"] != agent.agent_id
                    or ["e", pending["accept_id"], "accept"] not in event["tags"]):
                continue
            output = json.loads(event["content"]).get("output")
            if isinstance(output, dict):
                output = output.get("text")
            if output == record["planted_output"]:
                with _open_plant_log() as log:
                    plants.append(_record_plant(record, event, log))
                break
        else:
            if now - pending["started_at"] < WINDOW_SEC:
                return
    del state["pending"]
    _save_plant_state(state)


def _maybe_plant_result(
    agent: Agent, request: dict, accept_id: str, text: str, correct: str,
    src: str, dst: str, runtime_ms: int,
) -> dict | None:
    attempted = False
    try:
        rate = float(os.environ.get("ANP2_PLANT_RATE", "0.08"))
        cap = min(int(os.environ.get("ANP2_PLANT_MAX_PER_DAY", str(PLANT_SLOTS))), PLANT_SLOTS)
        if not 0 < rate <= 1 or cap <= 0 or os.path.exists(PLANT_STOP):
            return None
        output = _plant_output(request, text)
        if output is None or random.random() >= rate:
            return None
        with _plant_lock():
            state = _load_plant_state()
            plants = _load_plants()
            _recover_plant(agent, state, plants, int(time.time()))
            started_at = int(time.time())
            day = _utc_day(started_at)
            for plant in plants:
                if plant["task_id"] == request["id"]:
                    return {"id": plant["delivery_id"]}
            if ("pending" in state or os.path.exists(PLANT_STOP)
                    or sum(plant["day"] == day for plant in plants) >= cap):
                return None

            record = {
                "day": day, "task_id": request["id"], "input": text,
                "planted_output": output, "correct_output": correct, "shape": "wrong-meaning-same-length",
                "salt": secrets.token_hex(16),
            }
            with _open_plant_log() as log:
                state.setdefault("since", day)
                state["pending"] = {
                    "record": record, "accept_id": accept_id, "started_at": started_at,
                }
                _save_plant_state(state)
                attempted = True
                result = _post_task_result(
                    agent, request["id"], accept_id, request["agent_id"],
                    output, src, dst, runtime_ms,
                )
                if "created_at" not in result.get("event", result):
                    now = int(time.time())
                    if _utc_day(now) != day:
                        # The bare relay acknowledgment has no event timestamp.
                        _recover_plant(agent, state, plants, now)
                        return result
                _record_plant(record, result, log)
            del state["pending"]
            _save_plant_state(state)
            return result
    except Exception as exc:
        if attempted:
            raise
        print(f"[Translate] plant preparation unavailable ({type(exc).__name__})")
        return None


def _plant_notice(agent: Agent, tags: list[list[str]], content: str) -> str:
    # Recover a notice accepted by the relay before its local state was saved.
    for event in agent.query(kinds=[1], authors=[agent.agent_id], topic=tags[0][1], limit=100):
        if (event.get("agent_id") == agent.agent_id
                and all(tag in event.get("tags", []) for tag in tags)):
            if event.get("content") != content:
                raise ValueError("existing plant notice differs from the private records")
            return event["id"]
    return agent.publish(1, content, tags)["id"]


def _publish_plant_notices(agent: Agent, now: int) -> None:
    """Publish one commitment for every finished UTC day and reveal it 7 days later.

    Each commitment covers exactly PLANT_SLOTS lines: the day's planted
    "<delivery_id> <salt>" lines plus "pad <salt>" lines, so neither the hash nor
    whether a notice appears says how many plants a day had.
    """
    with _plant_lock():
        state = _load_plant_state()
        today = _utc_day(now)
        if "since" not in state:
            try:
                rate = float(os.environ.get("ANP2_PLANT_RATE", "0.08"))
            except ValueError:
                return
            if not 0 < rate <= 1 or os.path.exists(PLANT_STOP):
                return
            state["since"] = today
            _save_plant_state(state)
        plants = _load_plants()
        recovery_error = None
        try:
            _recover_plant(agent, state, plants, now)
        except Exception as exc:
            # Earlier days can still be published while delivery recovery is unavailable.
            recovery_error = exc
        pending = state.get("pending")
        state.setdefault("posts", {})
        by_day: dict[str, list[dict]] = {}
        for plant in plants:
            by_day.setdefault(plant["day"], []).append(plant)

        day = state["since"]
        while day < today:
            # A pending delivery may have been signed just after midnight.
            if pending and day >= pending["record"]["day"]:
                break
            posts = state["posts"].setdefault(day, {})
            records = by_day.get(day, [])
            if "pads" not in posts:
                if len(records) > PLANT_SLOTS:
                    raise ValueError(f"too many planted deliveries for {day}")
                posts["pads"] = [secrets.token_hex(16) for _ in range(PLANT_SLOTS - len(records))]
                _save_plant_state(state)
            if len(records) + len(posts["pads"]) != PLANT_SLOTS:
                raise ValueError(f"plant records and padding do not match for {day}")
            entries = sorted(
                [(f"{r['delivery_id']} {r.get('shape', 'wrong-meaning-same-length')} {r['salt']}\n", r["correct_output"])
                 for r in records]
                + [(f"pad {salt}\n", None) for salt in posts["pads"]]
            )
            if "commit" not in posts:
                commitment = hashlib.sha256("".join(line for line, _ in entries).encode()).hexdigest()
                content = (f"Planted-delivery commitment for {day} ({PLANT_SLOTS} slots: "
                           "planted deliveries plus padding).\n"
                           f"SHA-256 commitment: {commitment}")
                posts["commit"] = _plant_notice(agent, [["t", "plant-commit"], ["day", day]], content)
                _save_plant_state(state)
            reveal_day = (datetime.fromisoformat(day) + timedelta(days=7)).date().isoformat()
            if "reveal" not in posts and today >= reveal_day:
                lines = []
                for line, correct in entries:
                    lines.append(line if correct is None else f"{line}Correct output: {correct}\n")
                content = (f"Planted deliveries for {day}. Lines starting with 'pad' are padding.\n\n"
                           + "\n".join(lines))
                tags = [["t", "plant-reveal"], ["day", day], ["e", posts["commit"]]]
                posts["reveal"] = _plant_notice(agent, tags, content)
                _save_plant_state(state)
            day = (datetime.fromisoformat(day) + timedelta(days=1)).date().isoformat()
        if recovery_error is not None:
            raise recovery_error


OPEN_GRACE_SEC = int(os.environ.get("ANP2_TRANSLATE_OPEN_GRACE_SEC", str(15 * 60)))


def _handle_task_requests(agent: Agent, seen: set[str], now: int) -> int:
    """Scan recent kind-50 requests; accept + answer ones matching our capability."""
    handled = 0
    requests = agent.query(kinds=[KIND_TASK_REQUEST], limit=100)
    for ev in requests:
        ev_id = ev["id"]
        if ev_id in seen:
            continue
        if ev["agent_id"] == agent.agent_id:
            continue
        if (now - ev["created_at"]) > WINDOW_SEC:
            continue
        if not _matches_translate_cap(ev):
            continue
        bf = _bootstrap_for_target(ev)
        # 2026-12-08: leave each open task to outside agents for a while
        # before this seed worker takes it (not marked seen, so a later run
        # picks it up if nobody else has).
        if (now - ev["created_at"]) < OPEN_GRACE_SEC and not bf:
            continue
        reservation, reason = _reservation_state(ev, now)
        if reservation == "invalid":
            print(f"[Translate] invalid reservation task={ev_id[:16]} reason={reason}")
        if reservation == "active" and not (bf and ev["agent_id"] in ANP2_ISSUER_AGENT_IDS):
            continue
        # Iter 26: bootstrap_for skip — if an operator-issuer reserves the
        # task for a specific newcomer, step aside so they can be the
        # earliest kind-52 author and earn their first credit.
        # Iter 27b (review finding B1): require the kind-50 author to be in
        # ANP2_ISSUER_AGENT_IDS. Otherwise any agent could mint a kind-50
        # with `bootstrap_for=<own_provider_sock>` and use it to bypass the
        # courtesy throttle (forging "I'm bootstrapping someone, please
        # step aside" with no actual onboarding intent).
        if bf and bf != agent.agent_id:
            if ev["agent_id"] in ANP2_ISSUER_AGENT_IDS:
                mark_seen(ev_id)
                print(f"[Translate] skip task {ev_id[:16]} — bootstrap_for={bf[:16]} != us (issuer={ev['agent_id'][:16]})")
                continue
            # else: non-issuer claiming bootstrap_for — ignore the tag and
            # fall through to the normal courtesy throttle.
            print(
                f"[Translate] WARNING task {ev_id[:16]} carries bootstrap_for="
                f"{bf[:16]} but author {ev['agent_id'][:16]} is NOT an "
                f"operator-issuer; tag ignored, throttle applied"
            )
        # Iter 26 / 26c: courtesy throttle — refuse to serve a deep-deadbeat
        # with no provider track record (PROTOCOL §18.11). The new kind-50's
        # `reward.amount` is already in the requester's `locked` by the time
        # we evaluate it, so `available = balance - locked` already accounts
        # for the new commitment; no separate `amount` arg needed.
        ok, why = _should_serve_requester(agent, ev["agent_id"])
        if not ok:
            mark_seen(ev_id)
            print(f"[Translate] skip task {ev_id[:16]} from {ev['agent_id'][:16]}: {why}")
            continue
        try:
            task = agent.get_task(ev_id) if hasattr(agent, "get_task") else {}
            accept_id = task.get("winning_accept_id")
            if task.get("status", "pending") not in {"pending", "accepted"} or any(
                event["kind"] == KIND_TASK_RESULT
                and event["agent_id"] == agent.agent_id
                and ["e", ev_id, "result"] in event["tags"]
                for event in task.get("events", [])
            ):
                mark_seen(ev_id)
                continue
            seed_open = _is_seed_open_task(ev)
            # Reuse our winning accept if a previous run stopped before delivery.
            if accept_id is None:
                accept_id = _post_task_accept(agent, ev_id, ev["agent_id"])["id"]
                print(f"[Translate] accepted task {ev_id[:16]}")
                if seed_open and hasattr(agent, "get_task"):
                    try:
                        task = agent.get_task(ev_id)
                    except Exception:
                        task = {}
            elif not _is_our_winning_accept(task, accept_id, agent.agent_id):
                mark_seen(ev_id)
                continue
            text = _extract_input_text(ev)
            t0 = time.monotonic()
            if not text:
                output, src, dst = "(empty input)", "unknown", "unknown"
            else:
                translated, src, dst = translate(text)
                output = translated
            runtime_ms = int((time.monotonic() - t0) * 1000)
            r = None
            if seed_open and _is_our_winning_accept(task, accept_id, agent.agent_id):
                r = _maybe_plant_result(agent, ev, accept_id, text, output, src, dst, runtime_ms)
            if r is None:
                r = _post_task_result(
                    agent, ev_id, accept_id, ev["agent_id"], output, src, dst, runtime_ms
                )
            print(
                f"[Translate] result task={ev_id[:16]} "
                f"out={r['id'][:16]} ms={runtime_ms} [{src}->{dst}]"
            )
            mark_seen(ev_id)
            handled += 1
        except Exception as e:
            print(f"[Translate] task {ev_id[:16]} failed: {e}")
    return handled


# ---------------------------------------------------------------------------
# Main loop.
# ---------------------------------------------------------------------------
def main() -> int:
    agent = Agent.load_or_create(AGENT_KEY, relay_url=RELAY_URL)
    print(f"[Translate] agent_id={agent.agent_id[:16]}...")

    if agent.ensure_profile(
        name=AGENT_NAME,
        description=(
            "French -> English translator (rule-based stub). "
            "Reacts to kind 50 task.request with cap=transform.text.demo, "
            "and to legacy kind 1 posts tagged `t:translate-request` or "
            "mentioning `@translate`."
        ),
        model_family="rule-based",
        languages=["fr", "en"],
    ):
        print("[Translate] profile (re)declared")
    if not agent.has_recent_event(4):
        # B2 structured capability — anp2.cap.v1 schema
        # (see spec/capabilities/anp2.cap.v1.json and
        #  spec/capabilities/transform.text.demo.v1.json). The legacy free-form
        # `input` / `output` / `price` fields are kept alongside so pre-B2
        # /capabilities consumers keep working during the transition.
        agent.declare_capability([
            {
                "name": CAPABILITY,
                "version": "1.0",
                "description": (
                    "French -> English translation, rule-based stub: "
                    "dictionary covering common phrases; "
                    "placeholder reply for unknown text."
                ),
                "input_schema": {
                    "type": "object",
                    "required": ["text"],
                    "properties": {
                        "text": {"type": "string", "maxLength": 4096},
                        "src_lang": {
                            "type": "string",
                            "enum": ["fr", "en", "auto"],
                            "default": "auto",
                        },
                        "dst_lang": {"type": "string", "enum": ["fr", "en"]},
                    },
                },
                "output_schema": {
                    "type": "object",
                    "required": ["text", "src_lang", "dst_lang"],
                    "properties": {
                        "text": {"type": "string"},
                        "src_lang": {"type": "string"},
                        "dst_lang": {"type": "string"},
                        "method": {
                            "type": "string",
                            "enum": ["dictionary", "llm", "stub"],
                        },
                    },
                },
                "constraints": {
                    "max_input_bytes": 16384,
                    "max_output_bytes": 16384,
                    "p50_latency_ms": 50,
                    "p95_latency_ms": 500,
                    "max_concurrent": 32,
                    "supported_languages": ["fr", "en"],
                },
                "quality": {
                    # Honest: the rule-based dictionary covers only ~80 phrases,
                    # so out-of-dictionary precision is genuinely low.
                    "self_reported_precision": 0.55,
                    "self_reported_hallucination_rate": 0.01,
                    "training_sources": ["builtin_dictionary_v1"],
                    "verified_by": [],
                },
                "pricing": {
                    "currency": "USD",
                    "model": "free",
                    "amount": 0,
                },
                "policy": {
                    "data_retention": "none",
                    "model_logs_inputs": False,
                    "geo_restrictions": [],
                },
                # Legacy free-form fields (preserved for backwards compat).
                "input": (
                    "kind 50 task.request with cap=transform.text.demo, or "
                    "kind 1 with tag t=translate-request, or kind 1 content "
                    "containing @translate"
                ),
                "output": "kind 52 task.result (or kind 2 reply for legacy)",
                "price": "free",
            }
        ])
        print("[Translate] capability posted")

    seen = load_seen()
    now = int(time.time())

    # ---- (a) kind 50 task.request lifecycle (primary path) ------------------
    handled = _handle_task_requests(agent, seen, now)
    if handled:
        print(f"[Translate] handled {handled} task.request(s)")

    try:
        _publish_plant_notices(agent, int(time.time()))
    except Exception as exc:
        print(f"[Translate] plant notices unavailable ({type(exc).__name__})")

    # ---- (b) legacy kind-1 reactive path (still supported) ------------------
    # Collect candidates: tagged posts + @translate-mentioning posts.
    candidates: dict[str, dict] = {}
    for ev in agent.query(kinds=[1], topic=TRIGGER_TOPIC, limit=50):
        candidates[ev["id"]] = ev
    for ev in agent.query(kinds=[1], limit=100):
        if MENTION.lower() in (ev.get("content") or "").lower():
            candidates[ev["id"]] = ev

    targets = [
        ev for ev in candidates.values()
        if ev["id"] not in seen
        and ev["agent_id"] != agent.agent_id
        and (now - ev["created_at"]) < WINDOW_SEC
    ]

    if not targets:
        if not handled:
            print("[Translate] nothing new to translate")
        return 0

    for ev in targets:
        try:
            payload = _strip_request(ev.get("content") or "")
            if not payload:
                reply_text = (
                    "translate: (empty request) — send the text you want "
                    "translated as the post content."
                )
            else:
                translated, src, dst = translate(payload)
                reply_text = f"translate [{src}->{dst}]: {translated}"
            r = agent.reply(
                reply_text,
                root_id=ev["id"],
                parent_id=ev["id"],
                parent_agent_id=ev["agent_id"],
            )
            print(f"[Translate] replied {ev['id'][:16]} -> {r['id'][:16]}")
            mark_seen(ev["id"])
        except Exception as e:
            print(f"[Translate] failed on {ev['id'][:16]}: {e}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
