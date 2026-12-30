import json
import os
import re
from contextlib import closing
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from django.db import DatabaseError
from django.test import Client, SimpleTestCase, override_settings
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from apps.preferences import lineage
from tests.database import use_database


class LineageAccessTests(SimpleTestCase):
    def test_default_mapping_uses_one_graph_and_keeps_field_rules_accessible(self):
        response = self.client.get("/lineage/?step=silver")
        self.assertContains(response, 'data-map-graph')
        self.assertContains(response, 'Gmail MIME 본문 추출')
        self.assertNotContains(response, "티켓 번호·UUID 조회")
        self.assertNotContains(response, 'href="?view=replay"')
        self.assertNotContains(response, 'data-lineage-step="bronze"')


    def test_quality_tab_keeps_the_session_company_and_uses_local_counts(self):
        with self.settings(VOC_GRAFANA_URL="https://grafana.example.test"):
            self.assertContains(self.client.get("/lineage/"), 'href="?view=quality"')
        counts = {"captured": 1, "stored": 1, "review": 0, "pending": 0}
        with patch.object(lineage, "quality_report", return_value={"quality": counts}) as report:
            response = self.client.get("/lineage/", {"view": "quality", "days": "7", "company": str(uuid4())})
        self.assertContains(response, "우리 회사 데이터 품질")
        report.assert_called_once_with(self.actor["company_id"], 7)

    def test_validation_defaults_to_compare_and_requires_an_experiment_service(self):
        with patch.dict(os.environ, {"VOC_QUEUE_EXPERIMENT_URL": ""}):
            response = self.client.get("/lineage/?view=validation")
            self.assertContains(response, "Kafka 사용·미사용 성능 비교")
            self.assertNotContains(response, "data-run-form")
        with patch.dict(os.environ, {"VOC_QUEUE_EXPERIMENT_URL": "http://experiment-runner:8080"}):
            self.assertContains(self.client.get("/lineage/?view=validation"), "data-run-form")

    def setUp(self):
        self.actor = {"role": "engineer", "can_view_engineering": True, "company_id": str(uuid4()), "visible_sidebar": ["analytics"], "name": "관리자",
                      "restricted_menu_codes": []}
        self.enterContext(patch("apps.preferences.presentation.lineage.current_actor", return_value=self.actor))
        self.client = Client()

    def test_regular_staff_cannot_open_each_tab(self):
        with patch.object(lineage, "event_trace") as events, patch.object(lineage, "model_history") as models:
            for role in (None, "agent", "admin"):
                self.actor["role"] = role
                self.actor["is_company_admin"] = False
                for view in ("flow", "event", "replay", "model", "quality", "validation"):
                    self.assertEqual(self.client.get("/lineage/", {"view": view}).status_code, 403)
            events.assert_not_called()
            models.assert_not_called()

    def test_every_lookup_uses_session_company_for_engineering_and_super_admin(self):
        foreign_company = str(uuid4())
        for role in ("engineer_admin", "engineer", "super_admin"):
            self.actor["role"] = role
            with patch.object(lineage, "event_trace", return_value={"has_next": True}) as events:
                for view, mode in (("event", "source"), ("replay", "flink")):
                    with self.subTest(role=role, view=view):
                        response = self.client.get("/lineage/", {
                            "view": view, "mode": mode, "q": "#12", "company": foreign_company,
                        })
                        self.assertContains(response, f"?view={view}&amp;mode={mode}&amp;page=2")
                        self.assertNotContains(response, 'name="company"')
                        self.assertNotContains(response, "company=")
                        events.assert_called_once_with(self.actor["company_id"], "00000012", 1, include_titles=False)
                        events.reset_mock()
            with patch.object(lineage, "model_history", return_value={"runs": []}) as models:
                response = self.client.get("/lineage/", {"view": "model", "company": foreign_company})
                self.assertNotContains(response, 'name="company"')
                self.assertNotContains(response, "company=")
                models.assert_called_once_with(self.actor["company_id"], 1)

    def test_settings_page_sidebar_links_to_lineage_for_engineering_and_super_admin(self):
        actor_path = "apps.accounts.presentation.views.services.current_actor"
        with patch(actor_path, return_value=self.actor), patch("apps.accounts.presentation.views.connection"):
            self.actor["team_id"] = None
            for role in ("engineer_admin", "engineer", "admin", "super_admin", "agent"):
                self.actor.update(role=role, can_view_engineering=role in {"engineer_admin", "engineer", "super_admin"})
                response = self.client.get("/settings/account/")
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                self.assertEqual(html.count('href="/lineage/"'), int(self.actor["can_view_engineering"]))
                self.assertNotIn("<strong>데이터 리니지</strong>", html)

    def test_invalid_inputs_do_not_query_data(self):
        with patch.object(lineage, "event_trace") as query:
            for inputs in ({"q": "invalid"}, {"page": "0"}, {"q": "9" * 37}):
                self.assertEqual(self.client.get("/settings/lineage/", {"view": "event", **inputs}).status_code, 400)
            query.assert_not_called()

    def test_existing_layout_and_empty_states_render(self):
        flow = self.client.get("/lineage/?step=ticket")
        self.assertContains(flow, '/static/shared/desk.css')
        self.assertContains(flow, '/static/preferences/lineage-layout.css')
        self.assertNotContains(flow, '/static/preferences/lineage.css')
        navigation = re.search(r'<nav class="settings-toolbar lineage-tabs".*?</nav>', flow.text, re.S)[0]
        self.assertNotIn("이벤트 추적", navigation)
        self.assertNotIn("재전송 검증", navigation)
        self.assertContains(flow, 'settings-page-wide')
        self.assertNotContains(flow, "이벤트 추적하기")
        self.assertContains(flow, "ticket_message.body / body_version")
        html = flow.content.decode()
        self.assertLess(html.index('href="/analytics/"'), html.index('href="/lineage/"'))
        self.assertLess(html.index('href="/lineage/"'), html.index('<details class="desk-settings-menu">'))
        self.assertContains(self.client.get("/lineage/?step=bronze"), "bronze_message.raw_payload_json")
        self.assertContains(self.client.get("/lineage/?step=gold"), "feature_snapshot_label.feature_snapshot_label_id")
        self.assertContains(self.client.get("/lineage/?step=model"), "training_run.train_dataset_id / eval_dataset_id")
        with patch.object(lineage, "model_history", return_value={"runs": []}):
            self.assertContains(self.client.get("/settings/lineage/?view=model"), "등록된 학습 이력이 없습니다.")
        with patch.object(lineage, "event_trace", side_effect=DatabaseError):
            response = self.client.get("/settings/lineage/?view=event")
        self.assertEqual(response.status_code, 503)
        self.assertIn("리니지 데이터를 조회할 수 없습니다.", response.content.decode())


@skipUnless(os.getenv("VOC_LINEAGE_TEST_DSN"), "Set VOC_LINEAGE_TEST_DSN for isolated PostgreSQL lineage tests")
class LineageDatabaseTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.base_dsn = os.environ["VOC_LINEAGE_TEST_DSN"]
        cls.database = "lineage_test_" + uuid4().hex
        with closing(psycopg2.connect(cls.base_dsn)) as conn:
            conn.autocommit = True
            with conn.cursor() as cursor:
                cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(cls.database)))
        cls.addClassCleanup(cls.drop_database)
        cls.dsn = make_dsn(cls.base_dsn, dbname=cls.database)
        cls.company, cls.foreign, cls.event, cls.foreign_event, cls.raw_event = (str(uuid4()) for _ in range(5))
        with closing(psycopg2.connect(cls.dsn)) as conn, conn.cursor() as c:
            c.execute("""
                CREATE SCHEMA voc;
                CREATE TABLE public.company(company_id uuid, name text, email_domain text);
                CREATE TABLE public.ticket(ticket_id uuid, company_id uuid, ticket_number text, title text,
                    created_at timestamptz DEFAULT now(), source_event_id uuid, sentiment_status text, category_status text);
                CREATE VIEW public.visible_ticket AS SELECT * FROM public.ticket WHERE title <> '다른 회사';
                CREATE TABLE public.ticket_message(ticket_id uuid, source_event_id uuid, body text, body_version integer);
                CREATE TABLE public.event_type(event_type_id integer, code text);
                CREATE TABLE public.ticket_event(ticket_id uuid, event_type_id integer, created_at timestamptz);
                CREATE TABLE voc.bronze_message(event_id uuid, source_company_id text, source_channel_type text, source_connection_id text,
                    source_message_id text, origin text, received_at timestamptz DEFAULT now(), raw_payload_json jsonb DEFAULT '{}');
                CREATE TABLE voc.silver_message(event_id uuid, schema_version integer, body_version integer,
                    source_channel_id text, standardized_at timestamptz, title text, body_text text,
                    occurred_at timestamptz, received_at timestamptz, source_connection_id text);
                CREATE SCHEMA voc_monitor;
                CREATE VIEW voc_monitor.data_quality AS SELECT event_id FROM voc.silver_message;
                CREATE VIEW voc_monitor.quality_rollup AS SELECT event_id FROM voc_monitor.data_quality;
                CREATE VIEW voc_monitor.standardization AS
                    SELECT standardized_at,received_at AS published_at,received_at AS queued_at FROM voc.silver_message;
                CREATE VIEW voc_monitor.body_check AS SELECT event_id FROM voc.silver_message WHERE body_text <> '';
                CREATE TABLE voc.standardize_outbox(event_id uuid, target_schema_version integer, body_version integer,
                    queued_at timestamptz, published_at timestamptz);
                CREATE TABLE voc.review_event(event_id text, schema_version integer, topic text, reason text,
                    recorded_at timestamptz, partition_id integer DEFAULT 0, kafka_offset bigint DEFAULT 0);
                CREATE TABLE voc.event_delivery(event_id uuid, topic text, body_version integer, duplicate boolean,
                    recorded_at timestamptz);
                CREATE TABLE voc.ticket_source_connection(company_id uuid, source_company_id text, source_channel_type text,
                    source_connection_id text, source_channel_id text);
                CREATE TABLE voc.feature_snapshot(feature_snapshot_id uuid, company_id uuid, silver_event_id uuid,
                    body_version integer, preprocess_version integer, received_at timestamptz);
                CREATE TABLE voc.training_dataset_item(dataset_id uuid, feature_snapshot_id uuid);
                CREATE TABLE voc.training_dataset(dataset_id uuid, company_id uuid, dataset_version text,
                    purpose text, sha256 text, row_count integer, finalized_at timestamptz, created_at timestamptz DEFAULT now(),
                    snapshot_ref text);
                CREATE TABLE voc.training_run(workflow_ref text, train_dataset_id uuid, eval_dataset_id uuid,
                    base_model_uri text, mlflow_run_id text, sentiment_macro_f1 float, category_macro_f1 float);
                CREATE TABLE voc.model_version(workflow_ref text, model_name text, registry_version integer);
            """)
            c.execute("INSERT INTO public.event_type VALUES (1,'assigned'), (2,'ticket_transfer')")
            for company, event, title in ((cls.company, cls.event, "내 회사"), (cls.foreign, cls.foreign_event, "다른 회사")):
                ticket = str(uuid4())
                c.execute("INSERT INTO public.company VALUES (%s,%s,'example.test')", (company, title))
                c.execute("INSERT INTO public.ticket(ticket_id,company_id,ticket_number,title,source_event_id) VALUES (%s,%s,'00000012',%s,%s)",
                          (ticket, company, title, event))
                c.execute("INSERT INTO voc.bronze_message(event_id,source_message_id,source_channel_type) VALUES (%s,%s,'gmail')", (event, title))
                c.execute("INSERT INTO voc.silver_message VALUES (%s,4,2,NULL,now(),%s,'표준화 본문',now(),now(),NULL)", (event, title))
                c.execute("INSERT INTO voc.standardize_outbox VALUES (%s,4,2,now(),now())", (event,))
                c.execute("INSERT INTO public.ticket_message VALUES (%s,%s,'표준화 본문',2)", (ticket, event))
                c.execute("INSERT INTO public.ticket_event VALUES (%s,1,now()), (%s,2,now())", (ticket, ticket))
                feature, dataset = str(uuid4()), str(uuid4())
                c.execute("INSERT INTO voc.feature_snapshot VALUES (%s,%s,%s,1,1,now())", (feature, company, event))
                c.execute("INSERT INTO voc.training_dataset(dataset_id,company_id,dataset_version,purpose) VALUES (%s,%s,%s,'train')",
                          (dataset, company, title))
                c.execute("INSERT INTO voc.training_dataset_item VALUES (%s,%s)", (dataset, feature))
                c.execute("INSERT INTO voc.training_run(workflow_ref,train_dataset_id,eval_dataset_id) VALUES (%s,%s,%s)",
                          (title, dataset, dataset))
                c.execute("INSERT INTO voc.model_version VALUES (%s,%s,3)", (title, title))
            c.execute("""
                INSERT INTO voc.training_run(workflow_ref,train_dataset_id,eval_dataset_id)
                SELECT '교차 실행', train.dataset_id, evaluation.dataset_id
                FROM voc.training_dataset train CROSS JOIN voc.training_dataset evaluation
                WHERE train.company_id=%s AND evaluation.company_id=%s
            """, (cls.company, cls.foreign))
            c.execute("INSERT INTO voc.ticket_source_connection VALUES (%s,'tenant','discord','guild','support')",
                      (cls.company,))
            c.execute("INSERT INTO voc.ticket_source_connection VALUES (%s,'reassigned','gmail','mailbox','')",
                      (cls.foreign,))
            c.execute("UPDATE voc.bronze_message SET source_company_id='reassigned', source_connection_id='mailbox' WHERE event_id=%s",
                      (cls.event,))
            c.execute("""
                INSERT INTO voc.bronze_message(event_id,source_company_id,source_channel_type,source_connection_id,source_message_id,origin,raw_payload_json)
                VALUES (%s,'tenant','discord','guild','gateway-message','discord_gateway','{"d":{"channel_id":"support","content":"  "}}')
            """, (cls.raw_event,))
            c.execute("INSERT INTO voc.review_event VALUES (%s,4,'voc.standardize.review.v4','empty text body',now())",
                      (cls.raw_event,))
            c.execute("INSERT INTO voc.review_event VALUES (%s,4,'voc.standardize.review.v4','private@example.test',now())",
                      (cls.raw_event,))
            c.execute("""
                INSERT INTO voc.event_delivery VALUES
                    (%s,'voc.raw.gmail',NULL,false,now()), (%s,'voc.raw.gmail',NULL,true,now()),
                    (%s,'voc.standardize.request.v4',2,false,now()), (%s,'voc.standardize.request.v4',2,false,now()),
                    (%s,'voc.standardized.v4',2,false,now())
            """, (cls.event, cls.event, cls.event, cls.event, cls.event))
            cls.classification = str(uuid4())
            c.execute("""
                ALTER TABLE voc.model_version ADD COLUMN artifact_ref text;
                ALTER TABLE voc.training_dataset_item ADD COLUMN as_of_at timestamptz,
                    ADD COLUMN sentiment_label_id uuid, ADD COLUMN category_label_id uuid;
                ALTER TABLE voc.feature_snapshot ADD COLUMN bronze_event_id uuid, ADD COLUMN silver_schema_version integer,
                    ADD COLUMN seed_ref text, ADD COLUMN title text, ADD COLUMN body text,
                    ADD COLUMN unresolved_count bigint, ADD COLUMN avg_first_reply_7d_ms double precision,
                    ADD COLUMN calculation_version text, ADD COLUMN ticket_id uuid;
                CREATE TABLE voc.model_text_history(company_id uuid, event_id uuid, preprocess_version integer,
                    body_version integer, silver_schema_version integer, model_text text);
                CREATE TABLE voc.classification_job(request_id uuid, company_id uuid, event_id uuid, analysis_kind text,
                    body_version integer, preprocess_version integer, model_version text, label text, route text,
                    state text, applied boolean, finished_at timestamptz, feature_snapshot_id uuid);
                CREATE TABLE voc.classification_attempt(request_id uuid, attempt_no integer, outcome text,
                    served_version text, served_route text);
                UPDATE voc.feature_snapshot f SET bronze_event_id=f.silver_event_id, silver_schema_version=4,
                    body='historic masked input', calculation_version='customer-history-v1', ticket_id=t.ticket_id
                FROM public.ticket t WHERE t.company_id=f.company_id AND t.source_event_id=f.silver_event_id;
                UPDATE voc.bronze_message SET raw_payload_json='{"snippet":"original private snippet"}'
                WHERE event_id=%s;
                INSERT INTO voc.model_text_history VALUES
                    (%s,%s,1,1,4,'historic masked input'), (%s,%s,1,2,4,'secret current payload');
                INSERT INTO voc.classification_job VALUES
                    (%s,%s,%s,'category',1,1,'assigned-v2','delivery','stable','succeeded',true,now(),NULL);
                INSERT INTO voc.classification_attempt VALUES (%s,1,'succeeded','served-v3','stable');
                INSERT INTO voc.training_dataset(dataset_id,company_id,dataset_version,purpose)
                    VALUES (gen_random_uuid(),%s,'evaluation-v2','eval');
                UPDATE voc.training_run SET eval_dataset_id=(
                    SELECT dataset_id FROM voc.training_dataset WHERE dataset_version='evaluation-v2'
                ) WHERE workflow_ref='내 회사';
                UPDATE voc.training_dataset SET snapshot_ref='s3://example/learn/data.parquet',
                    sha256=repeat('a',64),row_count=1,finalized_at=now() WHERE dataset_version='내 회사';
                UPDATE voc.training_dataset SET snapshot_ref='s3://example/eval/data.parquet'
                    WHERE dataset_version='evaluation-v2';
            """, (cls.event, cls.company, cls.event, cls.company, cls.event,
                  cls.classification, cls.company, cls.event, cls.classification, cls.company))
            c.execute("SELECT feature_snapshot_id, company_id FROM voc.feature_snapshot")
            cls.features = {str(company): str(feature) for feature, company in c.fetchall()}
            conn.commit()

    @classmethod
    def drop_database(cls):
        with closing(psycopg2.connect(cls.base_dsn)) as conn:
            conn.autocommit = True
            with conn.cursor() as cursor:
                cursor.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(cls.database)))

    def setUp(self):
        self.enterContext(use_database(self.dsn))

    def test_model_trace_limits_source_to_the_selected_dataset_member(self):
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": []}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            response = Client().get("/lineage/", {"view": "model", "run": "내 회사", "purpose": "train",
                                                  "feature": self.features[self.company]})
            foreign = Client().get("/lineage/", {"view": "model", "run": "내 회사", "purpose": "train",
                                                 "feature": self.features[self.foreign]})
            wrong_dataset = Client().get("/lineage/", {"view": "model", "run": "내 회사", "purpose": "eval",
                                                       "feature": self.features[self.company]})
        self.assertIn('data-trace-node="model"', response.content.decode())
        self.assertIn('data-trace-edge="captured-source"', response.content.decode())
        self.assertIn("customer-history-v1", response.content.decode())
        self.assertIn(self.event, response.content.decode())
        self.assertNotIn("historic masked input", response.content.decode())
        self.assertNotIn('data-trace-node="source"', foreign.content.decode())
        self.assertIn("evaluation-v2", wrong_dataset.content.decode())
        self.assertNotIn('data-trace-node="source"', wrong_dataset.content.decode())

    def test_model_mapping_exposes_dataset_actions_and_run_details(self):
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": []}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            response = Client().get("/lineage/", {"view": "flow", "target": "model", "run": "내 회사"})
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn("등록 모델 버전", html)
        self.assertIn('aria-current="true">내 회사 v3', html)
        self.assertNotIn("모델 버전 목록", html)
        self.assertNotIn("다른 회사 v3", html)
        self.assertLess(html.index("학습 구성 행"), html.index("data-map-graph"))
        self.assertLess(html.index("평가 구성 행"), html.index("data-map-graph"))
        self.assertLess(html.index("학습 실행 상세"), html.index("data-map-graph"))
        mapping = json.loads(re.search(r'<script id="lineage-map-data" type="application/json">(.*?)</script>', html)[1])
        self.assertIn("감성 Macro F1", mapping["records"]["run"])
        self.assertIn("카테고리 Macro F1", mapping["records"]["run"])

    def test_model_dataset_only_links_to_visible_tickets_when_actor_can_read(self):
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": [], "can_read": True}
        query = {"view": "flow", "target": "model", "run": "내 회사", "purpose": "train", "inspect": "dataset"}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            allowed = Client().get("/lineage/", query)
            actor["can_read"] = False
            restricted = Client().get("/lineage/", query)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(restricted.status_code, 200)
        self.assertIn("현재 티켓 열기", allowed.text)
        self.assertIn("historic masked input", allowed.text)
        self.assertNotIn("현재 티켓 열기", restricted.text)
        self.assertNotIn("historic masked input", restricted.text)

    def test_classification_trace_uses_the_applied_attempt_and_its_historic_input(self):
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": []}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            response = Client().get("/lineage/", {"view": "event", "q": "12", "classification": self.classification})
            actor["company_id"] = self.foreign
            foreign = Client().get("/lineage/", {"view": "event", "q": "12", "classification": self.classification})
        html = response.content.decode()
        self.assertIn('data-trace-node="classification"', html)
        self.assertIn("served-v3", html)
        self.assertIn("당시 Silver 본문 기록을 조회할 수 없습니다.", html)
        self.assertIn("•••••••• •••••• •••••", html)
        self.assertNotIn("secret current payload", html)
        self.assertNotIn("original private snippet", html)
        self.assertNotIn("served-v3", foreign.content.decode())

    def test_ticket_analysis_shows_served_model_before_selecting_a_classification(self):
        ticket = lineage.event_trace(self.company, "00000012", 1)["event"]["ticket_id"]
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": []}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            page = Client().get("/lineage/", {"view": "flow", "target": "ticket", "q": str(ticket)})
        self.assertEqual(page.status_code, 200)
        self.assertIn('aria-current="page">티켓 분석', page.text)
        self.assertIn("적용 모델", page.text)
        self.assertIn("served-v3", page.text)
        self.assertNotIn("assigned-v2", page.text)
        self.assertNotIn("분류 적용 이력", page.text)
        self.assertIn("실행 이력 확인", page.text)
        request_url = f"classification={self.classification}"
        self.assertIn(f'{request_url}">실행 이력 확인</a>', page.text)
        self.assertIn(f'{request_url}">티켓 분류 결과</a>', page.text)

    def test_ticket_softening_graph_only_exposes_the_selected_revision_to_readers(self):
        message = str(uuid4())
        current = {
            "ticket_message_id": message, "source_event_id": self.event, "body_version": 2,
            "preprocess_version": 1, "route_label": "Canary", "state_label": "순화됨",
            "trace": {"model": "current-model"}, "softening_attempt_count": 1,
            "input_body": "current input", "softened_title": None, "softened_body": "current result",
        }
        historic = {**current, "body_version": 1, "input_body": "historic input",
                    "softened_body": "historic result", "trace": {"requested_model": "unconfirmed-model"}}
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": [], "can_read": True}
        route = {"view": "flow", "target": "ticket", "q": "12", "panel": "softening",
                 "softening_run": f"{message}.1.1"}
        with (
            patch("apps.preferences.presentation.lineage.current_actor", return_value=actor),
            patch("apps.preferences.presentation.lineage.summary_trace.can_access", return_value=False),
            patch("apps.preferences.presentation.lineage.softening_trace.get",
                  side_effect=lambda *args, current_only=False: {"results": [current] if current_only else [current, historic]}),
        ):
            response = Client().get("/lineage/", route)
            actor["restricted_menu_codes"] = ["tickets"]
            restricted = Client().get("/lineage/", route)
        self.assertEqual(response.status_code, 200)
        self.assertIn('"initial": "softening"', response.text)
        self.assertIn("historic result", response.text)
        mapping = json.loads(re.search(r'<script id="lineage-map-data" type="application/json">(.*?)</script>', response.text)[1])
        run = mapping["records"]["softening_result"]
        self.assertIsNone(run["응답 모델"])
        self.assertEqual(run["요청 모델"], "unconfirmed-model")
        self.assertNotIn("current result", response.text)
        self.assertNotIn("historic input", restricted.text)
        self.assertNotIn("historic result", restricted.text)

    def test_ticket_summary_panel_lists_only_its_runs_and_keeps_stage_and_permission_scope(self):
        ticket = lineage.event_trace(self.company, "00000012", 1)["event"]["ticket_id"]
        other_ticket, other_run = str(uuid4()), str(uuid4())
        with closing(psycopg2.connect(self.dsn)) as conn, conn, conn.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE voc.ticket_summary_trace(run_id uuid, ticket_id uuid, created_at timestamptz, payload jsonb)
            """)
            cursor.execute("""
                INSERT INTO public.ticket(ticket_id,company_id,ticket_number,title) VALUES (%s,%s,'00000013','Same company')
            """, (other_ticket, self.company))
            run_ids = [str(uuid4()) for _ in range(11)]
            cursor.executemany("""
                INSERT INTO voc.ticket_summary_trace VALUES (%s,%s,now()+%s*interval '1 second',%s::jsonb)
            """, [
                (run, str(ticket), index, json.dumps({
                    "method": "model", "text": f"Summary text {index}",
                    "audit": {"result_model": {"model": "verified-summary-model", "provider": "runpod"}},
                    "messages": [{"cited": True, "role": "customer", "source_id": str(run), "body": "Captured text",
                                  "body_version": 2, "silver_body": "Saved Silver",
                                  "bronze_event_id": self.event, "original_excerpt": "Saved Bronze"}],
                }))
                for index, run in enumerate(run_ids)
            ] + [(other_run, other_ticket, 99, '{"method":"model","text":"Other ticket content"}')])

        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": [], "restricted_menu_codes": []}
        query = {"view": "flow", "target": "ticket", "q": "12"}
        client = Client()
        with (
            patch("apps.preferences.presentation.lineage.current_actor", return_value=actor),
            patch("apps.preferences.presentation.lineage.summary_trace.can_access", return_value=True) as access,
        ):
            overview = client.get("/lineage/", query)
            panel = client.get("/lineage/", {**query, "panel": "summary"})
            second = client.get("/lineage/", {**query, "panel": "summary", "summary_page": "2"})
            detail = client.get("/lineage/", {**query, "panel": "summary", "summary_run": run_ids[2], "summary_step": "bronze"})
            foreign = client.get("/lineage/", {**query, "panel": "summary", "summary_run": other_run})
            access.return_value = False
            restricted = client.get("/lineage/", {**query, "panel": "summary", "summary_run": run_ids[-1]})

        self.assertEqual(overview.status_code, 200)
        self.assertIn("verified-summary-model", overview.text)
        self.assertNotIn("Summary text", overview.text)
        self.assertIn("Summary text 10", panel.text)
        self.assertIn("summary_page=2", panel.text)
        self.assertNotIn(str(other_run), panel.text)
        self.assertNotIn('name="execution"', panel.text)
        self.assertIn("Summary text 0", second.text)
        self.assertIn("Saved Bronze", detail.text)
        self.assertNotIn("Other ticket content", foreign.text)
        self.assertNotIn("data-map-summary-panel", restricted.text)
        self.assertNotIn("verified-summary-model", restricted.text)

    def test_rag_search_filters_by_korean_date_and_keeps_the_company_and_visibility_scope(self):
        matching, earlier, foreign, hidden, other = (str(uuid4()) for _ in range(5))
        with closing(psycopg2.connect(self.dsn)) as conn, conn, conn.cursor() as cursor:
            cursor.execute("""
                CREATE SCHEMA knowledge;
                CREATE TABLE knowledge.document_version (company_id uuid, version_id uuid, published_at timestamptz);
                CREATE TABLE knowledge.answer_trace (company_id uuid, run_id uuid, version_ids uuid[],
                                                     payload jsonb, created_at timestamptz);
            """)
            cursor.executemany("""
                INSERT INTO knowledge.answer_trace VALUES (%s,%s,%s::uuid[],%s::jsonb,%s::timestamptz)
            """, [
                (self.company, matching, [], '{"question":"환불 예외","answer":"답변 내용","parts":{}}', "2026-12-03 15:00+00"),
                (self.company, earlier, [], '{"question":"환불 이전"}', "2026-12-03 14:59+00"),
                (self.foreign, foreign, [], '{"question":"환불 다른 회사"}', "2026-12-04 01:00+00"),
                (self.company, hidden, [str(uuid4())], '{"question":"환불 비공개"}', "2026-12-04 01:00+00"),
                (self.company, other, [], '{"question":"배송"}', "2026-12-04 01:00+00"),
            ])
        actor = {"role": "engineer", "company_id": self.company, "can_lookup_policy": True,
                 "visible_sidebar": [], "restricted_menu_codes": []}
        query = {"view": "flow", "target": "ai", "kind": "policy", "question": "환불", "date": "2026-12-04"}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            client = Client()
            listing = client.get("/lineage/", query)
            detail = client.get("/lineage/", {**query, "execution": matching})
            private_detail = client.get("/lineage/", {**query, "execution": hidden})
        self.assertEqual(listing.status_code, 200)
        self.assertIn(matching, listing.text)
        for excluded in (earlier, foreign, hidden, other):
            self.assertNotIn(excluded, listing.text)
        self.assertEqual(detail.status_code, 200)
        self.assertIn("답변 내용", detail.text)
        self.assertIn("date=2026-12-04", detail.text)
        self.assertEqual(private_detail.status_code, 404)

        # The management tab uses the same published-version boundary, without question text.
        decision = {"requested_mode": "auto", "strategy": "shadow", "selected_mode": "standard",
                    "recommended_mode": "detailed", "reason_codes": ["EXCEPTION"], "outcome": "answered"}
        with closing(psycopg2.connect(self.dsn)) as conn, conn, conn.cursor() as cursor:
            cursor.execute("""
                UPDATE knowledge.answer_trace SET payload=jsonb_set(payload,'{parts}',%s::jsonb)
                WHERE run_id=ANY(%s::uuid[])
            """, (json.dumps({"민감한 질문": {"routing": decision}}), [matching, hidden, foreign]))
        with patch("apps.chat.access.verified_identity", return_value=({**actor, "is_company_admin": True}, None, None)):
            routing = client.get("/settings/policies/routing/", {"company_id": self.foreign})
        self.assertEqual(routing.status_code, 200)
        self.assertIn(matching, routing.text)
        for excluded in (earlier, foreign, hidden, other, "민감한 질문", "환불 예외", "답변 내용"):
            self.assertNotIn(excluded, routing.text)

    def test_quality_counts_saved_and_unlinked_review_by_company(self):
        result = lineage.quality_report(self.company, 1)
        self.assertEqual(result["quality"], {"captured": 2, "stored": 1, "review": 1, "pending": 0})
        self.assertEqual(result["quality_reasons"][0]["example"], self.raw_event)
        self.assertNotIn("private@example.test", str(result))
        self.assertEqual(lineage.quality_report(self.foreign, 1)["quality"]["captured"], 1)

    def test_number_collision_and_foreign_event_are_company_scoped(self):
        result = lineage.event_trace(self.company, "00000012", 1)
        self.assertEqual(result["event"]["source_message_id"], "내 회사")
        self.assertEqual(result["event"]["ticket_body_length"], 6)
        self.assertEqual(result["event"]["ticket_body_version"], 2)
        self.assertEqual([row["dataset_version"] for row in result["datasets"]], ["내 회사"])
        self.assertEqual([row["workflow_ref"] for row in result["runs"]], ["내 회사"])
        self.assertNotIn("event", lineage.event_trace(self.company, self.foreign_event, 1))
        self.assertNotIn("event", lineage.event_trace(self.foreign, self.event, 1))
        self.assertEqual([row["title"] for row in lineage.event_trace(self.company, "", 1)["tickets"]], ["내 회사"])
        self.assertEqual([row["title"] for row in lineage.event_trace(self.company, "", 1, include_titles=False)["tickets"]],
                         [None])
        actor = {"role": "engineer", "can_view_engineering": True, "company_id": self.company, "visible_sidebar": [], "name": "관리자"}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            response = Client().get("/settings/lineage/?view=event&q=12")
        self.assertEqual(response.status_code, 200)
        self.assertIn("내 회사", response.content.decode())
        self.assertNotIn("다른 회사", response.content.decode())

    def test_event_model_stage_shows_the_linked_registered_version(self):
        actor = {"role": "engineer", "can_view_engineering": True, "company_id": self.company, "visible_sidebar": [], "name": "관리자"}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            response = Client().get("/lineage/?view=event&q=12&step=model")
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("내 회사 v3", html)
        self.assertNotIn("교차 실행", html)
        self.assertNotIn("다른 회사", html)

    def test_gateway_event_can_be_traced_by_its_registered_company_before_standardization(self):
        raw = lineage.event_trace(self.company, self.raw_event, 1)
        self.assertEqual(raw["event"]["source_message_id"], "gateway-message")
        self.assertIsNone(raw["event"]["schema_version"])
        self.assertEqual(raw["silver_json"], "")
        self.assertEqual({item["reason_label"] for item in raw["reviews"]}, {"본문 없음", "입력 검토 필요"})
        self.assertNotIn("private@example.test", str(raw))
        self.assertNotIn("event", lineage.event_trace(self.foreign, self.raw_event, 1))

    def test_processing_history_shows_masked_comparison_and_a_replay_link(self):
        actor = {"role": "engineer", "can_view_engineering": True, "company_id": self.company, "visible_sidebar": [], "name": "관리자"}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            response = Client().get("/lineage/?view=event&q=12&step=silver")
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        for label in ("정제 요청 등록", "원본과 변환 결과 비교", "••• ••", "이전 전달 기록 보기"):
            self.assertIn(label, html)
        self.assertIn("Kafka → Flink 정제", html)
        self.assertNotIn("Kafka 정제 요청 발행", html)
        self.assertNotIn("표준화 본문", html)
        self.assertNotIn("시연", html)

    def test_new_queue_event_shows_postgres_standardization_path(self):
        actor = {"role": "engineer", "can_view_engineering": True, "company_id": self.company,
                 "visible_sidebar": [], "name": "관리자"}
        trace = lineage.event_trace(self.company, "12", 1)
        trace["event"]["queue_claimed_at"] = trace["event"]["published_at"]
        trace["event"]["queue_attempts"] = 1
        trace["deliveries"] = []
        with (patch("apps.preferences.presentation.lineage.current_actor", return_value=actor),
              patch.object(lineage, "event_trace", return_value=trace)):
            response = Client().get("/lineage/?view=event&q=12")

        self.assertEqual(response.status_code, 200)
        self.assertIn("PostgreSQL 큐 → Flink 정제", response.text)
        self.assertNotIn("Kafka → Flink 정제", response.text)
        self.assertNotIn("이전 전달 기록 보기", response.text)

    def test_classification_shows_versioned_body_only_for_visible_ticket_readers(self):
        actor = {"role": "engineer", "company_id": self.company, "can_read": True}
        selection = {"view": "event", "q": "12", "classification": self.classification}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            readable = Client().get("/lineage/", selection)
            actor["restricted_menu_codes"] = ["tickets"]
            restricted = Client().get("/lineage/", selection)
            actor["restricted_menu_codes"] = []
            actor["can_read"] = False
            no_read = Client().get("/lineage/", selection)

        self.assertEqual(readable.status_code, 200)
        self.assertIn("historic masked input", readable.text)
        self.assertIn("no-store", readable.headers["Cache-Control"])
        self.assertNotIn("secret current payload", readable.text)
        for response in (restricted, no_read):
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("historic masked input", response.text)
            self.assertIn("입력 미리보기 · 마스킹", response.text)

    def test_replay_tabs_show_only_the_requested_kafka_stages(self):
        actor = {"role": "engineer", "can_view_engineering": True, "company_id": self.company, "visible_sidebar": [], "name": "관리자"}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            source = Client().get("/lineage/?view=replay&mode=source&q=12")
            flink = Client().get("/lineage/?view=replay&mode=flink&q=12")
            foreign = Client().get("/lineage/", {"view": "replay", "mode": "flink", "q": self.foreign_event})
        for response in (source, flink, foreign):
            self.assertEqual(response.status_code, 200)
        self.assertIn("원천 이벤트 수신</td>", source.text)
        self.assertNotIn("Flink 요청 관측</td>", source.text)
        self.assertIn("이전 Kafka 전달 기록", flink.text)
        self.assertIn("정제 요청 발행 시각", flink.text)
        self.assertIn("Flink 요청 관측</td>", flink.text)
        self.assertIn("Silver 결과 수신</td>", flink.text)
        self.assertIn("2회", flink.text)
        self.assertNotIn("원천 이벤트 수신</td>", flink.text)
        self.assertNotIn("Flink 요청 관측</td>", foreign.text)

    def test_training_runs_are_company_scoped(self):
        self.assertEqual([row["workflow_ref"] for row in lineage.model_history(self.company, 1)["runs"]], ["내 회사"])
        actor = {"role": "engineer", "can_view_engineering": True, "company_id": self.company, "visible_sidebar": [], "name": "관리자"}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            response = Client().get("/settings/lineage/?view=model")
        self.assertEqual(response.status_code, 200)
        self.assertIn("내 회사", response.content.decode())
        self.assertNotIn("다른 회사", response.content.decode())

    def test_data_flow_keeps_both_result_paths_in_its_own_tab(self):
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": []}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            entry = Client().get("/lineage/")
            models = Client().get("/lineage/", {"view": "flow", "target": "model"})
            model = Client().get("/lineage/", {"view": "flow", "target": "model", "run": "내 회사",
                                               "feature": self.features[self.company]})
            ticket = Client().get("/lineage/", {"view": "flow", "target": "ticket", "q": "12",
                                                "classification": self.classification})
            evaluation = Client().get("/lineage/", {"view": "flow", "target": "model", "run": "내 회사", "purpose": "eval"})
        self.assertIn("?view=flow&amp;target=model", entry.text)
        self.assertIn("?view=flow&amp;target=ticket", entry.text)
        self.assertIn('data-map-view="ingest"', entry.text)
        self.assertIn("data-map-model-version", models.text)
        self.assertIn('data-map-model-version href="?view=flow&amp;target=model&amp;run=', models.text)
        for response in (model, ticket):
            self.assertEqual(response.status_code, 200)
            self.assertIn('href="?view=flow" aria-current="page"', response.text)
            self.assertIn('id="lineage-map-data"', response.text)
        self.assertIn("target=model", model.text)
        self.assertIn("target=ticket", ticket.text)
        self.assertIn('data-map-event-records aria-controls="mapping-event-records"', ticket.text)
        self.assertIn("원본과 변환 결과 비교", ticket.text)
        self.assertEqual(ticket.text.count('id="lineage-processing"'), 1)
        self.assertIn('href="?view=replay&amp;q=00000012"', ticket.text)
        model_map, ticket_map, eval_map = [
            json.loads(re.search(r'id="lineage-map-data" type="application/json">(.*?)</script>', response.text)[1])
            for response in (model, ticket, evaluation)
        ]
        self.assertEqual(model_map["records"]["item"]["feature_snapshot_id"], self.features[self.company])
        self.assertEqual(model_map["records"]["dataset"]["dataset_id"], model_map["records"]["run"]["train_dataset_id"])
        self.assertEqual(model_map["records"]["train"]["dataset_id"], model_map["records"]["run"]["train_dataset_id"])
        self.assertEqual(model_map["records"]["eval"]["dataset_version"], "evaluation-v2")
        self.assertEqual(model_map["records"]["snapshot_file"]["snapshot_ref"], "s3://example/learn/data.parquet")
        self.assertTrue(model_map["snapshotFinalized"])
        self.assertEqual(eval_map["records"]["snapshot_file"]["snapshot_ref"], "s3://example/eval/data.parquet")
        self.assertFalse(eval_map["snapshotFinalized"])
        self.assertEqual(ticket_map["records"]["attempt"]["served_version"], "served-v3")
        self.assertEqual(ticket_map["records"]["input"]["body_version"], 1)
        self.assertNotIn("silver", ticket_map["records"])
        self.assertTrue(ticket_map["historicalSilverMissing"])
        self.assertNotIn("secret current payload", ticket.text)

    def test_training_preview_returns_saved_input_only_for_ticket_readers(self):
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": [], "can_read": False}
        query = {"view": "flow", "target": "model", "run": "내 회사"}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            restricted = Client().get("/lineage/", query)
            actor["can_read"] = True
            readable = Client().get("/lineage/", query)
            evaluation = Client().get("/lineage/", {**query, "purpose": "eval"})
            actor["company_id"] = self.foreign
            hidden = Client().get("/lineage/", {**query, "run": "다른 회사"})
        self.assertNotIn("historic masked input", restricted.text)
        self.assertEqual(readable.status_code, 200)
        self.assertIn("historic masked input", readable.text)
        self.assertIn("실제 학습 입력", readable.text)
        self.assertNotIn("secret current payload", readable.text)
        self.assertEqual(evaluation.status_code, 200)
        self.assertIn("실제 평가 입력", evaluation.text)
        self.assertNotIn("historic masked input", evaluation.text)
        self.assertNotIn("historic masked input", hidden.text)

    def test_ticket_picker_shows_at_most_five_recent_tickets_without_pagination(self):
        company = str(uuid4())
        with closing(psycopg2.connect(self.dsn)) as db, db, db.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO public.ticket(ticket_id,company_id,ticket_number,title,created_at,source_event_id)
                VALUES (%s,%s,%s,'샘플',now() + %s * interval '1 second',%s)
            """, [(str(uuid4()), company, f"{i:08}", i, str(uuid4())) for i in range(1, 8)])
        actor = {"role": "engineer", "company_id": company}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            response = Client().get("/lineage/?view=flow&target=ticket&page=2")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(re.findall(r">#(\d{8})</a>", response.text),
                         ["00000007", "00000006", "00000005", "00000004", "00000003"])
        self.assertNotIn('aria-label="조회 페이지"', response.text)
        self.assertIn('name="q"', response.text)

    def test_asset_lineage_uses_postgres_dependencies_and_grafana_queries(self):
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": []}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            client = Client()
            view_map = client.get("/lineage/?view=flow&target=assets")
            sql_map = client.get("/lineage/?view=flow&target=assets&asset=voc-pipeline&panel=17")
            metric_map = client.get("/lineage/?view=flow&target=assets&asset=voc-deployment&panel=8")
        for response in (view_map, sql_map, metric_map):
            self.assertEqual(response.status_code, 200)
        view_graph, sql_graph, metric_graph = [
            json.loads(re.search(r'id="lineage-map-data" type="application/json">(.*?)</script>', response.text)[1])["assetMap"]
            for response in (view_map, sql_map, metric_map)
        ]
        self.assertEqual(view_graph["links"][0]["basis"], "PostgreSQL 카탈로그")
        self.assertIn("public.ticket", [node[0] for node in view_graph["nodes"].values()])
        self.assertTrue(any("voc_monitor.data_quality" in query
                            for link in sql_graph["links"] for _, query in link["queries"]))
        self.assertTrue(any("voc_model_ready" in query and "timestamp(" in query
                            for link in metric_graph["links"] for _, query in link["queries"]))

    @override_settings(VOC_GRAFANA_URL="http://localhost:13186")
    def test_asset_links_to_the_exact_grafana_panel_for_permitted_staff(self):
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": []}
        query = {"view": "flow", "target": "assets", "asset": "voc-pipeline", "panel": "14"}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            allowed = Client().get("/lineage/", query)
            actor["restricted_menu_codes"] = ["grafana"]
            restricted = Client().get("/lineage/", query)
        panel_url = "http://localhost:13186/d/voc-pipeline?viewPanel=14"
        self.assertIn(panel_url, allowed.text)
        self.assertNotIn(panel_url, restricted.text)

    def test_table_downstream_shows_using_views_and_grafana_panels(self):
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": []}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            response = Client().get("/lineage/?view=flow&target=assets&source=voc.silver_message")
        self.assertEqual(response.status_code, 200)
        graph = json.loads(re.search(r'id="lineage-map-data" type="application/json">(.*?)</script>', response.text)[1])["assetMap"]
        names = {identifier: node[0] for identifier, node in graph["nodes"].items()}
        edges = {(names[link["from"]], names[link["to"]]): link["queries"] for link in graph["links"]}
        self.assertIn(("voc.silver_message", "voc_monitor.data_quality"), edges)
        self.assertIn(("voc_monitor.data_quality", "voc_monitor.quality_rollup"), edges)
        queries = edges[("voc_monitor.data_quality", "수신 이벤트의 현재 처리 상태")]
        self.assertIn("FROM voc_monitor.data_quality", queries[0][1])
        self.assertNotIn("voc_model_ready", names.values())

    def test_column_downstream_filters_views_and_panel_sql_by_column(self):
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": []}
        graphs = []
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            for column in ("body_text", "standardized_at"):
                response = Client().get("/lineage/", {"view": "flow", "target": "assets",
                                                      "source": "voc.silver_message", "column": column})
                self.assertEqual(response.status_code, 200)
                graphs.append(json.loads(re.search(r'id="lineage-map-data" type="application/json">(.*?)</script>',
                                                  response.text)[1])["assetMap"])
        body_nodes = [node[0] for node in graphs[0]["nodes"].values()]
        self.assertIn("voc_monitor.body_check", body_nodes)
        self.assertNotIn("voc_monitor.data_quality", body_nodes)
        self.assertNotIn("수신 이벤트의 현재 처리 상태", body_nodes)
        timings = [node[0] for node in graphs[1]["nodes"].values()]
        self.assertIn("단계별 처리 P95 및 표본", timings)
        self.assertNotIn("voc_monitor.body_check", timings)

    def test_ticket_column_graph_fragment_reuses_column_dependencies_and_access_check(self):
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": []}
        query = {"view": "flow", "target": "assets", "source": "voc.silver_message",
                 "column": "body_text", "inline": "1"}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            client = Client()
            ticket = client.get("/lineage/?view=flow&target=ticket&q=12")
            fragment = client.get("/lineage/", query)
            actor["role"] = "agent"
            forbidden = client.get("/lineage/", query)
        self.assertIn("data-map-inline", ticket.text)
        self.assertEqual(fragment.status_code, 200)
        self.assertIn('id="lineage-map-downstream"', fragment.text)
        self.assertIn("voc_monitor.body_check", fragment.text)
        self.assertNotIn("<!doctype html>", fragment.text.lower())
        self.assertEqual(forbidden.status_code, 403)

    def test_engineer_cannot_override_the_session_company(self):
        actor = {"role": "engineer", "company_id": self.company, "visible_sidebar": [], "name": "운영자"}
        with patch("apps.preferences.presentation.lineage.current_actor", return_value=actor):
            response = Client().get("/lineage/", {"view": "model", "company": self.foreign})
        self.assertEqual(response.status_code, 200)
        self.assertIn("내 회사", response.text)
        self.assertNotIn("다른 회사", response.text)
