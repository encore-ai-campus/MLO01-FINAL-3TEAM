from unittest.mock import patch

from django.test import Client, SimpleTestCase, override_settings
from django.urls import reverse

from apps.platform_operators import services
from apps.platform_operators.models import OperatorAccount, OperatorSession
from apps.platform_operators.router import OperatorDatabaseRouter


class PlatformOperatorTests(SimpleTestCase):
    @override_settings(OPERATOR_CONSOLE_ENABLED=False)
    def test_operator_paths_disabled_by_default(self):
        for name in ("login", "console"):
            self.assertEqual(self.client.get(reverse(f"platform_operators:{name}")).status_code, 404)
        self.assertNotContains(self.client.get(reverse("accounts:login")), "운영자 백오피스")

    @override_settings(OPERATOR_CONSOLE_ENABLED=True)
    def test_staff_login_links_directly_to_operator_login(self):
        response = self.client.get(reverse("accounts:login"))
        operator_url = reverse("platform_operators:login")
        self.assertContains(response, f'href="{operator_url}">운영자 백오피스</a>')
        self.assertContains(self.client.get(operator_url), "운영자 백오피스 로그인")

    @override_settings(OPERATOR_CONSOLE_ENABLED=True)
    def test_staff_cookie_does_not_authenticate_as_operator(self):
        self.client.cookies["voc_desk_session"] = "staff-only"
        response = self.client.get(reverse("platform_operators:console"))
        self.assertRedirects(response, reverse("platform_operators:login"))
        self.assertEqual(self.client.get("/operator-console/app.js").status_code, 404)

    @override_settings(OPERATOR_CONSOLE_ENABLED=True)
    def test_logout_preserves_staff_cookie_and_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.get(reverse("platform_operators:login"))
        client.cookies["voc_desk_session"] = "staff-only"
        client.cookies[services.COOKIE_NAME] = "operator-only"
        url = reverse("platform_operators:logout")
        with patch.object(services, "revoke_session") as revoke:
            self.assertEqual(client.post(url).status_code, 403)
            revoke.assert_not_called()
            response = client.post(url, {"csrfmiddlewaretoken": client.cookies["csrftoken"].value})
            revoke.assert_called_once_with("operator-only")
        self.assertRedirects(response, reverse("platform_operators:login"), fetch_redirect_response=False)
        self.assertNotIn("voc_desk_session", response.cookies)
        self.assertEqual(response.cookies[services.COOKIE_NAME]["max-age"], 0)

    def test_operator_schema_routes_only_to_its_own_database(self):
        router = OperatorDatabaseRouter()
        for model in (OperatorAccount, OperatorSession):
            self.assertEqual(router.db_for_read(model), "operators")
            self.assertEqual(router.db_for_write(model), "operators")
        self.assertFalse(router.allow_migrate("default", "platform_operators"))
        self.assertTrue(router.allow_migrate("operators", "platform_operators"))
        self.assertFalse(router.allow_migrate("operators", "accounts"))
