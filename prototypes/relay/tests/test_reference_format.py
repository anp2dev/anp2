import json

import pytest

from anp2_relay.events import Event
from anp2_relay.tasks import TaskWriteError, check_reference_format

TASK = "a" * 64
RESULT = "b" * 64


def _verdict(result_ref, result_id):
    return Event(id="c" * 64, agent_id="d" * 64, created_at=1, kind=53, sig="e" * 128,
                 tags=[["e", TASK, "root"], ["e", TASK, "verify"], ["e", result_ref, "result"]],
                 content=json.dumps({"task_id": TASK, "result_id": result_id, "verdict": "passed"}))


def test_full_ids_pass():
    check_reference_format(_verdict(RESULT, RESULT))


@pytest.mark.parametrize(("ref", "rid"), [(RESULT[:12], RESULT), (RESULT, RESULT[:12]), (RESULT.upper(), RESULT)])
def test_shortened_or_uppercase_ids_are_refused(ref, rid):
    with pytest.raises(TaskWriteError) as caught:
        check_reference_format(_verdict(ref, rid))
    assert caught.value.code == "invalid_event_reference"
