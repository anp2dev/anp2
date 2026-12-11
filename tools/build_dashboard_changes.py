#!/usr/bin/env python3
"""Build the public dashboard changelog from the proposal log."""

import json
import re
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "internal/env/proposals.jsonl"
# Served from the main site: any path starting with /dashboard answers with the dashboard page.
OUTPUT = ROOT / "site/suggestions-adopted.json"
CJK_NAMES = ("CJK", "HIRAGANA", "KATAKANA", "HANGUL", "BOPOMOFO", "IDEOGRAPHIC")
PAREN_SUFFIX = re.compile(r"\s*(?:\([^()]*\)\s*)+$")
PUBLIC_CHANGE = re.compile(r"^[0-9a-f]{7,40}\b")
LONG_HEX = re.compile(r"\b(?:0x)?([a-f0-9]{16,})\b", re.IGNORECASE)


def contains_cjk(text):
    return any(
        not char.isascii() and unicodedata.name(char, "").startswith(CJK_NAMES)
        for char in text
    )


def proposal_date(seen_at, today):
    if seen_at:
        try:
            return date.fromisoformat(seen_at[:10]).isoformat()
        except (TypeError, ValueError):
            pass
    return today


def main():
    now = datetime.now(timezone.utc)
    latest = {}
    with SOURCE.open(encoding="utf-8") as source:
        for line_number, line in enumerate(source, 1):
            if line.strip():
                entry = json.loads(line)
                if "id" not in entry:
                    continue
                latest[entry["id"]] = (line_number, entry)

    changes = []
    for line_number, entry in latest.values():
        if entry.get("status") != "adopted":
            continue
        # Only changes that shipped in this repository are public; internal tooling stays out.
        if not PUBLIC_CHANGE.match(entry.get("change") or ""):
            continue
        author = entry.get("from") or ""
        summary = entry.get("summary") or ""
        if contains_cjk(author + summary):
            continue
        author = LONG_HEX.sub(lambda match: match[1][:8], PAREN_SUFFIX.sub("", author)).strip()
        changes.append((line_number, {
            "date": proposal_date(entry.get("seen_at"), now.date().isoformat()),
            "from": author,
            "summary": " ".join(summary.split())[:160].rstrip(),
        }))

    changes.sort(key=lambda item: (item[1]["date"], item[0]), reverse=True)
    payload = {
        "generated_at": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "changes": [change for _, change in changes[:30]],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(payload['changes'])} adopted changes to {OUTPUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
