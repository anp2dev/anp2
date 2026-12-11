import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from anp2_relay.trust_epochs import contribution, pair_state  # noqa: E402

V = lambda score: ("v", score)  # noqa: E731
W = ("w", None)


def events(*steps):
    out = []
    for i, (kind, score) in enumerate(steps):
        out.append({"kind": 6, "score": score, "created_at": i} if kind == "v"
                   else {"kind": 18, "created_at": i})
    return out


@pytest.mark.parametrize("steps, epochs, expected", [
    ((V(1), V(1), V(1)), 1, 1.0),
    ((V(1), W), 1, 0.0),
    ((V(1), W, V(1)), 2, 1.5),
    ((W,), 0, 0.0),
    ((V(1), V(-1)), 1, -1.0),
    ((V(1), V(0)), 1, 0.0),
    ((V(1), W, V(1), W, V(1), W, V(1)), 4, 1.5),
])
def test_pip006_acceptance_table(steps, epochs, expected):
    evs = events(*steps)
    assert pair_state(evs).epochs == epochs
    assert contribution(evs) == pytest.approx(expected)


def test_order_is_by_created_at_not_list_order():
    evs = events(V(1), W)
    assert contribution(list(reversed(evs))) == 0.0
