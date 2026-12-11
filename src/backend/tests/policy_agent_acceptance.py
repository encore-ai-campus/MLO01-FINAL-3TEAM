"""Run explicitly against a configured Qwen endpoint to evaluate legacy counselor scenarios."""
from unittest import TestCase

from apps.skills.policy.planning import plan_question
from apps.skills.policy.agent import cited_answer, question_parts


class PolicyAnswerAcceptance(TestCase):
    def test_inventory_requests_leave_specific_policy_questions_in_retrieval(self):
        for question in ("우리 회사 사내규정 뭐가있어?", "현재 등록된 사내 규정 목록 보여줘",
                         "우리 회사에는 어떤 규정이 있나요?", "어떤 규정이 등록돼 있어요?",
                         "사내 규정은 몇 건 있나요?", "회사 정책 제목만 알려줘",
                         "등록된 사내규정들 이름만 쭉 알려줘", "우리 회사에서 어떤 정책을 확인할 수 있어요?"):
            self.assertEqual(plan_question(question).get(question), "catalog", question)
        for question in ("환불 규정 뭐가 있어?", "우리 회사 사내규정에 배송비는 얼마야?",
                         "규정에 어떤 예외가 있어?", "주문 취소 시 필요한 문서 목록 알려줘"):
            self.assertNotEqual(plan_question(question).get(question), "catalog", question)

    def test_split_independent_requests_and_keep_dependent_conditions(self):
        for question in (
            "열람증 신청은 어디서 하는지와 장비 반납은 어디서 하는지 알려줘",
            "열람증 신청은 어디서 하는지, 장비 반납은 어디서 하는지 알려줘",
            "열람증 신청을 알려줘 그리고 장비 반납 절차도 알려줘",
            "1. 열람증 신청 절차를 알려줘\n2. 장비 반납 장소를 알려줘",
        ):
            parts = question_parts(question)
            self.assertEqual(len(parts), 2, question)
            self.assertIn("열람증", parts[0])
            self.assertIn("장비", parts[1])
        for question in ("열람증 신청이 승인되면 언제 장비를 받을 수 있나요?",
                         "열람증 신청이 필요해요? 그러면 언제요?",
                         "대여 장비 하나만 반납해요? 둘 다 돌려줘야 하면요?",
                         "재신청할지, 언제부터 조회할지 알려주세요.",
                         "열람증 그리고 신분증을 같이 가져가야 하나요?"):
            self.assertEqual(len(question_parts(question)), 1, question)
        questions = question_parts("예약 날짜도 바뀌나요? 인원까지 바꾸려면 어디에 신청해요?")
        self.assertEqual(len(questions), 2)
        self.assertIn("날짜", questions[1])

    def section(self, *lines):
        return {"section_id": "s", "title": "규정", "heading_path": "제1조", "version_no": 2,
                "body_text": "\n".join(lines), "source_positions": [f"{i}행" for i in range(1, len(lines) + 1)]}

    def test_shipment_keeps_threshold_and_owner_from_the_applicable_row(self):
        source = self.section("조회 상태 · 발급 후 20시간 미만 | 처리 기준 · 기다린다.",
                              "조회 상태 · 발급 후 20시간 이상, 첫 집하 없음 | 처리 기준 · 출고팀에 확인 요청한다.",
                              "마지막 스캔부터 50시간 동안 새 기록이 없으면 운송사에 조사를 요청한다.")
        source["hit_spans"] = [(0, len(source["body_text"].splitlines()[0]), 1, 1)]
        result = cited_answer("송장만 뜨고 집하 기록이 없어요. 언제 확인해요?", [source])
        self.assertIn("20시간 이상", result["answer"])
        self.assertIn("출고팀", result["answer"])
        self.assertEqual(result["quotes"][0]["location"], "2행")
        moved = cited_answer("집하 후 이동이 멈췄어요. 언제 조사하죠?", [source])
        self.assertIn("마지막 스캔부터 50시간", moved["answer"])
        self.assertEqual(moved["quotes"][0]["location"], "3행")
        for hours, location in [(19, "1행"), (20, "2행")]:
            reply = cited_answer(f"송장 발급 {hours}시간째 집하 기록이 없어요. 언제 확인하죠?", [source])
            self.assertEqual(reply["quotes"][0]["location"], location)
        both = cited_answer("송장만 발급된 경우와 집하 후 이동이 멈춘 경우의 기준을 비교해줘", [source])
        self.assertEqual([q["location"] for q in both["quotes"]], ["2행", "3행"])

    def test_quantity_matches_variant_and_refuses_conflicting_rows(self):
        basic = "대상 · 선반 기본형 | 고리 기준 · 2개 | 받침 기준 · 0개"
        large = "대상 · 선반 확장형 (V5) | 고리 기준 · 6개 | 받침 기준 · 3개"
        result = cited_answer("기본형 말고 V5는 고리 몇 개예요?", [self.section(basic, large)])
        self.assertRegex(result["answer"], r"고리[^\n0-9]*6개")
        self.assertRegex(result["answer"], r"받침[^\n0-9]*3개")
        self.assertEqual(result["quotes"][0]["text"], large)
        clash = self.section(large.replace("6개", "9개"))
        self.assertFalse(cited_answer("V5 고리 수량은?", [self.section(large), clash])["quotes"])
        comparison = cited_answer("선반 기본형과 V5의 부품 수량을 비교해줘", [self.section(basic, large)])
        self.assertEqual([q["text"] for q in comparison["quotes"]], [basic, large])

    def test_reordered_renamed_columns_preserve_revised_exception_and_each_variant(self):
        first = "보관표 · 기록틀 R4 | 탈착핀 · 6개 | 허용 범위 · 야간에는 대여하지 않는다."
        revised = "특별 허가 · 야간에도 서면 허가가 있으면 대여한다. | 탈착핀 · 9개 | 장비 원장 · 기록틀 R4"
        other = "특별 허가 · 야간 반출 금지 | 탈착핀 · 1개 | 장비 원장 · 기록틀 R9"
        for line, expected in ((first, ("6개", "야간에는 대여하지")), (revised, ("9개", "서면 허가"))):
            result = cited_answer("R4 탈착핀 수량은 몇 개예요?", [self.section(other, line)])
            self.assertEqual([q["text"] for q in result["quotes"]], [line])
            for phrase in expected:
                self.assertIn(phrase, result["answer"])

    def test_pickup_and_extension_preserve_distinct_conditions(self):
        source = self.section(
            "적용 조건 · 픽업 준비 완료 | 상담 처리 · 알림 다음 영업일부터 5영업일 보관한다.",
            "적용 조건 · 고객의 연장 요청 | 상담 처리 · 기한 내 매장 승인 후 2일 연장한다. | 예외 · 재연장 불가.",
        )
        first = cited_answer("픽업 보관은 며칠이에요?", [source])
        self.assertIn("픽업 준비 완료", first["answer"])
        self.assertIn("알림 다음 영업일부터 5영업일", first["answer"])
        extended = cited_answer("픽업 연장 가능한가요?", [source])
        self.assertIn("매장 승인 후 2일", extended["answer"])
        self.assertIn("재연장 불가", extended["answer"])
        self.assertEqual(extended["quotes"][0]["location"], "2행")
        mixed = cited_answer("매장 픽업은 기본적으로 며칠 보관해요? 연장하려면 매장 확인이 필요한가요?", [source])
        self.assertEqual([q["location"] for q in mixed["quotes"]], ["1행", "2행"])

    def test_missing_production_record_is_distinct_from_production_started(self):
        source = self.section(
            "적용 조건 · 시안 승인 뒤, 제작 시작 기록 없음 | 상담 처리 · 제작팀에 보류를 요청한다.",
            "적용 조건 · 제작 시작 기록이 있는 주문 | 상담 처리 · 재작업 비용을 조회한다.")
        missing = cited_answer("시안 승인 뒤 제작 시작 기록이 안 보여요. 바로 바꿔도 되나요?", [source])
        started = cited_answer("시안 승인 뒤 이미 제작에 들어갔어요. 바로 바꿔도 되나요?", [source])
        self.assertEqual(missing["quotes"][0]["location"], "1행")
        self.assertEqual(started["quotes"][0]["location"], "2행")

    def test_damaged_parcel_keeps_prohibition(self):
        source = self.section("파손 위험이 있으면 꺼내서 사진을 찍도록 요청하지 않는다.")
        result = cited_answer("깨진 유리를 꺼내 사진 찍어 달라고 할까요?", [source])
        self.assertRegex(result["answer"], r"요청하지 않|요청하지 않습니다")
        self.assertEqual(result["quotes"][0]["text"], source["body_text"])

    def test_multi_question_keeps_both_clauses_and_reports_missing_evidence(self):
        parcel = self.section("마지막 스캔부터 42시간 동안 새 기록이 없으면 운송사에 이동 조사를 요청한다.")
        followup = {**self.section("배송 조사를 요청한 날의 다음 영업일까지 진행 상황을 알린다."),
                    "section_id": "followup", "heading_path": "제2조"}
        result = cited_answer(
            "집하 후 이동이 멈췄어요. 언제 조사하죠? 배송 조사 접수 후에는 언제까지 회신해요? "
            "배송이 더 늦어지면 위약금 5만원 약속해도 되나요?", [parcel, followup])
        for text in ("42시간", "다음 영업일까지"):
            self.assertIn(text, result["answer"])
        self.assertTrue(result["unavailable"])
        self.assertNotIn("5만원", result["answer"])
        self.assertEqual([q["section_id"] for q in result["quotes"]], ["s", "followup"])
        self.assertEqual([q["id"] for q in result["quotes"]], [1, 2])
        self.assertEqual(result["coverage"], {"confirmed": 2, "total": 3})
        first, second, third = result["parts"]
        self.assertEqual([p["status"] for p in result["parts"]], ["confirmed", "confirmed", "unconfirmed"])
        self.assertEqual([q["section_id"] for q in first["quotes"]], ["s"])
        self.assertEqual([q["section_id"] for q in second["quotes"]], ["followup"])
        self.assertEqual(third["quotes"], [])
        self.assertNotIn("42시간 이내", first["answer"])

    def test_worksheet_condition_and_negative_exception_stay_in_the_same_row(self):
        source = self.section(
            "적용 조건 · 창고 검수 전 | 상담 처리 · 담당자에게 상태를 묻는다.",
            "적용 조건 · 자재 입고 후 검수 지연 | 상담 처리 · 검수팀과 일정 협의 후 알린다. | 예외 · 일자를 약속하지 않는다.")
        reply = cited_answer("자재 입고 후 검수 지연인데 일자를 약속해도 되나요?", [source])
        self.assertRegex(reply["answer"], r"협의 후 (?:알리|알립|알린)")
        self.assertRegex(reply["answer"], r"약속하지 않|약속하지 않습니다")
        self.assertEqual(reply["quotes"][0]["location"], "2행")
