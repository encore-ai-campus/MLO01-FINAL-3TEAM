import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import psycopg2

from apps.skills import aws_gpu
from apps.skills.policy import capacity, retrieval


class PolicyCapacityTests(unittest.TestCase):
    def test_coordination_outage_never_submits(self):
        with patch.object(capacity, "_connect", side_effect=psycopg2.OperationalError):
            with self.assertRaisesRegex(aws_gpu.Unavailable, "policy_gpu_coordination"):
                with capacity.policy_slot():
                    self.fail("inference submitted")

    def test_lost_request_releases_connection(self):
        with patch.object(capacity, "_connect") as connect:
            with self.assertRaises(ValueError):
                with capacity.policy_slot():
                    raise ValueError("cancelled")
            connect.return_value.close.assert_called_once()

    @unittest.skipUnless(os.getenv("VOC_TICKET_TEST_ADMIN_DSN"), "Requires isolated PostgreSQL")
    def test_seven_distinct_sessions_block_an_eighth_and_release(self):
        dsn = os.environ["VOC_TICKET_TEST_ADMIN_DSN"]
        with ExitStack() as stack:
            active = []
            for _ in range(8):
                db = psycopg2.connect(dsn)
                db.autocommit = True
                stack.callback(db.close)
                active.append(db)
            for db in active[:7]:
                capacity._acquire(db, capacity.monotonic() + 1)
            with self.assertRaisesRegex(aws_gpu.Unavailable, "policy_gpu_busy"):
                capacity._acquire(active[7], capacity.monotonic() + .2)
            active[2].close()
            capacity._acquire(active[7], capacity.monotonic() + 1)
            with active[7].cursor() as cur:
                cur.execute("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid=%s AND granted",
                            (capacity.NAMESPACE,))
                self.assertEqual(cur.fetchone()[0], 7)

    def test_retrieval_expansions_are_narrow(self):
        for phrase, synonym in (("분리 배송", "상자"), ("택배함", "보관함"),
                                ("결제 가능 금액", "한도"), ("카드 취소가 청구서에", "명세서")):
            self.assertIn(synonym, retrieval.search_text(phrase))
        for phrase in ("배송 방법", "청구서는 어디에 있나요?", "결제 금액", "카드 변경", "택배함 인도 기록 조회"):
            self.assertEqual(retrieval.search_text(phrase), phrase)
