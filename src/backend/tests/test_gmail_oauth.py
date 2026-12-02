import json
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from apps.tickets import gmail_oauth, gmail_reply as gmail


@skipUnless(find_spec("google_auth_oauthlib"), "Requires the operator's Gmail OAuth dependencies")
class GmailEnrollmentTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.client = root / "client.json"
        self.client.write_text(json.dumps({"installed": {
            "client_id": "example", "client_secret": "example",
            "auth_uri": "https://example.test/authorize", "token_uri": "https://example.test/token",
        }}))
        self.args = SimpleNamespace(company=str(uuid4()), mailbox="support@example.test", purpose="send",
                                    client=self.client, output_dir=root / "grants", allow_link_notices=True)
        self.grant = gmail.grant_path(self.args.output_dir, self.args.company, self.args.mailbox, "send")
        self.identity = {"email_verified": True, "email": self.args.mailbox}

    def enroll(self, scopes):
        from google.auth.transport.requests import AuthorizedSession
        from google_auth_oauthlib.flow import InstalledAppFlow
        from requests import Request, Response

        body = {"token_type": "Bearer", "access_token": "example", "refresh_token": "example", "expires_in": 3600}
        if scopes is not None:
            body["scope"] = " ".join(scopes)
        response = Response()
        response.status_code = 200
        response.request = Request("POST", "https://example.test/token").prepare()
        response._content = json.dumps(body).encode()

        # Keep the real Google flow and oauthlib token parser. Replace browser input and HTTP only.
        def exchange(flow, **kwargs):
            with patch.object(flow.oauth2session, "request", return_value=response):
                flow.fetch_token(code="example")
            return flow.credentials

        with patch.object(InstalledAppFlow, "run_local_server", exchange), patch.object(AuthorizedSession, "get") as get:
            get.return_value.status_code = 200
            get.return_value.json.return_value = self.identity
            gmail_oauth.enroll(self.args)
            get.assert_called_once_with("https://openidconnect.googleapis.com/v1/userinfo",
                                        timeout=10, allow_redirects=False)

    def test_google_scope_spelling_and_optional_openid(self):
        for identity_scopes in (["openid", gmail.EMAIL_SCOPE], ["openid", "email"], [gmail.EMAIL_SCOPE]):
            granted = [gmail.SCOPES["send"], *identity_scopes]
            with self.subTest(granted=granted):
                self.enroll(granted)
                saved = json.loads(self.grant.read_text())
                self.assertEqual(saved["scopes"], gmail.check_scopes(granted, "send"))
                self.assertTrue(saved["allow_link_notices"])
                self.assertNotIn("access_token", saved)

    def test_incomplete_or_excess_consent_preserves_existing_grant(self):
        valid = [gmail.SCOPES["send"], gmail.EMAIL_SCOPE]
        self.enroll(valid)
        previous = self.grant.read_bytes()
        for scopes in (None, ["email", "openid"], [gmail.SCOPES["send"]], [*valid, gmail.SCOPES["read"]]):
            with self.subTest(scopes=scopes), self.assertRaises(gmail_oauth.SendConsentError):
                self.enroll(scopes)
            self.assertEqual(self.grant.read_bytes(), previous)
        self.identity["email"] = "different@example.test"
        with self.assertRaisesRegex(ValueError, "Wrong mailbox"):
            self.enroll(valid)
        self.assertEqual(self.grant.read_bytes(), previous)
