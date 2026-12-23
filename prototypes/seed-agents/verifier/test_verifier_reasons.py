import json
import unittest
from unittest.mock import Mock

import verifier


class VerifierReasonTests(unittest.TestCase):
    def test_short_source_may_collapse_to_one_short_word(self):
        for source, output in (("maintenant", "now"), ("Malheureusement", "sadly")):
            with self.subTest(source=source):
                verdict, reasons = verifier.verify_translation(source, output)
                self.assertEqual(verdict, "passed", reasons)

    def test_long_source_still_rejects_a_stub(self):
        verdict, reasons = verifier.verify_translation(
            "Le chat dort sur le canap\u00e9 pr\u00e8s de la fen\u00eatre", "Cat")
        self.assertEqual(verdict, "failed")
        self.assertIn("output too short", " ".join(reasons))

    def test_pass_reports_measured_checks(self):
        verdict, reasons = verifier.verify_translation("Le chat", "The cat")
        self.assertEqual(verdict, "passed")
        explanation = " ".join(reasons)
        for text in (
            "non-empty output (7 normalized characters, maximum 2000)",
            "differs from input", "no refusal pattern", "100% Latin letters (6/6)",
            "dominant output script LATIN", "0 fr and 1 en distinct word cues",
            "length ratio 1.00 (6 output / 6 input letters or digits, allowed output 1-24)",
            "phrase-list or cognate wording match found", "Translation meaning not checked",
        ):
            self.assertIn(text, explanation)

    def test_pass_reports_optional_cues_without_changing_the_verdict(self):
        for source, output, note in (
            ("Le chat", "The dog", "wording not in the phrase list (not used to fail)"),
            ("Aidez-moi", "Please don't help me", "negation not present in the source (not used to fail)"),
        ):
            with self.subTest(output=output):
                verdict, reasons = verifier.verify_translation(source, output)
                self.assertEqual(verdict, "passed")
                self.assertIn(note, reasons)
                self.assertIn("Translation meaning not checked", reasons[0])

    def test_fail_reports_failed_check_and_value(self):
        cases = (
            ("Bonjour", " \u200b ", "0 normalized characters after trimming"),
            ("Bonjour", "BONJOUR!", "comparison normalization (7 characters)"),
            ("Bonjour", "a" * 2001, "2001 normalized characters (maximum 2000)"),
            ("Bonjour", "[translate: unsupported input]", "refusal pattern"),
            ("Bonjour", "123", "3 digits and 0 letters"),
            ("Bonjour", "!!!", "0 letters or digits"),
            ("Bonjour", "X", "1 Latin letter"),
            ("Bonjour", "Привет", "dominant output script CYRILLIC"),
            ("Bonsoir", "bonjour à vous", "2 fr and 0 en distinct word cues"),
            ("Bonjour tout le monde", "hi", "length ratio 0.11 (2 output / 18 input"),
            ("Bonjour", "many words " * 4, "length ratio 5.14 (36 output / 7 input"),
        )
        for source, output, detail in cases:
            with self.subTest(output=output[:32]):
                verdict, reasons = verifier.verify_translation(source, output)
                self.assertEqual(verdict, "failed")
                self.assertIn(detail, " ".join(reasons))
                self.assertIn("Translation meaning not checked", reasons[0])

    def test_delivery_reference_fail_is_specific(self):
        request = {"id": "task", "kind": 50}
        result = {"kind": 52, "tags": [["e", "task", "root"], ["e", "other", "result"]]}
        verdict, reasons = verifier.verify_result(request, result)
        self.assertEqual(verdict, "failed")
        self.assertIn("1/2 task tags differ from request ID", " ".join(reasons))
        self.assertIn("Translation meaning not checked", reasons[0])

    def test_kind_53_changes_only_reasons(self):
        request = {"kind": 50, "id": "task", "content": json.dumps({"input": "Le chat", "src_lang": "fr"})}
        tags = [["e", "task", "root"], ["e", "task", "result"], ["e", "accept", "accept"]]
        for output, expected in (("The cat", "passed"), ("", "failed")):
            with self.subTest(expected=expected):
                result = {"kind": 52, "id": "delivery", "agent_id": "provider", "tags": tags,
                          "content": json.dumps({"task_id": "task", "output": {"text": output}})}
                verdict, reasons = verifier.verify_result(request, result)
                score = 1.0 if verdict == "passed" else 0.0
                agent = Mock()
                verifier.publish_verdict(agent, request, result, verdict, score, reasons)
                kind, content, published_tags = agent.publish.call_args.args
                self.assertEqual(kind, 53)
                self.assertEqual(published_tags, [
                    ["e", "task", "root"], ["e", "task", "verify"], ["e", "delivery", "result"],
                    ["p", "provider"], ["t", "verify.result.basic"],
                    ["verifier_rule", "translation-plausibility-v2"],
                    ["verifier_rule_digest", verifier.RULE_DIGEST],
                    ["verifier_check_catalog", "translation-checks-v1", verifier.CHECK_CATALOG_DIGEST],
                ])
                body = json.loads(content)
                self.assertEqual(body.pop("reasons"), reasons)
                self.assertIn("Translation meaning not checked", reasons[0])
                self.assertEqual(body, {
                    "task_id": "task", "result_id": "delivery", "verdict": expected,
                    "score": 1.0 if expected == "passed" else 0.0,
                    "evidence_event_ids": [], "verifier_kind": "independent",
                    "verifier_capability": "verify.result.basic",
                    "rule": "translation-plausibility-v2",
                    "checked": verifier.VERIFIED_CHECKS,
                    "not_checked": verifier.NOT_CHECKED,
                    "rule_digest": verifier.RULE_DIGEST,
                    "check_catalog": {"version": "translation-checks-v1",
                                      "digest": verifier.CHECK_CATALOG_DIGEST},
                })


if __name__ == "__main__":
    unittest.main()
