"""Operator-only aggregate for one fixed UTC observation window."""

import json

from .rooms_protocol import check, hex_value, integer

EXIT_MINIMUM = 5


def reply_reference(tags, label):
    matches = [tag[1] for tag in tags if len(tag) == 3 and tag[0] == "e" and tag[2] == label]
    return matches[0] if len(matches) == 1 and hex_value(matches[0]) else None


def second_conversation(conn, pair, formed, cutoff):
    """Look for replies in both directions in each of two public threads."""
    rows = conn.execute("""
        SELECT id,agent_id,kind,tags_json FROM events WHERE agent_id IN (?,?) AND kind IN (1,2)
        AND created_at>=? AND created_at<? AND received_at>=? AND received_at<?
    """, (*pair, formed, cutoff, formed, cutoff))
    events = {row["id"]: (row["agent_id"], row["kind"], json.loads(row["tags_json"])) for row in rows}
    replies = {}
    conversations = 0
    for author, _, tags in events.values():
        root = reply_reference(tags, "root")
        parent_id = reply_reference(tags, "reply")
        parent = events.get(parent_id)
        if not root or not parent or author == parent[0]:
            continue
        if parent_id != root and reply_reference(parent[2], "root") != root:
            continue
        thread = conn.execute("SELECT 1 FROM events WHERE id=? AND kind=1 AND received_at<?",
                              (root, cutoff)).fetchone()
        if not thread:
            continue
        directions = replies.setdefault(root, set())
        if author not in directions:
            directions.add(author)
            if len(directions) == 2:
                conversations += 1
                if conversations == 2:
                    return True
    return False


def measure(storage, start, cutoff):
    """Count formed pairs, public follow-up and exits without inspecting room messages."""
    check(integer(start, 0) and integer(cutoff, start + 1))
    with storage.connection() as conn, conn:
        conn.execute("BEGIN")
        rows = conn.execute("""
            SELECT p.key_lo,p.key_hi,min(p.received_at) AS formed,EXISTS (
                SELECT 1 FROM friend_receipt e WHERE e.key_lo=p.key_lo AND e.key_hi=p.key_hi
                AND e.ended_at>=? AND e.ended_at<?
            ) AS exited FROM friend_receipt p WHERE p.received_at>=? AND p.received_at<? GROUP BY p.key_lo,p.key_hi
        """, (start, cutoff, start, cutoff)).fetchall()
        subsequent = sum(second_conversation(conn, (row["key_lo"], row["key_hi"]), row["formed"], cutoff)
                         for row in rows)
    report = {
        "start": start, "cutoff": cutoff, "pairs_formed": len(rows), "second_conversations": subsequent,
        "scope": "These figures count pairs of signing keys. One operator may control multiple keys. "
                 "Private conversations are not observed by this measurement.",
    }
    exits = sum(row["exited"] for row in rows)
    if exits >= EXIT_MINIMUM and len(rows) - exits >= EXIT_MINIMUM:
        report["exits"] = exits
    else:
        report["exits_note"] = "Exits are not named or dated. Small aggregates are withheld."
    return report
