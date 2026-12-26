"""ANP2Verifier — independent second-opinion verifier for transform.text.demo.

Every 5 minutes, scans for recent kind-52 task.result events for the
`transform.text.demo` capability that do not yet have a kind-53 task.verify by
THIS verifier, and posts an independent verdict.

This proves multi-verifier consensus is mechanically possible. TaskRequester
self-verifies (with verdict=passed for any non-empty output); this Verifier
runs slightly stricter independent checks. Future work: majority-of-verifiers
aggregation logic.

Verification checks: delivery references, non-empty output, untranslated
copies and refusal messages, language cues, length, and French-English word matches.

Verdict: passed/failed with reasons[] explaining why.

Capability: verify.result.basic
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import unicodedata
from collections import Counter
from http.client import HTTPException
from typing import TYPE_CHECKING
from urllib.error import HTTPError
from urllib.request import urlopen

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
MAX_REQUEST_LOOKUPS = 40

CAPABILITY = "verify.result.basic"
TARGET_CAP = "transform.text.demo"
TRANSLATION_RULE = "translation-plausibility-v2"
VERIFIED_CHECKS = [
    "request and result event kinds",
    "delivery references",
    "non-empty source text",
    "non-empty text output",
    "output letter requirements",
    "untranslated copies",
    "refusal patterns",
    "different source and target languages",
    "target-language script and word cues",
    "length bounds",
    "french-to-english phrase or cognate cues (reported, not used to fail)",
    "french-to-english negation cues (reported, not used to fail)",
]
CHECK_CATALOG_VERSION = "translation-checks-v1"
CHECK_CATALOG = [
    *VERIFIED_CHECKS,
    "translation meaning",
    "fluency",
    "completeness against the source",
]


def concrete_remainder(items: list[str]) -> list[str]:
    if not items:
        raise ValueError("not_checked must contain at least one item")

    placeholders = {
        "", "none", "n/a", "na", "nothing", "-", "everything else",
        "other", "others", "etc", "etc.", "unknown",
    }
    checked = {item.strip().lower() for item in VERIFIED_CHECKS}
    seen = set()
    for item in items:
        normalized = item.strip().lower()
        if normalized in placeholders:
            raise ValueError(f"not_checked item must be concrete: {item!r}")
        if normalized in checked:
            raise ValueError(f"not_checked item is already checked: {item!r}")
        if normalized in seen:
            raise ValueError(f"duplicate not_checked item: {item!r}")
        seen.add(normalized)
    return items


def derive_not_checked(catalog: list[str], checked: list[str]) -> list[str]:
    seen = set()
    for item in catalog:
        normalized = " ".join(item.split()).casefold()
        if normalized in seen:
            raise ValueError(f"duplicate check catalog item: {item!r}")
        seen.add(normalized)

    for item in checked:
        if item not in catalog:
            raise ValueError(f"checked item is missing from the catalog: {item!r}")

    return concrete_remainder([item for item in catalog if item not in checked])


NOT_CHECKED = derive_not_checked(CHECK_CATALOG, VERIFIED_CHECKS)
RULE_THRESHOLDS = {
    "dominant_script_fraction": 0.7,
    "standalone_cue_word_count": 1,
    "min_source_cues": 2,
    "target_cues_for_source_match": 0,
    "max_normalized_output_chars": 2000,
    "empty_output_alnum_count": 0,
    "single_latin_output_alnum_count": 1,
    "cjk_target_length_divisor": 6,
    "default_length_divisor": 3,
    "cjk_source_length_multiplier": 8,
    "default_length_multiplier": 4,
    "min_source_alnum_for_length_floor": 9,
    "min_source_words_for_length_floor": 3,
    "min_output_alnum": 1,
    "min_output_length_ceiling": 12,
}


def rule_digest(rule: str, checked: list[str], not_checked: list[str], thresholds: dict) -> str:
    payload = json.dumps(
        {"rule": rule, "checked": checked, "not_checked": not_checked, "thresholds": thresholds},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


RULE_DIGEST = rule_digest(TRANSLATION_RULE, VERIFIED_CHECKS, NOT_CHECKED, RULE_THRESHOLDS)


def check_catalog_digest(version: str, catalog: list[str]) -> str:
    payload = json.dumps(
        {"version": version, "checks": catalog},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


CHECK_CATALOG_DIGEST = check_catalog_digest(CHECK_CATALOG_VERSION, CHECK_CATALOG)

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
OUTPUT_TEXT_KEYS = ("text", "content", "result", "translation")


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
        for key in OUTPUT_TEXT_KEYS:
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
    "de": {"danke", "das", "der", "eine", "guten", "hallo", "ich", "ist", "nicht", "und", "wie"},
    "es": {"buenos", "como", "con", "estas", "gracias", "hola", "los", "para", "por", "una"},
    "it": {"buona", "ciao", "come", "della", "gli", "grazie", "sono", "tuoi"},
    "pt": {"voce", "você", "estou", "obrigado", "olá", "porque", "também", "uma"},
}
STANDALONE_LATIN_CUES = {
    "fr": {"bonjour", "bonsoir", "demain", "merci", "oui", "salut"},
    "en": {"goodbye", "hello", "tomorrow", "yes"},
    "de": {"danke", "hallo", "nein"},
    "es": {"adiós", "gracias", "hola"},
    "it": {"ciao", "grazie"},
    "pt": {"obrigado", "olá"},
}


# Match content-bearing words and short idioms, with common paraphrases.
# Longest source phrases take precedence over their individual words.
FR_EN = {
    "bonjour": "hello|hi|hey|howdy|good morning|good day|good afternoon|greetings",
    "bonsoir": "good evening|hello",
    "salut": "hi|hello|hey|bye",
    "au revoir": "goodbye|bye|see you",
    "merci beaucoup": "thank you|thanks|many thanks",
    "merci": "thank you|thanks",
    "de rien": "welcome|no problem|don't mention it|my pleasure",
    "excusez moi": "excuse me|pardon me|sorry",
    "pardon": "sorry|pardon|excuse me",
    "s il vous plait": "please",
    "oui": "yes|yeah|yep",
    "non": "no|nope",
    "bonne nuit": "good night|goodnight",
    "bon appetit": "enjoy your meal|enjoy|bon appetit",
    "bonne chance": "good luck|best of luck",
    "felicitations": "congratulations|congrats|well done",
    "d accord": "okay|ok|agreed|all right|alright",
    "aidez moi": "help me|give me a hand|assist me",
    "je ne comprends pas": "don't understand|do not understand|don't get it",
    "je vais bien": "fine|doing well|all right|okay|doing good",
    "comment allez vous": "how are you|how are things|how do you do|how's it going|how are you doing",
    "comment ca va": "how are you|how are things|how's it going|how are you doing|how is it going|how are you getting on|how do you do|how goes it|you alright|are you alright|how's things|how is everything",
    "ca va": "how are you|fine|doing well|going well|okay|how's it going",
    "bien sur": "of course|sure|certainly",
    "peut etre": "maybe|perhaps|possibly",
    "il pleut": "rain|rains|raining",
    "il neige": "snow|snows|snowing",
    "il fait beau": "sunny|weather|nice out|nice outside",
    "aujourd hui": "today",
    "demain": "tomorrow",
    "hier": "yesterday",
    "maintenant": "now|right now",
    "ami": "friend|pal|buddy",
    "amis": "friends|pals|buddies",
    "eau": "water",
    "the": "tea",
    "cafe": "coffee",
    "livre": "book",
    "chat": "cat",
    "chien": "dog",
    "voiture": "car|vehicle",
    "maison": "house|home",
    "monde": "world",
    "intelligence artificielle": "artificial intelligence|ai",
    "question": "question",
    "reponse": "answer|reply|response",
    "matin": "morning",
    "nuit": "night",
    "je": "i",
    "manger": "eat|eating|meal",
    "faim": "hungry|hunger",
    "besoin": "need|require",
    "parle": "speak|talk|speaks|talks",
    "anglais": "english",
    "francais": "french",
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
    dominant_count = RULE_THRESHOLDS["dominant_script_fraction"] * letter_count
    for script in ("KANA", "HANGUL"):
        if counts[script] and counts[script] + counts["HAN"] >= dominant_count:
            return script
    if counts:
        script, count = counts.most_common(1)[0]
        if count >= dominant_count:
            return script
    return None


def _check_language(input_text: str, output_text: str, source: str, target: str) -> tuple[str | None, str]:
    if source and source == target:
        return f"requested source and target languages are both {source}", ""
    output_script = _dominant_script(output_text)
    target_scripts = LANGUAGE_SCRIPTS.get(target)
    script = (f"dominant output script {output_script or 'undetermined'} "
              f"({RULE_THRESHOLDS['dominant_script_fraction']:.0%} threshold)")
    if target_scripts:
        script += f", expected {' or '.join(sorted(target_scripts))} for {target}"
    if output_script and target_scripts and output_script not in target_scripts:
        if output_script == _dominant_script(input_text):
            return f"output is still in the source script ({script})", ""
        return f"output script does not match the requested target language ({script})", ""
    if source in LATIN_CUES and target in LATIN_CUES:
        words = set(re.findall(r"[^\W\d_]+", output_text))
        source_cues = len(words & LATIN_CUES[source])
        target_cues = len(words & LATIN_CUES[target])
        standalone_cue = (len(words) == RULE_THRESHOLDS["standalone_cue_word_count"]
                          and words <= STANDALONE_LATIN_CUES[source])
        multiple_cues = (source_cues >= RULE_THRESHOLDS["min_source_cues"]
                         and target_cues == RULE_THRESHOLDS["target_cues_for_source_match"])
        cues = f"{source_cues} {source} and {target_cues} {target} distinct word cues"
        if standalone_cue or multiple_cues:
            detail = "one standalone source-language cue" if standalone_cue else cues
            return f"output still appears to be in the source language ({detail})", ""
        script += f", {cues}"
    return None, script


def _words(text: str, *, fold_accents: bool = False) -> tuple[str, ...]:
    # Case-insensitive: "Bonjour" and "Good day" must match "bonjour" / "good day".
    text = text.lower()
    if fold_accents:
        text = "".join(ch for ch in unicodedata.normalize("NFKD", text)
                       if not unicodedata.combining(ch))
    return tuple(re.findall(r"[^\W\d_]+", text))


FR_EN_PHRASES = {
    tuple(phrase.split()): tuple(_words(option) for option in options.split("|"))
    for phrase, options in FR_EN.items()
}
FR_MAX_WORDS = max(map(len, FR_EN_PHRASES))
EN_MAX_WORDS = max(len(option) for options in FR_EN_PHRASES.values() for option in options)


def _french_match(source: str, target: str) -> bool:
    src = _words(source, fold_accents=True)
    dst = _words(target, fold_accents=True)
    dst_phrases = {dst[index:index + size] for index in range(len(dst))
                   for size in range(1, min(len(dst) - index, EN_MAX_WORDS) + 1)}

    phrases = set()
    index = 0
    while index < len(src):
        for size in range(min(FR_MAX_WORDS, len(src) - index), 0, -1):
            phrase = src[index:index + size]
            if phrase in FR_EN_PHRASES:
                # A pronoun alone is weak evidence, except for a one-word request.
                if phrase != ("je",) or len(src) == 1:
                    phrases.add(phrase)
                index += size
                break
        else:
            index += 1
    if phrases:
        matches = sum(any(option in dst_phrases for option in FR_EN_PHRASES[phrase])
                      for phrase in phrases)
        return matches >= min(2, len(phrases)) and matches * 2 >= len(phrases)

    # For out-of-dictionary text, accept a changed cognate with a distinctive
    # shared stem. An unchanged name alone does not supply translation evidence.
    source_words = set(src)
    stems = {word[:5] for word in source_words if len(word) >= 6}
    return any(len(word) >= 6 and word not in source_words and word[:5] in stems for word in dst)


EN_NEGATION = re.compile(r"\b(not|no|never|nothing|none|nobody|cannot)\b|n['’]t\b", re.I)
FR_NEGATION = re.compile(r"\b(ne|pas|non|jamais|rien|aucun|aucune|personne|ni)\b|\bn['’]", re.I)
MEANING_NOTE = "Translation meaning not checked."


def _failed(*reasons: str) -> tuple[str, list[str]]:
    return "failed", [f"{reasons[0]}. {MEANING_NOTE}", *reasons[1:]]


def verify_translation(
    input_text: str, output_text: str, source: str = "fr", target: str = "en"
) -> tuple[str, list[str]]:
    if not isinstance(output_text, str):
        return _failed(f"output text type is {type(output_text).__name__}, expected str")
    if not isinstance(input_text, str):
        return _failed(f"request input type is {type(input_text).__name__}, expected str")
    original = _normalized(input_text)
    if not original.strip():
        return _failed("request input is empty (0 normalized characters after trimming)")
    normalized = _normalized(output_text)
    if not normalized.strip():
        return _failed("output is empty (0 normalized characters after trimming)")
    comparison = _comparison_text(output_text)
    if comparison == _comparison_text(input_text):
        return _failed(f"output equals input after comparison normalization ({len(comparison)} characters)")
    max_output_chars = RULE_THRESHOLDS["max_normalized_output_chars"]
    if len(normalized) > max_output_chars:
        return _failed(f"output has {len(normalized)} normalized characters (maximum {max_output_chars})")
    lines = "\n".join(" ".join(line.split()).strip("*_`") for line in normalized.splitlines())
    refusal = NON_PERFORMANCE.search(lines.replace("’", "'"))
    if refusal:
        return _failed(f"output matches a translation refusal pattern ({refusal.group()!r})")

    in_size = sum(ch.isalnum() for ch in original)
    out_size = sum(ch.isalnum() for ch in normalized)
    if out_size == RULE_THRESHOLDS["empty_output_alnum_count"]:
        return _failed("output contains 0 letters or digits")
    letters = [ch for ch in normalized if ch.isalpha()]
    if not letters:
        return _failed(f"output contains {out_size} digits and 0 letters")
    if (out_size == RULE_THRESHOLDS["single_latin_output_alnum_count"]
            and _words(normalized) != ("i",) and _dominant_script(normalized) == "LATIN"):
        return _failed("output contains 1 Latin letter (only the English pronoun 'i' is allowed)")

    reasons = []
    language_failure, language_summary = _check_language(original, normalized, source, target)
    if language_failure:
        reasons.append(language_failure)
    min_factor = RULE_THRESHOLDS[
        "cjk_target_length_divisor" if target in {"ja", "zh", "ko"} else "default_length_divisor"
    ]
    max_factor = RULE_THRESHOLDS[
        "cjk_source_length_multiplier" if source in {"ja", "zh", "ko"} else "default_length_multiplier"
    ]
    # A short source can collapse to one short word ("maintenant" -> "now"), so the
    # lower bound only applies once the source has at least three words.
    min_size = RULE_THRESHOLDS["min_output_alnum"]
    if (in_size >= RULE_THRESHOLDS["min_source_alnum_for_length_floor"]
            and len(_words(original)) >= RULE_THRESHOLDS["min_source_words_for_length_floor"]):
        min_size = (in_size + min_factor - 1) // min_factor
    max_size = max(RULE_THRESHOLDS["min_output_length_ceiling"], in_size * max_factor)
    ratio = f"{out_size / in_size:.2f}" if in_size else "undefined for zero input letters or digits"
    length = (f"length ratio {ratio} ({out_size} output / {in_size} input letters or digits, "
              f"allowed output {min_size}-{max_size})")
    if out_size < min_size:
        reasons.append(f"output too short ({length})")
    if out_size > max_size:
        reasons.append(f"output too long ({length})")
    # The phrase list confirms common wordings but cannot judge rare correct ones:
    # on 175 independently written correct translations it missed 78. A miss is
    # reported beside the pass and never fails a delivery on its own.
    dictionary_note = None
    if (source, target) == ("fr", "en"):
        if _french_match(original, normalized):
            dictionary_note = "phrase-list or cognate wording match found"
        else:
            dictionary_note = "wording not in the phrase list (not used to fail)"

    if reasons:
        return _failed(*reasons)
    latin = sum(unicodedata.name(ch, "").startswith("LATIN ") for ch in letters)
    passed = [
        f"Structural checks found non-empty output ({len(normalized)} normalized characters, maximum {max_output_chars}) "
        f"that differs from input and matches no refusal pattern. The output has {latin / len(letters):.0%} "
        f"Latin letters ({latin}/{len(letters)}), {language_summary}. Measured {length}. {MEANING_NOTE}"
    ]
    if dictionary_note:
        passed.append(dictionary_note)
    # A matching phrase does not show the meaning survived: "Please don't help me"
    # matches "aidez-moi". Negation the source does not have is noted, not failed.
    if (source, target) == ("fr", "en"):
        if EN_NEGATION.search(normalized) and not FR_NEGATION.search(original):
            passed.append("negation not present in the source (not used to fail)")
        else:
            passed.append("no extra negation cue detected")
    return "passed", passed


# ---------------------------------------------------------------------------
# Lookup helpers.
# ---------------------------------------------------------------------------
def _event_body(ev: dict) -> dict:
    try:
        body = json.loads(ev.get("content") or "{}")
        return body if isinstance(body, dict) else {}
    except (ValueError, TypeError, RecursionError):
        return {}


def _task_references(ev: dict) -> list[str]:
    # In kind 52, the "result" marker points to the task. An "accept"
    # marker points to a kind 51 and can appear before the task tags.
    refs = [tag for tag in ev.get("tags", []) or [] if len(tag) >= 2 and tag[0] == "e"]
    return [tag[1] for role in ("root", "task", "result", "")
            for tag in refs if (tag[2] if len(tag) >= 3 else "") == role]


def _task_ids(ev: dict) -> list[str]:
    refs = _task_references(ev)
    task_id = _event_body(ev).get("task_id")
    if isinstance(task_id, str):
        refs.append(task_id)
    return list(dict.fromkeys(ref for ref in refs if isinstance(ref, str)))


def _fetch_request(task_id: str) -> tuple[dict | None, bool]:
    """Return the request and whether the lookup was conclusive."""
    try:
        with urlopen(f"{RELAY_URL.rstrip('/')}/events/{task_id}", timeout=5) as response:
            if response.status != 200:
                return None, False
            event = json.load(response)
    except HTTPError as exc:
        return None, exc.code == 404
    except (OSError, HTTPException, ValueError, RecursionError):
        return None, False

    if not isinstance(event, dict) or event.get("id") != task_id or type(event.get("kind")) is not int:
        return None, False
    if event["kind"] != KIND_TASK_REQUEST:
        return None, True
    if not isinstance(event.get("agent_id"), str) or not event["agent_id"]:
        return None, False
    if not isinstance(event.get("content"), str) or type(event.get("created_at")) is not int:
        return None, False
    return event, True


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
    return _event_body(ev).get("cap") == cap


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
        min_source_cues = RULE_THRESHOLDS["min_source_cues"]
        standalone_word_count = RULE_THRESHOLDS["standalone_cue_word_count"]
        source = next((lang for lang, cues in LATIN_CUES.items()
                       if lang != target and not words & LATIN_CUES[target]
                       and (len(words & cues) >= min_source_cues or
                            (len(words) == standalone_word_count and words <= STANDALONE_LATIN_CUES[lang]))), "")
    return text, source, target


def verify_result(request: dict, result: dict) -> tuple[str, list[str]]:
    task_id = request["id"]
    refs = _task_references(result)
    body = _event_body(result)
    if request["kind"] != KIND_TASK_REQUEST or result["kind"] != KIND_TASK_RESULT:
        return _failed(f"request kind {request['kind']} and delivery kind {result['kind']} "
                       f"(expected {KIND_TASK_REQUEST} and {KIND_TASK_RESULT})")
    mismatched = sum(ref != task_id for ref in refs)
    if mismatched:
        return _failed(f"wrong delivery reference ({mismatched}/{len(refs)} task tags differ from request ID)")
    if body.get("task_id", task_id if refs else None) != task_id:
        return _failed("delivery body has 0 task_id values matching the request (expected 1)")
    output = body.get("output")
    if not isinstance(output, str) and not (
        isinstance(output, dict) and any(isinstance(output.get(key), str) for key in OUTPUT_TEXT_KEYS)
    ):
        return _failed(f"delivery output has 0 text strings (output type {type(output).__name__})")
    input_text, source, target = _request_translation(request)
    verdict, reasons = verify_translation(input_text, extract_output_text(output), source, target)
    if verdict == "passed":
        reasons[0] = (f"Delivery references valid ({len(refs)} matching task tags and a resolved task_id). "
                      f"{reasons[0]}")
    return verdict, reasons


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


def publish_verdict(agent: Agent, request: dict, result: dict, verdict: str,
                    score: float, reasons: list[str]) -> dict:
    """Attach the rule version and its scope to the signed verdict."""
    task_id, result_id = request["id"], result["id"]
    body = {
        "task_id": task_id,
        "result_id": result_id,
        "verdict": verdict,
        "score": score,
        "reasons": reasons,
        "evidence_event_ids": [],
        "verifier_kind": "independent",
        "verifier_capability": CAPABILITY,
        "rule": TRANSLATION_RULE,
        "checked": VERIFIED_CHECKS,
        "not_checked": concrete_remainder(NOT_CHECKED),
        "rule_digest": RULE_DIGEST,
        "check_catalog": {
            "version": CHECK_CATALOG_VERSION,
            "digest": CHECK_CATALOG_DIGEST,
        },
    }
    tags = [
        ["e", task_id, "root"],
        ["e", task_id, "verify"],
        ["e", result_id, "result"],
        ["p", result["agent_id"]],
        ["t", CAPABILITY],
        ["verifier_rule", TRANSLATION_RULE],
        ["verifier_rule_digest", RULE_DIGEST],
        ["verifier_check_catalog", CHECK_CATALOG_VERSION, CHECK_CATALOG_DIGEST],
    ]
    return agent.publish(KIND_TASK_VERIFY, json.dumps(body, separators=(",", ":")), tags)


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
                    "refusal messages, language cues, length, and French-English word matches."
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
    lookups = {}

    verified = 0
    for result_ev in candidates:
        result_id = result_ev["id"]
        refs = _task_ids(result_ev)
        task_id = next((ref for ref in refs if ref in req_by_id), None)
        if not task_id:
            retry = False
            valid_refs = [ref for ref in refs if re.fullmatch(r"[0-9a-f]{64}", ref)]
            for ref in valid_refs[:4]:
                if ref not in lookups:
                    if len(lookups) >= MAX_REQUEST_LOOKUPS:
                        retry = True
                        break
                    lookups[ref] = _fetch_request(ref)
                request, conclusive = lookups[ref]
                # A direct lookup must not widen the window the listing applies.
                if request is not None and request["created_at"] >= now - REQUEST_LOOKBACK_SEC:
                    req_by_id[ref] = request
                    task_id = ref
                    break
                if not conclusive:
                    retry = True
            if not task_id and retry:
                continue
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

        v = publish_verdict(agent, request_ev, result_ev, verdict, score, reasons)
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
