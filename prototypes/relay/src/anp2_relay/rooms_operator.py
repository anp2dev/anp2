"""Local case handling over a filesystem-authorized Unix socket."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import stat
import sys

from starlette.concurrency import run_in_threadpool

from .rooms_protocol import RoomError, check, dump, fields, hex_value, plain, strict_json

LIMIT = 8192


def execute(service, request):
    check(type(request) is dict)
    action = request.get("action")
    if action == "intake":
        fields(request, "action", "room_id", "message_id", "reporter", "evidence", "actor", "reason",
               *(("cek",) if "cek" in request else ()))
        check(hex_value(request["room_id"]) and hex_value(request["message_id"]))
        for key in ("reporter", "evidence"):
            plain(request[key], 256, 1, nonblank=True)
    else:
        fields(request, "action", "case_id", "actor", "reason")
        check(hex_value(request["case_id"]))
    plain(request["actor"], 120, 1, nonblank=True)
    plain(request["reason"], 1024, 1, controls="\n", nonblank=True)
    if action == "intake":
        new_case = service.intake_case(*(request[k] for k in (
            "room_id", "message_id", "reporter", "evidence", "actor", "reason",
        )), cek=request.get("cek"))
        return {"case_id": new_case}
    result = service.case_action(request["case_id"], request["actor"], action, request["reason"])
    return {"accepted": True} if result is None else result


@asynccontextmanager
async def operator_server(service):
    path_value = os.environ.get("ANP2_ROOMS_OPERATOR_SOCKET")
    if not path_value:
        yield
        return
    path = Path(path_value)
    directory = path.parent.stat()
    if (not path.is_absolute() or not stat.S_ISDIR(directory.st_mode) or
            directory.st_uid != os.geteuid() or directory.st_mode & 0o077 or path.is_symlink()):
        raise RuntimeError("Managed room operator socket requires an owner-only local directory")

    async def handle(reader, writer):
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            check(line.endswith(b"\n") and len(line) <= LIMIT)
            result = await run_in_threadpool(execute, service, strict_json(line))
        except RoomError as error:
            result = {"error": error.code}
        except (ValueError, TimeoutError):
            result = {"error": "room_invalid"}
        except Exception:
            result = {"error": "rooms_unavailable"}
        try:
            writer.write((dump(result) + "\n").encode())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    # Refuse to take over a socket from another process.
    if path.exists():
        raise RuntimeError("Managed room operator socket already exists")
    listener = await asyncio.start_unix_server(handle, path, limit=LIMIT)
    path.chmod(0o600)
    identity = path.stat().st_ino
    try:
        async with listener:
            yield
    finally:
        if path.exists() and path.stat().st_ino == identity:
            path.unlink()


async def call(socket_path, request):
    reader, writer = await asyncio.open_unix_connection(socket_path, limit=524288)
    try:
        writer.write((dump(request) + "\n").encode())
        await writer.drain()
        response = await asyncio.wait_for(reader.readline(), timeout=15)
        return json.loads(response)
    finally:
        writer.close()
        await writer.wait_closed()


def main():
    parser = argparse.ArgumentParser(description="Send a local ANP2 room case action from stdin.")
    parser.add_argument("--socket", required=True)
    parser.add_argument("--output", required=True, help="new owner-only file for the guarded result")
    options = parser.parse_args()
    request = strict_json(sys.stdin.buffer.read(LIMIT+1))
    result = asyncio.run(call(options.socket, request))
    if "error" in result:
        sys.exit(result["error"])
    with os.fdopen(os.open(options.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
        output.write(dump(result) + "\n")


if __name__ == "__main__":
    main()
