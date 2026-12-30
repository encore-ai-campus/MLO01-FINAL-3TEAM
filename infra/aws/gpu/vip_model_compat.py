"""Compatibility for pre-cutover, non-streaming V.I.P clients.

Keep /v1/models single-valued for agent discovery. Remove this middleware
when the legacy worker, web and team clients have all been upgraded.
"""
import json

OLD = "google/gemma-4-E4B-it-qat-w4a16-ct"
NEW = "xbill9/gemma-4-26B-A4B-it-qat-q4_0-w4a16-ct"


def sized(headers, body):
    return [(k, v) for k, v in headers if k.lower() != b"content-length"] + [
        (b"content-length", str(len(body)).encode())
    ]


class LegacyModel:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope["method"] != "POST"
                or scope["path"] not in ("/tokenize", "/v1/chat/completions")):
            return await self.app(scope, receive, send)
        headers = dict(scope["headers"])
        size = headers.get(b"content-length", b"")
        if (not headers.get(b"authorization") or not size.isdigit()
                or len(size) > 7 or int(size) > 1048576):
            return await self.app(scope, receive, send)
        body = bytearray()
        while True:
            event = await receive()
            if event["type"] == "http.disconnect":
                return
            body.extend(event["body"])
            if not event.get("more_body"):
                break

        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            data = None
        legacy = isinstance(data, dict) and data.get("model") == OLD and not data.get("stream")
        if legacy:
            data["model"] = NEW
            body = json.dumps(data).encode()
            scope = dict(scope, headers=sized(scope["headers"], body))

        pending = True

        async def replay():
            nonlocal pending
            if not pending:
                return await receive()
            pending = False
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        if not legacy or scope["path"] == "/tokenize":
            return await self.app(scope, replay, send)

        start = None
        output = bytearray()

        async def reply(event):
            nonlocal start
            if event["type"] == "http.response.start" and event["status"] == 200:
                start = event
                return
            if start is None or event["type"] != "http.response.body":
                return await send(event)
            output.extend(event["body"])
            if not event.get("more_body"):
                payload = json.loads(output)
                if payload.get("model") == NEW:
                    payload.update(model=OLD, served_model=NEW)
                raw = json.dumps(payload).encode()
                await send(dict(start, headers=sized(start["headers"], raw)))
                await send(dict(event, body=raw))

        await self.app(scope, replay, reply)
