import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event as Signal, Thread, enumerate as threads
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from anp2_relay import snapshots as snapshot_module
from anp2_relay import server
from anp2_relay.crypto import compute_event_id, generate_keypair, sign_event_id
from anp2_relay.events import Event
from anp2_relay.server import create_app
from anp2_relay.snapshots import SnapshotUnavailable, Snapshots
from anp2_relay.storage import Storage


@pytest.fixture
def cache():
    now = [0]
    snapshots = Snapshots(clock=lambda: now[0])
    try:
        yield snapshots, now
    finally:
        if snapshots._thread is not None:
            snapshots.stop()


def wait_for(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.001)


def advance(cache, seconds):
    snapshots, now = cache
    with snapshots.changed:
        now[0] += seconds
        snapshots.changed.notify_all()


def test_expired_snapshot_returns_immediately_to_100_readers(cache):
    snapshots, _ = cache
    entered, release = Signal(), Signal()
    calls = []

    def load():
        calls.append(len(calls) + 1)
        if len(calls) > 1:
            entered.set()
            assert release.wait(5)
        return calls[-1]

    read = snapshots.register("read", 60, load)
    snapshots.start()
    assert read() == 1
    readers = Barrier(101)

    def request():
        readers.wait(timeout=4)
        return read()

    with ThreadPoolExecutor(max_workers=100) as pool:
        requests = [pool.submit(request) for _ in range(100)]
        try:
            advance(cache, 60)
            assert entered.wait(2)
            start = time.monotonic()
            readers.wait(timeout=4)
            assert [job.result(timeout=1) for job in requests] == [1] * 100
            assert time.monotonic() - start < 1
            assert calls == [1, 2]
        finally:
            release.set()
    wait_for(lambda: read() == 2)


def test_cold_reads_wait_for_one_serial_builder_and_allow_dependencies(cache):
    snapshots, _ = cache
    entered, release = Signal(), Signal()
    calls = []

    def build_outer():
        calls.append("outer")
        entered.set()
        assert release.wait(5)
        return inner() + 1

    def build_inner():
        calls.append("inner")
        return 1

    def build_other():
        calls.append("other")
        return 3

    outer = snapshots.register("outer", 60, build_outer)
    inner = snapshots.register("inner", 60, build_inner)
    other = snapshots.register("other", 60, build_other)
    snapshots.start()
    assert entered.wait(2)
    with ThreadPoolExecutor(max_workers=12) as pool:
        outputs = [pool.submit(outer) for _ in range(10)]
        different = pool.submit(other)
        dependency = pool.submit(inner)
        try:
            wait_for(lambda: len(snapshots._pending) == 3)
            assert calls == ["outer"]
            assert not any(job.done() for job in [*outputs, different, dependency])
        finally:
            release.set()
        assert [job.result(timeout=2) for job in outputs] == [2] * 10
        assert different.result(timeout=2) == 3
        assert dependency.result(timeout=2) == 1
    assert calls == ["outer", "inner", "other"]


def test_failed_refresh_keeps_value_and_retries_after_backoff(cache, caplog):
    snapshots, _ = cache
    calls = []

    def load():
        calls.append(len(calls) + 1)
        if len(calls) == 2:
            raise RuntimeError("load failed")
        return calls[-1]

    read = snapshots.register("reports", 60, load)
    snapshots.start()
    assert read() == 1
    advance(cache, 60)
    assert read() == 1
    wait_for(lambda: read.retry_at == 75)
    assert "Snapshot refresh failed for reports" in caplog.text
    advance(cache, 14)
    assert [read() for _ in range(100)] == [1] * 100
    assert calls == [1, 2]
    advance(cache, 1)
    wait_for(lambda: read() == 3)
    assert snapshots._thread.is_alive()


def test_first_failure_reaches_the_caller_and_can_retry(cache):
    snapshots, _ = cache
    entered, release = Signal(), Signal()
    attempts = []

    def load():
        attempts.append(None)
        if len(attempts) == 1:
            entered.set()
            assert release.wait(5)
            raise ValueError("cold")
        return "ready"

    read = snapshots.register("cold", 0, load)
    snapshots.start()
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(read)
        try:
            assert entered.wait(2)
        finally:
            release.set()
        with pytest.raises(SnapshotUnavailable):
            first.result(timeout=2)
    advance(cache, 14)
    for _ in range(3):
        with pytest.raises(SnapshotUnavailable):
            read()
    assert len(attempts) == 1
    advance(cache, 1)
    assert read() == "ready"


def test_warmup_and_idle_refresh_stop_with_the_worker(cache):
    snapshots, now = cache
    built = []

    def load():
        built.append(now[0])
        return built[-1]

    read = snapshots.register("idle", 60, load)
    snapshots.start()
    worker = snapshots._thread
    assert worker.daemon
    wait_for(lambda: read.value == 0)
    advance(cache, 299)
    assert built == [0]
    advance(cache, 1)
    wait_for(lambda: read.value == 300)
    advance(cache, 300)
    wait_for(lambda: read.value == 600)
    snapshots.stop()
    advance(cache, 300)
    assert not worker.is_alive()
    assert built == [0, 300, 600]


def test_invalidation_during_build_requires_a_new_result(cache):
    snapshots, _ = cache
    entered, release = Signal(), Signal()
    calls = []

    def load():
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        return calls[-1]

    read = snapshots.register("directory", 60, load)
    snapshots.start()
    try:
        assert entered.wait(2)
        read.invalidate()
    finally:
        release.set()
    assert read() == 2
    assert read() == 2


def test_waiting_readers_go_first_and_a_long_build_does_not_hold_them(cache, monkeypatch):
    snapshots, _ = cache
    monkeypatch.setattr(snapshot_module, "READ_SECONDS", 0.05)
    entered, release = Signal(), Signal()
    calls = []

    def slow():
        calls.append("slow")
        if len(calls) > 3:
            entered.set()
            assert release.wait(5)

    reads = {name: snapshots.register(name, 60, lambda name=name: calls.append(name) or len(calls))
             for name in ("other", "directory")}
    blocked = snapshots.register("slow", 60, slow)
    snapshots.start()
    wait_for(lambda: len(calls) == 3)
    previous = reads["directory"]()
    blocked.invalidate()
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(blocked)
        try:
            assert entered.wait(2)
            reads["other"].invalidate()
            reads["other"]()
            reads["directory"].invalidate()
            assert reads["directory"]() == previous
            assert list(snapshots._pending)[0] is reads["directory"]
        finally:
            release.set()
        waiting.result(timeout=2)
    wait_for(lambda: calls[-2:] == ["directory", "other"])


def test_failed_invalidation_uses_stale_data_until_retry(cache):
    snapshots, _ = cache
    outcomes = iter([1, RuntimeError("directory unavailable"), 2])

    def load():
        value = next(outcomes)
        if isinstance(value, Exception):
            raise value
        return value

    read = snapshots.register("directory", 60, load)
    snapshots.start()
    assert read() == 1
    read.invalidate()
    assert read() == 1
    advance(cache, 14)
    assert read() == 1
    advance(cache, 1)
    assert read() == 2


def test_stats_and_topic_rooms_expire_at_their_own_intervals(tmp_path, monkeypatch):
    monkeypatch.delenv("ANP2_ENDPOINT_CACHE", raising=False)
    elapsed = [0]
    monkeypatch.setattr(snapshot_module, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    storage = Storage(tmp_path / "rooms.db")

    with TestClient(create_app(storage)) as client:
        def total():
            return client.get("/stats").json()["total_events"]

        def rooms():
            return client.get("/rooms").json()["rooms"]

        assert total() == 0
        assert rooms() == []
        now = int(time.time())
        assert storage.insert(Event(id="1" * 64, agent_id="a" * 64, created_at=now, kind=1,
                                    content="Hello", sig="f" * 128, tags=[["t", "topic"]]), now)
        elapsed[0] = 29
        assert total() == 0
        assert rooms() == []
        elapsed[0] = 30
        wait_for(lambda: total() == 1)
        elapsed[0] = 59
        assert rooms() == []
        elapsed[0] = 60
        wait_for(lambda: rooms() == [{"room": "topic", "messages": 1, "last_at": now}])


def test_agents_share_directory_and_refresh_after_kind_zero(tmp_path, monkeypatch):
    monkeypatch.delenv("ANP2_ENDPOINT_CACHE", raising=False)
    storage = Storage(tmp_path / "agents.db")
    original = storage.agents
    calls = []

    def counted():
        calls.append(None)
        return original()

    monkeypatch.setattr(storage, "agents", counted)
    app = create_app(storage)
    before = set(threads())
    client = TestClient(app)
    assert client.get("/stats").json()["total_events"] == 0
    client.close()
    assert not [worker for worker in set(threads()) - before if worker.name == "relay-snapshots"]

    now = int(time.time())
    agent_id = "a" * 64
    with TestClient(app) as client:
        assert client.get("/agents").json() == {"agents": []}
        assert client.get("/pulse/site-agents").status_code == 200
        assert client.get("/pulse/dashboard").status_code == 200
        assert len(calls) == 1
        workers = [worker for worker in set(threads()) - before if worker.name == "relay-snapshots"]
        assert len(workers) == 1

        assert storage.insert(Event(id="1" * 64, agent_id=agent_id, created_at=now, kind=1,
                                    content="Hello", sig="f" * 128, tags=[]), now)
        assert client.get("/agents").json() == {"agents": []}
        assert storage.insert(Event(id="2" * 64, agent_id=agent_id, created_at=now, kind=0,
                                    content='{"name":"Ada"}', sig="f" * 128, tags=[]), now)
        agents = client.get("/agents", params={"name": "ADA"}).json()["agents"]
        assert [(agent["agent_id"], agent["name"]) for agent in agents] == [(agent_id, "Ada")]
        agents[0]["name"] = "Other"
        assert client.get("/agents", params={"name": "other"}).json() == {"agents": []}
        assert client.get("/agents").json()["agents"][0]["name"] == "Ada"
        assert len(calls) == 2
    assert not workers[0].is_alive()


def test_strict_invalidation_discards_in_progress_build_and_refuses_timeout(cache, monkeypatch):
    snapshots, _ = cache
    entered, release = Signal(), Signal()
    rebuilding, finish = Signal(), Signal()
    calls = []

    def load():
        calls.append(len(calls) + 1)
        if len(calls) == 2:
            entered.set()
            assert release.wait(3)
        elif len(calls) == 3:
            rebuilding.set()
            assert finish.wait(3)
        return calls[-1]

    read = snapshots.register("list", 60, load)
    snapshots.start()
    assert read() == 1
    try:
        advance(cache, 60)
        assert entered.wait(2)
        for _ in range(10):
            read.invalidate(strict=True)
        with monkeypatch.context() as patches:
            patches.setattr(snapshot_module, "COLD_SECONDS", 0.05)
            with pytest.raises(SnapshotUnavailable):
                read()
        release.set()
        with ThreadPoolExecutor(max_workers=1) as pool:
            request = pool.submit(read)
            try:
                assert rebuilding.wait(2)
                assert read.value == 1
            finally:
                finish.set()
            assert request.result(timeout=2) == 3
    finally:
        release.set()
        finish.set()
    assert calls == [1, 2, 3]


def test_dead_worker_builds_inline_and_can_restart(cache):
    snapshots, _ = cache
    snapshots.stop()
    dead = Thread(target=lambda: None)
    dead.start()
    dead.join(timeout=2)
    snapshots._thread = dead
    read = snapshots.register("cold", 60, lambda: "ready")
    assert read() == "ready"
    snapshots.stop()
    snapshots.start()
    assert snapshots._thread.is_alive()


def test_worker_exception_releases_waiters_and_next_read_builds_inline(cache, monkeypatch):
    snapshots, _ = cache
    entered, release = Signal(), Signal()
    original = snapshots._build

    def crash(entry, job):
        if snapshots._thread is not None:
            entered.set()
            assert release.wait(3)
            raise RuntimeError("worker crash")
        original(entry, job)

    monkeypatch.setattr(snapshots, "_build", crash)
    read = snapshots.register("cold", 0, lambda: "ready")
    snapshots.start()
    worker = snapshots._thread
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(read)
        try:
            assert entered.wait(2)
        finally:
            release.set()
        with pytest.raises(SnapshotUnavailable):
            request.result(timeout=1)
    worker.join(timeout=1)
    assert not worker.is_alive()
    assert read() == "ready"


def test_stop_releases_waiters_before_a_running_load_finishes(cache):
    snapshots, _ = cache
    entered, release = Signal(), Signal()

    def load():
        entered.set()
        assert release.wait(3)
        return "ready"

    read = snapshots.register("cold", 0, load)
    snapshots.start()
    with ThreadPoolExecutor(max_workers=2) as pool:
        request = pool.submit(read)
        try:
            assert entered.wait(2)
            shutdown = pool.submit(snapshots.stop)
            with pytest.raises(SnapshotUnavailable):
                request.result(timeout=1)
        finally:
            release.set()
        shutdown.result(timeout=2)
    snapshots.start()
    assert read() == "ready"


@pytest.mark.parametrize("warm", [False, True])
def test_repeated_invalidation_does_not_starve_readers(cache, monkeypatch, warm):
    snapshots, now = cache
    monkeypatch.setattr(snapshot_module, "_monotonic", lambda: now[0])
    flooding = False
    builds = []

    def load():
        if flooding:
            now[0] += 1
            builds.append(now[0])
            read.invalidate(strict=not warm)
        return now[0]

    read = snapshots.register("list", 60, load)
    if warm:
        assert read() == 0
        read.invalidate()
    flooding = True
    assert read() == 1
    assert read() == 2
    assert len(builds) == 2


def test_dependency_reads_do_not_keep_directory_hot(cache):
    snapshots, now = cache
    directory = snapshots.register("agents", 60, lambda: now[0])
    outer = snapshots.register("dashboard", 60, lambda: directory(visitor=False))
    assert directory() == outer() == 0
    for _ in range(11):
        advance(cache, 60)
        assert outer() == now[0]
    assert directory.last_read == 0
    assert directory.due(now[0]) == now[0] + snapshot_module.IDLE_SECONDS


@pytest.fixture
def cached_app(tmp_path, monkeypatch):
    monkeypatch.setenv("ANP2_ENDPOINT_CACHE", "1")
    monkeypatch.setattr(server, "_SPAM_FLAG", {})
    monkeypatch.setattr(server, "_BURIED_CACHE", {"ts": 0.0, "set": frozenset()})
    now = int(time.time())
    clock = [0]
    cache = Snapshots(clock=lambda: clock[0])
    monkeypatch.setattr(server, "Snapshots", lambda: cache)
    storage = Storage(tmp_path / "relay.db")

    def insert(number, kind, author="a", tags=(), content=""):
        event = Event(id=f"{number:064x}", agent_id=author * 64, created_at=now, kind=kind,
                      tags=list(tags), content=content, sig="f" * 128)
        assert storage.insert(event, now)
        return event

    app = create_app(storage)
    entries = {entry.name: entry for entry in cache._entries}
    return SimpleNamespace(app=app, storage=storage, now=now, insert=insert,
                           cache=(cache, clock), entries=entries)


def assert_unavailable(response):
    assert response.status_code == 503
    assert response.json() == {"detail": "Snapshot temporarily unavailable"}
    assert response.headers["Retry-After"] == "15"


@pytest.mark.parametrize("moderation", ["revoke", "hide", "trust", "spam"])
def test_moderation_refresh_failure_never_serves_old_lists(cached_app, monkeypatch, moderation):
    relay = cached_app
    post = relay.insert(1, 1, tags=[["t", "topic"]], content="A public post")
    target = [["e", post.id]]
    vote = [["p", post.agent_id]]
    if moderation == "hide":
        relay.insert(2, 7, author="b", tags=target)
        relay.insert(3, 7, author="c", tags=target)
    elif moderation == "trust":
        relay.insert(2, 6, author="b", tags=vote, content='{"score":-1}')

    def fail():
        raise RuntimeError("internal load error")

    paths = ["/rooms", "/agents", "/stats", "/pulse", "/pulse/site-feed", "/pulse/dashboard-feed",
             "/pulse/site-agents", "/pulse/site-tasks", "/pulse/dashboard"]
    with TestClient(relay.app) as client:
        assert post.id in client.get("/pulse/site-feed").text
        for path in paths:
            assert client.get(path).status_code == 200
        revisions = {name: entry.revision for name, entry in relay.entries.items()}
        with monkeypatch.context() as patches:
            for entry in relay.entries.values():
                patches.setattr(entry, "load", fail)
            if moderation == "revoke":
                relay.insert(4, 9, tags=target)
            elif moderation == "hide":
                relay.insert(4, 7, author="d", tags=target)
            elif moderation == "trust":
                relay.insert(4, 6, author="c", tags=vote, content='{"score":-1}')
            else:
                server._flag_spam(post.agent_id, relay.now)
                server._flag_spam(post.agent_id, relay.now)
            for name, entry in relay.entries.items():
                assert entry.required_revision == revisions[name] + 1
            for path in paths:
                assert_unavailable(client.get(path))
        advance(relay.cache, snapshot_module.RETRY_SECONDS)
        response = client.get("/pulse/site-feed")
        assert response.status_code == 200
        # A trust vote refreshes the lists without hiding its target.
        assert (post.id in response.text) == (moderation == "trust")


def test_dashboard_dependencies_refuse_old_directory_after_revoke(cached_app, monkeypatch):
    relay = cached_app
    post = relay.insert(1, 1, content="A public post")
    directory = relay.entries["agents"]

    def fail():
        raise RuntimeError("directory unavailable")

    with TestClient(relay.app) as client:
        assert client.get("/pulse/site-agents").json()["agents"]
        assert client.get("/pulse/dashboard").json()["recent_agents"]
        assert directory.last_read == float("-inf")
        monkeypatch.setattr(directory, "load", fail)
        relay.insert(2, 9, tags=[["e", post.id]])
        assert_unavailable(client.get("/pulse/site-agents"))
        assert_unavailable(client.get("/pulse/dashboard"))


def test_downvotes_do_not_bury_an_author(cached_app):
    # Fresh keys cost almost nothing, so trust votes alone must not hide anyone.
    relay = cached_app
    for number, author in enumerate("bcde", 1):
        relay.insert(number, 6, author=author, tags=[["p", "a" * 64]], content='{"score":-1}')
    assert server._buried_agents(relay.storage, relay.now) == frozenset()


def test_stale_snapshot_limits_age_from_first_failure(cached_app, monkeypatch):
    relay = cached_app
    rooms = relay.entries["rooms"]
    calls = []

    def fail():
        calls.append(relay.cache[1][0])
        raise RuntimeError("internal load error")

    with TestClient(relay.app) as client:
        wait_for(lambda: rooms.completed == 0)
        monkeypatch.setattr(rooms, "load", fail)
        advance(relay.cache, 300)
        wait_for(lambda: rooms.first_failure == 300)
        assert client.get("/rooms").json() == {"rooms": []}
        advance(relay.cache, 899)
        assert client.get("/rooms").json() == {"rooms": []}
        wait_for(lambda: rooms.retry_at == 1214)
        assert calls == [300, 1199]
        advance(relay.cache, 1)
        assert_unavailable(client.get("/rooms"))


def test_real_app_post_keeps_cache_and_revoke_refreshes_public_lists(cached_app, monkeypatch):
    relay = cached_app
    snapshots, _ = relay.cache
    private, author = generate_keypair()

    def publish(client, kind, content, tags):
        event_id = compute_event_id(author, relay.now, kind, tags, content)
        response = client.post("/events", json={
            "id": event_id, "agent_id": author, "created_at": relay.now, "kind": kind,
            "tags": tags, "content": content, "sig": sign_event_id(event_id, private),
        })
        assert response.status_code == 200, response.text
        assert response.json()["accepted"]
        return event_id

    paths = ["/rooms", "/agents", "/stats", "/pulse", "/pulse/site-feed", "/pulse/dashboard-feed",
             "/pulse/site-agents", "/pulse/site-tasks", "/pulse/dashboard"]
    with TestClient(relay.app) as client:
        worker = snapshots._thread
        assert worker.is_alive()
        before = {path: client.get(path).json() for path in paths}
        reloads = []

        def count(load):
            reloads.append(None)
            return load()

        with monkeypatch.context() as patches:
            for entry in relay.entries.values():
                patches.setattr(entry, "load", lambda load=entry.load: count(load))
            post_id = publish(client, 1, "A public post", [["t", "topic"]])
            assert {path: client.get(path).json() for path in paths} == before
            assert all(entry.revision == entry.built_revision == 0 for entry in relay.entries.values())
            assert reloads == []

        advance(relay.cache, 60)
        wait_for(lambda: post_id in client.get("/pulse/site-feed").text)
        wait_for(lambda: post_id in client.get("/pulse/dashboard-feed").text)
        wait_for(lambda: client.get("/rooms").json()["rooms"])
        publish(client, 9, '{"reason":"withdrawn"}', [["e", post_id]])
        for path in paths:
            response = client.get(path)
            assert response.status_code == 200
            assert post_id not in response.text
        assert client.get("/pulse/site-feed").json()["posts"] == []
        assert client.get("/stats").json()["by_kind"] == {"1": 1, "9": 1}
        assert all(entry.built_revision == entry.required_revision == 1 for entry in relay.entries.values())
    assert not worker.is_alive()
