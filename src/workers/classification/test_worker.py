import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

import worker
from rollout import SentimentRollout, Target


class ProtocolTests(unittest.TestCase):
    def test_handoff_uses_standard_prediction_request(self):
        for kind, label in (("category", "delivery"), ("sentiment", "중립")):
            job = dict(model_url="http://fixture", request_id=uuid4(), domain_id=str(uuid4()),
                       analysis_kind=kind, model_text="문의 본문", model_version="v1")
            response = dict(request_id=str(job["request_id"]), analysis_kind=kind,
                            label=label, model_version="v1")
            requests = []
            for handoff in (False, True):
                with patch.object(worker, "urlopen", return_value=BytesIO(worker.json.dumps(response).encode())) as post:
                    self.assertEqual(worker.predict(dict(job, handoff_input=handoff)), label)
                    req = post.call_args.args[0]
                    body = worker.json.loads(req.data)
                    self.assertNotIn("handoff_input", body)
                    self.assertEqual(post.call_args.kwargs["timeout"], worker.HTTP_TIMEOUT)
                    requests.append((req.full_url, body, req.header_items()))
            self.assertEqual(requests[0], requests[1])

    def test_poll_interval(self):
        with patch.dict(os.environ, clear=True):
            self.assertEqual(worker.idle_seconds(), 0.5)
            for ms in ("100", "500", "5000"):
                os.environ["VOC_CLASSIFICATION_POLL_MS"] = ms
                self.assertEqual(worker.idle_seconds(), int(ms) / 1000)
            for ms in ("99", "5001", "-1", "nan"):
                os.environ["VOC_CLASSIFICATION_POLL_MS"] = ms
                with self.assertRaises(ValueError):
                    worker.idle_seconds()


    def test_event_id_is_separate_from_request_identity(self):
        event = uuid4()
        for kind, label in (("category", "delivery"), ("sentiment", "중립")):
            job = dict(event_id=event, model_url="http://fixture", request_id=uuid4(), model_version="v1",
                       domain_id=str(uuid4()), analysis_kind=kind, model_text="private")
            body = dict(request_id=str(job["request_id"]), model_version="v1", label=label, analysis_kind=kind)
            with patch.object(worker, "urlopen", return_value=BytesIO(worker.json.dumps(body).encode())) as post:
                with self.assertLogs(level="INFO") as logs:
                    self.assertEqual(worker.predict(job), label)
                req = post.call_args.args[0]
                self.assertEqual(req.get_header("X-vip-trace-id"), str(event))
                self.assertNotIn(str(event).encode(), req.data)
                self.assertNotIn("private", str(logs.output))

    def test_tc_d03_discord_message_inputs(self):
        features = {"unresolved_count": 2, "avg_first_reply_7d_seconds": 60}
        for title, with_features, has_snapshot in (
            ("첫 제목", False, False), (None, True, True), (None, True, False),
            ("첫 제목", True, True),
        ):
            with self.subTest(title=title, features=with_features, snapshot=has_snapshot):
                job = {"model_url": "http://fixture", "request_id": uuid4(), "domain_id": str(uuid4()),
                       "analysis_kind": "sentiment", "model_version": "v1", "model_text": "해당 메시지 본문",
                       "message_analysis": True, "sentiment_title": title, "uses_customer_features": with_features,
                       "snapshot": {"feature_snapshot_id": uuid4()} if has_snapshot else None}
                response = BytesIO(worker.json.dumps({"request_id": str(job["request_id"]),
                    "analysis_kind": "sentiment", "model_version": "v1", "label": "부정"}).encode())
                with (patch.object(worker, "urlopen", return_value=response) as model,
                      patch("online_features.read_online", return_value={"body": "이전 본문", "title": "이전 제목", **features})):
                    self.assertEqual(worker.predict(job), "부정")
                payload = worker.json.loads(model.call_args.args[0].data)
                if with_features:
                    self.assertEqual(payload["model_text"], "해당 메시지 본문")
                    self.assertEqual(payload.get("title"), title)
                    expected = features if has_snapshot else dict.fromkeys(features)
                    self.assertEqual(payload["customer_features"], expected)
                else:
                    self.assertEqual(payload["model_text"], "첫 제목\n해당 메시지 본문")

    def test_can_s08_feature_input_remains_required_after_promotion(self):
        rollout = SentimentRollout("voc", "sentiment", "http://traefik", features_configured=True)
        promoted = Target("stable", "trained-v2", "promoted-rs", "http://stable", uses_customer_features=True)
        rollout_state = {"status": {"stableRS": promoted.replica_set, "abort": True},
                         "spec": {"template": {"metadata": {}}}}
        with (patch.object(SentimentRollout, "state", return_value=rollout_state),
              patch.object(SentimentRollout, "target", return_value=promoted),
              patch.object(worker, "urlopen") as send):
            job = {"model_url": rollout.url, "request_id": uuid4(), "domain_id": str(uuid4()),
                   "analysis_kind": "sentiment", "model_text": "원문", "attempt_count": 1}
            with self.assertRaisesRegex(worker.PredictionError, "missing_feature_snapshot"):
                worker.predict(job, rollout)
            send.assert_not_called()

    def test_can_s08_managed_sentiment_uses_features_or_falls_back_to_compatible_stable(self):
        for snapshot in (None, {"feature_snapshot_id": uuid4()}):
            with self.subTest(has_snapshot=bool(snapshot)):
                rollout = SentimentRollout("voc", "sentiment", "http://traefik", features_configured=True)
                stable = Target("stable", "v1", "stable-rs", "http://stable")
                job = {"model_url": rollout.url, "request_id": uuid4(), "domain_id": str(uuid4()),
                       "analysis_kind": "sentiment", "model_text": "원문", "attempt_count": 1, "snapshot": snapshot}
                lane, version, replica = ("canary", "v2", "canary-rs") if snapshot else ("stable", "v1", "stable-rs")
                response = BytesIO(worker.json.dumps({"request_id": str(job["request_id"]), "analysis_kind": "sentiment",
                                                      "model_version": version, "label": "중립"}).encode())
                response.headers = {"X-Voc-Model-Version": version, "X-Voc-Replica-Set": replica}
                features = {"title": "제목", "body": "원문", "unresolved_count": 2, "avg_first_reply_7d_seconds": 1.5}
                with (patch.object(rollout.__class__, "first_request_features", return_value=(stable, True)),
                      patch.object(rollout.__class__, "identify", return_value=lane),
                      patch("online_features.read_online", return_value=features) as online,
                      patch.object(worker, "urlopen", return_value=response) as send):
                    self.assertEqual(worker.predict(job, rollout), "중립")
                path = "http://traefik/v1/predict" if snapshot else "http://stable/v1/predict"
                self.assertEqual(send.call_args.args[0].full_url, path)
                if snapshot:
                    self.assertEqual(worker.json.loads(send.call_args.args[0].data)["customer_features"]["unresolved_count"], 2)
                    self.assertEqual(job["used_feature_snapshot_id"], snapshot["feature_snapshot_id"])
                    online.assert_called_once_with(snapshot)
                else:
                    online.assert_not_called()
                    self.assertEqual(job["assigned_route"], "stable")

    def test_cost_is_recorded_only_when_the_endpoint_reports_a_valid_amount(self):
        self.assertIsNone(worker.billed_cost({}))
        for value in ("-1", "NaN", "Infinity", "bad"):
            self.assertIsNone(worker.billed_cost({"X-Inference-Cost-KRW": value}))
        self.assertEqual(str(worker.billed_cost({"X-Inference-Cost-KRW": "0.0125"})), "0.0125")

    def test_rejects_undocumented_labels_wrong_version_and_wrong_correlation(self):
        job = {"model_url": "http://fixture", "request_id": uuid4(), "domain_id": str(uuid4()),
               "analysis_kind": "sentiment", "model_version": "stub-v1", "model_text": "샘플"}
        valid = {"label": "중립", "analysis_kind": "sentiment", "model_version": "stub-v1",
                 "request_id": str(job["request_id"])}
        for change, code in [({"label": "neutral"}, "invalid_label"), ({"model_version": "other"}, "model_version_mismatch"),
                             ({"request_id": "mismatch"}, "response_mismatch")]:
            with self.subTest(code=code), patch.object(worker, "urlopen", return_value=BytesIO(
                    worker.json.dumps({**valid, **change}).encode())):
                with self.assertRaises(worker.PredictionError) as raised:
                    worker.predict(job)
                self.assertEqual(raised.exception.code, code)

    def test_first_response_identity_survives_a_body_failure(self):
        job = {"model_url": "http://traefik", "request_id": uuid4(), "domain_id": str(uuid4()),
               "analysis_kind": "sentiment", "model_version": None, "model_text": "샘플", "attempt_count": 1}
        response = BytesIO()
        response.headers = {"X-Voc-Model-Version": "klue-v2", "X-Voc-Replica-Set": "6bb999"}
        rollout = SentimentRollout("voc", "sentiment", job["model_url"])
        with (patch.object(response, "read", side_effect=IncompleteRead(b"")),
              patch.object(worker, "urlopen", return_value=response) as open_model,
              patch.object(SentimentRollout, "identify", return_value="canary") as verify):
            with self.assertRaisesRegex(worker.PredictionError, "transport_error"):
                worker.predict(job, rollout)
        self.assertEqual(open_model.call_args.args[0].full_url, "http://traefik/v1/predict")
        self.assertEqual(worker.json.loads(open_model.call_args.args[0].data)["request_id"], str(job["request_id"]))
        verify.assert_called_once_with("klue-v2", "6bb999")
        self.assertEqual((job["served_version"], job["served_replica_set"], job["served_route"]),
                         ("klue-v2", "6bb999", "canary"))

    def test_retry_targets_verified_version_or_current_stable(self):
        rollout = SentimentRollout("voc", "sentiment", "http://traefik")
        stable = Target("stable", "klue-v1", "stable-hash", "http://stable")
        canary = Target("canary", "klue-v2", "canary-hash", "http://canary")
        base = {"stableRS": stable.replica_set, "currentPodHash": canary.replica_set}
        for known, status, targets, expected in (
            ("klue-v2", base, [stable, canary], canary),
            (None, base, [stable], stable),
            ("klue-v2", {**base, "abort": True}, [stable], stable),
            ("old-model", base, [stable, canary], stable),
            ("klue-v2", {**base, "stableRS": canary.replica_set}, [replace(canary, route="stable")],
             replace(canary, route="stable")),
        ):
            with (self.subTest(known=known, status=status),
                  patch.object(SentimentRollout, "state", return_value={"status": status}),
                  patch.object(SentimentRollout, "target", side_effect=targets)):
                self.assertEqual(rollout.retry(known), expected)


@unittest.skipUnless(os.getenv("VOC_CLASSIFICATION_TEST_ADMIN_DSN"), "Requires an isolated pgvector test server")
class WorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dsn = os.environ["VOC_CLASSIFICATION_TEST_ADMIN_DSN"]
        database = "voc_classification_test_" + uuid4().hex
        admin = psycopg.connect(dsn, autocommit=True)
        cls.addClassCleanup(admin.close)
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        cls.addClassCleanup(admin.execute, sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))
        cls.cn = psycopg.connect(dsn, dbname=database, autocommit=True, row_factory=dict_row)
        cls.addClassCleanup(cls.cn.close)
        src = Path(__file__).resolve().parents[2]
        manifest=(src/"collector/schema-order.txt").read_text(encoding="utf-8").splitlines()
        for _ in range(2):
            with cls.cn.transaction():
                for script in manifest:
                    cls.cn.execute((src/script).read_text(encoding="utf-8"))
                cls.cn.execute(Path(worker.__file__).with_name("verify-schema.sql").read_text(encoding="utf-8"))

    def test_legacy_database_without_http_ms_fails_readiness_until_migrated(self):
        path=Path(worker.__file__).parent
        with self.cn.transaction(force_rollback=True):
            self.cn.execute("ALTER TABLE voc.classification_attempt DROP COLUMN http_ms")
            with self.assertRaises(psycopg.errors.UndefinedColumn), self.cn.transaction():
                self.cn.execute((path/"verify-schema.sql").read_text(encoding="utf-8"))
            self.cn.execute((path/"schema.sql").read_text(encoding="utf-8"))
            self.cn.execute((path/"verify-schema.sql").read_text(encoding="utf-8"))

    def test_traefik_job_starts_without_model_and_records_confirmed_retry(self):
        rollout = SentimentRollout("voc", "sentiment", "http://traefik")
        intel_rollout = SentimentRollout("voc", "vip-intel-identity-preview", "http://traefik/vip-intel-identity-preview")
        config = replace(self.config, category=worker.Release("category-v1", "http://category"),
                         rollout=rollout, intel_rollout=intel_rollout, intel_percent=100)
        self.assertTrue(worker.dispatch(self.cn, config))
        self.assertTrue(worker.dispatch(self.cn, config))
        claimed = [worker.claim(self.cn, config)[1], worker.claim(self.cn, config)[1]]
        category, job = sorted(claimed, key=lambda item: item["analysis_kind"])
        self.assertEqual((category["route"], category["model_version"], category["model_url"]),
                         ("stable", "category-v1", "http://category"))
        self.assertEqual((job["route"], job["model_version"], job["model_url"]), ("traefik", None, intel_rollout.url))
        first = self.cn.execute("SELECT assigned_route,assigned_version FROM voc.classification_attempt WHERE request_id=%s",
                                (job["request_id"],)).fetchone()
        self.assertIsNone(first["assigned_route"])
        self.assertIsNone(first["assigned_version"])
        job.update(served_route="canary", served_version="v2", served_replica_set="candidate-rs", http_ms=32)
        worker.finish(self.cn, job, error=worker.PredictionError("transport_error"), config=config)
        self.cn.execute("UPDATE voc.classification_job SET ready_at=now() WHERE request_id=%s", (job["request_id"],))
        retry = worker.claim(self.cn, config)[1]
        self.assertEqual((retry["request_id"], retry["retry_version"]), (job["request_id"], "v2"))
        self.assertEqual(config.managed_target(retry), rollout)
        retry.update(served_route="stable", served_version="v1", served_replica_set="stable-rs", http_ms=25)
        worker.finish(self.cn, retry, label="긍정", config=config)
        history = self.cn.execute("""SELECT attempt_no,served_version,served_replica_set,outcome,error_code,http_ms
            FROM voc.classification_attempt WHERE request_id=%s ORDER BY attempt_no""", (job["request_id"],)).fetchall()
        self.assertEqual([tuple(row.values()) for row in history],
                         [(1, "v2", "candidate-rs", "failed", "transport_error", 32),
                          (2, "v1", "stable-rs", "succeeded", None, 25)])
        final = next(item for item in self.jobs() if item["request_id"] == job["request_id"])
        self.assertEqual((final["model_version"], final["state"], final["applied"]), ("v1", "succeeded", True))
        self.assertEqual(self.ticket()["sentiment"], "긍정")

    def test_new_weighted_job_waits_for_legacy_sentiment_at_its_stored_address(self):
        while worker.dispatch(self.cn, self.config):
            pass
        old = next(item for item in self.jobs() if item["analysis_kind"] == "sentiment")
        self.cn.execute("UPDATE voc.classification_job SET ready_at=now()+interval '10 minutes' WHERE request_id=%s",
                        (old["request_id"],))
        fresh = uuid4()
        self.cn.execute("""INSERT INTO voc.bronze_message
            SELECT %s,source_company_id,source_channel_type,source_connection_id,'m2',origin,now(),context_json,raw_payload_json
            FROM voc.bronze_message WHERE event_id=%s""", (fresh, self.event))
        self.cn.execute("""INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,
                source_connection_id,source_message_id,source_conversation_id,message_kind,sender_ref,body_text,
                body_version,received_at,source_metadata_json)
            SELECT 4,%s,source_company_id,source_channel_type,source_connection_id,'m2','thread-2',message_kind,
                sender_ref,body_text,body_version,now(),source_metadata_json
            FROM voc.silver_message WHERE event_id=%s AND schema_version=4""", (fresh, self.event))
        config = replace(self.config, percent=0, rollout=SentimentRollout("voc", "sentiment", "http://traefik"))
        while worker.dispatch(self.cn, config):
            pass
        for _ in range(2):
            category = worker.claim(self.cn, config)[1]
            self.assertEqual(category["analysis_kind"], "category")
            worker.finish(self.cn, category, "delivery")
        self.assertEqual(worker.claim(self.cn, config), (False, None))
        self.cn.execute("UPDATE voc.classification_job SET ready_at=now() WHERE request_id=%s", (old["request_id"],))
        legacy = worker.claim(self.cn, config)[1]
        self.assertEqual((legacy["request_id"], legacy["model_url"]), (old["request_id"], "http://v2"))
        worker.finish(self.cn, legacy, "중립", config=config)
        weighted = worker.claim(self.cn, config)[1]
        self.assertEqual((weighted["event_id"], weighted["model_url"], weighted["model_version"]),
                         (fresh, "http://traefik", None))

    def setUp(self):
        self.company, self.domain, channel, self.category = (uuid4() for _ in range(4))
        self.config = worker.Config(self.company, 100, worker.Release("v1","http://v1"), worker.Release("v2","http://v2"))
        self.cn.execute("INSERT INTO domain VALUES (%s,'시험')", (self.domain,))
        self.cn.execute("INSERT INTO company(company_id,email_domain,domain_id) VALUES(%s,'qa.test',%s)",
                        (self.company,self.domain))
        self.cn.execute("INSERT INTO channel VALUES (%s,%s,'qa','gmail')", (channel,self.company))
        self.cn.execute("INSERT INTO voc.ticket_source_connection VALUES(%s,'gmail','qa','',%s,%s)",
                        (str(self.company),self.company,channel))
        self.cn.execute("INSERT INTO category VALUES (%s,%s,'배송')", (self.category,self.domain))
        self.cn.execute("INSERT INTO voc.classification_category_map VALUES (%s,'delivery',%s)", (self.domain,self.category))
        self.event = uuid4()
        self.cn.execute("""
            INSERT INTO voc.bronze_message VALUES (%s,%s,'gmail','qa','m1','synthetic',now(),'{}','{}')
        """, (self.event,str(self.company)))
        self.cn.execute("""
            INSERT INTO voc.silver_message(schema_version,event_id,source_company_id,source_channel_type,source_connection_id,source_message_id,source_conversation_id,
                message_kind,sender_ref,body_text,body_version,received_at,source_metadata_json)
            VALUES (4,%s,%s,'gmail','qa','m1','thread','customer_inquiry','synthetic@example.test','첫 본문',1,now(),'{"label_ids":[],"to_addresses":[]}')
        """, (self.event,str(self.company)))

    def jobs(self):
        return self.cn.execute("SELECT * FROM voc.classification_job WHERE company_id=%s ORDER BY analysis_kind",
                               (self.company,)).fetchall()

    def test_latched_rollback_counts_distinct_events_and_reroutes_already_queued_retry(self):
        # Claim a candidate and leave it pending for retry before another replica trips.
        job = self.two_claims()["sentiment"]
        worker.finish(self.cn,job,error=worker.PredictionError("transport_error"),config=self.config)
        key=(self.company,"sentiment","v2")
        def record(event, failed=True):
            with self.cn.transaction():
                worker.observe_canary(self.cn,{**job,"event_id":event},"sentiment",failed,self.config)
        def state():
            return self.cn.execute("SELECT * FROM voc.classification_rollout WHERE company_id=%s AND scope_key=%s AND candidate_version=%s",key).fetchone()
        record(self.event); record(self.event)
        self.assertIsNone(state()["tripped_at"])
        record(uuid4()); record(uuid4(), False)
        self.assertEqual(state()["failures"], {})
        for event in (self.event,uuid4(),uuid4()):
            record(event)
        trip=state()
        self.assertEqual(trip["reason"],"consecutive_failures")
        self.assertEqual(len(trip["failures"]),3)
        self.assertLessEqual(trip["first_failure_at"],trip["tripped_at"])
        self.cn.execute("UPDATE voc.classification_job SET ready_at=now() WHERE request_id=%s",(job["request_id"],))
        _, retry=worker.claim(self.cn,self.config)
        self.assertEqual((retry["route"],retry["model_version"]),("stable","v1"))
        history=self.cn.execute("SELECT assigned_route FROM voc.classification_attempt WHERE request_id=%s ORDER BY attempt_no",
                                (job["request_id"],)).fetchall()
        self.assertEqual([r["assigned_route"] for r in history],["canary","stable"])
        with self.cn.transaction():
            self.assertEqual(worker.routing_percent(self.cn,self.config,"sentiment",100),0)
            self.assertEqual(worker.routing_percent(self.cn,self.config,"category/"+str(self.domain),50),50)

    def ticket(self):
        return self.cn.execute("SELECT * FROM ticket WHERE source_event_id=%s", (self.event,)).fetchone()

    def test_saved_policy_distinguishes_baseline_errors_and_candidate_latency_in_last_30_minutes(self):
        job = self.two_claims()["sentiment"]
        key = (self.company, "sentiment", "v2")
        self.cn.execute("""INSERT INTO voc.model_review_policy(company_id,scope_key,revision,settings)
            VALUES (%s,'sentiment',1,'{"baseline_served":"v1","candidate_served":"v2","error_limit":2}')""", (self.company,))
        # A legacy policy omits volume and p95 fields. Its inherited limits are 100 and 1.5 times.
        self.cn.execute("""INSERT INTO voc.classification_attempt
            (request_id,attempt_no,started_at,finished_at,assigned_route,assigned_version,outcome,http_ms)
            SELECT %s, n+1, now()-interval '1 minute', now(), CASE WHEN n<=100 THEN 'stable' ELSE 'canary' END,
                CASE WHEN n<=100 THEN 'v1' ELSE 'v2' END, CASE WHEN n<=3 THEN 'failed' ELSE 'succeeded' END,
                CASE WHEN n<=100 THEN 100 ELSE 140 END FROM generate_series(1,200) n""", (job["request_id"],))
        def reason():
            with self.cn.transaction():
                worker.enforce_saved_limits(self.cn, key, "v1", False)
                return self.cn.execute("""SELECT reason FROM voc.classification_rollout
                    WHERE company_id=%s AND scope_key=%s AND candidate_version=%s""", key).fetchone()["reason"]
        self.assertIsNone(reason())  # 3% baseline errors, 0% candidate errors.
        self.cn.execute("""UPDATE voc.classification_attempt SET outcome='succeeded' WHERE request_id=%s
            AND assigned_route='stable'""", (job["request_id"],))
        self.cn.execute("""UPDATE voc.classification_attempt SET http_ms=400,started_at=now()-interval '40 minutes',
            finished_at=now()-interval '39 minutes' WHERE request_id=%s AND attempt_no>190""", (job["request_id"],))
        self.assertIsNone(reason())  # Old calls cannot round the current sample up to 100.
        self.cn.execute("""UPDATE voc.classification_attempt SET started_at=now()-interval '1 minute', finished_at=now()
            WHERE request_id=%s AND attempt_no>190""", (job["request_id"],))
        self.assertEqual(reason(), "candidate_p95")

    def two_claims(self):
        config = self.config
        self.assertTrue(worker.dispatch(self.cn, config))
        self.assertTrue(worker.dispatch(self.cn, config))
        self.assertFalse(worker.dispatch(self.cn, config))
        claimed = [worker.claim(self.cn, config)[1] for _ in range(2)]
        return {job["analysis_kind"]: job for job in claimed}

    def test_handoff_lease_prevents_reclaim_before_http_budget(self):
        for _ in range(2):
            self.assertTrue(worker.dispatch(self.cn, self.config))
        self.cn.execute("UPDATE ticket SET agent_state='HANDOFF' WHERE source_event_id=%s", (self.event,))
        self.cn.execute("UPDATE voc.classification_job SET ready_at=now()+interval '1 day' "
                        "WHERE event_id=%s AND analysis_kind='category'", (self.event,))
        job = worker.claim(self.cn, self.config)[1]
        self.assertTrue(job["handoff_input"])
        remaining = self.cn.execute("SELECT extract(epoch FROM ready_at-clock_timestamp()) AS secs "
                                    "FROM voc.classification_job WHERE request_id=%s",
                                    (job["request_id"],)).fetchone()["secs"]
        self.assertGreater(remaining, 2 * worker.HTTP_TIMEOUT)
        self.assertLessEqual(remaining, worker.LEASE_SECONDS)
        self.assertEqual(worker.claim(self.cn, self.config), (False, None))
        worker.finish(self.cn, job, label="중립", config=self.config)

    def test_two_workers_overlap_on_one_ticket_without_duplicate_attempts(self):
        # Neither model may return until both independent consumers are in predict.
        both_predicting = Barrier(2, timeout=10)
        results = {"category": "delivery", "sentiment": "긍정"}

        def predict(job):
            both_predicting.wait()
            return results[job["analysis_kind"]]

        def consume():
            with psycopg.connect(os.environ["VOC_CLASSIFICATION_TEST_ADMIN_DSN"],
                                 dbname=self.cn.info.dbname, autocommit=True, row_factory=dict_row) as cn:
                cn.execute("SET statement_timeout = '8s'")
                return worker.process_one(cn, self.config)

        with patch.object(worker, "predict", side_effect=predict) as model, ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(consume) for _ in range(2)]
            self.assertTrue(all(f.result(timeout=20) for f in futures))
            self.assertEqual(model.call_count, 2)
            self.assertFalse(worker.process_one(self.cn, self.config))

        jobs = self.jobs()
        self.assertEqual([j["analysis_kind"] for j in jobs], ["category", "sentiment"])
        self.assertTrue(all(j["attempt_count"] == 1 and j["state"] == "succeeded" and j["applied"] for j in jobs))
        self.assertEqual(self.ticket()["category_id"], self.category)
        self.assertEqual(self.ticket()["sentiment"], results["sentiment"])

    def test_two_independent_routes_idempotent_redelivery_and_tenant_isolation(self):
        self.assertFalse(worker.dispatch(self.cn, replace(self.config, company=uuid4())))
        claimed = self.two_claims()
        self.assertEqual(claimed["sentiment"]["model_version"], "v2")
        self.assertEqual(claimed["category"]["model_version"], "v1")
        self.assertEqual(claimed["sentiment"]["model_text"], "첫 본문")
        self.assertEqual(self.ticket()["category_status"], "running")
        worker.finish(self.cn, claimed["category"], "delivery")
        worker.finish(self.cn, claimed["sentiment"], "긍정")
        self.cn.execute("UPDATE voc.ticket_analysis_outbox SET published_at=NULL WHERE company_id=%s", (self.company,))
        worker.dispatch(self.cn, replace(self.config,percent=0))
        self.assertIsNone(worker.claim(self.cn, self.config)[1])
        self.assertEqual(len(self.jobs()), 2)
        self.assertEqual(self.ticket()["category_id"], self.category)
        self.assertEqual(self.ticket()["sentiment"], "긍정")
        self.assertTrue(all(job["applied"] and job["state"]=="succeeded" for job in self.jobs()))

    def test_expired_attempt_fenced_and_retry_uses_original_release(self):
        item = self.two_claims()["sentiment"]
        self.cn.execute("UPDATE voc.classification_job SET ready_at=now() WHERE request_id=%s", (item["request_id"],))
        _, retry = worker.claim(self.cn, replace(self.config,percent=0))
        self.assertEqual((retry["request_id"], retry["model_version"], retry["attempt_count"]), (item["request_id"],"v2",2))
        worker.finish(self.cn, item, "부정")
        self.assertIsNone(self.ticket()["sentiment"])
        worker.finish(self.cn, retry, "중립")
        self.assertEqual(self.ticket()["sentiment"], "중립")
        history = self.cn.execute("SELECT outcome FROM voc.classification_attempt WHERE request_id=%s ORDER BY attempt_no",
                                  (item["request_id"],)).fetchall()
        self.assertEqual([r["outcome"] for r in history], ["expired", "succeeded"])

    def test_pending_category_keeps_its_release_when_sentiment_is_promoted(self):
        previous = self.two_claims()["category"]
        worker.finish(self.cn, previous, error=worker.PredictionError("http_503"))
        self.cn.execute("UPDATE voc.classification_job SET ready_at=now() WHERE request_id=%s",
                        (previous["request_id"],))
        promoted = replace(self.config, stable=worker.Release("v2", "http://v2", uses_customer_features=True),
                           category=self.config.stable,
                           rollout=SentimentRollout("voc", "sentiment", "http://traefik"))
        _, retry = worker.claim(self.cn, promoted)
        self.assertEqual((retry["request_id"], retry["model_url"], retry["model_version"]),
                         (previous["request_id"], "http://v1", "v1"))
        self.assertFalse(retry["uses_customer_features"])
        worker.finish(self.cn, retry, "delivery")
        history = self.cn.execute("""SELECT assigned_version, outcome FROM voc.classification_attempt
            WHERE request_id=%s ORDER BY attempt_no""", (retry["request_id"],)).fetchall()
        self.assertEqual(history, [{"assigned_version": "v1", "outcome": "failed"},
                                   {"assigned_version": "v1", "outcome": "succeeded"}])
        self.assertEqual(self.ticket()["category_id"], self.category)

    def test_manual_correction_and_new_revision_are_preserved(self):
        old = self.two_claims()
        self.cn.execute("UPDATE ticket SET category_id=%s,category_status='succeeded' WHERE source_event_id=%s",
                        (self.category,self.event))
        worker.finish(self.cn, old["category"], None)
        self.assertEqual(self.ticket()["category_id"], self.category)
        self.assertFalse(self.jobs()[0]["applied"])
        self.cn.execute("UPDATE voc.silver_message SET body_version=2,body_text='정정 본문' WHERE event_id=%s", (self.event,))
        worker.finish(self.cn, old["sentiment"], "부정")
        self.assertIsNone(self.ticket()["sentiment"])
        with patch.object(worker, "predict", return_value="중립") as predict:
            while worker.process_one(self.cn, self.config):
                pass
        self.assertEqual(predict.call_count, 1)
        self.assertEqual(predict.call_args.args[0]["model_text"], "정정 본문")
        self.assertEqual(self.ticket()["sentiment"], "중립")
        self.assertEqual(self.ticket()["category_id"], self.category)

    def test_sentiment_reclassification_keeps_the_last_successful_value(self):
        initial = self.two_claims()
        worker.finish(self.cn, initial["category"], "delivery")
        worker.finish(self.cn, initial["sentiment"], "중립")

        for version, outcome in enumerate(("http_503", "lease_expired", "succeeded"), start=2):
            with self.subTest(outcome=outcome), patch.object(worker, "MAX_ATTEMPTS", 1):
                self.cn.execute("UPDATE voc.silver_message SET body_version=%s,body_text=%s WHERE event_id=%s",
                                (version, f"정정 본문 {version}", self.event))
                claimed = self.two_claims()
                worker.finish(self.cn, claimed["category"], "delivery")
                job = claimed["sentiment"]
                ticket = self.ticket()
                self.assertEqual((ticket["sentiment"], ticket["sentiment_status"]), ("중립", "running"))

                if outcome == "http_503":
                    worker.finish(self.cn, job, error=worker.PredictionError(outcome))
                elif outcome == "lease_expired":
                    self.cn.execute("UPDATE voc.classification_job SET ready_at=now() WHERE request_id=%s",
                                    (job["request_id"],))
                    self.assertEqual(worker.claim(self.cn, self.config), (True, None))
                else:
                    worker.finish(self.cn, job, "부정")

                ticket = self.ticket()
                stored = next(row for row in self.jobs() if row["request_id"] == job["request_id"])
                expected = ("부정", "succeeded", True) if outcome == "succeeded" else ("중립", "failed", False)
                self.assertEqual((ticket["sentiment"], ticket["sentiment_status"], stored["applied"]), expected)
                self.assertEqual(stored["state"], expected[1])

    def test_withdrawn_input_rechecks_role_before_write_and_resumes_on_confirmation(self):
        job = self.two_claims()["sentiment"]
        self.cn.execute("UPDATE voc.silver_message SET message_kind='unknown' WHERE event_id=%s", (self.event,))
        worker.finish(self.cn, job, "부정")
        self.assertIsNone(self.ticket()["sentiment"])
        self.assertFalse(worker.process_one(self.cn, self.config))
        self.cn.execute("UPDATE voc.silver_message SET message_kind='customer_inquiry' WHERE event_id=%s", (self.event,))
        _, resumed = worker.claim(self.cn, self.config)
        self.assertEqual(resumed["request_id"], job["request_id"])
        worker.finish(self.cn, resumed, "긍정")
        self.assertEqual(self.ticket()["sentiment"], "긍정")

    def test_manual_sentiment_remains_protected_if_it_matches_the_last_model_projection(self):
        claimed = self.two_claims()
        worker.finish(self.cn, claimed["category"], "delivery")
        worker.finish(self.cn, claimed["sentiment"], "긍정")
        ticket = self.ticket()
        self.cn.execute("INSERT INTO event_type(code) VALUES ('ticket_sentiment_changed')")
        self.cn.execute("""
            INSERT INTO ticket_event(ticket_id,event_type_id)
            SELECT %s,event_type_id FROM event_type WHERE code='ticket_sentiment_changed'
        """, (ticket["ticket_id"],))
        self.cn.execute("UPDATE voc.silver_message SET body_version=2 WHERE event_id=%s", (self.event,))
        with patch.object(worker, "predict", side_effect=lambda job: "부정" if job["analysis_kind"] == "sentiment" else "delivery"):
            while worker.process_one(self.cn, self.config):
                pass
        self.assertEqual(self.ticket()["sentiment"], "긍정")
        self.assertEqual(self.ticket()["sentiment_status"], "succeeded")

    def test_unmapped_category_fails_after_retries_and_abstention_is_a_valid_success(self):
        job = self.two_claims()["category"]
        for number in range(worker.MAX_ATTEMPTS):
            worker.finish(self.cn, job, "unknown-code")
            if number < worker.MAX_ATTEMPTS-1:
                self.cn.execute("UPDATE voc.classification_job SET ready_at=now() WHERE request_id=%s", (job["request_id"],))
                _, job = worker.claim(self.cn, self.config)
        self.assertEqual(self.ticket()["category_status"], "failed")
        self.cn.execute("UPDATE voc.silver_message SET body_version=2,body_text='새 질문' WHERE event_id=%s", (self.event,))
        worker.dispatch(self.cn, self.config)
        _, revised = worker.claim(self.cn, self.config)
        self.assertEqual(revised["analysis_kind"], "category")
        worker.finish(self.cn, revised, None)
        self.assertEqual(self.ticket()["category_status"], "succeeded")
        self.assertIsNone(self.ticket()["category_id"])


if __name__ == "__main__":
    unittest.main()
