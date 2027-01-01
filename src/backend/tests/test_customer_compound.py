import gc
from contextlib import nullcontext
from threading import Barrier
from unittest.mock import Mock, patch
from weakref import ref

from django.test import SimpleTestCase

from apps.chat import customer_policy
from apps.skills.policy import customer_parallel as parallel, planning
from apps.skills.policy.customer_faq import prioritize_confirmation
from tests.customer_faq_grading import equivalent_shipping_refund


class Caller:
    def generate(self, *args):
        raise AssertionError("unexpected model call")

    def snapshot(self):
        raise AssertionError("vector threads must not open a DB cursor")


class CompoundLookupTests(SimpleTestCase):
    def setUp(self):
        self.owner = Caller()
        self.parts = ["주문번호는 어떻게 찾나요?", "매장 픽업은 며칠 보관되나요?"]
        self.addCleanup(parallel.clear)
        revision = patch.object(parallel.semantic, "query_revision", return_value="v1")
        self.rev = revision.start()
        self.addCleanup(revision.stop)

    def start(self):
        return planning.plan_question(" ".join(self.parts), generate=self.owner.generate)

    def lookup(self, q, *, owner=None, company="a", version="v1"):
        event = {}
        hits = parallel.search(company, q, [version], (owner or self.owner).snapshot, event)
        return hits, event

    def test_parallelism_order_and_one_shot(self):
        barrier = Barrier(2, timeout=3)

        def dense(q, company, kind, versions):
            self.assertEqual((company, kind, versions), ("a", "policy", ["v1"]))
            barrier.wait()
            return [q]

        plan = self.start()
        first, second = plan
        with patch.object(parallel.semantic, "search", side_effect=dense) as search:
            self.assertEqual(self.lookup(first), ([first], {"parallel": "paired"}))
            self.assertEqual(self.lookup(second), ([second], {"parallel": "reused"}))
            self.assertEqual(search.call_count, 2)
            search.side_effect = None
            search.return_value = ["new"]
            self.assertEqual(self.lookup(second), (["new"], {}))

    def test_private_result_invalidated_by_scope_order_owner_timeout_or_model(self):
        for change in ("tenant", "revision", "worker", "document", "order", "expiry"):
            with self.subTest(change=change), patch.object(parallel.semantic, "search", return_value=["original"]):
                self.rev.return_value = "v1"
                plan = self.start()
                first, second = plan
                self.lookup(first)
                if change == "revision":
                    self.rev.return_value = "v2"
                with patch.object(parallel.semantic, "search", return_value=["fresh"]), \
                        patch.object(parallel, "monotonic", return_value=float("inf") if change == "expiry" else 0):
                    value, event = self.lookup(first if change == "order" else second,
                        owner=Caller() if change == "worker" else None,
                        company="b" if change == "tenant" else "a",
                        version="v2" if change == "document" else "v1")
                    self.assertEqual((value, event), (["fresh"], {}))

    def test_evaluation_keeps_its_own_index_tables_and_audit(self):
        tables = object()
        snapshot = Mock(side_effect=lambda: nullcontext(None))
        index = Mock(return_value=["scoped"])
        audit = {}
        repo = customer_policy.repository
        with (patch.object(repo, "customer_versions", return_value=["v"]) as versions,
              patch.object(repo, "answer_candidates", return_value=([], [], "hybrid")) as candidates,
              patch.object(repo, "active_sections", return_value=[dict(section_id="s", version_id="v")]) as sections,
              patch.object(parallel, "search", side_effect=AssertionError("live lookup")),
              patch.object(parallel.semantic, "search", side_effect=AssertionError("live index"))):
            self.assertEqual(customer_policy.search(
                "a", "q", worker_snapshot=snapshot, worker_tables=tables, index=index, audit=audit), [])
            index.assert_called_once_with("q", "a", "policy", versions=["v"])
            self.assertIs(candidates.call_args.kwargs["tables"], tables)
            self.assertIs(candidates.call_args.kwargs["audit"], audit)
            self.assertEqual(audit["method"], "hybrid")
            self.assertTrue(customer_policy.still_allowed(
                "a", [{"section_id": "s", "version_id": "v"}], worker_snapshot=snapshot, worker_tables=tables))
            self.assertIs(sections.call_args.kwargs["tables"], tables)
            self.assertTrue(all(call.kwargs["tables"] is tables for call in versions.call_args_list))

    def test_empty_permissions_skip_cached_candidates(self):
        plan = self.start()
        first, second = plan
        with patch.object(parallel.semantic, "search", return_value=["old"]):
            self.lookup(first)
        snapshot = Mock()
        snapshot.return_value = nullcontext(None)
        with patch.object(customer_policy.repository, "customer_versions", return_value=[]):
            self.assertEqual(customer_policy.search("a", second, worker_snapshot=snapshot), [])
        with patch.object(parallel.semantic, "search", return_value=["fresh"]):
            self.assertEqual(self.lookup(second), (["fresh"], {}))

    def test_early_handoff_drops_plan_and_saturation_falls_back(self):
        plan = self.start()
        weak = ref(plan)
        del plan
        gc.collect()
        self.assertIsNone(weak())
        plan = self.start()
        with patch.object(parallel._slots, "acquire", return_value=False), \
                patch.object(parallel.semantic, "search", return_value=[]) as search:
            for part in plan:
                self.assertEqual(self.lookup(part), ([], {}))
            self.assertEqual(search.call_count, 2)

    def test_failure_never_becomes_empty_evidence(self):
        plan = self.start()
        first, second = plan

        def lookup(q, *args, **kwargs):
            if q == second:
                raise TimeoutError
            return [q]

        with patch.object(parallel.semantic, "search", side_effect=lookup):
            with self.assertRaises(TimeoutError):
                self.lookup(first)
        self.assertIsNone(parallel._pending.get())

    def test_one_kit_not_two_requests(self):
        q = "확장형 M8 두 세트 구성품으로 오는 연결핀이랑 받침발의 개수가 궁금해요."
        self.assertEqual(planning.plan_question(q, generate=self.owner.generate), {q: "policy"})
        self.assertFalse(planning._kit_contents(q.replace("받침발", "핀")))
        self.assertFalse(planning._kit_contents(q.replace("개수가", "개수와 반품 방법이")))
        for other in ["가격과 구성품 비교", "배송과 부품 수량", "환불 기간과 배송료"]:
            self.assertFalse(planning._kit_contents(q + " " + other))


class CustomerConfirmationTests(SimpleTestCase):
    def test_promote_one_confirmation_only(self):
        q = "운송장 하나에 주문 두 건이 묶여 있어요. 한 건의 배송지만 따로 바꿀 수 있나요?"
        match = dict(title="FAQ", heading_path="같은 상자에서 하나만 다른 주소로 보내기",
                     body_text="나눌 수 있는지 먼저 확인합니다. 인계 뒤에는 처리 결과를 확인합니다.")
        other = {**match, "body_text": "출고 일시를 조회해 주세요."}
        sources = [other, match]
        self.assertEqual(prioritize_confirmation(q, sources), [match, other])
        self.assertIs(prioritize_confirmation(q + " 그리고 취소는요?", sources), sources)
        ambiguous = [other, match, match.copy()]
        self.assertIs(prioritize_confirmation(q, ambiguous), ambiguous)

    def test_approved_rule_only_for_full_cancellation_and_same_citation(self):
        question = "발송 전에 전부 취소했어요. 배송비도 환급되나요?"
        answer = "출고 전에 주문 전체를 취소하면 결제한 배송비도 함께 돌려받습니다."
        quote = dict(section_id="s", version_no=1, text=answer, title="FAQ",
                     heading_path="취소 › Q12 취소 수수료가 있나요?", location="문단 26")
        row = dict(quote, body_text=answer, source_positions=["문단 26"])

        def accepted(q=question, a=answer, **overrides):
            return equivalent_shipping_refund(q, [96], a, [{**quote, **overrides}], [row])

        self.assertTrue(accepted())
        self.assertFalse(accepted(q=question.replace("전부", "일부")))
        self.assertFalse(accepted(q=question.replace("전에", "후에")))
        self.assertFalse(accepted(q=question + " 언제 입금되나요?"))
        self.assertFalse(accepted(a="배송비가 환급됩니다."))
        self.assertFalse(accepted(section_id="a"))
        self.assertFalse(accepted(version_no=2))
        self.assertFalse(accepted(location="다른 문단"))
        self.assertFalse(accepted(text=answer + " 3일 소요됩니다."))
