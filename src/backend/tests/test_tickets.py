"""Test the API against the real PostgreSQL schema in a newly created disposable database."""
import json
import os
import re
import select
import unittest
from base64 import b64decode
from contextlib import closing
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from argon2 import PasswordHasher
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import ProgrammingError, connection
from django.test import Client, override_settings, tag
from django.urls import reverse
from django.utils import timezone
from docx import Document

from apps.chat import pdf_imports
from apps.tickets import discord_form_intake
from config.http import DeskError
from tests.database import use_database
from tests.test_counselor_skills import policy_file
from tests.test_policy_formats import excel_file, hwpx_file, pptx_file, xlsm_file
from tests.test_policy_pdf import SAMPLE as PDF_SAMPLE
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from tests.policy_model_fixture import select_policy_row


SRC = Path(__file__).resolve().parents[2]


@unittest.skipUnless(os.environ.get("VOC_TICKET_TEST_ADMIN_DSN"), "Set VOC_TICKET_TEST_ADMIN_DSN for PostgreSQL tests")
class TicketTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        admin_dsn = os.environ["VOC_TICKET_TEST_ADMIN_DSN"]
        database = "ticket_api_test_" + uuid4().hex
        with closing(psycopg2.connect(admin_dsn)) as admin, admin.cursor() as cursor:
            admin.autocommit = True
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        cls.addClassCleanup(cls.drop_db, admin_dsn, database)
        cls.dsn = make_dsn(admin_dsn, dbname=database)
        cls.cn = psycopg2.connect(cls.dsn)
        cls.cn.autocommit = True
        cls.addClassCleanup(cls.cn.close)
        cls.cur = cls.cn.cursor()
        cls.addClassCleanup(cls.cur.close)
        for filename in ("schema.sql", "capture_schema.sql", "ticket_schema.sql", "training_schema.sql", "settings_schema.sql",
                         "followup_schema.sql", "knowledge_schema.sql"):
            cls.cur.execute((SRC / "collector" / filename).read_text(encoding="utf-8"))
        password_hash = PasswordHasher().hash("SamplePass1!")
        cls.employees = []
        cls.tickets = []
        for i in (1, 2):
            tenant = f"tenant-{i}"
            company, domain, employee = (str(uuid4()) for _ in range(3))
            cls.cur.execute("INSERT INTO domain(domain_id,name) VALUES (%s,%s)", (domain, tenant))
            cls.cur.execute("INSERT INTO company(company_id,email_domain,domain_id) VALUES (%s,%s,%s)",
                            (company, f"qa{i}.test", domain))
            cls.cur.execute("INSERT INTO staff_user(staff_user_id,company_id,email,name,password_hash) "
                            "VALUES (%s,%s,%s,'시험 상담사',%s)", (employee, company, f"agent1@qa{i}.test", password_hash))
            cls.cur.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM permission WHERE code IN ('ticket.read','ticket.read.all')",
                            (employee,))
            cls.employees.append(employee)
            if i == 1:
                cls.cur.execute("INSERT INTO team(company_id,name) VALUES (%s,'배송팀') RETURNING team_id", (company,))
                cls.team = str(cls.cur.fetchone()[0])
            for ch in ("gmail", "discord"):
                cls.cur.execute("INSERT INTO channel(company_id,type,name) VALUES (%s,%s,%s) RETURNING channel_id",
                                (company, ch, ch))
                channel = cls.cur.fetchone()[0]
                room = "101" if ch == "discord" else ""
                cls.cur.execute("INSERT INTO voc.ticket_source_connection VALUES(%s,%s,%s,%s,%s,%s)",
                                (tenant, ch, "account", room, company, channel))
                message_count = (2 if i == 1 else 11) if ch == "gmail" else 1
                for num in range(1, message_count + 1):
                    ident = str(uuid4())
                    moment = f"2024-02-{num:02}T16:00:00Z"
                    cls.cur.execute("INSERT INTO voc.bronze_message VALUES(%s,%s,%s,'account',%s,'qa',%s,'{}','{}')",
                                    (ident, tenant, ch, str(num), moment))
                    cls.cur.execute("""
                        INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,
                            source_message_id,source_conversation_id,source_channel_id,message_kind,sender_ref,
                            body_text,body_version,received_at,source_metadata_json)
                        VALUES (4,%s,%s,%s,'account',%s,'thread',%s,'customer_inquiry','customer_10',%s,1,%s,%s)
                        """, (ident, tenant, ch, str(num), room or None, '배송 요청 '+str(num), moment,
                              '{}' if room else '{"label_ids":[],"to_addresses":[]}'))
                    cls.cur.execute("SELECT ticket_id FROM ticket WHERE source_event_id=%s", (ident,))
                    cls.tickets.append(str(cls.cur.fetchone()[0]))

        a, b, discord, *_ = cls.tickets
        cls.cur.execute("UPDATE ticket SET assigned_team_id=%s WHERE ticket_id IN (%s,%s)", (cls.team,a,b))
        cls.cur.execute("""
            UPDATE ticket SET assignee_id=%s,status='보류',sentiment='부정',sentiment_status='succeeded'
            WHERE ticket_id=%s""", (cls.employees[0],b))
        cls.cur.execute("INSERT INTO ticket_duplicate_candidate(ticket_id,candidate_ticket_id) VALUES (%s,%s)",
                        sorted((a,discord)))
        for name in ("ticket_recontact_schema.sql", "ticket_recontact_activation.sql"):
            cls.cur.execute((SRC / "collector" / name).read_text(encoding="utf-8"))
        cls.enterClassContext(use_database(cls.dsn))

    @staticmethod
    def drop_db(dsn, name):
        with closing(psycopg2.connect(dsn)) as admin, admin.cursor() as cursor:
            admin.autocommit = True
            cursor.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))

    def setUp(self):
        self.client = Client()

    def test_ticket_displays_last_sentiment_during_and_after_failed_reclassification(self):
        self.login()
        ticket_id = self.tickets[1]
        update = "UPDATE ticket SET sentiment_status=%s WHERE ticket_id=%s"
        self.addCleanup(self.cur.execute, update, ("succeeded", ticket_id))
        for state in ("running", "failed"):
            with self.subTest(state=state):
                self.cur.execute(update, (state, ticket_id))
                response = self.client.get(f"/tickets/{ticket_id}/")
                self.assertEqual(response.status_code, 200)
                self.assertIn('data-emotion="부정">부정</span>', response.text)

    def test_channel_catalog_is_unconfigured_and_restricted_to_technical_admins(self):
        page = "/settings/channels/"
        self.assertEqual(self.client.get(page).status_code, 302)
        self.login()
        set_role = "UPDATE staff_user SET role=%s WHERE staff_user_id=%s"
        self.addCleanup(self.cur.execute, set_role, ("agent", self.employees[0]))
        for role in ("super_admin", "engineer_admin", "engineer", "admin", "agent"):
            with self.subTest(role=role):
                self.cur.execute(set_role, (role, self.employees[0]))
                allowed = role in ("super_admin", "engineer_admin")
                account = self.client.get("/settings/account/")
                self.assertEqual(account.status_code, 200)
                self.assertEqual(f'href="{page}"' in account.text, allowed)
                response = self.client.get(page)
                self.assertEqual(response.status_code, 200 if allowed else 403)
                if allowed:
                    self.assertEqual(response.text.count('class="channel-toggle" disabled'), 10)
                    self.assertEqual(response.text.count(">수집 연결 미등록</button>"), 3)
                    self.assertEqual(response.text.count(">수집 제어 미지원</button>"), 7)
                    self.assertIn("/api/settings/channels/", response.text)
                    self.assertEqual(self.client.post(page).status_code, 405)
                    for tab, count in (("mcp", 4), ("api", 4), ("custom", 2), ("unknown", 10)):
                        html = self.client.get(page, {"tab": tab}).text
                        self.assertEqual(len(re.findall(r'<section class="channel-card"(?!\s+hidden)', html)), count)

    def restricted_channel_web(self):
        name, password = "web_" + uuid4().hex, uuid4().hex
        role = sql.Identifier(name)
        self.cur.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER PASSWORD %s").format(role), (password,))
        self.addCleanup(self.cur.execute, sql.SQL("DROP ROLE {}").format(role))
        self.addCleanup(self.cur.execute, sql.SQL("DROP OWNED BY {}").format(role))
        self.cur.execute(sql.SQL("""
            GRANT USAGE ON SCHEMA voc TO {0};
            GRANT SELECT ON staff_session, staff_user, company, team, permission, staff_permission,
                category, voc.ticket_source_connection, voc.bronze_message TO {0};
            GRANT INSERT ON voc.bronze_message, voc.standardize_outbox TO {0};
        """).format(role))
        self.enterContext(use_database(make_dsn(self.dsn, user=name, password=password)))
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_user")
            self.assertEqual(cursor.fetchone(), (name,))
            with self.assertRaises(ProgrammingError) as denied:
                cursor.execute("SELECT enabled FROM voc.mcp_stream FOR SHARE")
            self.assertEqual(denied.exception.__cause__.pgcode, "42501")
        grants = SRC / "infra/web-delivery/channel_web_grants.sql"
        return grants.read_text(encoding="utf-8").replace(':"web_role"', role.as_string(self.cn))

    def test_channel_switch_is_scoped_versioned_and_csrf_protected(self):
        self.login()
        api = "/api/settings/channels/"
        self.cur.execute("""INSERT INTO voc.mcp_stream
            (source_company_id,source_connection_id,stream,provider,route_type,route_connection,route_channel,heartbeat)
            VALUES ('tenant-1','mail','voc','gmail','gmail','account','',now()),
                   ('tenant-2','mail','voc','gmail','gmail','account','',now()) RETURNING id""")
        own, other = [f"{api}{row[0]}/" for row in self.cur]
        self.addCleanup(self.cur.execute, "DELETE FROM voc.mcp_stream")
        data = {"enabled": "true", "revision": "0"}
        grants = self.restricted_channel_web()
        self.assertEqual(self.client.post(own, data).status_code, 403)
        role = "UPDATE staff_user SET role=%s WHERE staff_user_id=%s"
        self.cur.execute(role, ("engineer_admin", self.employees[0]))
        self.addCleanup(self.cur.execute, role, ("agent", self.employees[0]))
        self.assertEqual(self.client.get("/settings/channels/").status_code, 503)
        self.cur.execute(grants)
        self.assertEqual(self.client.get("/settings/channels/").status_code, 200)
        self.assertEqual(self.client.get(api).status_code, 200)
        self.assertEqual(self.client.post(other, data).status_code, 404)
        self.assertEqual(self.client.get(own).status_code, 405)
        self.assertEqual(self.client.post(api).status_code, 405)
        browser = Client(enforce_csrf_checks=True)
        browser.cookies = self.client.cookies
        self.assertEqual(browser.post(own, data).status_code, 403)
        html = self.client.get("/settings/channels/").text
        self.assertEqual(html.count('role="switch"'), 1)
        self.assertNotIn("Gmail 수집 연결 미등록", html)
        self.assertEqual(html.count(">수집 연결 미등록</button>"), 2)
        self.assertIn("csrfmiddlewaretoken", html)
        token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', html)[1]
        for _ in range(2):
            self.assertEqual(browser.post(own, data, HTTP_X_CSRFTOKEN=token).status_code, 200)
        row, = self.client.get(api).json()["channels"]
        self.assertEqual((row["state"], row["revision"]), ("pending", "1"))
        for state, label in (("quota", "할당량 초과"), ("rate_limit", "호출 제한")):
            self.cur.execute("UPDATE voc.mcp_stream SET state=%s WHERE source_company_id='tenant-1'", (state,))
            row, = self.client.get(api).json()["channels"]
            self.assertEqual((row["enabled"], row["label"]), (True, label + " · 재시도 대기"))
            self.assertIn(label, self.client.get("/settings/channels/").text)
        data["enabled"] = "false"
        self.assertEqual(self.client.post(own, data).status_code, 409)
        data["revision"] = "1"
        self.assertEqual(self.client.post(own, data).status_code, 200)
        self.cur.execute(grants)
        self.cur.execute(role, ("super_admin", self.employees[0]))
        self.assertEqual(self.client.get(api).json()["channels"][0]["state"], "stopping")
        self.cur.execute(role, ("agent", self.employees[0]))
        self.assertEqual(self.client.get(api).status_code, 403)

    def test_super_admin_can_read_customer_work_pages_within_company(self):
        self.login()
        staff_id = self.employees[0]
        set_role = "UPDATE staff_user SET role=%s WHERE staff_user_id=%s"
        self.cur.execute(set_role, ("super_admin", staff_id))
        self.addCleanup(self.cur.execute, set_role, ("agent", staff_id))
        for path in ("/tickets/", "/inbox/", "/follow-up/", f"/tickets/{self.tickets[0]}/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(self.client.get(f"/tickets/{self.tickets[-1]}/").status_code, 404)
        self.assertIn('data-follow-dialog="follow-register"', self.client.get("/follow-up/").text)
        track = f"/api/follow-up/tracks/{self.tickets[0]}"
        self.assertEqual(self.client.post(track).status_code, 201)
        self.assertEqual(self.client.delete(track).status_code, 204)

        self.assertEqual(self.client.get("/settings/policies/manage/").status_code, 200)
        catalog = reverse("policy:categories")
        documents = reverse("policy:documents")
        category = "슈퍼어드민 업로드 검증"
        self.assertEqual(self.client.post(catalog, {"action": "add", "name": category}).status_code, 302)
        self.addCleanup(
            self.cur.execute, "DELETE FROM knowledge.category WHERE name=%s AND company_id="
            "(SELECT company_id FROM staff_user WHERE staff_user_id=%s)", (category, staff_id),
        )
        upload = self.client.post(documents, {
            "title": "슈퍼어드민 등록 문서", "category": category, "effective_from": "2025-01-01",
            "document": SimpleUploadedFile("policy.docx", policy_file()),
        })
        self.assertEqual(upload.status_code, 302, upload.text)
        preview = self.client.get(upload.url)
        self.assertEqual(preview.status_code, 200)
        key = (preview.context["item"]["document_id"],)
        self.addCleanup(self.cur.execute, "DELETE FROM knowledge.document WHERE document_id=%s", key)
        self.addCleanup(self.cur.execute, "DELETE FROM knowledge.document_version WHERE document_id=%s", key)

    def test_ticket_detail_registers_followup_and_opens_panel_on_row_selection(self):
        self.login()
        ticket = self.tickets[2]
        detail = reverse("tickets:detail", args=(ticket,))
        register = reverse("tickets:register-followup", args=(ticket,))
        payload = {"assignee_id": self.employees[0],
                   "scheduled_at": (timezone.now() + timedelta(hours=2)).isoformat()}
        self.assertNotIn('data-detail-dialog="detail-followup-dialog"', self.client.get(detail).text)
        self.assertEqual(self.client.post(register, payload).status_code, 403)
        self.grant_conduct()
        self.assertContainsHTML(self.client.get(detail), 'data-detail-dialog="detail-followup-dialog"')
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.cookies.update(self.client.cookies)
        self.assertEqual(csrf_client.post(register, payload).status_code, 403)
        headers = {"HTTP_X_CSRFTOKEN": csrf_client.cookies["csrftoken"].value}
        invalid = csrf_client.post(register, {**payload, "scheduled_at": "bad"}, **headers)
        self.assertEqual(invalid.status_code, 422)
        self.assertIn('id="detail-followup-dialog" data-reopen', invalid.text)
        foreign = csrf_client.post(register, {**payload, "assignee_id": self.employees[1]}, **headers)
        self.assertEqual(foreign.status_code, 404)
        self.cur.execute("""
            INSERT INTO staff_user(company_id,email,name,password_hash)
            SELECT company_id,'followup-detail@qa1.test','후속 담당자',password_hash
            FROM staff_user WHERE staff_user_id=%s RETURNING staff_user_id
        """, (self.employees[0],))
        assignee = str(self.cur.fetchone()[0])
        self.addCleanup(self.cur.execute, "DELETE FROM staff_user WHERE staff_user_id=%s", (assignee,))
        self.cur.execute("""
            INSERT INTO staff_permission SELECT %s,permission_id FROM permission
            WHERE code IN ('ticket.read','ticket.read.all','ticket.handle')
        """, (assignee,))
        self.addCleanup(self.cur.execute, "DELETE FROM followup_track WHERE ticket_id=%s", (ticket,))
        self.addCleanup(self.cur.execute, "DELETE FROM followup_contact WHERE ticket_id=%s", (ticket,))
        payload["assignee_id"] = assignee
        registered = csrf_client.post(register, payload, **headers)
        self.assertEqual(registered.status_code, 302, registered.text)
        followup_url = reverse("followup:page")
        self.assertEqual(registered["Location"], f"{followup_url}?tab=tracked&notice=registered")
        repeated = csrf_client.post(register, payload, **headers)
        self.assertEqual(repeated.status_code, 302)
        self.assertEqual(repeated["Location"], registered["Location"].replace("notice=registered", "notice=existing"))
        listing = csrf_client.get(registered["Location"])
        row_url = f"{followup_url}?tab=tracked&selected={ticket}"
        self.assertContainsHTML(listing, f'href="{row_url.replace("&", "&amp;")}#follow-detail"')
        self.assertNotIn('id="follow-detail"', listing.text)
        self.assertNotIn("follow-page-with-drawer", listing.text)
        selected = csrf_client.get(row_url)
        for value in ("추적 티켓 상세", 'data-selected', f'href="{detail}"', "follow-page-with-drawer"):
            self.assertContainsHTML(selected, value)
        closed = csrf_client.get(selected.context["close_detail_url"])
        self.assertNotIn('id="follow-detail"', closed.text)
        self.assertContainsHTML(closed, "#follow-detail")
        self.assertContainsHTML(csrf_client.get(reverse("followup:page"), {"tab": "scheduled"}), "후속 담당자")
        self.assertEqual(csrf_client.get(reverse("followup:page"), {
            "tab": "scheduled", "selected": str(uuid4()),
        }).context["detail"], None)
        self.cur.execute("SELECT count(*), min(assignee_id::text) FROM followup_contact WHERE ticket_id=%s", (ticket,))
        self.assertEqual(self.cur.fetchone(), (1, assignee))
        self.cur.execute("SELECT assignee_id FROM ticket WHERE ticket_id=%s", (ticket,))
        self.assertIsNone(self.cur.fetchone()[0])

    def test_followup_tracking_notifications_and_contact_completion(self):
        base = "/api/follow-up"
        tracked = self.tickets[0]
        self.assertEqual(self.client.get(base + "/tracks").status_code, 401)
        self.login()
        track = base + "/tracks/" + tracked
        self.assertEqual(self.client.post(base + "/tracks/" + self.tickets[-1]).status_code, 404)
        self.assertEqual(self.client.post(track).status_code, 201)
        self.assertEqual(self.client.post(track).status_code, 200)
        self.assertEqual(self.client.get(base + "/tracks").json()["items"][0]["ticket_uuid"], tracked)
        self.assertEqual(self.client.get(base + "/notifications").json()["count"], 0)
        writer = Client()
        self.cur.execute("""
            INSERT INTO staff_user(company_id,email,name,password_hash)
            SELECT company_id,'followup@qa1.test','메모 작성자',password_hash
            FROM staff_user WHERE staff_user_id=%s RETURNING staff_user_id
        """, (self.employees[0],))
        staff = self.cur.fetchone()[0]
        self.addCleanup(self.cur.execute, "DELETE FROM staff_user WHERE staff_user_id=%s", (staff,))
        self.addCleanup(self.cur.execute, "DELETE FROM ticket_message WHERE staff_user_id IN (%s,%s)",
                        (staff, self.employees[0]))
        self.cur.execute("""
            INSERT INTO staff_permission SELECT %s,permission_id FROM permission
            WHERE code IN ('ticket.read','ticket.read.all','ticket.handle')
        """, (staff,))
        logged_in = writer.post("/api/auth/login", {"email": "followup@qa1.test", "password": "SamplePass1!"},
                                content_type="application/json")
        self.assertEqual(logged_in.status_code, 200)
        self.cur.execute("""
            INSERT INTO staff_permission SELECT %s,permission_id FROM permission
            WHERE code='ticket.handle' ON CONFLICT DO NOTHING
        """, (self.employees[0],))
        self.addCleanup(self.cur.execute, """
            DELETE FROM staff_permission USING permission
            WHERE staff_permission.permission_id=permission.permission_id
              AND staff_user_id=%s AND code IN ('ticket.handle','chat.handle')
        """, (self.employees[0],))
        for client in (self.client, writer):
            self.assertEqual(client.post(f"/api/tickets/{tracked}/memos", {"body": "팔로업 메모"},
                                         content_type="application/json").status_code, 201)
        self.assertEqual(writer.post(f"/api/tickets/{self.tickets[-1]}/memos", {"body": "권한 밖 메모"},
                                     content_type="application/json").status_code, 404)
        event = str(uuid4())
        message = "followup-" + event
        self.cur.execute("""
            INSERT INTO voc.bronze_message VALUES(%s,'tenant-1','gmail','account',%s,'qa',now(),'{}','{}')
        """, (event, message))
        self.cur.execute("""
            INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,
                source_message_id,source_conversation_id,message_kind,sender_ref,
                body_text,body_version,received_at,source_metadata_json)
            VALUES (4,%s,'tenant-1','gmail','account',%s,'thread','customer_inquiry','customer_10',
                    '배송 후속 문의',1,now(),'{"label_ids":[],"to_addresses":[]}')
        """, (event, message))
        self.cur.execute("SELECT ticket_id FROM ticket WHERE source_event_id=%s", (event,))
        followup = str(self.cur.fetchone()[0])
        self.addCleanup(self.cur.execute, "UPDATE voc.silver_message SET message_kind='other' WHERE event_id=%s",
                        (event,))
        notifications = self.client.get(base + "/notifications").json()
        self.assertEqual(notifications["count"], 2)
        self.assertEqual(self.client.get(base + "/notifications", {"summary": "1"}).json(),
                         {"count": 2, "ticket_count": 1})
        header_alerts = self.client.get(reverse("workspace:notifications")).json()["items"]
        updates = [item for item in header_alerts if item["kind"] == "followup"]
        self.assertEqual(len(updates), 2)
        self.assertTrue(all(item["tracked_ticket"] == tracked for item in updates))
        state = self.client.get(reverse("followup:page-data")).json()
        self.assertEqual(state["tracks"][0]["ticket_uuid"], tracked)
        self.assertEqual({item["kind"] for item in state["notifications"]}, {"memo", "customer_inquiry"})
        self.assertEqual({item["kind"] for item in notifications["items"]}, {"memo", "customer_inquiry"})
        self.assertEqual(next(item for item in notifications["items"] if item["kind"] == "customer_inquiry")
                         ["related_ticket_uuid"], followup)
        self.cur.execute("UPDATE ticket SET status='답변완료' WHERE ticket_id=%s", (tracked,))
        self.addCleanup(self.cur.execute, "UPDATE ticket SET status='미처리' WHERE ticket_id=%s", (tracked,))
        self.assertEqual(self.client.get(base + "/notifications").json()["count"], 1)
        self.assertEqual(writer.get(base + "/notifications").json()["count"], 0)

        contacts = base + "/contacts"
        response = self.client.post(contacts, {
            "ticket_uuid": tracked, "assignee_uuid": self.employees[0],
            "reason": "배송 안내", "scheduled_at": "2026-11-25T14:00:00+09:00",
        }, content_type="application/json")
        self.assertEqual(response.status_code, 201, response.text)
        ident = response.json()["contact_uuid"]
        self.assertEqual(self.client.get(contacts, {"q": "배송 안내", "source": "ticket"}).json()["items"][0]
                         ["contact_uuid"], ident)
        self.assertEqual(writer.get(f"{contacts}/{ident}").status_code, 404)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.cookies.update(self.client.cookies)
        self.assertEqual(csrf_client.post(f"{contacts}/{ident}/complete").status_code, 403)
        done = {"result": "배송 완료 확인", "contacted_at": "2026-11-25T14:12:00+09:00"}
        for result, expected in ((done, 200), (done, 200), ({**done, "result": "다름"}, 409)):
            response = self.client.post(f"{contacts}/{ident}/complete", result, content_type="application/json")
            self.assertEqual(response.status_code, expected, response.text)
        self.assertEqual(self.client.get(contacts).json()["items"], [])
        result = self.client.get(contacts, {"state": "completed", "q": "배송 완료"}).json()["items"][0]
        self.assertEqual(result["completed_by_uuid"], self.employees[0])
        self.assertNotEqual(result["scheduled_at"], result["contacted_at"])
        self.assertEqual(self.client.get(result["source_url"]).status_code, 200)
        self.assertEqual(self.client.delete(track).status_code, 204)
        self.assertEqual(self.client.get(base + "/tracks").json()["items"], [])
        self.assertEqual(self.client.get(base + "/notifications").json()["count"], 0)

        self.cur.execute("""
            INSERT INTO chat(company_id,customer_id,domain_id,channel_id,status,waiting_at)
            SELECT company_id,customer_id,domain_id,channel_id,'waiting',now()
            FROM ticket WHERE ticket_id=%s RETURNING chat_id
        """, (tracked,))
        chat = str(self.cur.fetchone()[0])
        self.cur.execute("""
            INSERT INTO chat_message(chat_id,sender_type,message_type,body,sent_at)
            VALUES (%s,'customer','inquiry','배송지 변경 상담',now())
        """, (chat,))
        appointment = {"chat_uuid": chat, "assignee_uuid": self.employees[0],
                       "reason": "상담 후 연락", "scheduled_at": "2026-11-26T10:30:00+09:00"}
        self.assertEqual(self.client.post(contacts, appointment, content_type="application/json").status_code, 403)
        self.cur.execute("""
            INSERT INTO staff_permission SELECT %s,permission_id FROM permission WHERE code='chat.handle'
        """, (self.employees[0],))
        response = self.client.post(contacts, appointment, content_type="application/json")
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(self.client.get(contacts, {"source": "ticket"}).json()["items"], [])
        [consultation] = self.client.get(contacts, {"source": "chat", "q": "배송지 변경"}).json()["items"]
        self.assertEqual(self.client.get(consultation["source_url"]).json()["messages"][0]["body"], "배송지 변경 상담")
        self.assertEqual(writer.get(consultation["source_url"]).status_code, 403)
        chat_page = reverse("followup:chat-page", args=[chat])
        state = self.client.get(reverse("followup:page-data")).json()
        self.assertTrue(any(item["chat_uuid"] == chat for item in state["contacts"]))
        self.assertContainsHTML(self.client.get(chat_page), "배송지 변경 상담")
        self.assertEqual(writer.get(chat_page).status_code, 403)
        self.login(company=2)
        self.assertEqual(self.client.get(f"{contacts}/{ident}").status_code, 404)

    def test_followup_sidebar_requires_admin_role_and_dashboard_grant_in_current_session(self):
        self.login()
        url = reverse("followup:page")
        staff = self.employees[0]
        self.cur.execute("SELECT permission_id FROM permission WHERE code='analytics.read'")
        permission = self.cur.fetchone()[0]
        remove = "DELETE FROM staff_permission WHERE staff_user_id=%s AND permission_id=%s"
        self.addCleanup(self.cur.execute, remove, (staff, permission))

        before = self.client.get(url)
        self.assertEqual(before.status_code, 200)
        self.assertNotIn('href="/analytics/"', before.content.decode())
        self.cur.execute("INSERT INTO staff_permission(staff_user_id,permission_id) VALUES (%s,%s)", (staff, permission))
        agent = self.client.get(url)
        self.assertEqual(agent.status_code, 200)
        self.assertNotIn('href="/analytics/"', agent.text)
        set_role = "UPDATE staff_user SET role=%s WHERE staff_user_id=%s"
        self.addCleanup(self.cur.execute, set_role, ("agent", staff))
        self.cur.execute(set_role, ("admin", staff))
        self.assertContainsHTML(self.client.get(url), 'href="/analytics/"')
        self.cur.execute(remove, (staff, permission))
        revoked = self.client.get(url)
        self.assertEqual(revoked.status_code, 200)
        self.assertNotIn('href="/analytics/"', revoked.content.decode())

    def test_followup_page_and_api_mutations_use_django(self):
        page_url = reverse("followup:page")
        self.assertEqual(self.client.get(page_url).status_code, 302)
        self.login()
        self.assertContainsHTML(self.client.get(reverse("workspace:inbox")), f'href="{page_url}"')
        page = self.client.get(page_url)
        for value in ('id="follow-title"', 'id="follow-register"', "followup/page.css", "followup/page.js", "shared/vip-logo.webp"):
            self.assertContainsHTML(page, value)
        ticket = self.tickets[1]
        register = reverse("followup:track-schedule")
        state = reverse("followup:page-data")
        self.assertTrue(any(item["ticket_uuid"] == ticket for item in self.client.get(state).json()["tickets"]))
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.cookies.update(self.client.cookies)
        data = {"ticket_uuid": ticket, "scheduled_at": (timezone.now() + timedelta(hours=2)).isoformat()}
        headers = {"HTTP_X_CSRFTOKEN": csrf_client.cookies["csrftoken"].value}
        request_json = {"content_type": "application/json"}
        self.assertEqual(csrf_client.post(register, data, **request_json).status_code, 403)
        self.assertEqual(csrf_client.post(register, {**data, "scheduled_at": timezone.now().isoformat()},
                                          **request_json, **headers).status_code, 422)
        created = csrf_client.post(register, data, **request_json, **headers)
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(csrf_client.post(register, data, **request_json, **headers).status_code, 409)
        snapshot = csrf_client.get(state).json()
        [contact] = [row for row in snapshot["contacts"] if row["contact_uuid"] == created.json()["contact_uuid"]]
        [tracked] = snapshot["tracks"]
        self.assertNotIn(ticket, {item["ticket_uuid"] for item in snapshot["tickets"]})
        self.assertEqual(contact["reason"], "추적 후속 연락")
        self.assertEqual(contact["assignee_uuid"], self.employees[0])
        self.assertTrue(contact["reminders_started_at"])
        self.assertIsNone(contact["reminders_stopped_at"])
        completed = csrf_client.post(contact["complete_url"],
                                     {"result": "고객 확인", "contacted_at": timezone.now().isoformat()},
                                     **request_json, **headers)
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertEqual(completed.json()["result"], "고객 확인")
        self.assertTrue(completed.json()["reminders_stopped_at"])
        self.assertEqual(csrf_client.delete(tracked["remove_url"], **headers).status_code, 204)
        self.assertEqual(csrf_client.get("/api/follow-up/tracks").json()["items"], [])
        self.assertTrue(any(item["result"] == "고객 확인" for item in csrf_client.get(state).json()["contacts"]))

    def test_followup_html_forms_render_and_persist_state(self):
        self.login()
        page = reverse("followup:page")
        ticket = self.tickets[0]
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.cookies.update(self.client.cookies)
        self.assertContainsHTML(csrf_client.get(page), f'value="{ticket}"')
        headers = {"HTTP_X_CSRFTOKEN": csrf_client.cookies["csrftoken"].value}
        register = {"action": "register", "ticket_id": ticket, "scheduled_at": "2000-01-01T12:00"}
        self.assertEqual(csrf_client.post(page, register).status_code, 403)
        invalid = csrf_client.post(page, register, **headers)
        self.assertEqual(invalid.status_code, 422)
        self.assertIn("현재보다 늦은 추적 날짜와 시각을 입력해 주세요.", invalid.text)
        register["scheduled_at"] = timezone.localtime(timezone.now() + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
        tracked = csrf_client.post(page, register, follow=True, **headers)
        self.assertContainsHTML(tracked, "추적을 등록했습니다.")
        self.assertNotIn('id="follow-detail"', tracked.text)
        selected = csrf_client.get(page, {"selected": ticket})
        self.assertContainsHTML(selected, f'href="{reverse("tickets:detail", args=[ticket])}"')
        self.assertContainsHTML(csrf_client.get(page, {"q": "no-matching-ticket"}), "조회 결과 0건")
        self.assertContainsHTML(csrf_client.get(page, {"tab": "scheduled"}), "추적 후속 연락")
        contacts = csrf_client.get(reverse("followup:page-data")).json()["contacts"]
        [contact] = [row for row in contacts if row["ticket_uuid"] == ticket and row["contacted_at"] is None]
        response = csrf_client.post(page + "?tab=scheduled&selected=" + contact["contact_uuid"], {
            "action": "complete", "contact_uuid": contact["contact_uuid"], "result": "Django 폼으로 연락 완료",
            "contacted_at": timezone.now().isoformat(),
        }, follow=True, **headers)
        self.assertContainsHTML(response, "연락 완료를 저장했습니다.")
        self.assertContainsHTML(response, "Django 폼으로 연락 완료")
        response = csrf_client.post(page, {"action": "untrack", "ticket_id": ticket}, follow=True, **headers)
        self.assertContainsHTML(response, "추적을 해제했습니다.")
        self.assertContainsHTML(response, "조회 결과 0건")

    def test_inbox_links_received_transfers_and_reviews_to_their_own_ticket(self):
        # The second fixture belongs to the recipient, the first is outside their scope.
        review_ticket, transfer_ticket = self.tickets[:2]
        recipient, outsider = self.employees
        self.cur.execute("""
            INSERT INTO staff_user(company_id,email,name,password_hash)
            SELECT company_id,'agent2@qa1.test','요청 상담사',password_hash FROM staff_user WHERE staff_user_id=%s
            RETURNING staff_user_id
        """, (recipient,))
        sender = self.cur.fetchone()[0]
        # Exercise a real inbox link with basic read permission only.
        self.cur.execute("DELETE FROM staff_permission WHERE staff_user_id=%s AND permission_id IN "
                         "(SELECT permission_id FROM permission WHERE code='ticket.read.all')", (recipient,))
        self.addCleanup(self.cur.execute, "INSERT INTO staff_permission SELECT %s,permission_id FROM permission "
                        "WHERE code='ticket.read.all' ON CONFLICT DO NOTHING", (recipient,))
        self.addCleanup(self.delete_inbox_fixture, sender)
        self.cur.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM permission WHERE code IN ('ticket.read','ticket.read.all')", (sender,))
        requests = {}
        for kind, ticket, receiver, memo in (
            ("transfer", transfer_ticket, recipient, "배송 담당 변경"),
            ("review", review_ticket, recipient, "응대 문구 검토"),
            ("outside", review_ticket, outsider, "다른 회사 요청"),
            ("other", review_ticket, sender, "다른 상담사 요청"),
        ):
            self.cur.execute("""
                INSERT INTO collab_request(ticket_id,requester_id,recipient_id,request_type,memo)
                VALUES (%s,%s,%s,%s,%s) RETURNING collab_request_id
            """, (ticket, sender, receiver, "transfer" if kind == "transfer" else "review", memo))
            requests[kind] = self.cur.fetchone()[0]
        self.cur.execute("""
            INSERT INTO collab_request_attachment(collab_request_id,original_filename,content_type,storage_key,size_bytes)
            VALUES (%s,'검토.txt','text/plain','private/fixture',12)
        """, (requests["review"],))
        url = reverse("workspace:notifications")
        self.assertEqual(self.client.get(url).status_code, 401)
        self.login()
        self.cur.execute("""
            UPDATE company SET name='encore mall' WHERE company_id=(
                SELECT company_id FROM staff_user WHERE staff_user_id=%s)
        """, (recipient,))
        self.addCleanup(self.cur.execute, "UPDATE company SET name=NULL WHERE email_domain='qa1.test'")
        self.assertContainsHTML(self.client.get(reverse("accounts:account")), "encore mall")
        home = self.client.get(reverse("workspace:home"))
        self.assertContainsHTML(home, 'class="desk-company" title="encore mall"')
        self.assertContainsHTML(home, "data-notifications-url")
        items = self.client.get(url).json()["items"]
        transfer = next(item for item in items if item["kind"] == "transfer")
        self.assertIn("배송 담당 변경", transfer["body"])
        self.assertTrue(transfer["unread"])
        self.assertEqual(self.client.get(transfer["url"]).status_code, 200)
        for kind, ticket, memo in (("transfer", transfer_ticket, "배송 담당 변경"), ("review", review_ticket, "응대 문구 검토")):
            with self.subTest(kind=kind):
                page = self.client.get("/inbox/", {"tab": kind, "request": requests[kind]})
                self.assertContainsHTML(page, memo)
                detail = reverse("tickets:detail", args=[ticket])
                self.assertContainsHTML(page, f'href="{detail}">티켓 열기')
                linked = self.client.get(detail)
                self.assertEqual(linked.status_code, 200)
                if kind == "review":
                    self.assertIn("읽기 전용", linked.text)
        self.assertContainsHTML(page, "검토.txt")
        self.assertEqual({tab: (count, attention) for tab, _, count, attention in page.context["tabs"]},
                         {"transfer": (1, 1), "review": (1, 1), "sent_transfer": (0, 0), "sent_review": (0, 0)})
        self.assertContainsHTML(page, "검토 대기")
        self.assertNotIn('class="inbox-unread-label"', page.text)
        self.assertNotIn("private/fixture", page.text)
        self.assertNotIn("다른 상담사 요청", page.text)
        self.assertEqual(self.client.get("/inbox/", {"request": requests["other"]}).status_code, 404)
        read = reverse("workspace:inbox-read", args=["request", requests["review"]])
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.cookies.update(self.client.cookies)
        self.assertEqual(csrf_client.post(read).status_code, 403)
        first = csrf_client.post(read, HTTP_X_CSRFTOKEN=csrf_client.cookies["csrftoken"].value)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.client.post(read).json()["read_at"], first.json()["read_at"])
        self.assertIn("응대 문구 검토", self.client.get("/inbox/", {"tab": "review", "scope": "unread"}).text)
        read_page = self.client.get("/inbox/", {"tab": "review"})
        self.assertContainsHTML(read_page, "검토 대기")
        self.assertEqual(read_page.context["tabs"][1][2:], (1, 1))
        reply = reverse("workspace:inbox-reply", args=[requests["review"]])
        self.assertEqual(self.client.post(reply, {"body": "확인했습니다."}).status_code, 200)
        self.assertEqual(self.client.post(reply, {"body": "확인했습니다."}).status_code, 200)
        self.assertEqual(self.client.post(reply, {"body": "다른 답변"}).status_code, 409)
        self.login(2)
        self.assertFalse(self.client.get(url).json()["items"])
        self.assertContainsHTML(self.client.get(reverse("accounts:account")), "qa2.test")
        self.assertNotIn("다른 회사 요청", self.client.get("/inbox/", {"tab": "review"}).text)
        self.assertEqual(self.client.post(read).status_code, 404)
        self.client.post("/api/auth/login", {"email": "agent2@qa1.test", "password": "SamplePass1!"}, content_type="application/json")
        self.cur.execute("SELECT collab_review_reply_id FROM collab_review_reply WHERE collab_request_id=%s", (requests["review"],))
        reply_id = self.cur.fetchone()[0]
        sent_transfer = self.client.get("/inbox/", {"tab": "sent_transfer", "request": requests["transfer"]})
        self.assertContainsHTML(sent_transfer, "보낸 이관 요청 상세")
        self.assertContainsHTML(sent_transfer, "수락 대기")
        self.assertNotIn('id="request-accept"', sent_transfer.text)
        sent_review = self.client.get("/inbox/", {"tab": "sent_review", "request": requests["review"]})
        self.assertContainsHTML(sent_review, "보낸 검토 요청 상세")
        self.assertContainsHTML(sent_review, "새 답변")
        self.assertContainsHTML(sent_review, "확인했습니다.")
        self.assertNotIn("다른 회사 요청", sent_review.text)
        self.assertContainsHTML(self.client.get("/inbox/", {"tab": "reply", "request": reply_id}), "확인했습니다.")
        reply_alert = next(item for item in self.client.get(url).json()["items"] if item["kind"] == "review")
        self.assertIn("확인했습니다.", reply_alert["body"])
        self.assertEqual(reply_alert["url"], reverse("workspace:request", args=[reply_id]))
        self.assertTrue(reply_alert["unread"])
        self.assertEqual(self.client.post(reverse("workspace:inbox-read", args=["reply", reply_id])).status_code, 200)
        self.assertFalse(next(item for item in self.client.get(url).json()["items"] if item["kind"] == "review")["unread"])
        sent_review = self.client.get("/inbox/", {"tab": "sent_review", "scope": "unread"})
        self.assertIn("확인했습니다.", sent_review.text)
        self.assertEqual(sent_review.context["tabs"][3][2:], (2, 0))
        self.assertContainsHTML(self.client.get("/inbox/", {"tab": "reply", "scope": "unread"}), "확인했습니다.")

    def delete_inbox_fixture(self, sender):
        for table in ("collab_review_reply", "collab_request_attachment"):
            self.cur.execute(sql.SQL("""
                DELETE FROM {} WHERE collab_request_id IN (
                    SELECT collab_request_id FROM collab_request WHERE requester_id=%s
                )
            """).format(sql.Identifier(table)), (sender,))
        self.cur.execute("DELETE FROM collab_request WHERE requester_id=%s", (sender,))
        self.cur.execute("DELETE FROM staff_user WHERE staff_user_id=%s", (sender,))

    def login(self, company=1):
        response = self.client.post("/api/auth/login", data={"email": f"agent1@qa{company}.test", "password": "SamplePass1!"}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.cookies["voc_session"]["httponly"])

    def test_archive_groups_requests_and_followup_below_search(self):
        self.login()
        for tab, labels, excluded in (
            ("sent_transfer", ("받은 이관 요청", "보낸 이관 요청"), "받은 검토 요청"),
            ("sent_review", ("받은 검토 요청", "보낸 검토 요청"), "받은 이관 요청"),
        ):
            with self.subTest(tab=tab):
                response = self.client.get("/inbox/", {"tab": tab, "q": "배송"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn('<h1 id="inbox-title">보관함</h1>', response.text)
                self.assertLess(response.text.index('class="archive-search"'), response.text.index('class="archive-sections archive-tabs"'))
                self.assertIn('name="tab" value="' + tab + '"', response.text)
                self.assertIn('name="q" type="search" value="배송"', response.text)
                for label in labels:
                    self.assertIn(label, response.text)
                self.assertNotIn(excluded, response.text)
        transfer = self.client.get("/inbox/", {"tab": "transfer", "scope": "unread"})
        self.assertNotIn('aria-label="요청 확인 상태"', transfer.text)
        inbox = self.client.get("/inbox/", {"tab": "review", "scope": "unread"}).text
        self.assertNotIn('aria-label="요청 확인 상태"', inbox)
        for label in ("보관함 분류", "요청 방향"):
            navigation = inbox.split(f'aria-label="{label}"', 1)[1].split("</nav>", 1)[0]
            self.assertEqual(navigation.count('aria-current="page"'), 1)
            self.assertNotIn("desk-button", navigation)
        url = reverse("followup:page")
        self.assertEqual(url, "/inbox/follow-up/")
        response = self.client.get(url, {"tab": "scheduled", "q": "배송"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('<h1 id="follow-title">보관함</h1>', response.text)
        self.assertLess(response.text.index('class="archive-search"'), response.text.index('class="archive-sections archive-tabs"'))
        for label in ("추적 티켓", "연락 예정", "연락 완료"):
            self.assertIn(label, response.text)
        self.assertIn(f'href="{url}" aria-current="page">팔로업', response.text)
        self.assertIn('aria-current="page">연락 예정</a>', response.text)
        self.assertEqual(self.client.get("/follow-up/").status_code, 200)

    def test_expired_agent_ticket_has_its_own_filter_and_read_only_detail(self):
        self.login()
        expired, closed = self.tickets[:2]
        for ticket, state in ((expired, "EXPIRED"), (closed, "CLOSED")):
            self.cur.execute("SELECT status, assigned_team_id, assignee_id FROM ticket WHERE ticket_id=%s", (ticket,))
            self.addCleanup(self.cur.execute, """UPDATE ticket SET agent_state=NULL, agent_closed_at=NULL,
                            status=%s, assigned_team_id=%s, assignee_id=%s WHERE ticket_id=%s""",
                            (*self.cur.fetchone(), ticket))
            self.cur.execute("""UPDATE ticket SET agent_state=%s, agent_closed_at=now()-interval '1 minute',
                              status=%s, assigned_team_id=NULL, assignee_id=NULL WHERE ticket_id=%s""",
                             (state, "미처리" if state == "EXPIRED" else "답변완료", ticket))
        for status, target in (("미응답 만료", expired), ("해결", closed)):
            rows = self.client.get("/api/tickets", {"status": status}).json()["items"]
            self.assertEqual({row["ticket_uuid"] for row in rows} & {expired, closed}, {target})
            listing = self.client.get("/tickets/", {"status": status})
            row = listing.text.split(f"/tickets/{target}/", 1)[1].split("</tr>", 1)[0]
            self.assertNotIn("미배정", row)
            self.assertNotIn("미지정", row)
            page = self.client.get(f"/tickets/{target}/")
            self.assertEqual(page.status_code, 200)
            self.assertIn(f'<footer class="detail-closed"><strong>{status}</strong>', page.text)
            self.assertNotIn('id="detail-self-assign"', page.text)
        rows = self.client.get("/api/tickets", {"team": "unassigned", "view": "all"}).json()["items"]
        self.assertFalse({row["ticket_uuid"] for row in rows} & {expired, closed})

    def test_ticket_views_separate_answered_from_automatically_closed(self):
        self.login()
        answered, closed = self.tickets[:2]
        staff = self.employees[0]
        for ticket, age in ((answered, 2), (closed, 80)):
            self.cur.execute("SELECT status, assignee_id, updated_at FROM ticket WHERE ticket_id=%s", (ticket,))
            original = self.cur.fetchone()
            self.addCleanup(self.cur.execute, "UPDATE ticket SET status=%s, assignee_id=%s, updated_at=%s WHERE ticket_id=%s",
                            (*original, ticket))
            self.cur.execute("UPDATE ticket SET status='답변완료', assignee_id=%s WHERE ticket_id=%s", (staff, ticket))
            message = str(uuid4())
            sent_at = timezone.now() - timedelta(hours=age)
            self.cur.execute("""
                INSERT INTO ticket_message(ticket_message_id, ticket_id, staff_user_id, sender_type,
                                           message_type, body, delivery_status, sent_at, created_at)
                VALUES (%s, %s, %s, 'staff', 'reply', '테스트 답변', 'sent', %s, %s)
            """, (message, ticket, staff, sent_at, sent_at))
            self.addCleanup(self.cur.execute, "DELETE FROM ticket_message WHERE ticket_message_id=%s", (message,))

        for view, expected, status in (("answered", answered, "답변완료"), ("closed", closed, "해결")):
            with self.subTest(view=view):
                response = self.client.get("/api/tickets", {"scope": "mine", "view": view, "status": "신규"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual([(str(row["ticket_uuid"]), row["status"]) for row in response.json()["items"]],
                                 [(expected, status)])
        self.assertEqual(self.client.get("/api/tickets", {"scope": "mine", "view": "active"}).json()["total"], 0)
        self.assertEqual(self.client.get("/api/tickets", {"view": "unknown"}).status_code, 422)
        default_list = self.client.get("/tickets/", {"scope": "mine"})
        self.assertEqual(default_list.status_code, 200, default_list.text)
        self.assertEqual(default_list.context["items"], [])
        self.assertNotIn('aria-label="티켓 상태"', default_list.text)
        self.assertRegex(default_list.text, r'검색</button>\s*<button[^>]*id="open-filters"')
        for status in ("신규", "재문의"):
            self.assertIn(f'value="{status}" data-default-filter checked', default_list.text)
        self.assertIn('value="답변완료">답변완료', default_list.text)
        self.assertIn('value="해결">종료', default_list.text)
        for status, expected in (("답변완료", answered), ("해결", closed)):
            listing = self.client.get("/tickets/", {"scope": "mine", "status": status})
            self.assertEqual(listing.status_code, 200, listing.text)
            self.assertEqual([str(row["ticket_id"]) for row in listing.context["items"]], [expected])
        legacy = self.client.get("/tickets/", {"scope": "mine", "view": "answered"})
        self.assertEqual(legacy.url, "/tickets/?scope=mine&status=%EB%8B%B5%EB%B3%80%EC%99%84%EB%A3%8C")
        detail = self.client.get(reverse("tickets:detail", args=[answered]), {"scope": "mine", "status": "답변완료", "page": 2})
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertIn('href="/tickets/?scope=mine&amp;status=%EB%8B%B5%EB%B3%80%EC%99%84%EB%A3%8C&amp;page=2"', detail.text)

    def test_ticket_filters_and_sort_menu_preserve_other_query_fields(self):
        self.login()
        response = self.client.get("/tickets/", {"scope": "mine", "q": "배송", "status": ["신규", "재문의"], "page": 2})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('name="assignee"', response.text)
        self.assertRegex(response.text, r'id="open-filters" aria-label="필터 설정"[^>]*>\s*<svg')
        sort_form = response.text.split('<form class="ticket-sort"', 1)[1].split("</form>", 1)[0]
        self.assertIn('name="scope" value="mine"', sort_form)
        self.assertIn('name="q" value="배송"', sort_form)
        self.assertIn('name="status" value="신규"', sort_form)
        self.assertIn('name="status" value="재문의"', sort_form)
        self.assertNotIn('name="page"', sort_form)
        self.assertIn('value="received-desc" selected', sort_form)
        default = self.client.get("/tickets/")
        self.assertContainsHTML(default, 'aria-sort="descending"')
        self.assertContainsHTML(default, "접수일자 최신순")
        dates = [item["created_at"] for item in default.context["items"]]
        self.assertGreater(len(dates), 1)
        self.assertEqual(dates, sorted(dates, reverse=True))
        oldest = self.client.get("/tickets/", {"sort": "received-asc"})
        self.assertContainsHTML(oldest, 'value="received-asc" selected')
        self.assertEqual([item["created_at"] for item in oldest.context["items"]], list(reversed(dates)))
        chosen = self.client.get("/tickets/", {"sort": "updated-desc"})
        self.assertEqual(chosen.status_code, 200, chosen.text)
        self.assertIn('value="updated-desc" selected', chosen.text)
        legacy = self.client.get("/tickets/", {"assignee": self.employees[0], "sort": "updated-desc"})
        self.assertEqual(legacy.url, "/tickets/?sort=updated-desc")

    def test_category_filter_is_last_and_expands_selected_category_path(self):
        self.login()
        self.cur.execute("SELECT domain_id, category_id FROM ticket WHERE ticket_id=%s", (self.tickets[0],))
        domain, original = self.cur.fetchone()
        selected = str(uuid4())
        for key, title in ((selected, "배송 > 국내 배송 > 배송 지연"), (str(uuid4()), "주문·환불")):
            self.cur.execute("INSERT INTO category (category_id, domain_id, name) VALUES (%s, %s, %s)",
                             (key, domain, title))
            self.addCleanup(self.cur.execute, "DELETE FROM category WHERE category_id=%s", (key,))
        self.cur.execute("UPDATE ticket SET category_id=%s WHERE ticket_id=%s", (selected, self.tickets[0]))
        self.addCleanup(self.cur.execute, "UPDATE ticket SET category_id=%s WHERE ticket_id=%s", (original, self.tickets[0]))
        response = self.client.get("/tickets/", {"category": selected, "view": "all"}, follow=True)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertLess(response.text.index("<legend>접수 기간</legend>"), response.text.index("<legend>카테고리</legend>"))
        self.assertRegex(response.text, r"<details open>\s*<summary>배송</summary>")
        self.assertRegex(response.text, r"<details open>\s*<summary>국내 배송</summary>")
        self.assertIn(f'name="category" value="{selected}" checked>배송 지연', response.text)
        self.assertIn("<summary>상위 분류 없음</summary>", response.text)
        self.assertEqual([str(row["ticket_id"]) for row in response.context["items"]], [self.tickets[0]])
    def test_similar_tickets_scope_ranking_and_reply(self):
        current, future = self.tickets[12:14]
        peers = self.tickets[3:9]
        other_model = self.tickets[11]
        endpoint = f"/api/tickets/{current}/similar"
        self.assertEqual(self.client.get(endpoint).status_code, 401)
        self.login(company=2)
        self.assertEqual(self.client.get(f"/api/tickets/{self.tickets[0]}/similar").status_code, 404)
        self.assertEqual(self.client.get(endpoint).json(), {"status": "preparing", "tickets": []})
        preview = reverse("tickets:similar", args=[current])
        self.assertIn(f'data-similar-url="{preview}"', self.client.get(f"/tickets/{current}/").text)
        rows = [(current,1,0), (future,1,0), (self.tickets[0],1,0), (other_model,1,0)]
        rows.extend((ticket, 2-i, 1) for i,ticket in enumerate(peers))
        self.addCleanup(self.cur.execute, "UPDATE ticket SET embedding=NULL,embedding_model=NULL WHERE ticket_id=ANY(%s::uuid[])",
                        ([row[0] for row in rows],))
        for ticket, x, y in rows:
            self.cur.execute("UPDATE ticket SET embedding=%s::vector,embedding_model=%s WHERE ticket_id=%s",
                             (json.dumps([x,y]+[0]*1022), "kure-v1:old" if ticket==other_model else "kure-v1:current", ticket))
        for body, kind, state in (("전송된 답변", "reply", "sent"), ("내부 메모", "memo", None), ("실패한 답변", "reply", "failed")):
            self.cur.execute("""INSERT INTO ticket_message(ticket_id,staff_user_id,body,sender_type,message_type,delivery_status,created_at)
                                VALUES (%s,%s,%s,'staff',%s,%s,clock_timestamp()) RETURNING ticket_message_id""",
                             (peers[0], self.employees[1], body, kind, state))
            self.addCleanup(self.cur.execute, "DELETE FROM ticket_message WHERE ticket_message_id=%s", self.cur.fetchone())
        result = self.client.get(endpoint).json()
        self.assertEqual(result["status"], "ready")
        self.assertEqual([r["ticket_id"] for r in result["tickets"]], peers[:5])
        from apps.semantic import Unavailable
        with patch("apps.tickets.services.semantic.enabled", return_value=True), \
                patch("apps.tickets.services.query_parts", return_value=["문의"]), \
                patch("apps.tickets.services.semantic.encode", side_effect=Unavailable("offline")):
            self.assertEqual(self.client.get(endpoint).json(), result)
        self.assertEqual(result["tickets"][0]["reply"], "전송된 답변")
        self.assertLess(result["tickets"][4]["score"], 0)
        self.assertEqual(result["tickets"][0]["url"], f"/tickets/{peers[0]}/")
        self.cur.execute("UPDATE ticket SET embedding_model='kure-v1:old' WHERE ticket_id=ANY(%s::uuid[])", (peers[2:],))
        self.assertEqual([r["ticket_id"] for r in self.client.get(endpoint).json()["tickets"]], peers[:2])
        self.cur.execute("DELETE FROM staff_permission WHERE staff_user_id=%s", (self.employees[1],))
        self.addCleanup(self.cur.execute, "INSERT INTO staff_permission SELECT %s,permission_id FROM permission WHERE code IN ('ticket.read','ticket.read.all')",
                        (self.employees[1],))
        self.assertEqual(self.client.get(endpoint).status_code, 403)

    def test_super_admin_must_own_ticket_to_send_a_customer_reply(self):
        self.cur.execute("""
            INSERT INTO staff_user(company_id,email,name,password_hash,role)
            SELECT company_id,'operator@qa1.test','Operator',password_hash,'super_admin'
            FROM staff_user WHERE staff_user_id=%s RETURNING staff_user_id
        """, (self.employees[0],))
        operator = self.cur.fetchone()[0]
        self.addCleanup(self.cur.execute, "DELETE FROM staff_user WHERE staff_user_id=%s", (operator,))

        auth = self.client.post("/api/auth/login", {"email": "operator@qa1.test", "password": "SamplePass1!"},
                                content_type="application/json")
        self.assertEqual(auth.status_code, 200)
        self.assertEqual(self.client.get("/api/tickets").status_code, 200)
        ticket = self.tickets[2]
        self.cur.execute("SELECT assignee_id,assigned_team_id,status,updated_at FROM ticket WHERE ticket_id=%s", (ticket,))
        before = self.cur.fetchone()
        self.addCleanup(self.cur.execute,
                        "UPDATE ticket SET assignee_id=%s,assigned_team_id=%s,status=%s,updated_at=%s WHERE ticket_id=%s",
                        (*before, ticket))
        self.cur.execute("UPDATE ticket SET assignee_id=%s WHERE ticket_id=%s", (self.employees[0], ticket))
        detail_url = reverse("tickets:detail", args=[ticket])
        assign_url = reverse("tickets:self-assign", args=[ticket])
        detail = self.client.get(detail_url)
        self.assertFalse(detail.context["reply_available"])
        self.assertNotIn('name="message_type" value="reply"', detail.text)
        self.assertEqual(self.client.post(assign_url, {"assignment_reason": "담당 확인"}).status_code, 409)
        request_key = str(uuid4())
        self.addCleanup(self.cur.execute, "DELETE FROM ticket_event WHERE ticket_id=%s AND actor_id=%s", (ticket, operator))
        self.addCleanup(self.cur.execute, "DELETE FROM ticket_message WHERE request_key=%s", (request_key,))
        with patch("apps.tickets.delivery.send_reply", return_value="super-admin-outbound") as send:
            reply = {
                "message_type": "reply", "body": "검증용 답변", "request_key": request_key,
            }
            endpoint = f"/api/tickets/{ticket}/messages"
            denied = self.client.post(endpoint, reply, content_type="application/json")
            self.assertEqual(denied.status_code, 403)
            send.assert_not_called()

            self.cur.execute("UPDATE ticket SET assignee_id=NULL WHERE ticket_id=%s", (ticket,))
            self.assertContainsHTML(self.client.get(detail_url), "내게 할당하시겠습니까?")
            self.assertEqual(self.client.post(assign_url, {"assignment_reason": "고객 문의 대응"}).status_code, 302)
            self.assertContainsHTML(self.client.get(detail_url), 'name="message_type" value="reply"')
            response = self.client.post(endpoint, reply, content_type="application/json")
            self.assertEqual(response.status_code, 200, response.text)
            send.assert_called_once()
            denied = self.client.post(f"/api/tickets/{self.tickets[-1]}/messages", {
                "message_type": "reply", "body": "타사 답변", "request_key": str(uuid4()),
            }, content_type="application/json")
            self.assertEqual(denied.status_code, 404)
            send.assert_called_once()

    def test_identity_tenant_permissions_and_logout(self):
        self.assertEqual(self.client.get("/api/tickets").status_code, 401)
        self.login()
        self.assertEqual(self.client.get("/api/auth/me").json()["email"], "agent1@qa1.test")
        self.assertEqual(self.client.get(f"/api/tickets/{self.tickets[-1]}").status_code, 404)
        self.cur.execute("DELETE FROM staff_permission WHERE staff_user_id=%s", (self.employees[0],))
        try:
            for path in ("/api/tickets", "/api/tickets/options", f"/api/tickets/{self.tickets[0]}"):
                self.assertEqual(self.client.get(path).status_code, 403)
        finally:
            self.cur.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM permission WHERE code IN ('ticket.read','ticket.read.all')",
                             (self.employees[0],))
        issued_cookie = self.client.cookies["voc_session"].value
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 204)
        self.client.cookies.clear()
        self.client.cookies["voc_session"] = issued_cookie
        self.assertEqual(self.client.get("/api/tickets").status_code, 401)

    def test_stable_pages_and_total_after_last_page(self):
        self.login(company=2)
        first = self.client.get("/api/tickets", data={"page_size": 10}).json()
        last = self.client.get("/api/tickets", data={"page_size": 10, "page": 99}).json()
        self.assertEqual((first["total"], last["total"], last["page"]), (12, 12, 2))
        self.assertEqual(len(first["items"]), 10)
        self.assertEqual(len(last["items"]), 2)
        seen = [row["ticket_uuid"] for row in first["items"] + last["items"]]
        self.assertEqual(len(set(seen)), 12)
        desc = self.client.get("/api/tickets", data={"sort": "received-desc"}).json()
        self.assertEqual(desc["items"][0]["ticket_uuid"], seen[-1])

    def test_independent_filters_search_and_kst_calendar(self):
        self.login()
        def items(**params):
            response = self.client.get("/api/tickets", data=params)
            self.assertEqual(response.status_code, 200, response.text)
            return [row["ticket_uuid"] for row in response.json()["items"]]

        a, b, discord, *_ = self.tickets
        self.assertEqual(items(), [a, discord, b])
        self.assertEqual(items(team=self.team,assignee="unassigned"), [a])
        self.assertEqual(items(scope="mine",status="보류",sentiment="부정"), [b])
        self.assertEqual(items(start="2024-02-02", end="2024-02-02"), [a, discord])
        self.assertEqual(items(search_by="id",q="#00000002"), [b])
        self.assertEqual(items(search_by="customer",q="_10"), [a, discord, b])
        self.assertEqual(items(search_by="customer",q="%"), [])
        for params in ({"q":"가"*51}, {"days":2}, {"start":"2024-01-01","end":"2024-12-31"},
                       {"start":"2024-01-01"}, {"assignee":"bad"}, {"sort":"x"}):
            self.assertEqual(self.client.get("/api/tickets",data=params).status_code, 422)
        options = self.client.get("/api/tickets/options").json()
        self.assertEqual([item["id"] for item in options["assignees"]], [self.employees[0]])
        self.assertEqual(options["teams"], [{"id":self.team,"name":"배송팀"}])

    def test_customer_timeline_and_bidirectional_candidate_visibility(self):
        a,b,discord,*_ = self.tickets
        self.login()
        def detail(ident):
            response = self.client.get(f"/api/tickets/{ident}")
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()
        data = detail(a)
        self.assertEqual([m["ticket_uuid"] for m in data["messages"]], [a])
        self.assertEqual(data["ticket"]["customer_id"], "customer_10")
        self.assertNotIn("customer_email", data["ticket"])
        self.assertNotIn("staff_user_uuid", data["messages"][0])
        self.assertEqual([row["ticket_uuid"] for row in data["customer_tickets"]], [b])
        self.assertEqual([c["ticket_uuid"] for c in data["duplicate_candidates"]], [discord])
        self.assertEqual([c["ticket_uuid"] for c in detail(discord)["duplicate_candidates"]], [a])
        self.assertEqual(detail(b)["duplicate_candidates"], [])
        with self.assertRaises(psycopg2.Error):
            self.cur.execute("INSERT INTO ticket_duplicate_candidate VALUES (%s,%s)", sorted((a,self.tickets[-1])))
        self.assertEqual([row["ticket_uuid"] for row in detail(a)["duplicate_candidates"]], [discord])
        self.assertEqual(data["ticket"]["sentiment_status"], "pending")
        self.assertIsNone(data["ticket"]["sentiment"])
        self.assertEqual(self.client.get(f"/api/tickets/{self.tickets[-1]}").status_code, 404)
        self.cur.execute("UPDATE voc.silver_message SET message_kind='unknown' WHERE event_id="
                         "(SELECT source_event_id FROM ticket WHERE ticket_id=%s)", (discord,))
        try:
            self.assertEqual(detail(a)["duplicate_candidates"], [])
        finally:
            self.cur.execute("UPDATE voc.silver_message SET message_kind='customer_inquiry' WHERE event_id="
                             "(SELECT source_event_id FROM ticket WHERE ticket_id=%s)", (discord,))


    def test_desk_html_and_csrf(self):
        browser = Client(enforce_csrf_checks=True)
        self.assertEqual(browser.get("/tickets/?scope=mine").status_code, 302)
        self.assertEqual(browser.get("/login/").status_code, 200)
        credentials = {"email": "agent1@qa1.test", "password": "SamplePass1!"}
        self.assertEqual(browser.post("/login/", credentials).status_code, 403)
        credentials["csrfmiddlewaretoken"] = browser.cookies["csrftoken"].value
        credentials["next"] = "/tickets/?scope=mine"
        response = browser.post("/login/", credentials)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/tickets/?scope=mine")
        self.assertEqual(response.cookies["voc_desk_session"]["path"], "/")
        self.assertTrue(response.cookies["voc_desk_session"]["httponly"])
        listing = browser.get(response["Location"])
        self.assertContainsHTML(listing, "배송 요청 2")
        detail_path = f"/tickets/{self.tickets[1]}/"
        self.assertContainsHTML(listing, detail_path + "?scope=mine")
        detail = browser.get(detail_path + "?scope=mine")
        self.assertContainsHTML(detail, "배송 요청 2")
        self.assertContainsHTML(detail, 'class="detail-meta"')
        self.assertEqual(detail.context["conversation"][0]["body"], "배송 요청 2")
        self.grant_conduct()
        detail_url = f"/tickets/{self.tickets[1]}/"
        memo = {"message_type": "memo", "body": "브라우저 메모", "request_key": str(uuid4())}
        self.addCleanup(self.cur.execute, "DELETE FROM ticket_message WHERE request_key=%s", (memo["request_key"],))
        self.assertEqual(browser.post(detail_url + "messages/", memo).status_code, 403)
        memo["csrfmiddlewaretoken"] = browser.cookies["csrftoken"].value
        saved = browser.post(detail_url + "messages/?scope=mine", {
            **memo, "reference_files": [SimpleUploadedFile("상담.pdf", b"%PDF-1.7", "application/pdf")],
        }, follow=True)
        self.assertContainsHTML(saved, "브라우저 메모")
        self.assertEqual(saved.redirect_chain, [(detail_url + "?scope=mine&memos=1", 302)])
        self.assertContainsHTML(saved, 'data-message-type="memo"')
        self.assertContainsHTML(saved, "상담.pdf")
        files = saved.context["conversation"][-1]["attachments"]
        url = reverse("tickets:message-attachment", args=[self.tickets[1], files[0]["attachment_id"]])
        self.assertEqual(browser.get(url).content, b"%PDF-1.7")
        self.assertEqual(Client().get(url).status_code, 302)
        self.assertEqual(browser.get(f"/tickets/{self.tickets[-1]}/").status_code, 404)
        self.assertEqual(browser.post("/logout/").status_code, 403)
        self.assertEqual(browser.post("/logout/", {"csrfmiddlewaretoken":browser.cookies["csrftoken"].value}).status_code, 302)
        self.assertEqual(browser.get("/tickets/").status_code, 302)

    def test_existing_api_session_can_open_html_without_new_login(self):
        self.login()
        token = self.client.cookies["voc_session"].value
        self.client.cookies.clear()
        redirect_response = self.client.get("/tickets/?scope=mine")
        self.assertEqual(redirect_response.status_code, 302)
        self.assertTrue(redirect_response.url.startswith("/api/auth/resume?"))
        # The previous browser cookie was scoped to /api, so it first arrives here.
        self.client.cookies["voc_session"] = token
        resumed = self.client.get(redirect_response.url)
        self.assertEqual(resumed.url, "/tickets/?scope=mine")
        self.assertEqual(resumed.cookies["voc_desk_session"].value, token)
        self.assertEqual(self.client.get(resumed.url).status_code, 200)

    @patch("apps.tickets.summary.request_title")
    def test_summary_is_opt_in_scoped_and_uses_only_the_customer_inquiry(self, generate):
        assigned = self.tickets[1]
        endpoint = reverse("tickets:summary", args=[assigned])
        self.assertEqual(self.client.post(endpoint).status_code, 401)
        self.login()
        self.assertEqual(self.client.post(endpoint).status_code, 403)
        self.grant_conduct()
        self.assertEqual(self.client.post(reverse("tickets:summary", args=[self.tickets[-1]])).status_code, 404)
        self.assertEqual(self.client.get(endpoint).status_code, 405)
        browser = Client(enforce_csrf_checks=True)
        browser.cookies = self.client.cookies.copy()
        page = browser.get(reverse("tickets:detail", args=[assigned]))
        self.assertContainsHTML(page, 'id="ticket-summary-toggle"')
        self.assertNotIn("checked", re.search(r'<input[^>]*id="ticket-summary-toggle"[^>]*>', page.text)[0])
        self.assertEqual(browser.post(endpoint).status_code, 403)
        generate.assert_not_called()

        note = self.client.post(reverse("tickets:add-memo", args=[assigned]), {"body": "내부 전용 메모"})
        self.assertEqual(note.status_code, 201)
        self.addCleanup(self.cur.execute, "DELETE FROM ticket_message WHERE ticket_message_id=%s",
                        (note.json()["ticket_message_uuid"],))
        generate.return_value = "배송 요청"
        summary = browser.post(endpoint, {"body": "브라우저에서 보낸 답변 초안"},
                               HTTP_X_CSRFTOKEN=browser.cookies["csrftoken"].value)
        self.assertEqual(summary.json(), {"mode": "summary", "text": "배송 요청", "partial": False})
        generate.assert_called_once()
        self.assertEqual(generate.call_args.args[0], [{"role": "user", "content": "배송 요청 2"}])
        generate.side_effect = TimeoutError()
        self.assertEqual(browser.post(endpoint, HTTP_X_CSRFTOKEN=browser.cookies["csrftoken"].value).status_code, 503)
        generate.side_effect = None
        generate.return_value = "입력 문장을 그대로 복사했어요."
        self.assertEqual(browser.post(endpoint, HTTP_X_CSRFTOKEN=browser.cookies["csrftoken"].value).status_code, 502)

    @patch("apps.skills.handover.scripts.summarize.run_skill")
    def test_handover_endpoint_reads_only_sent_replies(self, model):
        self.login()
        self.grant_conduct()
        ticket = self.tickets[1]
        self.cur.execute("""INSERT INTO ticket_message(ticket_id,sender_type,message_type,body,created_at)
                            VALUES (%s,'customer','inquiry',%s,now()) RETURNING ticket_message_id""",
                         (ticket, "도착 예정일을 알 수 없어 배송 일정을 확인해 주실 수 있나요?"))
        self.addCleanup(self.cur.execute, "DELETE FROM ticket_message WHERE ticket_message_id=%s", self.cur.fetchone())
        for kind, state in (("memo", None), ("reply", "failed"), ("reply", "sent")):
            self.cur.execute("""
                INSERT INTO ticket_message(ticket_id,staff_user_id,sender_type,message_type,body,delivery_status,created_at)
                VALUES (%s,%s,'staff',%s,%s,%s,now()) RETURNING ticket_message_id
            """, (ticket, self.employees[0], kind, "상담 기록 " + str(state), state))
            self.addCleanup(self.cur.execute, "DELETE FROM ticket_message WHERE ticket_message_id=%s", self.cur.fetchone())
        model.return_value = {"topic": "", "summary": "배송 일정 확인을 문의했다.", "sources": [2]}
        response = self.client.post(reverse("tickets:summary", args=[ticket]), {"view": "handover"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["text"], "배송 일정 확인을 문의했다.")
        evidence = str(model.call_args.args[1])
        self.assertIn("상담 기록 sent", evidence)
        self.assertNotIn("상담 기록 failed", evidence)
        self.assertNotIn("상담 기록 None", evidence)
        trace_url = response.json()["trace_url"]
        trace = self.client.get(trace_url + "&ai_step=messages")
        self.assertEqual(trace.status_code, 200)
        self.assertIn("상담 기록 sent", trace.text)
        self.assertNotIn("상담 기록 failed", trace.text)
        self.assertNotIn("상담 기록 None", trace.text)
        cited = self.client.get(trace_url + "&ai_step=evidence")
        self.assertIn("도착 예정일을 알 수 없어", cited.text)
        self.assertNotIn("상담 기록 sent", cited.text)
        self.assertEqual(self.client.post(reverse("tickets:summary", args=[self.tickets[-1]]),
                                          {"view": "handover"}).status_code, 404)

    @patch("apps.skills.handover.scripts.summarize.run_skill")
    def test_foreign_handover_summary_and_retry_message(self, model):
        self.login()
        self.grant_conduct()
        ticket = self.tickets[1]
        body = "Where is order AB-204?"
        self.cur.execute("""INSERT INTO ticket_message(ticket_id,sender_type,message_type,body,created_at)
                            VALUES (%s,'customer','inquiry',%s,now()) RETURNING ticket_message_id""", (ticket, body))
        message_id, = self.cur.fetchone()
        self.addCleanup(self.cur.execute, "DELETE FROM ticket_message WHERE ticket_message_id=%s", (message_id,))
        endpoint = reverse("tickets:summary", args=[ticket])
        model.side_effect = [
            {"summary": body, "sources": [2]}, {"2": "AB-204 주문은 어디 있나요?"},
            {"summary": "AB-204 주문의 위치를 문의했다.", "sources": [2]},
        ]
        response = self.client.post(endpoint, {"view": "handover"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["text"], "AB-204 주문의 위치를 문의했다.")
        self.assertEqual(response.json()["evidence"], [str(message_id)])

        model.side_effect = None
        model.return_value = {"summary": body, "sources": [2]}
        failure = self.client.post(endpoint, {"view": "handover"})
        self.assertEqual(failure.status_code, 502)
        self.assertEqual(failure.json()["detail"]["code"], "SUMMARY_INVALID")
        self.assertIn("다시 시도", failure.json()["detail"]["message"])
        self.assertNotIn(body, failure.json()["detail"]["message"])

    def delete_test_policy(self, document):
        url = reverse("policy:delete", args=[document])
        latest = self.client.get(url).context["item"]["latest"]
        prompt = self.client.post(url, {"stage": "confirm", "version": latest})
        result = self.client.post(url, {"stage": "delete", "intent": prompt.context["intent"],
                                        "current_password": "SamplePass1!"})
        self.assertEqual(result.status_code, 302, result.text)

    def test_customer_preview_uses_session_company_and_never_exposes_unapproved_evidence(self):
        from apps.chat import customer_policy
        from apps.semantic import Unavailable

        self.login()
        url = reverse("policy:customer_preview")
        self.assertEqual(self.client.get(url).status_code, 403)
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s RETURNING company_id",
                         (self.employees[0],))
        company, = self.cur.fetchone()
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        self.assertEqual(self.client.get(url).status_code, 200)
        payload = {"question": "교환", "company_id": str(uuid4()), "document_kind": "internal",
                   "versions": [str(uuid4())], "role": "staff"}
        self.assertContainsHTML(self.client.get(url), "게시된 공통 문서 중 현재 시행 중인 버전만 검색합니다.")
        evidence = [{"title": "고객 안내", "heading_path": "교환", "body_text": "수령 후 교환 신청",
                     "original_name": "private.docx"}]
        with (patch.object(customer_policy, "search", return_value=evidence) as search,
              patch.object(customer_policy, "still_allowed", return_value=True) as check):
            page = self.client.post(url, payload)
            self.assertContainsHTML(page, "수령 후 교환 신청")
            self.assertIn("no-store", page["Cache-Control"])
            self.assertNotIn("private.docx", page.text)
            self.assertEqual(str(search.call_args.args[0]), str(company))
            self.assertEqual(search.call_args.args[1:], ("교환",))
            check.assert_called_once_with(search.call_args.args[0], evidence)
            check.return_value = False
            changed = self.client.post(url, payload)
            self.assertContainsHTML(changed, "공개 상태가 변경")
            self.assertNotIn("수령 후 교환 신청", changed.text)
            search.side_effect = Unavailable("test")
            self.assertEqual(self.client.post(url, payload).status_code, 503)

    def test_policy_progress_precedes_work_and_requires_counselor_access(self):
        self.login()
        endpoint = reverse("policy:answer_question")
        def post(question):
            return self.client.post(endpoint, {"question": question}, HTTP_ACCEPT="application/x-ndjson")

        self.assertEqual(post("교환 기한은 언제인가요?").status_code, 403)
        self.grant_conduct()
        with patch("apps.rag.counselor.service.plan_question", side_effect=[
                {"등록 규정": "catalog"}, {"환불 신청 기한": "policy", "카드 명세 반영 기한": "policy"}]):
            catalog = post("회사 사내규정 목록 알려줘")
            self.assertEqual(json.loads(list(catalog.streaming_content)[-1])["result"]["method"], "catalog")
            compound = self.client.post(endpoint, {"question": "환불 신청 기한과 카드 명세 반영 시점은?"}).json()
            self.assertEqual([part["question"] for part in compound["parts"]], ["환불 신청 기한", "카드 명세 반영 기한"])
        self.enterContext(patch("apps.rag.counselor.service.plan_question", side_effect=lambda q: {q: "policy"}))
        with patch("apps.rag.counselor.service.safe_answer", return_value={"answer": "확인했습니다.", "quotes": []}) as answer:
            response = post("교환 기한은 언제인가요?")
            self.addCleanup(response.close)
            self.assertEqual(response["Content-Type"], "application/x-ndjson")
            stream = iter(response.streaming_content)
            self.assertEqual(json.loads(next(stream)), {"stage": "plan"})
            self.assertEqual(json.loads(next(stream)), {"stage": "search"})
            self.assertEqual(json.loads(next(stream)), {"stage": "compose"})
            answer.assert_not_called()
            self.assertEqual(json.loads(next(stream)), {"stage": "verify"})
            answer.assert_called_once()
            self.assertEqual(json.loads(next(stream))["result"]["answer"], "확인했습니다.")
            self.assertEqual(list(stream), [])

    @patch("apps.skills.policy.scripts.answer.run_skill")
    def test_policy_upload_publish_scope_and_revisions(self, model):
        self.login()
        upload = reverse("policy:documents")
        search = reverse("policy:search")
        def send(content, start):
            return self.client.post(upload, {"title": "이용권 정책", "category": "환불", "effective_from": start,
                                             "document": SimpleUploadedFile("규정.docx", content)})
        def automatic():
            q = "환불 신청은 언제까지 가능해요?"
            with (patch("apps.rag.counselor.service.plan_question", return_value={q: "policy"}),
                  patch("apps.skills.policy.agent.run_skill", select_policy_row({q: ("", ["7일"])}))):
                return self.client.post(reverse("policy:answer_question"), {"question": "환불 신청은 언제까지 가능해요?"}).json()
        def catalog():
            with (
                patch("apps.rag.counselor.service.plan_question", side_effect=lambda q: {q: "catalog"}),
                patch("apps.rag.counselor.service.semantic.enabled", side_effect=AssertionError),
                patch("apps.rag.counselor.service.safe_answer", side_effect=AssertionError),
            ):
                return self.client.post(reverse("policy:answer_question"), {"question": "우리 회사 사내규정 뭐가있어?"})
        self.assertEqual(catalog().status_code, 403)
        answer_api = reverse("policy:counselor_answer")
        retrieval_api = reverse("policy:counselor_retrieve")
        for path in (answer_api, retrieval_api):
            self.assertEqual(self.client.post(path, {"question": "환불"}).status_code, 403)
        self.assertEqual(self.client.get(search, {"question": "환불"}).status_code, 403)
        self.assertEqual(send(b"bad", "2024-01-01").status_code, 403)
        self.grant_conduct()
        self.assertContainsHTML(self.client.get(reverse("tickets:list")), "data-policy-widget")
        self.assertEqual(send(policy_file(), "2024-01-01").status_code, 403)
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        content = policy_file()
        self.assertEqual(self.client.post(reverse("policy:categories"), {"action": "add", "name": "환불"}).status_code, 302)
        draft = send(content, "2024-01-01")
        self.assertEqual(draft.status_code, 302, draft.text)
        self.assertEqual(send(content, "2024-01-01").url, draft.url)
        self.assertContainsHTML(self.client.get(draft.url), "담당 부서 개별 심사")
        self.assertNotIn("이용권 정책", catalog().json()["answer"])
        self.assertEqual(self.client.get(search, {"question": "환불"}).json()["items"], [])
        self.cur.execute("SELECT section_id FROM knowledge.section WHERE version_id=%s ORDER BY section_order LIMIT 1",
                         (draft.url.rstrip("/").split("/")[-1],))
        draft_section = self.cur.fetchone()[0]
        self.assertEqual(self.client.post(reverse("policy:ask", args=[draft_section]), {"question": "환불"}).status_code, 404)
        self.assertEqual(automatic()["quotes"], [])
        self.client.post(draft.url + "publish/")
        first = self.client.get(search, {"question": "사용한 이용권도 환불돼?"}).json()["items"][0]
        endpoint = reverse("policy:ask", args=[first["section_id"]])
        model.return_value = {"evidence": [3]}
        result = self.client.post(endpoint, {"question": "사용한 이용권의 환불은?"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(result.json()["display_answer"].startswith(
            "안녕하세요, 시험 상담사님.\n"))
        self.assertIn("담당 부서 개별 심사", result.json()["quotes"][0]["text"])
        self.assertEqual(result.json()["quotes"][0]["location"], "표 1 · 2행")
        self.assertEqual(send(b"broken", "2025-01-01").status_code, 422)
        future = send(policy_file("새 규정"), "2099-01-01")
        self.client.post(future.url + "publish/")
        self.assertEqual(self.client.get(search, {"question": "환불"}).json()["items"][0]["version_no"], 1)
        self.assertEqual({q["version_no"] for q in automatic()["quotes"]}, {1})
        current = send(policy_file("당일 개정 규정"), "2024-01-01")
        self.client.post(current.url + "publish/")
        self.assertEqual(self.client.post(endpoint, {"question": "환불"}).status_code, 404)
        active = self.client.get(search, {"question": "환불"}).json()["items"][0]
        self.assertEqual(active["version_no"], 3)
        with patch("apps.rag.counselor.service.semantic.enabled", return_value=False):
            result = self.client.post(retrieval_api, {"question": "환불", "top_k": 1},
                                      content_type="application/json")
            self.assertEqual([x["version_no"] for x in result.json()["items"]], [3])
            self.assertIn("no-store", result["Cache-Control"])
            with patch("apps.rag.counselor.service.plan_question", return_value={"목록": "catalog"}):
                answer = self.client.post(answer_api, {"question": "목록", "mode": "detailed"},
                                          content_type="application/json")
                self.assertIn("이용권 정책", answer.json()["answer"])
        inventory = catalog()
        self.assertIn("no-store", inventory["Cache-Control"])
        self.assertEqual(inventory.json()["method"], "catalog")
        self.assertEqual(inventory.json()["answer"].count("이용권 정책"), 1)
        self.assertEqual(automatic()["quotes"], [])
        self.login(company=2)
        self.cur.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM permission WHERE code='chat.handle'",
                         (self.employees[1],))
        self.addCleanup(self.cur.execute, "DELETE FROM staff_permission USING permission WHERE "
                        "staff_permission.permission_id=permission.permission_id AND code='chat.handle' AND staff_user_id=%s",
                        (self.employees[1],))
        self.assertEqual(self.client.get(search, {"question": "환불"}).json()["items"], [])
        self.assertEqual(automatic()["items"], [])
        self.assertNotIn("이용권 정책", catalog().json()["answer"])
        self.assertEqual(self.client.post(reverse("policy:ask", args=[active["section_id"]]),
                                          {"question": "환불"}).status_code, 404)
        model.assert_called_once()

    @patch("apps.skills.policy.scripts.answer.run_skill", return_value={"evidence": [2]})
    def test_policy_mixed_format_revision_and_citations(self, model):
        self.login()
        self.grant_conduct()
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        self.client.post(reverse("policy:categories"), {"action": "add", "name": "형식 검증"})
        self.addCleanup(self.client.post, reverse("policy:categories"), {"action": "delete", "name": "형식 검증"})
        url = reverse("policy:documents")
        fields = {"title": "형식 검증용", "category": "형식 검증", "effective_from": "2024-01-01"}
        bad = self.client.post(url, {**fields, "document": SimpleUploadedFile("미지원.hwp", b"sample")})
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(bad.context["form"].errors["document"], ["지원하지 않는 파일 형식입니다."])
        formats = [("hwpx", hwpx_file, "구역 1 · 문단 2"), ("xlsm", xlsm_file, "'상담 규정'!A2"),
                   ("xlsx", excel_file, "'상담 규정'!A2"), ("pptx", pptx_file, "슬라이드 1 · 도형 3 · 문단 1")]
        for version, (fmt, make_file, locator) in enumerate(formats, 1):
            content = make_file()
            def submit(data):
                return self.client.post(url, {**fields, "document": SimpleUploadedFile("상담." + fmt, data)})
            self.assertEqual(submit(b"wrong format").status_code, 422)
            draft = submit(content)
            self.assertEqual(draft.status_code, 302, draft.text)
            self.assertEqual(submit(content).url, draft.url)
            self.cur.execute("SELECT document_id, source_format, original_file, version_no "
                             "FROM knowledge.document_version WHERE version_id=%s", (draft.url.split("/")[-2],))
            document, source_format, original, number = self.cur.fetchone()
            if version == 1:
                self.addCleanup(self.delete_test_policy, document)
            self.assertEqual((source_format, bytes(original), number), (fmt, content, version))
            listing = self.client.get(reverse("policy:documents"))
            self.assertContainsHTML(listing, f'최신 v{version}')
            self.assertContainsHTML(listing, f'<span class="policy-extension">.{fmt}</span>')
            if version == 4:
                prior = self.client.get(reverse("policy:documents"), {"q": "상담.xlsm"})
                self.assertContainsHTML(prior, "검색 일치 v2")
                self.assertContainsHTML(prior, '<span class="policy-extension">.xlsm</span>')
                self.assertNotIn('<span class="policy-extension">.pptx</span>', prior.text)
            self.assertEqual(self.client.post(draft.url + "publish/").status_code, 302)
            found = self.client.get(reverse("policy:search"), {"question": "형식 검증용"}).json()["items"]
            item = next(x for x in found if x["title"] == "형식 검증용")
            self.assertEqual(item["version_no"], version)
            result = self.client.post(reverse("policy:ask", args=[item["section_id"]]), {"question": "환불"}).json()
            self.assertEqual(result["quotes"][0]["location"], locator)
            url, fields = reverse("policy:revise", args=[document]), {"effective_from": "2024-01-01", "expected": version + 1}
        self.assertEqual(model.call_count, len(formats))

    def test_policy_answers_for_new_tables_and_exceptions(self):
        from tests.policy_transfer_samples import CASES, sample_documents

        self.login()
        self.grant_conduct()
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        categories = reverse("policy:categories")
        category = "문화 시설"
        self.client.post(categories, {"action": "add", "name": category})
        self.addCleanup(self.client.post, categories, {"action": "delete", "name": category})
        for filename, data in sample_documents():
            draft = self.client.post(reverse("policy:documents"), {
                "title": filename.rsplit(".", 1)[0], "category": category, "effective_from": "2024-01-01",
                "document": SimpleUploadedFile(filename, data)})
            self.assertEqual(draft.status_code, 302, draft.text)
            doc_id = self.client.get(draft.url).context["item"]["document_id"]
            self.addCleanup(self.delete_test_policy, doc_id)
            self.assertEqual(self.client.post(draft.url + "publish/").status_code, 302)
        endpoint = reverse("policy:answer_question")
        for pair in CASES:
            question = " ".join(q for q, _, _ in pair)
            with self.subTest(question=question):
                plan = {q: "policy" for q, _, _ in pair}
                expected = {q: (heading, facts) for q, heading, facts in pair}
                with (patch("apps.rag.counselor.service.plan_question", return_value=plan),
                      patch("apps.skills.policy.agent.run_skill", select_policy_row(expected))):
                    response = self.client.post(endpoint, {"question": question})
                self.assertEqual(response.status_code, 200)
                parts = response.json()["parts"]
                self.assertEqual(len(parts), len(pair))
                for part, (_, heading, facts) in zip(parts, pair):
                    self.assertEqual({q["heading_path"] for q in part["quotes"]}, {heading})
                    self.assertTrue(all(q["location"] for q in part["quotes"]))
                    for fact in facts:
                        self.assertIn(fact, part["answer"])

    def test_compound_policy_search_reads_independent_current_documents_after_revision(self):
        from apps.semantic import client as semantic

        self.login()
        self.grant_conduct()
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        categories = reverse("policy:categories")
        category = "자료실 운영"
        self.client.post(categories, {"action": "add", "name": category})
        self.addCleanup(self.client.post, categories, {"action": "delete", "name": category})

        def publish(title, heading, rule, revision=None):
            doc = Document()
            doc.add_heading(heading, level=1)
            doc.add_paragraph(rule)
            file = BytesIO()
            doc.save(file)
            url = reverse("policy:revise", args=[revision]) if revision else reverse("policy:documents")
            draft = self.client.post(url, {"title": title, "category": category, "effective_from": "2024-01-01",
                                          "expected": 2, "document": SimpleUploadedFile("규정.docx", file.getvalue())})
            self.assertEqual(draft.status_code, 302, draft.text)
            doc_id = self.client.get(draft.url).context["item"]["document_id"]
            self.assertEqual(self.client.post(draft.url + "publish/").status_code, 302)
            if not revision:
                self.addCleanup(self.delete_test_policy, doc_id)
            return doc_id

        archive = publish("기록실 이용 내규", "열람증 발급", "기록실 열람증은 방문 신청서를 접수한 뒤 4근무일 이내 발급한다.")
        publish("악기 대여 지침", "현악기 반납", "현악기 대여자는 반납할 때 활과 보관함을 동관 안내실에 제출한다.")
        questions = ["회사 사내 규정 리스트 알려줘?", "기록실 열람증 방문 신청서 접수 후 발급 기한은?",
                     "현악기 반납할 때 활과 보관함을 어디에 제출하나요?"]
        endpoint = reverse("policy:answer_question")

        def verify(days, version):
            plan = dict(zip(questions, ("catalog", "policy", "policy"), strict=True))
            expected = {questions[1]: ("", [days]), questions[2]: ("", ["동관 안내실"])}
            with (patch("apps.rag.counselor.service.plan_question", return_value=plan),
                  patch("apps.skills.policy.agent.run_skill", select_policy_row(expected)),
                  patch.object(semantic, "enabled", return_value=True),
                  patch.object(semantic, "search", side_effect=[semantic.Unavailable(), []]) as search):
                data = self.client.post(endpoint, {"question": " ".join(questions)}).json()
            self.assertEqual([call.args[0] for call in search.call_args_list], questions[1:])
            self.assertEqual(data["coverage"], {"confirmed": 3, "total": 3})
            inventory, receipt, instrument = data["parts"]
            for title in ("기록실 이용 내규", "악기 대여 지침"):
                self.assertIn(title, inventory["answer"])
            self.assertEqual(inventory["candidate_method"], "catalog")
            self.assertIn(days, receipt["answer"])
            self.assertEqual([(q["title"], q["version_no"]) for q in receipt["quotes"]], [("기록실 이용 내규", version)])
            self.assertIn("동관 안내실", instrument["answer"])
            self.assertEqual([q["title"] for q in instrument["quotes"]], ["악기 대여 지침"])
            self.assertTrue(all(q["location"] for q in data["quotes"]))

        verify("4근무일", 1)
        publish("기록실 이용 내규", "방문 신청 처리", "방문 신청서가 접수된 기록실 열람증은 최대 9근무일 안에 발급한다.", archive)
        verify("9근무일", 2)
        missing = "열람증 분실에 따른 배상 규정은?"
        plan = dict.fromkeys([questions[1], missing], "policy")
        expected = {questions[1]: ("방문 신청 처리", ["9근무일"]), missing: ("", ["원문에 없는 손해배상 근거"])}
        with (patch("apps.rag.counselor.service.plan_question", return_value=plan),
              patch("apps.skills.policy.agent.run_skill", select_policy_row(expected))):
            stream = self.client.post(endpoint, {"question": " ".join(plan)}, HTTP_ACCEPT="application/x-ndjson")
            result = json.loads(list(stream.streaming_content)[-1])["result"]
        self.assertEqual(result["coverage"], {"confirmed": 1, "total": 2})
        known, unknown = result["parts"]
        self.assertEqual((known["status"], known["quotes"][0]["version_no"]), ("confirmed", 2))
        self.assertEqual(known["quotes"], result["quotes"])
        self.assertEqual((unknown["status"], unknown["quotes"]), ("unconfirmed", []))
        with (patch("apps.rag.counselor.service.plan_question", return_value=dict.fromkeys([*questions, "추가 질문"], "policy")),
              patch.object(semantic, "search", side_effect=AssertionError)):
            too_many = self.client.post(endpoint, {"question": " ".join(questions) + " 장비 대여 신청은?"}).json()
        self.assertEqual(too_many["method"], "clarify")

    @patch("apps.skills.policy.scripts.answer.run_skill", return_value={"evidence": [3]})
    def test_pdf_draft_publish_and_scanned_amount_citation(self, model):
        self.login()
        self.grant_conduct()
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        self.client.post(reverse("policy:categories"), {"action": "add", "name": "PDF 검증"})
        self.addCleanup(self.client.post, reverse("policy:categories"), {"action": "delete", "name": "PDF 검증"})
        url = reverse("policy:documents")
        fields = {"title": "상담용 PDF", "category": "PDF 검증", "effective_from": "2024-01-01"}
        response = self.client.get(url)
        self.assertContainsHTML(response, ".pptx, .pdf")
        bad = self.client.post(url, {**fields, "document": SimpleUploadedFile("가짜.pdf", b"not a PDF")})
        self.assertEqual(bad.status_code, 422)
        bad = self.client.post(url, {**fields, "document": SimpleUploadedFile("손상.pdf", b"%PDF-1.7 invalid")})
        self.assertEqual(bad.status_code, 302)
        self.assertTrue(pdf_imports.run_one())
        self.assertContainsHTML(self.client.get(bad.url), "등록 실패")
        self.cur.execute("SELECT state,content FROM knowledge.pdf_import_job WHERE job_id=%s", (bad.url.split("/")[-2],))
        self.assertEqual(self.cur.fetchone(), ("failed", None))
        self.cur.execute("SELECT count(*) FROM knowledge.document WHERE title=%s", (fields["title"],))
        self.assertEqual(self.cur.fetchone()[0], 0)
        content = PDF_SAMPLE.read_bytes()
        pending = self.client.post(url, {**fields, "document": SimpleUploadedFile("규정.PDF", content)})
        self.assertEqual(pending.status_code, 302, pending.text)
        self.assertContainsHTML(self.client.get(pending.url), "처리 대기 중")
        self.assertContainsHTML(self.client.get(url), pending.url)
        self.assertTrue(pdf_imports.run_one())
        self.assertFalse(pdf_imports.run_one())
        status = self.client.get(pending.url, HTTP_ACCEPT="application/json").json()
        self.assertEqual((status["state"], status["percent"]), ("completed", 100))
        self.assertGreater(status["total_pages"], 1)
        self.assertEqual(status["processed_pages"], status["total_pages"])
        draft = self.client.get(pending.url)
        self.assertEqual(draft.status_code, 302, draft.text)
        self.cur.execute("SELECT document_id,source_format,original_file FROM knowledge.document_version WHERE version_id=%s",
                         (draft.url.split("/")[-2],))
        document, fmt, original = self.cur.fetchone()
        self.addCleanup(self.delete_test_policy, document)
        self.assertEqual((fmt, bytes(original)), ("pdf", content))
        self.assertIn("금액·기한", self.client.get(draft.url).text)
        search = reverse("policy:search")
        self.assertEqual(self.client.get(search, {"question": "25,000원"}).json()["items"], [])
        self.assertEqual(self.client.post(draft.url + "publish/").status_code, 302)
        found = self.client.get(search, {"question": "25,000원"}).json()["items"]
        section = next(item for item in found if item["title"] == fields["title"])
        result = self.client.post(reverse("policy:ask", args=[section["section_id"]]), {"question": "일반 결제 취소"}).json()
        self.assertIn("25,000원", result["quotes"][0]["text"])
        self.assertTrue(result["quotes"][0]["location"].startswith("2쪽 · 3행 (OCR"))
        model.assert_called_once()

    def test_pdf_import_progress_ownership_revisions_and_recovery(self):
        self.login()
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id IN %s", (tuple(self.employees),))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id IN %s", (tuple(self.employees),))
        category = "비동기 PDF"
        self.client.post(reverse("policy:categories"), {"action": "add", "name": category})
        self.addCleanup(self.client.post, reverse("policy:categories"), {"action": "delete", "name": category})

        def submit(url, **fields):
            response = self.client.post(url, {
                "document": SimpleUploadedFile("검증.pdf", b"%PDF-1.7"), "effective_from": "2024-01-01", **fields,
            })
            self.assertEqual(response.status_code, 302, response.text)
            return response.url

        url = submit(reverse("policy:documents"), title="신규", category=category)
        job_id = url.split("/")[-2]
        owner = self.client
        self.client = Client()
        self.login(2)
        self.assertEqual(self.client.get(url, HTTP_ACCEPT="application/json").status_code, 404)
        self.client = owner
        with self.cn.cursor() as cursor:
            abandoned = pdf_imports._claim(cursor)
            self.assertIsNone(pdf_imports._claim(cursor))
        self.cur.execute("UPDATE knowledge.pdf_import_job SET updated_at=now()-interval '2 minutes' WHERE job_id=%s", (job_id,))
        sections = [{"heading": "조항", "body": "내용\u2028계속", "locator": "1쪽", "positions": ["1쪽"]}]

        def parse(content, progress):
            progress(1, 4)
            response = self.client.get(url, HTTP_ACCEPT="application/json")
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(response.json()["percent"], 25)
            self.assertContainsHTML(self.client.get(url), "1 / 4쪽")
            renamed = self.client.post(reverse("policy:categories"), {
                "action": "rename", "previous": category, "name": "PDF 새 분류",
            })
            self.assertEqual(renamed.status_code, 302)
            progress(4, 4)
            self.assertEqual(self.client.get(url, HTTP_ACCEPT="application/json").json()["percent"], 99)
            return sections

        with patch.object(pdf_imports, "parse_pdf", side_effect=parse):
            self.assertTrue(pdf_imports.run_one())
        category = "PDF 새 분류"
        self.cur.execute("SELECT document_id FROM knowledge.document WHERE category=%s", (category,))
        document = self.cur.fetchone()[0]
        self.addCleanup(self.delete_test_policy, document)
        with self.assertRaises(pdf_imports.LostLease):
            pdf_imports._finish(abandoned, b"other", sections)
        self.cur.execute("SELECT attempt,state,content FROM knowledge.pdf_import_job WHERE job_id=%s", (job_id,))
        self.assertEqual(self.cur.fetchone(), (2, "completed", None))
        revise = reverse("policy:revise", args=[document])
        with patch.object(pdf_imports, "parse_pdf", return_value=sections):
            pending = submit(reverse("policy:documents"), title="대기", category=category)
            self.client.post(reverse("policy:categories"), {"action": "delete", "name": category})
            self.assertTrue(pdf_imports.run_one())
            self.assertContainsHTML(self.client.get(pending), "사용할 수 없는 카테고리입니다.")
            revision = submit(revise, expected=2)
            self.assertTrue(pdf_imports.run_one())
            self.assertIn("?back=", self.client.get(revision).url)
            item = self.client.get(revision, follow=True).context["item"]
            self.assertEqual(item["category"], "미분류")
            self.assertEqual(item["sections"][0]["lines"], [("1쪽", "내용\u2028계속")])
            conflict = submit(revise, expected=4)
            self.assertTrue(pdf_imports.run_one())
            self.assertContainsHTML(self.client.get(conflict), "다른 개정판")
            denied = submit(revise, expected=3)
            self.cur.execute("UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
            self.assertTrue(pdf_imports.run_one())
            self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
            self.assertContainsHTML(self.client.get(denied), "등록 권한")
        self.cur.execute("SELECT count(*) FROM knowledge.document_version WHERE document_id=%s", (document,))
        self.assertEqual(self.cur.fetchone()[0], 2)

    def test_pdf_import_lease_exhaustion_and_cleanup(self):
        self.cur.execute("SELECT company_id FROM staff_user WHERE staff_user_id=%s", (self.employees[0],))
        actor = {"company_id": self.cur.fetchone()[0], "staff_user_id": self.employees[0]}
        fields = {"title": "작업 복구", "category": "테스트", "effective_from": "2024-01-01"}
        identifier = pdf_imports.enqueue(self.cur, actor, None, fields, "중단.pdf", b"%PDF-1.7")
        self.assertFalse(pdf_imports.jobs(self.cur, {**actor, "staff_user_id": uuid4()}, identifier))
        self.cur.execute("""
            UPDATE knowledge.pdf_import_job SET state='processing', attempt=2, updated_at=now()-interval '2 minutes'
            WHERE job_id=%s
        """, (identifier,))
        pdf_imports._cleanup(self.cur)
        self.cur.execute("SELECT state,content FROM knowledge.pdf_import_job WHERE job_id=%s", (identifier,))
        self.assertEqual(self.cur.fetchone(), ("failed", None))
        self.cur.execute("UPDATE knowledge.pdf_import_job SET updated_at=now()-interval '25 hours' WHERE job_id=%s",
                         (identifier,))
        pdf_imports._cleanup(self.cur)
        self.assertFalse(pdf_imports.jobs(self.cur, actor, identifier))

    def test_policy_document_kind_upgrade_preserves_existing_documents_and_queued_pdfs(self):
        from apps.chat import repository

        schema = (SRC / "collector" / "knowledge_schema.sql").read_text()
        with closing(psycopg2.connect(self.dsn)) as db, db.cursor() as cursor:
            # Recreate the old key with a non-default name. Everything rolls back on close.
            cursor.execute("""
                ALTER TABLE knowledge.pdf_import_job DROP COLUMN document_kind;
                ALTER TABLE knowledge.document DROP COLUMN document_kind,
                    ADD CONSTRAINT old_topic_title UNIQUE (company_id, category, title);
            """)
            cursor.execute("SELECT company_id FROM staff_user WHERE staff_user_id=%s", (self.employees[0],))
            company = cursor.fetchone()[0]
            cursor.execute("""
                INSERT INTO knowledge.document(company_id,category,title)
                VALUES (%s,'약관','반품') RETURNING document_id
            """, (company,))
            original = cursor.fetchone()[0]
            cursor.execute("""
                INSERT INTO knowledge.pdf_import_job
                    (company_id,staff_user_id,title,category,effective_from,original_name,content)
                VALUES (%s,%s,'반품','약관',CURRENT_DATE,'반품.pdf',%s) RETURNING job_id
            """, (company, self.employees[0], b"legacy"))
            job = cursor.fetchone()[0]
            cursor.execute(schema)
            self.assertEqual(repository.upload_target(cursor, company, "반품", "약관"), original)
            self.assertIsNone(repository.upload_target(cursor, company, "반품", "약관", document_kind="customer"))
            self.assertTrue(repository.add_category(cursor, company, "약관", document_kind="customer"))
            customer = repository.upload_target(cursor, company, "반품", "약관", document_kind="customer")
            self.assertNotEqual(customer, original)
            cursor.execute(schema)
            self.assertEqual(repository.upload_target(cursor, company, "반품", "약관", document_kind="customer"),
                             customer)
            cursor.execute("SELECT document_kind,content FROM knowledge.pdf_import_job WHERE job_id=%s", (job,))
            kind, content = cursor.fetchone()
            self.assertEqual((kind, bytes(content)), ("internal", b"legacy"))
            actor = {"company_id": company, "staff_user_id": self.employees[0]}
            self.assertIsNone(repository.save_draft(cursor, actor, customer, "2026-01-01", "내부.docx", b"", []))
            self.assertIn(job, [item["job_id"] for item in pdf_imports.jobs(cursor, actor)])
            self.assertNotIn(job, [item["job_id"] for item in pdf_imports.jobs(cursor, actor, document_kind="customer")])
            # Moving two same-title documents to a shared topic retains distinct revision chains.
            self.assertTrue(repository.add_category(cursor, company, "반품 정책"))
            self.assertTrue(repository.add_category(cursor, company, "반품 정책", document_kind="customer"))
            for document, purpose in ((customer, "customer"), (original, "internal")):
                self.assertTrue(repository.change_document_category(cursor, company, document, "약관", "반품 정책"))
                self.assertEqual(repository.upload_target(cursor, company, "반품", "반품 정책", document_kind=purpose),
                                 document)
            with self.assertRaises(psycopg2.errors.CheckViolation):
                cursor.execute("UPDATE knowledge.document SET document_kind='unknown' WHERE document_id=%s", (original,))

    def test_policy_format_check_upgrades_an_existing_database(self):
        schema = (SRC / "collector" / "knowledge_schema.sql").read_text()
        with closing(psycopg2.connect(self.dsn)) as db, db.cursor() as cursor:
            # Recreate the CHECK installed by the DOCX/HWPX/XLSM release in this transaction.
            cursor.execute("""
                ALTER TABLE knowledge.document_version
                    DROP CONSTRAINT document_version_format_pdf_check,
                    ADD CONSTRAINT document_version_source_format_check CHECK (source_format IN ('docx','hwpx','xlsm'))
            """)
            cursor.execute("INSERT INTO knowledge.document(company_id,title,category) "
                           "SELECT company_id,'이전 규정','이행 검증' FROM staff_user WHERE staff_user_id=%s "
                           "RETURNING company_id,document_id", (self.employees[0],))
            company, document = cursor.fetchone()
            insert = """INSERT INTO knowledge.document_version
                        (company_id,document_id,version_no,effective_from,original_name,original_file,file_sha256,uploaded_by,source_format)
                        VALUES (%s,%s,%s,CURRENT_DATE,%s,%s,repeat('0',64),%s,%s)"""
            def add(number, fmt):
                cursor.execute(insert, (company, document, number, "규정." + fmt, b"previous original", self.employees[0], fmt))
            add(1, "hwpx")
            cursor.execute(schema)
            cursor.execute(schema)
            add(2, "xlsx")
            add(3, "pptx")
            # Also upgrade the five-format CHECK shipped with XLSX/PPTX.
            cursor.execute("""
                ALTER TABLE knowledge.document_version DROP CONSTRAINT document_version_format_pdf_check,
                    ADD CONSTRAINT document_version_supported_format CHECK (source_format IN ('docx','hwpx','xlsm','xlsx','pptx'))
            """)
            cursor.execute(schema)
            add(4, "pdf")
            cursor.execute("""
                ALTER TABLE knowledge.document_version DROP CONSTRAINT document_version_format_pdf_check,
                    ADD CONSTRAINT document_version_format_pdf_check
                    CHECK (source_format IN ('docx','hwpx','xlsm','xlsx','pptx','pdf'))
            """)
            cursor.execute(schema)
            for number, fmt in enumerate(("png", "jpg", "jpeg", "webp"), 5):
                add(number, fmt)
            constraint = ("SELECT oid FROM pg_constraint WHERE conrelid='knowledge.document_version'::regclass "
                          "AND conname='document_version_format_pdf_check'")
            cursor.execute(constraint)
            oid = cursor.fetchone()
            cursor.execute(schema)
            cursor.execute(constraint)
            self.assertEqual(cursor.fetchone(), oid)
            cursor.execute("SELECT source_format,original_file FROM knowledge.document_version "
                           "WHERE document_id=%s ORDER BY version_no", (document,))
            rows = cursor.fetchall()
            self.assertEqual([r[0] for r in rows], ["hwpx", "xlsx", "pptx", "pdf", "png", "jpg", "jpeg", "webp"])
            self.assertEqual(bytes(rows[0][1]), b"previous original")
            with self.assertRaises(psycopg2.errors.CheckViolation):
                add(9, "hwp")

    def test_policy_category_upgrade_preserves_same_title_documents_and_other_companies(self):
        schema = (SRC / "collector" / "knowledge_schema.sql").read_text()
        with closing(psycopg2.connect(self.dsn)) as db, db.cursor() as cursor:
            cursor.execute("ALTER TABLE knowledge.document ALTER COLUMN category SET NOT NULL")
            expected = {}
            for employee, name, active in (
                (self.employees[0], "이전 A", False),
                (self.employees[0], "이전 B", False),
                (self.employees[1], "이전 A", True),
            ):
                cursor.execute("INSERT INTO knowledge.category(company_id,name,active) "
                               "SELECT company_id,%s,%s FROM staff_user WHERE staff_user_id=%s RETURNING company_id",
                               (name, active, employee))
                company = cursor.fetchone()[0]
                cursor.execute("INSERT INTO knowledge.document(company_id,category,title) "
                               "VALUES (%s,%s,'동일 제목') RETURNING document_id", (company, name))
                expected[cursor.fetchone()[0]] = name if active else None
            cursor.execute(schema)
            cursor.execute(schema)
            cursor.execute("SELECT document_id,category FROM knowledge.document WHERE title='동일 제목'")
            self.assertEqual(dict(cursor.fetchall()), expected)
            cursor.execute("SELECT count(*) FROM knowledge.category WHERE name='미분류'")
            self.assertEqual(cursor.fetchone()[0], 0)

    @override_settings(VOC_SPLIT_WEB_WORKERS=True)
    def test_policy_document_worker_and_notices(self):
        self.login()
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        library = reverse("policy:documents")
        catalog = reverse("policy:categories")
        category = "비동기 테스트"

        def change(action, name, **kwargs):
            return self.client.post(catalog, {"action": action, "name": name, **kwargs},
                                    HTTP_X_SETTINGS_DIALOG="1", follow=True)

        self.assertContainsHTML(change("add", category), "카테고리가 추가되었습니다.")
        self.assertEqual(change("add", category).status_code, 422)
        self.assertContainsHTML(change("rename", category + "2", previous=category), "카테고리 이름이 변경되었습니다.")
        category += "2"
        self.assertEqual(change("add", category, document_kind="customer").status_code, 200)
        self.addCleanup(self.client.post, catalog, {"action": "delete", "name": category, "document_kind": "customer"})
        self.addCleanup(self.client.post, catalog, {"action": "delete", "name": category})
        fields = {"title": "배송 안내", "category": category, "effective_from": "2026-01-01"}
        for url in (library, library + "?document_kind=customer"):
            page = self.client.get(url)
            self.assertContainsHTML(page, "지원하는 파일 형식")
            self.assertContainsHTML(page, ".png, .jpg, .jpeg, .webp")
            accepted = page.context["form"].fields["document"].widget.attrs["accept"].split(",")
            self.assertEqual(accepted, page.context["document_formats"] + page.context["image_formats"])
        invalid = self.client.post(library, {**fields, "document": SimpleUploadedFile("bad.png", b"bad")})
        self.assertEqual(invalid.status_code, 422)
        for kind, name, content in (("customer", "문서.PNG", b"\x89PNG\r\n\x1a\ncontent"),
                                    ("internal", "문서.docx", policy_file("약관"))):
            queued = self.client.post(library, {**fields, "document_kind": kind,
                                      "document": SimpleUploadedFile(name, content)})
            self.assertIn("/imports/", queued.url)
            self.assertEqual(self.client.get(queued.url).context["job"]["state"], "queued")
            if kind == "customer":
                sections = [{"heading": "안내", "body": "안내", "locator": "OCR", "positions": ["OCR"]}]
                with patch.object(pdf_imports, "parse_queued_file", return_value=sections) as parse:
                    self.assertTrue(pdf_imports.run_one())
                    self.assertEqual(parse.call_args.args[:2], ("png", content))
            else:
                self.assertTrue(pdf_imports.run_one())
            ready = self.client.get(queued.url, follow=True)
            self.assertContainsHTML(ready, "문서 초안이 등록되었습니다.")
            item = ready.context["item"]
            self.addCleanup(self.delete_test_policy, item["document_id"])
            self.assertEqual(item["document_kind"], kind)
            self.assertEqual(item["source_format"], name.split(".")[-1].lower())
            revise = self.client.get(reverse("policy:revise", args=[item["document_id"]]))
            self.assertContainsHTML(revise, ".png, .jpg, .jpeg, .webp")
            self.assertNotIn("문서 초안이 등록되었습니다.", self.client.get(queued.url, follow=True).text)
        self.assertContainsHTML(change("delete", category), "카테고리가 삭제되었습니다.")

    @override_settings(VOC_POLICY_UPLOAD_BUCKET="local-test-only")
    def test_private_policy_upload(self):
        from hashlib import sha256

        import boto3
        from botocore.config import Config

        self.login()
        library = reverse("policy:documents")
        catalog = reverse("policy:categories")
        category = "서명 업로드"
        content = policy_file("문서 테스트")
        fields = {"title": "테스트", "category": category, "document_kind": "customer", "effective_from": "2026-02-01"}
        prepare = {"upload_step": "prepare", "filename": "문서.docx", "size": len(content),
                   "sha256": sha256(content).hexdigest(), **fields}
        self.assertEqual(self.client.post(library, prepare).status_code, 403)
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        self.assertEqual(self.client.post(library, prepare).status_code, 422)
        self.client.post(catalog, {"action": "add", "name": category, "document_kind": "customer"})
        self.addCleanup(self.client.post, catalog, {"action": "delete", "name": category, "document_kind": "customer"})
        self.assertIn("data-direct-upload", self.client.get(library).text)
        self.assertIn('data-upload-progress', self.client.get(library).text)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.cookies = self.client.cookies.copy()
        self.assertEqual(csrf_client.post(library, prepare).status_code, 403)
        with override_settings(VOC_POLICY_UPLOAD_BUCKET=""):
            self.assertNotIn("data-direct-upload", self.client.get(library).text)
            self.assertEqual(self.client.post(library, prepare).status_code, 400)
        client = boto3.client("s3", region_name="ap-northeast-2", config=Config(signature_version="s3v4"),
                              aws_access_key_id="local", aws_secret_access_key="local-test")
        with patch("apps.chat.direct_upload._storage", return_value=client), \
                patch.object(client, "get_object") as read, patch.object(client, "delete_object") as remove:
            for invalid in ({"size": 0}, {"size": 20971521}, {"filename": "x.exe"}, {"sha256": "-"}):
                self.assertEqual(self.client.post(library, {**prepare, **invalid}).status_code, 422)
            response = self.client.post(library, prepare)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            post = response.json()
            conditions = json.loads(b64decode(post["fields"]["policy"]))["conditions"]
            self.assertIn(["content-length-range", len(content), len(content)], conditions)
            key = post["fields"]["key"]
            self.assertIn({"key": key}, conditions)
            self.assertRegex(key, r"^policy-inbox/[0-9a-f-]{36}$")
            complete = {**fields, "upload_step": "complete", "upload_ticket": post["ticket"]}
            for change in ({"document_kind": "internal"}, {"title": "변경"}, {"upload_ticket": "wrong"}):
                self.assertEqual(self.client.post(library, {**complete, **change}).status_code, 422)
            with patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 310):
                self.assertEqual(self.client.post(library, complete).status_code, 422)
            read.assert_not_called()

            def stored(data):
                read.return_value = {"ContentLength": len(data), "Body": BytesIO(data)}

            for bad in (b"short", bytes(len(content))):
                stored(bad)
                self.assertEqual(self.client.post(library, complete).status_code, 422)
            from django.db import transaction

            # A rolled back queue insert must not delete the source object.
            stored(content)
            with transaction.atomic():
                self.assertEqual(self.client.post(library, complete).status_code, 302)
                transaction.set_rollback(True)
            remove.assert_not_called()
            stored(content)
            queued = self.client.post(library, complete)
            self.assertIn("/imports/", queued.url)
            remove.assert_called_once_with(Bucket="local-test-only", Key=key)
            stored(content)
            self.assertEqual(self.client.post(library, complete).status_code, 422)
            self.assertTrue(pdf_imports.run_one())
            item = self.client.get(queued.url, follow=True).context["item"]
            self.assertEqual(item["document_kind"], "customer")
            self.addCleanup(self.delete_test_policy, item["document_id"])
            revise = reverse("policy:revise", args=[item["document_id"]])
            revision = {k: v for k, v in prepare.items() if k not in ("title", "category")}
            revision["expected"] = 2
            ticket = self.client.post(revise, revision).json()["ticket"]
            final = {"effective_from": fields["effective_from"], "upload_step": "complete",
                     "upload_ticket": ticket, "expected": 2, "document_kind": "customer"}
            read.reset_mock()
            self.assertEqual(self.client.post(revise, {**final, "expected": 3}).status_code, 422)
            self.assertEqual(self.client.post(library, {**complete, "upload_ticket": ticket}).status_code, 422)
            self.login()  # Replacing the login invalidates the previous upload ticket.
            self.assertEqual(self.client.post(revise, final).status_code, 422)
            read.assert_not_called()
            final["upload_ticket"] = self.client.post(revise, revision).json()["ticket"]
            stored(content)
            # Cleanup failure after commit must not turn an accepted upload into a retry.
            remove.side_effect = OSError("offline")
            with self.assertLogs("apps.chat.direct_upload", level="WARNING"):
                revised = self.client.post(revise, final)
            self.assertIn("/imports/", revised.url)
            self.assertTrue(pdf_imports.run_one())
            self.assertEqual(self.client.get(revised.url, HTTP_ACCEPT="application/json").json()["state"], "completed")

    @override_settings(VOC_POLICY_UPLOAD_REGION="ap-northeast-2")
    def test_policy_post_uses_regional_endpoint(self):
        from apps.chat import direct_upload

        with patch.dict(os.environ, AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test",
                        AWS_EC2_METADATA_DISABLED="true"):
            client = direct_upload._storage()
            self.addCleanup(client.close)
            post = client.generate_presigned_post(Bucket="local-test-only", Key="policy-inbox/test")
            self.assertEqual(post["url"].rstrip("/"), "https://local-test-only.s3.ap-northeast-2.amazonaws.com")

    def test_policy_registration_tabs_and_revision_kind(self):
        from apps.chat import customer_policy
        self.login()
        library = reverse("policy:documents")
        customer = library + "?document_kind=customer"
        self.assertEqual(self.client.get(customer).status_code, 403)
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        self.assertEqual(self.client.get(reverse("policy:entry"), {"next": customer}).url, customer)
        page = self.client.get(customer)
        for label in ("공통 문서", "고객 및 상담사 조회", "상담사 전용", "시행일부터 고객 답변에도 사용됩니다."):
            self.assertContainsHTML(page, label)
        self.assertNotIn("공개 승인", page.text)
        self.assertEqual(self.client.get(library).context["document_kind"], "internal")
        self.assertEqual(self.client.get(library, {"document_kind": "all"}).status_code, 400)
        self.assertEqual(self.client.post(customer, {"document_kind": "internal"}).status_code, 400)
        category = "등록 대상 검증"
        catalog = reverse("policy:categories")
        docs = {}
        for kind in ("internal", "customer"):
            self.client.post(catalog, {"action": "add", "name": category, "document_kind": kind})
            self.addCleanup(self.client.post, catalog, {"action": "delete", "name": category, "document_kind": kind})
            response = self.client.post(library, {
                "document_kind": kind, "category": category, "title": "동일한 환불 안내", "effective_from": "2024-01-01",
                "document": SimpleUploadedFile(kind + ".docx", policy_file(kind)),
            }, follow=True)
            item = response.context["item"]
            docs[kind] = item["document_id"]
            self.addCleanup(self.delete_test_policy, item["document_id"])
            self.assertEqual(item["document_kind"], kind)
            self.assertEqual(response.context["back_url"], customer if kind == "customer" else library)
            company = response.context["actor"]["company_id"]
            self.assertNotIn("동일한 환불 안내", customer_policy.titles(company))
            draft_page = self.client.get(library, {"document_kind": kind, "q": category})
            for page in (draft_page, response):
                self.assertContainsHTML(page, 'class="policy-publication is-draft">미게시')
                self.assertContainsHTML(page, '<time datetime="2024-01-01">시행일 2024-01-01</time>')
            path = reverse("policy:publish", args=[item["version_id"]])
            published = self.client.post(path, follow=True)
            self.assertEqual(published.context["document_kind"], kind)
            self.assertContainsHTML(published, 'class="policy-publication is-published">게시 중')
            self.assertEqual("동일한 환불 안내" in customer_policy.titles(company), kind == "customer")
        self.assertNotEqual(docs["internal"], docs["customer"])
        for kind, document in docs.items():
            with self.subTest(kind=kind):
                rows = self.client.get(library, {"document_kind": kind, "q": category}).context["items"]
                self.assertEqual([row["document_id"] for row in rows], [document])
        revise = reverse("policy:revise", args=[docs["customer"]])
        self.assertEqual(self.client.get(revise).context["document_kind"], "customer")
        self.assertEqual(self.client.post(revise, {"document_kind": "internal"}).status_code, 400)
        self.assertEqual(self.client.get(catalog, {"back": customer}).context["back_url"], customer)
        pdf = self.client.post(customer, {
            "title": "고객 PDF", "category": category, "effective_from": "2024-01-01",
            "document": SimpleUploadedFile("고객.pdf", b"%PDF-1.7"),
        })
        self.assertEqual(self.client.get(pdf.url).context["library_url"], customer)
        self.assertNotIn("고객 PDF", self.client.get(library).text)
        self.assertContainsHTML(self.client.get(customer), "고객 PDF")
        sections = [{"heading": "안내", "body": "고객 안내", "locator": "1쪽", "positions": ["1쪽"]}]
        with patch.object(pdf_imports, "parse_pdf", return_value=sections):
            self.assertTrue(pdf_imports.run_one())
        preview = self.client.get(pdf.url, follow=True)
        self.addCleanup(self.delete_test_policy, preview.context["item"]["document_id"])
        self.assertEqual(preview.context["item"]["document_kind"], "customer")
        self.assertEqual(preview.context["back_url"], customer)

    def test_policy_version_badges_match_search_scope_in_both_libraries(self):
        from apps.chat import repository

        self.login()
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        library = reverse("policy:documents")
        catalog = reverse("policy:categories")
        today = timezone.localdate()
        tomorrow = today + timedelta(days=1)
        for kind in ("customer", "internal"):
            with self.subTest(kind=kind):
                category = "시행 기간 확인"
                fields = {"name": category, "document_kind": kind}
                self.client.post(catalog, dict(fields, action="add"))
                self.addCleanup(self.client.post, catalog, dict(fields, action="delete"))
                url = library
                versions = []
                for n, start in enumerate((today - timedelta(days=1), today, tomorrow, tomorrow, today), 1):
                    data = {"effective_from": start.isoformat(), "document_kind": kind,
                            "document": SimpleUploadedFile(f"sample-{n}.docx", policy_file(f"문구 {n}"))}
                    data.update({"category": category, "title": "시행 기간"} if n == 1 else {"expected": n})
                    page = self.client.post(url, data, follow=True)
                    item = page.context["item"]
                    if n == 1:
                        doc = item["document_id"]
                        self.addCleanup(self.delete_test_policy, doc)
                        url = reverse("policy:revise", args=[doc])
                    versions.append(item["version_id"])
                    if n < 5:
                        self.client.post(reverse("policy:publish", args=[item["version_id"]]))

                history = reverse("policy:history", args=[doc])
                timeline = self.client.get(history)
                self.assertEqual([v["status"] for v in timeline.context["items"]],
                                 ["draft", "scheduled", "expired", "active", "expired"])
                self.assertEqual(timeline.text.count("현재 RAG 검색 대상"), 1)
                self.assertEqual(timeline.text.count("종료일 당일부터는 검색에서 제외됩니다."), 1)
                self.assertContainsHTML(timeline, "같은 시행일의 개정판으로 대체")
                self.assertContainsHTML(timeline, "종료일 미정")
                self.assertContainsHTML(timeline, f"종료일 {today}</time>")
                self.assertContainsHTML(timeline, f"종료일 {tomorrow}</time>")
                for num, label in ((1, "시행 종료"), (2, "게시 중"), (4, "게시 예정"), (5, "미게시")):
                    preview = self.client.get(reverse("policy:preview", args=[versions[num - 1]]))
                    self.assertContainsHTML(preview, f">{label}</span>")
                    self.assertEqual("현재 RAG 검색 대상" in preview.text, num == 2)

                for query in ("", "sample-1.docx", "sample-4.docx"):
                    listing = self.client.get(library, {"q": query, "document_kind": kind})
                    self.assertContainsHTML(listing, "현재 RAG 검색 대상 v2")
                    self.assertContainsHTML(listing, reverse("policy:preview", args=[versions[1]]))
                with patch("apps.chat.views.timezone.localdate", return_value=tomorrow):
                    listing = self.client.get(library, {"document_kind": kind, "q": "sample-2.docx"})
                    self.assertContainsHTML(listing, "시행 종료")
                    self.assertContainsHTML(listing, "현재 RAG 검색 대상 v4")
                    history_rows = self.client.get(history).context["items"]
                    active = [v["version_id"] for v in history_rows if v["status"] == "active"]
                    eligible = (repository.customer_versions if kind == "customer" else repository.active_versions)
                    allowed = eligible(self.cur, page.context["actor"]["company_id"], tomorrow)
                    self.assertEqual(active, [versions[3]])
                    self.assertEqual(set(versions).intersection(allowed), set(active))

    def test_policy_library_finds_prior_revisions_and_scopes_history(self):
        self.login()
        library = reverse("policy:documents")
        self.assertEqual(self.client.get(reverse("policy:history", args=[uuid4()])).status_code, 403)
        for staff in self.employees:
            self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (staff,))
            self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (staff,))
        for name in ("서고 A", "서고 B"):
            self.client.post(reverse("policy:categories"), {"action": "add", "name": name})
            self.addCleanup(self.cur.execute, "DELETE FROM knowledge.category WHERE name=%s AND company_id="
                            "(SELECT company_id FROM staff_user WHERE staff_user_id=%s)", (name, self.employees[0]))

        def upload(url, filename, text, **fields):
            response = self.client.post(url, {"document": SimpleUploadedFile(filename, policy_file(text)),
                                              "effective_from": "2024-01-01", **fields})
            self.assertEqual(response.status_code, 302, response.text)
            item = self.client.get(response.url).context["item"]
            if "title" in fields:
                key = (item["document_id"],)
                self.addCleanup(self.cur.execute, "DELETE FROM knowledge.document WHERE document_id=%s", key)
                self.addCleanup(self.cur.execute, "DELETE FROM knowledge.document_version WHERE document_id=%s", key)
            return item

        old = upload(library, "OLD.docx", "조항의 옛 문구 50%_감면", title="결제 운영", category="서고 B")
        self.client.post(reverse("policy:publish", args=[old["version_id"]]))
        revise = reverse("policy:revise", args=[old["document_id"]])
        new = upload(revise, "NEW.docx", "새 시행 기준", expected=2)
        upload(library, "별도.docx", "부록", title="보관", category="서고 A")
        response = self.client.get(library, {"q": "서고"})
        self.assertEqual([(r["category"], r["version_no"]) for r in response.context["items"]], [("서고 A", 1), ("서고 B", 2)])
        for term in ("old.DOCX", "50%_감면"):
            with self.subTest(term=term):
                listing = self.client.get(library, {"q": term})
                self.assertContainsHTML(listing, '<span class="policy-extension">.docx</span>')
                hits = listing.context["items"]
                self.assertEqual([r["version_id"] for r in hits], [old["version_id"]])
        self.assertEqual(self.client.get(library, {"q": "없는 문서"}).context["items"], [])
        history = reverse("policy:history", args=[old["document_id"]])
        back = library + "?q=OLD.docx"
        timeline = self.client.get(history, {"back": back})
        self.assertContainsHTML(timeline, "뒤로가기")
        self.assertEqual(timeline.context["back_url"], back)
        self.assertContainsHTML(timeline, 'class="policy-publication is-published">게시 중')
        self.assertContainsHTML(timeline, 'class="policy-publication is-draft">미게시')
        self.assertEqual(timeline.context["items"][0]["uploader"], "시험 상담사")
        self.assertEqual([v["version_id"] for v in timeline.context["items"]], [new["version_id"], old["version_id"]])
        preview_url = reverse("policy:preview", args=[old["version_id"]])
        preview = self.client.get(preview_url, {"back": timeline.wsgi_request.get_full_path()})
        self.assertContainsHTML(preview, "뒤로가기")
        history_url = preview.context["back_url"]
        self.assertEqual(self.client.get(history_url).context["back_url"], back)
        self.assertEqual(self.client.get(preview_url, {"back": history_url}).context["back_url"], history_url)
        with patch("apps.chat.views.PAGE_SIZE", 1):
            first = self.client.get(library, {"q": "서고"})
            second = self.client.get(library, {"q": "서고", "page": 2})
            self.assertTrue(first.context["has_next"])
            self.assertFalse(second.context["has_next"])
            self.assertEqual(second.context["items"][0]["version_id"], new["version_id"])
            self.assertEqual(self.client.get(history, {"page": 2}).context["items"][0]["version_id"], old["version_id"])
        catalog = reverse("policy:categories")
        removed = self.client.post(catalog, {"name": "서고 B", "action": "delete", "back": back},
                                   HTTP_X_SETTINGS_DIALOG="1", follow=True)
        self.assertEqual(removed.context["query"], "OLD.docx")
        self.assertContainsHTML(removed, 'data-settings-refresh="policy-library"')
        self.assertEqual([(r["category"], r["version_id"]) for r in removed.context["items"]],
                         [("미분류", old["version_id"])])
        with patch("apps.chat.views.PAGE_SIZE", 1):
            empty = self.client.get(library, {"q": "서고", "page": 2, "deleted": 1})
            self.assertContainsHTML(empty, "이전 페이지를 확인해 주세요.")
            self.assertNotIn("deleted=1", empty.text)
        self.assertEqual(self.client.post(catalog, {"name": "서고 B", "action": "add"}).status_code, 302)
        self.assertEqual(self.client.get(library, {"q": "서고 B"}).context["items"], [])
        self.assertEqual(self.client.get(preview_url).context["item"]["category"], "미분류")
        self.assertEqual([v["version_id"] for v in self.client.get(history).context["items"]],
                         [new["version_id"], old["version_id"]])
        self.login(company=2)
        self.assertEqual(self.client.get(history).status_code, 404)
        self.assertEqual(self.client.get(library, {"q": "50%_감면"}).context["items"], [])

    def test_category_cutover_tracks_documents_jobs_and_empty_names_once(self):
        from apps.chat import repository
        migration = (SRC.parent / "tools/policy-benchmark/split_categories.sql").read_text()
        # The test owns its transaction. Do not commit fixture rows.
        migrate = migration.split("BEGIN;", 1)[1].split("COMMIT;", 1)[0]
        with closing(psycopg2.connect(self.dsn)) as db, db.cursor() as cur:
            cur.execute("SELECT company_id FROM staff_user WHERE staff_user_id=%s", (self.employees[0],))
            company = cur.fetchone()[0]
            expected = {"구_빈": (True, False), "구_공통": (False, True), "구_내부": (True, False),
                        "구_양쪽": (True, True), "구_대기": (False, True), "구_비활성": (False, False)}
            cur.executemany("INSERT INTO knowledge.category(company_id,name,active) VALUES (%s,%s,%s)",
                            [(company, name, name != "구_비활성") for name in expected])
            cur.executemany("""
                INSERT INTO knowledge.document(company_id,document_kind,title,category) VALUES (%s,%s,'검증',%s)
            """, [(company, kind, name) for kind, name in (("internal", "구_내부"), ("customer", "구_공통"),
                                                            ("customer", "구_양쪽"), ("internal", "구_양쪽"))])
            cur.execute("""
                INSERT INTO knowledge.pdf_import_job
                    (company_id,staff_user_id,document_kind,title,category,effective_from,original_name,content)
                VALUES (%s,%s,'customer','대기','구_대기',CURRENT_DATE,'q.pdf',%s)
            """, (company, self.employees[0], b"queued"))
            cur.execute(migrate)
            cur.execute("SELECT name,active,customer_active FROM knowledge.category WHERE company_id=%s AND name=ANY(%s)",
                        (company, list(expected)))
            self.assertEqual({name: (i, c) for name, i, c in cur.fetchall()}, expected)
            self.assertTrue(repository.add_category(cur, company, "구_빈", document_kind="customer"))
            self.assertTrue(repository.remove_category(cur, company, "구_양쪽", document_kind="internal"))
            cur.execute(migrate)
            cur.execute((SRC / "collector/knowledge_schema.sql").read_text())
            self.assertIn("구_빈", repository.categories(cur, company, document_kind="customer"))
            self.assertNotIn("구_양쪽", repository.categories(cur, company))
            cur.execute("SELECT category FROM knowledge.document WHERE company_id=%s AND document_kind='customer' "
                        "AND title='검증' ORDER BY category", (company,))
            self.assertCountEqual([row[0] for row in cur], ["구_공통", "구_양쪽"])

    def test_policy_category_membership_and_mutations_are_library_specific(self):
        self.login()
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        catalog = reverse("policy:categories")
        library = reverse("policy:documents")
        common = library + "?document_kind=customer"
        shared, other = "분류 검증", "분류 변경"
        self.cur.execute("SELECT company_id FROM staff_user WHERE staff_user_id=%s", (self.employees[0],))
        company = self.cur.fetchone()[0]
        self.addCleanup(self.cur.execute, "DELETE FROM knowledge.category WHERE company_id=%s AND name IN (%s,%s)",
                        (company, shared, other))
        def update(kind, action, name, **extra):
            return self.client.post(catalog + "?document_kind=" + kind, {
                "action": action, "document_kind": kind, "name": name, **extra,
            }, HTTP_X_SETTINGS_DIALOG="1", follow=True)

        self.assertEqual(update("internal", "add", shared).status_code, 200)
        self.assertNotIn(shared, self.client.get(common).text)
        self.assertEqual(self.client.post(common, {
            "category": shared, "title": "등록 거절", "effective_from": "2024-01-01",
            "document": SimpleUploadedFile("test.pdf", b"%PDF-1.7"),
        }).status_code, 422)
        self.assertEqual(self.client.post(catalog + "?document_kind=customer", {
            "document_kind": "internal", "action": "delete", "name": shared,
        }).status_code, 400)
        self.assertEqual(update("customer", "add", shared).context["document_kind"], "customer")
        self.assertEqual(update("customer", "add", shared).status_code, 422)
        self.assertEqual(self.client.get(catalog, {"document_kind": "invalid"}).status_code, 400)
        self.assertIn("공통 문서에서만", self.client.get(catalog, {"back": common}).text)
        self.assertIn("상담사 전용 문서에서만", self.client.get(catalog).text)
        ids = {}
        for kind in ("internal", "customer"):
            self.cur.execute("""
                INSERT INTO knowledge.document(company_id,document_kind,title,category)
                VALUES (%s,%s,'같은 제목',%s) RETURNING document_id
            """, (company, kind, shared))
            ids[kind] = self.cur.fetchone()[0]
            self.addCleanup(self.cur.execute, "DELETE FROM knowledge.document WHERE document_id=%s", (ids[kind],))
            self.cur.execute("""
                INSERT INTO knowledge.pdf_import_job
                    (company_id,staff_user_id,document_kind,title,category,effective_from,original_name,content)
                VALUES (%s,%s,%s,'대기 문서',%s,CURRENT_DATE,'q.pdf',%s) RETURNING job_id
            """, (company, self.employees[0], kind, shared, b"queued"))
            self.addCleanup(self.cur.execute, "DELETE FROM knowledge.pdf_import_job WHERE job_id=%s", self.cur.fetchone())
        self.assertEqual(update("customer", "rename", other, previous=shared).status_code, 200)
        for table in ("knowledge.document", "knowledge.pdf_import_job"):
            self.cur.execute(f"SELECT document_kind, category FROM {table} WHERE company_id=%s AND category IN (%s,%s)",
                             (company, shared, other))
            self.assertEqual(dict(self.cur.fetchall()), {"internal": shared, "customer": other})
        from apps.chat import repository
        self.assertFalse(repository.change_document_category(self.cur, company, ids["internal"], shared, other))
        self.assertFalse(repository.lock_category(self.cur, company, shared, document_kind="customer"))
        self.assertTrue(repository.lock_category(self.cur, company, other, document_kind="customer"))
        self.assertEqual(update("customer", "rename", shared, previous=other).status_code, 200)
        self.assertEqual(update("internal", "delete", shared).status_code, 200)
        self.cur.execute("SELECT document_kind, category FROM knowledge.document WHERE document_id IN (%s,%s)",
                         (ids["internal"], ids["customer"]))
        self.assertEqual(dict(self.cur.fetchall()), {"internal": None, "customer": shared})
        self.assertEqual(update("internal", "add", shared).status_code, 200)
        self.assertEqual(update("customer", "delete", shared).status_code, 200)
        self.assertFalse(self.client.get(common).context["form"].fields["category"].valid_value(shared))
        self.assertTrue(repository.lock_category(self.cur, company, shared))
        self.assertFalse(repository.lock_category(self.cur, company, shared, document_kind="customer"))

    def test_policy_document_category_changes_are_scoped_and_preserve_versions(self):
        self.login()
        library = reverse("policy:documents")
        catalog = reverse("policy:categories")
        for employee in self.employees:
            self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (employee,))
            self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (employee,))
        for name in ("이동 전", "이동 후", "다른 분류"):
            self.assertEqual(self.client.post(catalog, {"name": name, "action": "add"}).status_code, 302)
            self.addCleanup(self.cur.execute, "DELETE FROM knowledge.category WHERE name=%s", (name,))

        def submit(url, **fields):
            response = self.client.post(url, {"document": SimpleUploadedFile("기준.docx", policy_file()),
                                              "effective_from": "2025-01-01", **fields})
            self.assertEqual(response.status_code, 302, response.text)
            item = self.client.get(response.url).context["item"]
            if "title" in fields:
                key = (item["document_id"],)
                self.addCleanup(self.cur.execute, "DELETE FROM knowledge.document WHERE document_id=%s", key)
                self.addCleanup(self.cur.execute, "DELETE FROM knowledge.document_version WHERE document_id=%s", key)
            return item

        first = submit(library, title="지점 운영", category="이동 전")
        other = submit(library, title="지점 운영", category="다른 분류")
        self.client.post(reverse("policy:publish", args=[first["version_id"]]))
        document = first["document_id"]
        revise = reverse("policy:revise", args=[document])
        second = submit(revise, expected=2)
        move = reverse("policy:document_category", args=[document])
        self.assertNotIn(move, self.client.get(library).text)
        rename = {"action": "rename", "previous": "이동 전", "back": library}
        for invalid in ("  ", "이동 전", " 다른 분류 "):
            self.assertEqual(self.client.post(catalog, {**rename, "name": invalid}).status_code, 422)
        renamed = self.client.post(catalog, {**rename, "name": " 지점 & 상담 "},
                                   HTTP_X_SETTINGS_DIALOG="1", follow=True)
        self.assertContainsHTML(renamed, '<summary>지점 &amp; 상담</summary>')
        self.assertEqual(self.client.get(library, {"q": "이동 전"}).context["items"], [])
        for version in (first, second):
            url = reverse("policy:preview", args=[version["version_id"]])
            self.assertEqual(self.client.get(url).context["item"]["category"], "지점 & 상담")
        self.assertEqual(self.client.post(catalog, {**rename, "name": "사라진 원본"}).status_code, 422)
        self.assertEqual(self.client.post(catalog, {"action": "rename", "previous": "지점 & 상담", "name": "이동 전"}).status_code, 302)
        self.client.post(catalog, {"name": "이동 전", "action": "delete"})
        self.assertContainsHTML(self.client.get(move), "현재 카테고리 · 미분류")
        for invalid in ("", "이동 전", "없는 분류"):
            self.assertEqual(self.client.post(move, {"previous": "", "category": invalid}).status_code, 422)
        conflict = self.client.post(move, {"previous": "", "category": "다른 분류"})
        self.assertEqual(conflict.status_code, 422)
        self.assertIn("같은 제목의 문서", conflict.text)
        self.assertEqual(self.client.get(move).context["item"]["category"], "미분류")
        self.assertEqual(self.client.get(reverse("policy:preview", args=[other["version_id"]])).context["item"]["category"], "다른 분류")

        moved = self.client.post(move, {"previous": "", "category": "이동 후", "back": library + "?q=.docx"},
                                 HTTP_X_SETTINGS_DIALOG="1", follow=True)
        self.assertEqual(moved.context["query"], ".docx")
        self.assertEqual(self.client.get(revise).context["target"]["category"], "이동 후")
        self.client.post(catalog, {"name": "이동 전", "action": "add"})
        self.assertEqual(self.client.post(move, {"previous": "", "category": "이동 전"}).status_code, 422)
        self.assertEqual(self.client.get(move).context["item"]["category"], "이동 후")
        changed = self.client.post(move, {"previous": "이동 후", "category": "이동 전", "back": "//outside.test"})
        self.assertEqual(changed.url, library + "?updated=1#policy-library")
        history = self.client.get(reverse("policy:history", args=[document])).context["items"]
        self.assertEqual([(row["version_id"], row["category"], bool(row["published_at"])) for row in history],
                         [(second["version_id"], "이동 전", False), (first["version_id"], "이동 전", True)])
        self.login(company=2)
        self.assertEqual(self.client.get(move).status_code, 404)
        self.assertEqual(self.client.post(move, {"previous": "이동 전", "category": "이동 후"}).status_code, 404)

    def test_policy_category_revision_and_document_deletion(self):
        self.login()
        catalog = reverse("policy:categories")
        documents = reverse("policy:documents")
        category = {"name": "상담 기준", "action": "add"}
        self.assertEqual(self.client.post(catalog, category).status_code, 403)
        for employee in self.employees:
            self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (employee,))
            self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (employee,))
        self.assertEqual(self.client.post(catalog, category).status_code, 302)
        duplicate = self.client.post(catalog, {**category, "name": " 상담 기준 "})
        self.assertEqual(duplicate.status_code, 422)
        self.assertIn("이미 등록된 카테고리입니다.", duplicate.text)
        self.assertContainsHTML(self.client.get(documents), '<option value="상담 기준">')
        data = policy_file()
        def submit(url, raw=data, **fields):
            return self.client.post(url, {"effective_from": "2024-01-01", "document": SimpleUploadedFile("운영.docx", raw), **fields})

        v1 = submit(documents, title="관리 검증", category="상담 기준")
        self.assertEqual(v1.status_code, 302)
        self.cur.execute("SELECT document_id FROM knowledge.document_version WHERE version_id=%s",
                         (v1.url.rstrip("/").split("/")[-1],))
        identifier = self.cur.fetchone()[0]
        revise = reverse("policy:revise", args=[identifier])
        delete = reverse("policy:delete", args=[identifier])
        self.assertContainsHTML(self.client.get(revise), "v2 개정판 등록")
        self.assertEqual(self.client.get(catalog, {"back": revise}).context["back_url"], revise)
        self.assertEqual(self.client.get(catalog, {"back": "//elsewhere.example/"}).context["back_url"], documents)
        edited = self.client.post(catalog, {**category, "action": "delete", "back": revise}, follow=True)
        self.assertEqual(edited.context["back_url"], revise)
        self.assertEqual(self.client.get(documents, {"q": "상담 기준"}).context["items"], [])
        self.assertContainsHTML(self.client.get(documents), '<summary>미분류</summary>')
        self.assertContainsHTML(self.client.get(revise), '<span data-settings-refresh="policy-revision-category">미분류</span>')
        self.assertEqual(self.client.get(v1.url).context["item"]["category"], "미분류")
        self.assertEqual(self.client.get(delete).context["item"]["category"], "미분류")
        history = reverse("policy:history", args=[identifier])
        self.assertEqual(self.client.get(history).context["document"]["category"], "미분류")
        self.assertEqual(self.client.get(delete, {"back": revise}).context["cancel_url"], revise)
        confirmed = self.client.post(delete, {"stage": "confirm", "version": 1, "back": revise})
        self.assertEqual(confirmed.context["cancel_url"], revise)
        self.assertNotIn('value="상담 기준"', self.client.get(documents).text)
        stale = submit(documents, title="차단", category="상담 기준")
        self.assertEqual(stale.status_code, 422)
        self.assertIn("사용할 수 없는 카테고리입니다.", stale.text)
        v2 = submit(revise, expected=2)
        self.assertEqual(v2.status_code, 302)
        self.assertNotEqual(v1.url, v2.url)
        self.assertEqual(submit(revise, expected=2).url, v2.url)
        preview_with_parent = submit(revise, expected=2, return_to_form=1)
        self.assertEqual(self.client.get(preview_with_parent.url).context["back_url"], revise)
        self.assertEqual(submit(revise, raw=policy_file("개정된 내용"), expected=2).status_code, 409)
        self.assertContainsHTML(self.client.get(v2.url), "v2")
        self.assertContainsHTML(self.client.get(delete), "[관리 검증] 정말 삭제하시겠습니까?")
        posted = self.client.post(v2.url + "publish/", {"back": revise}, follow=True)
        self.assertEqual(posted.request["PATH_INFO"], documents)
        self.assertContainsHTML(posted, "게시가 완료되었습니다")
        self.login(company=2)
        self.assertEqual(self.client.post(catalog, {**category, "action": "delete"}).status_code, 404)
        self.assertEqual(self.client.get(revise).status_code, 404)
        self.assertEqual(self.client.post(delete).status_code, 404)
        self.login()
        self.cur.execute("UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        self.assertEqual(self.client.post(delete).status_code, 403)
        self.assertEqual(submit(revise, expected=3).status_code, 403)
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.assertEqual(self.client.post(delete).status_code, 409)
        self.delete_test_policy(identifier)
        self.assertEqual(self.client.get(v1.url).status_code, 404)
        self.assertEqual(self.client.get(v2.url).status_code, 404)
        self.assertEqual(self.client.get(delete).status_code, 404)
        self.assertEqual(self.client.post(catalog, category).status_code, 302)
        self.assertContainsHTML(self.client.get(documents), '<option value="상담 기준">')

    def test_policy_management_checks_live_admin_session_without_entry_password(self):
        library = reverse("policy:documents")
        entry = reverse("policy:entry")
        self.assertNotEqual(self.client.get(library).status_code, 200)
        self.login()
        self.client.cookies["voc_policy_access"] = "obsolete"
        for name in ("documents", "entry", "categories", "customer_preview"):
            self.assertEqual(self.client.get(reverse("policy:" + name)).status_code, 403)
        for name in ("publish", "delete", "revise"):
            self.assertEqual(self.client.post(reverse("policy:" + name, args=[uuid4()])).status_code, 403)
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        self.assertEqual(self.client.get(entry, {"next": "//outside.example/"}).url, library)
        self.assertEqual(self.client.post(entry).status_code, 405)
        response = self.client.get(library)
        self.assertContainsHTML(response, "등록하고 미리보기")
        self.assertNotIn('name="current_password"', response.text)
        self.assertNotIn("voc_policy_access", response.cookies)
        self.assertNotIn("/settings/policies/samples/", response.text)
        for sample in ("all", "hwpx", "pdf-scan"):
            self.assertEqual(self.client.get(f"/settings/policies/samples/{sample}/").status_code, 404)
        self.client.get(reverse("preferences:messenger"), HTTP_SEC_FETCH_DEST="document")
        self.assertEqual(self.client.get(library).status_code, 200)
        csrf = Client(enforce_csrf_checks=True)
        csrf.cookies.update(self.client.cookies)
        self.assertEqual(csrf.post(library).status_code, 403)
        self.cur.execute("UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        self.assertEqual(self.client.get(library).status_code, 403)
        self.assertEqual(self.client.post(library).status_code, 403)

    def test_category_editor_batch_scope_and_all_or_nothing(self):
        from apps.chat import repository
        self.login()
        editor = reverse("policy:categories")
        self.assertEqual(self.client.post(editor, {"action": "delete_documents"}).status_code, 403)
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))

        def submit(action, selected, **kwargs):
            return self.client.post(editor, {"action": action, "selected": selected, "document_kind": kind, **kwargs})

        def rows():
            page = self.client.get(editor, {"document_kind": kind})
            self.assertEqual(page.status_code, 200)
            return {str(row["document_id"]): row for folder in page.context["folders"] for row in folder["items"]}

        for kind in ("customer", "internal"):
            with self.subTest(kind=kind):
                for name in ("일괄 전", "일괄 후"):
                    fields = {"name": name, "document_kind": kind}
                    self.assertEqual(self.client.post(editor, {"action": "add", **fields}).status_code, 302)
                    self.addCleanup(self.client.post, editor, {"action": "delete", **fields})
                docs = []
                for title in ("일괄 가", "일괄 나"):
                    result = self.client.post(reverse("policy:documents"), {
                        "title": title, "document_kind": kind, "effective_from": "2024-01-01", "category": "일괄 전",
                        "document": SimpleUploadedFile("안내.docx", policy_file(title)),
                    }, follow=True)
                    docs.append(str(result.context["item"]["document_id"]))
                selected = [rows()[key]["token"] for key in docs]
                for bad in ([], selected * 2, selected * 51, [str(uuid4())], [selected[0] + "x"]):
                    self.assertEqual(submit("move", bad, destination="일괄 후").status_code, 422)
                mismatch = "internal" if kind == "customer" else "customer"
                self.assertEqual(submit("edit", selected, document_kind=mismatch).status_code, 422)
                self.assertEqual(submit("move", selected, destination="없는 카테고리").status_code, 422)
                self.assertEqual(submit("move", selected).status_code, 422)
                self.assertEqual(submit("move", selected, destination="일괄 후").status_code, 302)
                self.assertEqual(submit("move", selected, destination="").status_code, 422)
                moved = rows()
                self.assertEqual([moved[k]["category"] for k in docs], ["일괄 후"] * 2)
                selected = [moved[k]["token"] for k in docs]
                page = submit("edit", selected)
                self.assertEqual(page.context["stage"], "edit")
                for bad_title in ("", "A" * 161, "같은 이름"):
                    fields = {"title_" + docs[0]: "같은 이름", "title_" + docs[1]: bad_title}
                    self.assertEqual(submit("save_titles", selected, **fields).status_code, 422)
                    self.assertEqual([rows()[k]["title"] for k in docs], ["일괄 가", "일괄 나"])
                titles = {"title_" + k: f"수정 {n}" for n, k in enumerate(docs)}
                self.assertEqual(submit("save_titles", selected, **titles).status_code, 302)
                self.assertEqual(submit("confirm_delete", selected).status_code, 422)
                edited = rows()
                self.assertEqual([edited[k]["title"] for k in docs], ["수정 0", "수정 1"])
                selected = [edited[k]["token"] for k in docs]
                self.assertEqual(submit("move", selected, destination="").status_code, 302)
                detached = rows()
                self.assertTrue(all(detached[k]["assigned_category"] is None for k in docs))
                selected = [detached[k]["token"] for k in docs]
                intent = submit("confirm_delete", selected).context["intent"]
                auth = {"intent": intent, "current_password": "SamplePass1!"}
                self.assertEqual(submit("delete_documents", selected, intent=intent, current_password="x").status_code, 422)
                self.assertEqual(submit("delete_documents", selected[:1], **auth).status_code, 422)
                self.assertEqual(submit("delete_documents", selected, current_password="SamplePass1!").status_code, 422)
                original = repository.delete_document
                def interrupt(cursor, company, document, expected):
                    if str(document) == docs[1]:
                        raise repository.RevisionConflict
                    return original(cursor, company, document, expected)
                with patch.object(repository, "delete_document", side_effect=interrupt):
                    self.assertEqual(submit("delete_documents", selected, **auth).status_code, 422)
                self.assertTrue(set(docs).issubset(rows()))
                self.assertEqual(submit("delete_documents", selected, **auth).status_code, 302)
                self.assertFalse(set(docs) & set(rows()))

    def test_policy_delete_confirms_target_latest_version_visit_and_password(self):
        self.login()
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        catalog, upload = reverse("policy:categories"), reverse("policy:documents")
        self.client.post(catalog, {"action": "add", "name": "삭제 인증"})
        self.addCleanup(self.client.post, catalog, {"action": "delete", "name": "삭제 인증"})
        def create(title):
            draft = self.client.post(upload, {"title": title, "category": "삭제 인증", "effective_from": "2024-01-01",
                                              "document": SimpleUploadedFile("환불.docx", policy_file())})
            self.assertEqual(draft.status_code, 302, draft.text)
            return self.client.get(draft.url).context["item"]["document_id"]
        doc, other = create("삭제 선택"), create("보존 대상")
        self.addCleanup(self.delete_test_policy, other)
        url, other_url = (reverse("policy:delete", args=[d]) for d in (doc, other))
        def confirm(version):
            return self.client.post(url, {"stage": "confirm", "version": version}).context["intent"]
        def remove(target, intent, password):
            return self.client.post(target, {"stage": "delete", "intent": intent, "current_password": password})
        self.assertIn("정말 삭제하시겠습니까?", self.client.get(url).text)
        self.assertNotIn('name="current_password"', self.client.get(url).text)
        intent = confirm(1)
        for token in ("", intent + "x"):
            self.assertEqual(remove(url, token, "SamplePass1!").status_code, 409)
        self.assertEqual(remove(other_url, intent, "SamplePass1!").status_code, 409)
        with patch("apps.chat.access.DELETE_AGE", -1):
            self.assertEqual(remove(url, intent, "SamplePass1!").status_code, 409)
        self.login()  # New session invalidates the previous delete confirmation.
        self.assertEqual(remove(url, intent, "SamplePass1!").status_code, 409)
        intent = confirm(1)
        for password in ("", "wrong"):
            self.assertEqual(remove(url, intent, password).status_code, 422)
        csrf = Client(enforce_csrf_checks=True)
        csrf.cookies.update(self.client.cookies)
        self.assertEqual(csrf.post(url, {"stage": "delete", "intent": intent, "current_password": "SamplePass1!"}).status_code, 403)
        revision = self.client.post(reverse("policy:revise", args=[doc]), {"expected": 2, "effective_from": "2024-02-01",
                                    "document": SimpleUploadedFile("개정.docx", policy_file("개정 규정"))})
        self.assertEqual(revision.status_code, 302)
        self.assertEqual(remove(url, intent, "SamplePass1!").status_code, 409)
        self.assertEqual(self.client.get(url).context["item"]["latest"], 2)
        self.assertEqual(remove(url, confirm(2), "SamplePass1!").status_code, 302)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(other_url).status_code, 200)

    def test_list_link_opens_detail_and_memo_requires_conduct_permission(self):
        self.login()
        ticket = self.tickets[0]
        path = f"/tickets/{ticket}/"
        listing = self.client.get("/tickets/?scope=all")
        href = re.search(rf'href="({path}[^"]*)"', listing.text).group(1)
        self.assertContainsHTML(self.client.get(href), "배송 요청 1")
        payload = {"message_type": "internal_memo", "body": "내부 확인 🙂", "request_key": str(uuid4())}
        endpoint = f"/api/tickets/{ticket}/messages"
        self.assertEqual(self.client.post(endpoint, payload, content_type="application/json").status_code, 403)
        self.grant_conduct()
        detail = self.client.get(href)
        self.assertContainsHTML(detail, 'data-compose-mode="memo"')
        self.assertNotIn("detail-memo-dialog", detail.text)
        self.assertContainsHTML(detail, 'type="submit" disabled>전송</button>')
        self.assertContainsHTML(detail, 'aria-controls="detail-quick-panel" aria-expanded="false" disabled')
        memo = re.search(r'<fieldset[^>]+data-compose-draft="memo" hidden disabled>.*?</fieldset>', detail.text, re.S)[0]
        self.assertIn('name="message_type" value="memo"', memo)
        self.assertNotEqual(detail.context["request_key"], detail.context["memo_request_key"])
        number = detail.context["ticket"]["ticket_number"]
        self.assertContainsHTML(detail, f'class="detail-caption detail-ticket-number">#{number}</p>')
        self.assertContainsHTML(detail, '<h1 id="ticket-detail-title">배송 요청 1</h1>')
        for label in ("이모지", "이미지", "파일 첨부"):
            self.assertContainsHTML(detail, f'aria-label="{label}" disabled')
        self.assertContainsHTML(detail, 'type="file" name="reference_files" aria-label="내부 메모 첨부파일"')
        row = re.search(rf'data-detail-dialog="history-preview-{ticket}">(.*?)</button>', detail.text, re.S)[1]
        self.assertNotIn(f"#{number}", row)
        self.assertLess(row.index("detail-history-badge"), row.index("detail-history-title"))
        self.assertNotIn("detail-current-ticket", detail.text)
        self.assertContainsHTML(detail, 'aria-controls="ticket-detail-sidebar"')
        preview = re.search(rf'<dialog class="detail-ticket-preview" id="history-preview-{ticket}".*?</dialog>', detail.text, re.S)[0]
        self.assertIn(f'class="detail-caption detail-ticket-number">#{number}</p>', preview)
        self.assertIn('<h3>배송 요청 1</h3>', preview)
        self.assertContainsHTML(listing, '<time data-relative')
        self.assertNotIn('ticket-received-date', listing.text)
        self.assertNotIn("분석·배정 수정", detail.text)
        with patch("apps.tickets.delivery.send_reply") as send:
            denied = self.client.post(endpoint, {**payload, "message_type": "reply"},
                                      content_type="application/json")
            self.assertEqual(denied.status_code, 403)
            send.assert_not_called()
        first = self.client.post(endpoint, payload, content_type="application/json")
        again = self.client.post(endpoint, payload, content_type="application/json")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json(), again.json())
        self.assertEqual(first.json()["ticket_status"], "신규")
        self.assertContainsHTML(self.client.get(path), "내부 확인 🙂")
        data = self.client.get(f"/api/tickets/{ticket}").json()
        self.assertEqual([memo["body"] for memo in data["memos"]], ["내부 확인 🙂"])
        self.assertNotIn("내부 확인 🙂", [message["body"] for message in data["messages"]])
        self.assertEqual(self.client.get(f"/api/tickets/{self.tickets[1]}").json()["memos"], [])
        self.cur.execute("DELETE FROM staff_permission WHERE staff_user_id=%s AND permission_id "
                         "IN (SELECT permission_id FROM permission WHERE code='ticket.handle')", (self.employees[0],))
        self.assertNotIn("내부 확인 🙂", self.client.get(path).text)
        self.assertEqual(self.client.get(f"/api/tickets/{ticket}").json()["memos"], [])
        self.assertEqual(self.client.get("/api/tickets").json()["total"], 3)
        self.cur.execute("DELETE FROM ticket_message WHERE request_key=%s", (payload["request_key"],))

    def test_chat_locks_only_after_deletion_confirmed_for_the_inquiry_customer(self):
        self.login()
        self.grant_conduct()
        gmail, _, discord, *_ = self.tickets
        self.assign_unassigned_ticket(discord)
        url = reverse("tickets:detail", args=[discord])
        notice = '<li class="detail-thread-notice detail-caption">고객이 삭제한 문의입니다.</li>'
        before = self.client.get(url)
        self.assertNotIn(notice, before.text)
        self.assertContainsHTML(before, 'data-reply-available="true"')
        self.cur.execute("SELECT source_event_id FROM ticket WHERE ticket_id=%s", (discord,))
        root = self.cur.fetchone()[0]
        context = {"form_parent": "42", "channel_id": "101", "form_root": "1", "form_requester": "2002"}
        self.cur.execute("UPDATE voc.bronze_message SET context_json=%s WHERE event_id=%s", (json.dumps(context), root))
        self.addCleanup(self.cur.execute, "UPDATE voc.bronze_message SET context_json='{}' WHERE event_id=%s", (root,))
        deletion = str(uuid4())
        raw = {"target_id": "101", "user_id": "999", "action_type": 112}
        self.cur.execute("""
            INSERT INTO voc.bronze_message VALUES
                (%s,'tenant-1','discord','account','thread-delete-101','discord_form_thread_delete',now(),%s,%s)
            """, (deletion, json.dumps(context), json.dumps(raw)))
        self.addCleanup(self.cur.execute, "DELETE FROM voc.bronze_message WHERE event_id=%s", (deletion,))
        other_actor = self.client.get(url)
        self.assertNotIn(notice, other_actor.text)
        self.assertContainsHTML(other_actor, 'data-reply-available="true"')
        self.cur.execute("UPDATE voc.bronze_message SET raw_payload_json=%s WHERE event_id=%s",
                         (json.dumps(raw | {"user_id": "2002"}), deletion))
        deleted = self.client.get(url)
        self.assertContainsHTML(deleted, notice)
        self.assertContainsHTML(deleted, 'data-reply-available="false" data-compose-locked aria-disabled="true"')
        self.assertRegex(deleted.text, r'<textarea id="ticket-reply-body"[^>]* disabled>')
        for message_type in ("reply", "memo"):
            response = self.client.post(f"/api/tickets/{discord}/messages",
                                        {"message_type": message_type, "body": "미저장", "request_key": str(uuid4())},
                                        content_type="application/json")
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["detail"]["code"], "CUSTOMER_DELETED_INQUIRY")
        legacy_memo = self.client.post(reverse("tickets:add-memo", args=[discord]),
                                       {"body": "미저장"}, content_type="application/json")
        self.assertEqual(legacy_memo.status_code, 409)
        self.assertEqual(legacy_memo.json()["detail"]["code"], "CUSTOMER_DELETED_INQUIRY")
        self.assertNotIn(notice, self.client.get(reverse("tickets:detail", args=[gmail])).text)

    def test_discord_bridge_restricted_web_initial_and_followup(self):
        self.cur.execute(self.restricted_channel_web())
        self.cur.execute("""INSERT INTO voc.ticket_source_connection
            SELECT source_company_id,source_channel_type,%s,%s,company_id,channel_id
            FROM voc.ticket_source_connection WHERE source_company_id='tenant-1' AND source_channel_type='discord'
            """, (discord_form_intake.GUILD_ID, discord_form_intake.CHANNEL_ID))
        self.addCleanup(self.cur.execute, """DELETE FROM voc.ticket_source_connection
            WHERE source_company_id='tenant-1' AND source_connection_id=%s""", (discord_form_intake.GUILD_ID,))
        self.cur.execute("""INSERT INTO voc.mcp_stream
            (source_company_id,source_connection_id,stream,provider,route_type,route_connection,route_channel)
            VALUES ('tenant-1','bridge','forms','discord','discord',%s,%s) RETURNING id""",
                         (discord_form_intake.GUILD_ID, discord_form_intake.CHANNEL_ID))
        self.addCleanup(self.cur.execute, "DELETE FROM voc.mcp_stream WHERE id=%s", self.cur.fetchone())
        for message in ("200", "201"):
            with self.subTest(message=message):
                with self.assertRaises(DeskError) as error:
                    discord_form_intake.queue_submission({"root": "200", "message": message})
                self.assertEqual((error.exception.status, error.exception.code), (409, "FORM_PAUSED"))
        self.cur.execute("UPDATE voc.mcp_stream SET enabled=true WHERE source_connection_id='bridge'")
        self.cur.execute("""INSERT INTO category(domain_id,name)
            SELECT domain_id,'bridge-test' FROM company WHERE email_domain='qa1.test' RETURNING category_id""")
        self.addCleanup(self.cur.execute, "DELETE FROM category WHERE category_id=%s", self.cur.fetchone())
        for message in ("200", "201"):
            event = discord_form_intake.queue_submission(dict(
                root="200", message=message, thread="100", sender="300", category="bridge-test",
                title="test" if message == "200" else "", name="test", content="text",
                occurred_at=timezone.now().isoformat()))
            self.addCleanup(self.cur.execute, "DELETE FROM voc.bronze_message WHERE event_id=%s", (event,))
            self.addCleanup(self.cur.execute, "DELETE FROM voc.standardize_outbox WHERE event_id=%s", (event,))
            self.cur.execute("SELECT verified_message_kind FROM voc.standardize_outbox WHERE event_id=%s", (event,))
            self.assertEqual(self.cur.fetchone(), ("customer_inquiry",))

    def test_discord_bridge_records_deletion_once_without_queueing_a_message(self):
        source_company = "deletion-test"
        root = discord_form_intake.source_event_id(source_company, "1001")
        room, customer = "101", "2002"
        context = {"form_parent": discord_form_intake.CHANNEL_ID, "channel_id": room,
                   "form_root": "1001", "form_requester": customer}
        self.cur.execute("""
            INSERT INTO voc.bronze_message VALUES
                (%s,%s,'discord',%s,'1001','discord_form_bridge',now(),%s,'{}')
            """, (root, source_company, discord_form_intake.GUILD_ID, json.dumps(context)))
        self.addCleanup(self.cur.execute, "DELETE FROM voc.bronze_message WHERE event_id=%s", (root,))
        notice = {"thread": room, "root": "1001", "actor": customer}
        with self.assertRaises(DeskError):
            discord_form_intake.record_deletion(self.cur, source_company, notice | {"actor": "999"})
        deletion = discord_form_intake.record_deletion(self.cur, source_company, notice)
        self.addCleanup(self.cur.execute, "DELETE FROM voc.bronze_message WHERE event_id=%s", (deletion,))
        self.assertEqual(discord_form_intake.record_deletion(self.cur, source_company, notice), deletion)
        self.cur.execute("""
            SELECT origin, raw_payload_json, EXISTS (SELECT FROM voc.standardize_outbox o WHERE o.event_id=b.event_id)
            FROM voc.bronze_message b WHERE b.event_id=%s
            """, (deletion,))
        self.assertEqual(self.cur.fetchone(), ("discord_form_thread_delete",
                          {"target_id": room, "user_id": customer, "action_type": 112}, False))

    def test_manual_close_resolves_without_a_reply_and_blocks_further_writes(self):
        self.login()
        self.grant_conduct()
        ticket = self.tickets[2]
        path = reverse("tickets:detail", args=[ticket])
        close = reverse("tickets:close", args=[ticket])
        self.assertEqual(self.client.post(close).status_code, 403)
        self.assign_unassigned_ticket(ticket)
        self.cur.execute("SELECT updated_at FROM ticket WHERE ticket_id=%s", (ticket,))
        updated_at, = self.cur.fetchone()
        self.addCleanup(self.cur.execute, """
            UPDATE ticket SET manually_closed_at=NULL,updated_at=%s WHERE ticket_id=%s
        """, (updated_at, ticket))
        self.addCleanup(self.cur.execute, """
            DELETE FROM ticket_event WHERE ticket_id=%s
              AND event_type_id=(SELECT event_type_id FROM event_type WHERE code='ticket_manually_closed')
        """, (ticket,))
        page = self.client.get(path)
        self.assertContainsHTML(page, 'type="button" aria-haspopup="dialog" data-detail-dialog="detail-close-dialog"')
        self.assertContainsHTML(page, '<h2 id="detail-close-title">종료하시겠습니까?</h2>')
        self.assertContainsHTML(page, f'action="{close}"')
        self.assertContainsHTML(page, 'type="button" data-close-dialog autofocus>취소</button>')
        self.assertEqual(self.client.get(close).status_code, 405)
        with patch("apps.tickets.action_repository.has_unsettled_reply", return_value=True):
            self.assertEqual(self.client.post(close).status_code, 409)

        result = self.client.post(close, follow=True)
        self.assertEqual(result.redirect_chain, [(path, 302)])
        self.assertContainsHTML(result, 'data-ticket-status="해결"')
        self.assertNotIn('id="ticket-reply-body"', result.text)
        self.assertNotIn(f'action="{close}"', result.text)
        self.assertEqual(self.client.get(f"/api/tickets/{ticket}").json()["ticket"]["status"], "해결")
        self.assertEqual(self.client.post(close).status_code, 409)
        self.assertEqual(self.client.post(f"/api/tickets/{ticket}/messages", {
            "message_type": "reply", "body": "종료 후 답변", "request_key": str(uuid4()),
        }, content_type="application/json").status_code, 409)
        self.cur.execute("""
            SELECT count(*) FROM ticket_event e JOIN event_type et USING(event_type_id)
            WHERE e.ticket_id=%s AND et.code='ticket_manually_closed' AND e.to_status='해결'
        """, (ticket,))
        self.assertEqual(self.cur.fetchone()[0], 1)

    @patch("apps.tickets.delivery.send_reply")
    def test_claim_reply_requires_approved_staff_message_and_pinned_inquiry(self, send):
        from django.db import transaction
        from apps.tickets import actions

        self.login()
        self.grant_conduct()
        ticket_id = self.tickets[2]
        self.assign_unassigned_ticket(ticket_id)
        token = self.client.cookies["voc_session"].value
        self.cur.execute("SELECT source_event_id FROM ticket WHERE ticket_id=%s", (self.tickets[-1],))
        foreign_event = self.cur.fetchone()[0]
        with actions.write_ticket(token, ticket_id) as (cursor, actor, ticket):
            cursor.execute("""
                INSERT INTO ticket_message(ticket_id,staff_user_id,body,sender_type,message_type,
                    delivery_status,created_at,request_key,reply_source_event_id)
                SELECT ticket_id,assignee_id,'추가 확인 부탁드립니다','staff','reply','approved',
                       now(),%s,source_event_id FROM ticket WHERE ticket_id=%s
                RETURNING ticket_message_id
            """, (uuid4(), ticket_id))
            message_id = cursor.fetchone()[0]
            for column, value in (
                ("message_type", "memo"), ("sender_type", "customer"), ("message_type", "inquiry"),
                ("linked_ticket_id", self.tickets[0]), ("staff_user_id", self.employees[1]),
                ("request_key", None), ("reply_source_event_id", None), ("reply_source_event_id", foreign_event),
                ("provider_message_id", "already-sent"), ("sent_at", timezone.now()), ("body", " "),
                ("delivery_status", None), ("delivery_status", "internal_only"), ("delivery_status", "failed"),
                ("delivery_status", "sending"), ("delivery_status", "unknown"), ("delivery_status", "sent"),
            ):
                with self.subTest(column=column, value=value), self.assertRaises(DeskError), transaction.atomic():
                    cursor.execute(f"UPDATE ticket_message SET {column}=%s WHERE ticket_message_id=%s",
                                   (value, message_id))
                    actions.claim_reply(cursor, actor, ticket, message_id)
            with self.assertRaises(DeskError):
                actions.claim_reply(cursor, actor, ticket, uuid4())
            original = actions.repo.reply_source(cursor, ticket_id)
            for field, value in (("company_id", uuid4()), ("source_event_id", uuid4()),
                                 ("source_conversation_id", None), ("source_message_id", ""),
                                 ("source_channel_id", " "), ("reply_address", None)):
                with self.subTest(field=field), patch.object(
                    actions.repo, "reply_source", return_value={**original, field: value},
                ), self.assertRaises(DeskError) as denied, transaction.atomic():
                    actions.claim_reply(cursor, actor, ticket, message_id)
                self.assertEqual(denied.exception.code, "REPLY_ROUTE_UNAVAILABLE")
            message, route = actions.claim_reply(cursor, actor, ticket, message_id)
            self.assertEqual((message["delivery_status"], message["body"]), ("sending", "추가 확인 부탁드립니다"))
            self.assertEqual((route["source_channel_id"], route["source_message_id"]), ("101", "1"))
            with self.assertRaises(DeskError) as duplicate:
                actions.claim_reply(cursor, actor, ticket, message_id)
            self.assertEqual(duplicate.exception.code, "DELIVERY_UNCERTAIN")
            transaction.set_rollback(True)
        send.assert_not_called()

    @patch("apps.tickets.delivery.send_reply")
    def test_changed_conversation_rolls_back_reply_before_delivery(self, send):
        from apps.tickets import actions

        self.login()
        self.grant_conduct()
        ticket_id = self.tickets[2]
        self.assign_unassigned_ticket(ticket_id)
        request_key = uuid4()
        with actions.connection.cursor() as cursor:
            original = actions.repo.reply_source(cursor, ticket_id)
        changed = dict(original, source_conversation_id="other-thread")
        with patch.object(actions.repo, "reply_source", side_effect=[original, changed]):
            with self.assertRaises(DeskError) as denied:
                actions.store_message(self.client.cookies["voc_session"].value, ticket_id,
                                      "reply", "추가 질문", request_key)
        self.assertEqual(denied.exception.code, "REPLY_ROUTE_CHANGED")
        self.cur.execute("SELECT 1 FROM ticket_message WHERE request_key=%s", (str(request_key),))
        self.assertIsNone(self.cur.fetchone())
        send.assert_not_called()

    def test_reply_uses_collected_discord_route_and_completes_only_sent_ticket(self):
        self.login()
        self.grant_conduct()
        first, _, discord, *_ = self.tickets
        self.assign_unassigned_ticket(discord)
        endpoint = f"/api/tickets/{discord}/messages"
        payload = {"message_type": "reply", "body": "회신입니다", "request_key": str(uuid4())}
        with patch("apps.tickets.delivery.send_reply", return_value="outbound-123") as send:
            sent = self.client.post(endpoint, payload, content_type="application/json")
        self.assertEqual(sent.status_code, 200, sent.text)
        self.assertEqual(sent.json()["ticket_status"], "답변완료")
        self.assertEqual(send.call_args.args[0]["source_channel_id"], "101")
        self.assertEqual(send.call_args.args[0]["source_message_id"], "1")
        untouched = self.client.get(f"/api/tickets/{first}").json()
        self.assertEqual(untouched["ticket"]["status"], "신규")
        self.cur.execute("""
            UPDATE ticket_message SET sent_at=now() - interval '71 hours'
            WHERE ticket_id=%s AND message_type='reply'
        """, (discord,))
        self.assertEqual(self.client.get(f"/api/tickets/{discord}").json()["ticket"]["status"], "답변완료")
        self.cur.execute("""
            UPDATE ticket_message SET sent_at=now() - interval '72 hours'
            WHERE ticket_id=%s AND message_type='reply'
        """, (discord,))
        closed = self.client.get(reverse("tickets:detail", args=[discord]))
        self.assertContainsHTML(closed, 'class="detail-closed"')
        self.assertNotIn('id="ticket-reply-body"', closed.text)
        self.assertNotIn('id="ticket-summary-toggle"', closed.text)
        self.assertEqual(self.client.post(reverse("tickets:summary", args=[discord])).status_code, 409)
        self.assertEqual(self.client.get(f"/api/tickets/{discord}").json()["ticket"]["status"], "해결")
        rejected = self.client.post(endpoint, {**payload, "request_key": str(uuid4())}, content_type="application/json")
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.cur.execute("DELETE FROM ticket_message WHERE ticket_id=%s AND message_type='reply'", (discord,))
        self.cur.execute("UPDATE ticket SET status='미처리' WHERE ticket_id=%s", (discord,))

    def test_external_ticket_cannot_be_manually_completed_without_reply(self):
        self.login()
        self.grant_conduct()
        ticket = self.tickets[0]
        path = reverse("tickets:detail", args=[ticket])
        complete = reverse("tickets:complete", args=[ticket])
        self.assertNotIn("처리 완료</button>", self.client.get(path).text)
        self.assertEqual(self.client.post(complete).status_code, 403)
        self.assign_unassigned_ticket(ticket)
        self.addCleanup(self.cur.execute, "UPDATE ticket SET status='미처리' WHERE ticket_id=%s", (ticket,))
        self.addCleanup(self.cur.execute, """
            DELETE FROM ticket_event USING event_type WHERE ticket_event.event_type_id=event_type.event_type_id
              AND ticket_id=%s AND code='ticket_manually_completed'
        """, (ticket,))
        self.assertNotIn("처리 완료</button>", self.client.get(path).text)
        self.assertEqual(self.client.get(complete).status_code, 405)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.cookies.update(self.client.cookies)
        self.assertEqual(csrf_client.post(complete).status_code, 403)

        with patch("apps.tickets.delivery.send_reply") as send:
            first = self.client.post(complete + "?scope=mine")
            self.assertEqual(first.status_code, 409)
            self.assertEqual(self.client.post(complete).status_code, 409)
            send.assert_not_called()
        detail = self.client.get(path)
        self.assertNotIn('data-ticket-status="답변완료"', detail.text)
        self.assertNotIn("처리 완료</button>", detail.text)
        self.cur.execute("""
            SELECT code,actor_id::text,from_status,to_status FROM ticket_event JOIN event_type USING(event_type_id)
            WHERE ticket_id=%s AND code='ticket_manually_completed'
        """, (ticket,))
        self.assertEqual(self.cur.fetchall(), [])
        self.cur.execute("SELECT count(*) FROM ticket_message WHERE ticket_id=%s AND message_type='reply'", (ticket,))
        self.assertEqual(self.cur.fetchone()[0], 0)

    def test_recontact_decision_and_auto_close(self):
        self.login()
        self.grant_conduct()
        self.cur.execute("SELECT company_id,domain_id FROM company WHERE email_domain='qa1.test'")
        company, domain = self.cur.fetchone()
        category = str(uuid4())
        self.cur.execute("INSERT INTO category(category_id,domain_id,name) VALUES (%s,%s,'재문의 검증')", (category, domain))
        sender = "customer-" + uuid4().hex
        now = timezone.now()
        mailbox = "recontact@example.test"
        root, grant = self.gmail_connection(company, mailbox)

        def receive(thread, when, *, kind="gmail", sender_id=sender, body="고객 재문의"):
            source = str(uuid4())
            room = "101" if kind == "discord" else None
            metadata = '{}' if room else '{"label_ids":[],"to_addresses":[]}'
            account = "account" if room else mailbox
            raw = {} if room else {"payload": {"headers": [
                {"name": "Message-ID", "value": f"<{source}@example.test>"},
                {"name": "Reply-To", "value": f"{sender_id}@example.test"}]}}
            self.cur.execute("""
                INSERT INTO voc.bronze_message VALUES (%s,'tenant-1',%s,%s,%s,'test',clock_timestamp(),'{}',%s)
            """, (source, kind, account, source, json.dumps(raw)))
            self.cur.execute("""
                INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,
                    source_message_id,source_conversation_id,source_channel_id,message_kind,sender_ref,body_text,
                    body_version,occurred_at,received_at,source_metadata_json)
                VALUES (4,%s,'tenant-1',%s,%s,%s,%s,%s,'customer_inquiry',%s,%s,1,%s,clock_timestamp(),%s)
            """, (source, kind, account, source, thread, room, sender_id, body, when, metadata))
            self.cur.execute("""
                UPDATE ticket SET category_id=%s,category_status='succeeded' WHERE source_event_id=%s RETURNING ticket_id
            """, (category, source))
            ticket = str(self.cur.fetchone()[0])
            self.addCleanup(self.cur.execute, "UPDATE voc.silver_message SET message_kind='other' WHERE event_id=%s", (source,))
            return ticket, source

        original, _ = receive("recontact-a", now - timedelta(minutes=30))
        self.assign_unassigned_ticket(original)
        self.cur.execute("UPDATE ticket SET status='답변완료' WHERE ticket_id=%s", (original,))
        self.cur.execute("""
            INSERT INTO ticket_message(ticket_id,body,sender_type,message_type,delivery_status,sent_at,created_at)
            VALUES (%s,'이전 답변','staff','reply','sent',%s,%s)
        """, (original, now - timedelta(minutes=20), now - timedelta(minutes=20)))
        detail_url = reverse("tickets:detail", args=[original])
        self.assertContainsHTML(self.client.get(detail_url), "자동 종료 예정")

        recontact_body = "배송 예정일을 다시 확인해 주세요."
        incoming, source = receive("recontact-a", now - timedelta(minutes=10), body=recontact_body)
        self.cur.execute("SELECT voc.resolve_inquiry(%s,%s)", (company, incoming))
        self.assertTrue(self.cur.fetchone()[0])
        self.cur.execute("SELECT ticket_id FROM ticket_message WHERE source_event_id=%s", (source,))
        self.assertEqual(str(self.cur.fetchone()[0]), original)
        self.cur.execute("SELECT voc.resolve_inquiry(%s,%s)", (company, incoming))
        self.assertFalse(self.cur.fetchone()[0])
        # Re-applying the schema recovers older links that predate the pending marker.
        self.cur.execute("UPDATE ticket SET recontact_pending_at=NULL WHERE ticket_id=%s", (original,))
        self.cur.execute((SRC / "collector" / "ticket_recontact_schema.sql").read_text(encoding="utf-8"))
        detail = self.client.get(detail_url)
        self.assertContainsHTML(detail, f"<span data-inquiry-body-text>{recontact_body}</span>")
        self.assertNotIn("추가 문의 ·", detail.text)
        self.assertIn('data-ticket-status="재문의"', detail.text)
        number = self.client.get(f"/api/tickets/{original}").json()["ticket"]["ticket_number"]
        for status, included in (("재문의", True), ("미처리", True), ("신규", False)):
            response = self.client.get("/api/tickets", {"status": status, "search_by": "id", "q": f"#{number}"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(original in {row["ticket_uuid"] for row in response.json()["items"]}, included)

        from apps.tickets.delivery import DeliveryError

        with patch("apps.tickets.delivery.send_reply", side_effect=DeliveryError("failed")):
            failed = self.client.post(f"/api/tickets/{original}/messages",
                {"message_type": "reply", "body": "실패한 답변", "request_key": str(uuid4())}, content_type="application/json")
        self.assertEqual(failed.status_code, 200, failed.text)
        self.assertEqual(failed.json()["ticket_status"], "재문의")
        self.assertNotIn("자동 종료 예정", detail.text)

        review, manual_source = receive("recontact-b", now - timedelta(minutes=5))
        self.cur.execute("SELECT voc.resolve_inquiry(%s,%s)", (company, review))
        self.assertTrue(self.cur.fetchone()[0])
        decision = f"/api/tickets/{review}/inquiry-decision"
        payload = {"decision": "link", "target_id": original}
        self.assertEqual(self.client.post(decision, payload, content_type="application/json").status_code, 403)
        self.assign_unassigned_ticket(review)
        review_page = self.client.get(reverse("tickets:detail", args=[review]))
        self.assertContainsHTML(review_page, "고객 문의 이력")
        self.assertNotIn("재문의 연결 검토", review_page.text)
        self.assertEqual(review_page.text.count(f'data-detail-dialog="history-preview-{original}"'), 1)
        self.assertEqual(review_page.text.count(f'data-detail-dialog="history-confirm-{original}"'), 1)
        self.assertContainsHTML(review_page, "연결하시겠습니까?")
        self.assertIn('data-status="신규"', review_page.text)
        blocked = self.client.post(f"/api/tickets/{review}/messages",
            {"message_type": "reply", "body": "검토 중 답변", "request_key": str(uuid4())}, content_type="application/json")
        self.assertEqual(blocked.status_code, 409)
        for _ in range(2):
            self.assertEqual(self.client.post(decision, payload, content_type="application/json").status_code, 200)
        with patch("apps.tickets.delivery.send_reply", return_value="recontact-outbound") as send:
            reply = self.client.post(f"/api/tickets/{original}/messages",
                {"message_type": "reply", "body": "새 답변", "request_key": str(uuid4())}, content_type="application/json")
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(str(send.call_args.args[0]["source_event_id"]), manual_source)
        self.assertEqual(reply.json()["ticket_status"], "답변완료")

        self.cur.execute("UPDATE ticket_message SET sent_at=%s WHERE ticket_id=%s AND message_type='reply'",
                         (now - timedelta(hours=73), original))
        late, _ = receive("recontact-b", now - timedelta(hours=2))
        self.cur.execute("SELECT voc.resolve_inquiry(%s,%s)", (company, late))
        self.cur.execute("SELECT inquiry_state,inquiry_late FROM ticket WHERE ticket_id=%s", (late,))
        self.assertEqual(self.cur.fetchone(), ("review", True))
        new, _ = receive("recontact-b", now - timedelta(minutes=1))
        self.cur.execute("SELECT voc.resolve_inquiry(%s,%s)", (company, new))
        self.cur.execute("SELECT inquiry_state,previous_ticket_id FROM ticket WHERE ticket_id=%s", (new,))
        state, previous = self.cur.fetchone()
        self.assertEqual((state, str(previous)), ("standalone", original))
        self.assertEqual(self.client.get(f"/api/tickets/{original}").json()["ticket"]["status"], "해결")
        closed_history = self.client.get(reverse("tickets:detail", args=[new]))
        self.assertIn(f'data-detail-dialog="history-preview-{original}"', closed_history.text)
        self.assertIn('data-status="해결"', closed_history.text)
        self.assertNotIn(f'data-detail-dialog="history-confirm-{original}"', closed_history.text)

        # The selected historical ticket closes only after the provider acknowledges its notice.
        destination, _ = receive("merge-destination", now, sender_id=sender + "-merge")
        other, other_original = receive("merge-source", now, sender_id=sender + "-merge")
        self.assign_unassigned_ticket(destination)
        with patch("apps.tickets.delivery.send_reply", return_value="merge-destination-answered"):
            answered = self.client.post(f"/api/tickets/{destination}/messages",
                {"message_type": "reply", "body": "현재 티켓의 이전 답변", "request_key": str(uuid4())},
                content_type="application/json")
        self.assertEqual(answered.json()["ticket_status"], "답변완료")
        merge_endpoint = f"/api/tickets/{destination}/inquiry-decision"
        merge_payload = {"decision": "merge", "target_id": other}
        self.cur.execute("SELECT ticket_number FROM ticket WHERE ticket_id=%s", (destination,))
        destination_number = self.cur.fetchone()[0]
        self.cur.execute("SELECT ticket_number FROM ticket WHERE ticket_id=%s", (other,))
        other_number = self.cur.fetchone()[0]
        expected_notice = f"이 문의는 #{destination_number}에서 답변드리겠습니다."
        from apps.tickets import gmail_oauth
        with patch("apps.tickets.delivery.send_reply") as provider:
            disabled = self.client.post(merge_endpoint, merge_payload, content_type="application/json")
            self.assertEqual(disabled.status_code, 409)
            self.assertEqual(disabled.json()["detail"]["code"], "GMAIL_NOTICE_UNAVAILABLE")
            provider.assert_not_called()
        gmail_oauth.save(root, {**grant, "allow_link_notices": True})
        with patch("apps.tickets.delivery.send_reply", side_effect=DeliveryError("failed")):
            failure = self.client.post(merge_endpoint, merge_payload, content_type="application/json")
        self.assertEqual(failure.status_code, 502)
        self.assertNotEqual(self.client.get(f"/api/tickets/{other}").json()["ticket"]["status"], "해결")
        with patch("apps.tickets.delivery.send_reply", return_value="merge-proof") as provider:
            for _ in range(2):
                response = self.client.post(merge_endpoint, merge_payload, content_type="application/json")
                self.assertEqual(response.status_code, 200, response.text)
            provider.assert_called_once()
            route, body = provider.call_args.args
        self.assertEqual(str(route["source_event_id"]), other_original)
        self.assertEqual(body, expected_notice)
        other_detail = self.client.get(f"/api/tickets/{other}").json()
        self.assertEqual(other_detail["ticket"]["status"], "해결")
        self.assertIn(expected_notice, [row["body"] for row in other_detail["messages"]])
        logged = f"#{other_number}가 연결되었습니다."
        dest_detail = self.client.get(f"/api/tickets/{destination}").json()
        self.assertEqual(dest_detail["ticket"]["status"], "재문의")
        self.assertIn(logged, [row["body"] for row in dest_detail["memos"]])
        self.assertNotIn(logged, [row["body"] for row in dest_detail["messages"]])
        dest_page = self.client.get(reverse("tickets:detail", args=[destination]))
        self.assertEqual(dest_page.text.count(f'data-detail-dialog="history-preview-{other}"'), 2)
        self.assertNotIn(f'data-detail-dialog="history-confirm-{other}"', dest_page.text)
        other_page = self.client.get(reverse("tickets:detail", args=[other]))
        self.assertIn("에서 답변드리겠습니다.", other_page.text)
        self.assertIn(f'data-detail-dialog="history-preview-{destination}"', other_page.text)
        self.assertIn("티켓으로 이동", other_page.text)
        self.assertIn(f'data-detail-dialog="history-confirm-{destination}"', other_page.text)
        self.assertIn("현재 티켓이 종료되었습니다.", other_page.text)

        after_link, _ = receive("merge-source", timezone.now() + timedelta(seconds=1), sender_id=sender + "-merge")
        self.cur.execute("SELECT voc.resolve_inquiry(%s,%s)", (company, after_link))
        self.cur.execute("SELECT inquiry_state,previous_ticket_id FROM ticket WHERE ticket_id=%s", (after_link,))
        after_state, previous = self.cur.fetchone()
        self.assertEqual((after_state, str(previous)), ("standalone", other))

        unsure, _ = receive("merge-unknown", timezone.now(), sender_id=sender + "-merge")
        unsure_payload = {"decision": "merge", "target_id": unsure}
        with patch("apps.tickets.delivery.send_reply", side_effect=DeliveryError("unknown")) as provider:
            for _ in range(2):
                outcome = self.client.post(merge_endpoint, unsure_payload, content_type="application/json")
                self.assertEqual(outcome.status_code, 409)
                self.assertEqual(outcome.json()["detail"]["code"], "DELIVERY_UNCERTAIN")
            provider.assert_called_once()
        self.assertNotEqual(self.client.get(f"/api/tickets/{unsure}").json()["ticket"]["status"], "해결")


    def reply_fixture(self):
        from threading import current_thread
        from apps.tickets import actions, reply_grants

        self.login()
        self.grant_conduct()
        ticket = self.tickets[0]
        self.assign_unassigned_ticket(ticket)
        token = self.client.cookies["voc_session"].value
        self.cur.execute("SELECT status FROM ticket WHERE ticket_id=%s", (ticket,))
        self.addCleanup(self.cur.execute, "UPDATE ticket SET status=%s WHERE ticket_id=%s",
                        (self.cur.fetchone()[0], ticket))
        keys = []
        self.addCleanup(lambda: self.cur.execute("DELETE FROM ticket_message WHERE request_key=ANY(%s::uuid[])", (keys,)))

        def send(key, *, via_mcp=False, **kwargs):
            keys.append(str(key))
            if via_mcp:
                # Simulate two web workers with different rollout settings during the race.
                worker = current_thread()
                with patch.object(reply_grants, "configured_provider",
                                  side_effect=lambda _: "gmail" if current_thread() is worker else None), \
                        patch.object(reply_grants, "build_grant", return_value=object()):
                    return actions.store_message(token, ticket, "reply", "발송 경합 검증", key, **kwargs)["message"]
            return actions.store_message(token, ticket, "reply", "발송 경합 검증", key, **kwargs)["message"]
        return send

    @patch("apps.tickets.delivery.send_reply")
    def test_reply_mcp_and_direct_race_and_late_result(self, direct):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from django.db import connection
        from apps.tickets import action_repository as repo, delivery

        send = self.reply_fixture()
        started, release = Event(), Event()
        key = uuid4()

        def slow_reply(*args, **kwargs):
            started.set()
            if not release.wait(10):
                raise TimeoutError()
            return "accepted-once"

        def first():
            try:
                return send(key, via_mcp=True)
            finally:
                connection.close()

        with patch.object(delivery, "send_gmail_mcp_reply", side_effect=slow_reply) as mcp, ThreadPoolExecutor(1) as pool:
            pending = pool.submit(first)
            try:
                self.assertTrue(started.wait(10))
                self.assertEqual(send(key)["delivery_status"], "sending")
                with self.assertRaises(DeskError) as denied:
                    send(uuid4())
                self.assertEqual(denied.exception.code, "DELIVERY_UNCERTAIN")
            finally:
                release.set()
            result = pending.result(timeout=10)
            self.assertEqual(send(key), result)
            self.assertEqual((result["delivery_route"], result["provider_message_id"]), ("gmail_mcp", "accepted-once"))
            with self.assertRaises(DeskError) as duplicate:
                send(uuid4())
            self.assertEqual(duplicate.exception.code, "REPLY_ALREADY_SENT")
            with connection.cursor() as cursor:
                self.assertIsNone(repo.record_reply_result(cursor, result["ticket_id"], result["ticket_message_id"],
                                                          "gmail_mcp", delivery.ReplyResult("unknown"), None))
            self.assertEqual(send(key), result)
            mcp.assert_called_once()
        direct.assert_not_called()

    @patch("apps.tickets.delivery.send_gmail_mcp_reply")
    @patch("apps.tickets.delivery.send_reply")
    def test_reply_explicit_retry_once_and_cross_route_replay(self, direct, mcp):
        from apps.tickets.delivery import DeliveryError

        send = self.reply_fixture()
        direct.side_effect = [DeliveryError("failed"), "direct-1"]
        failed = send(uuid4())
        self.assertEqual(failed["delivery_status"], "failed")
        retry = failed["ticket_message_id"]
        with self.assertRaises(DeskError):
            send(uuid4(), retry_message=retry, via_mcp=True)
        key = uuid4()
        sent = send(key, retry_message=retry)
        self.assertEqual(send(key, via_mcp=True), sent)
        self.assertEqual((sent["delivery_status"], sent["delivery_route"]), ("sent", "gmail_direct"))
        with self.assertRaises(DeskError) as stale:
            send(uuid4(), retry_message=retry)
        self.assertEqual(stale.exception.code, "INVALID_RETRY_MESSAGE")
        with self.assertRaises(DeskError) as duplicate:
            send(uuid4(), via_mcp=True)
        self.assertEqual(duplicate.exception.code, "REPLY_ALREADY_SENT")
        self.cur.execute("""SELECT delivery_started_at <= delivery_recorded_at, retry_of_message_id::text
                            FROM ticket_message WHERE request_key=%s""", (str(key),))
        self.assertEqual(self.cur.fetchone(), (True, str(retry)))
        self.assertEqual(direct.call_count, 2)
        mcp.assert_not_called()

    @patch("apps.tickets.delivery.send_gmail_mcp_reply")
    @patch("apps.tickets.delivery.send_reply", side_effect=TimeoutError)
    def test_reply_timeout_blocks_retry_and_other_route(self, direct, mcp):
        send = self.reply_fixture()
        key = uuid4()
        result = send(key)
        self.assertEqual(result["delivery_status"], "unknown")
        self.assertEqual(send(key, via_mcp=True), result)
        with self.assertRaises(DeskError):
            send(uuid4(), retry_message=result["ticket_message_id"])
        with self.assertRaises(DeskError) as denied:
            send(uuid4(), via_mcp=True)
        self.assertEqual(denied.exception.code, "DELIVERY_UNCERTAIN")
        direct.assert_called_once()
        mcp.assert_not_called()

    @patch("apps.tickets.delivery.send_gmail_mcp_reply", return_value="mcp-2")
    @patch("apps.tickets.delivery.send_reply", return_value="direct-1")
    def test_cross_route_duplicate_compares_attachments(self, direct, mcp):
        send = self.reply_fixture()
        file = dict(filename="test.txt", content_type="text/plain", content="YWJj")
        send(uuid4(), files=[file])
        with self.assertRaises(DeskError) as blocked:
            send(uuid4(), files=[file], via_mcp=True)
        self.assertEqual(blocked.exception.code, "REPLY_ALREADY_SENT")
        result = send(uuid4(), files=[dict(file, content="ZGVm")], via_mcp=True)
        self.assertEqual(result["provider_message_id"], "mcp-2")
        direct.assert_called_once()
        mcp.assert_called_once()

    def configure_reply(self, company, provider, connection, **account):
        from apps.tickets import reply_grants

        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(reply_grants, "SECRET_DIR", root))
        self.enterContext(patch.dict(os.environ, VOC_MCP_REPLY_PROVIDERS=provider))
        path = root / f"{company}.json"
        path.write_text(json.dumps({"company_id": str(company), provider: {connection: account}}), encoding="utf-8")
        return path

    @patch("apps.tickets.delivery.send_reply")
    def test_missing_reply_binding_blocks_direct_and_replay(self, direct):
        from apps.tickets import reply_grants

        send = self.reply_fixture()
        key = uuid4()
        with patch.dict(os.environ, VOC_MCP_REPLY_PROVIDERS="gmail"), TemporaryDirectory() as folder, \
                patch.object(reply_grants, "SECRET_DIR", Path(folder)):
            failed = send(key)
            self.assertEqual((failed["delivery_route"], failed["delivery_status"]), ("gmail_mcp", "failed"))
            with patch.object(reply_grants, "build_grant") as resolve:
                self.assertEqual(send(key), failed)
                resolve.assert_not_called()
        direct.assert_not_called()

    def assert_mcp_delivery(self, ticket, event, key, route, body, external_id):
        # Read from the independent fixture connection after the replay, not the API response.
        self.cur.execute("""
            SELECT t.status, m.staff_user_id::text, m.sender_type, m.message_type, m.body,
                   m.delivery_route, m.delivery_status, m.provider_message_id,
                   m.delivery_started_at <= m.delivery_recorded_at AND m.sent_at IS NOT NULL
            FROM ticket t JOIN ticket_message m ON m.ticket_id=t.ticket_id
            WHERE t.ticket_id=%s AND m.reply_source_event_id=%s AND m.request_key=%s
        """, (ticket, event, str(key)))
        self.assertEqual(self.cur.fetchall(), [
            ("답변완료", str(self.employees[0]), "staff", "reply", body, route, "sent", external_id, True),
        ])

    @tag("collector")
    @patch("apps.tickets.delivery.send_reply")
    def test_notion_first_gmail(self, direct):
        import asyncio
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from mcp.server import MCPServer
        from mcp.types import ToolAnnotations
        from collector import mcp_client
        from collector import events, mcp_gmail, mcp_notion
        from collector.spool import CaptureStore
        from collector.mcp_source import configured_source
        from apps.tickets import actions, delivery, gmail_oauth, gmail_reply

        self.login()
        self.grant_conduct()
        self.cur.execute((SRC / "collector" / "mcp_schema.sql").read_text(encoding="utf-8"))
        self.cur.execute("SELECT company_id FROM company WHERE email_domain='qa1.test'")
        company = str(self.cur.fetchone()[0])
        settings, = json.loads((SRC / "collector" / "mcp-notion.example.json").read_text(encoding="utf-8"))
        settings.pop("oauth_file")
        source = configured_source(dict(settings, company="tenant-1"))
        mailbox, recipient = "mcp@example.test", "customer@example.test"
        row = {"url": "https://www.notion.so/" + uuid4().hex, "문의자": "테스트 고객",
               "문의 내용": "배송 문의", "문의 제목": "배송", "이메일": "before@example.test",
               "수정 시각": "2026-06-01T10:00:00Z", "생성 시각": "2026-06-01T10:00:00Z"}
        store = CaptureStore(SRC, self.dsn)

        async def form_pages(*args):
            yield [row]

        def collect_form():
            with patch.object(mcp_notion, "view_pages", form_pages):
                return asyncio.run(mcp_notion.sync_notion(source, store, None))

        event, = collect_form().events
        page = event["context"]["external_id"]
        self.assertEqual(event["context"]["notion_form"]["submitted_email"], row["이메일"])
        root, credentials = self.gmail_connection(company, mailbox)
        credentials["scopes"].append(gmail_reply.EMAIL_SCOPE)
        gmail_oauth.save(root, credentials)
        path = self.configure_reply(company, "notion_gmail", source.connection, source_company_id=source.company,
                                    stream_id=source.stream, mailbox=mailbox)
        data = json.loads(path.read_text())
        data["gmail"] = {mailbox: dict(source_company_id=source.company)}
        path.write_text(json.dumps(data))
        self.cur.execute("""INSERT INTO channel(company_id,type,name) VALUES (%s,'mcp','Notion') RETURNING channel_id""",
                         (company,))
        channel = self.cur.fetchone()[0]
        self.cur.execute("""INSERT INTO voc.ticket_source_connection VALUES (%s,'mcp',%s,%s,%s,%s)""",
                         (source.company, source.connection, source.stream, company, channel))
        self.addCleanup(self.cur.execute, "DELETE FROM voc.ticket_source_connection WHERE channel_id=%s", (channel,))
        self.cur.execute("""INSERT INTO voc.bronze_message VALUES
            (%s,%s,'mcp',%s,%s,'mcp_tool',clock_timestamp(),%s,%s)""",
            (event["event_id"], source.company, source.connection, event["source_message_id"],
             json.dumps(event["context"]), json.dumps(row)))
        self.cur.execute("""INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,
            source_channel_type,source_connection_id,source_message_id,source_conversation_id,source_channel_id,
            message_kind,sender_ref,body_text,body_version,received_at,source_metadata_json)
            VALUES (4,%s,%s,'mcp',%s,%s,%s,%s,'customer_inquiry',%s,'배송 문의',1,clock_timestamp(),'{}')
        """, (event["event_id"], source.company, source.connection, event["source_message_id"], page,
              source.stream, event["context"]["mapped"]["sender"]))
        self.addCleanup(self.cur.execute, "UPDATE voc.silver_message SET message_kind='other' WHERE event_id=%s",
                        (event["event_id"],))
        self.cur.execute("SELECT ticket_id FROM ticket WHERE source_event_id=%s", (event["event_id"],))
        ticket = self.cur.fetchone()[0]
        self.assign_unassigned_ticket(ticket)

        server = MCPServer("gmail-offline")
        writes = []

        @server.tool(annotations=ToolAnnotations(read_only_hint=False), structured_output=True)
        def send_message(to: list[str], subject: str, body: str) -> dict[str, str]:
            writes.append((to, subject, body))
            return dict(id="new-1", threadId="thread-1")

        replies = []

        @server.tool(annotations=ToolAnnotations(read_only_hint=False), structured_output=True)
        def reply(messageId: str, body: str, replyAll: bool) -> dict[str, str]:
            replies.append((messageId, body, replyAll))
            return dict(id="sent-2", threadId="thread-1")

        def send(key, address=recipient, original=event["event_id"]):
            return actions.store_message(self.client.cookies["voc_session"].value, ticket, "reply", "배송 확인",
                                         key, expected_source=original, expected_recipient=address
                                         )["message"]["delivery_status"]

        def submit(value):
            row["이메일"] = value
            self.assertEqual(collect_form().new, 0)

        profile = {"email": mailbox, "email_verified": True}
        with patch.object(mcp_client, "streamable_http_client", return_value=server) as transport, \
                patch.object(delivery, "gmail_access_token", return_value="fake-token"), \
                patch.object(delivery, "request_json", return_value=profile):
            for invalid in (None, "", "x@localhost", "a@b.test,c@d.test", "a@b.test\r\nCc:x@y.test"):
                submit(invalid)
                with self.assertRaises(DeskError):
                    send(uuid4(), invalid)
            submit(recipient)
            with self.assertRaises(DeskError):
                send(uuid4(), "other@example.test")
            detail_url = reverse("tickets:detail", args=[ticket])
            self.assertIn(f'name="gmail_recipient" value="{recipient}"', self.client.get(detail_url).text)

            def change_address(*args, **kwargs):
                submit("changed@example.test")
                return profile

            with patch.object(delivery, "request_json", side_effect=change_address):
                self.assertEqual(send(uuid4()), "failed")
            submit(recipient)
            transport.assert_not_called()
            key = uuid4()
            self.assertEqual(send(key), "sent")
            self.assertEqual(send(key), "sent")
            with self.assertRaises(DeskError):
                send(uuid4())
            self.assertEqual(writes, [([recipient], "[Ticats] 접수하신 문의에 대한 답변입니다.", "배송 확인")])
            self.assertNotIn('name="gmail_recipient"', self.client.get(detail_url).text)
            self.assert_mcp_delivery(ticket, event["event_id"], key, "notion_gmail_send", "배송 확인", "new-1")

            # A later form edit must not move the conversation to a different customer.
            submit("changed@example.test")
            gmail_settings, = json.loads((SRC / "collector" / "mcp-gmail.example.json").read_text(encoding="utf-8"))
            gmail_settings.update(company=source.company, gmail_legacy_mailbox=mailbox,
                                  gmail_label="VOC", oauth_file=str(SRC / "offline.json"))
            with patch.object(events, "COMPANY", source.company):
                gmail = configured_source(gmail_settings)

            async def pages(*args):
                yield [{"id": "thread-1"}], True

            incoming = dict(id="inbound-2", threadId="thread-1", labelIds=[], sender=recipient,
                            plaintextBody="재문의", internalDate=str(int(timezone.now().timestamp()*1000)))
            with patch.object(mcp_gmail, "resolve_label", return_value="Label_1"), \
                 patch.object(mcp_gmail, "read_tool"), patch.object(mcp_gmail, "thread_pages", pages), \
                 patch.object(mcp_gmail, "thread_messages", return_value=[incoming]):
                self.assertEqual(asyncio.run(mcp_gmail.sync_gmail(gmail, store, None)), 1)
                self.assertEqual(asyncio.run(mcp_gmail.sync_gmail(gmail, store, None)), 0)
            self.cur.execute("""SELECT envelope FROM voc.capture_outbox
                WHERE company_id=%s AND channel='gmail' AND connection_id=%s AND source_message_id=%s""",
                (source.company, mailbox, incoming["id"]))
            captured = json.loads(self.cur.fetchone()[0])
            inbound = captured["event_id"]
            received = captured["raw"]["mcp_message"]
            self.assertEqual(received, incoming)
            headers = [{"name": "Message-ID", "value": "<rfc@example.test>"}, {"name": "From", "value": recipient}]
            captured["raw"]["payload"]["headers"] = headers
            self.cur.execute("""INSERT INTO voc.bronze_message VALUES
                (%s,%s,'gmail',%s,%s,'gmail_api',clock_timestamp(),%s,%s)""",
                (inbound, source.company, mailbox, captured["source_message_id"],
                 json.dumps(captured["context"]), json.dumps(captured["raw"])))
            self.cur.execute("""INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,
                source_channel_type,source_connection_id,source_message_id,source_conversation_id,message_kind,
                sender_ref,body_text,body_version,received_at,source_metadata_json)
                VALUES (4,%s,%s,'gmail',%s,%s,%s,'customer_inquiry',%s,%s,1,clock_timestamp(),%s)""",
                (inbound, captured["company_id"], captured["connection_id"], received["id"], received["threadId"],
                 received["sender"], received["plaintextBody"],
                 json.dumps({"label_ids": received["labelIds"], "to_addresses": []})))
            self.addCleanup(self.cur.execute, "UPDATE voc.silver_message SET message_kind='other' WHERE event_id=%s",
                            (inbound,))
            # Independent workers may replay the same confirmed inbound event simultaneously.
            ready = Barrier(2, timeout=15)

            def replay():
                with closing(psycopg2.connect(self.dsn)) as db, db, db.cursor() as cursor:
                    cursor.execute("SET LOCAL statement_timeout='15s'")
                    ready.wait()
                    cursor.execute("SELECT voc.project_ticket(%s)", (inbound,))

            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [workers.submit(replay) for _ in range(2)]
                for future in futures:
                    future.result()
            self.cur.execute("SELECT ticket_id FROM ticket_message WHERE source_event_id=%s", (inbound,))
            self.assertEqual(self.cur.fetchall(), [(ticket,)])
            self.cur.execute("SELECT ticket_id FROM ticket WHERE source_event_id=%s", (inbound,))
            self.assertIsNone(self.cur.fetchone())
            self.assertIn(f'name="gmail_source_event" value="{inbound}"', self.client.get(detail_url).text)
            for changed in ([headers[0], {"name": "From", "value": "other@example.test"}],
                            [*headers, {"name": "Reply-To", "value": "other@example.test"}]):
                self.cur.execute("UPDATE voc.bronze_message SET raw_payload_json=%s WHERE event_id=%s",
                                 (json.dumps({"payload": {"headers": changed}}), inbound))
                with self.assertRaises(DeskError):
                    send(uuid4(), original=inbound)
            self.cur.execute("UPDATE voc.bronze_message SET raw_payload_json=%s WHERE event_id=%s",
                             (json.dumps({"payload": {"headers": headers}}), inbound))
            self.cur.execute("UPDATE ticket_message SET delivery_status='failed' WHERE request_key=%s", (str(key),))
            with self.assertRaises(DeskError):
                send(uuid4(), original=inbound)
            self.cur.execute("UPDATE ticket_message SET delivery_status='sent' WHERE request_key=%s", (str(key),))
            for field in ("delivery_recipient", "provider_thread_id", "delivery_mailbox"):
                self.cur.execute(f"UPDATE ticket_message SET {field}='other' WHERE request_key=%s", (str(key),))
                with self.assertRaises(DeskError):
                    send(uuid4(), original=inbound)
                self.cur.execute("""UPDATE ticket_message SET delivery_mailbox=%s,delivery_recipient=%s,
                    provider_thread_id='thread-1' WHERE request_key=%s""", (mailbox, recipient, str(key)))
            with self.assertRaises(DeskError):
                send(uuid4())
            follow_key = uuid4()
            self.assertEqual(send(follow_key, original=inbound), "sent")
            self.assertEqual(send(follow_key, original=inbound), "sent")
            self.assertEqual(replies, [("inbound-2", "배송 확인", False)])
            self.assertEqual(len(writes), 1)
            self.cur.execute("""SELECT m.sender_type,m.message_type FROM ticket_message m
                JOIN ticket t USING(ticket_id) WHERE t.ticket_id=%s AND t.source_event_id=%s
                  AND (m.source_event_id IS NOT NULL OR m.delivery_status='sent')
                ORDER BY m.created_at""", (ticket, event["event_id"]))
            self.assertEqual(self.cur.fetchall(), [("customer", "inquiry"), ("staff", "reply")] * 2)
            self.assert_mcp_delivery(ticket, inbound, follow_key, "gmail_mcp", "배송 확인", "sent-2")
            self.cur.execute("""SELECT provider_thread_id,delivery_mailbox,delivery_recipient
                FROM ticket_message WHERE ticket_id=%s AND request_key=%s""", (ticket, str(follow_key)))
            self.assertEqual(self.cur.fetchone(), ("thread-1", mailbox, recipient))
        direct.assert_not_called()
        self.cur.execute("""SELECT provider_thread_id,delivery_mailbox,delivery_recipient
            FROM ticket_message WHERE ticket_id=%s AND request_key=%s""", (ticket, str(key)))
        self.assertEqual(self.cur.fetchone(), ("thread-1", mailbox, recipient))

    @tag("collector")
    @patch("apps.tickets.delivery.send_reply")
    def test_discord_mcp_reply_checks_registration_and_approved_message(self, direct):
        from unittest.mock import AsyncMock, Mock
        from collector import mcp_client
        from collector.discord_mcp_server import COMPANY, GUILD, PARENT, create_reply_server
        from collector.spool import CaptureStore
        from apps.tickets import actions

        self.login()
        self.grant_conduct()
        self.cur.execute((SRC / "collector" / "capture_schema.sql").read_text(encoding="utf-8"))
        self.cur.execute("SELECT company_id FROM company WHERE email_domain='qa1.test'")
        company = str(self.cur.fetchone()[0])
        self.cur.execute("""INSERT INTO voc.ticket_source_connection
            (source_company_id,source_channel_type,source_connection_id,source_channel_id,company_id,channel_id)
            SELECT %s,'discord',%s,%s,company_id,channel_id FROM channel WHERE company_id=%s AND type='discord'
        """, (COMPANY, GUILD, PARENT, company))
        self.addCleanup(self.cur.execute, "DELETE FROM voc.ticket_source_connection WHERE source_connection_id=%s",
                        (GUILD,))
        event = str(uuid4())
        context = dict(form_parent=PARENT, channel_id="801", is_thread=True, form_requester="2002",
                       form_root="810", form_title="모의 문의")
        self.cur.execute("""INSERT INTO voc.bronze_message VALUES
            (%s,%s,'discord',%s,'810','discord_history',clock_timestamp(),%s,'{}')""",
            (event, COMPANY, GUILD, json.dumps(context)))
        self.cur.execute("""INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,
            source_channel_type,source_connection_id,source_message_id,source_conversation_id,source_channel_id,
            message_kind,sender_ref,body_text,body_version,received_at,source_metadata_json)
            VALUES (4,%s,%s,'discord',%s,'810','801','801','customer_inquiry','2002','문의',1,clock_timestamp(),'{}')
        """, (event, COMPANY, GUILD))
        self.addCleanup(self.cur.execute, "UPDATE voc.silver_message SET message_kind='other' WHERE event_id=%s", (event,))
        self.cur.execute("SELECT ticket_id FROM ticket WHERE source_event_id=%s", (event,))
        ticket = self.cur.fetchone()[0]
        self.assign_unassigned_ticket(ticket)
        forms = Mock(guild_id=GUILD, parent_id=PARENT, threads={"801": ("810", "2002", None)},
                     store=CaptureStore(SRC, self.dsn))
        forms.client.user.id = 9
        http = forms.client.http = AsyncMock()
        http.get_channel.return_value = dict(id="801", type=12, guild_id=GUILD, parent_id=PARENT)
        http.get_thread_member.return_value = dict(id="801", user_id="2002")
        http.get_message.return_value = dict(id="810", channel_id="801", author={"id": "9", "bot": True})
        threads = {"801": [http.get_message.return_value]}

        async def post_reply(channel, *, params):
            messages = threads[str(channel)]
            reference = params.payload["message_reference"]
            self.assertEqual(reference["channel_id"], str(channel))
            self.assertEqual(reference["message_id"], messages[0]["id"])
            sent = dict(id="820", channel_id=str(channel), author={"id": "9"},
                        message_reference=reference, content=params.payload["content"])
            messages.append(sent)
            return sent

        http.send_message.side_effect = post_reply
        self.configure_reply(company, "discord", GUILD, source_company_id=COMPANY, parent_id=PARENT,
                             endpoint="https://bot.example.test/mcp", token="fake")

        def send(key):
            return actions.store_message(self.client.cookies["voc_session"].value, ticket, "reply", "확인했습니다",
                                         key)["message"]

        scope = (COMPANY, GUILD, PARENT, "801")
        with patch.object(mcp_client, "streamable_http_client", return_value=create_reply_server(forms, company)):
            self.assertEqual(send(uuid4())["delivery_status"], "failed")
            http.get_channel.assert_not_awaited()
            self.cur.execute("""INSERT INTO voc.discord_form_intake
                (company_id,guild_id,parent_id,thread_id,root_message_id,requester_id,category_id)
                VALUES (%s,%s,%s,%s,'810','2002','')""", scope)
            self.addCleanup(self.cur.execute, "DELETE FROM voc.discord_form_intake WHERE thread_id='801'")
            key = uuid4()
            claim = forms.store.discord_reply
            replays = []

            def claim_twice(*args):
                first = claim(*args)
                replays.append(claim(*args))
                return first

            with patch.object(forms.store, "discord_reply", side_effect=claim_twice):
                reply = send(key)
            self.assertEqual(replays, [None])
            self.assertEqual(reply["delivery_status"], "sent")
            self.assertEqual(reply["delivery_route"], "discord_mcp")
            self.assertEqual(send(key)["ticket_message_id"], reply["ticket_message_id"])
            self.assertIsNone(forms.store.discord_reply(reply["ticket_message_id"], company, scope, "810", "2002", "810"))
        direct.assert_not_called()
        http.send_message.assert_awaited_once()
        root, answer = threads["801"]
        self.assertEqual((answer["message_reference"]["message_id"], answer["content"]), (root["id"], "확인했습니다"))
        self.assert_mcp_delivery(ticket, event, key, "discord_mcp", "확인했습니다", answer["id"])
        # Even a direct call in the sending state cannot be claimed through MCP.
        self.cur.execute("""UPDATE ticket_message SET delivery_status='sending',delivery_route='discord_direct',
            delivery_started_at=NULL,delivery_recorded_at=NULL,sent_at=NULL,provider_message_id=NULL
            WHERE request_key=%s""", (str(key),))
        self.assertIsNone(forms.store.discord_reply(reply["ticket_message_id"], company, scope, "810", "2002", "810"))

    @patch("apps.tickets.delivery.send_reply")
    def test_gmail_mcp_reply_uses_pinned_message_and_never_falls_back(self, direct):
        from mcp.server import MCPServer
        from mcp.types import ToolAnnotations
        from collector import mcp_client
        from apps.tickets import actions, delivery, gmail_oauth, gmail_reply

        self.login()
        self.grant_conduct()
        self.cur.execute("SELECT company_id FROM company WHERE email_domain='qa1.test'")
        company = self.cur.fetchone()[0]
        mailbox = "mcp@example.test"
        root, credentials = self.gmail_connection(company, mailbox)
        credentials["scopes"].append(gmail_reply.EMAIL_SCOPE)
        gmail_oauth.save(root, credentials)
        self.configure_reply(company, "gmail", mailbox, source_company_id="tenant-1")
        event = str(uuid4())
        raw = {"payload": {"headers": [{"name": "Message-ID", "value": "<rfc@example.test>"}]}}
        self.cur.execute("""INSERT INTO voc.bronze_message VALUES
            (%s,'tenant-1','gmail',%s,'gmail-original','gmail_api',clock_timestamp(),'{}',%s)""",
            (event, mailbox, json.dumps(raw)))
        self.cur.execute("""INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,
            source_connection_id,source_message_id,source_conversation_id,message_kind,sender_ref,body_text,
            body_version,received_at,source_metadata_json) VALUES (4,%s,'tenant-1','gmail',%s,'gmail-original',
            'gmail-thread','customer_inquiry','customer@example.test','문의',1,clock_timestamp(),
            '{"label_ids":[],"to_addresses":[]}')""", (event, mailbox))
        self.addCleanup(self.cur.execute, "UPDATE voc.silver_message SET message_kind='other' WHERE event_id=%s", (event,))
        self.cur.execute("SELECT ticket_id FROM ticket WHERE source_event_id=%s", (event,))
        ticket = self.cur.fetchone()[0]
        self.assign_unassigned_ticket(ticket)
        server = MCPServer("gmail-offline")
        thread = [dict(id="gmail-original", threadId="gmail-thread", body="문의")]

        @server.tool(annotations=ToolAnnotations(read_only_hint=False), structured_output=True)
        def reply(messageId: str, body: str, replyAll: bool) -> dict[str, str]:
            original = next(item for item in thread if item["id"] == messageId)
            receipt = {"id": f"sent-{len(thread)}", "threadId": original["threadId"]}
            thread.append(dict(receipt, parent=messageId, body=body, replyAll=replyAll))
            return receipt if len(thread) == 2 else dict(receipt, threadId="wrong-thread")

        def send(key):
            return actions.store_message(self.client.cookies["voc_session"].value, ticket, "reply", "추가 질문",
                                         key, expected_source=event, expected_recipient="customer@example.test",
                                         require_preview=True)

        profile = {"email": "other@example.test", "email_verified": True}

        def google(url, *args, **kwargs):
            from django.db import connection
            self.assertFalse(connection.in_atomic_block)
            if url == "https://oauth2.googleapis.com/token":
                return {"scope": " ".join(credentials["scopes"]), "access_token": "fake-token"}
            self.assertEqual(url, "https://openidconnect.googleapis.com/v1/userinfo")
            self.assertEqual(kwargs["authorization"], "Bearer fake-token")
            return profile

        with patch.object(mcp_client, "streamable_http_client", return_value=server) as transport, \
                patch.object(delivery, "request_json", side_effect=google) as auth:
            denied = send(uuid4())
            self.assertEqual(denied["message"]["delivery_status"], "failed")
            transport.assert_not_called()
            profile["email"] = mailbox
            key = uuid4()
            for _ in range(2):
                self.assertEqual(send(key)["message"]["delivery_status"], "sent")
            self.assertEqual(auth.call_count, 4)
            self.assertEqual(transport.call_args.args[0], "https://gmailmcp.googleapis.com/mcp/v1")
            self.assertEqual(transport.call_args.kwargs["http_client"].headers["Authorization"], "Bearer fake-token")
            self.assertEqual(thread[1:], [dict(id="sent-1", threadId="gmail-thread", parent="gmail-original",
                                               body="추가 질문", replyAll=False)])
            self.assert_mcp_delivery(ticket, event, key, "gmail_mcp", "추가 질문", thread[1]["id"])
            self.assertEqual(send(uuid4())["message"]["delivery_status"], "unknown")
            with self.assertRaises(DeskError) as refused:
                send(uuid4())
            self.assertEqual(refused.exception.code, "DELIVERY_UNCERTAIN")
            self.assertEqual(transport.call_count, 2)
            self.assertEqual(len(thread), 3)
        direct.assert_not_called()
        self.cur.execute("""SELECT delivery_status,provider_message_id,sent_at IS NOT NULL
            FROM ticket_message WHERE ticket_id=%s AND reply_source_event_id=%s AND delivery_route='gmail_mcp'
              AND delivery_recorded_at IS NOT NULL ORDER BY created_at""", (ticket, event))
        self.assertEqual(self.cur.fetchall(), [
            ("failed", None, False), ("sent", "sent-1", True), ("unknown", None, False),
        ])

    def test_gmail_counselor_round_trip_and_uncertain_delivery(self):
        from apps.tickets import delivery, gmail_oauth, gmail_reply

        self.login()
        self.grant_conduct()
        self.cur.execute("SELECT company_id,domain_id FROM company WHERE email_domain='qa1.test'")
        company, domain = self.cur.fetchone()
        mailbox, customer = "qa-support@example.test", "qa-customer@example.test"
        root, grant = self.gmail_connection(company, mailbox)
        self.cur.execute("INSERT INTO category(domain_id,name) VALUES (%s,'회신 검증') RETURNING category_id", (domain,))
        category = self.cur.fetchone()[0]

        def receive():
            event = str(uuid4())
            raw = {"payload": {"headers": [{"name": "Message-ID", "value": f"<{event}@example.test>"},
                                           {"name": "Reply-To", "value": customer}]}}
            self.cur.execute("""INSERT INTO voc.bronze_message VALUES
                (%s,'tenant-1','gmail',%s,%s,'gmail_api',clock_timestamp(),'{"label":"VOC"}',%s)""",
                (event, mailbox, event, json.dumps(raw)))
            self.cur.execute("""INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,
                source_connection_id,source_message_id,source_conversation_id,message_kind,sender_ref,title,body_text,
                body_version,received_at,source_metadata_json) VALUES (4,%s,'tenant-1','gmail',%s,%s,'qa-thread',
                'customer_inquiry','form@example.test','문의','테스트 문의',1,clock_timestamp(),'{"label_ids":["VOC"],"to_addresses":[]}')""",
                (event, mailbox, event))
            self.cur.execute("UPDATE ticket SET category_id=%s,category_status='succeeded' WHERE source_event_id=%s RETURNING ticket_id",
                             (category, event))
            ident = str(self.cur.fetchone()[0])
            self.addCleanup(self.cur.execute, "UPDATE voc.silver_message SET message_kind='other' WHERE event_id=%s", (event,))
            return ident, event

        ticket, event = receive()
        self.assign_unassigned_ticket(ticket)
        path = reverse("tickets:detail", args=[ticket])
        action = reverse("tickets:messages", args=[ticket])
        payload = {"message_type": "reply", "body": "웹에서 회신합니다.", "request_key": str(uuid4()),
                   "gmail_source_event": event, "gmail_recipient": customer}
        gmail_reply.grant_path(root, company, mailbox, "send").unlink()
        page = self.client.get(path)
        self.assertContainsHTML(page, gmail_reply.NOT_CONNECTED)
        self.assertNotIn('name="message_type" value="reply"', page.text)
        self.assertContainsHTML(page, 'data-compose-draft="reply" disabled')
        self.assertContainsHTML(page, 'data-compose-mode="memo"')
        with patch.object(delivery, "request_json") as http:
            rejected = self.client.post(f"/api/tickets/{ticket}/messages", {**payload, "request_key": str(uuid4())},
                                        content_type="application/json")
            self.assertEqual(rejected.json()["message"]["delivery_status"], "failed")
            self.assertEqual(self.client.post(action, {"message_type": "memo", "body": "내부 확인", "request_key": str(uuid4())}).status_code, 302)
            http.assert_not_called()
        gmail_oauth.save(root, grant)
        page = self.client.get(path)
        self.assertContainsHTML(page, f'받는 사람 <strong>{customer}</strong>')
        reply_fields = re.search(r'<fieldset[^>]+data-compose-draft="reply">.*?</fieldset>', page.text, re.S)[0]
        memo_fields = re.search(r'<fieldset[^>]+data-compose-draft="memo" hidden disabled>.*?</fieldset>', page.text, re.S)[0]
        self.assertNotIn("gmail_source_event", memo_fields)
        self.assertNotIn("gmail_recipient", memo_fields)
        payload = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', reply_fields))
        self.assertEqual((payload["gmail_source_event"], payload["gmail_recipient"]), (event, customer))
        payload["body"] = "웹에서 회신합니다."
        with patch.object(delivery, "request_json", side_effect=[{"access_token": "qa"},
                          {"id": "google-reply-1", "threadId": "qa-thread"}]) as http:
            for changed in ({"gmail_source_event": str(uuid4())}, {"gmail_recipient": "other@example.test"}):
                self.assertEqual(self.client.post(action, {**payload, **changed}).status_code, 409)
            http.assert_not_called()
            for _ in range(2):
                self.assertEqual(self.client.post(action, payload).status_code, 302)
            self.assertEqual(http.call_count, 2)  # One token exchange and one Gmail send.
        self.cur.execute("SELECT delivery_status,provider_message_id,sent_at IS NOT NULL FROM ticket_message WHERE request_key=%s",
                         (payload["request_key"],))
        self.assertEqual(self.cur.fetchall(), [("sent", "google-reply-1", True)])

        followup, next_event = receive()
        self.cur.execute("SELECT voc.resolve_inquiry(%s,%s)", (company, followup))
        self.assertTrue(self.cur.fetchone()[0])
        self.cur.execute("SELECT ticket_id::text FROM ticket_message WHERE source_event_id=%s", (next_event,))
        self.assertEqual(self.cur.fetchone()[0], ticket)
        followup_page = self.client.get(path)
        fresh_fields = re.search(r'<fieldset[^>]+data-compose-draft="reply">.*?</fieldset>', followup_page.text, re.S)[0]
        new_reply = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', fresh_fields))
        self.assertEqual(new_reply["gmail_source_event"], next_event)
        new_reply["body"] = payload["body"]
        with patch.object(delivery, "request_json", side_effect=[{"access_token": "qa"}, delivery.DeliveryError("unknown")]) as http:
            self.assertEqual(self.client.post(action, {**new_reply, "gmail_source_event": event}).status_code, 409)
            self.assertEqual(self.client.post(action, new_reply).status_code, 302)
            self.assertEqual(self.client.post(action, {**new_reply, "request_key": str(uuid4())}).status_code, 409)
            self.assertEqual(http.call_count, 2)
        self.assertContainsHTML(self.client.get(path), "전송 결과 확인 필요")

    def test_gmail_failure_preserves_status_and_uses_original_headers(self):
        from apps.tickets.delivery import DeliveryError

        self.login()
        self.grant_conduct()
        ticket = self.tickets[0]
        self.assign_unassigned_ticket(ticket)
        self.cur.execute("SELECT source_event_id FROM ticket WHERE ticket_id=%s", (ticket,))
        source = self.cur.fetchone()[0]
        raw = {"payload": {"headers": [{"name": "Message-ID", "value": " <original@example.com> "},
                                      {"name": "Reply-To", "value": "customer@example.test"},
                                      {"name": "Subject", "value": "원래\r\n 제목"}]}}
        self.cur.execute("UPDATE voc.bronze_message SET raw_payload_json=%s WHERE event_id=%s", (json.dumps(raw), source))
        self.cur.execute("UPDATE voc.silver_message SET title='원래 제목' WHERE event_id=%s", (source,))
        self.addCleanup(self.cur.execute, "UPDATE voc.bronze_message SET raw_payload_json='{}' WHERE event_id=%s", (source,))
        self.addCleanup(self.cur.execute, "UPDATE voc.silver_message SET title=NULL WHERE event_id=%s", (source,))
        key = str(uuid4())
        self.addCleanup(self.cur.execute, "DELETE FROM ticket_message WHERE request_key=%s", (key,))
        with patch("apps.tickets.delivery.send_reply", side_effect=DeliveryError("failed")) as send:
            result = self.client.post(f"/api/tickets/{ticket}/messages",
                                      {"message_type": "reply", "body": "답변", "request_key": key},
                                      content_type="application/json")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["message"]["delivery_status"], "failed")
        self.assertEqual(result.json()["ticket_status"], "신규")
        route = send.call_args.args[0]
        self.assertEqual((route["source_conversation_id"], route["rfc_message_id"], route["original_subject"]),
                         ("thread", "<original@example.com>", "원래 제목"))

    def test_explicit_label_becomes_gold_on_first_successful_reply(self):
        self.login()
        self.grant_conduct()
        source = str(uuid4())
        self.cur.execute("SELECT clock_timestamp()")
        arrival = self.cur.fetchone()[0]
        self.cur.execute("""
            INSERT INTO voc.bronze_message VALUES (%s,'tenant-1','gmail','account',%s,'test',%s,'{}','{}')
        """, (source, source, arrival))
        self.cur.execute("""
            INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,
                source_message_id,source_conversation_id,message_kind,sender_ref,body_text,
                body_version,received_at,source_metadata_json)
            VALUES (4,%s,'tenant-1','gmail','account',%s,'gold-thread','customer_inquiry','gold-customer',
                '정제 입력입니다',1,%s,'{"label_ids":[],"to_addresses":[]}')
        """, (source, source, arrival))
        self.cur.execute("SELECT ticket_id,feature_snapshot_id FROM voc.feature_snapshot WHERE silver_event_id=%s", (source,))
        ticket, feature = self.cur.fetchone()
        self.addCleanup(self.cur.execute, "UPDATE voc.silver_message SET message_kind='other' WHERE event_id=%s",
                        (source,))
        self.addCleanup(self.cur.execute, "DELETE FROM ticket_message WHERE ticket_id=%s AND message_type='reply'",
                        (ticket,))
        self.addCleanup(self.cur.execute, "DELETE FROM voc.feature_snapshot_label WHERE feature_snapshot_id=%s", (feature,))
        self.assign_unassigned_ticket(ticket)
        changed = self.client.post(reverse("assignment:ticket-category", args=[ticket]),
                                   {"sentiment": "매우 부정", "feature_snapshot_id": str(feature)})
        self.assertEqual(changed.status_code, 302, changed.text)
        review = self.client.post(reverse("assignment:ticket-category", args=[ticket]),
                                  {"is_urgent": "yes", "reason": "배송 확인 필요", "feature_snapshot_id": str(feature)})
        self.assertEqual(review.status_code, 302, review.text)
        self.cur.execute("""
            SELECT r.is_urgent,r.sentiment,e.transfer_reason
            FROM voc.counselor_review r JOIN ticket_event e ON e.ticket_event_id::text=r.evidence_ref
            WHERE r.feature_snapshot_id=%s
        """, (feature,))
        self.assertEqual(self.cur.fetchall(), [(True, None, "배송 확인 필요")])
        path = f"/api/tickets/{ticket}/messages"
        payload = {"message_type": "reply", "body": "고객 답변", "request_key": str(uuid4())}
        with patch("apps.tickets.delivery.send_reply", return_value="delivery-1") as send:
            first = self.client.post(path, payload, content_type="application/json")
            retry = self.client.post(path, payload, content_type="application/json")
            self.assertEqual((first.status_code, retry.status_code), (200, 200))
            self.assertEqual(first.json(), retry.json())
            self.assertEqual(first.json()["ticket_status"], "답변완료")
        send.assert_called_once()
        self.cur.execute("""
            SELECT g.label_kind,g.sentiment_value,m.sent_at IS NOT NULL,g.evidence ? 'ticket_event_uuid',
                   m.reviewed_feature_snapshot_id
            FROM voc.feature_snapshot_label g JOIN public.ticket_message m ON m.ticket_message_id=g.completion_message_id
            WHERE g.feature_snapshot_id=%s
        """, (feature,))
        self.assertEqual(self.cur.fetchall(), [("sentiment", "부정", True, True, feature)])
        self.cur.execute("SELECT sentiment FROM ticket WHERE ticket_id=%s", (ticket,))
        self.assertEqual(self.cur.fetchone()[0], "매우 부정")

    def test_imported_csv_keeps_reply_internal_and_preserves_status(self):
        self.login()
        self.grant_conduct()
        self.cur.execute("""
            INSERT INTO ticket(company_id,domain_id,channel_id,customer_id,title,
                               created_at,updated_at,csv_import_kind)
            SELECT company_id,domain_id,channel_id,customer_id,'기존 상담 이력',
                   now(),now(),'migration' FROM ticket WHERE ticket_id=%s RETURNING ticket_id,ticket_number,company_id
        """, (self.tickets[0],))
        ticket, number, company = self.cur.fetchone()
        self.cur.execute("SELECT last_number FROM voc.ticket_number_counter WHERE company_id=%s", (company,))
        self.assertEqual(number, f'{self.cur.fetchone()[0]:08}')
        self.addCleanup(self.cur.execute, "DELETE FROM ticket WHERE ticket_id=%s", (ticket,))
        self.addCleanup(self.cur.execute, "DELETE FROM ticket_message WHERE ticket_id=%s", (ticket,))
        self.assign_unassigned_ticket(ticket)
        detail = self.client.get(reverse("tickets:detail", args=[ticket]))
        self.assertContainsHTML(detail, "팔로업 등록")
        self.assertNotIn(reverse("tickets:complete", args=[ticket]), detail.text)
        key = str(uuid4())
        with patch("apps.tickets.delivery.send_reply") as send:
            result = self.client.post(f"/api/tickets/{ticket}/messages",
                                      {"message_type": "reply", "body": "내부 처리 결과", "request_key": key},
                                      content_type="application/json")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["message"]["delivery_status"], "internal_only")
        self.assertEqual(result.json()["ticket_status"], "신규")
        send.assert_not_called()

    def test_transfer_and_review_reach_only_the_recipient(self):
        self.login()
        self.grant_conduct()
        ticket, recipient = self.tickets[0], str(uuid4())
        self.cur.execute("SELECT company_id,password_hash FROM staff_user WHERE staff_user_id=%s",
                         (self.employees[0],))
        company, password_hash = self.cur.fetchone()
        self.cur.execute("INSERT INTO team(company_id,name) VALUES (%s,'이관 검증팀') RETURNING team_id",
                         (company,))
        recipient_team = str(self.cur.fetchone()[0])
        self.addCleanup(self.cur.execute, "DELETE FROM team WHERE team_id=%s", (recipient_team,))
        self.cur.execute("""INSERT INTO staff_user(staff_user_id,company_id,email,password_hash,team_id)
                         VALUES (%s,%s,'receiver@qa1.test',%s,%s)""", (recipient, company, password_hash, self.team))
        self.cur.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM permission WHERE code IN "
                         "('ticket.read','ticket.read.all','ticket.handle')", (recipient,))
        self.cur.execute("INSERT INTO ticket_review_channel (company_id,name) VALUES (%s,'배송 검토') "
                         "RETURNING review_channel_id", (company,))
        channel = str(self.cur.fetchone()[0])
        self.cur.execute("INSERT INTO ticket_review_channel_member VALUES (%s,%s,%s)", (company, channel, recipient))
        self.addCleanup(self.cur.execute, "DELETE FROM staff_user WHERE staff_user_id=%s", (recipient,))
        self.addCleanup(self.cur.execute, "UPDATE ticket SET assignee_id=NULL,assigned_team_id=%s WHERE ticket_id=%s",
                        (self.team, ticket))
        self.addCleanup(self.cur.execute, "DELETE FROM ticket_review_channel WHERE review_channel_id=%s", (channel,))
        self.addCleanup(self.cur.execute, "DELETE FROM collab_request WHERE ticket_id=%s AND recipient_id=%s",
                        (ticket, recipient))
        self.addCleanup(self.cur.execute, "DELETE FROM collab_request_attachment WHERE collab_request_id IN "
                        "(SELECT collab_request_id FROM collab_request WHERE ticket_id=%s AND recipient_id=%s)",
                        (ticket, recipient))
        self.addCleanup(self.cur.execute, "DELETE FROM ticket_event WHERE ticket_id=%s AND recipient_id=%s",
                        (ticket, recipient))
        self.cur.execute("UPDATE ticket SET assignee_id=%s WHERE ticket_id=%s", (self.employees[0], ticket))

        options = self.client.get(f"/api/tickets/{ticket}/collaboration-options").json()
        self.assertEqual(options["transfer_recipients"][0]["staff_user_uuid"], recipient)
        transfer = self.client.post(f"/api/tickets/{ticket}/transfer",
                                    {"recipient_uuid": recipient, "reason": "배송 재확인", "attached_reply": "초안"},
                                    content_type="application/json")
        self.assertEqual(transfer.status_code, 201, transfer.text)
        self.assertEqual(transfer.json()["status"], "pending")
        transfer_request = transfer.json()["transfer_request_uuid"]
        accept_url = reverse("tickets:accept-transfer", args=[ticket, transfer_request])
        self.assertEqual(self.client.post(accept_url).status_code, 404)
        duplicate = self.client.post(f"/api/tickets/{ticket}/transfer",
                                     {"recipient_uuid": recipient, "reason": "한 번 더 요청"},
                                     content_type="application/json")
        self.assertEqual(duplicate.status_code, 409)
        review = self.client.post(f"/api/tickets/{ticket}/review-requests",
                                  {"review_channel_uuid": channel, "memo": "검토해 주세요",
                                   "attachment": {"content_type": "text/plain", "content": "확인 자료"}},
                                  content_type="application/json")
        self.assertEqual(review.status_code, 201, review.text)
        image = "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
        image_review = self.client.post(f"/api/tickets/{ticket}/review-requests",
                                        {"review_channel_uuid": channel, "memo": "이미지 검토",
                                         "attachment": {"content_type": "image/gif", "content": image}},
                                        content_type="application/json")
        self.assertEqual(image_review.status_code, 201, image_review.text)
        attachment_url = f"/api/ticket-requests/{image_review.json()['review_request_uuid']}/attachment"
        self.assertEqual(self.client.get("/api/ticket-requests").json()["items"], [])
        self.assertEqual(self.client.get(attachment_url).status_code, 404)
        receiver = Client()
        login = receiver.post("/api/auth/login", {"email": "receiver@qa1.test", "password": "SamplePass1!"},
                              content_type="application/json")
        self.assertEqual(login.status_code, 200, login.text)
        received = receiver.get("/api/ticket-requests").json()["items"]
        self.assertEqual({item["kind"] for item in received}, {"transfer", "review"})
        self.assertIn(["reference.gif"], [item["attachment_names"] for item in received])
        download = receiver.get(attachment_url)
        self.assertEqual(download.content, b64decode(image))
        self.assertEqual(download.headers["Content-Type"], "image/gif")
        self.assertEqual(receiver.get(f"/api/ticket-requests/{review.json()['review_request_uuid']}/attachment")
                         .content.decode("utf-8"), "확인 자료")
        self.assertContainsHTML(receiver.get("/inbox/", {"request": image_review.json()["review_request_uuid"]}),
                                attachment_url)
        [transfer_item] = [item for item in received if item["kind"] == "transfer"]
        self.assertEqual((transfer_item["id"], transfer_item["request_status"]), (transfer_request, "pending"))
        drawer = receiver.get("/inbox/", {"request": transfer_request})
        self.assertContainsHTML(drawer, f"/tickets/{ticket}/")
        self.assertContainsHTML(drawer, 'id="request-accept"')
        self.assertContainsHTML(drawer, "수락 대기")
        detail_url = f"/tickets/{ticket}/"
        category_url = detail_url + "category/"
        self.assertContainsHTML(self.client.get(detail_url), "분석·배정 수정")
        self.assertNotIn("분석·배정 수정", receiver.get(detail_url).text)
        self.assertEqual(receiver.get(category_url).status_code, 403)
        reply_payload = {"message_type": "reply", "body": "담당 상담사 답변", "request_key": str(uuid4())}
        with patch("apps.tickets.delivery.send_reply") as send:
            self.assertEqual(receiver.post(detail_url + "messages/", reply_payload).status_code, 403)
            send.assert_not_called()
        self.assertNotIn(ticket, [item["ticket_uuid"] for item in receiver.get("/api/tickets?scope=mine").json()["items"]])
        self.assertIn(ticket, [item["ticket_uuid"] for item in self.client.get("/api/tickets?scope=mine").json()["items"]])
        self.assertEqual(receiver.post(f"/api/inbox/request/{transfer_request}/read/").status_code, 200)
        self.cur.execute("SELECT status,decided_at FROM collab_request WHERE collab_request_id=%s", (transfer_request,))
        self.assertEqual(self.cur.fetchone(), ("pending", None))

        self.cur.execute("UPDATE ticket SET assignee_id=NULL WHERE ticket_id=%s", (ticket,))
        self.assertEqual(receiver.post(accept_url).status_code, 409)
        self.cur.execute("UPDATE ticket SET assignee_id=%s WHERE ticket_id=%s", (self.employees[0], ticket))
        self.cur.execute("UPDATE staff_user SET team_id=%s WHERE staff_user_id=%s", (recipient_team, recipient))
        for _ in range(2):
            self.assertEqual(receiver.post(accept_url).status_code, 200)

        self.assertIn(ticket, [item["ticket_uuid"] for item in receiver.get("/api/tickets?scope=mine").json()["items"]])
        self.assertNotIn(ticket, [item["ticket_uuid"] for item in self.client.get("/api/tickets?scope=mine").json()["items"]])
        self.assertContainsHTML(receiver.get(detail_url), "Gmail 발송 계정 미연결")
        self.assertNotIn('name="message_type" value="reply"', receiver.get(detail_url).text)
        self.assertContainsHTML(receiver.get(detail_url), "분석·배정 수정")
        self.assertEqual(receiver.get(category_url).status_code, 200)
        self.assertEqual(self.client.post(category_url, {"category_id": str(uuid4())}).status_code, 403)
        with patch("apps.tickets.delivery.send_reply") as send:
            self.assertEqual(self.client.post(detail_url + "messages/", reply_payload).status_code, 403)
            send.assert_not_called()
        self.cur.execute("SELECT assigned_team_id::text FROM ticket WHERE ticket_id=%s", (ticket,))
        self.assertEqual(self.cur.fetchone()[0], recipient_team)
        self.cur.execute("SELECT count(*) FROM ticket_event WHERE collab_request_id=%s", (transfer_request,))
        self.assertEqual(self.cur.fetchone()[0], 1)
        accepted_drawer = receiver.get("/inbox/", {"request": transfer_request})
        self.assertContainsHTML(accepted_drawer, "수락 완료")
        self.assertEqual([(row["status_label"], row["needs_action"]) for row in accepted_drawer.context["rows"]],
                         [("수락 완료", False)])
        self.assertEqual(accepted_drawer.context["tabs"][0][2:], (1, 0))
        sent_drawer = self.client.get("/inbox/", {"tab": "sent_transfer", "request": transfer_request})
        self.assertContainsHTML(sent_drawer, "수락 완료")
        self.assertNotIn('id="request-accept"', accepted_drawer.text)

        direct_review = self.client.post(detail_url + "review-requests/", {
            "recipient_id": recipient, "memo": "개인 검토 요청",
        })
        self.assertEqual(direct_review.status_code, 302, direct_review.text)
        direct = receiver.get("/api/ticket-requests").json()["items"]
        self.assertIn("개인 검토 요청", [item["memo"] for item in direct if item["kind"] == "review"])

        self.cur.execute("UPDATE ticket SET assignee_id=%s WHERE ticket_id=%s", (self.employees[0], ticket))
        direct_transfer = self.client.post(detail_url + "transfer/", {
            "recipient_id": recipient, "reason": "즉시 이관", "attached_reply": "이전 답변",
            "reference_files": [SimpleUploadedFile("이관.pdf", b"%PDF-1.7", content_type="application/pdf")],
        })
        self.assertEqual(direct_transfer.status_code, 302, direct_transfer.text)
        self.cur.execute("SELECT assignee_id::text FROM ticket WHERE ticket_id=%s", (ticket,))
        self.assertEqual(self.cur.fetchone()[0], recipient)
        self.assertContainsHTML(receiver.get(detail_url), "즉시 이관")
        transferred = next(item for item in receiver.get("/api/ticket-requests").json()["items"] if item["memo"] == "즉시 이관")
        self.assertCountEqual(transferred["attachment_names"], ["reference.txt", "이관.pdf"])
        self.cur.execute("""
            SELECT collab_request_attachment_id FROM collab_request_attachment
            WHERE collab_request_id=%s AND original_filename='이관.pdf'
        """, (transferred["id"],))
        download_url = reverse("tickets:request-attachment-file", args=[transferred["id"], self.cur.fetchone()[0]])
        self.assertEqual(receiver.get(download_url).content, b"%PDF-1.7")
        self.assertEqual(self.client.get(download_url).status_code, 404)

    def test_recommendations_follow_saved_category(self):
        self.login()
        self.grant_conduct()
        ticket = self.tickets[2]
        self.cur.execute("SELECT company_id,domain_id,assignee_id FROM ticket WHERE ticket_id=%s", (ticket,))
        company, domain, assignee = self.cur.fetchone()
        self.addCleanup(self.cur.execute, "UPDATE ticket SET assignee_id=%s WHERE ticket_id=%s", (assignee, ticket))
        self.cur.execute("UPDATE ticket SET assignee_id=%s WHERE ticket_id=%s", (self.employees[0], ticket))
        detail_url = reverse("tickets:detail", args=[ticket])
        empty_detail = self.client.get(detail_url)
        self.assertContainsHTML(empty_detail, 'id="detail-quick-search"')
        self.assertContainsHTML(empty_detail, 'id="detail-quick-data" type="application/json">[]</script>')
        categories = []
        for name in ("제품 불량", "배송 지연"):
            self.cur.execute("INSERT INTO category(domain_id,name) VALUES (%s,%s) RETURNING category_id", (domain, name))
            category = self.cur.fetchone()[0]
            categories.append(category)
            self.cur.execute("""INSERT INTO quick_reply(company_id,domain_id,category_id,owner_id,name,body)
                             VALUES (%s,%s,%s,%s,%s,'답변 본문')""", (company, domain, category, self.employees[0], name))
        self.addCleanup(self.cur.execute, "DELETE FROM category WHERE category_id IN (%s,%s)", tuple(categories))
        self.addCleanup(self.cur.execute, "DELETE FROM quick_reply WHERE category_id IN (%s,%s)", tuple(categories))
        self.addCleanup(self.cur.execute, "UPDATE ticket SET category_id=NULL,category_status='pending' WHERE ticket_id=%s", (ticket,))
        path = f"/api/tickets/{ticket}/quick-replies"
        for category, expected in zip(categories, ("제품 불량", "배송 지연")):
            self.cur.execute("UPDATE ticket SET category_id=%s,category_status='succeeded' WHERE ticket_id=%s",
                             (category, ticket))
            result = self.client.get(path)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual([item["name"] for item in result.json()["items"]], [expected])
            detail = self.client.get(detail_url)
            self.assertContainsHTML(detail, 'id="detail-quick-search"')
            self.assertEqual({item["name"] for item in detail.context["quick_replies"]}, {"제품 불량", "배송 지연"})

    def test_self_assignment_requires_confirming_the_current_owner(self):
        self.login()
        unassigned, assigned = self.tickets[:2]
        detail = reverse("tickets:detail", args=[unassigned])
        assign_url = reverse("tickets:self-assign", args=[unassigned])
        self.assertEqual(self.client.post(assign_url, {"assignment_reason": "문의 확인"}).status_code, 403)
        self.grant_conduct()
        page = self.client.get(detail)
        self.assertContainsHTML(page, "내게 할당하시겠습니까?")
        self.assertContainsHTML(page, 'name="assignment_reason"')
        self.assertContainsHTML(page, 'maxlength="500" required')
        self.assertContainsHTML(page, "로그아웃하시겠습니까?")
        self.assertNotIn("담당자 검색", page.text)
        self.assertEqual(self.client.get(assign_url).status_code, 405)
        self.cur.execute("SELECT assignee_id,assigned_team_id,updated_at FROM ticket WHERE ticket_id=%s", (unassigned,))
        before = self.cur.fetchone()
        self.addCleanup(self.cur.execute, "UPDATE ticket SET assignee_id=%s,assigned_team_id=%s,updated_at=%s WHERE ticket_id=%s",
                        (*before, unassigned))
        self.addCleanup(self.cur.execute, """
            DELETE FROM ticket_event WHERE ticket_id=%s AND event_type_id=(
                SELECT event_type_id FROM event_type WHERE code='ticket_manually_assigned'
            )
        """, (unassigned,))
        for reason in ({}, {"assignment_reason": ""}, {"assignment_reason": " \t\n "}):
            self.assertEqual(self.client.post(assign_url, reason).status_code, 422)
        self.cur.execute("SELECT assignee_id FROM ticket WHERE ticket_id=%s", (unassigned,))
        self.assertIsNone(self.cur.fetchone()[0])
        self.assertEqual(self.client.post(assign_url, {"recipient_id": self.employees[1],
                                                      "assignment_reason": "초기 문의 대응"}).status_code, 302)
        self.assertEqual(self.client.post(assign_url, {"assignment_reason": "초기 문의 대응"}).status_code, 302)
        self.cur.execute("SELECT assignee_id::text FROM ticket WHERE ticket_id=%s", (unassigned,))
        self.assertEqual(self.cur.fetchone()[0], self.employees[0])
        self.cur.execute("""
            SELECT et.code,e.transfer_reason FROM ticket_event e JOIN event_type et USING(event_type_id)
            WHERE e.ticket_id=%s AND et.code IN ('ticket_manually_assigned','ticket_self_assignment_notice')
        """, (unassigned,))
        self.assertEqual(self.cur.fetchall(), [("ticket_manually_assigned", "초기 문의 대응")])
        self.login(company=2)
        self.assertEqual(self.client.post(reverse("tickets:self-assign", args=[assigned]),
                                          {"assignment_reason": "문의 확인"}).status_code, 403)
        self.login()
        self.cur.execute("""
            INSERT INTO staff_user(company_id,email,name,password_hash,role)
            SELECT company_id,'otherassignee@qa1.test','다른 상담사',password_hash,'agent'
            FROM staff_user WHERE staff_user_id=%s RETURNING staff_user_id
        """, (self.employees[0],))
        other = self.cur.fetchone()[0]
        self.addCleanup(self.cur.execute, "DELETE FROM staff_user WHERE staff_user_id=%s", (other,))
        self.cur.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM permission WHERE code IN ('ticket.read','ticket.read.all')", (other,))
        self.cur.execute("SELECT assignee_id,assigned_team_id,updated_at FROM ticket WHERE ticket_id=%s", (assigned,))
        assigned_before = self.cur.fetchone()
        self.addCleanup(self.cur.execute, "UPDATE ticket SET assignee_id=%s,assigned_team_id=%s,updated_at=%s WHERE ticket_id=%s",
                        (*assigned_before, assigned))
        self.addCleanup(self.cur.execute, """
            DELETE FROM ticket_event WHERE ticket_id=%s AND event_type_id IN (
                SELECT event_type_id FROM event_type WHERE code IN ('ticket_manually_assigned','ticket_self_assignment_notice')
            )
        """, (assigned,))
        self.cur.execute("UPDATE ticket SET assignee_id=%s WHERE ticket_id=%s", (other, assigned))
        assigned_url = reverse("tickets:detail", args=[assigned])
        assigned_detail = self.client.get(assigned_url)
        self.assertRegex(assigned_detail.text, r'(?s)<dd class="detail-owner">\s*<span>다른 상담사</span>\s*<button[^>]+data-detail-dialog="detail-self-assign">내게 할당</button>')
        self.assertContainsHTML(assigned_detail, f'name="expected_assignee" value="{other}"')
        self.assertContainsHTML(assigned_detail, 'type="submit" disabled>전송</button>')
        claim_url = reverse("tickets:self-assign", args=[assigned])
        self.assertEqual(self.client.post(claim_url, {"expected_assignee": str(other)}).status_code, 422)
        self.assertEqual(self.client.post(claim_url, {"assignment_reason": "고객 문의 대응"}).status_code, 409)
        self.assertEqual(self.client.post(claim_url, {"expected_assignee": str(uuid4()),
                                                      "assignment_reason": "고객 문의 대응"}).status_code, 409)
        self.assertEqual(self.client.post(claim_url, {"expected_assignee": str(other), "assignment_reason": "가" * 501}).status_code, 422)
        for _ in range(2):
            self.assertEqual(self.client.post(claim_url, {"expected_assignee": str(other),
                                                          "assignment_reason": "고객 상담을 이어서 진행"}).status_code, 302)
        self.cur.execute("SELECT assignee_id::text FROM ticket WHERE ticket_id=%s", (assigned,))
        self.assertEqual(self.cur.fetchone()[0], self.employees[0])
        self.assertContainsHTML(self.client.get(assigned_url), 'type="button" disabled>내게 할당</button>')
        alerts_url = reverse("workspace:notifications")
        receiver = Client()
        login = receiver.post("/api/auth/login", {"email": "otherassignee@qa1.test", "password": "SamplePass1!"},
                              content_type="application/json")
        self.assertEqual(login.status_code, 200, login.text)
        alerts = [item for item in receiver.get(alerts_url).json()["items"] if item["kind"] == "assignment"]
        self.assertEqual(len(alerts), 1)
        notice = alerts[0]
        self.assertEqual(notice["url"], assigned_url)
        self.assertIn("고객 상담을 이어서 진행", notice["body"])
        self.assertTrue(notice["unread"])
        self.assertFalse(any(item["kind"] == "assignment" for item in self.client.get(alerts_url).json()["items"]))
        self.assertEqual(self.client.post(notice["read_url"]).status_code, 404)
        self.assertEqual(receiver.post(notice["read_url"]).status_code, 200)
        self.assertFalse(next(item for item in receiver.get(alerts_url).json()["items"] if item["kind"] == "assignment")["unread"])

    def test_ticket_worker_wakes_on_commit_and_recovers_without_signal(self):
        from apps.semantic.management.commands.run_embedding_worker import listen, wait_for_work

        self.cur.execute((SRC / "collector/embedding_schema.sql").read_text())
        listener = listen()
        try:
            with closing(psycopg2.connect(self.dsn)) as writer, writer.cursor() as cur:
                cur.execute("SELECT voc.queue_ticket_embedding(%s)", (self.tickets[0],))
                self.assertFalse(select.select([listener], [], [], .05)[0])
                writer.commit()
                self.assertTrue(select.select([listener], [], [], 2)[0])
                wait_for_work(listener, timeout=0)
                self.assertFalse(listener.notifies)
                cur.execute("INSERT INTO voc.embedding_index_outbox(chunk_id,operation) VALUES(%s,'delete')",
                            (str(uuid4()),))
                writer.rollback()
                self.assertFalse(select.select([listener], [], [], .05)[0])
                cur.execute("INSERT INTO voc.embedding_index_outbox(chunk_id,operation) VALUES(%s,'delete')",
                            (str(uuid4()),))
                writer.commit()
                self.assertTrue(select.select([listener], [], [], 2)[0])
                wait_for_work(listener, timeout=0)
                wait_for_work(listener, timeout=.01)
                self.cur.execute("SELECT state FROM voc.embedding_item WHERE ticket_id=%s", (self.tickets[0],))
                self.assertEqual(self.cur.fetchone(), ("pending",))
        finally:
            with listener.cursor() as cur:
                cur.execute("UNLISTEN voc_embedding_work")

    @unittest.skipUnless(os.environ.get("VOC_TEST_INDEX_URL"), "Set VOC_TEST_INDEX_URL for the dense cosine integration")
    def test_semantic_tickets_policies_and_index_rebuild(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from apps.semantic import client as index, worker
        from apps.tickets import repository
        from tests.test_semantic import fixture_encoder

        self.enterContext(patch.object(index, "COLLECTION", "test_" + uuid4().hex))
        self.enterContext(override_settings(EMBEDDING_INDEX_URL=os.environ["VOC_TEST_INDEX_URL"]))
        policy_started, resume_policy = Event(), Event()
        calls = self.enterContext(fixture_encoder((policy_started, resume_policy)))
        index.prepare_index()
        self.addCleanup(index.index_request, "DELETE", allow_missing=True)
        related, current, unrelated = self.tickets[:3]
        foreign = self.tickets[-1]
        for ticket_id, new_title in ((current, "두 번 청구"), (related, "중복 승인"), (foreign, "중복 결제")):
            self.cur.execute("SELECT title FROM ticket WHERE ticket_id=%s", (ticket_id,))
            self.addCleanup(self.cur.execute, "UPDATE ticket SET title=%s WHERE ticket_id=%s",
                            (self.cur.fetchone()[0], ticket_id))
            self.cur.execute("UPDATE ticket SET title=%s WHERE ticket_id=%s", (new_title, ticket_id))

        # Include follow-ups in both retrieval paths. Staff-only text never enters the input.
        self.cur.execute("SELECT body FROM public.ticket_message WHERE ticket_id=%s AND sender_type='customer' "
                         "AND message_type='inquiry' ORDER BY created_at,ticket_message_id LIMIT 1", (current,))
        first_inquiry = self.cur.fetchone()[0]
        self.cur.execute("""INSERT INTO public.ticket_message(ticket_id,body,sender_type,message_type,created_at)
                           VALUES (%s,'메모 전용','staff','memo','2000-01-01'),
                                  (%s,'후속 질문 전용','customer','inquiry','2099-01-01')
                           RETURNING ticket_message_id""", (current, current))
        additions = [row[0] for row in self.cur]
        self.addCleanup(self.cur.execute, "DELETE FROM public.ticket_message WHERE ticket_message_id=ANY(%s::uuid[])", (additions,))
        company, title, body = worker.source_text(current, None)
        self.assertEqual((title, body), ("두 번 청구", first_inquiry + "\n후속 질문 전용"))
        self.assertEqual(repository.chunk_search_source(self.cur, company, current)["body"], title + "\n" + body)
        self.assertIsNone(repository.chunk_search_source(self.cur, str(uuid4()), current))

        self.login()
        self.grant_conduct()
        self.cur.execute("UPDATE staff_user SET role='admin' WHERE staff_user_id=%s", (self.employees[0],))
        self.addCleanup(self.cur.execute, "UPDATE staff_user SET role=NULL WHERE staff_user_id=%s", (self.employees[0],))
        self.client.post(reverse("policy:categories"), {"action": "add", "name": "테스트 규정"})
        upload = self.client.post(reverse("policy:documents"), {
            "title": "합성 규정", "category": "테스트 규정", "effective_from": "2020-01-01",
            "document": SimpleUploadedFile("규정.docx", policy_file("중복 승인 시 결제 내역을 확인한다.")),
        })
        self.assertEqual(upload.status_code, 302, upload.text)
        preview = self.client.get(upload.url)
        document = preview.context["item"]["document_id"]
        self.addCleanup(self.cur.execute, "DELETE FROM knowledge.document WHERE document_id=%s", (document,))
        self.addCleanup(self.cur.execute, "DELETE FROM knowledge.document_version WHERE document_id=%s", (document,))
        # Seed existing data as well as subsequent inserts/changes.
        self.cur.execute((SRC / "collector/embedding_schema.sql").read_text())

        def drain():
            while worker.encode_next():
                pass
            while worker.index_next():
                pass

        # Encoder and index failures stay in separate durable queues.
        with patch.object(index, "encode", side_effect=index.Unavailable("http_503")):
            self.assertTrue(worker.encode_next())
        self.cur.execute("SELECT count(*) FROM voc.embedding_item WHERE attempts=1 AND last_error='http_503' "
                         "AND lease_id IS NULL AND available_at>now()")
        self.assertEqual(self.cur.fetchone()[0], 1)
        self.cur.execute("UPDATE voc.embedding_item SET available_at=now() WHERE attempts=1")
        # A policy HTTP request can stay in flight while a separate DB session claims and commits a ticket.
        def encode_policy():
            with use_database(self.dsn):
                return worker.encode_next("policy")

        with ThreadPoolExecutor(max_workers=1) as pool:
            policy = pool.submit(encode_policy)
            try:
                self.assertTrue(policy_started.wait(5))
                self.assertTrue(worker.encode_next("ticket"))
                self.assertFalse(policy.done())
                self.cur.execute("""SELECT count(ticket_id),count(section_id)
                                    FROM voc.embedding_item WHERE state='ready'""")
                self.assertEqual(self.cur.fetchone(), (1, 0))
                self.assertEqual({call["document_type"] for call in calls}, {"ticket", "policy"})
            finally:
                resume_policy.set()
            self.assertTrue(policy.result(timeout=5))
        while worker.encode_next():
            pass
        with patch.object(index, "index_request", side_effect=index.Unavailable("http_503")):
            self.assertTrue(worker.index_next())
        self.cur.execute("SELECT count(*) FROM voc.embedding_index_outbox WHERE attempts=1 AND available_at>now()")
        self.assertEqual(self.cur.fetchone()[0], 1)
        self.cur.execute("UPDATE voc.embedding_index_outbox SET available_at=now() WHERE attempts=1")
        drain()
        # Simulate a pre-upgrade ticket and repair its metadata without encoding again.
        self.cur.execute("""SELECT chunk_id::text FROM voc.embedding_chunk JOIN voc.embedding_item USING(item_id)
                            WHERE ticket_id=%s LIMIT 1""", (current,))
        chunk = self.cur.fetchone()[0]
        fields = list(worker.TICKET_SCOPE_FIELDS)
        source = repository.chunk_search_source(self.cur, company, current)

        def scope():
            return index.index_request("POST", "/points", {
                "ids": [chunk], "with_payload": fields, "with_vector": False,
            })["result"][0]["payload"]

        self.assertEqual(scope(), {key: source[key] for key in fields})
        index.index_request("POST", "/points/payload/delete?wait=true", {"keys": fields, "points": [chunk]})
        self.assertFalse(scope())
        with patch.object(index, "encode", side_effect=AssertionError("unexpected encoding")):
            page = worker.reconcile_ticket_scope(limit=1)
            self.assertIsNotNone(page)
            while page:
                page = worker.reconcile_ticket_scope(page, limit=1)
            worker.reconcile_ticket_scope()
            self.cur.execute("SELECT chunk_id::text,operation FROM voc.embedding_index_outbox")
            self.assertEqual(self.cur.fetchall(), [(chunk, "upsert")])
            self.assertTrue(worker.index_next())
            self.assertEqual(scope(), {key: source[key] for key in fields})
            worker.reconcile_ticket_scope()
            self.assertFalse(worker.index_next())

            # A drifted point with a pending delete must not be resurrected.
            index.index_request("POST", "/points/payload?wait=true",
                                {"payload": {"created_us": 0}, "points": [chunk]})
            self.cur.execute("INSERT INTO voc.embedding_index_outbox(chunk_id,operation) VALUES(%s,'delete')",
                             (chunk,))
            worker.reconcile_ticket_scope()
            self.assertTrue(worker.index_next())
            self.assertEqual(index.index_request("POST", "/points", {"ids": [chunk]})["result"], [])
            worker.reconcile_ticket_scope()
            self.assertTrue(worker.index_next())
            self.assertEqual(scope(), {key: source[key] for key in fields})
            self.assertFalse(worker.index_next())
        self.assertTrue(any(req["mode"] == "document" for req in calls))
        result = self.client.get(reverse("tickets:similar", args=[current]))
        self.assertEqual(result.status_code, 200, result.text)
        self.assertLess(result.text.index("similar-preview-" + related), result.text.index("similar-preview-" + unrelated))
        self.assertNotIn("similar-preview-" + foreign, result.text)
        self.assertNotIn("similar-preview-" + current, result.text)
        self.assertEqual(calls[-1]["mode"], "query")
        self.assertNotIn("document_type", calls[-1])
        endpoint = reverse("tickets:similar-api", args=[current])
        self.cur.execute("""INSERT INTO ticket_message(ticket_id,staff_user_id,sender_type,message_type,body,
                                                       delivery_status,created_at)
                            VALUES (%s,%s,'staff','reply','승인 내역을 확인했습니다.','sent',now())
                            RETURNING ticket_message_id""", (related, self.employees[0]))
        self.addCleanup(self.cur.execute, "DELETE FROM ticket_message WHERE ticket_message_id=%s", self.cur.fetchone())
        ready = self.client.get(endpoint).json()
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["tickets"][0]["ticket_id"], related)
        self.assertAlmostEqual(ready["tickets"][0]["score"], 1)
        self.assertEqual(ready["tickets"][0]["reply"], "승인 내역을 확인했습니다.")

        # A future ticket can fill the entire Qdrant shortlist. The API must still find older eligible chunks.
        self.cur.execute("SELECT created_at FROM ticket WHERE ticket_id=%s", (unrelated,))
        self.addCleanup(self.cur.execute, "UPDATE ticket SET created_at=%s WHERE ticket_id=%s",
                        (self.cur.fetchone()[0], unrelated))
        self.cur.execute("UPDATE ticket SET created_at=now()+interval '1 day' WHERE ticket_id=%s", (unrelated,))
        self.cur.execute("""SELECT c.chunk_id FROM voc.embedding_chunk c JOIN voc.embedding_item i USING(item_id)
                            WHERE i.ticket_id=%s LIMIT 1""", (unrelated,))
        future_hit = str(self.cur.fetchone()[0])
        with patch.object(index, "SEARCH_GROUP_LIMIT", 1), patch.object(index, "search_index", return_value=[future_hit]):
            self.assertEqual([row["ticket_id"] for row in self.client.get(endpoint).json()["tickets"]], [related])
        api = reverse("policy:answer_question")
        self.enterContext(patch("apps.rag.counselor.service.plan_question", side_effect=lambda q: {q: "policy"}))
        expected = dict.fromkeys(("두 번", "중복 승인"), ("", ["중복 승인", "결제 내역"]))
        self.enterContext(patch("apps.skills.policy.agent.run_skill", select_policy_row(expected)))
        def ask():
            result = self.client.post(api, {"question": "두 번"})
            self.assertEqual(result.status_code, 200, result.text)
            return result.json()

        self.assertNotIn("합성 규정", [row["title"] for row in ask()["items"]])
        published = self.client.post(upload.url + "publish/")
        self.assertEqual((published.status_code, published.url), (302, reverse("policy:documents") + "?published=1"))
        result = ask()
        self.assertEqual(result["method"], "semantic")
        self.assertEqual(result["quotes"][0]["title"], "합성 규정")
        combined = self.client.post(api, {"question": "중복 승인"}).json()
        self.assertEqual((combined["method"], combined["candidate_method"]), ("semantic", "hybrid"))
        self.assertIn(combined["quotes"][0]["section_id"], [row["section_id"] for row in combined["items"]])

        # Both the original content hash and the intermediate table-only layout are
        # upgraded. Tickets, single-line clauses and already upgraded items stay ready.
        self.cur.execute("""UPDATE voc.embedding_item i SET input_hash=
                            (CASE WHEN strpos(s.body_text, ' | ')>0 THEN 'table-rows-v1:' ELSE '' END)
                            || substr(i.input_hash,length(%s)+1)
                            FROM knowledge.section s WHERE s.section_id=i.section_id
                            AND starts_with(i.input_hash,%s) RETURNING i.item_id""", (worker.POLICY_LAYOUT, worker.POLICY_LAYOUT))
        legacy = {row[0] for row in self.cur}
        self.assertTrue(legacy)
        worker.queue_revision("policy")
        self.cur.execute("SELECT item_id FROM voc.embedding_item WHERE state='pending'")
        self.assertEqual({row[0] for row in self.cur}, legacy)
        drain()
        worker.queue_revision("policy")
        self.assertFalse(worker.encode_next("policy"))

        # A pre-upgrade multi-turn ticket is queued once. Unchanged single-turn tickets stay ready.
        self.cur.execute("UPDATE voc.embedding_item SET input_hash='old' WHERE ticket_id in (%s,%s)",
                         (current, related))
        worker.queue_revision("ticket")
        self.cur.execute("SELECT ticket_id::text FROM voc.embedding_item WHERE state='pending'")
        self.assertEqual(self.cur.fetchall(), [(current,)])
        drain()
        worker.queue_revision("ticket")
        self.assertFalse(worker.encode_next("ticket"))

        def chunks_for_current():
            self.cur.execute("""SELECT c.chunk_id::text FROM voc.embedding_chunk c JOIN voc.embedding_item i
                USING(item_id) WHERE i.ticket_id=%s ORDER BY chunk_no""", (current,))
            return [r[0] for r in self.cur]

        self.assertEqual(len(chunks_for_current()), 1)
        self.cur.execute("UPDATE ticket_message SET body=%s WHERE ticket_message_id=%s",
                         ("가"*1100, additions[1]))
        drain()
        before_edit = chunks_for_current()
        self.assertGreater(len(before_edit), 2)
        self.cur.execute("UPDATE ticket_message SET body=body||'추가' WHERE ticket_message_id=%s",
                         (additions[1],))
        mark = len(calls)
        drain()
        after_edit = chunks_for_current()
        self.assertEqual(before_edit[:-1], after_edit[:-1])
        self.assertNotEqual(before_edit[-1], after_edit[-1])
        self.assertEqual(sum(len(r["items"]) for r in calls[mark:]), 1)
        self.cur.execute("DELETE FROM ticket_message WHERE ticket_message_id=%s", (additions[1],))
        drain()
        self.assertEqual(worker.source_text(current, None)[2], first_inquiry)
        self.assertEqual(len(chunks_for_current()), 1)
        self.assertFalse(index.index_request("POST", "/points", {"ids": after_edit})["result"])

        # Simulate complete loss of the disposable index. Recover from PostgreSQL without inference.
        index.index_request("DELETE")
        self.assertTrue(index.prepare_index(before_create=worker.queue_rebuild))
        self.cur.execute("SELECT count(*) FROM voc.embedding_index_outbox WHERE operation='upsert'")
        self.assertGreater(self.cur.fetchone()[0], 0)
        with patch.object(index, "encode", side_effect=AssertionError("unexpected model call")):
            while worker.index_next():
                pass
        self.assertIn("similar-preview-" + related, self.client.get(reverse("tickets:similar", args=[current])).text)
        # Continue querying the previous encoder throughout a rolling re-encode.
        with override_settings(EMBEDDING_REVISION="next", EMBEDDING_QUERY_REVISION="fixture"):
            worker.queue_revision("ticket")
            self.cur.execute("SELECT DISTINCT state FROM voc.embedding_item WHERE section_id IS NOT NULL")
            self.assertEqual(self.cur.fetchall(), [("ready",)])
            worker.queue_revision("policy")
            self.assertEqual(ask()["method"], "semantic")
            drain()
            self.cur.execute("SELECT DISTINCT model_revision FROM voc.embedding_chunk")
            self.assertEqual({row[0] for row in self.cur}, {"fixture", "next"})
            # Probe the query encoder with a cold cache after the document rebuild.
            with patch.object(index, "_queries", type(index._queries)()):
                before = len(calls)
                self.assertEqual(ask()["method"], "semantic")
                self.assertEqual(len(calls), before + 1)
                self.assertEqual(calls[-1]["mode"], "query")
                self.assertEqual(calls[-1]["revision"], "fixture")
                self.assertEqual(ask()["method"], "semantic")
                self.assertEqual(len(calls), before + 1)
                with override_settings(EMBEDDING_QUERY_REVISION="next"):
                    self.assertEqual(ask()["method"], "semantic")
                    self.assertEqual(len(calls), before + 2)
                    self.assertEqual(calls[-1]["mode"], "query")
                    self.assertEqual(calls[-1]["revision"], "next")

        self.cur.execute("UPDATE ticket SET title='이전 요청' WHERE ticket_id=%s", (related,))
        original_encode = index.encode
        def edit_during_inference(mode, texts, *, kind, ticket_scope, trace_id):
            self.assertEqual(str(ticket_scope[1]), str(related))
            self.cur.execute("UPDATE ticket SET title='보통 문의' WHERE ticket_id=%s", (related,))
            return original_encode(mode, texts, kind=kind, ticket_scope=ticket_scope, trace_id=trace_id)

        with patch.object(index, "encode", side_effect=edit_during_inference):
            self.assertTrue(worker.encode_next())
        self.cur.execute("SELECT state,encoded_generation<generation FROM voc.embedding_item WHERE ticket_id=%s", (related,))
        self.assertEqual(self.cur.fetchone(), ("pending", True))
        drain()
        self.cur.execute("SELECT DISTINCT c.model_revision FROM voc.embedding_chunk c "
                         "JOIN voc.embedding_item i USING(item_id) WHERE i.ticket_id=%s", (related,))
        self.assertEqual(self.cur.fetchall(), [("fixture",)])
        self.assertTrue(any("보통 문의" in entry["text"] for req in calls for entry in req["items"]))
        self.cur.execute("SELECT c.chunk_id::text FROM voc.embedding_chunk c JOIN voc.embedding_item i USING(item_id) "
                         "JOIN knowledge.section s USING(section_id) JOIN knowledge.document_version v USING(version_id) "
                         "WHERE v.document_id=%s", (document,))
        removed = [row[0] for row in self.cur]
        self.assertTrue(removed)
        self.cur.execute("DELETE FROM knowledge.document_version WHERE document_id=%s", (document,))
        while worker.index_next():
            pass
        self.assertNotIn("합성 규정", [row["title"] for row in ask()["items"]])
        self.assertEqual(index.index_request("POST", "/points", {"ids": removed})["result"], [])

    def test_similar_tickets_return_same_company_matches_in_preview(self):
        self.login()
        match, current, unrelated = self.tickets[:3]
        foreign = self.tickets[-1]
        identifiers = (current, match, unrelated, foreign)
        self.cur.execute("SELECT title,ticket_id FROM ticket WHERE ticket_id IN (%s,%s,%s,%s)", identifiers)
        for title, ticket in self.cur.fetchall():
            self.addCleanup(self.cur.execute, "UPDATE ticket SET title=%s WHERE ticket_id=%s", (title, ticket))
        self.cur.execute("SELECT body,ticket_message_id FROM ticket_message WHERE ticket_id=%s", (current,))
        for body, message in self.cur.fetchall():
            self.addCleanup(self.cur.execute, "UPDATE ticket_message SET body=%s WHERE ticket_message_id=%s", (body, message))
        self.cur.execute("UPDATE ticket_message SET body='구독 환불 지연' WHERE ticket_id=%s AND sender_type='customer'", (current,))
        for ticket, title in zip(identifiers, ("구독 환불 지연", "구독 환불 처리", "오배송", "구독 환불 지연 외부 고객사")):
            self.cur.execute("UPDATE ticket SET title=%s WHERE ticket_id=%s", (title, ticket))
        pending = self.client.get(reverse("tickets:similar", args=[current]))
        self.assertContainsHTML(pending, 'data-result-status="preparing"')
        self.assertContainsHTML(pending, f'id="similar-preview-{match}"')
        self.assertNotIn("유사도 ", pending.text)
        self.assertEqual(self.client.get(reverse("tickets:similar-api", args=[current])).json(),
                         {"status": "preparing", "tickets": []})
        for ticket in (current, match, foreign):
            self.cur.execute("UPDATE ticket SET embedding=%s::vector,embedding_model='kure-v1:preview' WHERE ticket_id=%s",
                             (json.dumps([1] + [0]*1023), ticket))
        results = reverse("tickets:similar", args=[current])
        response = self.client.get(results)
        self.assertContainsHTML(response, 'data-result-count="1"')
        self.assertContainsHTML(response, f'id="similar-preview-{match}"')
        self.cur.execute("SELECT ticket_number FROM ticket WHERE ticket_id=%s", (match,))
        number = self.cur.fetchone()[0]
        row = re.search(rf'data-detail-dialog="similar-preview-{match}">(.*?)</button>', response.text, re.S)[1]
        self.assertNotIn(f"#{number}", row)
        self.assertLess(row.index("detail-history-badge"), row.index("detail-history-title"))
        self.assertIn("유사도 1.000", row)
        self.assertContainsHTML(response, f'class="detail-caption detail-ticket-number">#{number}</p>')
        self.assertContainsHTML(response, "<h3>구독 환불 처리</h3>")
        self.assertContainsHTML(response, "티켓으로 이동")
        self.assertNotIn("티켓 연결", response.text)
        self.assertNotIn(f'similar-preview-{foreign}', response.text)
        self.assertEqual(self.client.get(reverse("tickets:similar", args=[foreign])).status_code, 404)
        self.cur.execute("UPDATE ticket SET title='새어휘없음' WHERE ticket_id=%s", (current,))
        self.cur.execute("UPDATE ticket_message SET body='새어휘없음' WHERE ticket_id=%s", (current,))
        refreshed = self.client.get(results)
        self.assertContainsHTML(refreshed, 'data-result-count="0"')
        self.assertContainsHTML(refreshed, 'data-result-status="preparing"')

    def test_original_gmail_attachment_is_listed_and_ticket_scoped(self):
        self.login()
        ticket, unrelated = self.tickets[:2]
        self.cur.execute("SELECT source_event_id FROM ticket WHERE ticket_id=%s", (ticket,))
        source = self.cur.fetchone()[0]
        self.cur.execute("SELECT raw_payload_json::text FROM voc.bronze_message WHERE event_id=%s", (source,))
        original = self.cur.fetchone()[0]
        self.addCleanup(self.cur.execute, "UPDATE voc.bronze_message SET raw_payload_json=%s WHERE event_id=%s",
                        (original, source))
        attachment = '{"payload":{"parts":[{"filename":"receipt.pdf","mimeType":"application/pdf","body":{"data":"JVBERi0x","size":6}}]}}'
        self.cur.execute("UPDATE voc.bronze_message SET raw_payload_json=%s WHERE event_id=%s", (attachment, source))
        self.assertContainsHTML(self.client.get(reverse("tickets:detail", args=[ticket])), "receipt.pdf")
        endpoint = reverse("tickets:original-attachment", args=[ticket, source, 0])
        preview = self.client.get(endpoint, {"preview": "1"})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.content, b"%PDF-1")
        self.assertTrue(preview.headers["Content-Disposition"].startswith("inline"))
        self.assertTrue(self.client.get(endpoint).headers["Content-Disposition"].startswith("attachment"))
        self.assertEqual(self.client.get(reverse("tickets:original-attachment", args=[unrelated, source, 0])).status_code, 404)
        self.login(company=2)
        self.assertEqual(self.client.get(endpoint).status_code, 404)

    def assign_unassigned_ticket(self, ticket):
        self.cur.execute("UPDATE ticket SET assignee_id=%s WHERE ticket_id=%s", (self.employees[0], ticket))
        self.addCleanup(self.cur.execute, "UPDATE ticket SET assignee_id=NULL WHERE ticket_id=%s", (ticket,))

    @patch("apps.tickets.summary.request_title", side_effect=TimeoutError)
    def test_handler_can_request_summary_before_assignment(self, inference):
        self.login()
        ticket = self.tickets[0]
        detail_url = reverse("tickets:detail", args=[ticket])
        endpoint = reverse("tickets:summary", args=[ticket])
        self.assertNotIn('id="ticket-summary-toggle"', self.client.get(detail_url).text)
        self.assertEqual(self.client.post(endpoint).status_code, 403)
        self.grant_conduct()
        self.assertContainsHTML(self.client.get(detail_url), 'id="ticket-summary-toggle"')
        inference.assert_not_called()
        # An unassigned case reaches inference. Model outages must not claim the ticket.
        response = self.client.post(endpoint)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"]["code"], "SUMMARY_UNAVAILABLE")
        inference.assert_called_once()
        self.cur.execute("SELECT assignee_id FROM ticket WHERE ticket_id=%s", (ticket,))
        self.assertIsNone(self.cur.fetchone()[0])

    def gmail_connection(self, company, mailbox):
        from apps.tickets import gmail_oauth, gmail_reply
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(gmail_reply, "SECRET_DIR", root))
        grant = dict(company_id=str(company), mailbox=mailbox, purpose="send", scopes=[gmail_reply.SCOPES["send"]],
                     client_id="fixture", client_secret="fixture", refresh_token="send-fixture")
        gmail_oauth.save(root, grant)
        self.cur.execute("""
            INSERT INTO voc.ticket_source_connection(source_company_id,source_channel_type,source_connection_id,
                source_channel_id,company_id,channel_id)
            SELECT 'tenant-1','gmail',%s,'',company_id,channel_id FROM channel WHERE company_id=%s AND type='gmail'
        """, (mailbox, company))
        self.addCleanup(self.cur.execute, "DELETE FROM voc.ticket_source_connection WHERE company_id=%s AND source_connection_id=%s",
                        (company, mailbox))
        return root, grant

    def grant_conduct(self):
        self.cur.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM permission WHERE code='ticket.handle' "
                         "ON CONFLICT DO NOTHING", (self.employees[0],))
        self.addCleanup(self.cur.execute, "DELETE FROM staff_permission WHERE staff_user_id=%s AND permission_id "
                        "IN (SELECT permission_id FROM permission WHERE code='ticket.handle')", (self.employees[0],))

    def assertContainsHTML(self, response, content):
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn(content, response.text)
