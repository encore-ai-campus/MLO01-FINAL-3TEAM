import json
import unittest

from vip_model_compat import NEW, OLD, LegacyModel


class CompatTest(unittest.IsolatedAsyncioTestCase):
    async def exchange(self, model, status=200, path="/v1/chat/completions", stream=False):
        payload = json.dumps(dict(model=model, stream=stream, messages=["문의"])).encode()
        scope = dict(type="http", method="POST", path=path,
                     headers=[(b"authorization", b"Bearer test"), (b"content-length", str(len(payload)).encode())])
        chunks = iter([payload[:12], payload[12:]])
        events = []

        async def receive():
            part = next(chunks)
            return dict(type="http.request", body=part, more_body=len(part) == 12)

        async def send(event):
            events.append(event)

        async def api(scope, read, send):
            body = (await read())["body"]
            self.assertEqual(int(dict(scope["headers"])[b"content-length"]), len(body))
            self.assertEqual(dict(scope["headers"])[b"authorization"], b"Bearer test")
            self.assertEqual(json.loads(body)["model"], NEW if model == OLD and not stream else model)
            raw = json.dumps({"model": NEW} if status == 200 else {"error": "denied"}).encode()
            await send(dict(type="http.response.start", status=status,
                            headers=[(b"content-length", str(len(raw)).encode())]))
            await send(dict(type="http.response.body", body=raw[:4], more_body=True))
            await send(dict(type="http.response.body", body=raw[4:], more_body=False))

        await LegacyModel(api)(scope, receive, send)
        result = b"".join(e["body"] for e in events[1:])
        self.assertEqual(events[0]["status"], status)
        self.assertEqual(int(dict(events[0]["headers"])[b"content-length"]), len(result))
        return json.loads(result)

    async def test_alias(self):
        self.assertEqual(await self.exchange(OLD), {"model": OLD, "served_model": NEW})

    async def test_passthrough(self):
        self.assertEqual(await self.exchange(NEW), {"model": NEW})
        self.assertEqual(await self.exchange(OLD, 401), {"error": "denied"})
        self.assertEqual(await self.exchange("unknown", 404), {"error": "denied"})
        self.assertEqual(await self.exchange(OLD, path="/tokenize"), {"model": NEW})
        self.assertEqual(await self.exchange(OLD, stream=True), {"model": NEW})
