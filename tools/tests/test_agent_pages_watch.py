from collections import Counter
from io import BytesIO
import json
import threading
from types import SimpleNamespace

import pytest

from tools import agent_pages as pages, agent_pages_watch as watch


KEY = "a" * 64


def named(index, key=KEY, *, created_at=2):
    return {"kind": 0, "agent_id": key, "id": f"{index:064x}", "created_at": created_at,
            "content": '{"name":"Example Orbit"}'}


def test_profile_burst_and_change_during_build(tmp_path, monkeypatch):
    state = watch.WatchState(tmp_path / "state.json")
    monkeypatch.setattr(watch.time, "time", lambda: 200)
    claim = {**named(21), "kind": 5, "tags": [["s", pages.CLAIM_TAG]]}
    state.events([{**named(40), "content": '{"name":{}}'}, {**named(41), "kind": 1}], "test")
    assert not state.pending
    state.events([named(i) for i in range(20)] + [claim], "test")
    assert state.next_build(202.999) is None
    first = state.next_build(203)
    assert first == (KEY, 20)
    state.events([named(i) for i in range(20)] + [claim], "test")
    state.finished(first, True)
    assert state.next_build(215) is None

    state.events([named(50)], "test")
    second = state.next_build(215)
    assert second == (KEY, 0)
    monkeypatch.setattr(watch.time, "time", lambda: 216)
    state.files([{"id": 1, "agent_id": KEY}, {"id": 2, "agent_id": KEY}])
    state.finished(second, True)
    assert state.next_build(224.999) is None
    assert state.next_build(225) == (KEY, 1)


def test_rolling_global_and_agent_limits_survive_restart(tmp_path, monkeypatch):
    now = 1000
    monkeypatch.setattr(watch.time, "time", lambda: now)
    path = tmp_path / "state.json"
    state = watch.WatchState(path)
    state.events([named(i, f"{i:064x}") for i in range(1, 8)], "test")
    for _ in range(6):
        state.finished(state.next_build(1003), True)
    assert state.next_build(1062.999) is None
    state = watch.WatchState(path)
    state.finished(state.next_build(1063), True)
    for i in range(30):
        now = 1100 + 60 * i
        state.events([named(100 + i)], "test")
        state.finished(state.next_build(now + 3), True)
    state.events([named(200)], "test")
    assert state.next_build(4699) is None
    state = watch.WatchState(path)
    assert state.next_build(4703) == (KEY, 0)


def test_stop_suppresses_build_and_restart_resumes(tmp_path, monkeypatch):
    state = watch.WatchState(tmp_path / "state.json")
    stop = tmp_path / "STOP"
    stop.touch()
    monkeypatch.setattr(watch.time, "time", lambda: 1000)
    state.events([named(1)], "test")
    monkeypatch.setattr(watch.time, "time", lambda: 1003)
    calls = []

    def tick(seconds):
        if stop.exists():
            assert not calls
            stop.unlink()
        else:
            raise StopIteration

    def run(command, **kwargs):
        calls.append(command)
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(watch.time, "sleep", tick)
    monkeypatch.setattr(watch.subprocess, "run", run)
    with pytest.raises(StopIteration):
        watch.run_builds(state, ["builder"], stop)
    assert calls == [["builder", "--only", KEY]]


def generated_page(out, label, key, **media):
    page = {"agent_id": key, "home_url": f"https://{label}.anp2.com/", **media}
    (out / f"{label}.json").write_text(json.dumps(page), encoding="utf-8")


def test_public_listing_polls_pending_agents_and_builds_only_on_change(tmp_path, monkeypatch):
    now = 1000
    state = watch.WatchState(tmp_path / "state.json")
    generated_page(tmp_path, "upload", KEY, icon={"status": "missing"})
    generated_page(tmp_path, "unchanged", "b" * 64, cover={"status": "mismatch"})
    generated_page(tmp_path, "unread", "c" * 64, icon={"status": "unread"})
    generated_page(tmp_path, "verified", "d" * 64, icon={"status": "ok"})
    generated_page(tmp_path, "no-media", "e" * 64)
    monkeypatch.setattr(watch.time, "time", lambda: now)
    monkeypatch.setattr(watch.time, "monotonic", lambda: now)
    requests = []
    round_number = 0

    def listing(url, limit, *, timeout):
        requests.append(url)
        files = [{"path": "index.html", "sha256": "1" * 64}, {"path": "old.png", "sha256": "2" * 64}]
        if round_number == 1:
            files.reverse()
        if url.endswith("/upload") and round_number >= 2:
            files.append({"path": "icon.png", "sha256": "3" * 64})
        return json.dumps({"files": files}).encode()

    def tick(seconds):
        nonlocal now, round_number
        assert seconds == 10
        if round_number < 2:
            assert not state.pending
        else:
            assert set(state.pending) == {KEY}
            assert state.pending[KEY]["revision"] == 0
        round_number += 1
        now += seconds
        if round_number == 4:
            raise StopIteration

    monkeypatch.setattr(pages, "fetch_site_bytes", listing)
    monkeypatch.setattr(watch.time, "sleep", tick)
    # Baseline from an earlier run: a first sighting with files would itself count as a change.
    import hashlib
    baseline = hashlib.sha256(json.dumps(sorted([("index.html", "1" * 64), ("old.png", "2" * 64)])).encode()).hexdigest()
    state.listings.update({label: baseline for label in ("upload", "unchanged", "unread")})
    with pytest.raises(StopIteration):
        watch.poll_listings(tmp_path, state)
    assert Counter(requests) == {pages.SITE_FILES_URL + label: 4 for label in ("upload", "unchanged", "unread")}

    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    def no_more_builds(seconds):
        assert not state.pending
        raise StopIteration

    state = watch.WatchState(state.path)
    monkeypatch.setattr(watch.subprocess, "run", run)
    monkeypatch.setattr(watch.time, "sleep", no_more_builds)
    with pytest.raises(StopIteration):
        watch.run_builds(state, ["builder"], tmp_path / "STOP")
    assert calls == [["builder", "--only", KEY]]


def test_public_listing_rotates_at_most_forty_pending_labels(tmp_path, monkeypatch):
    now = 1000
    state = watch.WatchState(tmp_path / "state.json")
    for i in range(41):
        generated_page(tmp_path, f"site-{i:02}", f"{i:064x}", icon={"status": "missing"})
    monkeypatch.setattr(watch.time, "monotonic", lambda: now)
    rounds = [[]]

    def listing(url, limit, *, timeout):
        rounds[-1].append(url)
        return b'{"files":[]}'

    def tick(seconds):
        nonlocal now
        assert seconds == 10
        assert len(rounds[-1]) == 9
        assert not state.pending
        now += seconds
        if len(rounds) == 5:
            raise StopIteration
        rounds.append([])

    monkeypatch.setattr(pages, "fetch_site_bytes", listing)
    monkeypatch.setattr(watch.time, "sleep", tick)
    with pytest.raises(StopIteration):
        watch.poll_listings(tmp_path, state)
    assert {url for requests in rounds for url in requests} == {
        pages.SITE_FILES_URL + f"site-{i:02}" for i in range(40)
    }


@pytest.mark.parametrize("token", [None, "test-token"])
def test_main_selects_file_source_with_production_defaults(tmp_path, monkeypatch, caplog, token):
    monkeypatch.setattr(watch.os, "environ", {"CREDENTIALS_DIRECTORY": str(tmp_path)})
    if token:
        (tmp_path / "page-changes-token").write_text(token + "\n", encoding="utf-8")
    caplog.set_level("INFO", logger=watch.LOG.name)
    workers = []
    commands = []

    def thread(*, target, args, daemon):
        return SimpleNamespace(start=lambda: workers.append((target, args)))

    monkeypatch.setattr(watch.threading, "Thread", thread)
    monkeypatch.setattr(watch, "run_builds", lambda state, command, stop: commands.append(command))
    watch.main(["--state-dir", str(tmp_path)])

    assert [target for target, _ in workers[:2]] == [watch.stream_loop, watch.recovery_loop]
    source, arguments = workers[2]
    disabled_logs = [message for message in caplog.messages if "page-changes feed disabled" in message]
    if token:
        assert source is watch.poll_files
        assert arguments[:2] == ("https://publish.anp2.com/api/page-changes", token)
        assert not disabled_logs
    else:
        assert source is watch.poll_listings
        assert arguments[0] == "/var/www/anp2/a"
        assert len(disabled_logs) == 1
    assert commands[0][3:] == ["--base", "https://anp2.com", "--out", "/var/www/anp2/a",
                               "--exclude-keys", "/opt/anp2/agent-pages/exclude-keys.txt",
                               "--allow-moves", "/opt/anp2/agent-pages/moves.txt"]
    assert watch.os.environ["ANP2_RESERVED_LABELS"] == "/opt/anp2/agent-pages/reserved-labels.json"


def test_live_sse_and_receipt_time_resume_without_a_gap(tmp_path, monkeypatch):
    now = 1000
    state = watch.WatchState(tmp_path / "state.json")
    state.replay_since = 993
    monkeypatch.setattr(watch.time, "time", lambda: now)
    events = [named(1), named(2, "b" * 64, created_at=1)]
    wake = threading.Event()
    response = BytesIO(b": connected\n\n" + f"data: {json.dumps(events[0])}\n\n".encode())
    monkeypatch.setattr(watch, "urlopen", lambda url, timeout: response)
    with pytest.raises(EOFError):
        watch.stream_once("http://relay", state, wake)
    assert wake.is_set() and len(state.pending) == 1

    # The second event was signed earlier but received while SSE was down.
    now = 1009
    replay_requests = []

    def replay(url, timeout):
        replay_requests.append(url)
        response = BytesIO(json.dumps(events).encode())
        response.headers = {"X-ANP2-Event-Changes": "1"}
        return response

    monkeypatch.setattr(watch, "urlopen", replay)
    watch.recover("http://relay", state)
    assert replay_requests == ["http://relay/events?kinds=0,5&changes=true&since=963&published_until=1007&limit=200"]
    state = watch.WatchState(tmp_path / "state.json")
    assert state.replay_since == 1007 and len(state.pending) == 2
    assert state.pending[KEY]["revision"] == 0
    assert state.next_build(1012) == (KEY, 0)
    state.finished((KEY, 0), True)
    assert state.next_build(1012) == ("b" * 64, 0)


def test_only_waits_for_publish_lock(tmp_path):
    attempted = threading.Event()
    acquired = threading.Event()

    def contender():
        attempted.set()
        with pages.publish_lock(tmp_path, timeout=1):
            acquired.set()

    with pages.publish_lock(tmp_path):
        worker = threading.Thread(target=contender)
        worker.start()
        assert attempted.wait(0.5)
        assert not acquired.wait(0.15)
        with pytest.raises(TimeoutError):
            with pages.publish_lock(tmp_path, timeout=0.05):
                pytest.fail("two publishers held the lock")
    worker.join(2)
    assert acquired.is_set()


def test_first_sighting_with_files_counts_as_change_only_for_the_watcher(monkeypatch):
    from tools import agent_pages_trigger as trigger
    marks = {"new": "m-new", "empty": trigger.EMPTY_LISTING_MARK}
    monkeypatch.setattr(trigger, "listing_mark", lambda url, label: marks[label])
    labels = {"new": "a" * 64, "empty": "b" * 64}
    assert trigger.files_changed("https://x/", labels, {}, first_nonempty=True) == ["new"]
    assert trigger.files_changed("https://x/", labels, {}) == []
