import contextlib
import copy
import gzip
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from anp2_client.crypto import agent_id_from_private, compute_event_id, sign_event_id

import anp2_mirror as mirror


DAY = "2026-12-09"
PREVIOUS_DAY = "2026-12-08"
START = 1796774400
PRIVATE_KEY = "18" * 32
AUTHOR = agent_id_from_private(PRIVATE_KEY)
DIGEST = "14080a95fb71cb597a1caf37a0878a2c5dad22526e3bf387c750fa0ac5d58ee3"
CHUNK_HASHES = [
    "0f769735b9eb94c262421c5697ecab18336d484f2408bc2f8d1ba98a9f6acb8c",
    "52da76d5487ea5c4f0c3442922208130661098045fe180ca1a7d1f0e4faf8390",
    "d02b037c77c8bac04f196241b78cda156db8db40662a80c4f20bc5770ea374e3",
]
ROOT = "f42a1b6db0c327ea1c20499eda5ef0d6d1342b1434f8a1b7d80e3779904f373d"
EMPTY_DIGEST = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
PREVIOUS_CHAIN = "73cdb78add4913c5fd851dd0265dcad170e7c4ed6e0cc6756a26baca8720a954"
CHAIN = "8abcdc55a4c9518cbf6bc0019e6b5f313032bde7dcc7f7883f87b4f353e133c5"


def signed_event(created_at, kind, tags, content):
    event_id = compute_event_id(AUTHOR, created_at, kind, tags, content)
    return {"id": event_id, "agent_id": AUTHOR, "created_at": created_at, "kind": kind, "tags": tags,
            "content": content, "sig": sign_event_id(event_id, PRIVATE_KEY)}


def ndjson(events):
    return "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events).encode()


class FixtureRelay:
    url = "https://relay.example.test/api"

    def __init__(self, events):
        self.events = copy.deepcopy(events)
        self.first = {
            "day": DAY, "count": 515, "digest": DIGEST, "chunk_count": 3, "merkle_root": ROOT,
            "by_kind": {"1": 515}, "prev_day": PREVIOUS_DAY, "prev_chain": PREVIOUS_CHAIN, "chain": CHAIN,
        }
        self.previous = {
            "day": PREVIOUS_DAY, "count": 0, "digest": EMPTY_DIGEST, "prev_day": None,
            "prev_chain": "0" * 64, "chain": PREVIOUS_CHAIN,
        }
        self.claim = signed_event(START + 86400, 5, [
            ["t", "mirror"], ["mirror_day", DAY], ["chunk", "2", CHUNK_HASHES[2]],
        ], "{}")

    def json(self, path, **params):
        if path == f"/checkpoint/{DAY}":
            return {"day": DAY, "since": START, "until": START + 86400,
                    "first_recorded": self.first, "current": self.first}
        if path == "/chain":
            assert params == {"from": PREVIOUS_DAY, "to": DAY}
            return {"checkpoints": [self.previous, self.first]}
        if path == f"/chunks/{DAY}":
            return {"day": DAY, "merkle_root": {"current": ROOT, "first_recorded": ROOT}, "chunks": [
                {"index": i, "first_id": self.events[i * 256]["id"],
                 "last_id": self.events[min((i + 1) * 256, 515) - 1]["id"],
                 "count": min(256, 515 - i * 256), "chunk_hash": chunk_hash}
                for i, chunk_hash in enumerate(CHUNK_HASHES)
            ]}
        if path == f"/events/{self.claim['id']}":
            return self.claim
        if path == f"/custody/{DAY}/challenge":
            assert params == {"claim": self.claim["id"]}
            return {"day": DAY, "claim_id": self.claim["id"], "seed_day": "2026-12-10",
                    "samples": [{"chunk_index": 2, "event_index": 1, "event_id": self.events[513]["id"]}]}
        raise AssertionError(path)

    def get(self, path, chunk=None):
        assert path == f"/export/{DAY}"
        if chunk is None:
            return ndjson(self.events), {"X-ANP2-Count": "515", "X-ANP2-Digest": DIGEST}
        return gzip.compress(ndjson(self.events[chunk * 256:(chunk + 1) * 256])), {
            "X-ANP2-Chunk-Hash": CHUNK_HASHES[chunk], "X-ANP2-Chunk-Index": str(chunk), "X-ANP2-Merkle-Root": ROOT,
        }


class MirrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.events = [
            signed_event(START + i, 1, [["t", "mirror-test"]], f"event {i} ☃\nnext line") for i in range(515)
        ]

    def setUp(self):
        self.relay = FixtureRelay(self.events)

    def run_cli(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(mirror, "Relay", return_value=self.relay), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(errors):
            code = mirror.main(args)
        return code, output.getvalue() + errors.getvalue()

    def test_verify_day_and_partial_chunk_against_fixture(self):
        self.assertEqual(mirror.verify_day(self.relay, DAY)["chain"], CHAIN)
        verified = mirror.verify_chunks(self.relay, DAY, [2])
        self.assertEqual(verified[2][1], CHUNK_HASHES[2])
        self.assertEqual(len(gzip.decompress(verified[2][0]).splitlines()), 3)
        self.assertIsNone(mirror.merkle_root([]))

    def test_verify_rejects_tampered_content_and_signature(self):
        for field, replacement, message in (
            ("content", "modified", "event id mismatch"),
            ("sig", "0" * 128, "invalid signature"),
        ):
            with self.subTest(field=field):
                self.relay.events[513] = {**self.events[513], field: replacement}
                code, output = self.run_cli("verify", DAY)
                self.assertEqual(code, 1)
                self.assertIn(message, output)
                code, output = self.run_cli("verify", DAY, "--chunk", "2")
                self.assertEqual(code, 1)
                self.assertIn(message, output)

    def test_verify_rejects_broken_preceding_link(self):
        self.relay.previous["chain"] = "1" * 64
        code, output = self.run_cli("verify", DAY)
        self.assertEqual(code, 1)
        self.assertIn("preceding day chain hash mismatch", output)

    def test_hold_and_check_local_chunk(self):
        with tempfile.TemporaryDirectory() as directory:
            code, output = self.run_cli("hold", DAY, "--chunks", "2", "--out", directory)
            self.assertEqual(code, 0, output)
            path = Path(directory) / f"{DAY}-2.ndjson.gz"
            self.assertTrue(path.is_file())
            claim_id = self.relay.claim["id"]
            code, output = self.run_cli("check", claim_id, "--holder-dir", directory)
            self.assertEqual(code, 0, output)
            self.assertIn("1 challenge samples verified", output)
            self.relay.events[513]["sig"] = "0" * 128
            path.write_bytes(self.relay.get(f"/export/{DAY}", chunk=2)[0])
            code, output = self.run_cli("check", claim_id, "--holder-dir", directory)
            self.assertEqual(code, 1)
            self.assertIn("invalid signature", output)

    def test_claim_and_witness_payloads(self):
        signed = []

        def receive(url, *, json):
            self.assertEqual(url, self.relay.url + "/events")
            mirror.verify_event(json)
            signed.append(json)
            return Mock(**{"json.return_value": {"accepted": True, "id": json["id"]}})

        client = Mock(**{"post.side_effect": receive})
        with tempfile.TemporaryDirectory() as directory, patch("anp2_client.agent.httpx.Client", return_value=client):
            key = Path(directory) / "agent.priv"
            key.write_text(PRIVATE_KEY, encoding="ascii")
            code, output = self.run_cli("claim", DAY, "--chunks", "0,2", "--key", str(key))
            self.assertEqual(code, 0, output)
            code, output = self.run_cli("witness", DAY, "--key", str(key))
            self.assertEqual(code, 0, output)
        claim, witness = signed
        self.assertEqual((claim["agent_id"], witness["agent_id"]), (AUTHOR, AUTHOR))
        self.assertEqual((claim["kind"], witness["kind"]), (5, 12))
        self.assertEqual(claim["tags"], [
            ["t", "mirror"], ["mirror_day", DAY], ["chunk", "0", CHUNK_HASHES[0]],
            ["chunk", "2", CHUNK_HASHES[2]],
        ])
        self.assertEqual(witness["tags"], [["t", "day-checkpoint"]])
        self.assertEqual(json.loads(witness["content"]), {
            "checkpoint_id": f"day-{DAY}", "day": DAY, "state_hash": CHAIN, "digest": DIGEST,
            "event_count": 515, "merkle_root": ROOT, "as_of": START + 86400,
        })


if __name__ == "__main__":
    unittest.main()
