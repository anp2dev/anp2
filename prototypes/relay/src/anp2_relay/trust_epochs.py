"""PIP-006 reference: count kind-6 votes per (voter, target) by epoch.

A kind-18 withdrawal (or a legacy kind-6 with score 0) closes the pair's
current epoch; the next non-zero vote opens a new one. Repeats inside an
epoch are one opinion, and the latest value in the epoch is the pair's value.
"""
from __future__ import annotations

from dataclasses import dataclass

LATER_EPOCH_WEIGHT = 0.5
EPOCH_CAP = 1.5

VOTE, WITHDRAW = 6, 18


@dataclass(frozen=True)
class PairState:
    epochs: int          # epochs opened so far
    open: bool           # is the latest epoch still live
    value: float         # value of the latest vote in the latest epoch
    voted_at: int | None  # created_at of that vote (for PIP-001 decay)


def epoch_factor(epochs: int) -> float:
    return min(EPOCH_CAP, 1 + (epochs - 1) * LATER_EPOCH_WEIGHT)


def pair_state(events: list[dict]) -> PairState:
    """Fold one pair's events, in log order, into its epoch state.

    Each event is {"kind": 6 | 18, "score": float (kind 6 only), "created_at": int}.
    Revoked (kind-9) events must be removed by the caller beforehand.
    """
    epochs, live, value, voted_at = 0, False, 0.0, None
    for event in sorted(events, key=lambda e: e["created_at"]):
        withdraw = event["kind"] == WITHDRAW or (event["kind"] == VOTE and event["score"] == 0)
        if withdraw:
            live = False
            continue
        if event["kind"] != VOTE:
            continue
        if not live:
            epochs += 1
            live = True
        value, voted_at = float(event["score"]), event["created_at"]
    return PairState(epochs, live, value, voted_at)


def contribution(events: list[dict]) -> float:
    state = pair_state(events)
    if not state.open:
        return 0.0
    return state.value * epoch_factor(state.epochs)
