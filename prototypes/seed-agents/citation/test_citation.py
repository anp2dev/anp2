import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def citation(monkeypatch):
    fake_client = ModuleType("anp2_client")
    fake_client.Agent = object
    monkeypatch.setitem(sys.modules, "anp2_client", fake_client)

    spec = importlib.util.spec_from_file_location("citation", Path(__file__).with_name("citation.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_summary_includes_indexed_window_after_counts(citation):
    summary = citation.build_summary(2, 1, [("source", 1)], window_start=0, window_end=86461)

    assert summary.startswith(
        "Citation index update: 2 knowledge_claim events seen, 1 citation edges. "
        "This run read kind 5 events created 1970-01-01T00:00:00Z to 1970-01-02T00:01:01Z UTC; counts above are cumulative. "
        "Top cited: source(1)."
    )


@pytest.mark.parametrize("window", [{}, {"window_start": 0}, {"window_end": 86461}])
def test_summary_omits_incomplete_window(citation, window):
    summary = citation.build_summary(2, 1, [("source", 1)], **window)

    assert "This run read kind 5 events" not in summary


def test_fetched_window_changes_without_triggering_another_post(citation, tmp_path, monkeypatch):
    events = [
        {"id": "latest", "created_at": 86400, "content": '{"derived_from":["source"]}'},
        {"id": "earliest", "created_at": 3600},
        {"id": "boolean-timestamp", "created_at": False},
        {"id": "string-timestamp", "created_at": "172800"},
        {"id": "missing-timestamp"},
    ]
    agent = Mock(agent_id="citation-agent")
    agent.has_recent_event.return_value = True
    agent.query.side_effect = [events, [events[0]]]
    agent.post.return_value = {"id": "summary"}
    monkeypatch.setattr(citation, "Agent", SimpleNamespace(load_or_create=Mock(return_value=agent)))
    monkeypatch.setattr(citation, "GRAPH_PATH", tmp_path / "graph.json")

    assert citation.main() == 0
    assert (
        "This run read kind 5 events created 1970-01-01T01:00:00Z to 1970-01-02T00:00:00Z UTC; counts above are cumulative."
        in agent.post.call_args.args[0]
    )
    first_fingerprint = citation.load_graph()["last_report"]

    assert citation.main() == 0
    agent.post.assert_called_once()
    graph = citation.load_graph()
    edges = graph["edges"]
    second_fingerprint = citation.report_fingerprint(
        len(graph["processed"]),
        sum(len(citers) for citers in edges.values()),
        citation.top_cited(edges),
    )
    assert citation.fingerprints_equal(first_fingerprint, second_fingerprint) is True


def test_edge_predicate_reads_content_derived_from_only(citation):
    src = "a" * 64
    tagged_only = [
        # e tags alone never make an edge, whatever their role spelling
        {"id": "1" * 64, "content": "prose claim", "tags": [["e", src, "derived_from"]]},
        {"id": "2" * 64, "content": '{"claim":"x","confidence":0.9}',
         "tags": [["e", src, "", "derived_from"], ["p", "b" * 64], ["s", "anp.knowledge_claim.v1"]]},
        {"id": "3" * 64, "content": '{"derived_from":[]}', "tags": [["e", src]]},
    ]
    graph = citation._empty_graph()
    assert citation.update_graph(graph, tagged_only) == (3, 0)
    cited = {"id": "4" * 64, "content": '{"claim":"x","derived_from":["%s"]}' % src, "tags": []}
    assert citation.update_graph(graph, [cited]) == (1, 1)
    assert graph["edges"] == {src: ["4" * 64]}
