import os
from contextlib import closing
from datetime import datetime, timezone
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from argon2 import PasswordHasher
from django.test import Client
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from tests.database import use_database

from .repository import staff_completed_days


NOW = datetime(2026, 11, 24, 6, tzinfo=timezone.utc)
PASSWORD = "AnalyticsFixture1!"


@skipUnless(os.environ.get("VOC_ANALYTICS_TEST_DSN"), "Set VOC_ANALYTICS_TEST_DSN for PostgreSQL tests")
class AnalyticsPageTests(TestCase):
    def setUp(self):
        base_dsn = os.environ["VOC_ANALYTICS_TEST_DSN"]
        database = "analytics_test_" + uuid4().hex
        with closing(psycopg2.connect(base_dsn)) as cn, cn.cursor() as cursor:
            cn.autocommit = True
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        self.addCleanup(self.drop_database, base_dsn, database)

        dsn = make_dsn(base_dsn, dbname=database)
        cn = psycopg2.connect(dsn)
        cn.autocommit = True
        self.addCleanup(cn.close)
        self.cur = self.enterContext(cn.cursor())
        self.cur.execute("""
            CREATE TABLE company (company_id uuid PRIMARY KEY, email_domain text);
            CREATE TABLE team (team_id uuid PRIMARY KEY, company_id uuid, name text);
            CREATE TABLE staff_user (
                staff_user_id uuid PRIMARY KEY, company_id uuid, team_id uuid,
                name text, email text, password_hash text, role text
            );
            CREATE TABLE staff_session (token_hash text PRIMARY KEY, staff_user_id uuid, expires_at timestamptz);
            CREATE TABLE permission (permission_id uuid PRIMARY KEY, code text);
            CREATE TABLE staff_permission (staff_user_id uuid, permission_id uuid);
            CREATE TABLE category (category_id uuid PRIMARY KEY, domain_id uuid, name text);
            CREATE TABLE company_category_name (company_id uuid, category_id uuid, name text, PRIMARY KEY(company_id,category_id));
            CREATE TABLE ticket (
                ticket_id uuid PRIMARY KEY, company_id uuid, assigned_team_id uuid, assignee_id uuid,
                category_id uuid, domain_id uuid, status text, sentiment text, created_at timestamptz, visible boolean,
                inquiry_state text, inquiry_decided_at timestamptz, manually_closed_at timestamptz,
                agent_state text, agent_closed_at timestamptz
            );
            CREATE VIEW visible_ticket AS SELECT * FROM ticket WHERE visible;
            CREATE SCHEMA voc;
            CREATE VIEW voc.ticket_display AS
                SELECT ticket_id, CASE WHEN sentiment='매우 부정' THEN '부정' ELSE sentiment END AS sentiment
                FROM ticket;
            CREATE TABLE ticket_message (
                ticket_message_id uuid PRIMARY KEY, ticket_id uuid, staff_user_id uuid,
                sender_type text, message_type text, sent_at timestamptz,
                delivery_status text, linked_ticket_id uuid
            );
        """)
        self.company, self.other, self.team, self.other_team, self.domain, self.category = (str(uuid4()) for _ in range(6))
        for company, team, email_domain, team_name in (
            (self.company, self.team, "qa.test", "배송팀"),
            (self.other, self.other_team, "other.test", "외부팀"),
        ):
            self.cur.execute("INSERT INTO company VALUES (%s,%s)", (company, email_domain))
            self.cur.execute("INSERT INTO team VALUES (%s,%s,%s)", (team, company, team_name))
        self.admin = self.staff(self.company, self.team, "admin1@qa.test", "테스트 관리자", "admin")
        self.agent = self.staff(self.company, self.team, "agent1@qa.test", "테스트 상담사", "counselor")
        self.foreign = self.staff(self.other, self.other_team, "agent1@other.test", "외부 상담사", "counselor")
        self.cur.execute("INSERT INTO category VALUES (%s,%s,'배송 지연')", (self.category, self.domain))
        self.solved = self.ticket("2026-11-24T08:00:00+09", "부정", "답변완료", assignee=self.agent)
        self.held = self.ticket("2026-11-22T09:00:00+09", "매우 부정", "보류", assignee=self.agent)
        self.ticket("2026-11-24T13:00:00+09", None, "미처리", category=False)
        self.past = self.ticket("2026-11-17T23:59:59+09", "긍정", "답변완료", assignee=self.agent)
        self.ticket("2026-11-24T08:00:00+09", "긍정", "미처리", visible=False)
        self.ticket("2026-11-24T08:00:00+09", "긍정", "미처리", other=True, assignee=self.foreign)
        self.enterContext(use_database(dsn))
        self.enterContext(patch("apps.analytics.services.timezone.now", return_value=NOW))
        self.client = Client()

    @staticmethod
    def drop_database(dsn, database):
        with closing(psycopg2.connect(dsn)) as cn, cn.cursor() as cursor:
            cn.autocommit = True
            cursor.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))

    def staff(self, company, team, email, name, role):
        uid = str(uuid4())
        self.cur.execute("INSERT INTO staff_user VALUES (%s,%s,%s,%s,%s,%s,%s)",
                         (uid, company, team, name, email, PasswordHasher().hash(PASSWORD), role))
        return uid

    def ticket(self, created, sentiment, status, assignee=None, category=True, visible=True, other=False):
        uid = str(uuid4())
        self.cur.execute("INSERT INTO ticket(ticket_id,company_id,assigned_team_id,assignee_id,category_id,domain_id,status,sentiment,created_at,visible) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", (
            uid, self.other if other else self.company, self.other_team if other else self.team, assignee,
            self.category if category else None, self.domain, status, sentiment, created, visible,
        ))
        return uid

    def login(self, email="admin1@qa.test"):
        response = self.client.post("/api/auth/login", {"email": email, "password": PASSWORD}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)

    def events(self):
        self.cur.execute("""
            CREATE TABLE event_type (event_type_id uuid PRIMARY KEY, code text);
            CREATE TABLE ticket_event (
                ticket_event_id uuid PRIMARY KEY, ticket_id uuid, event_type_id uuid, actor_id uuid,
                recipient_id uuid, from_status text, to_status text, created_at timestamptz
            );
            CREATE TABLE collab_request (
                collab_request_id uuid PRIMARY KEY, ticket_id uuid, recipient_id uuid,
                request_type text, status text
            );
        """)
        kinds = {code: str(uuid4()) for code in ("assigned", "ticket_transfer", "answer_completed", "ticket_reply_completed")}
        for code, uid in kinds.items():
            self.cur.execute("INSERT INTO event_type VALUES (%s,%s)", (uid, code))
        for ticket, code, time in (
            (self.solved, "assigned", "2026-11-24T08:01:00+09"),
            (self.solved, "assigned", "2026-11-24T08:02:00+09"),
            (self.solved, "ticket_reply_completed", "2026-11-24T10:00:00+09"),
            (self.solved, "ticket_reply_completed", "2026-11-24T10:05:00+09"),
            (self.held, "ticket_transfer", "2026-11-22T09:01:00+09"),
            (self.past, "answer_completed", "2026-11-17T23:59:59+09"),
        ):
            complete = code in ("answer_completed", "ticket_reply_completed")
            self.cur.execute("INSERT INTO ticket_event VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                             (str(uuid4()), ticket, kinds[code], self.agent, None if complete else self.agent,
                              "미처리" if complete else None, "답변완료" if complete else None, time))
        for mode, time in (
            ("memo", "2026-11-24T08:08:00+09"),
            ("reply", None), ("reply", "2026-11-24T09:00:00+09"), ("reply", "2026-11-24T09:40:00+09"),
        ):
            self.cur.execute("INSERT INTO ticket_message VALUES (%s,%s,%s,'staff',%s,%s,'sent',NULL)",
                             (str(uuid4()), self.solved, self.agent, mode, time))
        for state in ("pending", "accepted", "declined", "replied"):
            self.cur.execute("INSERT INTO collab_request VALUES (%s,%s,%s,'review',%s)",
                             (str(uuid4()), self.solved, self.agent, state))

    def test_filters_receipts_sentiment_category_and_hour_groups(self):
        self.login()
        response = self.client.get("/analytics/", {"scope": self.team})
        self.assertEqual(response.status_code, 200, response.content)
        metrics = {label: value for label, value, _, _ in response.context["metrics"]}
        self.assertEqual(metrics, {"신규 접수": 3, "답변완료": "—", "해결": 0, "미응답 만료": 0, "24시간 이상 미처리": 1,
                                  "부정 문의 비율": 100.0})
        self.assertEqual(response.context["sentiments"], [
            ("긍정", 0, 0.0), ("중립", 0, 0.0), ("부정", 2, 100.0)])
        self.assertEqual(response.context["categories"], [("배송 지연", 2, 66.7), ("미분류", 1, 33.3)])
        self.assertEqual(response.context["category_increases"], [("배송 지연", 1, 2, 1)])
        self.cur.execute("INSERT INTO company_category_name VALUES (%s,%s,'발송 지연'),(%s,%s,'타사 이름')",
                         (self.company, self.category, self.other, self.category))
        renamed = self.client.get("/analytics/", {"scope": self.team})
        self.assertEqual(renamed.context["categories"], [("발송 지연", 2, 66.7), ("미분류", 1, 33.3)])
        self.assertEqual(renamed.context["category_increases"], [("발송 지연", 1, 2, 1)])
        hourly = response.context["hourly"]["table"]
        self.assertEqual(len(hourly), 24)
        self.assertEqual((hourly[8], hourly[23]), (("08시", 1, 0), ("23시", 0, 1)))
        self.assertEqual(response.context["pending"]["total"], 2)
        self.assertNotIn("CSAT", response.content.decode())
        self.assertNotIn("분석 실패", response.content.decode())
        previous = self.client.get("/analytics/", {"period": "previous"})
        self.assertEqual(previous.context["metrics"][0][1], 1)

    def test_home_counts_only_first_completion_by_current_staff_on_korean_dates(self):
        self.events()
        start = datetime.fromisoformat("2026-11-01T00:00:00+09:00")
        end = datetime.fromisoformat("2026-12-01T00:00:00+09:00")
        counts = staff_completed_days(self.cur, self.company, self.agent, start, end)
        self.assertEqual({day.isoformat(): count for day, count in counts}, {
            "2026-11-17": 1,
            "2026-11-24": 1,
        })
        self.assertEqual(staff_completed_days(self.cur, self.company, self.admin, start, end), [])
        self.assertEqual(staff_completed_days(self.cur, self.other, self.agent, start, end), [])

    def test_resolved_counts_timed_closures_and_links_separately_from_answers(self):
        self.events()
        linked = self.ticket("2026-11-23T10:00:00+09", None, "미처리")
        self.cur.execute("UPDATE ticket SET inquiry_state='linked',inquiry_decided_at=%s WHERE ticket_id=%s",
                         ("2026-11-24T11:00:00+09", linked))
        self.cur.execute("INSERT INTO ticket_message VALUES (%s,%s,%s,'staff','reply',%s,'sent',NULL)",
                         (str(uuid4()), self.past, self.agent, "2026-11-20T08:00:00+09"))
        self.login()
        response = self.client.get("/analytics/", {"scope": self.team})
        metrics = {label: value for label, value, _, _ in response.context["metrics"]}
        self.assertEqual((metrics["답변완료"], metrics["해결"]), (1, 2))
        self.assertEqual(response.context["pending"]["total"], 2)

    def test_agent_closure_counts_only_at_confirmed_close_time(self):
        self.events()
        self.login()
        target = self.ticket("2026-11-23T10:00:00+09", None, "답변완료")
        self.cur.execute("UPDATE ticket SET agent_state='ANSWERED' WHERE ticket_id=%s", (target,))

        def resolved():
            response = self.client.get("/analytics/", {"scope": self.team})
            self.assertEqual(response.status_code, 200)
            return next(value for label, value, _, _ in response.context["metrics"] if label == "해결")

        before = resolved()
        self.cur.execute("UPDATE ticket SET agent_state='CLOSED', agent_closed_at=%s WHERE ticket_id=%s",
                         ("2026-11-24T11:00:00+09", target))
        self.assertEqual(resolved(), before + 1)

    def test_expired_is_neither_resolved_nor_pending(self):
        self.events()
        self.login()

        def counts():
            page = self.client.get("/analytics/")
            self.assertEqual(page.status_code, 200)
            metrics = {label: value for label, value, _, _ in page.context["metrics"]}
            self.assertIn("미응답 만료", page.text)
            return (metrics["해결"], metrics["미응답 만료"],
                    metrics["24시간 이상 미처리"], page.context["pending"]["total"])

        resolved, expired, aged, pending = counts()
        for state, end in (("EXPIRED", "2026-11-24"), ("CLOSED", "2026-11-24"), ("EXPIRED", "2025-10-01")):
            ticket = self.ticket("2025-09-27T09:00:00+09", None, "답변완료" if state == "CLOSED" else "미처리")
            self.cur.execute("""UPDATE ticket SET assigned_team_id=NULL, agent_state=%s, agent_closed_at=%s
                                WHERE ticket_id=%s""", (state, end + "T11:00:00+09", ticket))
        self.assertEqual(counts(), (resolved + 1, expired + 1, aged, pending))
        handoff = self.ticket("2026-11-22T09:00:00+09", None, "미처리")
        self.cur.execute("UPDATE ticket SET agent_state='HANDOFF' WHERE ticket_id=%s", (handoff,))
        self.assertEqual(counts(), (resolved + 1, expired + 1, aged + 1, pending + 1))

    def test_counselor_history_comparison_and_scope(self):
        self.events()
        self.login()
        listing = self.client.get("/analytics/", {"scope": self.team, "tab": "agents"})
        self.assertEqual([agent["id"] for agent in listing.context["agents"]], [self.agent])
        self.assertNotIn("오늘 할당", listing.content.decode())
        detail = self.client.get("/analytics/", {"tab": "agents", "scope": self.team, "agent": self.agent})
        self.assertEqual(detail.status_code, 200, detail.content)
        data = detail.context["agent"]
        self.assertEqual((data["assigned"], data["done"], data["previous_done"]), (2, 1, 1))
        self.assertEqual((data["pending_assigned"], data["pending_transferred"], data["review_pending"]), (0, 1, 2))
        self.assertEqual(data["first_answer"], "1시간")
        overview = self.client.get("/analytics/", {"scope": self.team})
        self.assertEqual(overview.context["latency"][1][2], "2시간")
        self.assertEqual(self.client.get("/analytics/", {"tab": "agents", "agent": self.foreign}).status_code, 404)
        self.assertEqual(self.client.get("/analytics/", {"scope": self.other_team}).status_code, 400)

    def test_super_admin_can_view_own_company_dashboard_without_employee_grant(self):
        self.staff(self.company, None, "operator@qa.test", "최고관리자", "super_admin")
        self.cur.execute("INSERT INTO permission VALUES (%s,'analytics.read')", (str(uuid4()),))
        self.login("operator@qa.test")
        self.assertEqual(self.client.get("/analytics/", {"scope": "org", "tab": "agents"}).status_code, 200)
        self.assertEqual(self.client.get("/analytics/", {"scope": self.other_team}).status_code, 400)
        self.assertEqual(self.client.get("/analytics/", {"tab": "agents", "agent": self.foreign}).status_code, 404)

    def test_non_admin_and_missing_role_fail_closed(self):
        self.assertEqual(self.client.get("/analytics/").status_code, 302)
        self.login("agent1@qa.test")
        self.assertEqual(self.client.get("/analytics/", {"preview": "administrator"}).status_code, 403)
        self.login()
        self.cur.execute("UPDATE staff_user SET role = 'counselor' WHERE staff_user_id = %s", (self.admin,))
        self.assertEqual(self.client.get("/analytics/").status_code, 403)
        self.cur.execute("ALTER TABLE staff_user DROP COLUMN role")
        self.assertEqual(self.client.get("/analytics/").status_code, 403)

    def test_dashboard_requires_voc_admin_role_and_employee_grant(self):
        permission = str(uuid4())
        self.cur.execute("INSERT INTO permission VALUES (%s,'analytics.read')", (permission,))
        self.cur.execute("INSERT INTO staff_permission VALUES (%s,%s)", (self.agent, permission))
        self.login("agent1@qa.test")
        self.assertEqual(self.client.get("/analytics/").status_code, 403)
        self.login()
        self.assertEqual(self.client.get("/analytics/").status_code, 403)
        self.cur.execute("INSERT INTO staff_permission VALUES (%s,%s)", (self.admin, permission))
        dashboard = self.client.get("/analytics/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(dashboard.context["scope"], "org")
        self.assertEqual(self.client.get("/analytics/", {"scope": self.other_team}).status_code, 400)
