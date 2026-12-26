"""Profile name normalization shared by the relay and agent page generator."""

from functools import lru_cache
import json
import os
from pathlib import Path
import re
import unicodedata

NON_LABEL = re.compile(r"[^a-z0-9]+")
TRAILING_DIGITS = re.compile(r"-?[0-9]+$")
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
SLUG = re.compile(r"(?:[a-z0-9-]{1,63}|key-[0-9a-f]{64})")
OWNER_KEY = re.compile(r"[0-9a-f]{64}")
# New profile names: ASCII letters, digits, space, hyphen, underscore and dot only.
NAME_CHARS = re.compile(r"[A-Za-z0-9 _.-]+")


@lru_cache(maxsize=4)
def _load_policy(path):
    policy = json.loads(Path(path).read_text(encoding="utf-8"))
    for field in ("exact", "prefixes", "hyphen_parts", "patterns_regex"):
        entries = policy.get(field) if isinstance(policy, dict) else None
        if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
            raise ValueError(f"Invalid reserved-label policy field: {field}")
    return (frozenset(policy["exact"]), tuple(policy["prefixes"]), frozenset(policy["hyphen_parts"]),
            tuple(re.compile(pattern) for pattern in policy["patterns_regex"]))


def load_policy():
    path = os.environ.get("ANP2_RESERVED_LABELS")
    if not path:
        raise RuntimeError("Set ANP2_RESERVED_LABELS to the private reserved-label policy file.")
    return _load_policy(path)


def site_registry_names(path):
    registry = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(registry, dict):
        raise ValueError("Invalid site ownership registry")
    for owner, entry in registry.items():
        slug = entry.get("slug") if isinstance(entry, dict) else None
        label = entry.get("label") if isinstance(entry, dict) else None
        if not (OWNER_KEY.fullmatch(owner) and isinstance(slug, str) and slug != "index"
                and SLUG.fullmatch(slug) and isinstance(label, str) and DNS_LABEL.fullmatch(label)):
            raise ValueError("Invalid site ownership registry entry")
        for name in {slug, label}:
            yield owner, name, collision_key(name)


def name_label(name):
    if not isinstance(name, str):
        return ""
    normalized = unicodedata.normalize("NFKC", name).casefold()
    return NON_LABEL.sub("-", normalized).strip("-")[:40].rstrip("-")


def profile_label(content):
    try:
        profile = json.loads(content)
    except (ValueError, RecursionError):
        return ""
    return name_label(profile.get("name")) if isinstance(profile, dict) else ""


def collision_key(label):
    return label.replace("-", "").rstrip("0123456789")


def own_default_name(name, agent_id):
    return name == "anp2-agent-" + agent_id[:8]


def reserved_label(label):
    exact, prefixes, parts, patterns = load_policy()
    compact = label.replace("-", "")
    for variant in {label, compact, TRAILING_DIGITS.sub("", label), collision_key(label)}:
        if (variant in exact or variant.startswith(prefixes)
                or not parts.isdisjoint(variant.split("-"))
                or any(pattern.search(variant) for pattern in patterns)):
            return True
    return False


class NameUnavailable(Exception):
    detail = "This name is not available. Choose another name."



class NameInvalid(Exception):
    detail = ("Use only ASCII letters (A-Z, a-z), digits, spaces, hyphens, underscores and dots in the name, "
              "with at least one letter or digit.")


def profile_name(content):
    try:
        profile = json.loads(content)
    except (ValueError, RecursionError):
        return None
    name = profile.get("name") if isinstance(profile, dict) else None
    return name if isinstance(name, str) and name.strip() else None


def ascii_name(name):
    return NAME_CHARS.fullmatch(name) is not None and NON_LABEL.sub("", name.lower()) != ""
