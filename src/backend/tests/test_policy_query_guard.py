from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from apps.skills.policy import planning
from apps.skills.policy.query_guard import single_condition_request, split_failure


def generated(*parts):
    return {"parts": [{"question": text} for text in parts]}


class QueryGuardTests(SimpleTestCase):
    facts = "구매 시점 일주일 전, 사용 여부 미사용"
    split = generated("구매 시점 일주일 전에 환불이 가능한가요?",
                      "사용 여부가 미사용일 경우 환불이 가능한가요?")

    def both_paths(self, query, response, expected, *, calls=1):
        for worker in (True, False):
            with self.subTest(worker=worker), patch.object(planning, "run_skill") as web:
                model = Mock(return_value=response) if worker else web
                web.return_value = response
                result = planning.plan_question(query, generate=model if worker else None)
                self.assertEqual(list(result.items()), [(q, "policy") for q in expected])
                self.assertEqual(model.call_count, calls)
                if worker:
                    web.assert_not_called()

    @override_settings(VOC_POLICY_PLAN_GUARD=False)
    def test_one_decision_uses_original_facts_without_inventing_a_topic(self):
        for query in (self.facts, "구매 시점: 7일 전, 사용 여부: 미사용",
                      "구매일 3일 전 / 사용 여부 미개봉", "사용 여부 미사용, 구매 시점 일주일 전",
                      "일주일 전 구매했고, 미사용인데 환불 가능한가요?",
                      "구매한 지 3일이고 개봉했는데 교환 가능한가요?",
                      "어제 샀고 사용하지 않았는데 환불받을 수 있나요?"):
            with self.subTest(query=query):
                self.both_paths(query, self.split, [query], calls=0)

    def test_preserve_independent_questions_and_comparisons(self):
        for query in ("미사용 상품을 일주일 전 구매했는데 환불과 교환을 비교해 주세요.",
                      "일주일 전에 구매했고 미사용인데 환불 가능한가요? 배송비도 내나요?",
                      "구매한 지 7일, 미사용입니다. 배송비와 환불 수수료는 각각 얼마죠?",
                      "미사용 상품을 구매한 지 7일인데 교환 또는 환불 가능한가요?"):
            self.assertFalse(single_condition_request(query))
        parts = ["환불 기간은?", "교환 절차는?"]
        self.both_paths("환불 기간과 교환 절차를 알려줘", generated(*parts), parts)
        self.both_paths(" ".join(parts), None, parts, calls=0)

    def test_inserted_subject_particle_can_preserve_a_full_ordered_clause(self):
        query = "등록 신청 기한, 사용 여부 미사용"
        parts = ["등록 신청 기한은 언제인가요?", "사용 여부가 미사용일 경우 어디에 기록하나요?"]
        self.assertIsNone(split_failure(query, parts))
        self.both_paths(query, generated(*parts), parts)
        # Sharing just the first four characters is not enough.
        self.assertEqual(split_failure(query, [parts[0], "사용 여부별로 미사용일 경우 어디에 기록하나요?"]),
                         "unanchored subquestion")

    def test_unrelated_rewrite_discards_the_entire_plan(self):
        query = "승인 취소 기준, 등록 신청 요건"
        response = generated("승인 취소 기준은?", "가족 돌봄 휴가를 어떻게 신청하나요?")
        self.both_paths(query, response, [query])
        with self.assertRaisesRegex(ValueError, "unanchored subquestion"):
            planning.plan_question(query, generate=Mock(return_value=response), fallback_on_unanchored=False)

    def test_preserve_condition_polarity_unit_amount_and_item(self):
        for original, changed in (("미사용", "사용"), ("미사용이 아님", "미사용"),
                                  ("환불 불가", "환불 가능"), ("7일 이내", "14일 이내"),
                                  ("7일 전", "7일 후"), ("7일 이내", "7일 초과"), ("7일", "7개월"),
                                  ("금액 5,000원", "금액 6,000원"), ("품목 M8", "품목 M9"),
                                  ("사용하지 않음", "사용함"), ("미개봉", "개봉")):
            with self.subTest(changed=changed):
                query = f"교환 접수 기준 {original}, 주소 변경 절차"
                parts = [f"교환 접수 기준 {changed}은?", "주소 변경 절차는?"]
                self.assertEqual(split_failure(query, parts), "changed qualifier")
                self.both_paths(query, generated(*parts), [query])

    def test_do_not_move_conditions_between_items(self):
        query = "환불 접수 기한 7일, 교환 접수 기한 14일"
        self.both_paths(query, generated("환불 접수 기한 14일?", "교환 접수 기한 7일?"), [query])
        self.both_paths(query, generated("환불 접수 기한?", "교환 접수 기한 14일?"), [query])

        query = "환불 접수 기한 7일과 교환 접수 기한 14일"
        self.both_paths(query, generated("환불 접수 기한 14일?", "교환 접수 기한 7일?"), [query])

    def test_no_recovery_for_worker_transport_schema_or_too_many_questions(self):
        for error in (OSError("offline"), ValueError("invalid structured output")):
            with self.assertRaises(type(error)):
                planning.plan_question("기간과 비용", generate=Mock(side_effect=error))
        for output in (None, {}, {"parts": []}, {"parts": [None]}, generated(" ")):
            with self.assertRaises(ValueError):
                planning.plan_question("기간과 비용", generate=Mock(return_value=output))
        parts = ["환불 기한", "교환 조건", "결제 수단", "취소 방법"]
        query = ", ".join(parts)
        self.assertEqual(len(planning.plan_question(query, generate=Mock(return_value=generated(*parts)))), 4)
        with self.assertRaises(ValueError):
            planning.plan_question(query, generate=Mock(return_value=generated(*parts[:3], "다른 주제")))
