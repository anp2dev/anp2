"""Append catalog versions in order. Record removals in retired_checks.json."""
import json
import unittest
from datetime import date
from pathlib import Path

import verifier


def snapshot(version, checks):
    return {"version": version, "checks": checks,
            "digest": verifier.check_catalog_digest(version, checks)}


class CatalogHistoryTests(unittest.TestCase):
    def assert_history(self, history, retired, current):
        self.assertTrue(history, "Missing catalog history")
        self.assertIsInstance(retired, list)
        documented = set()
        for record in retired:
            self.assertTrue(record["check"].strip())
            self.assertTrue(record["reason"].strip())
            day = record["retired_on"]
            self.assertEqual(date.fromisoformat(day).isoformat(), day)
            documented.add(record["check"])

        versions = set()
        previous = set()
        for entry in history:
            version, checks = entry["version"], entry["checks"]
            self.assertNotIn(version, versions)
            versions.add(version)
            self.assertEqual(entry["digest"], verifier.check_catalog_digest(version, checks))
            missing = previous.difference(checks, documented)
            self.assertFalse(missing, f"Undocumented removals in {version}: {sorted(missing)}")
            previous = set(checks)
        self.assertEqual(history[-1], current, "Current catalog differs from history")

    def test_current_catalog(self):
        history = json.loads(Path(__file__).with_name("check_catalog_history.json").read_text())
        retired = json.loads(Path(__file__).with_name("retired_checks.json").read_text())
        self.assert_history(history, retired, {
            "version": verifier.CHECK_CATALOG_VERSION,
            "checks": verifier.CHECK_CATALOG,
            "digest": verifier.CHECK_CATALOG_DIGEST,
        })

    def test_same_version_edit_fails(self):
        original = snapshot("v1", ["length", "fluency"])
        edited = snapshot("v1", ["fluency", "length"])
        with self.assertRaisesRegex(AssertionError, "Current catalog differs"):
            self.assert_history([original], [], edited)
        with self.assertRaises(AssertionError):
            self.assert_history([original, edited], [], edited)

    def test_removal_requires_a_record(self):
        history = [snapshot("v1", ["length", "fluency"]), snapshot("v2", ["length"])]
        with self.assertRaisesRegex(AssertionError, "Undocumented removals.*fluency"):
            self.assert_history(history, [], history[-1])
        retired = [{"check": "fluency", "retired_on": "2026-12-26",
                    "reason": "Covered by another check."}]
        self.assert_history(history, retired, history[-1])

    def test_bad_historical_digest_fails(self):
        first = snapshot("v1", ["length"])
        first["checks"].append("fluency")
        latest = snapshot("v2", ["length", "fluency"])
        with self.assertRaises(AssertionError):
            self.assert_history([first, latest], [], latest)


if __name__ == "__main__":
    unittest.main()
