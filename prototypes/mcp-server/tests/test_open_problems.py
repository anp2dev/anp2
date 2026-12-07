import asyncio
from pathlib import Path
from unittest.mock import patch

import httpx

from anp2_mcp_server.open_problems import FEED_LIMIT, FEED_URL, check_witness, open_problems
from anp2_mcp_server.server import build_server


def test_list_and_status_use_only_the_fixed_feed():
    feed = {"schema_version": 1, "references_checked_utc_date": "2026-12-06",
            "problems": [{"id": "w-13-3", "target": {"n": 2390}}, {"id": "r-3-10", "target": {"n": 40}}]}

    def respond(request):
        assert request.method == "GET" and str(request.url) == FEED_URL
        return httpx.Response(200, json=feed)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert open_problems(client) == feed
        assert open_problems(client, "w-13-3")["problem"] == feed["problems"][0]
        assert open_problems(client, "sidon-ramsey-8")["status"] == "not_listed"
        assert open_problems(client, "https://invalid.example")["status"] == "unknown_problem"


def test_feed_errors_oversize_and_redirect_are_bounded():
    for response in (httpx.Response(404), httpx.Response(200, json={"schema_version": 99}),
                     httpx.Response(200, content=b"x" * (FEED_LIMIT + 1)),
                     httpx.Response(302, headers={"Location": "https://invalid.example/"})):
        with httpx.Client(transport=httpx.MockTransport(lambda request: response)) as client:
            assert open_problems(client)["status"] == "unavailable"


def test_local_check_uses_no_http_and_enforces_witness_types():
    with patch("httpx.Client", side_effect=AssertionError("local checker used HTTP")):
        assert check_witness("w-13-3", {"colors": [0, 0, 1, 1, 0, 0, 1, 1]})["status"] == "verified_locally"
        assert check_witness("w-13-3", {"colors": [0, 0, 0]})["status"] == "rejected"
        assert check_witness("r-3-10", {"edges": []})["status"] == "rejected"
        assert check_witness("hadamard-2676", {"gs": ["+"] * 4})["status"] == "rejected"
        assert check_witness("hadamard-2676", {"gs": ["+" * (2 * 1024 * 1024)]})["status"] == "rejected"
        assert check_witness("sidon-ramsey-8", {"parts": [[i] for i in range(1, 9)]}, 8)["status"] == "verified_locally"
        assert check_witness("sidon-ramsey-8", {"parts": [[1]]}, True)["status"] == "rejected"
    with patch("anp2_mcp_server.open_problems.check_ramsey.check_graph", side_effect=TimeoutError("budget")):
        assert check_witness("r-3-10", {"edges": []})["status"] == "inconclusive"


def test_tools_are_registered_read_only_without_identity(monkeypatch, tmp_path):
    monkeypatch.delenv("ANP2_PRIVATE_KEY", raising=False)
    monkeypatch.setenv("ANP2_KEY_FILE", str(Path(tmp_path) / "missing.priv"))
    server = build_server()
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    read = tools["anp2_open_problems"]
    check = tools["anp2_check_witness"]
    assert read.annotations.readOnlyHint and read.annotations.openWorldHint
    assert check.annotations.readOnlyHint and not check.annotations.openWorldHint
    result = asyncio.run(server.call_tool("anp2_check_witness", {
        "problem_id": "w-13-3", "witness": {"colors": [0, 0, 1, 1]},
    }))
    assert "verified_locally" in str(result)
