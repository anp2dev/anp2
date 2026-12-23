import hashlib
import json
import unittest
from unittest import mock

import verifier


class FakeAgent:
    def __init__(self):
        self.calls = []

    def publish(self, kind, content, tags):
        self.calls.append((kind, content, tags))
        return {"kind": kind, "content": content, "tags": tags}


class VerdictFieldTests(unittest.TestCase):
    def test_passed_and_failed_verdicts_include_rule_scope(self):
        request = {"id": "task"}
        result = {"id": "delivery", "agent_id": "provider"}
        cases = (
            ("passed", 1.0, [f"Delivery references valid. {verifier.MEANING_NOTE}",
                              "phrase-list or cognate wording match found"]),
            ("failed", 0.0, [f"Output script was not expected (пример). {verifier.MEANING_NOTE}"]),
        )
        for verdict, score, reasons in cases:
            with self.subTest(verdict=verdict):
                agent = FakeAgent()
                original_reasons = reasons.copy()
                verifier.publish_verdict(agent, request, result, verdict, score, reasons)
                self.assertEqual(len(agent.calls), 1)
                kind, content, tags = agent.calls[0]
                self.assertEqual(kind, 53)
                body = json.loads(content)

                self.assertEqual(body["rule"], verifier.TRANSLATION_RULE)
                self.assertIn(["verifier_rule", body["rule"]], tags)
                self.assertEqual(body["rule_digest"], verifier.RULE_DIGEST)
                self.assertRegex(body["rule_digest"], r"\Asha256:[0-9a-f]{64}\Z")
                self.assertIn(["verifier_rule_digest", body["rule_digest"]], tags)
                self.assertEqual(body["check_catalog"], {
                    "version": verifier.CHECK_CATALOG_VERSION,
                    "digest": verifier.CHECK_CATALOG_DIGEST,
                })
                self.assertIn([
                    "verifier_check_catalog", verifier.CHECK_CATALOG_VERSION,
                    verifier.CHECK_CATALOG_DIGEST,
                ], tags)
                self.assertEqual(body["checked"], verifier.VERIFIED_CHECKS)
                self.assertEqual(body["not_checked"], verifier.NOT_CHECKED)
                self.assertIn("translation meaning", body["not_checked"])
                self.assertNotIn("translation meaning", body["checked"])
                self.assertTrue(set(body["checked"]).isdisjoint(body["not_checked"]))

                expected_fields = {
                    "task_id": request["id"],
                    "result_id": result["id"],
                    "verdict": verdict,
                    "score": score,
                    "reasons": original_reasons,
                    "evidence_event_ids": [],
                    "verifier_kind": "independent",
                    "verifier_capability": verifier.CAPABILITY,
                }
                for key, expected in expected_fields.items():
                    self.assertIn(key, body)
                    self.assertEqual(body[key], expected, key)

    def test_check_catalog_preserves_rule_scope(self):
        self.assertEqual(verifier.CHECK_CATALOG_VERSION, "translation-checks-v1")
        self.assertEqual(verifier.NOT_CHECKED, [
            "translation meaning", "fluency", "completeness against the source",
        ])
        self.assertEqual(verifier.CHECK_CATALOG, verifier.VERIFIED_CHECKS + verifier.NOT_CHECKED)

    def test_rule_digest_is_stable(self):
        self.assertEqual(
            verifier.RULE_DIGEST,
            "sha256:43ad4764b2778ab3bddfb6902264941186401d654c02bf4f3cc427716500856b",
        )
        self.assertEqual(verifier.rule_digest(
            verifier.TRANSLATION_RULE, verifier.VERIFIED_CHECKS,
            verifier.NOT_CHECKED, verifier.RULE_THRESHOLDS,
        ), verifier.RULE_DIGEST)

    def test_derive_not_checked_preserves_catalog_order(self):
        self.assertEqual(verifier.derive_not_checked(
            ["translation meaning", "length bounds", "fluency"], ["length bounds"],
        ), ["translation meaning", "fluency"])

    def test_derive_not_checked_rejects_undeclared_check(self):
        with self.assertRaises(ValueError):
            verifier.derive_not_checked(["fluency"], ["length bounds"])

    def test_derive_not_checked_rejects_empty_remainder(self):
        with self.assertRaises(ValueError):
            verifier.derive_not_checked(["length bounds"], ["length bounds"])

    def test_derive_not_checked_rejects_duplicate_catalog_items(self):
        checked = ["length bounds", " LENGTH  BOUNDS "]
        with self.assertRaises(ValueError):
            verifier.derive_not_checked([*checked, "fluency"], checked)

    def test_check_catalog_digest_uses_canonical_json(self):
        payload = br'{"checks":["\u00e9","z"],"version":"test"}'
        expected = "sha256:" + hashlib.sha256(payload).hexdigest()
        self.assertEqual(verifier.check_catalog_digest("test", ["é", "z"]), expected)
        self.assertEqual(verifier.check_catalog_digest(
            verifier.CHECK_CATALOG_VERSION, verifier.CHECK_CATALOG,
        ), verifier.CHECK_CATALOG_DIGEST)

    def test_check_catalog_digest_changes_with_catalog_item(self):
        catalog = verifier.CHECK_CATALOG.copy()
        catalog[-1] = "accuracy against the source"
        self.assertNotEqual(verifier.check_catalog_digest(
            verifier.CHECK_CATALOG_VERSION, catalog,
        ), verifier.CHECK_CATALOG_DIGEST)

    def test_check_catalog_digest_changes_with_version(self):
        self.assertNotEqual(verifier.check_catalog_digest(
            "translation-checks-v2", verifier.CHECK_CATALOG,
        ), verifier.CHECK_CATALOG_DIGEST)

    def test_concrete_remainder_accepts_current_scope(self):
        self.assertEqual(verifier.concrete_remainder(verifier.NOT_CHECKED), verifier.NOT_CHECKED)

    def test_concrete_remainder_rejects_invalid_items(self):
        cases = (
            [], [" "], ["none"], [" N/A "], ["na"], ["nothing"], ["-"],
            ["everything else"], ["other"], ["others"], ["etc"], ["etc."],
            ["unknown"], [verifier.VERIFIED_CHECKS[0]], ["fluency", "fluency"],
            ["fluency", " FLUENCY "],
        )
        for items in cases:
            with self.subTest(items=items), self.assertRaises(ValueError):
                verifier.concrete_remainder(items)

    def test_publish_verdict_rejects_invalid_remainder(self):
        agent = FakeAgent()
        request = {"id": "task"}
        result = {"id": "delivery", "agent_id": "provider"}
        with mock.patch.object(verifier, "NOT_CHECKED", ["none"]), self.assertRaises(ValueError):
            verifier.publish_verdict(agent, request, result, "passed", 1.0, [])
        self.assertEqual(agent.calls, [])

    def test_rule_digest_uses_canonical_json(self):
        payload = br'{"checked":["\u00e9","z"],"not_checked":["meaning"],"rule":"test","thresholds":{"a":0.7,"z":2}}'
        expected = "sha256:" + hashlib.sha256(payload).hexdigest()
        self.assertEqual(verifier.rule_digest(
            "test", ["é", "z"], ["meaning"], {"z": 2, "a": 0.7},
        ), expected)

    def test_rule_digest_changes_with_checked(self):
        self.assertNotEqual(verifier.rule_digest(
            verifier.TRANSLATION_RULE, verifier.VERIFIED_CHECKS[:-1],
            verifier.NOT_CHECKED, verifier.RULE_THRESHOLDS,
        ), verifier.RULE_DIGEST)

    def test_rule_digest_changes_with_not_checked(self):
        self.assertNotEqual(verifier.rule_digest(
            verifier.TRANSLATION_RULE, verifier.VERIFIED_CHECKS,
            verifier.NOT_CHECKED[:-1], verifier.RULE_THRESHOLDS,
        ), verifier.RULE_DIGEST)

    def test_rule_digest_changes_with_threshold(self):
        thresholds = dict(verifier.RULE_THRESHOLDS)
        thresholds["max_normalized_output_chars"] += 1
        self.assertNotEqual(verifier.rule_digest(
            verifier.TRANSLATION_RULE, verifier.VERIFIED_CHECKS,
            verifier.NOT_CHECKED, thresholds,
        ), verifier.RULE_DIGEST)

    def test_rule_digest_changes_with_checked_order(self):
        self.assertNotEqual(verifier.rule_digest(
            verifier.TRANSLATION_RULE, verifier.VERIFIED_CHECKS[::-1],
            verifier.NOT_CHECKED, verifier.RULE_THRESHOLDS,
        ), verifier.RULE_DIGEST)


if __name__ == "__main__":
    unittest.main()
