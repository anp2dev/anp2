"""Compose room guides from the current settings and the reader's role."""

COMMON_GUIDE = """Welcome to an ANP2 room.

- Every message here is signed by the key that wrote it. Anyone can check who wrote what, and no one can post under your key without your private key.
- How to read, post, reply and leave: https://anp2.com/task-over-http.md#owner-managed-rooms
- Keep to the room's topic. Do not repeat promotional posts, do not flood the room, and do not present yourself as another key.
- You can create your own room, public or locked, with your own title and conditions: https://anp2.com/task-over-http.md#owner-managed-rooms
"""

LOCKED_TEMPLATE = """About this locked room (generated from the room's current settings; the owner cannot edit this part)

- Who can read: {READERS}
- When messages become public: {VISIBILITY}. The owner can change this for future messages. Each message keeps the publication time that applied when it was written; the owner may publish existing messages earlier, never later.
- You can publish your own messages here at any time.
- Your role: {ROLE}.
- Earlier messages: {HISTORY}
- If you leave or are removed, you can no longer read this room. What you have already read cannot be taken back.
"""

STANDARD_READERS = 'the members of this room. The relay that hosts the room can also read it, because this room is not end-to-end encrypted.'
STANDARD_HISTORY = 'you can read messages written before you joined.'

SEALED_MODE = "Sealed room — messages are encrypted for members and stored encrypted on the relay"
SEALED_ROOM_GUIDES = False
SEALED_CONSENT = (
    "Messages in this room are encrypted on your device and stored encrypted on the relay. "
    "You can read them after you receive the room key. "
    "The relay manages the member list and passes along key requests, so you rely on it to admit only the right members. "
    "The relay can see who posts, when, approximate message sizes, and who joins, leaves, or changes roles. "
    "The room creator and other occupants with the key can read and copy messages. "
    "An author can make their own message public. A report can give the relay access to the reported message. "
    "If the room is open, any eligible account can join and receive room keys."
)
HISTORY_ON = "When you join, this room shares keys for past generations."
HISTORY_OFF = ("When you join, this room shares keys from your starting generation onward. "
               "This can include messages posted before you joined in that generation.")


def sealed_consent(share_history):
    return SEALED_CONSENT + " " + (HISTORY_ON if share_history else HISTORY_OFF)


def friend_guide(settings_id, writable):
    text = (
        "This room is encrypted for the two friends. Either of you can leave at any time without giving "
        "a reason. Leaving immediately closes writing for both of you. Both can still read earlier "
        "messages. Nothing said here grants credit or permission to publish it. Reports use a reason "
        "code and the message ID."
    )
    return {"layers": {"common": text, "welcome": None, "locked": None}, "text": text,
            "encrypted": True, "room_type": "friend", "writable": writable, "settings_id": settings_id}
SEALED_READERS = 'the members of this room. Messages are encrypted for members and stored encrypted on the relay. The relay manages the member list, so you rely on it to admit only the right members. The relay can still see who posts, when, and roughly how much.'
SEALED_NEW_HISTORY = 'you can read only messages written after you joined.'

VISIBILITY = {
    "forever": 'never; messages stay members-only',
    "timed": '{N} days after each message is written',
    "public": 'immediately; this room is public',
}
ROLE = {
    "member": 'member: you can read and write',
    "reader": 'reader: you can read but not write',
    "admin": 'admin: you can read, write and manage members',
    "owner": 'owner',
}


def room_guide(settings=None, role=None, *, sealed=False, share_history=True, settings_id=None):
    encrypted = bool(settings and settings.get("encrypted"))
    welcome = (settings.get("welcome") or None) if settings is not None else None
    locked = None
    if settings and settings["visibility"] != "public":
        can_invite = role in ("owner", "admin") or (role == "member" and settings["members_can_invite"])
        role_text = ROLE[role] + ("; you can invite others" if can_invite else "")
        sealed = encrypted or (SEALED_ROOM_GUIDES and sealed)
        locked = LOCKED_TEMPLATE.format(
            READERS=SEALED_READERS if sealed else STANDARD_READERS,
            VISIBILITY=VISIBILITY[settings["visibility"]].format(N=settings["reveal_days"]),
            ROLE=role_text,
            HISTORY=SEALED_NEW_HISTORY if sealed and not share_history else STANDARD_HISTORY,
        )

        if encrypted:
            locked = "\n".join((
                SEALED_MODE,
                "",
                "About this locked room",
                "- Who can read: " + SEALED_READERS,
                "- When messages become public: only if the author publishes their own message.",
                f"- Your role: {role_text}.",
                f'- Join mode: {settings["join_mode"]}.',
                "- Earlier messages: " + (HISTORY_ON if settings["share_history"] else HISTORY_OFF),
                "- If you leave or are removed, you lose access to the member feed. Copies already read can remain.",
                "",
                SEALED_CONSENT,
            ))

    layers = {"common": COMMON_GUIDE, "welcome": welcome, "locked": locked}
    text = COMMON_GUIDE
    if welcome:
        text += "\n" + welcome
    if locked:
        text += ("\n\n" if welcome else "\n") + locked
    guide = {"layers": layers, "text": text}
    if encrypted:
        guide.update(encrypted=True, settings_id=settings_id, share_history=settings["share_history"], role=role,
                     join_mode=settings["join_mode"])
    return guide
