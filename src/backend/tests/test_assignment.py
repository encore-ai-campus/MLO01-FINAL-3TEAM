"""Exercise category assignment with the existing PostgreSQL ticket schema."""
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg2
from argon2 import PasswordHasher
from django.db import DataError, connection
from django.urls import reverse
from django.test import Client, SimpleTestCase, override_settings
from django.utils import timezone
from lxml import html
from psycopg2 import sql
from psycopg2.extensions import make_dsn
from psycopg2.extras import Json

from apps.assignment.management.commands.assign_classified_tickets import assign_form_tickets, assign_next
from apps.preferences import repository as preferences
from apps.tickets import softening
from tests.database import use_database


RESULT_URL = "/api/internal/ticket-assignments/category-result"
TEST_TOKEN = "test-assignment-worker"


class WorkerEndpointTests(SimpleTestCase):
    @override_settings(VOC_ASSIGNMENT_WORKER_TOKEN=TEST_TOKEN)
    def test_invalid_auth_and_missing_category_never_apply(self):
        client = Client(enforce_csrf_checks=True)
        with patch("apps.assignment.presentation.views.apply_category_result") as apply:
            self.assertEqual(client.post(RESULT_URL, {}, content_type="application/json").status_code, 403)
            for body in ({}, {"category_id": []}, {"category_id": ""}):
                response = client.post(RESULT_URL, body, content_type="application/json",
                                       HTTP_AUTHORIZATION=f"Bearer {TEST_TOKEN}")
                self.assertEqual(response.status_code, 422)
            apply.assert_not_called()


@unittest.skipUnless(os.environ.get("VOC_TICKET_TEST_ADMIN_DSN"), "Set VOC_TICKET_TEST_ADMIN_DSN for PostgreSQL tests")
class AssignmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(override_settings(VOC_ASSIGNMENT_WORKER_TOKEN=TEST_TOKEN))
        create_dsn = os.environ["VOC_TICKET_TEST_ADMIN_DSN"]
        name = "assignment_test_" + uuid4().hex
        cls.create_database(create_dsn, name, "CREATE DATABASE {}")
        cls.addClassCleanup(cls.create_database, create_dsn, name, "DROP DATABASE {}")
        cls.dsn = make_dsn(create_dsn, dbname=name)
        cls.cn = psycopg2.connect(cls.dsn)
        cls.cn.autocommit = True
        cls.addClassCleanup(cls.cn.close)
        cls.cursor = cls.cn.cursor()
        cls.addClassCleanup(cls.cursor.close)
        collector = Path(__file__).resolve().parents[2] / "collector"
        for schema in ("schema.sql", "ticket_schema.sql", "training_schema.sql", "settings_schema.sql", "channel_intake_schema.sql",
                       "ticket_recontact_schema.sql", "ticket_recontact_activation.sql"):
            cls.cursor.execute((collector / schema).read_text(encoding="utf-8"))
        cls.cursor.execute((collector.parent / "workers/classification/schema.sql").read_text(encoding="utf-8"))
        for schema in ("capture_schema.sql","knowledge_schema.sql","embedding_schema.sql","agent_schema.sql","agent_intake.sql"):
            cls.cursor.execute((collector / schema).read_text(encoding="utf-8"))
        cls.enterClassContext(use_database(cls.dsn))

    @staticmethod
    def create_database(dsn, name, statement):
        with closing(psycopg2.connect(dsn)) as cn, cn.cursor() as cursor:
            cn.autocommit = True
            cursor.execute(sql.SQL(statement).format(sql.Identifier(name)))

    def insert(self, sql, *params):
        self.cursor.execute(sql, params)
        value = self.cursor.fetchone()[0]
        return str(value) if isinstance(value, UUID) else value

    def setUp(self):
        self.client = Client()
        self.tenant = "qa" + uuid4().hex
        self.email = f"admin@{self.tenant}.test"
        self.domain = self.insert("INSERT INTO domain(name) VALUES ('업종') RETURNING domain_id")
        self.company = self.insert("""
            INSERT INTO company(email_domain,domain_id) VALUES (%s,%s) RETURNING company_id
        """, f"{self.tenant}.test", self.domain)
        self.channel = self.insert("""
            INSERT INTO channel(company_id,type,name) VALUES (%s,'gmail','Gmail') RETURNING channel_id
        """, self.company)
        self.cursor.execute("INSERT INTO voc.ticket_source_connection VALUES(%s,'gmail','account','',%s,%s)",
                            (self.tenant, self.company, self.channel))
        self.teams = [self.insert("INSERT INTO team(company_id,name) VALUES (%s,%s) RETURNING team_id",
                                  self.company, name) for name in ("배송", "환불")]
        self.categories = [self.insert("INSERT INTO category(domain_id,name) VALUES (%s,%s) RETURNING category_id",
                                       self.domain, name) for name in ("배송 지연", "환불 지연", "기타")]
        self.staff = []
        for team, email in zip(self.teams, (self.email, f"agent@{self.tenant}.test")):
            self.staff.append(self.insert("""
                INSERT INTO staff_user(company_id,team_id,email,password_hash,role)
                VALUES (%s,%s,%s,%s,'admin') RETURNING staff_user_id
            """, self.company, team, email, PasswordHasher().hash("TestPass12!")))
        for employee in self.staff:
            self.cursor.execute("""
                INSERT INTO staff_permission SELECT %s,permission_id FROM permission
                WHERE code IN ('ticket.read','ticket.handle')
            """, (employee,))
            self.cursor.execute("INSERT INTO staff_assignment_policy VALUES (%s,%s,true,1,'after_all')",
                                (self.company, employee))
        self.assertEqual(self.client.post("/api/auth/login", {"email": self.email, "password": "TestPass12!"},
                                          content_type="application/json").status_code, 200)
        for category, team in zip(self.categories, self.teams):
            response = self.client.post("/settings/assignment/category-routes/", {
                "category_id": category, "team_id": team,
            })
            self.assertEqual(response.status_code, 302, response.content)

    def poc_fixture(self):
        source = self.insert("INSERT INTO team(company_id,name) VALUES (%s,'PoC 상담팀') RETURNING team_id",
                             self.company)
        self.cursor.execute("UPDATE team SET name='고객지원팀' WHERE team_id=%s", (self.teams[0],))
        self.cursor.execute("UPDATE team SET name='상품팀' WHERE team_id=%s", (self.teams[1],))
        for cat, name in zip(self.categories, ['일반 문의', '상품 불량', '배송']):
            self.cursor.execute("UPDATE category SET name=%s WHERE category_id=%s", (name, cat))
        self.cursor.execute("UPDATE staff_assignment_policy SET batch_size=5,refill_mode='immediate' WHERE company_id=%s",
                            (self.company,))
        self.cursor.execute("UPDATE staff_user SET name='상담사 13' WHERE staff_user_id=%s", (self.staff[0],))
        self.cursor.execute("UPDATE staff_user SET name='상품 상담사' WHERE staff_user_id=%s", (self.staff[1],))
        held = self.queued()
        extra = []
        for i, team in enumerate([self.teams[0], self.teams[0], source]):
            uid = self.insert("""
                INSERT INTO staff_user(company_id,team_id,email,password_hash,role,name)
                SELECT company_id,%s,%s,password_hash,'agent',%s FROM staff_user
                WHERE staff_user_id=%s RETURNING staff_user_id
            """, team, f"test{i}@{self.tenant}.test", ["상담사 14","상담사 15","PoC 상담사"][i], self.staff[0])
            self.cursor.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM staff_permission "
                                "WHERE staff_user_id=%s", (uid, self.staff[0]))
            self.cursor.execute("INSERT INTO staff_assignment_policy VALUES (%s,%s,true,5,'immediate')",
                                (self.company, uid))
            extra.append(uid)
        delivery = self.insert("INSERT INTO team(company_id,name) VALUES (%s,'배송팀') RETURNING team_id",
                               self.company)
        self.teams.append(delivery)
        self.cursor.execute("INSERT INTO ticket_category_team_route(company_id,domain_id,category_id,team_id) "
                            "VALUES (%s,%s,%s,%s)", (self.company, self.domain, self.categories[2], delivery))
        tickets = []
        for i, cat in enumerate([0, 0, 1, 2]):
            _, tid = self.ticket(thread=f"poc{i}")
            self.cursor.execute("""UPDATE ticket SET category_id=%s,category_status='succeeded',
                                assigned_team_id=%s,assignee_id=%s,category_review_reason=NULL
                                WHERE ticket_id=%s""",
                                (self.categories[cat], source, extra[2], tid))
            tickets.append(tid)
        return source, tickets, extra, held

    def mixed_poc_fixture(self):
        source, ids, extra, held = self.poc_fixture()
        self.cursor.execute("UPDATE ticket SET assignee_id=NULL WHERE ticket_id=ANY(%s::uuid[])",
                            ([ids[1], ids[3]],))
        return source, ids, extra, held

    def test_team_release_includes_ownerless_and_routes_all(self):
        source, ids, extra, held = self.mixed_poc_fixture()
        url = reverse("assignment:team-release", args=[source])
        preview = self.client.get(url).json()
        self.assertEqual((preview["count"], preview["waiting"]), (4, 2))
        self.assertIsNone(self.owner(ids[1]))
        self.assertEqual(self.owner(ids[0]), extra[2])
        with patch("apps.assignment.services.random.choice", side_effect=lambda tied: tied[-1]) as draw:
            result = self.client.post(url, {"stamp": preview["stamp"]})
            self.assertEqual(result.status_code, 200, result.content[:200])
            self.assertEqual(draw.call_count, 1)
        self.assertEqual({r["name"]: (r["total"], r["assigned"]) for r in result.json()["teams"]},
                         {"고객지원팀": (2, 2), "상품팀": (1, 1), "배송팀": (1, 0)})
        self.assertCountEqual([self.owner(t) for t in ids[:2]], extra[:2])
        self.assertEqual(self.owner(held), self.staff[0])
        self.assertEqual(self.owner(ids[2]), self.staff[1])
        self.assertIsNone(self.owner(ids[3]))
        self.assertEqual(self.insert("SELECT assigned_team_id FROM ticket WHERE ticket_id=%s", ids[3]), self.teams[2])
        self.assertEqual(self.client.post(url, {"stamp": preview["stamp"]}).status_code, 409)
        self.assertEqual(self.insert("""SELECT count(*) FROM ticket_event JOIN event_type USING(event_type_id)
            WHERE ticket_id=ANY(%s::uuid[]) AND code='ticket_unassigned'""", ids), 4)

    def test_team_release_scope_stale_and_rollback(self):
        source, ids, extra, held = self.mixed_poc_fixture()
        url = reverse("assignment:team-release", args=[source])
        token = self.client.get(url).json()["stamp"]
        with patch("apps.assignment.services.refill_team", side_effect=RuntimeError("abort")):
            with self.assertRaises(RuntimeError):
                self.client.post(url, {"stamp": token})
        self.assertEqual(self.owner(ids[0]), extra[2])
        self.assertEqual(self.insert("SELECT assigned_team_id FROM ticket WHERE ticket_id=%s", ids[1]), source)
        self.cursor.execute("UPDATE ticket SET assignee_id=NULL WHERE ticket_id=%s", (ids[0],))
        self.assertEqual(self.client.post(url, {"stamp": token}).status_code, 409)
        self.assertEqual(self.owner(ids[2]), extra[2])
        self.assertEqual(self.client.get(reverse("assignment:team-release", args=[uuid4()])).status_code, 404)
        self.cursor.execute("UPDATE staff_user SET role='agent' WHERE staff_user_id=%s", (self.staff[0],))
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {"stamp": token}).status_code, 403)

    def test_release_routes_by_current_category_and_balances_team(self):
        source, ids, extra, held = self.poc_fixture()
        with patch("apps.assignment.services.random.choice", side_effect=lambda tied: tied[-1]) as draw:
            result = self.release(ids, extra[2])
            self.assertEqual(result.json(), {"count": 4, "assigned": 3, "returned": 0})
            self.assertEqual(draw.call_count, 1)
        self.assertCountEqual([self.owner(t) for t in ids[:2]], extra[:2])
        self.assertEqual(self.owner(held), self.staff[0])
        self.assertEqual(self.owner(ids[2]), self.staff[1])
        self.assertIsNone(self.owner(ids[3]))
        for tid, target in zip(ids, [self.teams[0], self.teams[0], self.teams[1], self.teams[2]]):
            self.assertEqual(self.insert("SELECT assigned_team_id FROM ticket WHERE ticket_id=%s", tid), target)
        self.assertEqual(self.release(ids, extra[2]).status_code, 409)
        self.assertEqual(self.insert("""SELECT count(*) FROM ticket_event JOIN event_type USING(event_type_id)
            WHERE ticket_id=ANY(%s::uuid[]) AND code='ticket_unassigned'""", ids), 4)

    def test_single_release_uses_latest_route_and_preserves_category(self):
        source, ids, extra, held = self.poc_fixture()
        self.cursor.execute("UPDATE ticket_category_team_route SET team_id=%s WHERE company_id=%s AND category_id=%s",
                            (self.teams[1], self.company, self.categories[0]))
        self.assertEqual(self.release(ids[0], extra[2]).status_code, 200)
        self.assertEqual(self.owner(ids[0]), self.staff[1])
        self.assertEqual(self.insert("SELECT category_id FROM ticket WHERE ticket_id=%s", ids[0]), self.categories[0])
        self.assertEqual(self.owner(ids[1]), extra[2])

    def test_release_routing_failure_rolls_back(self):
        source, ids, extra, held = self.poc_fixture()
        with patch("apps.assignment.services.refill_team", side_effect=RuntimeError("abort")):
            with self.assertRaises(RuntimeError):
                self.release(ids, extra[2])
        for tid in ids:
            self.assertEqual(self.owner(tid), extra[2])
            self.assertEqual(self.insert("SELECT assigned_team_id FROM ticket WHERE ticket_id=%s", tid), source)

    def queued(self):
        event, tid = self.ticket()
        self.result(event, self.categories[0])
        return tid

    def release(self, tid, expected=None):
        return self.client.post(reverse("assignment:release"), {"ticket": tid, "expected": expected or self.staff[0]})

    def owner(self, tid):
        return self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", tid)

    def analysis_version(self, ticket):
        page = self.client.get(f"/tickets/{ticket}/category/")
        self.assertEqual(page.status_code, 200)
        return html.fromstring(page.content).xpath('//input[@name="route_version"]/@value')[0]

    def correct(self, ticket, category, team="", reason="", status=302, *, destination=None, version=None):
        response = self.client.post(f"/tickets/{ticket}/category/", {
            "route_version": version or self.analysis_version(ticket), "category_id": category,
            "expected_team": team, "team_id": team if destination is None else destination,
            "reason": reason,
        })
        self.assertEqual(response.status_code, status, response.content[:250])
        return response

    def test_category_tabs_group_by_route_within_read_scope(self):
        def groups():
            page = self.client.get("/tickets/")
            self.assertEqual(page.status_code, 200)
            return {g.xpath("./div/text()")[0]: [s.strip() for s in g.xpath("./a/text()")]
                    for g in html.fromstring(page.text).xpath('//div[@class="category-group"]')}

        self.assertEqual(groups(), {"배송": ["배송 지연"], "환불": ["환불 지연"],
                                    "담당 팀 미지정": ["기타"], "분류 검토": ["기타 문의"]})
        self.cursor.execute("UPDATE staff_user SET role='agent' WHERE staff_user_id=%s", (self.staff[0],))
        self.assertEqual(groups(), {"배송": ["배송 지연"]})
        self.cursor.execute("UPDATE ticket_category_team_route SET team_id=%s WHERE company_id=%s",
                            (self.teams[0], self.company))
        self.assertCountEqual(groups()["배송"], ["배송 지연", "환불 지연"])

    def test_team_scope_and_category_transfer(self):
        event, ticket = self.ticket()
        self.result(event, self.categories[0])
        event2, waiting = self.ticket()
        self.result(event2, self.categories[0])
        self.cursor.execute("UPDATE staff_user SET role='agent' WHERE staff_user_id=%s", (self.staff[0],))
        self.correct(ticket, self.categories[1], self.teams[0], status=409)
        self.assertEqual(self.owner(ticket), self.staff[0])
        self.correct(ticket, self.categories[1], self.teams[1])
        self.assertEqual(self.owner(ticket), self.staff[1])
        self.assertEqual(self.owner(waiting), self.staff[0])
        linked = self.client.get(f"/tickets/{ticket}/")
        self.assertEqual(linked.status_code, 200)
        self.assertIn("읽기 전용", linked.text)
        self.assertNotIn('id="detail-transfer-dialog"', linked.text)
        api = self.client.get(f"/api/tickets/{ticket}").json()
        self.assertFalse(api["can_conduct"])
        self.assertEqual(api["memos"], [])
        self.assertEqual(self.client.post(f"/api/tickets/{ticket}/memos", {"body": "금지"}).status_code, 404)
        self.assertEqual(self.client.get(f"/tickets/{ticket}/category/").status_code, 404)
        self.assertEqual(self.client.get("/api/tickets", {"category": self.categories[1]}).json()["total"], 0)
        self.assertEqual(self.client.get("/api/tickets").json()["total"], 1)
        self.cursor.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM permission WHERE code='ticket.read.all'", (self.staff[0],))
        self.assertEqual(self.client.get("/api/tickets").json()["total"], 2)
        self.assertEqual(self.client.get(f"/tickets/{ticket}/").status_code, 200)

    def test_unmapped_assignee_can_open_and_work_without_exposing_peers(self):
        self.cursor.execute("UPDATE staff_user SET role='agent' WHERE staff_user_id=%s", (self.staff[0],))
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=false WHERE staff_user_id=%s", (self.staff[1],))
        event, ticket = self.ticket()
        self.result(event, self.categories[2])
        self.assertEqual(self.owner(ticket), self.staff[0])
        another, peer = self.ticket()
        self.result(another, self.categories[2])
        self.assertIsNone(self.owner(peer))
        for scope, total in (("all", 1), ("mine", 1), ("unassigned", 0)):
            filters = {"category": self.categories[2], "scope": scope}
            self.assertEqual(self.client.get("/api/tickets", filters).json()["total"], total)
        self.assertIn("담당 팀 미지정", self.client.get("/tickets/?scope=mine").text)
        self.assertTrue(self.client.get(f"/api/tickets/{ticket}").json()["can_conduct"])
        self.assertEqual(self.client.get(f"/tickets/{ticket}/category/").status_code, 200)
        self.assertEqual(self.client.get(f"/tickets/{peer}/category/").status_code, 404)
        self.assertIn("읽기 전용", self.client.get(f"/tickets/{peer}/").text)

    def test_other_is_manual_and_can_be_resolved(self):
        event, ticket = self.ticket()
        self.result(event, self.categories[0])
        self.ticket()  # Pending AI classification is outside the manual inbox.
        self.correct(ticket, "other", reason="   ", status=422)
        self.correct(ticket, "other", reason="담당 업무 확인 필요")
        self.assertIsNone(self.owner(ticket))
        self.assertEqual(self.result(event, self.categories[1])["outcome"], "manual_preserved")
        self.assertEqual(self.client.get("/api/tickets", {"category":"other", "scope":"unassigned"}).json()["total"], 1)
        self.assertIn("담당 업무 확인 필요", self.client.get(f"/tickets/{ticket}/").text)
        self.correct(ticket, self.categories[1], self.teams[1])
        self.assertEqual(self.owner(ticket), self.staff[1])
        self.assertEqual(self.client.get("/api/tickets", {"category":"other"}).json()["total"], 0)

    def test_unmapped_category_preserves_owner_or_explicit_team(self):
        ticket = self.queued()
        self.correct(ticket, self.categories[2], reason="분류만 수정")
        self.assertEqual(self.owner(ticket), self.staff[0])
        self.assertEqual(self.insert("SELECT category_id::text FROM ticket WHERE ticket_id=%s", ticket), self.categories[2])
        self.assertEqual(self.client.get("/api/tickets", {"category":"other"}).json()["total"], 0)
        self.correct(ticket, self.categories[0], self.teams[0])
        self.assertEqual(self.owner(ticket), self.staff[0])
        self.correct(ticket, self.categories[2], destination=self.teams[1], reason="부서 지정")
        self.assertEqual(self.owner(ticket), self.staff[1])
        self.assertEqual(self.insert("SELECT count(*) FROM ticket_category_team_route WHERE category_id=%s",
                                     self.categories[2]), 0)

    def test_analysis_concurrency_and_direct_transfer_only(self):
        ticket = self.queued()
        page = self.client.get(f"/tickets/{ticket}/")
        self.assertNotIn("카테고리 불일치", page.text)
        self.assertNotIn("destination_category", page.text)
        self.assertIn("detail-transfer-recipient", page.text)
        version = self.analysis_version(ticket)
        response = self.client.post(f"/tickets/{ticket}/transfer/", {
            "mode": "mismatch", "destination_category": self.categories[1],
            "expected_team": self.teams[1], "version": version,
        })
        self.assertEqual(response.status_code, 422)
        self.cursor.execute("UPDATE ticket SET updated_at=updated_at+interval '1 second' WHERE ticket_id=%s", (ticket,))
        self.correct(ticket, self.categories[1], self.teams[1], version=version, status=409)
        self.correct(ticket, self.categories[1], self.teams[1], destination="")
        self.assertEqual(self.owner(ticket), self.staff[0])
        self.assertEqual(self.insert("SELECT category_id::text FROM ticket WHERE ticket_id=%s", ticket), self.categories[1])

    def test_analysis_moves_to_full_team_queue(self):
        event, first = self.ticket()
        self.result(event, self.categories[1])
        self.assertEqual(self.owner(first), self.staff[1])
        ticket = self.queued()
        self.correct(ticket, self.categories[1], self.teams[1])
        self.assertIsNone(self.owner(ticket))
        self.assertEqual(self.insert("SELECT assigned_team_id::text FROM ticket WHERE ticket_id=%s", ticket), self.teams[1])

    def test_bulk_urlencoded_release_and_refill(self):
        from urllib.parse import urlencode

        ids = []
        owner = self.staff[0]
        self.cursor.execute("UPDATE staff_assignment_policy SET batch_size=5,refill_mode='immediate' WHERE staff_user_id=%s", (owner,))
        client = Client(enforce_csrf_checks=True)
        client.cookies = self.client.cookies
        for count in (63, 100):
            with self.subTest(count=count):
                ids.extend(self.ticket(thread=str(i))[1] for i in range(len(ids), count))
                self.cursor.execute("""
                    UPDATE ticket SET category_id=%s,category_status='succeeded',
                        assigned_team_id=%s,assignee_id=%s WHERE company_id=%s
                """, (self.categories[0], self.teams[0], owner, self.company))
                page = client.get(reverse("assignment:workload"), {"team": self.teams[0], "staff": owner})
                token = html.fromstring(page.content).xpath('//form[@id="release-form"]//input/@value')[0]
                body = urlencode({"csrfmiddlewaretoken": token, "ticket": ids[:count], "expected": owner}, doseq=True)
                self.assertLess(len(body.encode()), 8192)
                result = client.post(reverse("assignment:release"), body, content_type="application/x-www-form-urlencoded")
                expected = 5
                self.assertEqual(result.json(), {"count": count, "assigned": expected, "returned": expected})

    def test_release_original_fifo_same_owner(self):
        first, later = self.queued(), self.queued()
        result = self.release(first)
        self.assertEqual(result.json(), {"count": 1, "assigned": 1, "returned": 1})
        self.assertEqual(self.owner(first), self.staff[0])
        self.assertIsNone(self.owner(later))

    def test_release_other_and_unassigned(self):
        first, second = self.queued(), self.queued()
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=false WHERE staff_user_id=%s", (self.staff[0],))
        self.assertEqual(self.release(first).json()["assigned"], 0)
        self.assertIsNone(self.owner(first))
        listing = self.client.get("/tickets/", {"scope": "unassigned"})
        self.assertEqual(listing.status_code, 200)
        self.assertIn(first, listing.content.decode())
        self.assertNotIn("긴급 티켓", listing.content.decode())
        self.assertEqual(self.release(first).status_code, 409)
        self.cursor.execute("UPDATE staff_user SET team_id=%s WHERE staff_user_id=%s", (self.teams[0],self.staff[1]))
        self.assertEqual(self.client.post(reverse("assignment:workload-assign",args=[first]),
                         {"expected":"","recipient":self.staff[0]}).status_code,200)
        self.assertEqual(self.release(first).json(), {"count": 1, "assigned": 1, "returned": 0})
        self.assertEqual(self.owner(first),self.staff[1])
        self.assertIsNone(self.owner(second))

    def test_release_bulk_after_all_and_stale(self):
        self.cursor.execute("UPDATE staff_assignment_policy SET batch_size=3,refill_mode='immediate' WHERE staff_user_id=%s",(self.staff[0],))
        a,b,c,d = [self.queued() for _ in range(4)]
        self.cursor.execute("UPDATE staff_assignment_policy SET refill_mode='after_all' WHERE staff_user_id=%s",(self.staff[0],))
        self.assertEqual(self.release([a,b,d]).status_code,409)
        self.assertEqual(self.owner(a),self.staff[0])
        self.assertEqual(self.release([a,b]).json()["assigned"],0)
        self.assertIsNone(self.owner(a))
        self.assertEqual(self.release(c).status_code,200)
        self.assertEqual([self.owner(t) for t in (a,b,c,d)], [self.staff[0]]*3+[None])

    def test_release_authorization(self):
        tid = self.queued()
        self.cursor.execute("UPDATE staff_user SET role='agent' WHERE staff_user_id=%s",(self.staff[0],))
        self.assertEqual(self.release(tid).status_code,403)
        self.assertEqual(self.owner(tid),self.staff[0])

    def test_two_waiting_tickets_split_across_ten_idle_agents(self):
        from apps.assignment.services import refill_team
        from django.db import transaction

        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=false WHERE company_id=%s", (self.company,))
        tickets = [self.queued(), self.queued()]
        agents = [self.staff[0]]
        for i in range(9):
            agent = self.insert("""
                INSERT INTO staff_user(company_id,team_id,email,password_hash,role)
                SELECT company_id,team_id,%s,password_hash,role FROM staff_user
                WHERE staff_user_id=%s RETURNING staff_user_id
            """, f"idle{i}@example.test", self.staff[0])
            self.cursor.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM staff_permission "
                                "WHERE staff_user_id=%s", (agent, self.staff[0]))
            self.cursor.execute("INSERT INTO staff_assignment_policy VALUES (%s,%s,true,5,'immediate')",
                                (self.company, agent))
            agents.append(agent)
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=true,batch_size=5,refill_mode='immediate' "
                            "WHERE staff_user_id=%s", (self.staff[0],))
        with transaction.atomic(), connection.cursor() as cur:
            self.assertEqual(refill_team(cur, self.company, self.teams[0]), 2)
        owners = {self.owner(t) for t in tickets}
        self.assertEqual(len(owners), 2)
        self.assertTrue(owners.issubset(agents))

    def test_minimum_load_after_analysis_transfer(self):
        # The destination's first agent has spare capacity but already holds a ticket.
        event, held = self.ticket(thread="held")
        self.result(event, self.categories[1])
        moved = self.queued()
        waiting = self.queued()
        self.cursor.execute("UPDATE staff_assignment_policy SET batch_size=3,refill_mode='immediate' "
                            "WHERE staff_user_id=%s", (self.staff[1],))
        free = self.insert("""
            INSERT INTO staff_user(company_id,team_id,email,password_hash,role)
            SELECT company_id,team_id,'free@example.test',password_hash,role FROM staff_user
            WHERE staff_user_id=%s RETURNING staff_user_id
        """, self.staff[1])
        self.cursor.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM staff_permission "
                            "WHERE staff_user_id=%s", (free, self.staff[1]))
        self.cursor.execute("INSERT INTO staff_assignment_policy VALUES (%s,%s,true,3,'immediate')",
                            (self.company, free))
        self.correct(moved, self.categories[1], self.teams[1])
        self.assertEqual(self.owner(moved), free)
        self.assertEqual(self.owner(held), self.staff[1])
        self.assertEqual(self.owner(waiting), self.staff[0])

    def set_sentiment_routing(self, enabled):
        response = self.client.post("/settings/assignment/common/", {
            "enabled": "on", "capacity": "fixed", "batch_size": 10,
            "refill_mode": "immediate", "sentiment_enabled": "on" if enabled else "off",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.insert("SELECT assignment_defaults->>'sentiment_enabled' FROM company "
                                     "WHERE company_id=%s", self.company), str(enabled).lower())

    def classified_ticket(self, label=None, state="succeeded"):
        event, ticket = self.ticket()
        self.cursor.execute("UPDATE ticket SET sentiment=%s,sentiment_status=%s WHERE ticket_id=%s",
                            (label, state, ticket))
        self.result(event, self.categories[0])
        return ticket

    def test_negative_priority_uses_off_history_and_overrides_lower_active_count(self):
        self.set_sentiment_routing(False)
        first = self.classified_ticket("부정")
        self.assertEqual(self.owner(first), self.staff[0])
        self.cursor.execute("UPDATE ticket SET status='답변완료' WHERE ticket_id=%s", (first,))
        self.cursor.execute("UPDATE staff_user SET team_id=%s WHERE staff_user_id=%s", (self.teams[0], self.staff[1]))
        self.set_sentiment_routing(True)
        self.cursor.execute("UPDATE staff_assignment_policy SET batch_size=10,refill_mode='immediate' "
                            "WHERE company_id=%s", (self.company,))
        with patch("apps.assignment.services.random.choice",
                   side_effect=lambda tied: next(p for p in tied if str(p["staff_user_id"]) == self.staff[1])):
            self.assertEqual(self.owner(self.classified_ticket("중립")), self.staff[1])
        self.assertEqual(self.owner(self.classified_ticket("매우 부정")), self.staff[1])
        self.assertEqual(self.owner(self.classified_ticket("긍정")), self.staff[0])

    def test_late_result_preserves_recipient_and_first_label(self):
        from apps.assignment.repository import save_manual_sentiment
        from apps.assignment.sentiment import negative_history

        self.set_sentiment_routing(True)
        ticket = self.classified_ticket(state="pending")
        self.assertEqual(self.owner(ticket), self.staff[0])
        self.cursor.execute("UPDATE ticket SET status='답변완료',assignee_id=%s WHERE ticket_id=%s",
                            (self.staff[1], ticket))
        self.cursor.execute("UPDATE ticket SET sentiment='부정',sentiment_status='succeeded' WHERE ticket_id=%s",
                            (ticket,))
        save_manual_sentiment(self.cursor, ticket, "중립")
        counts, seen = negative_history(self.cursor, self.company, self.staff)
        self.assertEqual({str(k): v for k, v in counts.items()}, {self.staff[0]: 1})
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.owner(ticket), self.staff[1])
        self.cursor.execute("UPDATE ticket_event SET created_at=now()-interval '25 hours' WHERE ticket_id=%s",
                            (ticket,))
        self.assertFalse(negative_history(self.cursor, self.company, self.staff)[0])

    def test_unavailable_sentiment_assigns_immediately_without_negative_lookup(self):
        self.set_sentiment_routing(True)
        self.cursor.execute("UPDATE staff_assignment_policy SET batch_size=10,refill_mode='immediate' "
                            "WHERE company_id=%s", (self.company,))
        with patch("apps.assignment.services.negative_history", side_effect=AssertionError):
            for state in ("pending", "running", "failed"):
                self.assertEqual(self.owner(self.classified_ticket(state=state)), self.staff[0])

    def test_parallel_refills_preserve_fifo_and_capacity(self):
        self.check_parallel_refills(False)

    def test_parallel_negative_refills_preserve_fifo_and_capacity(self):
        self.set_sentiment_routing(True)
        self.check_parallel_refills(True)

    def check_parallel_refills(self, negative):
        from apps.assignment.services import refill_team
        from django.db import transaction

        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=false WHERE company_id=%s", (self.company,))
        self.cursor.execute("UPDATE staff_user SET team_id=%s WHERE staff_user_id=%s", (self.teams[0], self.staff[1]))
        tickets = [self.classified_ticket("부정") if negative else self.queued() for _ in range(7)]
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=true,batch_size=3,refill_mode='immediate' "
                            "WHERE company_id=%s", (self.company,))
        barrier = Barrier(2)

        def compete(_):
            try:
                with transaction.atomic(), connection.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout='10s'")
                    barrier.wait(timeout=10)
                    return refill_team(cur, self.company, self.teams[0])
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(compete, range(2))), [0, 6])
        self.assertIsNone(self.owner(tickets[-1]))
        self.assertCountEqual([self.owner(t) for t in tickets[:-1]], self.staff * 3)
        self.cursor.execute("""
            SELECT count(*),count(DISTINCT e.ticket_id) FROM ticket_event e JOIN event_type USING(event_type_id)
            WHERE e.ticket_id=ANY(%s::uuid[]) AND code='assigned'
        """, (tickets,))
        self.assertEqual(self.cursor.fetchone(), (6, 6))

    def test_refill_rollback_and_retry_across_write_groups(self):
        from apps.assignment import repository, services
        from django.db import transaction

        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=false WHERE company_id=%s", (self.company,))
        first = self.queued()
        self.cursor.execute("""
            INSERT INTO ticket(company_id,domain_id,channel_id,customer_id,title,csv_import_kind,
                               category_id,category_status,assigned_team_id,created_at,updated_at)
            SELECT company_id,domain_id,channel_id,customer_id,title,'migration',category_id,
                   category_status,assigned_team_id,now()+i*interval '1 second',now()
            FROM ticket CROSS JOIN generate_series(1,100) AS i WHERE ticket_id=%s
        """, (first,))
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=true,batch_size=101 "
                            "WHERE staff_user_id=%s", (self.staff[0],))
        original = repository.assign_locked

        def fail_second(cur, cid, tickets, owners):
            if len(tickets) == 1:
                raise RuntimeError("second group")
            original(cur, cid, tickets, owners)

        with self.assertRaisesRegex(RuntimeError, "second group"), patch.object(
            repository, "assign_locked", side_effect=fail_second
        ), transaction.atomic(), connection.cursor() as cur:
            services.refill_team(cur, self.company, self.teams[0])
        self.assertEqual(self.insert("SELECT count(*) FROM ticket WHERE company_id=%s AND assignee_id IS NOT NULL",
                                     self.company), 0)
        with transaction.atomic(), connection.cursor() as cur:
            self.assertEqual(services.refill_team(cur, self.company, self.teams[0]), 101)
            self.assertEqual(services.refill_team(cur, self.company, self.teams[0]), 0)
        self.cursor.execute("""
            SELECT count(*),count(DISTINCT e.ticket_id) FROM ticket_event e JOIN event_type USING(event_type_id)
            WHERE e.recipient_id=%s AND code='assigned'
        """, (self.staff[0],))
        self.assertEqual(self.cursor.fetchone(), (101, 101))

    def test_capacity_race(self):
        # Two distinct tickets compete for the last slot, one via a manual assignment.
        from apps.assignment.services import refill_team
        from django.db import transaction
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=false WHERE company_id=%s", (self.company,))
        event, queued = self.ticket()
        self.result(event, self.categories[0])
        _, manual = self.ticket()
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=true WHERE company_id=%s", (self.company,))
        start = Barrier(2)

        def run(auto):
            try:
                start.wait(timeout=10)
                if auto:
                    with transaction.atomic(), connection.cursor() as cur:
                        return refill_team(cur, self.company, self.teams[0])
                return self.client.post(reverse("tickets:assign", args=[manual]), {"recipient_id": self.staff[0]}).status_code
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, [True, False]))
        self.assertIn(results, ([1, 302], [0, 302]))
        self.assertEqual(self.insert("SELECT count(*) FROM ticket WHERE assignee_id=%s", self.staff[0]), 1 + results[0])

    def test_capacity_workload_manual(self):
        for index in [0, 1]:
            event, ticket = self.ticket()
            self.result(event, self.categories[index])
        self.cursor.execute("UPDATE staff_user SET team_id=%s WHERE staff_user_id=%s", (self.teams[1], self.staff[0]))
        path = reverse("assignment:workload-assign", args=[ticket])
        data = {"expected": self.staff[1], "recipient": self.staff[0]}
        self.assertEqual(self.client.post(path, data).status_code, 200)
        self.assertEqual(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", ticket), self.staff[0])

    def test_capacity_channels(self):
        def issue(index):
            event, ticket = self.ticket()
            self.result(event, self.categories[index])
            return ticket

        first, second, waiting = issue(0), issue(1), issue(0)
        self.assertEqual(self.client.post(reverse("tickets:assign", args=[waiting]),
                                          {"recipient_id": self.staff[0]}).status_code, 302)
        self.assertEqual(self.client.post(reverse("tickets:transfer", args=[first]),
                                          {"recipient_id": self.staff[1], "reason": "직접 이관"}).status_code, 302)
        self.assertEqual(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", first), self.staff[1])
        self.assertEqual(self.client.post(reverse("tickets:self-assign", args=[second]),
                                          {"expected_assignee": self.staff[1], "assignment_reason": "인수"}).status_code, 302)
        self.assertEqual(self.insert("SELECT count(*) FROM ticket WHERE assignee_id=%s", self.staff[0]), 2)
        self.assertIsNone(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", issue(0)))

    def test_capacity_mixed_immediate(self):
        from apps.assignment.services import refill_after_completion
        uid = self.staff[0]
        self.cursor.execute("UPDATE staff_assignment_policy SET batch_size=5,refill_mode='immediate' WHERE staff_user_id=%s", (uid,))
        def assign_one():
            event, ticket = self.ticket()
            self.result(event, self.categories[0])
            return ticket

        def held():
            return self.insert("""SELECT count(*) FROM visible_ticket WHERE assignee_id=%s
                                AND status<>'답변완료' AND manually_closed_at IS NULL""", uid)

        tickets = [assign_one() for _ in range(5)]
        extra = assign_one()
        self.assertEqual(self.client.post(reverse("tickets:assign", args=[extra]), {"recipient_id":uid}).status_code, 302)
        self.assertEqual(held(), 6)
        self.cursor.execute("UPDATE ticket SET status='답변완료' WHERE ticket_id=%s", (tickets[0],))
        refill_after_completion(tickets[0])
        self.assertEqual(held(), 5)
        # Simulate a resolved inquiry returning to the same owner.
        self.cursor.execute("UPDATE ticket SET status='미처리',recontact_pending_at=now() WHERE ticket_id=%s", (tickets[0],))
        waiting = assign_one()
        self.assertEqual(held(), 6)
        self.cursor.execute("UPDATE ticket SET status='답변완료' WHERE ticket_id=%s", (extra,))
        refill_after_completion(extra)
        self.assertEqual(held(), 5)
        self.assertIsNone(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", waiting))
        self.cursor.execute("UPDATE ticket SET status='답변완료' WHERE ticket_id=%s", (tickets[1],))
        refill_after_completion(tickets[1])
        self.assertEqual(held(), 5)
        self.assertEqual(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", waiting), uid)

    def test_capacity_after_all_includes_manual(self):
        from apps.assignment.services import refill_after_completion
        uid = self.staff[0]
        self.cursor.execute("UPDATE staff_assignment_policy SET batch_size=5,refill_mode='after_all' WHERE staff_user_id=%s",(uid,))
        _, manual = self.ticket()
        self.assertEqual(self.client.post(reverse("tickets:assign", args=[manual]), {"recipient_id":uid}).status_code, 302)
        for _ in range(6):
            event, ticket = self.ticket()
            self.assertIsNone(self.result(event, self.categories[0])["assignee_uuid"])
        self.cursor.execute("UPDATE ticket SET status='답변완료' WHERE ticket_id=%s", (manual,))
        refill_after_completion(manual)
        self.assertEqual(self.insert("SELECT count(*) FROM ticket WHERE assignee_id=%s AND status='미처리'",uid),5)

    def test_capacity_accept(self):
        for index in [0, 1]:
            event, ticket = self.ticket()
            self.result(event, self.categories[index])
        request = self.insert("""INSERT INTO collab_request(ticket_id,requester_id,recipient_id,request_type,status,memo)
            VALUES (%s,%s,%s,'transfer','pending','인계') RETURNING collab_request_id""", ticket, self.staff[1], self.staff[0])
        url = reverse("tickets:accept-transfer", args=[ticket, request])
        res = self.client.post(url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", ticket), self.staff[0])

    def test_capacity_lower(self):
        import re
        url = reverse("assignment:common")
        form = dict(enabled="on", capacity="fixed", batch_size=1, refill_mode="after_all")
        self.assertEqual(self.client.post(url, form).status_code, 302)
        form.update(batch_size=3, refill_mode="immediate")
        self.assertEqual(self.client.post(url, form).status_code, 302)
        for _ in range(3):
            event, ticket = self.ticket()
            self.result(event, self.categories[0])
        form.update(batch_size=1)
        res = self.client.post(url, form)
        self.assertEqual(res.status_code, 409, res.content)
        self.assertIn("1명이 총 2건", res.text)
        self.assertEqual(self.insert("SELECT batch_size FROM staff_assignment_policy WHERE staff_user_id=%s", self.staff[0]), 3)
        form["confirm_lower"] = re.search(r'name="confirm_lower" value="([^"]+)"', res.text)[1]
        self.assertEqual(self.client.post(url, form).status_code, 302)
        event, new = self.ticket()
        self.result(event, self.categories[0])
        self.assertIsNone(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", new))
        self.assertEqual(self.insert("SELECT count(*) FROM ticket WHERE assignee_id=%s", self.staff[0]), 3)

    def test_assignment_defaults_adopt_legacy_values_and_preserve_explicit_overrides(self):
        common = reverse("assignment:common")
        team = reverse("assignment:team", args=[self.teams[0]])
        person = reverse("assignment:policy", args=[self.staff[0]])
        self.cursor.execute("UPDATE staff_assignment_policy SET batch_size=3 WHERE staff_user_id=%s",
                            (self.staff[1],))

        def save(path, **data):
            response = self.client.post(path, data)
            self.assertEqual(response.status_code, 302, response.content)

        def policy(index):
            self.cursor.execute("SELECT is_enabled,batch_size,refill_mode FROM staff_assignment_policy "
                                "WHERE staff_user_id=%s", (self.staff[index],))
            return self.cursor.fetchone()

        save(common, enabled="on", capacity="fixed", batch_size=1, refill_mode="after_all")
        save(common, enabled="on", capacity="fixed", batch_size=5, refill_mode="immediate")
        self.assertEqual(policy(0), (True, 5, "immediate"))
        self.assertEqual(policy(1), (True, 3, "immediate"))
        save(team, enabled="off", capacity="fixed", batch_size=7, refill_mode="inherit")
        save(person, enabled="on", capacity="inherit", refill_mode="inherit")
        self.assertEqual(policy(0), (True, 7, "immediate"))
        save(person, reset="1")
        self.assertEqual(policy(0), (False, 7, "immediate"))
        save(team, reset="1")
        self.assertEqual(policy(0), (True, 5, "immediate"))

    def test_workload_queries_each_visit_and_rechecks_access(self):
        from apps.assignment.presentation import workload
        url = reverse("assignment:workload")
        person = dict(team=self.teams[0], staff=self.staff[0], fragment=1)
        other = Client()
        login = {"email": f"agent@{self.tenant}.test", "password": "TestPass12!"}
        self.assertEqual(other.post("/api/auth/login", login, content_type="application/json").status_code, 200)
        with patch.object(workload, "_load_workload", wraps=workload._load_workload) as load:
            page = self.client.get(url, {**person, "fragment": 0})
            self.assertIn("화면 진입 시 갱신", page.content.decode())
            self.assertIn("no-store", page["Cache-Control"])
            self.assertEqual(other.get(url, person).status_code, 200)
            self.assertEqual(load.call_count, 2)
            self.cursor.execute("UPDATE staff_assignment_policy SET batch_size=37 WHERE staff_user_id=%s", (self.staff[0],))
            details = html.fromstring(self.client.get(url, person).content.decode())
            limit = details.xpath('//small[text()="자동 배정 한도"]/following-sibling::strong')[0]
            self.assertEqual("".join(limit.text_content().split()), "37건")
            self.assertEqual(load.call_count, 3)
            self.cursor.execute("UPDATE staff_user SET role='agent' WHERE staff_user_id=%s", (self.staff[1],))
            self.assertEqual(other.get(url, person).status_code, 403)
            self.assertEqual(load.call_count, 3)

    def test_workload_queues_follow_assignment_reassignment_release(self):
        first = self.queued()
        # Disabled admins without any tickets are intentionally hidden in the workload view.
        # Use two actual agents, one of whom manages assignment for this team.
        self.cursor.execute("UPDATE staff_user SET role='agent' WHERE company_id=%s", (self.company,))
        self.cursor.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM permission "
                            "WHERE code IN ('assignment.team.read','assignment.team.manage')", (self.staff[0],))
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=false WHERE company_id=%s", (self.company,))
        self.assertEqual(self.release(first).status_code, 200)
        self.cursor.execute("UPDATE staff_user SET team_id=%s WHERE staff_user_id=%s",
                            (self.teams[0], self.staff[1]))

        def listed(**filters):
            response = self.client.get(reverse("assignment:workload"),
                                       dict(team=self.teams[0], fragment=1, **filters))
            self.assertEqual(response.status_code, 200)
            return str(first) in response.content.decode()
        change = reverse("assignment:workload-assign", args=[first])
        self.assertTrue(listed(waiting=1))
        self.assertFalse(listed(staff=self.staff[0]))
        self.assertEqual(self.client.post(change, {"expected": "", "recipient": self.staff[0]}).status_code, 200)
        self.assertFalse(listed(waiting=1))
        self.assertTrue(listed(staff=self.staff[0]))
        self.assertFalse(listed(staff=self.staff[1]))
        self.assertEqual(self.client.post(change, {"expected": self.staff[0], "recipient": self.staff[1]}).status_code, 200)
        self.assertFalse(listed(staff=self.staff[0]))
        self.assertTrue(listed(staff=self.staff[1]))
        self.assertFalse(listed(waiting=1))
        self.assertEqual(self.release(first, expected=self.staff[1]).status_code, 200)
        self.assertTrue(listed(waiting=1))
        self.assertFalse(listed(staff=self.staff[1]))

    def test_team_workload_visibility_does_not_grant_reassignment(self):
        self.cursor.execute("UPDATE staff_user SET role='agent' WHERE staff_user_id=%s", (self.staff[0],))
        url = reverse("assignment:workload")
        self.assertEqual(self.client.get(url).status_code, 403)
        self.cursor.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM permission "
                            "WHERE code='assignment.team.read'", (self.staff[0],))
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(url, {"team": self.teams[1], "fragment": 1}).status_code, 403)
        event, ticket = self.ticket()
        self.result(event, self.categories[0])
        change = reverse("assignment:workload-assign", args=[ticket])
        self.assertEqual(self.client.get(change, {"expected": self.staff[0]}).status_code, 403)
        self.cursor.execute("INSERT INTO staff_permission SELECT %s,permission_id FROM permission "
                            "WHERE code='assignment.team.manage'", (self.staff[0],))
        self.assertEqual(self.client.get(change, {"expected": self.staff[0]}).status_code, 200)
        self.assertEqual(self.client.post(change, {"expected": self.staff[0],
                                                   "recipient": self.staff[1]}).status_code, 422)

    def test_workload_reassignment_refills_previous_owner_once(self):
        event, ticket = self.ticket()
        pending, waiting = self.ticket()
        self.assertEqual(self.result(event, self.categories[0])["assignee_uuid"], self.staff[0])
        self.assertIsNone(self.result(pending, self.categories[0])["assignee_uuid"])
        self.cursor.execute("UPDATE staff_user SET team_id=%s WHERE staff_user_id=%s",
                            (self.teams[0], self.staff[1]))
        change = reverse("assignment:workload-assign", args=[ticket])
        payload = {"expected": self.staff[0], "recipient": self.staff[1]}
        self.assertEqual(self.client.post(change, payload).status_code, 200)
        self.assertEqual(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", waiting), self.staff[0])
        self.assertEqual(self.client.post(change, payload).status_code, 409)

    def test_category_names_are_company_scoped_and_keep_ticket_reply_and_route_ids(self):
        category = self.categories[0]
        path = reverse("assignment:category-routes")
        rename = path + "?rename=" + category
        other = self.insert("INSERT INTO company(email_domain,domain_id) VALUES (%s,%s) RETURNING company_id",
                            f"other-{self.tenant}.test", self.domain)
        event, ticket = self.ticket()
        self.result(event, category)
        actor = {"company_id": self.company, "staff_user_id": self.staff[0], "team_id": self.teams[0]}
        reply = preferences.create_reply(self.cursor, actor, {
            "category_id": category, "name": "배송 안내", "body": "발송일을 확인하겠습니다.",
        }, None)
        self.assertIn("배송 지연", self.client.get(rename).text)
        self.assertEqual(self.client.get(path + "?rename=" + str(uuid4())).status_code, 404)
        for invalid in ("   ", "배송 지연", "환불 지연"):
            self.assertEqual(self.client.post(rename, {"previous": "배송 지연", "name": invalid}).status_code, 422)
        success = self.client.post(rename, {"previous": "배송 지연", "name": " 발송 지연 "}, follow=True)
        self.assertEqual(success.status_code, 200)
        self.assertIn("발송 지연", success.text)
        self.assertEqual(self.client.post(rename, {"previous": "배송 지연", "name": "잘못된 변경"}).status_code, 422)
        self.assertIn("발송 지연", self.client.get("/tickets/", {"view": "all"}, follow=True).text)
        self.assertIn("발송 지연", self.client.get(f"/tickets/{ticket}/", follow=True).text)
        self.assertEqual(preferences.visible_replies(self.cursor, actor, reply_id=reply)[0]["category_name"], "발송 지연")
        self.assertIn("배송 지연", dict(preferences.categories(self.cursor, other)).values())
        self.assertEqual(self.insert("SELECT name FROM category WHERE category_id=%s", category), "배송 지연")
        self.cursor.execute("SELECT category_id::text,assigned_team_id::text FROM ticket WHERE ticket_id=%s", (ticket,))
        self.assertEqual(self.cursor.fetchone(), (category, self.teams[0]))
        self.assertEqual(self.insert("SELECT team_id FROM ticket_category_team_route WHERE company_id=%s AND category_id=%s",
                                     self.company, category), self.teams[0])
        self.assertEqual(self.client.post(rename, {"previous": "발송 지연", "name": "배송 지연"}).status_code, 302)
        self.assertEqual(self.insert("SELECT count(*) FROM company_category_name WHERE company_id=%s", self.company), 0)

    def ticket(self, *, sender=None, thread="thread"):
        event_id = str(uuid4())
        self.cursor.execute("INSERT INTO voc.bronze_message VALUES(%s,%s,'gmail','account',%s,'qa',now(),'{}','{}')",
                            (event_id, self.tenant, event_id))
        self.cursor.execute("""
            INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,
                source_message_id,source_conversation_id,message_kind,sender_ref,body_text,body_version,received_at,source_metadata_json)
            VALUES (4,%s,%s,'gmail','account',%s,%s,'customer_inquiry',%s,'배송 상담',1,now(),
                   '{"label_ids":[],"to_addresses":[]}')
        """, (event_id, self.tenant, event_id, thread, sender or event_id))
        ticket_id = self.insert("SELECT ticket_id FROM ticket WHERE source_event_id=%s", event_id)
        return event_id, ticket_id

    def result(self, event_id, category_id, body_version=1, status=200):
        response = self.client.post(RESULT_URL, {
            "company_uuid": self.company, "event_id": event_id, "category_uuid": category_id,
            "preprocess_version": 1, "body_version": body_version,
        }, content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {TEST_TOKEN}")
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    parent = "1574583810085879871"
    guild = "1567812692176019546"

    def enable_discord(self):
        channel = self.insert("INSERT INTO channel(company_id,type,name) VALUES (%s,'discord','문의') RETURNING channel_id",
                              self.company)
        self.cursor.execute("INSERT INTO voc.ticket_source_connection VALUES (%s,'discord',%s,%s,%s,%s,now())",
                            (self.tenant, self.guild, self.parent, self.company, channel))

    def discord_message(self, message, room, *, root=None, category=None, include_category=True,
                        received=None, body="문의 본문", attachment=False):
        event = str(uuid4())
        context = {"channel_id": room, "is_thread": bool(root)}
        if attachment:
            context["attachment_only"] = True
        if root:
            context.update(form_parent=self.parent, form_root=root, form_requester="42")
            if root == message:
                context["form_title"] = "문의 제목"
            if include_category:
                context["form_category_id"] = category or self.categories[0]
        self.cursor.execute("""
            INSERT INTO voc.bronze_message VALUES (%s,%s,'discord',%s,%s,'discord_gateway',coalesce(%s::timestamptz,now()),%s,'{}')
        """, (event, self.tenant, self.guild, message, received, Json(context)))
        self.cursor.execute("INSERT INTO voc.standardize_outbox(event_id) VALUES (%s)", (event,))
        self.cursor.execute("""
            INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,
                source_message_id,source_conversation_id,source_channel_id,message_kind,sender_ref,body_text,body_version,
                received_at,source_metadata_json) VALUES (4,%s,%s,'discord',%s,%s,%s,%s,'unknown','42',%s,1,coalesce(%s::timestamptz,now()),'{}')
        """, (event, self.tenant, self.guild, message, room, room, body, received))
        self.assertEqual(self.insert("SELECT verified_message_kind FROM voc.standardize_outbox WHERE event_id=%s", event),
                         "customer_inquiry" if root else None)
        self.cursor.execute("UPDATE voc.silver_message SET message_kind='customer_inquiry' WHERE event_id=%s", (event,))
        return event

    def enable_agent_fixture(self):
        self.enable_discord()
        self.cursor.execute("""UPDATE voc.ticket_source_connection SET auto_customer_start_at='2025-12-22 12:00+09'
                               WHERE company_id=%s AND source_channel_type='discord'""", (self.company,))
        self.cursor.execute("""INSERT INTO voc.agent_watch(service,enabled_at,last_checked_at)
                               VALUES('discord-agent','2025-12-22 13:00+09',now())""")
        self.addCleanup(self.cursor.execute, "DELETE FROM voc.agent_watch")

    def test_attachment_reason_is_staff_page_only(self):
        self.enable_agent_fixture()
        event = self.discord_message("8661","86610",root="8661",received="2025-12-22 14:00+09",attachment=True)
        ticket = self.insert("SELECT ticket_id FROM ticket WHERE source_event_id=%s",event)
        page = self.client.get(f"/tickets/{ticket}/")
        self.assertEqual(page.text.count("첨부 파일 확인 필요"),1)
        api = self.client.get(f"/api/tickets/{ticket}")
        self.assertEqual(api.status_code,200)
        self.assertNotIn("ATTACHMENT_REQUIRED",api.text)
        self.assertEqual(self.insert("SELECT count(*) FROM ticket_message WHERE ticket_id=%s AND sender_type<>'customer'",ticket),0)

    def test_agent_queue_failure_and_concurrent_handoff(self):
        self.enable_agent_fixture()
        event = self.discord_message("980", "9800", root="980", received="2025-12-22 14:00+09")
        ticket = self.insert("SELECT ticket_id FROM ticket WHERE source_event_id=%s", event)
        self.cursor.execute("""
            CREATE OR REPLACE FUNCTION pg_temp.fail_queue() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'injected failure'; END $$;
            CREATE TRIGGER inject_failure BEFORE INSERT ON voc.ticket_analysis_outbox
            FOR EACH ROW EXECUTE FUNCTION pg_temp.fail_queue()
        """)
        try:
            with self.assertRaisesRegex(psycopg2.Error, "injected failure"):
                self.cursor.execute("SELECT voc.handoff_agent(%s,%s,1,'CUSTOMER_REQUEST')", (self.company, ticket))
        finally:
            self.cursor.execute("DROP TRIGGER inject_failure ON voc.ticket_analysis_outbox")
        self.assertEqual(self.insert("SELECT agent_state FROM ticket WHERE ticket_id=%s", ticket), "PENDING")
        self.assertEqual(self.insert("SELECT count(*) FROM voc.agent_handoff WHERE ticket_id=%s", ticket), 0)
        self.assertEqual(self.insert("SELECT count(*) FROM voc.model_text_history WHERE event_id=%s", event), 0)
        gate = Barrier(3, timeout=5)

        def handoff(reason):
            with closing(psycopg2.connect(self.dsn)) as cn, cn.cursor() as cur:
                cn.autocommit = True
                gate.wait()
                for revision in (1, 2):
                    cur.execute("SELECT voc.handoff_agent(%s,%s,%s,%s)", (self.company, ticket, revision, reason))
                    if cur.fetchone()[0]:
                        return reason

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(handoff, r) for r in ("CUSTOMER_REQUEST", "UNRESOLVED")]
            gate.wait()
            follow = self.discord_message("981", "9800", root="980", received="2025-12-22 14:01+09")
            reasons = [r.result(timeout=10) for r in results]
        self.assertEqual(reasons.count(None), 1)
        self.assertIn(self.insert("SELECT reason_code FROM voc.agent_handoff WHERE ticket_id=%s", ticket), reasons)
        self.assertEqual(self.insert("SELECT count(*) FROM ticket_message WHERE source_event_id=%s", follow), 1)
        self.assertEqual(self.insert("SELECT count(*) FROM ticket_message WHERE ticket_id=%s", ticket), 2)

    def test_agent_handoff_releases_form_despite_softening_failure(self):
        from apps.semantic.worker import source_text
        self.enable_agent_fixture()
        for i, state in enumerate(("CLOSED", "EXPIRED", "PENDING")):
            root = str(900+i)
            event = self.discord_message(root, root+"0", root=root, received="2025-12-22 14:00+09", body="처음")
            ticket = self.insert("SELECT ticket_id FROM ticket WHERE source_event_id=%s", event)
            if state != "PENDING":
                self.cursor.execute("UPDATE ticket SET agent_state=%s,agent_closed_at=now() WHERE ticket_id=%s",
                                    (state, ticket))
            for _ in range(2):
                self.assertFalse(assign_form_tickets(self.company))
                self.cursor.execute("SELECT voc.queue_ticket_embedding(%s)", (ticket,))
                self.assertIsNone(source_text(ticket, None))
                self.assertEqual(self.insert("SELECT count(*) FROM voc.embedding_item WHERE ticket_id=%s", ticket), 0)
        page = self.client.get(f"/tickets/{ticket}/")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('id="detail-self-assign"', page.text)
        self.assertIn(self.client.post(f"/tickets/{ticket}/close/").status_code,(403,404,409))
        from unittest.mock import patch
        with patch("apps.tickets.delivery.request_json") as network:
            reply = self.client.post(f"/api/tickets/{ticket}/messages", {
                "message_type":"reply","body":"강제 답변","request_key":str(uuid4())},content_type="application/json")
            self.assertIn(reply.status_code,(403,404,409))
            network.assert_not_called()
        from django.urls import reverse
        response = self.client.post(reverse("tickets:self-assign", args=[ticket]), {"assignment_reason":"강제 인수"})
        self.assertIn(response.status_code, (403,404,409,422))
        self.assertIsNone(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s",ticket))
        for i in range(5):
            self.discord_message(str(950+i), root+"0", root=root, received=f"2025-12-22 14:0{i+1}+09",
                                 body="부정" * 1800)
        self.cursor.execute("""INSERT INTO ticket_message(ticket_id,body,sender_type,message_type,created_at)
                               VALUES (%s,'내부','staff','memo',now())""", (ticket,))
        run = self.insert("""INSERT INTO voc.agent_run(ticket_id,revision,worker_id,build_revision,outcome,started_at,finished_at)
                             VALUES(%s,6,gen_random_uuid(),'fixture','ASK',now(),clock_timestamp()) RETURNING run_id""", ticket)
        self.cursor.execute("""INSERT INTO ticket_message(ticket_id,body,sender_type,message_type,created_at,
                               agent_run_id,agent_kind,request_key,delivery_status,sent_at,provider_message_id)
                               SELECT %s,'추가질문','agent','reply',now(),run_id,'ASK',gen_random_uuid(),'sent',now(),'79'
                               FROM voc.agent_run WHERE run_id=%s""", (ticket,run))
        self.discord_message("960", root+"0", root=root, received="2025-12-22 18:00+09", body="마지막")
        self.assertEqual(self.insert("SELECT agent_state FROM ticket WHERE ticket_id=%s", ticket), "PENDING")
        self.assertTrue(self.insert("SELECT voc.handoff_agent(%s,%s,7,'CUSTOMER_REQUEST')", self.company, ticket))
        self.cursor.execute("""UPDATE voc.ticket_message_analysis SET sentiment_state='succeeded',
                               sentiment='부정',softening_state='failed' WHERE event_id=%s""", (event,))
        self.assertEqual(self.cursor.rowcount, 1)
        page = self.client.get(f"/tickets/{ticket}/")
        self.assertEqual(page.text.count("data-agent-handoff"), 1)
        self.assertIn("CUSTOMER_REQUEST", page.text)
        self.assertIn("<strong>Agent</strong>", page.text)
        self.assertEqual(source_text(ticket, None)[2], "\n".join(["처음"]+["부정"*1800]*5+["마지막"]))
        self.assertTrue(assign_form_tickets(self.company))
        self.assertFalse(assign_form_tickets(self.company))
        self.assertEqual(self.insert("SELECT category_id::text FROM ticket WHERE ticket_id=%s", ticket), self.categories[0])
        self.assertIsNotNone(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", ticket))

    def test_thread_only_projection_and_form_assignment(self):
        self.enable_discord()
        # An old queued parent message stays out even when its Silver kind was already confirmed.
        self.discord_message("100", self.parent)
        reply = self.discord_message("201", "20", root="200")
        self.assertEqual(self.insert("SELECT reason FROM voc.ticket_projection_issue WHERE event_id=%s", reply),
                         "discord_form_root_pending")
        root = self.discord_message("200", "20", root="200")
        ticket = self.insert("SELECT ticket_id FROM ticket WHERE source_event_id=%s", root)
        self.assertEqual(self.insert("SELECT count(*) FROM ticket WHERE company_id=%s", self.company), 1)
        self.assertEqual(self.insert("SELECT count(*) FROM ticket_message WHERE ticket_id=%s", ticket), 2)
        self.assertEqual(self.insert("SELECT array_agg(analysis_kind ORDER BY analysis_kind) FROM voc.ticket_analysis_outbox WHERE event_id=%s",
                                     root), ["embedding", "sentiment"])
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=false WHERE staff_user_id=%s", (self.staff[0],))
        self.assertTrue(assign_form_tickets(self.company))
        self.cursor.execute("SELECT assigned_team_id::text,assignee_id::text FROM ticket WHERE ticket_id=%s", (ticket,))
        self.assertEqual(self.cursor.fetchone(), (self.teams[0], self.staff[1]))
        self.assertFalse(assign_form_tickets(self.company))
        self.cursor.execute("UPDATE ticket SET status='답변완료' WHERE ticket_id=%s", (ticket,))
        self.cursor.execute("SELECT voc.project_ticket(%s)", (reply,))
        self.assertEqual(self.insert("SELECT status FROM ticket WHERE ticket_id=%s", ticket), "답변완료")
        self.discord_message("202", "20", root="200")
        self.assertEqual(self.insert("SELECT status FROM ticket WHERE ticket_id=%s", ticket), "미처리")
        self.assertEqual(self.insert("SELECT count(*) FROM ticket_message WHERE ticket_id=%s", ticket), 3)
        later = self.discord_message("300", "30", root="300")
        self.assertEqual(self.insert("SELECT inquiry_state FROM ticket WHERE source_event_id=%s", later), "standalone")
        self.assertTrue(assign_form_tickets(self.company))
        self.assertFalse(assign_form_tickets(self.company))  # The sole eligible counselor is at capacity.
        self.assertIsNone(self.insert("SELECT assignee_id FROM ticket WHERE source_event_id=%s", later))
        self.cursor.execute("UPDATE ticket SET status='답변완료' WHERE ticket_id=%s", (ticket,))
        self.assertTrue(assign_form_tickets(self.company))
        self.assertEqual(self.insert("SELECT assignee_id FROM ticket WHERE source_event_id=%s", later), self.staff[1])
        self.assertEqual(self.insert("""SELECT count(*) FROM ticket_event JOIN event_type USING(event_type_id)
                                       WHERE ticket_id=%s AND code='assigned'""", ticket), 1)
        self.assertFalse(assign_form_tickets(self.company))

    def test_uncategorized_forms_get_classified_and_replies_stay_with_their_thread(self):
        self.enable_discord()
        reply = self.discord_message("201", "20", root="200", include_category=False)
        first = self.discord_message("200", "20", root="200", include_category=False)
        second = self.discord_message("300", "30", root="300", include_category=False)
        for event in (first, second):
            self.cursor.execute("""SELECT title,category_id,is_category_manual,category_status,inquiry_state
                                   FROM ticket WHERE source_event_id=%s""", (event,))
            self.assertEqual(self.cursor.fetchone(), ("문의 제목", None, False, "pending", "standalone"))
            self.assertEqual(self.insert("""SELECT array_agg(analysis_kind ORDER BY analysis_kind)
                                            FROM voc.ticket_analysis_outbox WHERE event_id=%s""", event),
                             ["category", "embedding", "sentiment"])
        self.cursor.execute("SELECT voc.project_ticket(%s)", (reply,))
        self.assertEqual(self.insert("""SELECT count(*) FROM ticket_message m JOIN ticket t USING(ticket_id)
                                        WHERE t.source_event_id=%s AND m.source_event_id=%s""", first, reply), 1)
        self.assertEqual(self.insert("SELECT count(*) FROM ticket WHERE company_id=%s", self.company), 2)
        self.assertFalse(assign_form_tickets(self.company))
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=false WHERE staff_user_id=%s", (self.staff[0],))
        self.result(first, self.categories[0])
        self.assertEqual(self.insert("SELECT assignee_id FROM ticket WHERE source_event_id=%s", first), self.staff[1])

    def test_discord_sentiment_review_yields_only_to_new_negative_messages(self):
        self.enable_discord()
        self.cursor.execute("""
            UPDATE voc.ticket_source_connection SET discord_message_analysis_from=clock_timestamp()
            WHERE source_company_id=%s AND source_channel_type='discord'
        """, (self.tenant,))
        root = self.discord_message("800", "80", root="800")
        ticket = self.insert("SELECT ticket_id FROM ticket WHERE source_event_id=%s", root)
        self.cursor.execute("""
            UPDATE ticket SET assignee_id=%s,sentiment='긍정',sentiment_status='succeeded' WHERE ticket_id=%s
        """, (self.staff[0], ticket))

        def classify(event, sentiment):
            self.cursor.execute("""
                UPDATE voc.ticket_message_analysis SET sentiment_state='succeeded',sentiment=%s,
                    softening_state=CASE WHEN %s='부정' THEN 'pending' END WHERE event_id=%s
            """, (sentiment, sentiment, event))
            self.assertEqual(self.cursor.rowcount, 1)

        def verify_display(sentiment):
            self.assertEqual(self.insert("SELECT sentiment FROM ticket WHERE ticket_id=%s", ticket), sentiment)
            detail = self.client.get(f"/api/tickets/{ticket}/inquiry-display")
            self.assertEqual(detail.status_code, 200, detail.content)
            self.assertEqual(detail.json()["ticket"]["sentiment_label"], sentiment)
            negative_list = self.client.get("/api/tickets", {"sentiment": "부정"})
            self.assertEqual(negative_list.status_code, 200, negative_list.content)
            self.assertEqual(ticket in [row["ticket_uuid"] for row in negative_list.json()["items"]],
                             sentiment == "부정")

        def review(sentiment):
            response = self.client.post(f"/tickets/{ticket}/category/", {"sentiment": sentiment})
            self.assertEqual(response.status_code, 302, response.content)
            verify_display(sentiment)

        old_negative = self.discord_message("801", "80", root="800")
        old_pending = self.discord_message("802", "80", root="800")
        classify(old_negative, "부정")
        verify_display("부정")
        review("긍정")
        classify(old_pending, "부정")
        verify_display("긍정")
        classify(self.discord_message("803", "80", root="800"), "중립")
        verify_display("긍정")
        classify(self.discord_message("804", "80", root="800"), "부정")
        verify_display("부정")
        review("긍정")
        review("중립")
        classify(self.discord_message("805", "80", root="800"), "긍정")
        verify_display("중립")
        classify(self.discord_message("806", "80", root="800"), "부정")
        verify_display("부정")
        self.assertEqual(self.insert("""
            SELECT array_agg(detail_json->>'sentiment_after' ORDER BY created_at)
            FROM ticket_event JOIN event_type USING(event_type_id)
            WHERE ticket_id=%s AND code='ticket_sentiment_changed'
        """, ticket), ["긍정", "긍정", "중립"])

    def test_message_sentiment_review_keeps_ticket_and_softening_in_sync(self):
        self.enable_discord()
        self.cursor.execute("UPDATE voc.ticket_source_connection SET discord_message_analysis_from=now() "
                            "WHERE source_company_id=%s AND source_channel_type='discord'", (self.tenant,))
        root = self.discord_message("900", "90", root="900")
        self.cursor.execute("""
            UPDATE voc.bronze_message SET context_json=context_json||'{"form_title":"ORD-900 문의 제목"}'::jsonb
            WHERE event_id=%s
        """, (root,))
        followup = self.discord_message("901", "90", root="900")
        ticket = self.insert("SELECT ticket_id FROM ticket WHERE source_event_id=%s", root)
        self.cursor.execute("UPDATE ticket SET assignee_id=%s WHERE ticket_id=%s", (self.staff[0], ticket))
        self.cursor.execute("""
            UPDATE voc.ticket_message_analysis SET sentiment_state='succeeded',sentiment='긍정'
            WHERE event_id IN (%s,%s)
        """, (root, followup))
        ticket_form = f"/tickets/{ticket}/category/"
        self.assertEqual(self.client.post(ticket_form, {"sentiment": "중립"}).status_code, 302)

        def review(event, sentiment, version="1:1", status=204):
            message = self.insert("SELECT ticket_message_id FROM ticket_message WHERE source_event_id=%s", event)
            response = self.client.post(f"/api/tickets/{ticket}/messages/{message}/sentiment", {
                "sentiment": sentiment, "analysis_version": version,
            }, content_type="application/json")
            self.assertEqual(response.status_code, status, response.content)

        def stored_sentiment():
            return self.insert("SELECT sentiment FROM ticket WHERE ticket_id=%s", ticket)

        def stored_message(event):
            self.cursor.execute("""
                SELECT sentiment,softening_state,softened_title,softened_body FROM voc.ticket_message_analysis
                WHERE event_id=%s
            """, (event,))
            return self.cursor.fetchone()

        review(root, "부정", version="1:2", status=409)
        review(root, "부정")
        self.assertEqual(stored_sentiment(), "부정")
        self.assertEqual(stored_message(root), ("부정", "pending", None, None))
        self.cursor.execute("UPDATE voc.ticket_message_analysis SET softening_ready_at='-infinity' WHERE event_id=%s", (root,))
        def canary_result(title, body, *, event_id, trace):
            self.assertEqual((title, body, event_id), ("ORD-900 문의 제목", "문의 본문", UUID(root)))
            trace.update(route="canary", model="rewrite-v1", requested_model="rewrite-v1", input_title=title,
                         fallbacks=[{"route": "gemma", "reason": "timeout", "field": "-"}])
            return {"title": "순화 제목", "body": "순화 본문"}

        with (
            patch.object(softening, "request_softening", side_effect=canary_result) as rewrite,
            self.assertLogs(softening.LOGGER, level="INFO") as logs,
        ):
            self.assertTrue(softening.process_one())
            rewrite.assert_called_once()
        self.assertIn("body_version=1 preprocess_version=1 attempt=1 route=canary model='rewrite-v1'", logs.output[0])
        self.assertEqual(stored_message(root), ("부정", "succeeded", "순화 제목", "순화 본문"))
        self.cursor.execute("""
            SELECT softening_trace FROM voc.ticket_message_analysis WHERE event_id=%s AND body_version=1 AND preprocess_version=1
        """, (root,))
        saved = self.cursor.fetchone()[0]
        self.assertEqual((saved["route"], saved["model"], saved["requested_model"]), ("canary", "rewrite-v1", "rewrite-v1"))
        self.assertTrue(saved["recorded_at"])
        trace = self.client.get("/lineage/", {"view": "flow", "target": "ai", "kind": "softening", "ticket": ticket})
        self.assertEqual(trace.status_code, 200)
        for text in ("Canary · rewrite-v1", "요청 모델", "Gemma 전환 사유", "ORD-900 문의 제목", "순화 본문"):
            self.assertIn(text, trace.text)
        self.assertEqual(self.client.get("/lineage/", {
            "view": "flow", "target": "ai", "kind": "softening", "ticket": uuid4(),
        }).status_code, 404)
        self.assertEqual(self.client.post(ticket_form, {"sentiment": "긍정"}).status_code, 302)
        detail = self.client.get(reverse("tickets:detail", args=[ticket]))
        self.assertEqual(detail.status_code, 200)
        html = detail.content.decode()
        for sentiment in ("부정", "긍정"):
            self.assertEqual(html.count(f'data-inquiry-sentiment-badge data-emotion="{sentiment}"'), 1)
        self.assertEqual(self.insert("""
            SELECT detail_json->>'sentiment_before' FROM ticket_event JOIN event_type USING(event_type_id)
            WHERE ticket_id=%s AND code='ticket_sentiment_changed' ORDER BY created_at DESC LIMIT 1
        """, ticket), "부정")
        review(root, "중립")
        self.assertEqual(stored_message(root), ("중립", None, None, None))
        self.cursor.execute("""
            SELECT t.title,m.body FROM voc.ticket_display t JOIN voc.ticket_message_display m USING(ticket_id)
            WHERE m.source_event_id=%s
        """, (root,))
        self.assertEqual(self.cursor.fetchone(), ("ORD-900 문의 제목", "문의 본문"))

        review(followup, "부정")
        self.assertEqual(stored_sentiment(), "부정")
        self.cursor.execute("UPDATE voc.ticket_message_analysis SET softening_ready_at='-infinity' WHERE event_id=%s", (followup,))
        worked, job = softening.claim()
        self.assertTrue(worked)
        self.assertEqual((str(job["event_id"]), job["title"]), (followup, None))
        review(followup, "중립")
        with (patch.object(softening, "claim", return_value=(True, job)),
              patch.object(softening, "request_softening", return_value={"body": "늦게 도착한 순화 본문"})):
            self.assertTrue(softening.process_one())
        self.assertEqual(stored_message(followup), ("중립", None, None, None))
        self.assertEqual(stored_sentiment(), "긍정")

    def test_softening_comparison_keeps_retries_and_records_result_sql_errors(self):
        self.enable_discord()
        self.cursor.execute("UPDATE voc.ticket_source_connection SET discord_message_analysis_from=now() "
                            "WHERE source_company_id=%s AND source_channel_type='discord'", (self.tenant,))
        event = self.discord_message("920", "92", root="920")
        ticket = self.insert("SELECT ticket_id FROM ticket WHERE source_event_id=%s", event)
        self.cursor.execute("""
            UPDATE voc.ticket_message_analysis SET sentiment_state='succeeded',sentiment='부정',
                softening_state='pending',softening_ready_at='-infinity' WHERE event_id=%s
        """, (event,))

        def succeed(title, body, *, event_id, trace):
            trace.update(route="gemma", model="rewrite-v1")
            return {"body": "저장된 순화 본문"}

        with patch.object(softening, "request_softening", side_effect=succeed):
            self.assertTrue(softening.process_one())

        self.cursor.execute("""
            UPDATE voc.ticket_message_analysis SET softening_state='pending',softened_body=NULL,
                softening_ready_at='-infinity' WHERE event_id=%s
        """, (event,))

        def invalid_result(title, body, *, event_id, trace):
            trace.update(route="canary", model="rewrite-v2")
            return {"title": "private-input-" * 10, "body": "미저장 결과"}

        with patch.object(softening, "request_softening", side_effect=invalid_result), self.assertRaises(DataError):
            softening.process_one()

        self.cursor.execute("""
            SELECT sqlstate,statement FROM voc.ticket_processing_db_error WHERE company_id=%s AND event_id=%s
        """, (self.company, event))
        sqlstate, statement = self.cursor.fetchone()
        self.assertEqual(sqlstate, "22001")
        self.assertIn("UPDATE voc.ticket_message_analysis", statement)
        self.assertNotIn("private-input-", statement)

        self.cursor.execute("UPDATE voc.ticket_message_analysis SET softening_ready_at='-infinity' WHERE event_id=%s",
                            (event,))

        def fail_rewrite(title, body, *, event_id, trace):
            trace.update(route="canary", model="rewrite-v2")
            raise softening.RewriteError("blame_retained", "body")

        with patch.object(softening, "request_softening", side_effect=fail_rewrite):
            self.assertTrue(softening.process_one())

        self.cursor.execute("""
            SELECT run_id,attempt_no,outcome,softened_body FROM voc.ticket_softening_run
            WHERE company_id=%s AND event_id=%s ORDER BY attempt_no
        """, (self.company, event))
        before, after = self.cursor.fetchall()
        self.assertEqual(before[1:], (1, "succeeded", "저장된 순화 본문"))
        self.assertEqual(after[1:], (3, "failed", None))
        self.cursor.execute("UPDATE public.staff_user SET role='super_admin' WHERE staff_user_id=%s", (self.staff[0],))
        url = "/lineage/"
        query = {"view": "flow", "target": "ticket", "q": ticket, "panel": "history"}
        listing = self.client.get(url, query)
        self.assertEqual(listing.status_code, 200)
        self.assertIn('data-map-history-tab', listing.text)
        self.assertIn('data-map-history-panel', listing.text)
        self.assertNotIn('id="softening-comparison"', listing.text)
        self.assertIn("SQLSTATE 22001", listing.text)
        comparison = self.client.get(url, dict(query, compare="1"))
        self.assertEqual(comparison.status_code, 200)
        body = comparison.text.split('id="softening-comparison"', 1)
        self.assertEqual(len(body), 2)
        self.assertIn("저장된 순화 본문", body[1])
        self.assertIn("blame_retained", body[1])
        self.assertIn(f"이전 실행 · 실행 #{before[0]}", body[1])
        self.assertIn(f"이후 실행 · 실행 #{after[0]}", body[1])
        self.assertEqual(body[1].count("<dt>처리 시각</dt>"), 2)
        self.assertLess(body[1].index("rewrite-v1"), body[1].index("rewrite-v2"))
        main = html.fromstring(listing.text).get_element_by_id("main-content")
        self.assertFalse(main.xpath('.//input[@type="radio"]'))
        self.assertIn("UPDATE", listing.text)


        for label in ("사용자 ID", "작업 매개변수", "노트북"):
            self.assertIn(label, listing.text)
        filtered = self.client.get(url, dict(query, history_operation="sql_error", history_actor="system"))
        self.assertIn("<summary>SQLSTATE 22001</summary>", filtered.text)
        self.assertNotIn('name="before_run"', filtered.text)
        self.assertNotIn("<summary>rewrite-v1</summary>", filtered.text)
        run_filter = self.client.get(url, dict(query, history_run=before[0]))
        self.assertIn("<summary>rewrite-v1</summary>", run_filter.text)
        self.assertNotIn("<summary>rewrite-v2</summary>", run_filter.text)
        today = timezone.localdate().isoformat()
        same_day = self.client.get(url, dict(query, history_from=today, history_to=today))
        self.assertIn("<summary>rewrite-v1</summary>", same_day.text)
        self.assertIn("<summary>rewrite-v2</summary>", same_day.text)
        self.assertIn('type="date"', same_day.text)
        self.assertNotIn('type="datetime-local"', same_day.text)
        wrong_range = self.client.get(url, dict(query, history_from="2099-01-02", history_to="2099-01-01"))
        self.assertIn("종료일은 시작일 이후여야 합니다.", wrong_range.text)

        response = self.client.get(url, dict(query, before_run=before[0], after_run=after[0]))
        self.assertEqual(response.status_code, 200)
        for label in ("순화 결과 비교", "rewrite-v1", "rewrite-v2", "저장된 순화 본문", "blame_retained", "SQLSTATE 22001"):
            self.assertIn(label, response.text)
        self.assertNotIn("private-input-", response.text)

        invalid = self.client.get(url, dict(query, before_run=before[0], after_run=before[0]))
        self.assertIn("서로 다른 실행 두 건", invalid.text)
        old_link = self.client.get(url, dict(query, panel="softening", before_run=before[0], after_run=after[0]))
        self.assertEqual(old_link.status_code, 302)
        self.assertIn("panel=history", old_link.url)

    def test_web_reply_to_discord_form_and_customer_followup(self):
        self.check_web_reply_round_trip(include_category=True)

    def test_web_reply_after_automatic_form_classification(self):
        self.check_web_reply_round_trip(include_category=False)

    def check_web_reply_round_trip(self, *, include_category):
        self.enable_discord()
        root = self.discord_message("700", "70", root="700", include_category=include_category)
        ticket = self.insert("SELECT ticket_id FROM ticket WHERE source_event_id=%s", root)
        if include_category:
            self.cursor.execute("UPDATE ticket SET assignee_id=%s WHERE ticket_id=%s", (self.staff[0], ticket))
        else:
            self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=false WHERE staff_user_id=%s", (self.staff[1],))
            self.result(root, self.categories[0])
            self.assertEqual(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", ticket), self.staff[0])
        self.discord_message("701", "70", root="700", include_category=include_category)
        endpoint = reverse("tickets:messages", args=[ticket])
        data = {"message_type": "reply", "body": "배송 상태를 확인했습니다.", "request_key": str(uuid4())}
        with TemporaryDirectory() as folder:
            token = Path(folder) / "discord_token"
            token.write_text("test-bot-token\n")
            with (patch.dict(os.environ, {"TASK3_REPLY_CONNECTIONS": "", "VOC_DISCORD_REPLY_SOURCE_COMPANY": self.tenant,
                                          "VOC_DISCORD_REPLY_PARENT_ID": self.parent}),
                  patch("apps.tickets.delivery.TEAM_DISCORD_TOKEN", token),
                  patch("apps.tickets.delivery.request_json", side_effect=[
                      {"id": "70", "type": 12, "parent_id": self.parent, "guild_id": self.guild},
                      {"id": "702", "channel_id": "70"},
                  ]) as discord):
                self.assertEqual(self.client.post(endpoint, data).status_code, 302)
                self.assertEqual(self.client.post(endpoint, data).status_code, 302)
                self.assertEqual(discord.call_count, 2)
                lookup = discord.call_args_list[0]
                self.assertEqual(lookup.args, ("https://discord.com/api/v10/channels/70",))
                self.assertEqual(lookup.kwargs, {"authorization": "Bot test-bot-token"})
                url, raw, content_type, auth = discord.call_args.args
                self.assertEqual((url, content_type, auth),
                                 ("https://discord.com/api/v10/channels/70/messages", "application/json", "Bot test-bot-token"))
                self.assertEqual(json.loads(raw), {"content": data["body"], "allowed_mentions": {"parse": [], "replied_user": False},
                                                   "message_reference": {"message_id": "701", "fail_if_not_exists": True}})
                memo = dict(data, message_type="memo", request_key=str(uuid4()))
                self.assertEqual(self.client.post(endpoint, memo).status_code, 302)
                self.assertEqual(discord.call_count, 2)
        self.cursor.execute("""
            SELECT delivery_status,provider_message_id,t.status FROM ticket t JOIN ticket_message m USING(ticket_id)
            WHERE t.ticket_id=%s AND m.request_key=%s
        """, (ticket, data["request_key"]))
        self.assertEqual(self.cursor.fetchone(), ("sent", "702", "답변완료"))
        followup = self.discord_message("703", "70", root="700", include_category=include_category)
        self.assertEqual(self.insert("SELECT ticket_id FROM ticket_message WHERE source_event_id=%s", followup), ticket)
        self.assertEqual(self.insert("SELECT status FROM ticket WHERE ticket_id=%s", ticket), "미처리")

    def test_team_reply_rejects_another_thread_and_legacy_parent(self):
        self.enable_discord()
        root = self.discord_message("800", "80", root="800")
        ticket = self.insert("SELECT ticket_id FROM ticket WHERE source_event_id=%s", root)
        self.cursor.execute("UPDATE ticket SET assignee_id=%s WHERE ticket_id=%s", (self.staff[0], ticket))
        other = self.discord_message("900", "90", root="900")
        self.cursor.execute("UPDATE ticket_message SET ticket_id=%s WHERE source_event_id=%s", (ticket, other))

        def assert_rejected():
            payload = {"message_type": "reply", "body": "답변", "request_key": str(uuid4())}
            with patch("apps.tickets.delivery.send_reply") as send:
                response = self.client.post(f"/api/tickets/{ticket}/messages", payload, content_type="application/json")
                self.assertEqual(response.status_code, 409, response.content)
                self.assertIn("REPLY_ROUTE_UNAVAILABLE", response.text)
                send.assert_not_called()

        assert_rejected()
        # An unregistered latest message must not silently fall back to the earlier form.
        self.cursor.execute("UPDATE voc.bronze_message SET context_json=context_json-'form_parent' WHERE event_id=%s",
                            (other,))
        assert_rejected()
        # Represent a ticket created from parent chat before the form-only change.
        self.cursor.execute("DELETE FROM ticket_message WHERE source_event_id=%s", (other,))
        self.cursor.execute("UPDATE voc.bronze_message SET context_json=%s WHERE event_id=%s",
                            (Json({"channel_id": self.parent, "is_thread": False}), root))
        self.cursor.execute("UPDATE voc.silver_message SET source_channel_id=%s,source_conversation_id='800' WHERE event_id=%s",
                            (self.parent, root))
        assert_rejected()

    def test_concurrent_form_assignment_respects_capacity(self):
        self.enable_discord()
        for n in range(3):
            root = str(500 + n)
            self.discord_message(root, str(50 + n), root=root)
        start = Barrier(2)

        def run_worker():
            try:
                start.wait(timeout=5)
                return assign_form_tickets(self.company)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(run_worker) for _ in range(2)]
            self.assertEqual(sum(result.result(timeout=10) for result in results), 1)
        self.cursor.execute("""
            SELECT count(*),count(assignee_id),count(distinct assignee_id),count(assigned_team_id)
            FROM ticket WHERE company_id=%s
        """, (self.company,))
        self.assertEqual(self.cursor.fetchone(), (3, 2, 2, 3))
        self.assertEqual(self.insert("""
            SELECT count(*) FROM ticket_event e JOIN event_type et USING(event_type_id)
            JOIN ticket t USING(ticket_id) WHERE t.company_id=%s AND et.code='assigned'
        """, self.company), 2)

    def test_route_removed_after_submission_waits_for_mapping(self):
        self.enable_discord()
        root = self.discord_message("400", "40", root="400", category=self.categories[2])
        self.assertFalse(assign_form_tickets(self.company))
        self.assertIsNone(self.insert("SELECT assigned_team_id FROM ticket WHERE source_event_id=%s", root))
        self.cursor.execute("INSERT INTO ticket_category_team_route VALUES (%s,%s,%s,%s)",
                            (self.company, self.domain, self.categories[2], self.teams[1]))
        self.assertTrue(assign_form_tickets(self.company))
        self.assertEqual(self.insert("SELECT assigned_team_id FROM ticket WHERE source_event_id=%s", root), self.teams[1])
        self.assertEqual(self.insert("SELECT count(*) FROM ticket WHERE company_id=%s", self.company), 1)

    def test_review_gets_an_owner_and_linking_refills_the_freed_slot(self):
        self.cursor.execute("UPDATE staff_assignment_policy SET batch_size=2,refill_mode='immediate' "
                            "WHERE staff_user_id=%s", (self.staff[0],))
        original_event, original = self.ticket(sender="repeat-customer")
        self.result(original_event, self.categories[0])
        event, review = self.ticket(sender="repeat-customer", thread="different-thread")
        job = self.insert("""
            INSERT INTO voc.classification_job(company_id,event_id,preprocess_version,body_version,analysis_kind,
                route,model_version,model_url,state,applied,finished_at)
            VALUES (%s,%s,1,1,'category','stable','klue-v1','fixture','succeeded',true,now()) RETURNING request_id
        """, self.company, event)
        self.cursor.execute("INSERT INTO voc.classification_projection VALUES (%s,'category',%s,%s,'succeeded')",
                            (review, job, self.categories[0]))
        self.cursor.execute("UPDATE ticket SET category_status='succeeded',category_id=%s WHERE ticket_id=%s",
                            (self.categories[0], review))
        self.assertFalse(assign_next(self.company, "klue-v1"))  # Intake is still classifying.
        self.assertTrue(self.insert("SELECT voc.resolve_inquiry(%s,%s)", self.company, review))
        self.assertTrue(assign_next(self.company, "klue-v1"))
        self.assertFalse(assign_next(self.company, "klue-v1"))
        self.cursor.execute("SELECT inquiry_state,assigned_team_id::text,assignee_id::text FROM ticket WHERE ticket_id=%s",
                            (review,))
        self.assertEqual(self.cursor.fetchone(), ("review", self.teams[0], self.staff[0]))
        self.assertEqual(self.insert("SELECT count(*) FROM ticket_event JOIN event_type USING(event_type_id) "
                                     "WHERE ticket_id=%s AND code='assigned'", review), 1)

        waiting_event, waiting = self.ticket()
        self.assertIsNone(self.result(waiting_event, self.categories[0])["assignee_uuid"])
        decision = self.client.post(f"/api/tickets/{review}/inquiry-decision",
                                    {"decision": "link", "target_id": original}, content_type="application/json")
        self.assertEqual(decision.status_code, 200, decision.content)
        self.assertEqual(self.insert("SELECT assignee_id::text FROM ticket WHERE ticket_id=%s", waiting), self.staff[0])
        self.assertEqual(self.result(event, self.categories[1])["outcome"], "linked")
        self.assertEqual(self.insert("SELECT category_id::text FROM ticket WHERE ticket_id=%s", review), self.categories[0])

    def test_classification_draws_only_on_ties_and_respects_capacity_and_retries(self):
        self.cursor.execute("UPDATE staff_user SET team_id=%s WHERE staff_user_id=%s", (self.teams[0], self.staff[1]))
        self.cursor.execute("UPDATE staff_assignment_policy SET batch_size=2,refill_mode='immediate' "
                            "WHERE company_id=%s", (self.company,))
        events = [self.ticket()[0] for _ in range(5)]
        # Always choose the last candidate so an unrestricted draw would repeat the first owner.
        with patch("apps.assignment.services.random.choice", side_effect=lambda tied: tied[-1]) as choose:
            first = self.result(events[0], self.categories[0])
            self.assertEqual(self.result(events[0], self.categories[0])["outcome"], "already_applied")
            second = self.result(events[1], self.categories[0])
            self.assertEqual({first["assignee_uuid"], second["assignee_uuid"]}, set(self.staff))
            self.assertEqual(choose.call_count, 1)
            owners = [self.result(event, self.categories[0])["assignee_uuid"] for event in events[2:4]]
            self.assertCountEqual(owners, self.staff)
            self.assertIsNone(self.result(events[4], self.categories[0])["assignee_uuid"])
            self.assertEqual(choose.call_count, 2)

    def test_assignment_duplicate_and_manual_change(self):
        event, ticket = self.ticket()
        wait_event, wait_ticket = self.ticket()
        original = self.result(event, self.categories[0])
        self.assertEqual(original["assigned_team_uuid"], self.teams[0])
        self.assertEqual(original["assignee_uuid"], self.staff[0])
        self.assertEqual(self.result(event, self.categories[0])["outcome"], "already_applied")
        self.result(event, self.categories[1], status=409)
        assigned_count = self.insert("""
            SELECT count(*) FROM ticket_event JOIN event_type USING (event_type_id)
            WHERE ticket_id=%s AND code='assigned'
        """, ticket)
        self.assertEqual(assigned_count, 1)
        self.assertIsNone(self.result(wait_event, self.categories[0])["assignee_uuid"])

        url = f"/api/tickets/{ticket}/category"
        payload = {"category_uuid": self.categories[1], "reason": "카테고리 확인"}
        response = self.client.post(url, payload, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["category_uuid"], self.categories[1])
        self.assertEqual(response.json()["assigned_team_uuid"], self.teams[0])
        self.assertEqual(response.json()["assignee_uuid"], self.staff[0])
        retry = self.client.post(url, payload, content_type="application/json")
        self.assertEqual(retry.json()["outcome"], "already_applied")
        self.assertEqual(self.insert("""
            SELECT count(*) FROM ticket_event JOIN event_type USING (event_type_id)
            WHERE ticket_id=%s AND code='ticket_category_changed' AND actor_id=%s
        """, ticket, self.staff[0]), 1)

        detail_url = f"/tickets/{ticket}/"
        response = self.client.post(detail_url + "category/", {"category_id": self.categories[2], "route_version": self.analysis_version(ticket)})
        self.assertEqual((response.status_code, response.url), (302, detail_url))
        self.cursor.execute("""
            SELECT category_id::text,assigned_team_id::text,assignee_id::text,category_review_reason
            FROM ticket WHERE ticket_id=%s
        """, (ticket,))
        self.assertEqual(self.cursor.fetchone(), (self.categories[2], self.teams[0], self.staff[0], None))
        invalid = self.client.post(url, {"category_uuid": str(uuid4())}, content_type="application/json")
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(self.result(event, self.categories[0])["outcome"], "manual_preserved")
        self.assertIsNone(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", wait_ticket))

    def test_unmapped_category_uses_enabled_company_counselor_once(self):
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=false WHERE staff_user_id=%s",
                            (self.staff[1],))
        event, ticket = self.ticket()
        result = self.result(event, self.categories[2])
        self.assertEqual(result["assignee_uuid"], self.staff[0])
        self.assertIsNone(result["review_reason"])
        self.assertEqual(self.insert("SELECT assigned_team_id FROM ticket WHERE ticket_id=%s", ticket), self.teams[0])
        self.result(event, self.categories[2])
        self.assertFalse(assign_form_tickets(self.company))
        self.assertEqual(self.insert("""SELECT count(*) FROM ticket_event JOIN event_type USING(event_type_id)
            WHERE ticket_id=%s AND code='assigned'""", ticket), 1)
        waiting, pending = self.ticket()
        self.assertEqual(self.result(waiting, self.categories[2])["review_reason"], "no_team_mapping")
        self.assertFalse(assign_form_tickets(self.company))
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=true WHERE staff_user_id=%s",
                            (self.staff[1],))
        self.assertTrue(assign_form_tickets(self.company))
        self.assertEqual(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", pending), self.staff[1])

    def test_unmapped_requires_handle_permission_and_allows_staff_without_a_team(self):
        event, ticket = self.ticket()
        self.cursor.execute("""DELETE FROM staff_permission WHERE staff_user_id=%s
            AND permission_id=(SELECT permission_id FROM permission WHERE code='ticket.handle')""",
                            (self.staff[0],))
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=false WHERE staff_user_id=%s",
                            (self.staff[1],))
        self.assertEqual(self.result(event, self.categories[2])["review_reason"], "no_team_mapping")
        self.assertFalse(assign_form_tickets(self.company))
        self.cursor.execute("UPDATE staff_user SET team_id=NULL WHERE staff_user_id=%s", (self.staff[1],))
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=true WHERE staff_user_id=%s",
                            (self.staff[1],))
        self.assertTrue(assign_form_tickets(self.company))
        self.assertEqual(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", ticket), self.staff[1])
        self.assertIsNone(self.insert("SELECT assigned_team_id FROM ticket WHERE ticket_id=%s", ticket))

    def team_routes(self):
        page = self.client.get(reverse("assignment:team", args=[self.teams[0]]))
        self.assertEqual(page.status_code, 200)
        tree = html.fromstring(page.content.decode())
        form = tree.get_element_by_id("team-routes")
        return form.get("action"), form.xpath('.//input[@name="revision"]/@value')[0], form.xpath('.//input[@name="category" and @checked]/@value')

    def test_team_categories_include_all_configured_categories_without_three_item_limit(self):
        extra = [self.insert("INSERT INTO category(domain_id,name) VALUES (%s,%s) RETURNING category_id",
                             self.domain, name) for name in ("일반 문의", "배송", "상품 불량", "오배송")]
        page = self.client.get(reverse("assignment:team", args=[self.teams[0]]))
        form = html.fromstring(page.content.decode()).get_element_by_id("team-routes")
        values = form.xpath('.//input[@name="category"]/@value')
        self.assertCountEqual(values, self.categories + extra)
        url, revision, _ = self.team_routes()
        body = {"category": values, "revision": revision}
        preview = self.client.post(url, body).json()
        saved = self.client.post(url, dict(body, confirm=preview["confirm"])).json()
        self.assertEqual(saved["changed"], 6)
        self.assertCountEqual(self.team_routes()[2], values)

    def test_team_categories_confirm_and_route_new_only(self):
        url, revision, selected = self.team_routes()
        self.assertEqual(selected, self.categories[:1])
        event, existing = self.ticket()
        self.result(event, self.categories[1])
        body = {"category": self.categories[1:], "revision": revision}
        preview = self.client.post(url, body).json()
        self.assertEqual(preview["transfers"], [{"category": "환불 지연", "previous": "환불"}])
        self.assertEqual(self.team_routes()[1:], (revision, selected))
        altered = dict(body, category=self.categories, confirm=preview["confirm"])
        self.assertIn("transfers", self.client.post(url, altered).json())
        saved = self.client.post(url, dict(body, confirm=preview["confirm"])).json()
        self.assertEqual(saved["changed"], 3)
        self.assertCountEqual(self.team_routes()[2], self.categories[1:])
        self.assertEqual(self.owner(existing), self.staff[1])
        event, new = self.ticket()
        self.result(event, self.categories[1])
        self.assertEqual(self.owner(new), self.staff[0])
        self.assertEqual(self.client.post(url, body).status_code, 409)

    def test_team_categories_conflict_with_single_route_edit(self):
        url, revision, _ = self.team_routes()
        body = {"category": self.categories, "revision": revision}
        body["confirm"] = self.client.post(url, body).json()["confirm"]
        res = self.client.post(reverse("assignment:category-routes"), {"category_id": self.categories[1], "team_id": ""})
        self.assertEqual(res.status_code, 302)
        self.assertEqual(self.client.post(url, body).status_code, 409)
        self.assertEqual(self.team_routes()[2], self.categories[:1])

    def test_team_categories_clear_and_restrict(self):
        url, revision, _ = self.team_routes()
        self.assertEqual(self.client.post(url, {"revision": revision, "category": str(uuid4())}).status_code, 422)
        self.assertEqual(self.client.post(url, {"revision": revision}).json()["changed"], 1)
        self.assertFalse(self.team_routes()[2])
        self.assertEqual(self.client.post(url, {"revision": self.team_routes()[1], "category": self.categories[2]}).json()["changed"], 1)
        self.assertEqual(self.client.post(reverse("assignment:team-categories", args=[uuid4()]), {}).status_code, 404)
        self.cursor.execute("UPDATE staff_user SET role='agent' WHERE staff_user_id=%s", (self.staff[0],))
        self.assertEqual(self.client.post(url, {}).status_code, 403)

    def test_waiting_category_honors_new_team_mapping(self):
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=false WHERE company_id=%s", (self.company,))
        event, ticket = self.ticket()
        self.assertEqual(self.result(event, self.categories[2])["review_reason"], "no_team_mapping")
        self.cursor.execute("INSERT INTO ticket_category_team_route VALUES (%s,%s,%s,%s)",
                            (self.company, self.domain, self.categories[2], self.teams[1]))
        self.cursor.execute("UPDATE staff_assignment_policy SET is_enabled=true WHERE company_id=%s", (self.company,))
        self.assertTrue(assign_form_tickets(self.company))
        self.assertEqual(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", ticket), self.staff[1])

    def test_abstention_stale_and_completion_refill(self):
        event, ticket = self.ticket()
        self.cursor.execute("UPDATE voc.silver_message SET body_version=2 WHERE event_id=%s", (event,))
        self.assertEqual(self.result(event, self.categories[0])["outcome"], "stale_result")
        self.assertEqual(self.result(event, None, 2)["review_reason"], "classification_abstained")
        self.assertIsNone(self.insert("SELECT assigned_team_id FROM ticket WHERE ticket_id=%s", ticket))
        manual = self.client.post(f"/api/tickets/{ticket}/category", {"category_uuid": self.categories[0]},
                                  content_type="application/json")
        self.assertEqual(manual.status_code, 403, manual.content)
        self.assertEqual(self.insert("SELECT category_review_reason FROM ticket WHERE ticket_id=%s", ticket),
                         "classification_abstained")

        event, ticket = self.ticket()
        self.result(event, self.categories[0])
        wait_event, waiting = self.ticket()
        self.assertIsNone(self.result(wait_event, self.categories[0])["assignee_uuid"])
        with patch("apps.tickets.delivery.send_reply", return_value="test-message-id"):
            response = self.client.post(f"/api/tickets/{ticket}/messages", {
                "message_type": "reply", "body": "배송 안내", "request_key": str(uuid4()),
            }, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.insert("SELECT assignee_id FROM ticket WHERE ticket_id=%s", waiting),
                         self.staff[0])

    def test_analysis_form_saves_selected_values_and_refills_on_team_change(self):
        event, ticket = self.ticket()
        self.assertEqual(self.result(event, self.categories[0])["assignee_uuid"], self.staff[0])
        form = f"/tickets/{ticket}/category/"
        detail_url = f"/tickets/{ticket}/?scope=mine"
        page = self.client.get(form, {"scope": "mine"})
        self.assertEqual(page.status_code, 200, page.content)
        for field in ("sentiment", "category_id", "team_id"):
            self.assertIn(f'name="{field}"', page.text)

        def stored():
            self.cursor.execute("""
                SELECT sentiment,sentiment_status,category_id::text,assigned_team_id::text,assignee_id::text
                FROM ticket WHERE ticket_id=%s
            """, (ticket,))
            return self.cursor.fetchone()

        self.assertEqual(self.client.post(form + "?scope=mine", {"sentiment": "중립"}).url, detail_url)
        self.assertEqual(stored(), ("중립", "succeeded", self.categories[0], self.teams[0], self.staff[0]))
        invalid = self.client.post(form, {"team_id": str(uuid4()), "sentiment": "부정"})
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(stored()[0], "중립")
        changed = self.client.post(form, {"team_id": self.teams[1], "category_id": self.categories[2], "route_version": self.analysis_version(ticket)})
        self.assertEqual(changed.status_code, 302, changed.content)
        self.assertEqual(stored(), ("중립", "succeeded", self.categories[2], self.teams[1], self.staff[1]))
        self.assertEqual(self.client.post(form, {"sentiment": "긍정"}).status_code, 403)
        self.cursor.execute("""
            SELECT code FROM event_type JOIN ticket_event USING(event_type_id)
            WHERE ticket_id=%s AND actor_id=%s ORDER BY code
        """, (ticket, self.staff[0]))
        self.assertEqual([row[0] for row in self.cursor.fetchall()],
                         ["ticket_category_changed", "ticket_sentiment_changed", "ticket_team_reassigned"])
