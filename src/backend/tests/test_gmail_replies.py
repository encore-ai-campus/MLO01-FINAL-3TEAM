import base64
from email import message_from_bytes, policy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from apps.tickets import delivery, gmail_oauth, gmail_reply as gmail, original_attachments


class GmailReplyTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(gmail, "SECRET_DIR", self.root))
        self.company, self.mailbox = str(uuid4()), "support@example.test"
        self.source = dict(company_id=self.company, source_kind="gmail", connection_id=self.mailbox,
                           source_event_id=str(uuid4()), source_message_id="gmail-message-9",
                           source_conversation_id="thread-1", original_subject="교환 문의", outbound_id=uuid4(),
                           reply_address="original@example.test")
        self.token = SimpleNamespace(client_id="fixture", client_secret="fixture", refresh_token="send-fixture")
        self.grant = gmail_oauth.verified_grant(self.company, self.mailbox, "send", self.token,
                                                [gmail.SCOPES["send"], "openid", "email"],
                                                {"email": self.mailbox, "email_verified": True})
        gmail_oauth.save(self.root, self.grant)

    def route(self, headers=()):
        source = self.source.copy()
        gmail.apply_headers(source, [{"name": k, "value": v}
                            for k, v in [("Message-ID", "<parent@example.test>"), *headers]])
        return source

    def test_reply_to_and_threading_match_the_preview(self):
        source = self.route([("Reply-To", '"고객, 지원" <customer@example.test>'),
                             ("References", "<first@example.test>\r\n <second@example.test>")])
        self.assertEqual(gmail.preview(source), {"recipient": "customer@example.test", "event": source["source_event_id"]})
        with patch.object(delivery, "request_json", side_effect=[{"access_token": "short"},
                          {"id": "accepted", "threadId": "thread-1"}]) as post:
            self.assertEqual(delivery.send_reply(source, "한국어 답변"), "accepted")
        url, data, _, _ = post.call_args.args
        payload = json.loads(data)
        mime = message_from_bytes(base64.urlsafe_b64decode(payload["raw"]), policy=policy.default)
        self.assertTrue(url.endswith("/users/me/messages/send"))
        self.assertEqual(payload["threadId"], "thread-1")
        self.assertEqual(mime["To"], "customer@example.test")
        self.assertEqual(mime["From"], self.mailbox)
        self.assertEqual(mime["References"], "<first@example.test> <second@example.test> <parent@example.test>")
        self.assertEqual(mime["In-Reply-To"], "<parent@example.test>")
        self.assertEqual(mime["Message-ID"], f"<ticats.{source['outbound_id'].hex}@example.test>")
        self.assertIsNone(mime["Cc"])
        self.assertIsNone(mime["Bcc"])

    def test_fallback_to_from_only_when_reply_to_is_absent(self):
        self.assertEqual(gmail.preview(self.route())["recipient"], "original@example.test")
        previous = self.route([("In-Reply-To", "<older@example.test>")])
        self.assertEqual(previous["references"], "<older@example.test> <parent@example.test>")
        for headers in ([("Reply-To", "")], [("Reply-To", "a@b.test, c@d.test")],
                        [("Reply-To", "a@b.test\r\nBcc: leak@example.test")],
                        [("Reply-To", "missing")], [("Reply-To", self.mailbox)],
                        [("Reply-To", "a@b.test"), ("reply-to", "other@d.test")],
                        [("Message-ID", "<duplicate@example.test>")], [("References", "<a@b.test> garbage")]):
            with self.subTest(headers=headers), patch.object(delivery, "request_json") as http:
                source = self.route(headers)
                self.assertEqual(gmail.preview(source)["error"], gmail.BAD_ROUTE)
                with self.assertRaises(delivery.DeliveryError):
                    delivery.send_reply(source, "본문")
                http.assert_not_called()

    def test_no_credential_fallback_across_mailboxes_tenants_or_purposes(self):
        with patch.dict("os.environ", {"TASK3_REPLY_CONNECTIONS": json.dumps({self.company: {"gmail": {self.mailbox: self.grant}}})}):
            for override in ({"company_id": str(uuid4())}, {"connection_id": "elsewhere@example.test"}):
                self.assertEqual(gmail.preview({**self.route(), **override})["error"], gmail.NOT_CONNECTED)
            path = gmail.grant_path(self.root, self.company, self.mailbox, "send")
            for overrides in ({"purpose": "read"}, {"mailbox": "other@example.test"}, {"company_id": str(uuid4())},
                              {"scopes": [gmail.SCOPES["send"], gmail.SCOPES["read"]]}, {"refresh_token": ""}):
                path.write_text(json.dumps({**self.grant, **overrides}))
                self.assertEqual(gmail.preview(self.route())["error"], gmail.NOT_CONNECTED)
            path.unlink()
            self.assertEqual(gmail.preview(self.route())["error"], gmail.NOT_CONNECTED)

    def test_external_attachments_use_only_registered_read_grant_and_inline_needs_none(self):
        file = {"data": None, "provider_id": "attachment-1"}
        with patch.object(original_attachments, "gmail_access_token") as refresh, patch.object(original_attachments, "get") as get:
            with self.assertRaises(OSError):
                original_attachments.gmail_content(self.source, file)
            self.assertEqual(original_attachments.gmail_content(self.source, {"data": "b2s"}), b"ok")
            get.assert_not_called()
            refresh.assert_not_called()
            self.token.refresh_token = "read-fixture"
            grant = gmail_oauth.verified_grant(self.company, self.mailbox, "read", self.token,
                                               [gmail.SCOPES["read"]], {"emailAddress": self.mailbox})
            gmail_oauth.save(self.root, grant)
            refresh.return_value = "reader"
            get.return_value = b'{"data":"b2s"}'
            self.assertEqual(original_attachments.gmail_content(self.source, file), b"ok")
            self.assertEqual(refresh.call_args.args[0]["refresh_token"], "read-fixture")
            self.assertEqual(get.call_args.args[1], "Bearer reader")

    def test_link_notice_is_a_separate_opt_in(self):
        with self.assertRaisesRegex(ValueError, gmail.NO_NOTICE):
            gmail.prepare(self.route(), notice=True)
        gmail_oauth.save(self.root, {**self.grant, "allow_link_notices": True})
        self.assertEqual(gmail.prepare(self.route(), notice=True)["purpose"], "send")

    def test_google_result_must_identify_the_expected_thread(self):
        for result in ({"id": "", "threadId": "thread-1"}, {"id": "sent", "threadId": "other"}):
            with self.subTest(result=result), patch.object(delivery, "request_json",
                       side_effect=[{"access_token": "token"}, result]) as post, self.assertRaises(delivery.DeliveryError) as exc:
                delivery.send_reply(self.route(), "본문")
            self.assertEqual(exc.exception.status, "unknown")
            self.assertEqual(post.call_count, 2)

    def test_refresh_with_unexpected_gmail_permissions_cannot_send(self):
        result = {"access_token": "unused", "scope": gmail.SCOPES["send"] + " " + gmail.SCOPES["read"]}
        with patch.object(delivery, "request_json", return_value=result) as post, self.assertRaises(delivery.DeliveryError) as exc:
            delivery.send_reply(self.route(), "본문")
        self.assertEqual(exc.exception.status, "failed")
        self.assertEqual(post.call_count, 1)

    def test_enrollment_rejects_wrong_identity_or_scope_and_stores_only_offline_grant(self):
        for profile, scopes in (({"email": self.mailbox, "email_verified": False}, self.grant["scopes"]),
                                ({"email": "wrong@example.test", "email_verified": True}, self.grant["scopes"]),
                                ({"email": self.mailbox, "email_verified": True}, [gmail.SCOPES["read"]])):
            with self.assertRaises(ValueError):
                gmail_oauth.verified_grant(self.company, self.mailbox, "send", self.token, scopes, profile)
        path = gmail.grant_path(self.root, self.company, self.mailbox, "send")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("access_token", json.loads(path.read_text()))
