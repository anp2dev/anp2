"""Conditional GET for public JSON representations."""

import hashlib
import re

from fastapi import Request, Response
from fastapi.routing import APIRoute


_ENCODING_SUFFIX = re.compile(r'-(?:gzip|zstd|br)"$')
_TAG_ITEM = re.compile(r'[ \t]*(?:(?:W/)?("[\x21\x23-\x7e\x80-\xff]*")[ \t]*)?(?:,|\Z)')


def _matches(value: str, etag: str) -> bool:
    # Commas are valid inside quoted tags. Only a standalone wildcard matches all.
    if value.strip(" \t") == "*":
        return True
    cursor = 0
    matched = False
    while cursor < len(value):
        item = _TAG_ITEM.match(value, cursor)
        if item is None:
            return False
        # The reverse proxy may compress the body and append the encoding to the tag.
        matched = matched or _ENCODING_SUFFIX.sub('"', item[1] or "") == etag
        cursor = item.end()
    return matched


class RevalidatedJSONRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def conditional_get(request: Request) -> Response:
            response = await handle(request)
            digest = hashlib.sha256(response.body).hexdigest()[:32]
            etag = f'"{digest}"'
            response.headers.update({"ETag": etag, "Cache-Control": "no-cache"})
            validators = ",".join(request.headers.getlist("if-none-match"))
            if _matches(validators, etag):
                headers = {name: value for name, value in response.headers.items()
                           if name not in {"content-type", "content-length"}}
                return Response(status_code=304, headers=headers)
            return response

        return conditional_get
