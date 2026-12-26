import io
import json
import shlex
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import anp2_tray as tray
else:
    import anp2_tray as tray


class PreviewTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        seed = self.root / "placer seed"
        seed.write_bytes(bytes(range(32)))
        self.cli = ["anp2_tray.py", "--seed", str(seed)]
        self.file = self.root / "notes.txt"
        self.file.write_bytes(b"notes")
        self.recovery = self.root / "review '1'.json"
        self.flags = ["--preview", "--title", "Notes", "--recovery", str(self.recovery)]
        self.writes = []
        self.now = 1800000000
        for mock in (patch.object(tray.TrayClient, "open", side_effect=self.open),
                     patch.object(tray.time, "time", side_effect=lambda: self.now)):
            mock.start()
            self.addCleanup(mock.stop)

    def open(self, base, path, method, data, headers):
        if method == "PUT":
            data = b"".join(data)
        if method != "GET":
            self.writes.append((method, path, data))
        if path.endswith("/tray-eligibility"):
            reply = dict(agent_id=path.split("/")[2], eligible=True)
        elif path.endswith("/tray-tier"):
            reply = dict(agent_id=path.split("/")[2], tier=1)
        elif path == "/events":
            self.event = json.loads(data)
            reply = dict(id=self.event["id"], accepted=True)
        elif path == "/api/trays":
            manifest_id = json.loads(data)["manifest_id"]
            self.assertEqual(manifest_id, self.event["id"])
            reply = dict(manifest_id=manifest_id, files=[], url="/t/" + manifest_id)
            for i, file in enumerate(json.loads(self.event["content"]).get("files", [])):
                prefix = f"/api/trays/{manifest_id}/files/{i}"
                chunk = dict(index=0, size=file["size"], sha256=file["chunks"][0], url=prefix + "/chunks/0")
                reply["files"].append(dict(file_index=i, state="uploading", present=[], chunks=[chunk],
                                           chunk_size=file["chunk_size"], expires_at=file["expires_at"],
                                           complete=prefix + "/complete"))
        elif path.endswith("/chunks/0") or path.endswith("/complete"):
            reply = {}
        elif path.startswith("/events/"):
            reply = self.parent
        elif path.startswith("/api/trays/") and path.endswith(self.parent["id"]):
            reply = dict(status="open")
        else:
            self.fail(f"Unexpected {method} {path}")
        return io.BytesIO(json.dumps(reply).encode())

    def invoke(self, argv, failure=False):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(out), redirect_stderr(err):
            if failure:
                with self.assertRaises(SystemExit) as raised:
                    tray.main()
                self.assertFalse(out.getvalue())
                print(raised.exception, file=err)
            else:
                tray.main()
        self.output = out.getvalue() + err.getvalue()
        self.stderr = err.getvalue()
        if not failure:
            return json.loads(out.getvalue())

    def preview(self, command, *args):
        result = self.invoke(self.cli + [command, *self.flags, *args])
        self.assertEqual(self.writes, [])
        self.record = tray.private_record(self.recovery)
        event = self.record["manifest"]
        self.assertIs(result["preview"], True)
        self.assertEqual(result["manifest_id"], event["id"])
        self.assertEqual(result["public_content"], event["content"])
        self.assertEqual(result["public_tags"], event["tags"])
        self.assertEqual(result["publisher"], event["agent_id"])
        self.assertEqual(result["recovery"], str(self.recovery))
        self.assertEqual(len(result["notes"]), 4)
        self.assertEqual(result["notes"][1], (
            "The CLI checks the downloaded or local file's byte length and each chunk's SHA-256 hash "
            "against the signed manifest before signing a receipt with the recipient's key. "
            "The receipt names the file index and root. It does not prove anyone reviewed, read or agreed to the contents."
        ))
        self.assertIn("\n".join(result["notes"]), self.stderr)
        self.assertIn("recovery file contains secrets", self.stderr)
        private = self.record["placement"]
        for value in [self.record["token"], *private["recipients"], private["nonce"], private["passphrase"],
                      private["request_passphrase"], private["request_id"], self.record.get("generated_passphrase")]:
            if value:
                self.assertNotIn(value, self.output)
        return result

    def resume(self, result):
        self.now += 10
        answer = self.invoke(shlex.split(result["next"])[1:])
        self.assertEqual(answer["outcome"], "complete")
        self.assertEqual(answer["manifest_id"], result["manifest_id"])
        self.assertEqual(self.event, self.record["manifest"])
        self.assertEqual([path for _, path, _ in self.writes[:2]], ["/events", "/api/trays"])
        return answer

    def test_keys_resume_upload(self):
        result = self.preview("place", "--recipient", "a" * 64, "--max-pickups", "3", str(self.file))
        self.assertIn(result["public_content"], self.stderr)
        self.assertIn("pickups per file: 3", result["notes"][2])
        self.resume(result)
        self.assertEqual([m for m, _, _ in self.writes], ["POST", "POST", "PUT", "POST"])
        self.assertEqual(self.writes[2][2], b"notes")
        self.assertFalse(self.recovery.exists())

    def test_request_generated_passphrase(self):
        result = self.preview("request", "--senders", "passphrase")
        self.assertIn("unlimited", result["notes"][2])
        answer = self.resume(result)
        self.assertEqual(answer["passphrase"], self.record["generated_passphrase"])
        self.assertEqual(len(self.writes), 2)

    def test_entered_passphrase(self):
        with patch.object(tray.getpass, "getpass", return_value="private placement phrase"):
            self.preview("place", "--mode", "passphrase", "--passphrase", str(self.file))
        self.assertEqual(self.record["placement"]["passphrase"], "private placement phrase")

    def test_changed_file_stops_publication(self):
        result = self.preview("place", "--mode", "public", str(self.file))
        self.file.write_bytes(b"other")
        self.invoke(shlex.split(result["next"])[1:], failure=True)
        self.assertEqual(self.writes, [])

    def test_private_parent(self):
        spec = dict(title="Request", mode="request", senders="passphrase", expires_at=self.now + 7200,
                    max_files=1, max_total_bytes=100, max_bytes_per_file=100)
        self.parent = tray.signed_event(bytes(32), "", spec)
        with patch.object(tray.getpass, "getpass", return_value="private request phrase"):
            result = self.preview("place", "--request-id", self.parent["id"], "--passphrase", str(self.file))
        self.resume(result)

    def test_control_characters(self):
        self.flags[2] = "one\n\r\x1b[2J\u202etwo"
        path = self.root / "safe\x9b\u2028.txt"
        path.write_bytes(b"data")
        result = self.preview("place", "--mode", "public", str(path))
        self.assertEqual(json.loads(result["public_content"])["title"], self.flags[2])
        self.assertTrue(all(c.isprintable() or c == "\n" for c in self.output))
        self.assertEqual(len(self.stderr.splitlines()), 7)

    def test_rejected_filename(self):
        path = self.root / "bad\n\x1b[2J.txt"
        path.touch()
        self.invoke(self.cli + ["place", *self.flags, "--mode", "public", str(path)], failure=True)
        self.assertNotIn("\x1b", self.output)
        self.assertEqual(len(self.stderr.splitlines()), 1)
        self.assertEqual(self.writes, [])

    def test_per_file_expiry_and_too_late(self):
        result = self.preview("place", "--mode", "public", "--file-expires-in", "1=3600",
                              str(self.file), str(self.file))
        self.assertIn("0: 2027-01-16 08:00:00 UTC", result["notes"][2])
        self.assertIn("1: 2027-01-15 09:00:30 UTC", result["notes"][2])
        self.now += 31
        self.invoke(shlex.split(result["next"])[1:], failure=True)
        self.assertIn("expires too soon", self.stderr)
        self.assertEqual(self.writes, [])
        self.assertTrue(self.recovery.exists())

    def test_private_value_in_title(self):
        self.flags[2] = "a" * 64
        self.invoke(self.cli + ["request", *self.flags, "--recipient", self.flags[2]], failure=True)
        self.assertNotIn(self.flags[2], self.output)
        self.assertFalse(self.recovery.exists())

    def test_place_without_preview(self):
        result = self.invoke(self.cli + ["place", *self.flags[1:], "--mode", "public", str(self.file)])
        self.assertEqual(set(result), {"manifest_id", "url", "outcome", "files"})
        self.assertEqual(result["outcome"], "complete")
        self.assertEqual(len(self.writes), 4)


if __name__ == "__main__":
    unittest.main()
