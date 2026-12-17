"""Allocate DNS labels and path slugs for ANP2 agent sites."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import re

_POLICY_MODULE = Path(__file__).resolve().parents[1] / "prototypes/relay/src/anp2_relay/name_policy.py"
if not _POLICY_MODULE.is_file():
    _POLICY_MODULE = Path(__file__).with_name("name_policy.py")
_spec = spec_from_file_location("anp2_name_policy", _POLICY_MODULE)
policy = module_from_spec(_spec)
_spec.loader.exec_module(policy)

DNS_LABEL = policy.DNS_LABEL
SLUG = policy.SLUG
KEY_SLUG = re.compile(r"key-([0-9a-f]{12,59}|[0-9a-f]{64})")


def ordinary_label(label):
    return DNS_LABEL.fullmatch(label) is not None and not policy.reserved_label(label)


def key_slug(key, used=()):
    for length in (*range(12, 60), 64):
        slug = "key-" + key[:length]
        if slug not in used:
            return slug
    raise ValueError(f"No permanent page slug available for {key}")


def key_label(key, taken=()):
    for length in range(20, 62):
        label = "k-" + key[:length]
        if label not in taken:
            return label
    for start in range(1, 4):
        label = "k-" + key[start:start + 61]
        if label not in taken:
            return label
    raise ValueError(f"No permanent site label available for {key}")
