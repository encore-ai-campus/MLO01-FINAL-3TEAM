from django.test import SimpleTestCase, override_settings

from apps.rag.counselor import context_rules as rules
from apps.rag.counselor.lexical import query_for_index


class PolicyContextTests(SimpleTestCase):
    def test_distinguish_first_scan_from_transit_and_returns(self):
        for text in ("송장만 있고 집하 이력이 없어요", "택배 번호만 뜨고 아직 안 가져가셨어요", "송장 발급 후 집하 전일 때"):
            self.assertTrue(rules.before_pickup(text), text)
        for text in ("송장 발급 후 집하 뒤 이동이 없어요", "교환 송장만 있고 집하 기록이 없어요",
                     "집하 전과 집하 후 차이", "운송장 번호가 바뀌었어요", "택배 번호를 알고 싶어요"):
            self.assertFalse(rules.before_pickup(text), text)

    def test_evidence_only_when_a_matching_rule_exists(self):
        before = dict(heading_path="집하 기록이 없는 경우", body_text="송장 발급 시각", source_positions=[])
        after = dict(heading_path="집하 후", body_text="마지막 이동 시각", source_positions=[])
        sources = [after, before]
        question = "송장만 있고 집하 기록이 없어요"
        self.assertEqual(rules.for_generation(question, sources), [before])
        self.assertIs(rules.for_generation("집하 후 이동이 없어요", sources), sources)
        self.assertIs(rules.for_generation(question, [after, after])[0], after)
        after["heading_path"] = "제1조 | 제2조"
        self.assertIs(rules.for_generation(question, sources), sources)
        self.assertEqual(len(sources), 2)

    def test_extra_terms_only_for_one_order_and_two_approvals(self):
        for q in ("주문번호는 하나인데 승인 알림이 두 건이에요", "하나의 주문에 중복 승인이 의심됩니다"):
            self.assertIn("승인번호", rules.lexical_hint(q))
        for q in ("주문이 두 건인데 승인 알림도 두 건입니다", "하나의 주문에 승인 하나", "휴가 중복 승인"):
            self.assertEqual(rules.lexical_hint(q), "")

    def test_staff_query_opt_in(self):
        question = "송장만 있고 집하 기록이 없어요"
        with override_settings(VOC_POLICY_CONTEXT_RULES=False):
            baseline = query_for_index(question)
        with override_settings(VOC_POLICY_CONTEXT_RULES=True):
            self.assertEqual(query_for_index(question), baseline + rules.lexical_hint(question))

    def test_duplicate_approval_preserves_other_intents_and_missing_rules(self):
        topic = "주문번호 하나인데 승인 알림이 두 건입니다"
        rule = dict(heading_path="승인과 주문", body_text="승인번호 상태, 주문 연결 확인", source_positions=[])
        other = dict(heading_path="승인 안내", body_text="승인번호 확인", source_positions=[])
        rows = [other, rule]
        self.assertEqual(rules.for_generation(topic, rows), [rule])
        for extra in (" 취소 절차", " 출고 시점", " 환불 기한"):
            self.assertIs(rules.for_generation(topic + extra, rows), rows)
        rule["body_text"] = "상태와 연결"
        self.assertIs(rules.for_generation(topic, rows), rows)
        self.assertFalse(rules.duplicate_approval("결제한 주문 두 개에 승인 두 건입니다"))

    def test_pickup_passages_preserve_exceptions_and_batch_scans(self):
        question = "송장만 있고 집하 이력이 없어요"
        section = "집하 기록이 없는 경우"
        rule = dict(heading_path=section, text="첫 집하 전 송장 발급 시각부터 센다.")
        case = dict(heading_path=section, text="여러 상자의 차량 번호")
        special = dict(heading_path=section, text="다만, 분할 발송은 제외한다.")
        evidence = {1: case, 2: rule, 3: special}
        self.assertEqual(rules.pickup_passages(question, evidence), {1: rule, 2: special})
        self.assertIs(rules.pickup_passages("여러 상자 중 " + question, evidence), evidence)
        self.assertEqual(rules.pickup_passages(question, {1: case}), {1: case})

    def test_order_status_passage_requires_both_verification_and_link(self):
        q = "주문 하나에 승인 알림 두 건이에요"
        relation = dict(text="승인번호 각각의 상태와 주문 연결을 확인합니다.")
        separate = dict(text="두 승인에 별도 주문이 있으면 각각 처리합니다.")
        rows = {1: separate, 2: relation}
        self.assertEqual(rules.context_passages(q, rows), {1: relation})
        self.assertIs(rules.context_passages(q + " 환불은요?", rows), rows)
        relation["text"] = "승인번호 각각의 상태 확인"
        self.assertIs(rules.context_passages(q, rows), rows)
