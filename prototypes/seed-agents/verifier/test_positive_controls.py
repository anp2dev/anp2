"""Correct fr->en answers written without the phrase list, by a different model.

Run on every change to the checker: a rise in false rejects shows up here as a
count before it reaches real deliveries.
"""
import json
import unittest
from pathlib import Path

import verifier

CONTROLS = Path(__file__).with_name("positive_controls_fr_en.json")
# The only expected reject: "AI" for "l'intelligence artificielle" is 2 letters.
EXPECTED_FAILS = {("l'intelligence artificielle", "AI")}


class PositiveControlTests(unittest.TestCase):
    def test_foreign_correct_answers_pass(self):
        controls = json.loads(CONTROLS.read_text())
        fails = {(source, answer) for source, answers in controls.items() for answer in answers
                 if verifier.verify_translation(source, answer)[0] != "passed"}
        self.assertEqual(sum(map(len, controls.values())), 175)
        self.assertEqual(fails, EXPECTED_FAILS)


if __name__ == "__main__":
    unittest.main()
