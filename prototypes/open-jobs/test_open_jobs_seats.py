import json
import tempfile
import unittest
from pathlib import Path

if __package__:
    from .open_jobs import describe, generate, render_text, seat_line, seat_status
else:
    from open_jobs import describe, generate, render_text, seat_line, seat_status


NOW = 1_700_000_000
AS_OF = "2023-11-14T22:13:20Z"
DEMO = "transform.text.demo"


def request(number=1, *, tags=(), created_at=NOW, **data):
    return {"id": f"{number:064x}", "created_at": created_at, "tags": list(tags), "content": json.dumps(data)}


class OpenJobsSeatsTest(unittest.TestCase):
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
            f"As of {AS_OF}: 1 open to any key now, 0 reserved for a named key, "
            "0 hold expired (open to any key), 0 specialist\n\n"
            f"Task request\nID: {job['id']}\nFamily: other\nReward: Unspecified\n"
            f"Deadline: No deadline set\nTry: https://anp2.com/try/?task={job['id']}\n"
            f"Seat: anp2 accept {job['id']} on "
            "https://www.moltbook.com/post/00c9a6f3-b240-4579-87b4-0d1f6c982000\n"
            f"Seat line: {expected_line}\n"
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

    def test_generate_counts_only_published_jobs_in_existing_order(self):
        first_step = describe(request(4, cap=DEMO), NOW)
        reserved = describe(request(3, cap=DEMO, tags=[["bootstrap_for", "a" * 64]]), NOW)
        specialist = describe(request(1, cap="code.fix"), NOW)
        expiring = request(2, cap=DEMO, constraints={"deadline_unix": NOW - 1})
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
            "note": "first_step = a transform.text.demo request any key may accept now; "
                    "reserved = held for a named key or expiry unverified; "
                    "hold_expired = hold expired, open to any key; "
                    "specialist = needs a declared capability, challenge, proof or sample",
        })
        self.assertEqual(sum(seats[seat] for seat in ("first_step", "reserved", "hold_expired", "specialist")),
                         len(published["jobs"]))
        self.assertEqual(count, len(published["jobs"]))
        self.assertEqual(text.splitlines()[0],
                         f"As of {AS_OF}: 1 open to any key now, 1 reserved for a named key, "
                         "0 hold expired (open to any key), 1 specialist")
        self.assertNotIn(expired["id"], text)
        self.assertNotIn(expired["id"], html)
        for seat in ("first_step", "reserved", "specialist"):
            self.assertIn(f"<div><dt>Family</dt><dd>other</dd></div>\n"
                          f"    <div><dt>Seat</dt><dd>{seat}</dd></div>", html)

    def test_generate_counts_expired_and_unverified_holds(self):
        expired = request(tags=[["bootstrap_for", "a" * 64]], created_at=NOW - 3600, cap=DEMO)
        unverified = request(cap=DEMO, reserved_for="newcomer", reserved_until="invalid")
        for event, status, reserved, hold_expired in (
                (expired, "holder_expired", 0, 1), (unverified, "unverified", 1, 0)):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                job = describe(event, NOW)
                self.assertEqual(job["seat"], "reserved")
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
                                  seats["specialist"]), (0, reserved, hold_expired, 0))
                self.assertEqual(text.splitlines()[0],
                                 f"As of {AS_OF}: 0 open to any key now, {reserved} reserved for a named key, "
                                 f"{hold_expired} hold expired (open to any key), 0 specialist")
                line = published["jobs"][0]["seat_line"]
                self.assertIn(f" status={status} ", line)
                self.assertIn(f"\nSeat line: {line}\n", text)


if __name__ == "__main__":
    unittest.main()
