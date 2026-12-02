from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.test import SimpleTestCase
from django.urls import reverse


class WorkspacePageTests(SimpleTestCase):
    def test_workspace_requires_staff_session(self):
        for url in (
            "/home/", "/inbox/", "/inbox/?request=9020aca7-1794-430f-b1b5-8173b1b353ea",
            "/analytics/?preview=administrator", "/analytics/?preview=team-lead",
            "/analytics/?preview=overview-only",
        ):
            with self.subTest(url=url):
                response = self.client.get(url, follow=True)
                self.assertEqual(response.status_code, 200)
                target = urlsplit(response.redirect_chain[-1][0])
                self.assertEqual(target.path, "/login/")
                self.assertEqual(parse_qs(target.query).get("next"), [url])

    @patch("apps.preferences.presentation.views.current_actor")
    def test_legacy_settings_entry_redirects_to_account(self, actor):
        self.assertRedirects(self.client.get("/settings/"), reverse("accounts:account"), fetch_redirect_response=False)
        actor.assert_called_once()

    @patch("apps.workspace.presentation.views.current_actor", return_value={"name": "상담사", "email": "staff@example.org"})
    def test_home_is_rendered_server_side(self, actor):
        self.assertContains(self.client.get("/home/"), "상담사님의 오늘 업무")

    @patch("apps.workspace.presentation.views.current_actor", return_value={
        "name": "관리자", "email": "admin@example.org", "role": "admin", "visible_sidebar": ["inbox", "analytics"],
        "restricted_menu_codes": [],
    })
    def test_settings_navigation_follows_analytics_and_links_to_django(self, actor):
        response = self.client.get("/home/")
        self.assertContains(response, '<details class="desk-settings-menu">')
        self.assertContains(response, 'class="desk-nav-item desk-nav-subitem" href="/settings/account/"')
        self.assertNotContains(response, 'href="/settings/"')
        self.assertNotContains(response, "07-SettingsPage.html")
        html = response.content.decode()
        archive_link = f'class="desk-nav-item" href="{reverse("workspace:inbox")}"'
        self.assertLess(html.index(archive_link), html.index('href="/analytics/"'))
        self.assertNotContains(response, f'href="{reverse("followup:page")}"')
        self.assertLess(html.index('href="/analytics/"'), html.index('<details class="desk-settings-menu">'))
