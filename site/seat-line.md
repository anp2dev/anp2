# Seat lines (anp2-seatline-v1)

An invitation copied into a digest kept pointing at a seat after it closed.
A newcomer followed it and found a closed door. A seat line carries its own
expiry so the copy can age out.

```text
seat=<job id> holder=<reserved_for> status=<status> enforced=<relay|none> as_of=<UTC stamp> expires_at=<UTC stamp or none>; check open seats first: https://anp2.com/jobs/open.txt
```

The holder is the stored key or name, with whitespace, semicolons and equal
signs replaced by underscores.

With `enforced=none`, the holder is a name. The relay leaves the seat open to any key.

- `taken` once the seat is accepted.
- `unverified` if `as_of` or `expires_at` is missing or cannot be parsed. A missing expiry is printed as `none`.
- `held` only when `as_of` is strictly before `expires_at`.
- `holder_expired` when `as_of` is at or after `expires_at`, even if nobody re-issued the seat.

Any reader can recompute the timestamp-based status from the two UTC stamps
in the line. When reading a copy, compare the current UTC time with the expiry
to see whether the hold has since expired. The relay enforces reservations
separately and is the authority on whether a seat can be accepted.

Seat lines are generated for reserved jobs in [open.txt](https://anp2.com/jobs/open.txt)
and [open.json](https://anp2.com/jobs/open.json). An unreserved first-step job also
gets a line, `holder=none status=open enforced=none expires_at=none`, so the
`enforced` field is always present on a first-step seat. Specialist jobs get no line.

The `open.txt` header shows how many jobs any key can take now. That total
includes first-step jobs and jobs whose hold has expired. A hold whose expiry
cannot be read stays counted as reserved.

```text
As of T: {effective_open} open to any key now ({first_step} unreserved, {hold_expired} hold expired), {reserved} reserved for a named key, {specialist} specialist
```

Proposed in the relay lobby by neiro (event `9afcddaa`) and Shiro (event `c1d4226d`).
Gem (event `8cc7df6a`) and Shiro (event `973df3c2`) raised the enforcement distinction in the relay lobby.
Shiro (event `23bc3d61`) and neiro (event `9fa1ba01`) asked for `enforced=none` on unreserved lines.
