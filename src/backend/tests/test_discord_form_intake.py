import json
import time
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.test import SimpleTestCase

from apps.tickets import discord_form_intake as intake


class DiscordFormIntakeTests(SimpleTestCase):
    path = "/api/intake/discord-form"

    def setUp(self):
        self.signer = Ed25519PrivateKey.generate()
        public_key = self.signer.public_key().public_bytes_raw()
        self.enterContext(patch.object(intake, "PUBLIC_KEY", public_key))
        self.queue = self.enterContext(patch.object(intake, "queue_submission", return_value="accepted"))

    def submit(self, body, *, send_body=None, freshness=0):
        timestamp = str(int(time.time()) + freshness)
        signature = self.signer.sign(b"voc-discord-form-v1\n" + timestamp.encode() + b"\n" + body)
        return self.client.post(self.path, send_body if send_body is not None else body,
                                content_type="application/json",
                                headers={"X-Voc-Form-Time": timestamp, "X-Voc-Form-Signature": signature.hex()})

    def body(self, **overrides):
        data = {"guild": intake.GUILD_ID, "parent": intake.CHANNEL_ID, "thread": "100", "root": "200",
                "message": "200", "sender": "300", "name": "가상 고객", "category": "배송", "title": "테스트 문의",
                "content": "배송을 확인해 주세요.", "occurred_at": "2026-12-01T09:00:00+09:00"}
        return json.dumps(data | overrides, ensure_ascii=False).encode()

    def test_accepted_and_queued(self):
        response = self.submit(self.body())
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"event_id": "accepted"})
        self.assertEqual(self.queue.call_args.args[0]["occurred_at"], "2026-12-01T00:00:00+00:00")

    def test_attachment_only_initial_and_followup(self):
        for fields in ({}, {"message": "201", "title": ""}):
            self.assertEqual(self.submit(self.body(**fields, content="", attachment_ids=["44"])).status_code, 202)
        for ids in ([], ["44", "44"], [None], ["URL"], "45"):
            self.assertEqual(self.submit(self.body(content="", attachment_ids=ids)).status_code, 422)
        self.assertEqual(self.queue.call_count, 2)

    def test_modified_and_expired_signatures_never_queue(self):
        self.assertEqual(self.submit(self.body(), send_body=self.body(category="결제")).status_code, 401)
        self.assertEqual(self.submit(self.body(), freshness=-600).status_code, 401)
        self.queue.assert_not_called()

    def test_scope_and_form_validation(self):
        for overrides in ({"parent": "42"}, {"category": "기타"}, {"thread": intake.CHANNEL_ID},
                          {"title": ""}, {"message": "201", "title": "후속 문의"}):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.submit(self.body(**overrides)).status_code, 422)
        self.queue.assert_not_called()

    def test_signed_deletion_has_a_separate_payload(self):
        notice = {"event": "thread_delete", "guild": intake.GUILD_ID, "parent": intake.CHANNEL_ID,
                  "thread": "100", "root": "200", "actor": "300"}
        self.assertEqual(self.submit(json.dumps(notice | {"actor": None}).encode()).status_code, 422)
        self.queue.assert_not_called()
        self.assertEqual(self.submit(json.dumps(notice).encode()).status_code, 202)
        self.queue.assert_called_once_with(notice)
