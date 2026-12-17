from datetime import datetime, timedelta, timezone
import json
from urllib.error import HTTPError

import pytest

from tools import anp2_cloudflare_usage as monitor

NOW = datetime(2026, 12, 17, 9, tzinfo=timezone.utc)


@pytest.mark.parametrize("metric", monitor.METRICS)
def test_usage_thresholds_wrap_and_deduplicate(metric):
    _, limit, period = monitor.METRICS[metric]
    state, stops, alerts = {}, [], []

    def stop(service):
        stops.append(service)
        return "D1 STOP"

    def run(percent, now=NOW):
        return monitor.check(state, {metric: limit * percent // 100}, now, stop,
                             lambda *args: alerts.append(args), lambda _: None)

    assert not run(69)
    assert not alerts and not stops
    assert not run(70)
    assert [alert[0] for alert in alerts] == ["warning"]
    assert not run(99)
    assert len(alerts) == 1 and not stops
    assert not run(100)
    assert [alert[0] for alert in alerts] == ["warning", "critical"]
    assert stops == ["Sites", "Tray"]
    assert "Sites STOP: D1 STOP" in alerts[-1][2] and "Tray STOP: D1 STOP" in alerts[-1][2]
    assert not run(100)
    assert len(alerts) == len(stops) == 2
    assert not run(70, NOW + timedelta(days=16 if period == "%Y-%m" else 1))
    assert len(alerts) == 3 and len(stops) == 2


def test_stop_retries_only_unconfirmed_switch_after_rollover():
    state, calls, alerts = {}, [], []

    def stop(service):
        calls.append(service)
        if calls == ["Sites"]:
            raise ValueError("temporarily unavailable")
        return "D1 STOP"

    assert monitor.check(state, {"workers": 100_000}, NOW, stop, lambda *args: alerts.append(args),
                         lambda _: None) == ["Sites STOP (ValueError)"]
    assert state["pending"] == ["Sites"]
    assert "pending confirmation" in alerts[0][2]
    assert not monitor.check(state, {}, NOW + timedelta(days=1), stop,
                             lambda *args: alerts.append(args), lambda _: None)
    assert calls == ["Sites", "Tray", "Sites"] and state["pending"] == []


def test_rollover_checks_day_and_month_again_after_analytics_delay(monkeypatch):
    boundary = NOW.replace(month=1, day=1, hour=0)
    early = boundary + timedelta(minutes=10)
    calls, stops, notices = [], [], []
    state = {"periods": {"workers": {"period": "2025-12-31", "threshold": 70},
                         "r2_a": {"period": "2025-12", "threshold": 70}}}
    datasets = {"workersInvocationsAdaptive": {"sum": {"requests": 100_000}},
                "r2OperationsAdaptiveGroups": {"dimensions": {"actionType": "PutObject"},
                                               "sum": {"requests": 1_000_000}}}

    def analytics(account, token, dataset, start, end):
        calls.append((dataset, start, end))
        return [datasets[dataset]] if ready and dataset in datasets else []

    def run(now):
        return monitor.check(state, {}, now, lambda system: stops.append(system) or "STOP",
                             lambda *args: notices.append(args), lambda _: None,
                             lambda window, include: monitor.measure("a", "t", now, window=window, include=include))

    monkeypatch.setattr(monitor, "analytics", analytics)
    ready = False
    assert not run(early)
    expected = [("r2OperationsAdaptiveGroups", boundary - timedelta(days=31), boundary),
                ("r2StorageAdaptiveGroups", boundary - timedelta(days=3), boundary),
                ("d1AnalyticsAdaptiveGroups", boundary - timedelta(days=1), boundary),
                ("workersInvocationsAdaptive", boundary - timedelta(days=1), boundary)]
    assert calls == expected and not stops and not notices
    ready = True
    assert not run(boundary + monitor.ANALYTICS_DELAY)
    assert calls == expected * 2
    assert stops == ["Sites", "Tray"]
    assert len(notices) == 2 and all(notice[0] == "critical" for notice in notices)
    assert "2025-12 UTC" in notices[0][2] and "2025-12-31 UTC" in notices[1][2]
    assert not run(boundary + timedelta(hours=3))
    assert calls == expected * 2 and len(notices) == 2


def test_failed_legacy_and_current_notices_survive_rollover_and_reload():
    state = {"periods": {"d1_rows": {"period": "2026-12-17", "threshold": 70, "notice": "Earlier warning"}}}
    stops, notices = [], []

    def unavailable(*args):
        raise OSError("notification service offline")

    save = lambda data: json.dumps(data)
    assert monitor.check(state, {"workers": 100_000}, NOW, stops.append, unavailable, save) == [
        "threshold notification (OSError)", "threshold notification (OSError)",
    ]
    state = json.loads(save(state))
    assert not monitor.check(state, {}, NOW + timedelta(days=1), stops.append,
                             lambda *args: notices.append(args), save)
    assert [item[0] for item in notices] == ["warning", "critical"]
    assert notices[0][2] == "Earlier warning" and "2026-12-17 UTC" in notices[1][2]
    assert state["notices"] == [] and stops == ["Sites", "Tray"]


def test_state_write_failure_still_attempts_both_stops_and_delivers_critical():
    stops, notices = [], []

    def save(_):
        raise OSError("disk full")

    assert monitor.check({}, {"workers": 100_000}, NOW, lambda system: stops.append(system) or "D1 STOP",
                         lambda *args: notices.append(args), save) == ["state persistence (OSError)"]
    assert stops == ["Sites", "Tray"]
    assert len(notices) == 1 and notices[0][0] == "critical"
    assert "Sites STOP: D1 STOP. Tray STOP: D1 STOP." in notices[0][2]


def test_watcher_queries_account_and_uses_both_switches_and_notifies(monkeypatch, tmp_path):
    state = tmp_path / "usage.json"
    for name, value in {"CF_ACCOUNT_ID": "account", "ANP2_SITES_D1_ID": "sites-db",
                        "ANP2_TRAY_D1_ID": "tray-db", "CF_ANALYTICS_TOKEN": "analytics",
                        "CF_SITES_D1_TOKEN": "sites-token", "CF_TRAY_D1_TOKEN": "tray-token",
                        "ANP2_CF_USAGE_STATE": str(state), "ANP2_NOTIFY_SH": str(tmp_path / "notify.sh")}.items():
        monkeypatch.setenv(name, value)
    calls = []
    operations = (("PutObject", 699_998), ("GetObject", 900), ("NewOperation", 2), ("DeleteObject", 80))
    storage = (("sites", 8, 700), ("tray", 8, 5300), ("tray", 7, 7500), ("other", 6, 300))
    data = {
        "r2OperationsAdaptiveGroups": [{"dimensions": {"actionType": action}, "sum": {"requests": count}}
                                      for action, count in operations],
        "r2StorageAdaptiveGroups": [
            {"dimensions": {"bucketName": bucket, "storageClass": "Standard", "datetime": f"2026-12-17T0{hour}:00:00Z"},
             "max": {"payloadSize": size, "metadataSize": 1}} for bucket, hour, size in storage
        ],
        "d1AnalyticsAdaptiveGroups": [{"sum": {"rowsWritten": 100_000, "rowsRead": 1234}}],
        "workersInvocationsAdaptive": [{"sum": {"requests": 69_000}}],
    }

    class Clock:
        @staticmethod
        def now(tz):
            assert tz == timezone.utc
            return NOW

    def request(url, payload, token):
        calls.append((url, payload, token))
        if url.endswith("/graphql"):
            dataset = next(key for key in data if key in payload["query"])
            groups = data[dataset] if payload["variables"]["end"] == "2026-12-17T09:00:00Z" else []
            return {"data": {"viewer": {"accounts": [{dataset: groups}]}}}
        return {"success": True, "result": [{"success": True}]}

    def notify(command, **options):
        notices.append(command[-3:])
        assert command[:2] == ["/bin/bash", "-c"] and 'anp2_notify "$2" "$3" "$4"' in command[2]
        assert command[4] == str(tmp_path / "notify.sh")

    notices = []
    monkeypatch.setattr(monitor, "request_json", request)
    monkeypatch.setattr(monitor, "datetime", Clock)
    monkeypatch.setattr(monitor.subprocess, "run", notify)
    totals, errors = monitor.measure("account", "analytics", NOW)
    assert not errors
    assert totals == {"r2_a": 700_000, "r2_b": 902, "r2_bytes": 6303, "d1_rows": 100_000, "d1_reads": 1234, "workers": 69_000}
    assert [call[1]["variables"]["start"] for call in calls] == [
        "2026-12-01T00:00:00Z", "2026-12-14T09:00:00Z", "2026-12-17T00:00:00Z", "2026-12-17T00:00:00Z",
    ]
    assert "rowsWritten rowsRead" in calls[-2][1]["query"]
    assert "scriptName" not in calls[-1][1]["query"] and "databaseId" not in calls[-2][1]["query"]
    assert monitor.main() == 0
    assert [(url.split("/")[-2], token) for url, body, token in calls[-2:] if "'STOP','1'" in body["sql"]] == [
        ("sites-db", "sites-token"), ("tray-db", "tray-token"),
    ]
    assert [notice[0] for notice in notices] == ["warning", "critical"]
    assert json.loads(state.read_text())["pending"] == []
    assert monitor.main() == 0 and len(notices) == 2

    data.pop("d1AnalyticsAdaptiveGroups")
    # A denied dataset still lets independent account metrics retain their alerts.
    def partial_request(url, payload, token):
        if "d1AnalyticsAdaptiveGroups" in payload["query"]:
            return {"errors": [{"message": "denied"}]}
        return request(url, payload, token)

    monkeypatch.setattr(monitor, "request_json", partial_request)
    totals, errors = monitor.measure("account", "analytics", NOW)
    assert "d1_rows" not in totals and totals["workers"] == 69_000
    assert errors == ["d1AnalyticsAdaptiveGroups (ValueError)"]


def test_d1_quota_error_uses_independent_worker_stop(monkeypatch):
    calls = []
    for key, value in {"ANP2_TRAY_D1_ID": "tray-db", "CF_TRAY_D1_TOKEN": "sql",
                       "CF_WORKERS_STOP_TOKEN": "workers"}.items():
        monkeypatch.setenv(key, value)

    def request(url, payload, token, method="POST"):
        calls.append((url, payload, token, method))
        if method == "POST":
            raise HTTPError(url, 429, "D1 quota exhausted", {}, None)
        return {"success": True, "result": {"name": "USAGE_STOP"}}

    monkeypatch.setattr(monitor, "request_json", request)
    assert monitor.pause("account", "Tray") == "Worker USAGE_STOP"
    assert calls[-1] == (monitor.API + "/accounts/account/workers/scripts/anp2-tray/secrets",
                         {"name": "USAGE_STOP", "text": "1", "type": "secret_text"}, "workers", "PUT")
