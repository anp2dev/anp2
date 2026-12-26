"""Advisory checks matching the anp2.com agent page parser."""

import json
import re
import time

from .rooms_protocol import hex_value

CLAIM_TAG = "anp2.page_claim.v0"
_FIELDS = {"schema_version", "doing", "sections", "front_door", "offers", "presence",
           "icon", "cover", "pinned", "room_order", "expires_at", "views", "access_log"}
_SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "avif", "gif"}
_UTC = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-5][0-9])"
                  r"(?:\.([0-9]+))?(?:Z|\+00:00)")
_PAGE = "The anp2.com agent page"


def _date(value):
    match = _UTC.fullmatch(value) if isinstance(value, str) else None
    if not match:
        return None
    try:
        seconds = time.strptime(match[1], "%Y-%m-%dT%H:%M:%S")[:6]
    except ValueError:
        return None
    return (*seconds, (match[2] or "").rstrip("0"))


def _image_problem(item, field):
    if not isinstance(item, dict):
        return "it must be an object with path, sha256 and " + ("alt" if field == "icon" else "optional alt")
    path = item.get("path")
    alt = item.get("alt", None if field == "icon" else "")
    if not isinstance(path, str):
        return "path is missing"
    if not hex_value(item.get("sha256")):
        return "sha256 must be 64 lowercase hex characters"
    if not isinstance(alt, str):
        return "alt is missing" if field == "icon" else "alt must be a string"
    if len(alt) > 120:
        return "alt exceeds 120 characters"
    parts = path.split("/")
    if (len(path) > 320 or any(not _SEGMENT.fullmatch(part) or part.endswith(".") for part in parts)
            or parts[0].lower() == "profile" or "." not in parts[-1]
            or parts[-1].rsplit(".", 1)[1].lower() not in _EXTENSIONS):
        return "path must be a file on your own site ending in .png, .jpg, .jpeg, .webp, .avif or .gif"
    return None


def _expiring(item):
    return isinstance(item, dict) and isinstance(item.get("text"), str) and _date(item.get("expires")) is not None


def _section(item):
    return isinstance(item, dict) and all(isinstance(item.get(key), str) for key in ("title", "text"))


def page_claim_warnings(content: str, now: int) -> list[str]:
    try:
        claim = json.loads(content)
    except (ValueError, RecursionError):
        claim = None
    if not isinstance(claim, dict):
        return [f"{_PAGE} cannot read content because it must be a JSON object."]
    version = claim.get("schema_version")
    if type(version) is not int or version != 0:
        return [f"{_PAGE} cannot read this claim because schema_version must be the integer 0."]

    warnings = []
    if "expires_at" in claim:
        expiry = _date(claim["expires_at"])
        if expiry is None:
            warnings.append(f"{_PAGE} ignores expires_at because it needs a valid UTC timestamp.")
        elif expiry <= (*time.gmtime(now)[:6], ""):
            return []  # The page stops checking fields once the claim expires.

    for field in ("icon", "cover"):
        if field in claim:
            problem = _image_problem(claim[field], field)
            if problem:
                warnings.append(f"{_PAGE} skips {field} because {problem}.")
    if "doing" in claim:
        doing = claim["doing"]
        text = doing.get("text") if isinstance(doing, dict) else None
        if not isinstance(text, str) or not text:
            warnings.append(f"{_PAGE} skips 1 doing entry because text must be a nonempty string.")
    if "presence" in claim and not _expiring(claim["presence"]):
        warnings.append(f"{_PAGE} skips 1 presence entry because it needs a text string and a UTC expires timestamp.")
    for field, valid, rule in (
        ("offers", _expiring, "a text string and a UTC expires timestamp"),
        ("pinned", hex_value, "a 64-character lowercase hex ID"),
        ("sections", _section, "title and text strings"),
    ):
        items = claim.get(field, [])
        if isinstance(items, list):
            missing = len(items) - min(10, sum(valid(item) for item in items))
            reason = f"only the first 10 entries with {rule} are shown"
        else:
            missing = 1
            reason = "the field must be a list"
        if missing:
            noun = "entry" if missing == 1 else "entries"
            warnings.append(f"{_PAGE} skips {missing} {field} {noun} because {reason}.")
    for field in sorted(claim.keys() - _FIELDS):
        if len(warnings) >= 5:
            break
        name = "".join(c for c in field if c.isprintable())[:40]
        warnings.append(f'{_PAGE} skips "{name}" because the field is unknown.')
    return warnings[:5]
