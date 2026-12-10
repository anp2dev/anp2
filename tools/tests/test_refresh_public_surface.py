import ast
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import refresh_public_surface as refresh


def fixture():
    curated = {
        "openapi": "3.1.0",
        "info": {"title": "Curated relay", "version": "1.0"},
        "servers": [{"url": "https://anp2.com"}],
        "paths": {
            "/api/events": {
                "get": {
                    "summary": "Read signed events",
                    "description": "Curated event description",
                    "parameters": [{"name": "limit", "in": "query", "description": "Page size"}],
                    "responses": {"200": {
                        "description": "Event page",
                        "content": {"application/json": {"example": [{"kind": 1}]}},
                    }},
                },
                "delete": {"summary": "A retired method"},
            },
            "/api/retired": {"get": {"summary": "A retired route"}},
        },
    }
    live = {
        "openapi": "3.1.0",
        "info": {"title": "Generated relay"},
        "paths": {
            "/events": {"get": {
                "summary": "Fetch",
                "description": "Generated event description",
                "parameters": [
                    {"name": "limit", "in": "query", "schema": {"type": "integer", "maximum": 100}},
                    {"name": "kind", "in": "query", "schema": {"type": "integer"}},
                ],
                "responses": {"200": {
                    "description": "Success",
                    "content": {"application/json": {"schema": {"type": "array"}}},
                }},
            }},
            "/api/events": {"get": {"summary": "Alias"}},
            "/checkpoint/{day}": {"get": {
                "summary": "Day Checkpoint",
                "parameters": [{"name": "day", "in": "path", "required": True}],
                "responses": {"200": {"description": "Success", "content": {
                    "application/json": {"schema": {"$ref": "#/components/schemas/Checkpoint"}},
                }}},
            }},
        },
        "components": {"schemas": {"Checkpoint": {"type": "object"}}},
    }
    return curated, live


class BlockTests(unittest.TestCase):
    def test_replacement_preserves_every_byte_outside_markers(self):
        prefix = "Curated human notes\r\n\r\n" + refresh.START
        suffix = refresh.END + "\r\n\r\nAn unchanged final line without a newline"
        original = prefix + "\r\nOld generated text\r\n" + suffix
        result = refresh.replace_block(original, "New\nlines", "## Governance")
        self.assertEqual(result, prefix + "\r\nNew\r\nlines\r\n" + suffix)
        self.assertEqual(
            refresh.replace_block(result, "New\nlines", "## Governance"), result,
        )

    def test_initial_insertion_and_malformed_markers(self):
        original = "Initial notes\n\n## Governance\nCurated text"
        result = refresh.replace_block(original, "List", "## Governance")
        block = f"{refresh.START}\nList\n{refresh.END}\n"
        self.assertEqual(result.replace(block, ""), original)
        invalid = [
            refresh.START + "\nUnrelated text",
            f"{refresh.END}\n{refresh.START}",
            f"{refresh.START}\n{refresh.END}\n{refresh.START}\n{refresh.END}",
            f"Inline {refresh.START}\n{refresh.END}",
        ]
        for text in invalid:
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "AUTO"):
                refresh.replace_block(text, "New text", "## Governance")


class ValidationTests(unittest.TestCase):
    def test_forbidden_words_and_japanese(self):
        for text in ("a human", "an OPERATOR-issued change", "Foun" + "der.", "Anpo" + "ria", "\u65e5", "\u3042", "\uff76"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "disallowed text"):
                refresh.validate_text(text, "fixture")
        refresh.validate_text("An API consumed by agents; humanize is a different word.", "fixture")
        with self.assertRaisesRegex(ValueError, "disallowed text"):
            refresh.validate_json(br'{"sample": "\u65e5"}', "fixture")

    def test_python_39_syntax(self):
        ast.parse(Path(refresh.__file__).read_text(encoding="utf-8"), feature_version=(3, 9))


class OpenAPITests(unittest.TestCase):
    def test_merge_retains_curated_docs_and_tracks_live_routes(self):
        curated, live = fixture()
        merged = refresh.merge_openapi(curated, live)
        self.assertEqual(merged["info"], curated["info"])
        self.assertEqual(merged["servers"], curated["servers"])
        self.assertEqual(set(merged["paths"]), {"/api/events", "/api/checkpoint/{day}"})
        methods = merged["paths"]["/api/events"]
        self.assertEqual(set(methods), {"get"})
        operation = methods["get"]
        self.assertEqual(operation["summary"], "Read signed events")
        self.assertEqual(operation["description"], "Curated event description")
        self.assertEqual(operation["parameters"], [
            {"name": "limit", "in": "query", "description": "Page size",
             "schema": {"type": "integer", "maximum": 100}},
            {"name": "kind", "in": "query", "schema": {"type": "integer"}},
        ])
        self.assertEqual(operation["responses"]["200"]["content"]["application/json"]["example"],
                         [{"kind": 1}])
        self.assertEqual(merged["paths"]["/api/checkpoint/{day}"], live["paths"]["/checkpoint/{day}"])
        self.assertIn("Checkpoint", merged["components"]["schemas"])
        self.assertEqual(refresh.merge_openapi(merged, live), merged)

    def test_keeps_api_prefix_in_the_server_when_already_there(self):
        curated, live = fixture()
        curated["servers"] = [{"url": "https://anp2.com/api"}]
        curated["paths"]["/events"] = curated["paths"].pop("/api/events")
        merged = refresh.merge_openapi(curated, live)
        self.assertEqual(merged["servers"], curated["servers"])
        self.assertEqual(set(merged["paths"]), {"/events", "/checkpoint/{day}"})
        self.assertEqual(len(refresh.endpoint_groups(merged)["Read"]), 1)


class RefreshTests(unittest.TestCase):
    def test_idempotence_and_check_exit_status(self):
        curated, live = fixture()
        history = [{"date": "2026-12-10", "commit": "abcd123", "summary": "Add checkpoints"}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            site = root / "site"
            (site / ".well-known").mkdir(parents=True)
            originals = {
                refresh.OPENAPI: refresh.json_bytes(curated),
                "llms.txt": b"# Original\n\n## Governance\n",
                "skill.md": b"# Original\n\n## 8. Read the network\n",
            }
            for path, content in originals.items():
                (site / path).write_bytes(content)
            with patch.object(refresh, "ROOT", root), patch.object(
                refresh, "fetch", return_value=refresh.json_bytes(live),
            ), patch.object(refresh, "recent_changes", return_value=history):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(refresh.main(["--check"]), 1)
                    for path in refresh.FILES:
                        self.assertIn(f"Would update site/{path}", output.getvalue())
                        self.assertEqual(refresh.read_optional(site / path), originals.get(path))
                    self.assertEqual(refresh.main([]), 0)
                    saved = {path: (site / path).read_bytes() for path in refresh.FILES}
                    self.assertEqual(refresh.main([]), 0)
                    self.assertEqual(refresh.main(["--check"]), 0)
            self.assertEqual(saved, {path: (site / path).read_bytes() for path in refresh.FILES})
            self.assertEqual(json.loads(saved[refresh.CHANGES]), history)
            self.assertLess(len(saved[refresh.CAPABILITIES]), 4096)
            self.assertIn(b"GET /api/checkpoint/{day}", saved[refresh.CAPABILITIES])

    def test_deploy_preserves_live_edits_across_updates(self):
        path = "llms.txt"
        anchor = refresh.MARKDOWN_ANCHORS[path]
        local = refresh.replace_block(f"Local notes\n{anchor}\n", "Old", anchor).encode()
        live = local.replace(b"Local notes", b"Updated live notes")
        wanted = local.replace(b"Old", b"New")
        with redirect_stdout(io.StringIO()):
            merged = refresh.deploy_content(path, local, wanted, live, {}, "New")
            baseline = {"local_sha256": refresh.checksum(wanted), "live_sha256": refresh.checksum(merged)}
            next_merge = refresh.deploy_content(path, wanted, wanted.replace(b"New", b"Later"),
                                                merged, baseline, "Later")
        self.assertEqual(merged, live.replace(b"Old", b"New"))
        self.assertEqual(next_merge, live.replace(b"Old", b"Later"))

    def test_deploy_refuses_unmergeable_drift(self):
        with self.assertRaisesRegex(ValueError, "no AUTO block"):
            refresh.deploy_content(refresh.OPENAPI, b"old", b"new", b"edited", {}, "")


if __name__ == "__main__":
    unittest.main()
