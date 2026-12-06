"""Pure translation checks from the ANP2 seed verifier."""

import re
import unicodedata
from collections import Counter

from .public_api import body

TARGET_CAP = "transform.text.demo"
KIND_TASK_REQUEST = 50
KIND_TASK_RESULT = 52


def extract_output_text(output) -> str:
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
def task_references(ev: dict) -> list[str]:
    # In kind 52, the "result" marker points to the task. An "accept"
    # marker points to a kind 51 and can appear before the task tags.
    refs = [tag for tag in ev.get("tags", []) or [] if len(tag) >= 2 and tag[0] == "e"]
    return [tag[1] for role in ("root", "task", "result", "")
            for tag in refs if (tag[2] if len(tag) >= 3 else "") == role]


def _request_translation(request: dict) -> tuple[str, str, str]:
    payload = body(request)
    raw_input = payload.get("input")
    details = raw_input if isinstance(raw_input, dict) else {}
    text = raw_input if isinstance(raw_input, str) else ""
    implied_source = ""
    if not isinstance(raw_input, str):
        for fields in (details, payload):
            for key in ("text", "ja", "fr", "content"):
                if isinstance(fields.get(key), str):
                    text = fields[key]
                    implied_source = key if key in {"ja", "fr"} else ""
                    break
            else:
                continue
            break

    def language(keys: tuple[str, ...], default: str) -> str:
        for fields in (details, payload):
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
    refs = task_references(result)
    payload = body(result)
    if request["kind"] != KIND_TASK_REQUEST or result["kind"] != KIND_TASK_RESULT:
        return "failed", ["wrong delivery reference: expected a kind 52 and its kind 50"]
    if any(ref != task_id for ref in refs):
        return "failed", ["wrong delivery reference: task tags do not match the request"]
    if payload.get("task_id", task_id if refs else None) != task_id:
        return "failed", ["wrong delivery reference: task_id does not match the request"]
    input_text, source, target = _request_translation(request)
    return verify_translation(input_text, extract_output_text(payload.get("output")), source, target)
