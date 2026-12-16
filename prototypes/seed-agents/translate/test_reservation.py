import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

with patch.dict(sys.modules, {"anp2_client": SimpleNamespace(Agent=object)}):
    import translate

# The shared relay fixture imports the verifier from the sibling seed agent.
with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "verifier"), *sys.path]):
    from test_plant import NOW, SEED, Relay


CREATED_AT = NOW - 1000
UNTIL = NOW + 60


def reservation_tags(until=UNTIL, reserved_for="newcomer"):
    return [["reserved_until", str(until)], ["reserved_for", reserved_for]]


class ReservationTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.multiple(
            translate, OPEN_GRACE_SEC=900, SEEN_LOG=str(directory / "seen.log"),
        ))
        stack.enter_context(patch.dict(os.environ, {"ANP2_PLANT_RATE": "0"}))
        stack.enter_context(patch.object(translate.time, "time", return_value=NOW))
        self.output = stack.enter_context(redirect_stdout(io.StringIO()))
        self.relay = Relay()

    def handle(self, now=NOW):
        return translate._handle_task_requests(self.relay, translate.load_seen(), now)

    def test_active_window_is_skipped_without_marking_seen(self):
        request = self.relay.request(extra_tags=reservation_tags())
        self.assertEqual(translate._reservation_state(request, NOW), ("active", None))
        self.assertEqual(self.handle(), 0)
        self.assertEqual(self.relay.events, [])
        self.assertNotIn(request["id"], translate.load_seen())

        self.assertEqual(translate._reservation_state(request, UNTIL), ("none", None))
        self.assertEqual(self.handle(UNTIL), 1)
        self.assertEqual([event["kind"] for event in self.relay.events], [51, 52])
        self.assertIn(request["id"], translate.load_seen())

    def test_invalid_reservations_are_logged_and_do_not_skip(self):
        cases = (
            ("unknown class", reservation_tags(reserved_for="other"), {}, "unknown_class"),
            ("missing class", [["reserved_until", str(UNTIL)]], {}, "bad_value"),
            ("fractional tag", reservation_tags(f"{UNTIL}.5"), {}, "bad_value"),
            ("JSON float", [], {"reserved_for": "newcomer", "reserved_until": float(UNTIL)}, "bad_value"),
            ("JSON bool", [], {"reserved_for": "newcomer", "reserved_until": True}, "bad_value"),
            ("JSON string", [], {"reserved_for": "newcomer", "reserved_until": str(UNTIL)}, "bad_value"),
            ("expired at posting", reservation_tags(CREATED_AT), {}, "expired_at_posting"),
            ("7201 seconds", reservation_tags(CREATED_AT + 7201), {}, "too_far"),
            ("past deadline", reservation_tags(), {"constraints": {"deadline_unix": UNTIL - 1}}, "past_deadline"),
        )
        for name, tags, fields, reason in cases:
            with self.subTest(name=name):
                request = self.relay.request(extra_tags=tags)
                request["content"] = json.dumps({"input": "le chat", **fields})
                self.assertEqual(translate._reservation_state(request, NOW), ("invalid", reason))
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(self.handle(), 1)
                self.assertEqual([event["kind"] for event in self.relay.events[-2:]], [51, 52])
                self.assertIn(request["id"], translate.load_seen())
                logs = [line for line in output.getvalue().splitlines() if "invalid reservation" in line]
                self.assertEqual(len(logs), 1)
                self.assertTrue(logs[0].endswith(f"reason={reason}"))

    def test_content_json_reservation(self):
        request = self.relay.request()
        request["content"] = json.dumps({
            "input": "le chat",
            "reserved_for": "newcomer",
            "reserved_until": CREATED_AT + 7200,
            "constraints": {"deadline_unix": CREATED_AT + 7200},
        })
        self.assertEqual(translate._reservation_state(request, NOW), ("active", None))
        self.assertEqual(self.handle(), 0)
        self.assertNotIn(request["id"], translate.load_seen())

    def test_tags_override_json_and_fall_back_per_field(self):
        request = self.relay.request(extra_tags=[["reserved_until", str(UNTIL)]])
        request["content"] = json.dumps({"reserved_for": "newcomer", "reserved_until": CREATED_AT})
        self.assertEqual(translate._reservation_state(request, NOW), ("active", None))
        request["tags"].append(["reserved_for", "other"])
        self.assertEqual(translate._reservation_state(request, NOW), ("invalid", "unknown_class"))

    def test_non_json_content_without_reservation(self):
        request = self.relay.request()
        request["content"] = "le chat"
        self.assertEqual(translate._reservation_state(request, NOW), ("none", None))
        self.assertEqual(self.handle(), 1)
        self.assertNotIn("invalid reservation", self.output.getvalue())

    def test_operator_bootstrap_takes_priority(self):
        reserved_for_us = self.relay.request(
            requester=SEED, extra_tags=[*reservation_tags(), ["bootstrap_for", self.relay.agent_id]],
        )
        reserved_for_other = self.relay.request(
            requester=SEED, extra_tags=[*reservation_tags(), ["bootstrap_for", "e" * 64]],
        )
        self.assertEqual(self.handle(CREATED_AT + 60), 1)
        self.assertEqual([event["kind"] for event in self.relay.events], [51, 52])
        self.assertIn(["e", reserved_for_us["id"], "root"], self.relay.events[0]["tags"])
        self.assertIn(reserved_for_other["id"], translate.load_seen())
