"""GET-only checks against the public ANP2 deployment."""

import os
from functools import lru_cache

import httpx
import pytest

from anp2_mcp_server.public_api import PublicAPI, SITE
from anp2_mcp_server.recipes import recompute_claim
from anp2_mcp_server.verification import open_work, verify_delivery

pytestmark = pytest.mark.skipif(
    os.environ.get("ANP2_LIVE_TESTS") != "1", reason="set ANP2_LIVE_TESTS=1 to use the public API",
)


@pytest.fixture(scope="module")
def api():
    def require_public_get(request):
        assert request.method == "GET"
        assert str(request.url).startswith(SITE + "/")
        assert "authorization" not in request.headers

    with httpx.Client(timeout=20, event_hooks={"request": [require_public_get]}) as client:
        public = PublicAPI(client)
        public.events = lru_cache(maxsize=16)(public.events)
        yield public


@pytest.mark.parametrize(("delivery_id", "verdict_id", "passed"), [
    ("e9ac056f02b1cbf52a6136f867bcc73e70385fcfa10aa943ae90d917d5091542",
     "3f7a42a669f6efcdeb974eb7e930bcf2879be72224838a18d53114450f4b83c4", True),
    ("72782678dadef5494db51d9dfd9cb09b6edeb313dea5b60266358263daafb7a5",
     "04c4cbc5329f789f6f00ff391492a6fb620cb3af29df3ef80fa31b376876376a", False),
])
def test_public_delivery_and_recorded_verdict(api, delivery_id, verdict_id, passed):
    result = verify_delivery(api, delivery_id)
    assert result["passed"] is passed, result
    assert result["reasons"]
    verdict = next(verdict for verdict in result["verdicts"] if verdict["id"] == verdict_id)
    assert verdict["eligible_by_public_checks"]
    assert verdict["outcome"] == "passed"
    assert verdict["agrees_with_replay"] is passed


@pytest.mark.parametrize(("claim_id", "value"), [
    ("all-signing-keys", 73),
    ("day-1-to-7-returns", 19),
    ("launch-week-returns", 13),
    ("historical-translation-verdicts", 2238),
    ("historical-translation-passes", 2201),
])
def test_public_measurement_recipes(api, claim_id, value):
    result = recompute_claim(api, claim_id)
    assert result["value"] == value, result
    assert result["passed"] is None
    assert result["status"] == "signed_time_only"
    assert result["evidence"]["time_basis"] == "created_at"
    assert result["matches_expected"] is (claim_id != "all-signing-keys")


def test_public_open_work(api):
    result = open_work(api)
    assert result["status"] == "ok", result
    assert set(result["tasks"]) == {"recompute", "challenge", "lean_proof", "wrong_fail_review"}
    for family, tasks in result["tasks"].items():
        for task in tasks:
            assert task["deadline_unix"] > result["checked_at_unix"]
            if family == "wrong_fail_review":
                assert len(task["filing_id"]) == 64
                assert isinstance(task["source"], str)
                assert isinstance(task["output"], str)
            else:
                assert task["url"] == f'{SITE}/try/?task={task["task_id"]}'
            assert task["evidence_url"] == f'{SITE}/api/task/{task["task_id"]}'


def test_public_unknown_ids(api):
    assert verify_delivery(api, "f" * 64)["passed"] is None
    assert recompute_claim(api, "unknown-claim")["value"] is None
