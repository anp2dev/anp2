import hashlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import verifier

with patch.dict(sys.modules, {"anp2_client": SimpleNamespace(Agent=object)}):
    import translate


SEED = "822a7e8b5a2da7678e6c870ff11baefb1737f5c798efbce0e4cded40203f9d7e"
NOW = int(datetime(2026, 12, 11, 23, 45, tzinfo=timezone.utc).timestamp())
DAY = "2026-12-11"
DAY_SEC = 86400


class Relay:
    agent_id = "f" * 64

    def __init__(self):
        self.requests = []
        self.events = []
        self.tasks = {}
        self.lose_reply_for = set()
        self.new_accept_owner = self.agent_id

    def request(self, requester=SEED, extra_tags=(), winner=None, text="le chat"):
        task_id = f"{len(self.requests) + 1:064x}"
        request = {
            "id": task_id, "kind": 50, "agent_id": requester, "created_at": int(translate.time.time()) - 1000,
            "tags": [["cap", translate.CAPABILITY], *extra_tags],
            "content": json.dumps({"input": text, "src_lang": "fr", "dst_lang": "en"}),
        }
        self.requests.append(request)
        task = self.tasks[task_id] = {"accepts": [], "events": []}
        if winner:
            accept_id = f"{int(task_id, 16) + 100:064x}"
            task.update(winning_accept_id=accept_id, status="accepted")
            task["accepts"].append({"id": accept_id, "agent_id": winner})
        return request

    def get_task(self, task_id):
        return self.tasks[task_id]

    def get_credit(self, requester):
        return {"available": 0}

    def query(self, *, kinds, authors=None, topic=None, limit):
        return [event for event in [*self.requests, *self.events]
                if event["kind"] in kinds
                and (authors is None or event["agent_id"] in authors)
                and (topic is None or ["t", topic] in event["tags"])][:limit]

    def publish(self, kind, content, tags):
        event = {
            "id": f"{len(self.events) + 1000:064x}", "kind": kind, "content": content,
            "tags": tags, "agent_id": self.agent_id, "created_at": int(translate.time.time()),
        }
        self.events.append(event)
        if kind == 51:
            task = self.tasks[tags[0][1]]
            task.update(winning_accept_id=event["id"], status="accepted")
            task["accepts"].append({**event, "agent_id": self.new_accept_owner})
        if kind == 52:
            self.tasks[tags[0][1]]["events"].append(event)
        topic = tags[0][1] if kind == 1 else kind
        if topic in self.lose_reply_for:
            self.lose_reply_for.remove(topic)
            raise TimeoutError("relay accepted the event but the response was lost")
        return event

    @property
    def deliveries(self):
        return [event for event in self.events if event["kind"] == 52]

    @property
    def notices(self):
        return [event for event in self.events if event["kind"] == 1]


class HelperRelay(Relay):
    def submit_result(self, *, task_id, accept_event_id, requester_agent_id, output, runtime_ms, capability):
        return self.publish(52, json.dumps({
            "task_id": task_id, "output": output, "runtime_ms": runtime_ms,
        }, separators=(",", ":")), [
            ["e", task_id, "root"], ["e", task_id, "result"], ["e", accept_event_id, "accept"],
            ["p", requester_agent_id], ["t", capability],
        ])


class PlantTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.log = directory / "plants.jsonl"
        self.state = directory / "plant-state.json"
        self.stop = directory / "PLANT_STOP"
        stack.enter_context(patch.multiple(translate, PLANT_LOG=str(self.log), PLANT_STATE=str(self.state),
                                           PLANT_STOP=str(self.stop), SEEN_LOG=str(directory / "seen.log")))
        stack.enter_context(patch.dict(os.environ, {"ANP2_PLANT_RATE": "1", "ANP2_PLANT_MAX_PER_DAY": "3"}))
        self.clock = stack.enter_context(patch.object(translate.time, "time", return_value=NOW))
        stack.enter_context(patch.object(translate.time, "monotonic", return_value=1))
        self.draw = stack.enter_context(patch.object(translate.random, "random", return_value=0.01))
        stack.enter_context(redirect_stdout(io.StringIO()))

    def handle(self, relay):
        return translate._handle_task_requests(relay, translate.load_seen(), int(self.clock.return_value))

    def records(self):
        return translate._load_plants()

    def notices(self, relay, now):
        self.clock.return_value = now
        translate._publish_plant_notices(relay, now)

    def assert_notice_days(self, relay, commits, reveals):
        self.assertCountEqual(
            [event["tags"][:2] for event in relay.notices],
            [[["t", topic], ["day", translate._utc_day(NOW + offset * DAY_SEC)]]
             for topic, offsets in (("plant-commit", commits), ("plant-reveal", reveals))
             for offset in offsets],
        )

    def assert_reveal_matches_commit(self, relay, day, records):
        commit, = [event for event in relay.notices
                   if event["tags"] == [["t", "plant-commit"], ["day", day]]]
        reveal, = [event for event in relay.notices
                   if event["tags"] == [["t", "plant-reveal"], ["day", day], ["e", commit["id"]]]]
        entries = re.findall(r"^((?:[0-9a-f]{64} [a-z-]+|pad) [0-9a-f]{32})$",
                             reveal["content"], re.MULTILINE)
        self.assertEqual(len(entries), translate.PLANT_SLOTS)
        self.assertEqual(entries, sorted(entries))
        plants = re.findall(r"^([0-9a-f]{64} [a-z-]+ [0-9a-f]{32})\nCorrect output: (.+)$",
                            reveal["content"], re.MULTILINE)
        self.assertCountEqual(plants, [(f"{p['delivery_id']} {p['shape']} {p['salt']}", p["correct_output"])
                                      for p in records])
        self.assertEqual(reveal["content"].count("Correct output: "), len(records))
        payload = "".join(f"{line}\n" for line in entries).encode()
        digest = hashlib.sha256(payload).hexdigest()
        self.assertEqual(commit["content"],
                         f"Planted-delivery commitment for {day} ({translate.PLANT_SLOTS} slots: "
                         "planted deliveries plus padding).\n"
                         f"SHA-256 commitment: {digest}")
        posts = json.loads(self.state.read_text())["posts"][day]
        self.assertEqual(posts["commit"], commit["id"])
        self.assertEqual(posts["reveal"], reveal["id"])
        self.assertCountEqual([line.removeprefix("pad ") for line in entries if line.startswith("pad ")],
                              posts["pads"])

    def test_only_seed_open_tasks_with_our_winning_accept(self):
        relay = Relay()
        new = relay.request()
        reused = relay.request(winner=relay.agent_id)
        outside = relay.request(requester="e" * 64, winner=relay.agent_id)
        reserved = relay.request(extra_tags=[["bootstrap_for", relay.agent_id]], winner=relay.agent_id)
        malformed_reserved = relay.request(extra_tags=[["bootstrap_for"]], winner=relay.agent_id)
        reserved_for_other = relay.request(extra_tags=[["bootstrap_for", "e" * 64]])
        other_winner = relay.request(winner="e" * 64)
        self.assertEqual(self.handle(relay), 5)
        self.assertEqual([p["task_id"] for p in self.records()], [new["id"], reused["id"]])
        outputs = {json.loads(result["content"])["task_id"]: json.loads(result["content"])["output"]
                   for result in relay.deliveries}
        for request in (outside, reserved, malformed_reserved):
            self.assertEqual(outputs[request["id"]], "the cat")
        for request in (reserved_for_other, other_winner):
            self.assertNotIn(request["id"], outputs)

    def test_new_accept_must_be_confirmed_as_ours(self):
        relay = Relay()
        relay.new_accept_owner = "e" * 64
        relay.request()
        self.handle(relay)
        self.assertEqual(self.records(), [])

    def test_unsupported_or_different_language_request_is_not_planted(self):
        relay = Relay()
        relay.request(text="bonjour tout le monde")
        request = relay.request()
        request["content"] = json.dumps({"input": "le chat", "src_lang": "fr", "dst_lang": "de"})
        self.assertEqual(self.handle(relay), 2)
        self.assertEqual(self.records(), [])

    def test_rate_zero_stop_file_and_probability(self):
        relay = Relay()
        with patch.dict(os.environ, {"ANP2_PLANT_RATE": "0"}):
            relay.request()
            self.assertEqual(self.handle(relay), 1)
        self.stop.touch()
        relay.request()
        self.assertEqual(self.handle(relay), 1)
        self.stop.unlink()
        with patch.dict(os.environ, {"ANP2_PLANT_RATE": "0.08"}):
            self.draw.return_value = 0.08
            relay.request()
            self.assertEqual(self.handle(relay), 1)
        self.assertEqual(self.records(), [])
        self.assertTrue(all(json.loads(event["content"])["output"] == "the cat" for event in relay.deliveries))

    def test_default_daily_cap_persists_and_resets_at_utc_midnight(self):
        relay = Relay()
        del os.environ["ANP2_PLANT_MAX_PER_DAY"]
        for _ in range(4):
            relay.request()
            self.assertEqual(self.handle(relay), 1)
        self.assertEqual(len(self.records()), 3)
        self.assertEqual(json.loads(relay.deliveries[-1]["content"])["output"], "the cat")
        self.clock.return_value = NOW + 900
        relay.request()
        self.assertEqual(self.handle(relay), 1)
        self.assertEqual([record["day"] for record in self.records()], [DAY] * 3 + ["2026-12-12"])

    def test_default_rate_and_configured_daily_cap(self):
        del os.environ["ANP2_PLANT_RATE"]
        os.environ["ANP2_PLANT_MAX_PER_DAY"] = "1"
        relay = Relay()
        self.draw.return_value = 0.08
        relay.request()
        self.handle(relay)
        self.assertEqual(self.records(), [])
        self.draw.return_value = 0.079
        selected = relay.request()
        relay.request()
        self.handle(relay)
        self.assertEqual([record["task_id"] for record in self.records()], [selected["id"]])

    def assert_delivery_shape(self, relay_type):
        normal_relay = relay_type()
        normal_relay.request()
        with patch.dict(os.environ, {"ANP2_PLANT_RATE": "0"}):
            self.assertEqual(self.handle(normal_relay), 1)
        normal, = normal_relay.deliveries
        Path(translate.SEEN_LOG).unlink()

        plant_relay = relay_type()
        request = plant_relay.request()
        self.assertEqual(self.handle(plant_relay), 1)
        planted, = plant_relay.deliveries
        planted_output = json.loads(planted["content"])
        planted_output = planted_output["output"]["text"] if isinstance(planted_output.get("output"), dict) else planted_output["output"]
        self.assertNotEqual(planted_output, "the cat")
        self.assertEqual({**normal, "content": normal["content"].replace('"the cat"', json.dumps(planted_output))}, planted)
        self.assertEqual([event["kind"] for event in plant_relay.events], [51, 52])
        self.assertEqual(verifier.verify_result(request, planted)[0], "passed")
        record, = self.records()
        self.assertEqual(record, {
            "day": DAY, "task_id": request["id"], "delivery_id": planted["id"],
            "input": "le chat", "correct_output": "the cat", "planted_output": planted_output,
            "shape": "wrong-meaning-same-length", "salt": record["salt"],
        })
        self.assertRegex(record["salt"], r"^[0-9a-f]{32}$")
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)

    def test_fallback_delivery_shape_differs_only_in_output(self):
        self.assert_delivery_shape(Relay)

    def test_client_helper_delivery_shape_differs_only_in_output(self):
        self.assert_delivery_shape(HelperRelay)

    def test_random_plants_are_wrong_and_pass_structural_checks(self):
        self.assertFalse(hasattr(translate, "PLANTED_TRANSLATIONS"))
        for source in sorted(translate.FR_TO_EN):
            correct, _, _ = translate.translate(source)
            for _ in range(3):
                planted = translate._planted_candidate(source)
                with self.subTest(source=source, planted=planted):
                    if planted is None:  # no wrong answer fits the length band: no plant
                        continue
                    self.assertNotEqual(correct, planted)
                    self.assertEqual(verifier.verify_translation(source, planted)[0], "passed")

    def test_commit_then_reveal_hash_and_relay_retry(self):
        relay = Relay()
        relay.request(text="bonjour")
        relay.request(text="aidez-moi")
        self.assertEqual(self.handle(relay), 2)
        self.notices(relay, NOW)
        self.assertEqual(relay.notices, [])
        # Both posts are accepted on the first attempt. A later invocation
        # looks up the accepted event after the simulated lost response.
        relay.lose_reply_for.update({"plant-commit", "plant-reveal"})
        with self.assertRaises(TimeoutError):
            self.notices(relay, NOW + DAY_SEC)
        commit, = relay.notices
        staged = json.loads(self.state.read_text())["posts"][DAY]
        self.assertEqual(len(staged["pads"]), 1)
        self.assertNotIn("commit", staged)
        self.notices(relay, NOW + DAY_SEC)
        self.assertEqual(relay.notices, [commit])
        self.notices(relay, NOW + 6 * DAY_SEC)
        self.assert_notice_days(relay, commits=range(6), reveals=[])
        with self.assertRaises(TimeoutError):
            self.notices(relay, NOW + 7 * DAY_SEC)
        self.notices(relay, NOW + 7 * DAY_SEC)
        self.assert_notice_days(relay, commits=range(7), reveals=[0])
        self.notices(relay, NOW + 8 * DAY_SEC)
        self.assert_notice_days(relay, commits=range(8), reveals=range(2))
        self.assert_reveal_matches_commit(relay, DAY, self.records())
        self.assertEqual(json.loads(self.state.read_text())["posts"][DAY]["pads"], staged["pads"])

    def test_empty_days_publish_padded_commitments_and_stop_does_not_cancel_notices(self):
        relay = Relay()
        with patch.dict(os.environ, {"ANP2_PLANT_RATE": "0.00"}):
            self.notices(relay, NOW - 2 * DAY_SEC)
        self.stop.touch()
        self.notices(relay, NOW - DAY_SEC)
        self.assertFalse(self.state.exists())
        self.stop.unlink()

        self.notices(relay, NOW)
        self.assertEqual(json.loads(self.state.read_text())["since"], DAY)
        self.assert_notice_days(relay, commits=[], reveals=[])
        self.notices(relay, NOW + DAY_SEC)
        self.assert_notice_days(relay, commits=[0], reveals=[])
        self.stop.touch()
        with patch.dict(os.environ, {"ANP2_PLANT_RATE": "0"}):
            self.notices(relay, NOW + 8 * DAY_SEC)
            self.notices(relay, NOW + 8 * DAY_SEC)
        self.assert_notice_days(relay, commits=range(8), reveals=range(2))
        self.assert_reveal_matches_commit(relay, DAY, [])
        self.assert_reveal_matches_commit(relay, translate._utc_day(NOW + DAY_SEC), [])

    def test_recover_delivery_after_relay_accepts_and_response_is_lost(self):
        relay = Relay()
        relay.request()
        relay.lose_reply_for.add(52)
        self.assertEqual(self.handle(relay), 0)
        self.assertEqual(self.records(), [])
        pending = json.loads(self.state.read_text())
        self.assertEqual(pending["since"], DAY)
        with patch.object(relay, "get_task", return_value={"events": []}):
            self.notices(relay, NOW + 900)
        self.assert_notice_days(relay, commits=[], reveals=[])
        self.assertEqual(json.loads(self.state.read_text()), pending)

        self.notices(relay, NOW + 900)
        record, = self.records()
        delivery, = relay.deliveries
        self.assertEqual(record["delivery_id"], delivery["id"])
        self.assertEqual(record["day"], DAY)
        self.assertEqual(record["salt"], pending["pending"]["record"]["salt"])
        self.assertNotIn("pending", json.loads(self.state.read_text()))
        self.assert_notice_days(relay, commits=[0], reveals=[])
        self.assertEqual(self.handle(relay), 0)
        self.notices(relay, NOW + 7 * DAY_SEC)
        self.notices(relay, NOW + 7 * DAY_SEC)
        self.assertEqual(self.records(), [record])
        self.assertEqual(relay.deliveries, [delivery])
        self.assert_notice_days(relay, commits=range(7), reveals=[0])
        self.assert_reveal_matches_commit(relay, DAY, [record])


if __name__ == "__main__":
    unittest.main()
