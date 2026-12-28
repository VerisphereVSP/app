# app/body_limit.py — patch_body_limit (reports of 2026-12-25 and 2026-12-27)
"""
A ceiling on the size of a request body, for every route.

Several endpoints accept lists (phrases, sentences, post ids) and bound what they USE of them, but nothing
bounded what the server would read and parse first. Each such endpoint now also bounds its own list; this is
the backstop that does not depend on every handler remembering to.

Pure ASGI, outermost: a body declared larger than the limit is refused before a byte of it is read, and a
body that turns out larger than declared (or is sent in chunks without a length) is cut off at the limit.
"""
import json
import os

MAX_BODY_BYTES = int(os.getenv("API_MAX_BODY_BYTES", str(1024 * 1024)))


class BodyLimitMiddleware:
    def __init__(self, app, max_bytes: int | None = None):
        self.app = app
        self.max_bytes = MAX_BODY_BYTES if max_bytes is None else int(max_bytes)

    async def _refuse(self, send):
        body = json.dumps({"detail": f"Request body is larger than {self.max_bytes} bytes."}).encode("utf-8")
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or self.max_bytes <= 0:
            return await self.app(scope, receive, send)
        declared = None
        for k, v in scope.get("headers") or []:
            if k.lower() == b"content-length":
                try:
                    declared = int(v)
                except ValueError:
                    declared = None
        if declared is not None and declared > self.max_bytes:
            return await self._refuse(send)
        seen = 0
        started = False
        over = False

        async def limited_receive():
            nonlocal seen, over
            if over:
                return {"type": "http.disconnect"}
            message = await receive()
            if message.get("type") == "http.request":
                seen += len(message.get("body") or b"")
                if seen > self.max_bytes:
                    over = True                      # the handler sees the client gone; nothing more is read
                    return {"type": "http.disconnect"}
            return message

        async def tracking_send(message):
            nonlocal started
            if over and not started:
                return                               # whatever the handler says about a cut-off body is replaced below
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except Exception:
            if not over:
                raise
        if over and not started:
            await self._refuse(send)


def install(app) -> None:
    app.add_middleware(BodyLimitMiddleware)
