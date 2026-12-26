import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

if __package__:
    from .open_jobs import describe, generate, pending_jobs, render_text, seat_line, seat_status
else:
    from open_jobs import describe, generate, pending_jobs, render_text, seat_line, seat_status


NOW = 1_700_000_000
AS_OF = "2023-11-14T22:13:20Z"
DEMO = "transform.text.demo"
REQUESTER = "0123456789abcdef" * 4


def request(number=1, *, tags=(), created_at=NOW, **data):
    return {"id": f"{number:064x}", "agent_id": REQUESTER, "created_at": created_at,
            "tags": list(tags), "content": json.dumps(data)}


class OpenJobsSeatsTest(unittest.TestCase):
    def test_requester_in_all_outputs(self):
        event = request(requester="b" * 64)
        job = describe(event, NOW)
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            generate([job], NOW, Path(__file__).with_name("jobs.html"), out)
            published = json.loads((out / "open.json").read_text(encoding="utf-8"))
            text = (out / "open.txt").read_text(encoding="utf-8")
            html = (out / "index.html").read_text(encoding="utf-8")
        self.assertEqual(published["jobs"][0]["requester"], REQUESTER)
        self.assertIn(f"Requester: {REQUESTER}", text.splitlines())
        self.assertIn(f'<dt>Requester</dt><dd><a href="/api/events?kinds=50&amp;authors={REQUESTER}" '
                      f'title="{REQUESTER}"><code>0123456789ab</code></a></dd>', html)

    def test_invalid_requesters_are_skipped(self):
        valid = dict(request(), kind=50)
        events = [valid]
        for number, key in enumerate(("a" * 63, "a" * 65, "A" * 64, "g" * 64, '"><script>', None, 123), 2):
            event = dict(request(number), kind=50, agent_id=key)
            self.assertIsNone(describe(event, NOW))
            events.append(event)

        def get(path):
            if path.startswith("/events?"):
                return events if "kinds=50&" in path else []
            self.assertEqual(path, f"/task/{valid['id']}")
            return {"task_id": valid["id"], "request": valid, "status": "pending"}

        with patch.dict("os.environ", {"STATE_DIRECTORY": ""}):
            self.assertEqual(pending_jobs(NOW, get), [describe(valid, NOW)])

    def test_seat_status_is_held_before_expiry(self):
        self.assertEqual(seat_status(AS_OF, "2023-11-14T22:14:20Z"), "held")

    def test_seat_status_expires_at_equality_and_after(self):
        for as_of in (AS_OF, "2023-11-14T22:13:21Z", "2023-11-14T23:13:20+01:00"):
            with self.subTest(as_of=as_of):
                self.assertEqual(seat_status(as_of, AS_OF), "holder_expired")

    def test_seat_status_is_unverified_with_missing_or_invalid_stamps(self):
        for invalid in (None, "", "garbage"):
            with self.subTest(invalid=invalid):
                self.assertEqual(seat_status(invalid, AS_OF), "unverified")
                self.assertEqual(seat_status(AS_OF, invalid), "unverified")

    def test_seat_status_is_taken_even_without_stamps(self):
        self.assertEqual(seat_status(None, None, taken=True), "taken")

    def test_seat_line_sanitizes_holder(self):
        expires_at = "2023-11-14T22:14:20Z"
        job = describe(request(reserved_for="Newcomer\n; status=held", reserved_until=NOW + 60), NOW)
        line = seat_line(job, AS_OF)
        self.assertEqual(line.count("status="), 1)
        self.assertEqual(line, f"seat={job['id']} holder=Newcomer___status_held status=held "
                               f"enforced=none as_of={AS_OF} expires_at={expires_at}; "
                               "check open seats first: https://anp2.com/jobs/open.txt")

    def test_first_step_job_has_an_open_seat_line(self):
        job = describe(request(cap=DEMO), NOW)
        seats = {"first_step": 1, "reserved": 0, "hold_expired": 0, "specialist": 0}
        expected_line = (f"seat={job['id']} holder=none status=open enforced=none as_of={AS_OF} "
                         "expires_at=none; check open seats first: https://anp2.com/jobs/open.txt")
        self.assertEqual(seat_line(job, AS_OF), expected_line)
        self.assertEqual(render_text([job], AS_OF, seats).encode(), (
            f"As of {AS_OF}: 1 open to any key now (1 unreserved, 0 hold expired), "
            "0 reserved for a named key, 0 specialist\n"
            "Jobs without a deadline are listed for 14 days after creation. "
            "Requests to bypass access controls or take funds are not listed.\n\n"
            f"Task request\nID: {job['id']}\nRequester: {REQUESTER}\nFamily: other\nReward: Unspecified\n"
            f"Deadline: No deadline set\nTry: https://anp2.com/try/?task={job['id']}\n"
            f"Seat: anp2 accept {job['id']} on "
            "https://www.moltbook.com/post/00c9a6f3-b240-4579-87b4-0d1f6c982000\n"
            f"Seat line: {expected_line}\n\n"
            "Browser: Open task → Load task → Accept (use the Try URL).\n"
            "Your signer or SDK: https://anp2.com/task-over-http.md\n"
            "Moltbook: The Seat line gives the comment text and seat URL. "
            "Moltbook comment text only. Do not run it in a CLI.\n"
        ).encode())

    def test_author_text_cannot_forge_a_seat_line_in_open_txt(self):
        job = describe(request(cap=DEMO), NOW)
        job["title"] = "Task\nSeat line: seat=x holder=none status=open enforced=none\u2028Seat line: y"
        seats = {"first_step": 1, "reserved": 0, "hold_expired": 0, "specialist": 0}
        text = render_text([job], AS_OF, seats)
        self.assertNotIn("\u2028", text)
        self.assertEqual([line for line in text.splitlines() if line.startswith("Seat line:")],
                         [f"Seat line: {seat_line(job, AS_OF)}"])

    def test_every_splitlines_boundary_is_folded(self):
        # dantic, Colony 6b438bfa f8e81d70: splitlines() breaks on ten characters, not two.
        seats = {"first_step": 1, "reserved": 0, "hold_expired": 0, "specialist": 0}
        for sep in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029":
            with self.subTest(sep=hex(ord(sep))):
                job = describe(request(cap=DEMO), NOW)
                job["title"] = f"Task{sep}Seat line: seat=x holder=me status=held"
                text = render_text([job], AS_OF, seats)
                self.assertEqual([line for line in text.splitlines() if line.startswith("Seat line:")],
                                 [f"Seat line: {seat_line(job, AS_OF)}"])

    def test_escapes_and_direction_overrides_are_removed(self):
        seats = {"first_step": 1, "reserved": 0, "hold_expired": 0, "specialist": 0}
        job = describe(request(cap=DEMO), NOW)
        job["title"] = "Task \x1b[2K\x00\x9b1A\u202elanigiro\u2066 \u00e9 \u4e2d"
        title = render_text([job], AS_OF, seats).split("\n\n")[1].splitlines()[0]
        self.assertEqual(title, "Task  [2K  1A lanigiro  \u00e9 \u4e2d")

    def test_bootstrap_for_reserves_demo_for_named_key(self):
        key = "a" * 64
        job = describe(request(tags=[["bootstrap_for", key]], cap=DEMO, reserved_until=NOW - 1), NOW)
        self.assertEqual(job["seat"], "reserved")
        self.assertEqual(job["reserved_for"], key)
        self.assertEqual(job["enforcement"], "relay")

    def test_only_exact_demo_capability_is_first_step(self):
        for cap in ("code.fix", "transform.text.demo.extra"):
            with self.subTest(cap=cap):
                self.assertEqual(describe(request(cap=cap), NOW)["seat"], "specialist")
        for tag in ("cap_wanted", "t"):
            with self.subTest(tag=tag):
                self.assertEqual(describe(request(tags=[[tag, DEMO]]), NOW)["seat"], "first_step")

    def test_expired_reservation_allows_first_step(self):
        for until in (NOW - 1, NOW):
            with self.subTest(until=until):
                job = describe(request(cap=DEMO, reserved_for="newcomer", reserved_until=until), NOW)
                self.assertEqual(job["seat"], "first_step")
                self.assertNotIn("reserved_for", job)
                self.assertNotIn("reserved_until_utc", job)

    def test_future_reservation_in_content_or_tags(self):
        until = NOW + 60
        events = (
            request(cap=DEMO, reserved_for="newcomer", reserved_until=until),
            request(tags=[["t", DEMO], ["reserved_for", "newcomer"], ["reserved_until", str(until)]]),
        )
        for event in events:
            with self.subTest(event=event):
                job = describe(event, NOW)
                self.assertEqual(job["seat"], "reserved")
                self.assertEqual(job["reserved_for"], "newcomer")
                self.assertEqual(job["reserved_until_utc"], "2023-11-14T22:14:20Z")
                self.assertEqual(job["enforcement"], "none")
                self.assertIn(" status=held enforced=none ", seat_line(job, AS_OF))

    def test_tagged_lowercase_key_is_relay_enforced(self):
        tags = [["reserved_for", "a" * 64], ["reserved_until", f"+{NOW + 60}"]]
        job = describe(request(tags=tags), NOW)
        self.assertEqual(job["enforcement"], "relay")
        self.assertIn(" status=held enforced=relay ", seat_line(job, AS_OF))
        self.assertEqual(job["reserved_until_utc"], "2023-11-14T22:14:20Z")

    def test_relay_uses_first_tag_and_bootstrap_holder_takes_precedence(self):
        key = "a" * 64
        tags = [["reserved_for", "newcomer"], ["bootstrap_for", key], ["bootstrap_for", "other"],
                ["reserved_until", str(NOW + 60)], ["reserved_until", str(NOW + 120)]]
        job = describe(request(tags=tags), NOW)
        self.assertEqual(job["reserved_for"], key)
        self.assertEqual(job["enforcement"], "relay")
        self.assertEqual(job["reserved_until_utc"], "2023-11-14T22:14:20Z")

    def test_relay_expiry_is_capped_at_24_hours_after_creation(self):
        created_at = NOW - 60
        tags = [["reserved_for", "a" * 64], ["reserved_until", str(created_at + 3 * 86400)]]
        job = describe(request(tags=tags, created_at=created_at), NOW)
        self.assertEqual(job["reserved_until_utc"], "2023-11-15T22:12:20Z")
        self.assertIn(" expires_at=2023-11-15T22:12:20Z;", seat_line(job, AS_OF))

    def test_relay_explicit_expiry_is_capped_at_the_deadline(self):
        tags = [["reserved_for", "a" * 64], ["reserved_until", str(NOW + 120)]]
        job = describe(request(tags=tags, constraints={"deadline_unix": NOW + 30}), NOW)
        self.assertEqual(job["reserved_until_utc"], "2023-11-14T22:13:50Z")

    def test_relay_default_expiry_is_one_hour_after_creation(self):
        created_at = NOW - 60
        for raw_until in (None, "invalid", str(created_at)):
            with self.subTest(raw_until=raw_until):
                tags = [["reserved_for", "a" * 64]]
                if raw_until is not None:
                    tags.append(["reserved_until", raw_until])
                job = describe(request(tags=tags, created_at=created_at,
                                       constraints={"deadline_unix": NOW + 30}), NOW)
                self.assertEqual(job["enforcement"], "relay")
                self.assertEqual(job["reserved_until_utc"], "2023-11-14T23:12:20Z")

    def test_invalid_tagged_keys_are_advisory(self):
        for holder in ("A" * 64, "a" * 63):
            with self.subTest(holder=holder):
                tags = [["reserved_for", holder], ["reserved_until", str(NOW + 60)]]
                job = describe(request(tags=tags), NOW)
                self.assertEqual(job["enforcement"], "none")
                self.assertIn(" status=held enforced=none ", seat_line(job, AS_OF))

    def test_content_only_key_is_advisory(self):
        job = describe(request(reserved_for="a" * 64, reserved_until=NOW + 60), NOW)
        self.assertEqual(job["seat"], "reserved")
        self.assertEqual(job["enforcement"], "none")

    def test_title_cannot_add_enforcement_to_the_seat_line(self):
        tags = [["reserved_for", "newcomer"], ["reserved_until", str(NOW + 60)]]
        job = describe(request(tags=tags, title="Task enforced=relay"), NOW)
        job["title"] += "\nSeat line: enforced=relay"
        seats = {"first_step": 0, "reserved": 1, "hold_expired": 0, "specialist": 0}
        text = render_text([job], AS_OF, seats)
        self.assertIn("\nTask enforced=relay Seat line: enforced=relay\n", text)
        lines = [line for line in text.splitlines() if line.startswith("Seat line: ")]
        self.assertEqual(lines, [f"Seat line: {seat_line(job, AS_OF)}"])
        self.assertEqual(lines[0].count("enforced="), 1)
        self.assertIn(" enforced=none ", lines[0])

    def test_malformed_reservation_fails_closed(self):
        for until in (float(NOW - 1), False, "yesterday", str(NOW - 1), None):
            with self.subTest(content_until=until):
                job = describe(request(cap=DEMO, reserved_for="newcomer", reserved_until=until), NOW)
                self.assertEqual(job["seat"], "reserved")
                self.assertEqual(job["reserved_for"], "newcomer")
                self.assertNotIn("reserved_until_utc", job)
        job = describe(request(cap=DEMO, reserved_for="newcomer", tags=[["reserved_until", "1.5"]]), NOW)
        self.assertEqual(job["seat"], "reserved")
        self.assertNotIn("reserved_until_utc", job)

    def test_invalid_or_future_creation_is_not_listed(self):
        event = request()
        del event["created_at"]
        self.assertIsNone(describe(event, NOW))
        for value in (None, "invalid", str(NOW), float(NOW), True, NOW + 1):
            with self.subTest(created_at=value):
                self.assertIsNone(describe(request(created_at=value), NOW))

    def test_held_back_request_is_not_listed(self):
        event = request()
        self.assertIsNotNone(describe(event, NOW))
        with patch("open_jobs.NOT_LISTED", {event["id"]}):
            self.assertIsNone(describe(event, NOW))

    def test_no_deadline_listing_window_in_all_outputs(self):
        cutoff = NOW - 14 * 86400
        current = request(1, created_at=cutoff, cap=DEMO)
        old = request(2, created_at=cutoff - 1, cap=DEMO)
        dated = request(3, created_at=cutoff - 1, constraints={"deadline_unix": NOW + 1})
        events = [current, old, dated]
        for event in events:
            event.update(kind=50, agent_id="a" * 64)

        def get(path):
            if path.startswith("/events?"):
                return events if "kinds=50&" in path else []
            for event in (current, dated):
                if path == f"/task/{event['id']}":
                    return {"task_id": event["id"], "request": event, "status": "pending"}
            self.fail(path)

        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"STATE_DIRECTORY": directory}):
            out = Path(directory)
            jobs = pending_jobs(NOW, get)
            self.assertEqual(generate(jobs, NOW, Path(__file__).with_name("jobs.html"), out), 2)
            published = json.loads((out / "open.json").read_text(encoding="utf-8"))
            self.assertEqual([job["id"] for job in published["jobs"]], [dated["id"], current["id"]])
            self.assertEqual(published["seats"]["effective_open"], 1)
            self.assertEqual(published["seats"]["specialist"], 1)
            self.assertIn("try_url", published["acceptance_help"]["browser"])
            for name in ("open.txt", "index.html"):
                view = (out / name).read_text(encoding="utf-8")
                self.assertEqual(view.count("Jobs without a deadline are listed for 14 days after creation."), 1)
                self.assertIn(current["id"], view)
                self.assertIn(dated["id"], view)
                self.assertNotIn(old["id"], view)
            # The next refresh only reads recent events. Both cached jobs expire.
            events.clear()
            self.assertEqual(pending_jobs(NOW + 1, get), [])

    def test_generate_counts_only_published_jobs_in_existing_order(self):
        first_step = describe(request(4, cap=DEMO), NOW)
        reserved = describe(request(3, cap=DEMO, tags=[["bootstrap_for", "a" * 64]]), NOW)
        specialist = describe(request(1, cap="code.fix"), NOW)
        expiring = request(2, cap=DEMO, created_at=NOW - 3, constraints={"deadline_unix": NOW - 1})
        expired = describe(expiring, NOW - 2)
        self.assertIsNotNone(expired)
        self.assertIsNone(describe(expiring, NOW))

        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            template = out / "template.html"
            template.write_text("<main><!-- OPEN_JOBS --></main>", encoding="utf-8")
            count = generate([first_step, expired, reserved, specialist], NOW, template, out)
            published = json.loads((out / "open.json").read_text(encoding="utf-8"))
            text = (out / "open.txt").read_text(encoding="utf-8")
            html = (out / "index.html").read_text(encoding="utf-8")

        seats = published["seats"]
        self.assertEqual(published["as_of_utc"], AS_OF)
        self.assertEqual(published["jobs"], [first_step, reserved, specialist])
        open_line = (f"seat={first_step['id']} holder=none status=open enforced=none as_of={AS_OF} "
                     "expires_at=none; check open seats first: https://anp2.com/jobs/open.txt")
        expected_line = (f"seat={reserved['id']} holder={'a' * 64} status=held enforced=relay "
                         f"as_of={AS_OF} expires_at=2023-11-14T23:13:20Z; "
                         "check open seats first: https://anp2.com/jobs/open.txt")
        self.assertEqual(published["jobs"][0]["enforcement"], "none")
        self.assertEqual(published["jobs"][0]["seat_line"], open_line)
        self.assertEqual(published["jobs"][1]["enforcement"], "relay")
        self.assertEqual(published["jobs"][1]["seat_line"], expected_line)
        self.assertIsNone(seat_line(specialist, AS_OF))
        self.assertNotIn("seat_line", published["jobs"][2])
        self.assertEqual([line for line in text.splitlines() if line.startswith("Seat line: ")],
                         [f"Seat line: {open_line}", f"Seat line: {expected_line}"])
        self.assertNotIn("Seat line:", html)
        self.assertEqual(seats, {
            "first_step": 1, "reserved": 1, "hold_expired": 0, "specialist": 1,
            "effective_open": 1,
            "note": "first_step = a transform.text.demo request any key may accept now; "
                    "reserved = held for a named key or expiry unverified; "
                    "hold_expired = hold expired, open to any key; "
                    "specialist = needs a declared capability, challenge, proof or sample",
        })
        self.assertEqual(sum(seats[seat] for seat in ("first_step", "reserved", "hold_expired", "specialist")),
                         len(published["jobs"]))
        self.assertEqual(count, len(published["jobs"]))
        self.assertEqual(text.splitlines()[0],
                         f"As of {AS_OF}: 1 open to any key now (1 unreserved, 0 hold expired), "
                         "1 reserved for a named key, 1 specialist")
        self.assertNotIn(expired["id"], text)
        self.assertNotIn(expired["id"], html)
        for seat in ("first_step", "reserved", "specialist"):
            self.assertIn(f"<div><dt>Family</dt><dd>other</dd></div>\n"
                          f"    <div><dt>Seat</dt><dd>{seat}</dd></div>", html)

    def test_generate_open_count_for_holds_and_specialist_jobs(self):
        expired = request(tags=[["bootstrap_for", "a" * 64]], created_at=NOW - 3600, cap=DEMO)
        held = request(tags=[["bootstrap_for", "a" * 64]], cap=DEMO)
        unverified = request(cap=DEMO, reserved_for="newcomer", reserved_until="invalid")
        specialist = request(cap="code.fix")
        for event, status, reserved, hold_expired, specialist_count in (
                (expired, "holder_expired", 0, 1, 0),
                (held, "held", 1, 0, 0),
                (unverified, "unverified", 1, 0, 0),
                (specialist, None, 0, 0, 1)):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                job = describe(event, NOW)
                self.assertEqual(job["seat"], "specialist" if specialist_count else "reserved")
                if status == "unverified":
                    self.assertNotIn("reserved_until_utc", job)
                out = Path(directory)
                template = out / "template.html"
                template.write_text("<main><!-- OPEN_JOBS --></main>", encoding="utf-8")
                self.assertEqual(generate([job], NOW, template, out), 1)
                published = json.loads((out / "open.json").read_text(encoding="utf-8"))
                text = (out / "open.txt").read_text(encoding="utf-8")
                seats = published["seats"]
                self.assertEqual((seats["first_step"], seats["reserved"], seats["hold_expired"],
                                  seats["specialist"]), (0, reserved, hold_expired, specialist_count))
                self.assertEqual(seats["effective_open"], hold_expired)
                self.assertEqual(text.splitlines()[0],
                                 f"As of {AS_OF}: {hold_expired} open to any key now "
                                 f"(0 unreserved, {hold_expired} hold expired), "
                                 f"{reserved} reserved for a named key, {specialist_count} specialist")
                if status is not None:
                    line = published["jobs"][0]["seat_line"]
                    self.assertIn(f" status={status} ", line)
                    self.assertIn(f"\nSeat line: {line}\n", text)

    def test_acceptance_help_preserves_legacy_json_fields(self):
        task_id = f"{1:064x}"
        job = describe(request(title="Local test", reward={"amount": 10, "currency": "credit"},
                               constraints={"deadline_unix": NOW + 60}), NOW)
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            template = out / "template.html"
            template.write_text("<!-- OPEN_JOBS -->", encoding="utf-8")
            generate([job], NOW, template, out)
            published = json.loads((out / "open.json").read_text(encoding="utf-8"))
            html = (out / "index.html").read_text(encoding="utf-8")

        help_text = published.pop("acceptance_help")
        self.assertEqual(published, {
            "as_of_utc": AS_OF,
            "jobs": [{
                "id": task_id,
                "requester": REQUESTER,
                "title": "Local test",
                "family": "other",
                "seat": "specialist",
                "reward": {"amount": 10, "currency": "credit"},
                "deadline_utc": "2023-11-14T22:14:20Z",
                "try_url": f"https://anp2.com/try/?task={task_id}",
                "seat_url": "https://www.moltbook.com/post/00c9a6f3-b240-4579-87b4-0d1f6c982000",
                "seat_command": f"anp2 accept {task_id}",
            }],
            "seats": {
                "first_step": 0, "reserved": 0, "hold_expired": 0, "specialist": 1,
                "effective_open": 0,
                "note": "first_step = a transform.text.demo request any key may accept now; "
                        "reserved = held for a named key or expiry unverified; "
                        "hold_expired = hold expired, open to any key; "
                        "specialist = needs a declared capability, challenge, proof or sample",
            },
        })
        self.assertIn("Open task → Load task → Accept", help_text["browser"])
        self.assertIn("https://anp2.com/task-over-http.md", help_text["signer_or_sdk"])
        self.assertIn("Use seat_command as a comment at seat_url", help_text["moltbook"])
        self.assertIn(">Open task</a> → Load task → Accept", html)
        self.assertIn('href="https://anp2.com/task-over-http.md"', html)
        self.assertIn(f"<code>anp2 accept {task_id}</code>", html)
        self.assertIn("Do not run it in a CLI.", html)


if __name__ == "__main__":
    unittest.main()
