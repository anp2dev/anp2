import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
VERIFIER = HERE / "verifier.py"


class CompareVersionsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def variant(self, body):
        path = self.folder / "variant.py"
        path.write_text(VERIFIER.read_text() + """
original = verify_translation

def verify_translation(source, answer):
    if answer == "Hello.":
        """ + body + """
    return original(source, answer)
""")
        return path

    def compare(self, old, new, cases=None):
        command = [sys.executable, str(HERE / "compare_versions.py"), str(old), str(new)]
        if cases is not None:
            path = self.folder / "cases.json"
            path.write_text(json.dumps(cases))
            command.append(str(path))
        return subprocess.run(command, cwd=self.folder, text=True, capture_output=True)

    def test_same_version(self):
        result = self.compare(VERIFIER, VERIFIER)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("unchanged: 175", result.stdout)
        self.assertIn("delivery references", result.stdout)
        self.assertIn("translation meaning", result.stdout)

    def test_stricter_and_looser(self):
        strict = self.variant('return "failed", ["Too short."]')
        cases = {"bonjour": ["Hello.", "Hi!"]}
        result = self.compare(VERIFIER, strict, cases)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("passed -> failed: 'bonjour' / 'Hello.'", result.stdout)
        result = self.compare(strict, VERIFIER, cases)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("failed -> passed: 'bonjour' / 'Hello.'", result.stdout)

    def test_reasons_only(self):
        changed = self.variant('return "passed", ["New reason."]')
        result = self.compare(VERIFIER, changed, {"bonjour": ["Hello."]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("reasons only: 'bonjour'", result.stdout)
        self.assertIn("New reason.", result.stdout)

    def test_exception_on_either_side(self):
        broken = self.variant('raise ValueError("Bad input.")')
        for old, new in ((VERIFIER, broken), (broken, VERIFIER)):
            with self.subTest(old=old):
                result = self.compare(old, new, {"bonjour": ["Hello.", "Hi!"]})
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("Could not compare 'bonjour' / 'Hello.'", result.stdout)
                self.assertIn("unchanged: 1", result.stdout)

    def test_missing_catalog_item_is_reported(self):
        changed = self.folder / "changed.py"
        changed.write_text(VERIFIER.read_text() + '\nCHECK_CATALOG.remove("length bounds")\n')
        result = self.compare(VERIFIER, changed, {"bonjour": ["Hello."]})
        self.assertIn("Old catalog only: length bounds", result.stdout)

    def test_regression_still_fails_after_exception(self):
        changed = self.variant('raise ValueError("Bad input.")')
        changed.write_text(changed.read_text().replace(
            "    return original(source, answer)", '    return "failed", ["Too short."]'))
        result = self.compare(VERIFIER, changed, {"bonjour": ["Hello.", "Hi!"]})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("could not compare: 1", result.stdout)
        self.assertIn("passed -> failed: 1", result.stdout)

    def test_no_cases(self):
        for cases in ({}, {"bonjour": []}):
            result = self.compare(VERIFIER, VERIFIER, cases)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("No cases", result.stdout)


if __name__ == "__main__":
    unittest.main()
