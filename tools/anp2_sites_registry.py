#!/usr/bin/env python3
"""Export the existing ANP2 agent index as a permanent site registry and D1 import."""

import argparse
import json
from pathlib import Path
from urllib.request import urlopen

if __package__:
    from . import agent_pages as pages
else:
    import agent_pages as pages


def import_index(entries, registry, excluded=()):
    if not isinstance(entries, list) or not entries:
        raise ValueError("Expected a nonempty agent index")
    return pages.import_site_entries(entries, registry, excluded)


def registry_sql(registry):
    rows = ["-- Import all permanent mappings. A conflicting binding aborts the import."]
    for key, row in sorted(registry.items()):
        rows.append(f"INSERT INTO sites(label,owner,slug) VALUES ('{row['label']}','{key}','{row['slug']}') "
                    "ON CONFLICT(label) DO UPDATE SET slug=excluded.slug "
                    "WHERE sites.owner<>excluded.owner OR sites.slug<>excluded.slug;")
    return "\n".join(rows) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, help="Use a saved copy of /a/index.json")
    parser.add_argument("--pages-root", type=Path, help="Read the generator's existing registry, including retired labels")
    parser.add_argument("--exclude-keys", type=Path, help="Use the same exclusion list as agent_pages.py")
    parser.add_argument("--registry", type=Path, required=True, help="Output registry for the generator")
    parser.add_argument("--sql", type=Path, required=True, help="Output import for Wrangler D1 execute")
    args = parser.parse_args()
    if args.index:
        with args.index.open(encoding="utf-8") as stream:
            entries = json.load(stream)
    else:
        with urlopen("https://anp2.com/a/index.json", timeout=30) as stream:
            entries = json.load(stream)
    excluded = pages.read_excluded_keys(args.exclude_keys)
    registry = import_index(entries, pages.site_registry(args.pages_root, excluded) if args.pages_root else {}, excluded)
    pages.write_atomic(args.registry, pages.render_json(registry), durable=True, mode=0o600)
    pages.write_atomic(args.sql, registry_sql(registry))
    print(f"Exported {len(registry)} permanent agent site mappings")


if __name__ == "__main__":
    main()
