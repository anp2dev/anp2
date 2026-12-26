import hashlib
import json
from pathlib import Path
import subprocess
import sys
import unittest

from tools.idset_hash import idset_hash


TOOL = Path(__file__).resolve().parents[1] / "idset_hash.py"
FIRST_ID = "0" * 64
SECOND_ID = "0123456789abcdef" * 4
THIRD_ID = "f" * 64
VECTOR_IDS = [THIRD_ID, FIRST_ID, SECOND_ID]
VECTOR_BYTES = (
    b"0000000000000000000000000000000000000000000000000000000000000000\n"
    b"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\n"
    b"ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff\n"
)
VECTOR_DIGEST = "75e5f3a9ad1b228fbf1ca39406b7fc03a6131455e822647e66644c43bda4c075"


class TestIdsetHash(unittest.TestCase):
    def test_order_independence(self):
        self.assertEqual(idset_hash(VECTOR_IDS), idset_hash(reversed(VECTOR_IDS)))

    def test_duplicates(self):
        original = idset_hash(VECTOR_IDS)
        repeated = idset_hash([*VECTOR_IDS, SECOND_ID, THIRD_ID.upper()])
        self.assertEqual(original["listed_count"], 3)
        self.assertEqual(repeated["listed_count"], 5)
        self.assertEqual(repeated["unique_count"], original["unique_count"])
        self.assertEqual(repeated["sha256"], original["sha256"])

    def test_uppercase(self):
        self.assertEqual(idset_hash([SECOND_ID.upper()]), idset_hash([SECOND_ID]))

    def test_empty_set(self):
        self.assertEqual(idset_hash([]), {
            "recipe": "anp2-idset-v1",
            "listed_count": 0,
            "unique_count": 0,
            "sha256": hashlib.sha256(b"").hexdigest(),
        })

    def test_pinned_vector(self):
        self.assertEqual(hashlib.sha256(VECTOR_BYTES).hexdigest(), VECTOR_DIGEST)
        self.assertEqual(idset_hash(VECTOR_IDS), {
            "recipe": "anp2-idset-v1",
            "listed_count": 3,
            "unique_count": 3,
            "sha256": VECTOR_DIGEST,
        })

    def test_rejects_63_characters(self):
        with self.assertRaises(ValueError):
            idset_hash(["a" * 63])

    def test_rejects_65_characters(self):
        with self.assertRaises(ValueError):
            idset_hash(["a" * 65])

    def test_rejects_non_hex_character(self):
        with self.assertRaises(ValueError):
            idset_hash(["a" * 63 + "g"])

    def test_rejects_inner_space(self):
        with self.assertRaises(ValueError):
            idset_hash(["a" * 32 + " " + "b" * 32])

    def test_rejects_json_array_string(self):
        with self.assertRaises(ValueError):
            idset_hash([json.dumps(VECTOR_IDS)])

    def test_names_first_bad_id(self):
        with self.assertRaisesRegex(ValueError, repr("first-bad-id")):
            idset_hash([FIRST_ID, "first-bad-id", "second-bad-id"])


class TestIdsetHashCLI(unittest.TestCase):
    def run_cli(self, *args, stdin=""):
        return subprocess.run(
            [sys.executable, str(TOOL), *args],
            input=stdin,
            capture_output=True,
            text=True,
        )

    def test_prints_all_fields(self):
        result = self.run_cli(*VECTOR_IDS)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, f"recipe=anp2-idset-v1 listed=3 unique=3 sha256={VECTOR_DIGEST}\n")

    def test_stdin_with_json_output(self):
        stdin = f"  {THIRD_ID.upper()} \n\n{FIRST_ID}\n \t\n{SECOND_ID}\n{THIRD_ID}\n"
        result = self.run_cli("--json", stdin=stdin)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), {
            "recipe": "anp2-idset-v1",
            "listed_count": 4,
            "unique_count": 3,
            "sha256": VECTOR_DIGEST,
        })

    def test_check_match(self):
        result = self.run_cli("--check", VECTOR_DIGEST, *VECTOR_IDS)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        self.assertIn(f"sha256={VECTOR_DIGEST}", result.stdout)

    def test_check_mismatch(self):
        expected = "0" * 64
        result = self.run_cli("--json", "--check", expected, *VECTOR_IDS)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, f"hash_unreproduced expected={expected} got={VECTOR_DIGEST}\n")
        self.assertEqual(json.loads(result.stdout)["sha256"], VECTOR_DIGEST)

    def test_bad_id_exits_two(self):
        bad_id = "g" * 64
        result = self.run_cli(FIRST_ID, bad_id)
        self.assertEqual(result.returncode, 2)
        self.assertIn(bad_id, result.stderr)


if __name__ == "__main__":
    unittest.main()
