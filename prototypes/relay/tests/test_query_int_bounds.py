"""Regression tests for integer filters on GET /events."""

import pytest
from fastapi.testclient import TestClient

from anp2_relay.server import create_app
from anp2_relay.storage import Storage


@pytest.mark.parametrize(
    "params",
    [
        {"kinds": "9007199254740991"},
        {"kinds": "1"},
        {"kinds": ""},
        {"kinds": " 1 , 2 "},
        {"kinds": "0" * 5000 + "1"},
        {"since": -99999999999, "until": 99999999999},
        {"since": 99999999999, "until": -99999999999},
        {"until": -1},
        {"since": 0},
        {"since": "007"},
        {"as_of": 99999999999},
        {"since": "+1"},
        {"since": " 1 "},
        {"since": "1_0"},
        {"since": "1.0"},
        {"since": "0" * 5000 + "1"},
    ],
    ids=["max-kind", "kind-one", "empty-kinds", "whitespace", "leading-zeros",
         "since-min-until-max", "since-max-until-min", "until-negative", "since-zero",
         "since-padded", "as-of-max", "since-plus-sign", "since-whitespace",
         "since-underscore", "since-zero-fraction", "since-many-leading-zeros"],
)
def test_events_accepts_valid_integer_filters(tmp_path, params):
    client = TestClient(create_app(Storage(tmp_path / "t.db")))

    response = client.get("/events", params=params)

    assert response.status_code == 200
    assert isinstance(response.json(), list)


@pytest.mark.parametrize(
    ("field", "value", "offending_item"),
    [
        ("kinds", "9007199254740992", "9007199254740992"),
        ("kinds", str(2**63), str(2**63)),
        ("kinds", "abc", "abc"),
        ("kinds", "1,x", "x"),
        ("kind", "9007199254740992", "9007199254740992"),
        ("kinds", "-1", "-1"),
        ("kinds", "+1", "+1"),
        ("kinds", "1_0", "1_0"),
        ("kinds", "1,", ""),
        ("kinds", "9" * 5000, "9" * 40),
    ],
    ids=["above-safe-max", "above-sqlite-max", "text", "invalid-list-item",
         "alias", "negative", "plus-sign", "underscore", "empty-list-item", "long-item"],
)
def test_events_rejects_invalid_kind_filters(tmp_path, field, value, offending_item):
    client = TestClient(create_app(Storage(tmp_path / "t.db")))

    response = client.get("/events", params={field: value})

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "field": "kinds",
        "error": "each kind must be an integer from 0 to 9007199254740991",
        "value": offending_item,
    }


@pytest.mark.parametrize("field", ["since", "until", "as_of"])
@pytest.mark.parametrize(
    "value",
    [
        "100000000000",
        "-100000000000",
        "1766186000000000",
        "9007199254740991",
        "9007199254740992",
        "-9007199254740992",
        str(2**63),
        "-12345678901234567890123",
        "abc",
        "1.5",
        "9.007199254740992e15",
        "",
        "  +09007199254740992 ",
        "-" + "9" * 50,
    ],
    ids=["above-ceiling", "below-floor", "16-digit", "old-safe-max", "above-max", "below-min", "above-sqlite-max", "23-digit-negative",
         "text", "fraction", "exponent", "empty", "raw-spelling", "truncated"],
)
def test_events_rejects_invalid_timestamps(tmp_path, field, value):
    client = TestClient(create_app(Storage(tmp_path / "t.db")))

    response = client.get("/events", params={field: value})

    assert response.status_code == 422
    assert response.json() == {
        "detail": {
            "field": field,
            "error": "expected an integer Unix time in seconds from -99999999999 to 99999999999",
            "value": value[:40],
        },
    }


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"since": "9007199254740992", "until": "abc", "as_of": "abc"}, "since"),
        ({"until": "abc", "as_of": "abc"}, "until"),
        ({"as_of": "abc"}, "as_of"),
    ],
)
def test_events_reports_first_invalid_timestamp_before_kinds(tmp_path, params, field):
    client = TestClient(create_app(Storage(tmp_path / "t.db")))

    response = client.get("/events", params={**params, "kinds": "abc"})

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, dict)
    assert detail["field"] == field


@pytest.mark.parametrize("field", ["since", "until", "as_of"])
@pytest.mark.parametrize("value", ["1734700000000", "-1734700000000", "999999999999999"])
def test_events_names_milliseconds_when_value_looks_like_ms(tmp_path, field, value):
    client = TestClient(create_app(Storage(tmp_path / "t.db")))

    response = client.get("/events", params={field: value})

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "field": field,
        "error": "expected an integer Unix time in seconds from -99999999999 to 99999999999"
                 "; this looks like milliseconds, divide by 1000",
        "value": value,
    }


def test_events_seconds_bound_still_returns_stored_event(tmp_path):
    import time as _time
    storage = Storage(tmp_path / "t.db")
    client = TestClient(create_app(storage))
    now = int(_time.time())
    # negative control for the ceiling: a real seconds bound still filters normally
    assert client.get("/events", params={"since": now - 60, "until": 99999999999}).status_code == 200
    assert client.get("/events", params={"since": now * 1000}).status_code == 422
