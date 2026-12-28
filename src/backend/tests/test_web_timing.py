from unittest import TestCase
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.staticfiles.storage import staticfiles_storage
from django.db.utils import ConnectionHandler
from django.test import SimpleTestCase, override_settings

from config import asgi, timing
from config.assets import LOGIN_FILES


class WebTimingTest(SimpleTestCase):
    def test_warmup_without_database(self):
        asgi.warm_login()

    async def test_header_once_without_changing_stream(self):
        sent = []

        async def send(message):
            sent.append(message)

        async def stream(scope, receive, send):
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"first", "more_body": True})
            await send({"type": "http.response.body", "body": b"last"})

        with patch.object(asgi, "django_application", stream):
            await asgi.application({"type": "http"}, None, send)
        headers = sent[0]["headers"]
        self.assertEqual(headers[0], (b"content-type", b"text/plain"))
        self.assertEqual(len(headers), 2)
        self.assertEqual(headers[1][0], b"x-vip-app-ms")
        self.assertGreaterEqual(float(headers[1][1]), 0)
        self.assertEqual([event["body"] for event in sent[1:]], [b"first", b"last"])

    async def test_separate_queries_across_async_and_thread_boundaries(self):
        connection = SimpleNamespace(execute_wrappers=[])
        for _ in range(2):
            timing.install_timer(None, connection)
        self.assertEqual(len(connection.execute_wrappers), 1)

        async def view(scope, receive, send):
            for _ in range(scope["count"]):
                await asyncio.to_thread(connection.execute_wrappers[0], lambda *args: None,
                                        "sensitive-sql", ["private"], False, {})
            await send({"type": "http.response.start", "status": 200})

        async def discard(message):
            pass

        with self.assertLogs("config.timing") as logs:
            await asyncio.gather(*(timing.timed_http(view, {"count": n, "path": "/private"},
                                                     None, discard) for n in (1, 3)))
        records = [json.loads(r.getMessage()) for r in logs.records]
        self.assertEqual(sorted(x["db_count"] for x in records), [1, 3])
        self.assertTrue(all(x["db_ms"] >= x["db_max_ms"] >= 0 for x in records))
        self.assertNotIn("private", str(records))
        self.assertNotIn("sensitive-sql", str(records))
        self.assertIsNone(timing.current.get())

    @override_settings(VIP_HASHED_LOGIN_ASSETS=True)
    def test_login_manifest(self):
        if not (settings.STATIC_ROOT / "staticfiles.json").is_file():
            self.skipTest("requires collectstatic in the web image")
        for name in LOGIN_FILES:
            url = staticfiles_storage.url(name)
            self.assertRegex(url, r"\.[a-f0-9]{12}\.[a-z]+$")
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertIn("immutable", response["Cache-Control"])
            response.close()
        self.assertEqual(staticfiles_storage.url("other.js"), "/static/other.js")
        self.assertContains(self.client.get("/login/"), staticfiles_storage.url("accounts/login.css"))


class QueryTimingTest(TestCase):
    def test_cursor_and_reconnection(self):
        # Private in-memory connection, no schema or external database.
        db = ConnectionHandler({"default": {
            "ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:",
        }})["default"]
        queries = timing.Queries()
        token = timing.current.set(queries)
        try:
            for _ in range(2):
                with db.cursor() as cursor:
                    cursor.execute("SELECT %s", [1])
                    self.assertEqual(cursor.fetchone(), (1,))
                db.connection.close()
                db.connection = None
            self.assertEqual(queries.count, 2)
        finally:
            timing.current.reset(token)
            if db.connection is not None:
                db.connection.close()
