import json
import os
from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import psycopg2
from django.template.loader import render_to_string
from django.test import Client, SimpleTestCase, override_settings
from django.urls import reverse
from lxml import html
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from apps.accounts.repository import token_digest
from apps.accounts.services import hasher
from apps.preferences import training_inputs
from tests.database import use_database


class KnowledgeMenuTests(SimpleTestCase):
    def sidebar(self, section="policy", **overrides):
        actor = {"is_company_admin": True, "can_view_engineering": True, "restricted_menu_codes": []}
        return html.fromstring(render_to_string("includes/sidebar.html", {
            "actor": actor | overrides, "active": "settings", "management_section": section,
        }))

    def test_policy_link_follows_canary_outside_settings(self):
        nav = self.sidebar()
        documents = reverse("policy:documents")
        links = nav.xpath("./a/@href")
        self.assertEqual(links.index(documents), links.index(reverse("preferences:canary-deployment")) + 1)
        self.assertEqual(links.index(reverse("preferences:lineage")), links.index(documents) + 1)
        self.assertEqual(nav.xpath('.//a[@aria-current="page"]/@href'), [documents])
        self.assertFalse(nav.xpath("./details[@open] | ./details/summary[@data-active]"))

    def test_other_settings_keep_their_active_state(self):
        nav = self.sidebar(section="work", can_view_work_settings=True)
        self.assertTrue(nav.xpath("./details[@open]/summary[@data-active]"))
        self.assertEqual(nav.xpath('.//a[@aria-current="page"]/@href'), [reverse("preferences:messenger")])
        self.assertNotIn(reverse("policy:documents"), nav.xpath("./details//a/@href"))

    def test_policy_link_only_requires_company_admin(self):
        documents = reverse("policy:documents")
        self.assertIn(documents, self.sidebar(restricted_menu_codes=["canary"]).xpath("./a/@href"))
        self.assertIn(documents, self.sidebar(can_view_engineering=False).xpath("./a/@href"))
        self.assertNotIn(documents, self.sidebar(is_company_admin=False).xpath(".//a/@href"))


@override_settings(MLFLOW_TRACKING_URI="https://mlflow.test", MLFLOW_TRACKING_TOKEN="registry-token")
class TrainingArtifactTests(SimpleTestCase):
    def test_registry_artifact_server_validates_start_model_without_downloading_weights(self):
        manifest = {"flavors": {"python_function": {"artifacts": {"checkpoint": {"path": "model"}}}}}
        features = {"features": ["title", "body", "unresolved_count", "avg_first_reply_7d_seconds"],
                    "preprocess_version": "title-body-log1p-v1"}
        config = {"architectures": ["VocMultitaskBert"], "voc_uses_customer_features": True,
                  "voc_task_labels": {"sentiment": {"negative": 0, "neutral": 1, "positive": 2}}}
        documents = {"MLmodel": manifest, "model/input_features.json": features, "model/config.json": config}
        sizes = {name: "10" for name in ("model.safetensors", "tokenizer.json", "tokenizer_config.json",
                                         "config.json", "input_features.json")}

        def response(request, *, timeout):
            url = urlsplit(request.full_url)
            self.assertEqual((url.scheme, url.netloc), ("https", "mlflow.test"))
            self.assertEqual(request.get_header("Authorization"), "Bearer registry-token")
            endpoint = "/api/2.0/mlflow-artifacts/artifacts"
            if url.path == endpoint:
                self.assertEqual(parse_qs(url.query), {"path": ["run/checkpoint/model"]})
                data = {"files": [{"path": name, "file_size": size, "is_dir": False} for name, size in sizes.items()]}
            else:
                data = documents[url.path.removeprefix(endpoint + "/run/checkpoint/")]
            return BytesIO(json.dumps(data).encode())

        with patch.object(training_inputs, "training_domains", return_value=None), patch.object(
            training_inputs, "urlopen", side_effect=response,
        ):
            self.assertTrue(training_inputs.model_files_available("mlflow-artifacts:/run/checkpoint", "multitask"))
            sizes.pop("model.safetensors")
            self.assertFalse(training_inputs.model_files_available("mlflow-artifacts:/run/checkpoint", "multitask"))
            self.assertFalse(training_inputs.model_files_available(
                "mlflow-artifacts://foreign.test/run/checkpoint", "multitask",
            ))

        domain = str(UUID(int=1))
        documents["model/input_features.json"] = {"features": ["body"], "preprocess_version": "body-v1"}
        documents["model/domains.json"] = {
            domain: {"task": "commerce", "labels": {"delivery_delay": "delivery"}},
        }
        config.pop("voc_uses_customer_features")
        config["voc_task_labels"]["commerce"] = {"delivery_delay": 0}
        sizes.update({"model.safetensors": "10", "domains.json": "10"})
        domains = {domain: {"task": "commerce", "categories": {"category": "delivery"}}}
        with patch.object(training_inputs, "training_domains", return_value=domains), patch.object(
            training_inputs, "urlopen", side_effect=response,
        ):
            for model_type, architecture in (("bert", "VocMultitaskBert"), ("modernbert", "VocMultitaskAX")):
                config.update({"model_type": model_type, "architectures": [architecture]})
                self.assertTrue(training_inputs.model_files_available(
                    "mlflow-artifacts:/run/checkpoint", "multitask", body_only=True,
                ))
            domains[domain]["categories"]["category"] = "unmapped-category"
            self.assertFalse(training_inputs.model_files_available(
                "mlflow-artifacts:/run/checkpoint", "multitask", body_only=True,
            ))


@skipUnless(os.getenv("VOC_TASK9_TEST_DSN"), "Set VOC_TASK9_TEST_DSN for PostgreSQL settings tests")
class SettingsTests(TestCase):
    def setUp(self):
        base_dsn = os.environ["VOC_TASK9_TEST_DSN"]
        schema = "settings_test_" + uuid4().hex
        self.addCleanup(self.drop_schema, base_dsn, schema)
        with closing(psycopg2.connect(base_dsn)) as conn, conn.cursor() as cursor:
            conn.autocommit = True
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        dsn = make_dsn(base_dsn, options=f"-c search_path={schema}")
        conn = psycopg2.connect(dsn)
        conn.autocommit = True
        self.addCleanup(conn.close)
        self.cursor = self.enterContext(conn.cursor())
        schema_file = Path(__file__).resolve().parents[2] / "collector" / "ticket_schema.sql"
        foundation = schema_file.read_text(encoding="utf-8").split("CREATE TABLE IF NOT EXISTS public.customer")[0]
        self.cursor.execute(foundation.replace("CREATE EXTENSION IF NOT EXISTS vector;", "").replace("public.", ""))
        self.cursor.execute("""
            CREATE TABLE ticket (ticket_id uuid PRIMARY KEY, company_id uuid, assignee_id uuid, status text,
                                 inquiry_state text, manually_closed_at timestamptz);
            CREATE TABLE collab_request (ticket_id uuid, recipient_id uuid, request_type text, status text);
        """)

        self.domain, self.category, self.other_category = (str(uuid4()) for _ in range(3))
        other_domain = str(uuid4())
        for domain in (self.domain, other_domain):
            self.cursor.execute("INSERT INTO domain VALUES (%s,'테스트 도메인')", (domain,))
        for category, domain in ((self.category, self.domain), (self.other_category, other_domain)):
            self.cursor.execute("INSERT INTO category VALUES (%s,%s,'배송')", (category, domain))
        self.company, self.team = self.make_company("inside.test", self.domain)
        self.other_company, self.other_team = self.make_company("outside.test", other_domain)
        self.cursor.execute("ALTER TABLE staff_user ADD COLUMN role text")
        self.admin = self.make_staff("Admin", "inside.test", self.company, self.team, "admin")
        self.agent = self.make_staff("Agent", "inside.test", self.company, self.team)
        self.foreign = self.make_staff("Foreign", "outside.test", self.other_company, self.other_team)
        self.settings_sql = schema_file.with_name("settings_schema.sql")
        if self.settings_sql.exists():
            self.cursor.execute(self.settings_sql.read_text(encoding="utf-8"))
        self.enterContext(use_database(dsn))
        self.client = self.session(self.admin)

    @staticmethod
    def drop_schema(dsn, schema):
        with closing(psycopg2.connect(dsn)) as conn, conn.cursor() as cursor:
            conn.autocommit = True
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))

    def make_company(self, email_domain, domain):
        company, team = str(uuid4()), str(uuid4())
        self.cursor.execute("INSERT INTO company(company_id,email_domain,domain_id) VALUES (%s,%s,%s)",
                            (company, email_domain, domain))
        self.cursor.execute("INSERT INTO team(team_id,company_id,name) VALUES (%s,%s,%s)",
                            (team, company, email_domain))
        return company, team

    def make_staff(self, name, domain, company, team, role=None):
        staff = str(uuid4())
        self.cursor.execute("""
            INSERT INTO staff_user(staff_user_id, company_id, team_id, email, name, password_hash, role)
            VALUES (%s,%s,%s,%s,%s,'unused',%s)
        """, (staff, company, team, f"{name.lower()}@{domain}", name, role))
        return staff

    def session(self, staff, csrf=False):
        token = uuid4().hex
        self.cursor.execute("INSERT INTO staff_session VALUES (%s,%s,now()+interval '1 hour')",
                            (token_digest(token), staff))
        client = Client(enforce_csrf_checks=csrf)
        client.cookies["voc_desk_session"] = token
        return client

    def change_rights(self, staff, *codes):
        return self.client.post(f"/settings/permissions/{staff}/", {"permissions": codes})

    def assertContains(self, response, text):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn(text, response.content.decode())

    def assertNotContains(self, response, text):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn(text, response.content.decode())

    def team_reply(self, client, scope="team", category=None):
        return client.post("/settings/replies/new/", {
            "name": "배송 안내", "category_id": category or self.category, "scope": scope, "body": "확인해 드리겠습니다.",
        })

    def test_settings_load_styles_and_show_only_allowed_navigation(self):
        pages = ("/settings/account/", "/settings/display/", "/settings/replies/", "/settings/messenger/",
                 "/settings/staff/", "/settings/permissions/", "/settings/assignment/")
        for path in pages:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertContains(response, "/static/preferences/settings.css")
                self.assertContains(response, 'class="desk-nav-item desk-nav-subitem" href="/settings/staff/"')
        employee = self.session(self.agent).get("/settings/account/")
        self.assertContains(employee, 'class="desk-nav-item desk-nav-subitem" href="/settings/account/"')
        self.assertNotContains(employee, 'class="desk-nav-item desk-nav-subitem" href="/settings/staff/"')
        self.assertNotContains(employee, 'href="/settings/assignment/"')
        self.assertNotContains(self.client.get("/home/"), "/static/preferences/settings.css")

    def test_personal_settings_tabs_link_to_existing_pages(self):
        pages = (("/settings/account/", "계정 관리"), ("/settings/replies/", "신속답변"),
                 ("/settings/display/", "화면 설정"))
        for path, label in pages:
            with self.subTest(path=path):
                response = self.session(self.agent).get(path)
                self.assertContains(response, '<h1 class="settings-personal-title">개인 설정</h1>')
                self.assertContains(response, f'href="{path}" aria-current="page">{label}</a>')

    def test_management_tabs_open_existing_admin_routes(self):
        pages = (
            ("/settings/messenger/", "업무 관리", "메신저 연동"),
            ("/settings/assignment/", "업무 관리", "자동 배정"),
            ("/settings/departments/", "인사 관리", "부서 관리"),
            ("/settings/staff/", "인사 관리", "사원 관리"),
        )
        agent = self.session(self.agent)
        for path, group, label in pages:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertContains(response, f'<h1 class="settings-personal-title">{group}</h1>')
                self.assertContains(response, f'href="{path}" aria-current="page">{label}</a>')
                self.assertEqual(agent.get(path).status_code, 403)
        work_page = self.client.get("/settings/messenger/")
        sidebar = html.fromstring(work_page.text).xpath('//nav[@class="desk-nav"]')[0]
        tabs = work_page.text.split('aria-label="업무 관리 메뉴"', 1)[1].split("</nav>", 1)[0]
        self.assertIn("/settings/policies/manage/", sidebar.xpath("./a/@href"))
        self.assertIn("/settings/staff/", sidebar.xpath("./details//a/@href"))
        self.assertNotIn("/settings/policies/manage/", sidebar.xpath("./details//a/@href"))
        self.assertNotIn('href="/settings/policies/manage/"', tabs)
        entry = self.client.get("/settings/policies/")
        self.assertEqual(entry.url, "/settings/policies/manage/")
        self.assertNotContains(agent.get("/settings/account/"), 'href="/settings/policies/manage/"')
        permissions = self.client.get("/settings/permissions/")
        self.assertContains(permissions, f'aria-label="Agent 수정">수정</a>')
        self.assertNotContains(permissions, f'href="/settings/permissions/{self.agent}/">Agent</a>')
        directory = self.client.get("/settings/staff/", {"q": "AGENT", "team": "inside.test"})
        self.assertContains(directory, "agent@inside.test")
        self.assertNotContains(directory, "admin@inside.test")
        self.assertNotContains(directory, "foreign@outside.test")

    def test_department_registration_controls_staff_choices_and_is_company_scoped(self):
        owner = self.session(self.make_staff("Owner", "inside.test", self.company, None, "super_admin"))
        listing = "/settings/departments/"
        create = listing + "new/"
        self.assertEqual(owner.get("/").url, "/settings/staff/")
        page = owner.get(listing)
        self.assertContains(page, "inside.test")
        self.assertNotContains(page, "outside.test")
        self.assertLess(page.text.index(">사원 관리</a>"), page.text.index(">부서 관리</a>"))
        self.assertContains(page, f'href="{create}"')

        agent = self.session(self.agent)
        self.assertEqual(agent.post(create, {"name": "차단 부서"}).status_code, 403)
        admin_list = self.client.get(listing)
        self.assertContains(admin_list, f'data-settings-modal aria-haspopup="dialog" href="{create}"')
        self.assertContains(admin_list, 'data-settings-refresh="directory-table"')
        created = self.client.post(create, {"name": "실채널 운영부"}, follow=True)
        self.assertEqual(created.redirect_chain, [(listing + "?saved=1", 302)])
        self.assertContains(created, "실채널 운영부")
        self.assertContains(created, "data-settings-notice")
        self.cursor.execute("SELECT team_id FROM team WHERE company_id=%s AND name='실채널 운영부'", (self.company,))
        admin_team = self.cursor.fetchone()[0]
        admin_permissions = f"{listing}{admin_team}/permissions/"
        self.assertNotContains(created, f'href="{admin_permissions}"')
        self.assertEqual(self.client.get(admin_permissions).status_code, 403)
        self.assertEqual(self.client.post(admin_permissions, {"department_permissions": "1"}).status_code, 403)
        updated = self.client.post(f"{listing}{admin_team}/edit/", {"name": "실채널 운영팀"}, follow=True)
        self.assertEqual(updated.redirect_chain, [(listing + "?updated=1", 302)])
        self.assertContains(updated, "실채널 운영팀")
        self.assertNotContains(updated, "실채널 운영부")
        self.assertEqual(self.client.post(f"{listing}{self.other_team}/edit/", {"name": "타사 운영팀"}).status_code, 404)
        deleted = self.client.post(f"{listing}{admin_team}/delete/", follow=True)
        self.assertEqual(deleted.redirect_chain, [(listing + "?deleted=1", 302)])
        self.assertNotContains(deleted, "실채널 운영팀")
        self.assertEqual(owner.post(create, {"name": "지원부"}).status_code, 302)
        self.assertEqual(owner.post(create, {"name": " 지원부 "}).status_code, 400)
        self.cursor.execute("SELECT team_id FROM team WHERE company_id=%s AND name='지원부'", (self.company,))
        team = str(self.cursor.fetchone()[0])
        edit, delete = (f"{listing}{team}/{action}/" for action in ("edit", "delete"))
        page = owner.get(listing)
        self.assertContains(page, f'href="{edit}"')
        permissions = f"{listing}{team}/permissions/"
        self.assertContains(page, f'href="{permissions}"')
        detail = owner.get(permissions)
        self.assertContains(detail, f'href="{listing}" aria-current="page">부서 관리</a>')
        self.assertContains(detail, "소속 사원 <strong>0명</strong>")
        allowed = [code for _, group in detail.context["permission_groups"] for code, _, _, _ in group
                   if code != "tickets"]
        self.assertEqual(owner.post(permissions, {"department_permissions": "1", "allow": allowed}).url, listing)
        updated = owner.get(permissions).context["permission_groups"]
        self.assertEqual({code for _, group in updated for code, _, _, enabled in group if not enabled}, {"tickets"})
        self.assertContains(page, f'href="{delete}"')
        self.assertEqual(owner.post(edit, {"name": "고객지원부"}).status_code, 302)
        self.assertEqual(owner.post(f"{listing}{self.other_team}/edit/", {"name": "타사"}).status_code, 404)

        staff_path = "/settings/staff/new/"
        form = owner.get(staff_path)
        self.assertContains(form, f'value="{team}"')
        self.assertContains(form, "고객지원부")
        self.assertNotContains(form, self.other_team)
        payload = {"name": "지원 상담사", "email": "support@inside.test", "role": "agent",
                   "password": "ExamplePass78!", "team_id": team}
        self.assertEqual(owner.post(staff_path, {**payload, "team_id": str(uuid4())}).status_code, 400)
        self.assertEqual(owner.post(staff_path, payload).status_code, 302)
        self.cursor.execute("SELECT staff_user_id,team_id FROM staff_user WHERE email=%s", (payload["email"],))
        staff_id, assigned_team = self.cursor.fetchone()
        self.assertEqual(str(assigned_team), team)
        staff = self.session(str(staff_id))
        self.assertEqual(staff.get("/tickets/").status_code, 403)
        self.assertEqual(staff.get("/settings/account/").status_code, 200)
        self.assertContains(owner.get(permissions), "소속 사원 <strong>1명</strong>")
        page = owner.get("/settings/staff/")
        self.assertContains(page, f'href="/settings/staff/{staff_id}/edit/"')
        self.assertContains(page, f'href="/settings/staff/{staff_id}/delete/"')
        self.assertEqual(owner.post(delete).status_code, 409)
        self.assertEqual(owner.post(f"{listing}{self.other_team}/delete/").status_code, 404)

        self.assertEqual(owner.post(create, {"name": "빈 부서"}).status_code, 302)
        self.cursor.execute("SELECT team_id FROM team WHERE company_id=%s AND name='빈 부서'", (self.company,))
        empty_team = self.cursor.fetchone()[0]
        self.assertEqual(owner.post(f"{listing}{empty_team}/delete/").status_code, 302)
        self.assertNotContains(owner.get(staff_path), str(empty_team))

    @override_settings(CANARY_KUBE_API_URL="")
    @patch("apps.preferences.canary.registry_versions", return_value=[])
    def test_canary_department_permission_is_independent_of_training(self, registry):
        owner = self.session(self.make_staff("Owner", "inside.test", self.company, self.team, "super_admin"))
        engineer = self.session(self.make_staff("Engineer", "inside.test", self.company, self.team, "engineer"))
        permissions = reverse("accounts:department-permissions", args=[self.team])
        canary_path = reverse("preferences:canary-deployment")
        self.cursor.execute("UPDATE team SET restricted_menu_codes='[\"training\"]'::jsonb WHERE team_id=%s", (self.team,))
        detail = owner.get(permissions)
        groups = dict(detail.context["permission_groups"])
        data_permissions = {code: enabled for code, _, _, enabled in groups["데이터 및 모델"]}
        self.assertEqual((data_permissions["training"], data_permissions["canary"]), (False, False))
        self.assertContains(detail, "Canary 배포 설정")
        self.assertEqual(engineer.get(canary_path).status_code, 403)
        for restricted in ({"training"}, {"canary"}):
            allowed = [code for group in groups.values() for code, _, _, _ in group if code not in restricted]
            self.assertEqual(owner.post(permissions, {"department_permissions": "1", "allow": allowed}).status_code, 302)
            saved = owner.get(permissions).context["permission_groups"]
            self.assertEqual({code for _, group in saved for code, _, _, enabled in group if not enabled}, restricted)
            self.assertEqual(engineer.get(canary_path).status_code, 403 if "canary" in restricted else 200)
            sidebar = engineer.get("/settings/account/")
            self.assertEqual(f'href="{canary_path}"' in sidebar.text, "canary" not in restricted)
            self.assertEqual('href="/model-training/"' in sidebar.text, "training" not in restricted)
            if "training" in restricted:
                self.assertEqual(engineer.get("/model-training/").status_code, 403)
                self.assertEqual(self.session(self.agent).get(canary_path).status_code, 403)

    def test_change_password_checks_current_password_and_retires_other_sessions(self):
        old_password = "OldPass123!"
        new_password = "NewPass123!"
        self.cursor.execute("UPDATE staff_user SET password_hash=%s WHERE staff_user_id=%s",
                            (hasher.hash(old_password), self.agent))
        client = self.session(self.agent, csrf=True)
        other_session = self.session(self.agent)
        path = "/settings/account/"
        self.assertContains(client.get(path), "소속 팀")
        payload = {"current_password": "WrongPass123!", "new_password": new_password,
                   "confirm_password": new_password}
        self.assertEqual(client.post(path, payload).status_code, 403)
        csrf = client.cookies["csrftoken"].value
        denied = client.post(path, payload, HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(denied.status_code, 400)
        self.assertIn(b'data-settings-reopen', denied.content)
        payload["current_password"] = old_password
        changed = client.post(path, payload, HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(changed["Location"], path + "?changed=1")
        self.assertContains(client.get(changed["Location"]), "비밀번호 변경이 완료되었습니다")
        self.assertEqual(other_session.get("/api/auth/me").status_code, 401)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 200)
        for password, expected_status in ((old_password, 401), (new_password, 200)):
            browser = Client()
            response = browser.post("/api/auth/login", {"email": "agent@inside.test", "password": password},
                                    content_type="application/json")
            self.assertEqual(response.status_code, expected_status)

    def test_team_reply_favorites_are_private_and_respect_reply_access(self):
        self.assertEqual(self.change_rights(self.agent, "quick_reply.team.edit").status_code, 302)
        reply = self.team_reply(self.session(self.agent))
        reply_id = reply["Location"].split("?", 1)[0].rstrip("/").rsplit("/", 1)[1]
        list_path = "/settings/replies/?scope=team"
        favorites = list_path + "&favorites=true"
        data = {"reply_id": reply_id, "favorite": "add"}
        self.assertEqual(self.session(self.foreign).post(list_path, data).status_code, 404)
        for _ in range(2):
            self.assertEqual(self.client.post(list_path, data)["Location"], list_path)
        self.assertContains(self.client.get(favorites), "배송 안내")
        self.assertNotContains(self.session(self.agent).get(favorites), "배송 안내")
        self.assertEqual(self.client.post(favorites, {**data, "favorite": "remove"})["Location"], favorites)
        self.assertNotContains(self.client.get(favorites), "배송 안내")

    def test_only_company_admin_can_manage_staff_permissions(self):
        listing = self.client.get("/settings/permissions/")
        self.assertEqual(listing.status_code, 200)
        self.assertContains(listing, "Agent")
        self.assertNotContains(listing, "Foreign")
        self.assertEqual(self.change_rights(self.foreign, "ticket.handle").status_code, 404)
        self.assertEqual(self.change_rights(self.agent, "ticket.read").status_code, 400)
        agent = self.session(self.agent)
        self.assertEqual(agent.post(f"/settings/permissions/{self.agent}/", {}).status_code, 403)
        self.assertEqual(self.session(self.admin, csrf=True).post(
            f"/settings/permissions/{self.agent}/", {}).status_code, 403)

    @override_settings(MLFLOW_TRACKING_URI="", ARGO_WORKFLOWS_URL="")
    def test_super_admin_can_open_customer_pages_and_manage_work_settings(self):
        staff = self.make_staff("Owner", "inside.test", self.company, None, "super_admin")
        owner = self.session(staff)
        pages = ("/home/", "/settings/account/", "/settings/display/", "/settings/replies/",
                 "/settings/messenger/", "/settings/assignment/",
                 "/settings/staff/", "/settings/permissions/", "/lineage/", "/model-training/")
        for path in pages:
            with self.subTest(path=path):
                self.assertEqual(owner.get(path).status_code, 200)
        self.assertEqual(owner.get("/settings/policies/").url, "/settings/policies/manage/")
        sidebar = owner.get("/home/")
        for path in ("/home/", "/tickets/", "/inbox/", "/analytics/", "/lineage/",
                     "/model-training/", "/settings/messenger/", "/settings/staff/"):
            self.assertContains(sidebar, f'href="{path}"')
        self.assertEqual(owner.post("/settings/messenger/", {
            "provider": "slack", "channel": "#transfer", "destination": "default",
        }).status_code, 302)
        policy = {"enabled": "on", "batch_size": 5, "refill_mode": "after_all"}
        self.assertEqual(owner.post(f"/settings/assignment/{self.agent}/", policy).status_code, 302)
        self.assertEqual(owner.post(f"/settings/assignment/{self.foreign}/", policy).status_code, 404)
        self.assertEqual(owner.post("/model-training/", {}).status_code, 503)

    def test_account_creation_is_restricted_to_delegated_roles_and_company(self):
        path = "/settings/staff/new/"
        payload = {"name": "새 상담사", "email": "newagent@inside.test", "role": "agent",
                   "password": "ExamplePass78!", "team_id": self.team}
        agent = self.session(self.agent)
        self.assertNotContains(agent.get("/settings/account/"), "/settings/staff/")
        self.assertEqual(agent.post(path, payload).status_code, 403)
        for data in ({"role": "admin"}, {"email": "newagent@outside.test"}, {"team_id": self.other_team}):
            self.assertEqual(self.client.post(path, {**payload, **data}).status_code, 400)
        self.assertEqual(self.client.post(path, payload).status_code, 302)
        new_agent = Client()
        self.assertEqual(new_agent.post("/api/auth/login", {
            "email": payload["email"], "password": payload["password"],
        }, content_type="application/json").status_code, 200)
        self.assertEqual(new_agent.get("/settings/staff/").status_code, 403)
        super_admin = self.session(self.make_staff("Owner", "inside.test", self.company, None, "super_admin"))
        self.assertEqual(super_admin.post(path, {**payload, "role": "engineer_admin",
                                                "email": "englead@inside.test", "team_id": ""}).status_code, 302)
        self.assertEqual(super_admin.post(path, {**payload, "role": "super_admin"}).status_code, 400)

    def test_company_admin_edits_and_deactivates_a_delegated_agent_via_directory(self):
        directory = "/settings/staff/"
        staff = self.make_staff("Delegated", "inside.test", self.company, self.team, "agent")
        edit, delete = (f"{directory}{staff}/{action}/" for action in ("edit", "delete"))
        page = self.client.get(directory)
        self.assertContains(page, 'data-settings-refresh="directory-table"')
        for action in (edit, delete):
            self.assertContains(page, f'data-settings-modal aria-haspopup="dialog" href="{action}"')
            self.assertContains(self.client.get(action), "data-settings-modal-content")
        self.assertNotIn("role", self.client.get(edit).context["form"].fields)
        updated = self.client.post(edit, {
            "name": "변경 상담사", "email": "delegated@inside.test", "team_id": self.team, "role": "admin",
        }, follow=True)
        self.assertEqual(updated.redirect_chain, [(directory + "?updated=1", 302)])
        self.assertContains(updated, "변경 상담사")
        self.cursor.execute("SELECT role FROM staff_user WHERE staff_user_id=%s", (staff,))
        self.assertEqual(self.cursor.fetchone()[0], "agent")
        deleted = self.client.post(delete, follow=True)
        self.assertEqual(deleted.redirect_chain, [(directory + "?deleted=1", 302)])
        self.assertNotContains(deleted, "delegated@inside.test")

    def test_engineer_admin_edits_and_deactivates_only_same_company_engineers(self):
        manager = self.make_staff("EngLead", "inside.test", self.company, None, "engineer_admin")
        engineer = self.make_staff("Engineer", "inside.test", self.company, None, "engineer")
        foreign = self.make_staff("Engineer", "outside.test", self.other_company, None, "engineer")
        manager_client = self.session(manager)
        engineer_client = self.session(engineer)
        self.assertEqual(manager_client.get("/").url, "/lineage/")
        self.assertEqual(manager_client.get("/lineage/").status_code, 200)
        for action in ("save", "save_domains"):
            self.assertEqual(engineer_client.post(reverse("preferences:model-review"), {"action": action}).status_code, 403)
        for path in ("/tickets/", "/analytics/", "/settings/messenger/"):
            self.assertEqual(engineer_client.get(path).status_code, 403)
        self.assertEqual(manager_client.post(f"/settings/staff/{foreign}/delete/").status_code, 404)
        self.assertEqual(manager_client.post(f"/settings/staff/{self.admin}/delete/").status_code, 404)
        self.assertEqual(manager_client.post(f"/settings/staff/{engineer}/edit/", {
            "name": "수정한 엔지니어", "email": "engineer@inside.test", "team_id": "", "role": "super_admin",
        }).status_code, 302)
        self.cursor.execute("SELECT name,role FROM staff_user WHERE staff_user_id=%s", (engineer,))
        self.assertEqual(self.cursor.fetchone(), ("수정한 엔지니어", "engineer"))
        self.assertEqual(engineer_client.get("/api/auth/me").status_code, 200)
        self.assertEqual(manager_client.post(f"/settings/staff/{engineer}/delete/").status_code, 302)
        self.assertEqual(engineer_client.get("/api/auth/me").status_code, 401)

    def test_staff_deactivation_waits_for_ticket_and_review_handover(self):
        operator = self.make_staff("Owner", "inside.test", self.company, None, "super_admin")
        manager = self.session(operator)
        agent = self.session(self.agent)
        path = f"/settings/staff/{self.agent}/delete/"
        ticket = str(uuid4())
        self.cursor.execute("INSERT INTO ticket VALUES (%s,%s,%s,'미처리',NULL)", (ticket, self.company, self.agent))
        self.assertEqual(manager.post(path).status_code, 409)
        self.cursor.execute("UPDATE ticket SET status='답변완료' WHERE ticket_id=%s", (ticket,))
        self.cursor.execute("INSERT INTO collab_request VALUES (%s,%s,'review','pending')", (ticket, self.agent))
        self.assertEqual(manager.post(path).status_code, 409)
        self.assertEqual(agent.get("/api/auth/me").status_code, 200)
        self.cursor.execute("UPDATE collab_request SET status='replied' WHERE ticket_id=%s", (ticket,))
        self.assertEqual(manager.post(path).status_code, 302)
        self.assertEqual(agent.get("/api/auth/me").status_code, 401)

    def test_admin_cannot_list_open_or_save_super_admin_permissions(self):
        operator = self.make_staff("Operator", "inside.test", self.company, None, "super_admin")
        owner = self.session(operator)
        path = f"/settings/permissions/{operator}/"
        self.assertEqual(owner.post(path, {"permissions": ["analytics.read"]}).status_code, 404)

        listing = self.client.get("/settings/permissions/")
        self.assertNotContains(listing, "operator@inside.test")
        self.assertNotContains(listing, path)
        admin_path = f"/settings/permissions/{self.admin}/"
        self.assertNotContains(listing, admin_path)
        self.assertContains(listing, f"/settings/permissions/{self.agent}/")
        self.assertEqual(self.client.get(admin_path).status_code, 404)
        self.assertEqual(self.client.post(admin_path, {"permissions": ["analytics.read"]}).status_code, 404)
        missing = self.client.get(f"/settings/permissions/{uuid4()}/")
        for response in (self.client.get(path), self.client.post(path, {"permissions": ["chat.handle"]})):
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.content, missing.content)
        self.assertEqual(owner.get(path).status_code, 404)

    def test_super_admin_can_edit_legacy_staff_profiles_without_changing_roles_or_permissions(self):
        owner = self.session(self.make_staff("Owner", "inside.test", self.company, None, "super_admin"))
        for role in ("leader", "team_lead", "counselor"):
            with self.subTest(role=role):
                staff = self.make_staff(role.replace("_", ""), "inside.test", self.company, self.team, role)
                edit = f"/settings/staff/{staff}/edit/"
                permissions = f"/settings/permissions/{staff}/"
                self.assertEqual(owner.post(permissions, {"permissions": ["ticket.handle"]}).status_code, 302)
                self.assertContains(owner.get("/settings/staff/"), f'href="{edit}"')
                form = owner.get(edit)
                self.assertEqual(form.status_code, 200)
                self.assertNotIn("role", form.context["form"].fields)
                profile = {"name": "변경 이름", "email": f"{role.replace('_', '')}2@inside.test", "team_id": "",
                           "role": "engineer"}
                self.assertEqual(self.client.post(edit, profile).status_code, 404)
                self.assertEqual(owner.post(edit, profile).status_code, 302)
                self.cursor.execute("SELECT name, email, team_id, role FROM staff_user WHERE staff_user_id=%s", (staff,))
                self.assertEqual(self.cursor.fetchone(), (profile["name"], profile["email"], None, role))
                self.assertEqual(owner.get(permissions).context["form"].initial["permissions"], ["ticket.handle"])
        self.assertEqual(owner.post("/settings/staff/new/", {**profile, "role": "leader",
                                                            "password": "new-demo-password"}).status_code, 400)

    def test_super_admin_can_edit_ticket_staff_permissions_and_manage_engineering_roles(self):
        operator = self.make_staff("Operator", "inside.test", self.company, None, "super_admin")
        peer = self.make_staff("Peer", "inside.test", self.company, None, "super_admin")
        owner = self.session(operator)
        self.assertNotContains(owner.get("/settings/staff/"), 'href="/settings/permissions/"')
        listing = owner.get("/settings/permissions/")
        grants = ["analytics.read", "assignment.team.manage", "assignment.team.read",
                  "chat.handle", "quick_reply.team.edit", "ticket.handle", "ticket.read.all"]
        self.assertNotContains(listing, f"/settings/permissions/{peer}/")
        for staff in (self.admin, self.agent):
            with self.subTest(staff=staff):
                path = f"/settings/permissions/{staff}/"
                self.assertContains(listing, path)
                allowed = grants if staff == self.admin else grants[1:]
                self.assertEqual(owner.post(path, {"permissions": allowed}).status_code, 302)
                detail = owner.get(path)
                self.assertEqual(detail.context["form"].initial["permissions"], allowed)
                self.assertContains(detail, 'class="settings-page settings-hr"')
                switches = html.fromstring(detail.text).xpath(
                    '//input[@name="permissions" and @type="checkbox" and @role="switch"]'
                )
                self.assertCountEqual([item.get("value") for item in switches], allowed)
                for switch in switches:
                    self.assertIn("checked", switch.attrib, switch.get("value"))
                self.assertEqual(owner.post(path, {}).status_code, 302)
                self.assertEqual(owner.get(path).context["form"].initial["permissions"], [])

        foreign = f"/settings/permissions/{self.foreign}/"
        self.assertNotContains(listing, foreign)
        self.assertEqual(owner.get(foreign).status_code, 404)
        self.assertEqual(owner.post(foreign, {}).status_code, 404)
        promotion = owner.post(f"/settings/staff/{self.agent}/edit/", {
            "name": "엔지니어", "email": "agent@inside.test", "role": "engineer", "team_id": "",
        })
        self.assertEqual(promotion.status_code, 302)
        self.assertEqual(self.session(self.agent).get("/lineage/").status_code, 200)

    @override_settings(MLFLOW_TRACKING_URI="http://mlflow.test", ARGO_WORKFLOWS_URL="http://argo.test")
    def test_training_form_uses_company_choices_and_reuses_workflow_on_post_retry(self):
        page = "/model-training/"
        engineer = self.make_staff("Operator", "inside.test", self.company, self.team, "engineer")
        client = self.session(engineer)
        self.assertEqual(self.session(self.agent).get(page).status_code, 403)
        self.assertEqual(self.client.post(page, {}).status_code, 403)
        self.assertEqual(self.session(engineer, csrf=True).post(page, {}).status_code, 403)
        token_file = Path(self.enterContext(TemporaryDirectory())) / "argo-token"
        self.enterContext(override_settings(ARGO_WORKFLOWS_TOKEN="", ARGO_WORKFLOWS_TOKEN_FILE=token_file))
        token_file.write_text("expired", encoding="utf-8")

        def version(name, role, company=None, input_features=None):
            tags = [{"key": "voc_training_input", "value": role}]
            if role == "encoder":
                tags.append({"key": "source_revision", "value": "77c8b3d707df785034b4e50f2da5d37be5f0f546"})
            if company:
                tags.append({"key": "company_uuid", "value": company})
            if input_features:
                tags.append({"key": "input_features", "value": input_features})
            return {"name": name, "version": "1", "status": "READY", "tags": tags}

        models = {"model_versions": [
            version("base", "encoder"), version("company", "multitask", self.company),
            version("foreign", "multitask", self.other_company), version("legacy", "legacy"), version("missing", "encoder"),
            version("voc-ax-encoder", "multitask", self.company, "body"),
            version("voc-klue-bert", "multitask", self.company, "body"),
            version("unmapped-model", "multitask", self.company, "body"),
        ]}
        created = {}
        submissions = []
        tokens = []

        def request(url, token, data=None):
            if "/get-download-uri?" in url:
                unavailable = parse_qs(urlsplit(url).query)["name"][0] in {"missing", "unmapped-model"}
                return {"artifact_uri": "s3://models/missing" if unavailable else "s3://models/ready"}
            if url.startswith("http://mlflow.test/"):
                return models
            tokens.append(token)
            if token == "expired":
                raise HTTPError(url, 401, "Unauthorized", {}, None)
            if data is None:
                return created
            options = data["submitOptions"]
            submissions.append(options)
            if created:
                raise HTTPError(url, 409, "Already exists", {}, None)
            created.update({
                "metadata": {"name": options["name"]},
                "spec": {"arguments": {"parameters": [
                    {"name": key, "value": value}
                    for key, value in (parameter.split("=", 1) for parameter in options["parameters"])
                ]}},
            })
            return created

        with patch("apps.preferences.training_inputs.model_files_available", side_effect=lambda uri, role, **options: uri.endswith("/ready")), patch("apps.preferences.training.request_json", side_effect=request), patch(
            "apps.preferences.presentation.training.evaluation_sets", return_value=[("eval-v1", "eval-v1 (1건)")],
        ) as datasets:
            opened = client.get(page)
            datasets.assert_called_with(UUID(self.company))
            self.assertContains(opened, "models:/base/1")
            self.assertContains(opened, "models:/company/1")
            self.assertNotContains(opened, "models:/foreign/1")
            self.assertNotContains(opened, "models:/legacy/1")
            self.assertNotContains(opened, "models:/missing/1")
            for name in ("voc-ax-encoder", "voc-klue-bert"):
                self.assertContains(
                    opened, f'<option value="models:/{name}/1">{name} · v1 (VoC 파인튜닝)</option>',
                )
            self.assertContains(opened, '<option value="models:/unmapped-model/1" disabled>')
            params = {"request_id": str(uuid4()), "as_of_at": "2025-11-20T10:05",
                      "model": "models:/voc-ax-encoder/1", "eval_dataset": "eval-v1"}
            for forged in ({"model": "models:/foreign/1"}, {"model": "models:/unmapped-model/1"}, {"eval_dataset": "eval-v2"}):
                self.assertEqual(client.post(page, {**params, **forged}).status_code, 400)
            self.assertEqual(submissions, [])
            rejected = client.post(page, params)
            self.assertEqual(rejected.status_code, 503)
            self.assertIn("Argo 제출 인증에 실패했습니다.", rejected.text)
            token_file.write_text("fresh", encoding="utf-8")
            success = client.post(page, {**params, "company": self.other_company})
            self.assertEqual(success.status_code, 303)
            self.assertEqual(success.url, f"/model-training/runs/{created['metadata']['name']}/")
            token_file.write_text("rotated", encoding="utf-8")
            retried = client.post("/settings/model-training/", params)
            self.assertEqual(retried.status_code, 303)
            self.assertEqual(retried.url, success.url)
            self.assertEqual(tokens, ["expired", "fresh", "rotated", "rotated"])
            self.assertEqual(submissions[0], submissions[1])
            self.assertIn(f"company={self.company}", submissions[0]["parameters"])
            self.assertIn("label-cutoff=2025-11-20T10:05:00+09:00", submissions[0]["parameters"])
            self.assertIn("model-name=voc-ax-encoder", submissions[0]["parameters"])

    def test_training_menu_and_legacy_address_require_engineer(self):
        operator = self.make_staff("Operator", "inside.test", self.company, self.team, "engineer")
        client = self.session(operator)
        page = client.get("/settings/account/").text
        self.assertLess(page.index('href="/model-training/"'), page.index('<details class="desk-settings-menu"'))
        self.assertNotContains(self.client.get("/settings/account/"), 'href="/model-training/"')
        self.assertNotContains(self.session(self.agent).get("/settings/account/"), 'href="/model-training/"')
        self.assertEqual(client.get("/settings/model-training/").url, "/model-training/")
        self.assertEqual(self.client.get("/settings/model-training/").status_code, 403)

    @override_settings(MLFLOW_TRACKING_URI="http://mlflow.test", ARGO_WORKFLOWS_URL="http://argo.test")
    def test_retry_after_lost_argo_response_reuses_the_accepted_workflow(self):
        operator = self.make_staff("Operator", "inside.test", self.company, self.team, "engineer")
        client = self.session(operator)
        form = {"request_id": str(uuid4()), "as_of_at": "2025-11-20T10:05",
                "model": "models:/base/1", "eval_dataset": "eval-v1"}
        accepted = {}

        def argo(path, payload=None):
            if path == "/submit":
                options = payload["submitOptions"]
                if accepted:
                    self.assertEqual(options["name"], accepted["metadata"]["name"])
                    raise HTTPError(path, 409, "Already exists", {}, None)
                accepted.update({
                    "metadata": {"name": options["name"]},
                    "spec": {"arguments": {"parameters": [
                        {"name": key, "value": value}
                        for key, value in (param.split("=", 1) for param in options["parameters"])
                    ]}},
                })
                raise TimeoutError("Argo accepted the workflow before the connection timed out")
            self.assertEqual(path, f"/{accepted['metadata']['name']}")
            return accepted

        with patch("apps.preferences.training.model_choices", return_value=[("models:/base/1", "Base", True)]), patch(
            "apps.preferences.presentation.training.evaluation_sets", return_value=[("eval-v1", "eval-v1")],
        ), patch("apps.preferences.training.argo_request", side_effect=argo):
            self.assertEqual(client.post("/model-training/", form).status_code, 503)
            retry = client.post("/model-training/", form)
            self.assertEqual(retry.status_code, 303)
            self.assertEqual(retry.url, f"/model-training/runs/{accepted['metadata']['name']}/")
            changed = client.post("/model-training/", {**form, "as_of_at": "2025-11-20T10:06"})
            self.assertEqual(changed.status_code, 503)
            self.assertNotIn("Location", changed.headers)

    def test_revoking_engineer_blocks_the_existing_session(self):
        operator = self.make_staff("Operator", "inside.test", self.company, self.team, "engineer")
        client = self.session(operator)
        name = "voc-training-" + uuid4().hex
        self.assertContains(client.get("/settings/account/"), 'href="/model-training/"')
        self.cursor.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (operator,))
        self.assertNotContains(client.get("/settings/account/"), 'href="/model-training/"')
        with patch("apps.preferences.training.argo_request") as argo:
            for path in ("/model-training/", "/model-training/runs/",
                         f"/model-training/runs/{name}/", f"/model-training/runs/{name}/status/"):
                with self.subTest(path=path):
                    self.assertEqual(client.get(path).status_code, 403)
            self.assertEqual(client.post("/model-training/", {}).status_code, 403)
            argo.assert_not_called()

    @override_settings(ARGO_WORKFLOWS_UI_URL="http://argo.test", MINIO_CONSOLE_URL="http://minio.test")
    def test_training_history_and_detail_only_show_company_web_runs(self):
        operator = self.make_staff("Operator", "inside.test", self.company, self.team, "engineer")
        client = self.session(operator)
        other_operator = self.make_staff("Operator", "outside.test", self.other_company, self.other_team, "engineer")

        def workflow(index, company=self.company, desk=True):
            return {
                "metadata": {"name": f"voc-training-{index:032x}", "uid": f"run-{index}",
                             "labels": {"voc.company": company, **({"voc.requested-by": operator} if desk else {})},
                             "creationTimestamp": f"2026-11-{index:02d}T00:00:00Z"},
                "spec": {"workflowTemplateRef": {"name": "voc-training"}, "arguments": {"parameters": [
                    {"name": "company", "value": company}, {"name": "eval-dataset", "value": "eval-v1"},
                ]}},
                "status": {"phase": "Succeeded"},
            }

        own, foreign = workflow(12), workflow(13, self.other_company)
        status_path = f"/model-training/runs/{own['metadata']['name']}/status/"
        with patch("apps.preferences.training.argo_request") as argo, patch(
            "apps.preferences.training.progress_and_result", return_value=([], {"train_version": "train-v1"}),
        ) as data:
            argo.side_effect = [
                {"items": [workflow(i) for i in range(1, 8)], "metadata": {"continue": "page-2"}},
                {"items": [*map(workflow, range(8, 13)), foreign, workflow(14, desk=False)]},
            ]
            listing = client.get("/model-training/runs/").json()["runs"]
            self.assertEqual(len(listing), 10)
            self.assertEqual(listing[0]["name"], own["metadata"]["name"])
            self.assertEqual(argo.call_args.kwargs["query"]["listOptions.continue"], "page-2")
            argo.side_effect = None
            argo.return_value = workflow(12, self.other_company)
            self.assertEqual(client.get(status_path).status_code, 404)
            self.assertEqual(self.client.get(status_path).status_code, 403)
            argo.return_value = own
            self.assertEqual(self.session(other_operator).get(status_path).status_code, 404)
            data.assert_not_called()
            summary = client.get(status_path).json()
            self.assertEqual(summary["result"]["train_version"], "train-v1")
            self.assertIn("MinIO 콘솔", summary["links"])

    def test_independent_permission_changes_take_effect_for_current_sessions(self):
        self.cursor.execute("""
            INSERT INTO staff_permission SELECT %s, permission_id FROM permission WHERE code='ticket.read'
        """, (self.agent,))
        self.assertEqual(self.change_rights(self.agent, "analytics.read").status_code, 400)
        self.assertEqual(self.change_rights(self.agent, "chat.handle").status_code, 302)
        response = self.client.get(f"/settings/permissions/{self.agent}/")
        self.assertEqual(response.context["form"].initial["permissions"], ["chat.handle"])
        agent = self.session(self.agent)
        self.assertEqual(self.team_reply(agent).status_code, 403)
        self.assertEqual(self.change_rights(self.agent, "quick_reply.team.edit").status_code, 302)
        self.assertEqual(self.team_reply(agent).status_code, 302)
        self.assertEqual(agent.get("/analytics/").status_code, 403)
        self.cursor.execute("""
            SELECT code FROM staff_permission JOIN permission USING(permission_id)
            WHERE staff_user_id=%s ORDER BY code
        """, (self.agent,))
        self.assertEqual(self.cursor.fetchall(), [("quick_reply.team.edit",), ("ticket.read",)])
        owner = self.session(self.make_staff("Owner", "inside.test", self.company, None, "super_admin"))
        self.assertEqual(owner.post(f"/settings/permissions/{self.admin}/", {}).status_code, 302)
        self.cursor.execute(self.settings_sql.read_text(encoding="utf-8"))
        self.assertEqual(self.client.get("/analytics/").status_code, 403)
        self.assertEqual(self.client.get("/settings/permissions/").status_code, 200)

    def test_incomplete_permission_catalog_rejects_save(self):
        self.cursor.execute("DELETE FROM permission WHERE code='chat.handle'")
        self.assertEqual(self.change_rights(self.agent, "ticket.handle").status_code, 503)
        self.cursor.execute("SELECT 1 FROM staff_permission WHERE staff_user_id=%s", (self.agent,))
        self.assertIsNone(self.cursor.fetchone())

    def test_assignment_policy_is_saved_for_task10_and_scoped_to_company(self):
        from apps.assignment.services import get_policy
        from django.db import connection

        payload = {"enabled": "on", "batch_size": 5, "refill_mode": "after_all"}
        self.assertEqual(self.client.post(f"/settings/assignment/{self.agent}/", payload).status_code, 302)
        self.assertEqual(self.client.post(f"/settings/assignment/{self.foreign}/", payload).status_code, 404)
        self.assertEqual(self.session(self.agent).get("/settings/assignment/").status_code, 403)
        self.assertEqual(self.client.post(f"/settings/assignment/{self.agent}/",
                                          {**payload, "batch_size": 0}).status_code, 400)
        self.assertEqual(self.client.post(f"/settings/assignment/{self.agent}/",
                                          {"batch_size": 5, "refill_mode": "after_all"}).status_code, 302)
        with connection.cursor() as cursor:
            self.assertEqual(get_policy(cursor, self.company, self.agent), {
                "enabled": False, "batch_size": 5, "refill_mode": "after_all",
            })
            self.assertEqual(get_policy(cursor, self.company, self.admin), {
                "enabled": False, "batch_size": 1, "refill_mode": "after_all",
            })
            self.assertIsNone(get_policy(cursor, self.company, self.foreign))

    def test_reply_visibility_category_and_edit_are_scoped(self):
        agent = self.session(self.agent)
        self.assertEqual(self.team_reply(agent, "personal", self.other_category).status_code, 400)
        personal = self.team_reply(agent, "personal")
        self.assertEqual(personal.status_code, 302)
        self.assertNotContains(self.client.get("/settings/replies/"), "배송 안내")
        self.assertEqual(self.client.get(personal["Location"]).status_code, 404)
        edit = agent.post(personal["Location"], {
            "name": "배송 확인", "category_id": self.category, "body": "배송 상태를 확인했습니다.",
        })
        self.assertEqual(edit.status_code, 302)
        self.assertContains(agent.get("/settings/replies/"), "배송 확인")
        self.assertEqual(self.change_rights(self.agent, "quick_reply.team.edit").status_code, 302)
        shared = self.team_reply(agent)
        self.assertEqual(shared.status_code, 302)
        self.assertContains(self.client.get("/settings/replies/", {"scope": "team", "q": "배송",
                                                                 "category": self.category}), "배송 안내")
        self.assertNotContains(self.client.get("/settings/replies/", {"scope": "team", "q": "결제"}), "배송 안내")
        self.assertEqual(self.client.post(shared["Location"], {"action": "delete"}).status_code, 403)
        self.assertEqual(agent.post(shared["Location"], {"action": "delete"}).status_code, 302)

    def test_team_reply_belongs_to_team_after_employee_leaves(self):
        self.assertEqual(self.change_rights(self.agent, "quick_reply.team.edit").status_code, 302)
        author = self.session(self.agent)
        self.assertEqual(self.team_reply(author).status_code, 302)
        self.cursor.execute("DELETE FROM staff_user WHERE staff_user_id=%s", (self.agent,))
        self.assertContains(self.client.get("/settings/replies/", {"scope": "team"}), "배송 안내")

    def test_analytics_menu_follows_work_permission_and_saved_preference(self):
        agent = self.session(self.agent)
        for staff, client in ((self.admin, self.client), (self.agent, agent)):
            for granted in (True, False):
                self.cursor.execute("""
                    DELETE FROM staff_permission USING permission WHERE staff_permission.permission_id=permission.permission_id
                      AND staff_user_id=%s AND code='analytics.read'
                """, (staff,))
                if granted:
                    self.cursor.execute("""
                        INSERT INTO staff_permission SELECT %s,permission_id FROM permission WHERE code='analytics.read'
                    """, (staff,))
                for saved in (None, ["tickets", "analytics"], []):
                    with self.subTest(staff=staff, granted=granted, sidebar=saved):
                        preferences = {} if saved is None else {"sidebar": saved}
                        self.cursor.execute("UPDATE staff_user SET display_preferences_json=%s WHERE staff_user_id=%s",
                                            (json.dumps(preferences), staff))
                        allowed = granted and staff == self.admin
                        visible = allowed and (saved is None or "analytics" in saved)
                        display = client.get("/settings/display/")
                        self.assertEqual(display.status_code, 200)
                        self.assertEqual('value="analytics"' in display.content.decode(), allowed)
                        home = client.get("/home/")
                        self.assertEqual(home.status_code, 200)
                        self.assertEqual('href="/analytics/"' in home.content.decode(), visible)

    def test_display_preferences_are_saved_per_employee(self):
        agent = self.session(self.agent)
        page = agent.get("/settings/display/")
        self.assertContains(page, "카드 표시 및 순서")
        self.assertContains(page, "좌측 패널 표시 설정")
        cards = [{"id": "requests", "visible": False}, {"id": "tickets", "visible": True},
                 {"id": "performance", "visible": True}]
        response = agent.post("/settings/display/", {"sidebar": ["home", "analytics"], "cards": json.dumps(cards)})
        self.assertEqual(response["Location"], "/settings/display/?saved=1")
        self.assertEqual(agent.post("/settings/display/", {"sidebar": ["tickets"], "cards": "[]"}).status_code, 400)
        self.assertEqual(agent.post("/settings/display/cards/", {"cards": "[]"}).status_code, 400)
        reopened = self.session(self.agent).get("/home/")
        self.assertNotContains(reopened, 'class="desk-nav-item" href="/tickets/"')
        self.assertContains(reopened, '"id": "requests", "visible": false')
        self.assertContains(self.client.get("/home/"), 'class="desk-nav-item" href="/tickets/"')
        self.assertContains(agent.get("/settings/display/"), 'data-card="requests"')
        self.assertContains(agent.get("/home/"), 'href="/settings/display/?from=home"')
        saved_from_home = agent.post("/settings/display/?from=home", {
            "sidebar": ["home", "analytics"], "cards": json.dumps(cards),
        })
        self.assertEqual(saved_from_home["Location"], "/settings/display/?from=home&saved=1")

    def test_messenger_settings_keep_provider_routes_and_scope_employee_and_team(self):
        self.assertEqual(self.session(self.agent).get("/settings/messenger/").status_code, 403)
        self.assertEqual(self.client.post("/settings/messenger/", {
            "provider": "slack", "channel": "#transfer", "destination": "default",
        }).status_code, 302)
        for destination, own, other in (("team", self.team, self.other_team), ("staff", self.agent, self.foreign)):
            for target, expected in ((own, 302), (other, 400)):
                self.assertEqual(self.client.post("/settings/messenger/", {
                    "provider": "slack", "channel": f"#{destination}", "destination": destination, "target": target,
                }).status_code, expected)
        self.assertContains(self.client.get("/settings/messenger/"), "#transfer")
        self.assertContains(self.client.get("/settings/messenger/"), "#team")
        self.assertContains(self.client.get("/settings/messenger/"), "#staff")
        self.assertEqual(self.client.post("/settings/messenger/", {
            "provider": "discord", "channel": "#discord-transfer", "destination": "default",
        }).status_code, 302)
        self.assertNotContains(self.client.get("/settings/messenger/"), "#team")
        self.assertContains(self.client.get("/settings/messenger/?provider=slack"), "#team")
