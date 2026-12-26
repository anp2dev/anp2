import io
import json
import time
import unittest
from http.client import IncompleteRead
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

import verifier


TASK = "a" * 64
REQUEST = {"id": TASK, "kind": 50, "agent_id": "requester", "created_at": int(time.time()),
           "content": json.dumps({"input": "Le chat"})}


def delivery(task=TASK, result_id="result", refs=()):
    return {"id": result_id, "kind": 52, "agent_id": "provider",
            "tags": [["t", verifier.TARGET_CAP]] + [["e", ref, "task"] for ref in refs],
            "content": json.dumps({"task_id": task, "output": "The cat"})}


def response(event):
    stream = io.BytesIO(json.dumps(event).encode())
    stream.status = 200
    return stream


def error(code):
    return HTTPError("http://relay.invalid", code, "lookup failed", {}, None)


class RequestLookupTests(unittest.TestCase):
    def setUp(self):
        self.agent = Mock(agent_id="verifier")
        self.agent.ensure_profile.return_value = False
        self.agent.has_recent_event.return_value = True
        self.agent.get_credit.return_value = {"available": 0}
        self.agent.publish.return_value = {"id": "verification"}
        self.fetch = Mock()
        self.seen = Mock()

    def run_main(self, results, listed=()):
        client = Mock()
        client.Agent.load_or_create.return_value = self.agent
        events = {52: results, 50: listed, 53: []}
        self.agent.query.side_effect = lambda kinds, **kwargs: events[kinds[0]]
        with patch.dict("sys.modules", {"anp2_client": client}), \
             patch.object(verifier, "RELAY_URL", "http://relay.invalid/"), \
             patch.object(verifier, "urlopen", self.fetch), \
             patch.object(verifier, "load_seen", return_value=set()), \
             patch.object(verifier, "mark_seen", self.seen):
            self.assertEqual(verifier.main(), 0)

    def test_missing_request_found_and_reused(self):
        self.fetch.side_effect = [response(REQUEST)]
        self.run_main([delivery(), delivery(result_id="second", refs=[TASK])])
        self.fetch.assert_called_once_with(f"http://relay.invalid/events/{TASK}", timeout=5)
        self.assertEqual(self.seen.call_args_list, [call("result"), call("second")])
        self.assertEqual(self.agent.publish.call_count, 2)
        kind, content, tags = self.agent.publish.call_args.args
        self.assertEqual(kind, 53)
        self.assertEqual(json.loads(content)["verdict"], "passed")

    def test_confirmed_misses_are_seen(self):
        for reply in (error(404), response({"id": TASK, "kind": 51})):
            with self.subTest(reply=reply):
                self.seen.reset_mock()
                self.fetch.side_effect = [reply]
                self.run_main([delivery()])
                self.seen.assert_called_once_with("result")
                self.agent.publish.assert_not_called()

    def test_request_outside_window_is_not_judged(self):
        old = dict(REQUEST, created_at=int(time.time()) - verifier.REQUEST_LOOKBACK_SEC - 60)
        self.fetch.side_effect = [response(old)]
        self.run_main([delivery()])
        self.agent.publish.assert_not_called()
        self.seen.assert_called_once_with("result")

    def test_inconclusive_lookup_retries_next_run(self):
        broken = io.BytesIO(b'{"id":')
        broken.status = 200
        for reply in (TimeoutError(), IncompleteRead(b"{"), broken, error(429), error(503), response([]),
                      response(dict(REQUEST, id="b" * 64)), response({"id": TASK, "kind": 50}),
                      response(dict(REQUEST, kind="50"))):
            with self.subTest(reply=reply):
                self.fetch.side_effect = [reply, error(404)]
                self.run_main([delivery(refs=["c" * 64])])
                self.seen.assert_not_called()
                self.agent.publish.assert_not_called()
        self.fetch.side_effect = [response(REQUEST)]
        self.run_main([delivery()])
        self.seen.assert_called_once_with("result")
        self.agent.publish.assert_called_once()

    def test_found_after_timeout_still_checks_references(self):
        self.fetch.side_effect = [TimeoutError(), response(REQUEST)]
        self.run_main([delivery(refs=["b" * 64])])
        self.assertEqual(json.loads(self.agent.publish.call_args.args[1])["verdict"], "failed")
        self.seen.assert_called_once_with("result")

    def test_only_four_distinct_valid_ids(self):
        refs = ["A" * 64, "bad", "b" * 64] + [letter * 64 for letter in "bcde"]
        self.fetch.side_effect = [error(404) for _ in range(4)]
        self.run_main([delivery(refs=refs)])
        self.assertEqual(self.fetch.call_args_list, [
            call(f"http://relay.invalid/events/{letter * 64}", timeout=5) for letter in "bcde"])
        self.seen.assert_called_once_with("result")

    def test_budget_defers_remaining_misses_but_allows_listed_requests(self):
        limit = verifier.MAX_REQUEST_LOOKUPS
        self.fetch.side_effect = [error(404) for _ in range(limit)]
        results = [delivery(f"{i:064x}", str(i)) for i in range(limit + 1)]
        self.run_main(results + [delivery()], [REQUEST])
        self.assertEqual(self.fetch.call_count, limit)
        self.assertEqual(self.seen.call_args_list, [call(str(i)) for i in range(limit)] + [call("result")])
        self.agent.publish.assert_called_once()

    def test_listed_body_id_prevents_tag_lookup(self):
        self.run_main([delivery(refs=["b" * 64])], [REQUEST])
        self.fetch.assert_not_called()
        self.agent.publish.assert_called_once()

    def test_other_request_capability_matches_listed_behavior(self):
        request = dict(REQUEST, tags=[["t", "other"]])
        self.run_main([delivery()], [request])
        self.fetch.side_effect = [response(request)]
        self.run_main([delivery()])
        listed, fetched = self.agent.publish.call_args_list
        self.assertEqual(listed, fetched)

    def test_no_standing(self):
        self.agent.get_credit.return_value = {"available": verifier.COURTESY_BALANCE_LIMIT - 1}
        self.fetch.side_effect = [response(REQUEST)]
        self.run_main([delivery()])
        self.agent.get_credit.assert_called_once_with("requester")
        self.agent.publish.assert_not_called()
        self.seen.assert_called_once_with("result")


if __name__ == "__main__":
    unittest.main()
