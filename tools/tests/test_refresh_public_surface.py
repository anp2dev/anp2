import argparse
import ast
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch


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


FULL_INTRO = b"# Extended reference\r\n\r\nRefreshed 2026-06-10 UTC.\r\n\r\n---\r\n\r\n"
FULL_DOC = b"## Guide\nSource: https://anp2.com/guide.md\n\n"
FULL_CARD = b"\n\n---\n\n## Agent card\nSource: https://anp2.com/.well-known/agent-card.json\n\n"
FULL_WRITING = "## Writing — deep dives\r\nCurated writing.\r\n\r\n- Final line".encode()
FULL_GUIDE = (b"Old guide\n\n---\n\n## Inside the guide\n\nText after the rule.\n\n"
              b"````markdown\n```\n\n---\n\n## Example\nSource: https://anp2.com/example.md\n\n"
              b"## Writing\nExample text\n````")
FULL_JSON = b'```json\n{"name": "Old card"}\n```'
FULL_ORIGINAL = FULL_INTRO + FULL_DOC + FULL_GUIDE + FULL_CARD + FULL_JSON + b"\n\n" + FULL_WRITING


class RecentChangesTests(unittest.TestCase):
    def test_skips_rejected_subjects_and_logs_only_the_hashes(self):
        log = ("aaaaaaa 2026-12-20 Add relay checkpoint\n"
               "0500e36 2026-12-19 Relay: human-readable conversation page\n"
               "bbbbbbb 2026-12-18 Add \u65e5\n"
               "ccccccc 2026-12-17 Keep older change\n")
        stderr = io.StringIO()
        with patch.object(refresh.subprocess, "check_output", return_value=log), redirect_stderr(stderr):
            changes = refresh.recent_changes(refresh.ROOT)
        self.assertEqual(changes, [
            {"date": "2026-12-20", "commit": "aaaaaaa", "summary": "Add relay checkpoint"},
            {"date": "2026-12-17", "commit": "ccccccc", "summary": "Keep older change"},
        ])
        self.assertEqual(stderr.getvalue(), "".join(f"relay changes: skipped {commit}: subject fails the text check\n"
                                                     for commit in ("0500e36", "bbbbbbb")))


class LlmsFullTests(unittest.TestCase):
    def test_refresh_preserves_framing_and_only_dates_a_change(self):
        guide = FULL_GUIDE.replace(b"Old guide", b"New guide for an operator")
        card = b'{"name": "New card"}'
        expected = (FULL_INTRO.replace(b"2026-06-10", b"2026-12-22") + FULL_DOC + guide + FULL_CARD
                    + FULL_JSON.replace(b'{"name": "Old card"}', card) + b"\n\n" + FULL_WRITING)
        with patch.object(refresh, "fetch", side_effect=[guide + b"\n", card, guide, card]) as fetch, \
                patch.object(refresh, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 22, tzinfo=timezone.utc)
            result = refresh.refresh_llms_full(FULL_ORIGINAL)
            self.assertEqual(result, expected)
            clock.now.return_value = datetime(2026, 12, 23, tzinfo=timezone.utc)
            self.assertEqual(refresh.refresh_llms_full(result), expected)
        self.assertEqual(fetch.call_args_list, [
            call(refresh.ORIGIN + "/guide.md"), call(refresh.ORIGIN + "/.well-known/agent-card.json"),
        ] * 2)

    def test_individual_fetch_failures_keep_the_old_document(self):
        for failure, message in ((OSError("offline"), "offline"), (b" \r\n", "empty response"),
                                 (b"\xff", "invalid start byte"), (b"\x00", "non-text bytes")):
            with self.subTest(failure=failure), patch.object(
                refresh, "fetch", side_effect=[failure, b'{"name": "New card"}'],
            ), redirect_stderr(io.StringIO()) as stderr:
                result = refresh.refresh_llms_full(FULL_ORIGINAL)
                self.assertIn(FULL_GUIDE + FULL_CARD, result)
                self.assertIn(b'```json\n{"name": "New card"}\n```', result)
                self.assertIn(f"kept {refresh.ORIGIN}/guide.md:", stderr.getvalue())
                self.assertIn(message, stderr.getvalue())
                self.assertEqual(len(stderr.getvalue().splitlines()), 1)

    def test_keeps_trailing_document_lines_and_supports_an_unfenced_card(self):
        card = b'{"name": "New card"}\n\n\n'
        original = FULL_ORIGINAL.replace(FULL_JSON + b"\n\n", b'{"name": "Old card"}\n')
        with patch.object(refresh, "fetch", side_effect=[FULL_GUIDE, card] * 2):
            result = refresh.refresh_llms_full(original)
            self.assertTrue(result.endswith(card + b"\n" + FULL_WRITING))
            self.assertEqual(refresh.refresh_llms_full(result), result)

    def test_section_record_follows_the_served_bytes(self):
        seeded = FULL_ORIGINAL.replace(
            b"Refreshed 2026-06-10 UTC.\r\n",
            b"Refreshed 2026-06-10 UTC.\r\n\r\nSection record. Not measured yet.\r\n", 1)
        self.assertNotEqual(seeded, FULL_ORIGINAL)
        served = {url: b"Served text for " + url.encode() + b"\n" for url, _, _ in
                  refresh.llms_full_sections(seeded.decode())[0]}
        served = {url: (b"{}\n" if url.endswith(".json") else body) for url, body in served.items()}
        with patch.object(refresh, "fetch", side_effect=lambda url: served[url]):
            first = refresh.refresh_llms_full(seeded)
            self.assertEqual(refresh.refresh_llms_full(first), first)
        for url, body in served.items():
            self.assertIn(f"- {url} source_sha256={hashlib.sha256(body).hexdigest()} ".encode(), first)
        self.assertNotIn(b"kept_since=20", first)

        # A failed fetch must be marked, and must never claim the unseen bytes.
        failing = next(iter(served))

        def broken(url):
            if url == failing:
                raise OSError("source unavailable")
            return served[url]

        with patch.object(refresh, "fetch", side_effect=broken), redirect_stderr(io.StringIO()):
            kept = refresh.refresh_llms_full(first)
            self.assertEqual(refresh.refresh_llms_full(kept), kept)
        self.assertEqual(kept.count(b"kept_since=20"), 1)
        row = next(line for line in kept.splitlines() if line.startswith(f"- {failing} ".encode()))
        self.assertIn(hashlib.sha256(served[failing]).hexdigest().encode(), row)
        self.assertIn(b"kept_since=20", row)
        with patch.object(refresh, "fetch", side_effect=lambda url: served[url]):
            self.assertNotIn(b"kept_since=20", refresh.refresh_llms_full(kept))

    def test_outside_origin_is_never_fetched(self):
        original = FULL_ORIGINAL.replace(b"https://anp2.com/guide.md", b"https://anp2.com.example/guide.md")
        with patch.object(refresh, "fetch", return_value=b'{"name": "Old card"}') as fetch, \
                redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(refresh.refresh_llms_full(original), original)
        fetch.assert_called_once_with(refresh.ORIGIN + "/.well-known/agent-card.json")
        self.assertIn("expected a Source URL", stderr.getvalue())
        response = io.BytesIO()
        with self.assertRaisesRegex(ValueError, "redirect leaves"):
            refresh.SameOriginRedirect().redirect_request(
                None, response, 302, "Found", {}, "http://anp2.com/guide.md",
            )
        self.assertTrue(response.closed)

    def test_rejects_source_layout_changes_and_disallowed_text(self):
        for replacement, message in (
            (b"New guide\n\n---\n\n## Another doc\nSource: https://anp2.com/extra.md\n\nText", "Source URLs"),
            (b"New guide \xe6\x97\xa5", "disallowed text"),
            (b"New guide " + b"Anpo" + b"ria", "disallowed text"),
        ):
            with self.subTest(message=message), patch.object(
                refresh, "fetch", side_effect=[replacement, b'{"name": "Old card"}'],
            ), self.assertRaisesRegex(ValueError, message):
                refresh.refresh_llms_full(FULL_ORIGINAL)

    def test_refuses_to_hide_the_writing_section_inside_a_fence(self):
        original = FULL_ORIGINAL.replace(FULL_JSON, b'{"name": "Old card"}')
        for card, message in (
            (b'```json\n{"name": "New card"}', "missing Writing section"),
            (b'{"name": "New card"}\n\n## Writing\nInserted text\n\n```', "Writing section changed"),
        ):
            with self.subTest(message=message), patch.object(refresh, "fetch", side_effect=[FULL_GUIDE, card]), \
                    self.assertRaisesRegex(ValueError, message):
                refresh.refresh_llms_full(original)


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
                refresh.LLMS_FULL: FULL_ORIGINAL,
            }
            for path, content in originals.items():
                (site / path).write_bytes(content)
            responses = {
                refresh.LIVE_OPENAPI: refresh.json_bytes(live),
                refresh.ORIGIN + "/guide.md": FULL_GUIDE.replace(b"Old guide", b"New guide"),
            }

            def fetch(url):
                if url == refresh.ORIGIN + "/.well-known/agent-card.json":
                    raise OSError("agent card fixture unavailable")
                return responses[url]

            with patch.object(refresh, "ROOT", root), patch.object(
                refresh, "fetch", side_effect=fetch,
            ), patch.object(refresh, "recent_changes", return_value=history):
                output = io.StringIO()
                with redirect_stdout(output), redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(refresh.main(["--check"]), 1)
                    for path in refresh.FILES:
                        self.assertIn(f"Would update site/{path}", output.getvalue())
                        self.assertEqual(refresh.read_optional(site / path), originals.get(path))
                    self.assertEqual(refresh.main([]), 0)
                    saved = {path: (site / path).read_bytes() for path in refresh.FILES}
                    self.assertEqual(refresh.main([]), 0)
                    self.assertEqual(refresh.main(["--check"]), 0)
                self.assertIn("agent card fixture unavailable", stderr.getvalue())
            self.assertEqual(saved, {path: (site / path).read_bytes() for path in refresh.FILES})
            self.assertEqual(json.loads(saved[refresh.CHANGES]), history)
            self.assertLess(len(saved[refresh.CAPABILITIES]), 4096)
            self.assertIn(b"GET /api/checkpoint/{day}", saved[refresh.CAPABILITIES])
            self.assertIn(b"New guide", saved[refresh.LLMS_FULL])
            self.assertIn(FULL_JSON, saved[refresh.LLMS_FULL])

    def test_deploy_failure_alerts_once_and_preserves_exit_code(self):
        for alert_failure in (None, subprocess.TimeoutExpired("test-notifier", 60)):
            with self.subTest(alert_failure=alert_failure):
                local = {path: FULL_ORIGINAL for path in refresh.FILES}
                args = argparse.Namespace(check=False, deploy=True)
                alert = Mock(side_effect=alert_failure)
                with patch.object(refresh.argparse.ArgumentParser, "parse_args", return_value=args), \
                        patch.object(refresh, "read_optional", side_effect=local.values()), \
                        patch.object(refresh, "fetch", return_value=b"{}"), \
                        patch.object(refresh, "recent_changes", return_value=[]), \
                        patch.object(refresh, "build_outputs", return_value=(local.copy(), "")), \
                        patch.object(refresh, "refresh_llms_full", return_value=FULL_ORIGINAL), \
                        patch.object(refresh, "deploy", side_effect=ValueError("simulated failure")) as deploy, \
                        redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(refresh.main([], alert=alert), 2)
                deploy.assert_called_once_with(refresh.ROOT, local, local, "")
                alert.assert_called_once()
                self.assertIn("simulated failure", stderr.getvalue())
                self.assertEqual("could not be delivered" in stderr.getvalue(), alert_failure is not None)

    def test_malformed_bundle_still_deploys_the_other_files(self):
        alert = Mock()
        local = {path: FULL_ORIGINAL for path in refresh.FILES}
        with patch.object(refresh, "read_optional", side_effect=lambda path: FULL_ORIGINAL), \
                patch.object(refresh, "fetch", return_value=b"{}"), \
                patch.object(refresh, "recent_changes", return_value=[]), \
                patch.object(refresh, "build_outputs", return_value=(local.copy(), "")), \
                patch.object(refresh, "refresh_llms_full", side_effect=ValueError("bad bundle")), \
                patch.object(refresh, "deploy") as deploy, redirect_stderr(io.StringIO()):
            self.assertEqual(refresh.main(["--deploy"], alert=alert), 2)
        deploy.assert_called_once()
        alert.assert_called_once()

    def test_deploy_accepts_a_live_file_equal_to_the_repository_copy(self):
        baseline = {"local_sha256": refresh.checksum(b"old"), "live_sha256": refresh.checksum(b"old")}
        self.assertEqual(refresh.deploy_content(
            refresh.LLMS_FULL, b"synced", b"wanted", b"synced", baseline, ""), b"wanted")

    def test_check_failure_does_not_alert(self):
        alert = Mock()
        with patch.object(refresh, "read_optional", return_value=None), redirect_stderr(io.StringIO()):
            self.assertEqual(refresh.main(["--check"], alert=alert), 2)
        alert.assert_not_called()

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
        for path in (refresh.OPENAPI, refresh.LLMS_FULL):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "no AUTO block"):
                refresh.deploy_content(path, b"old", b"new", b"edited", {}, "")


if __name__ == "__main__":
    unittest.main()
