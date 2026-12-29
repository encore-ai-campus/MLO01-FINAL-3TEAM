import json
from contextlib import nullcontext
from unittest.mock import patch

from django.test import RequestFactory, SimpleTestCase

from apps.chat import followup, views
from apps.rag.counselor import service
from apps.skills.policy.agent import REVIEW_MESSAGE, UNSUPPORTED
from config.http import DeskError


class FollowupTests(SimpleTestCase):
    actor = {"company_id": "one", "staff_user_id": "staff", "can_lookup_policy": True,
             "restricted_menu_codes": ["lineage"]}
    question = "도서 대출 기간은?"
    empty = {"answer": UNSUPPORTED, "quotes": [], "unavailable": True}

    def setUp(self):
        self.salt = followup.scope(self.actor, "session")

    def test_bound_context(self):
        with patch("django.core.signing.time.time", return_value=1000):
            token = followup.offer(self.empty, self.question, 0, self.salt)["followup"]["token"]
            for salt in [followup.scope(self.actor, "other"),
                         followup.scope(dict(self.actor, staff_user_id="other"), "session"),
                         followup.scope(dict(self.actor, company_id="two"), "session")]:
                with self.assertRaises(DeskError):
                    followup.resolve("동관", token, salt)
            for text, value in [("동관", token + "x"), ("도서", token), ("가" * 400, token)]:
                with self.assertRaises(DeskError):
                    followup.resolve(text, value, self.salt)
        with patch("django.core.signing.time.time", return_value=1601), self.assertRaises(DeskError):
            followup.resolve("동관", token, self.salt)

    def test_limit(self):
        q, turn = self.question, 0
        for text in ("동관", "대학생"):
            data = followup.offer(self.empty, q, turn, self.salt)
            q, turn = followup.resolve(text, data["followup"]["token"], self.salt)
        self.assertEqual(q, "(대학생) (동관) 도서 대출 기간은?")
        self.assertNotIn("followup", followup.offer(self.empty, q, turn, self.salt))

    def test_only_missing_evidence(self):
        for data in [dict(self.empty, answer=REVIEW_MESSAGE), service.gpu_notice("장애")["result"],
                     {"answer": "문서?", "quotes": [], "candidate_method": "catalog"},
                     {"answer": "답변", "quotes": [{}]}]:
            self.assertEqual(followup.offer(data, self.question, 0, self.salt), data)
        parts = [dict(self.empty, question=self.question), dict(question="다른 항목", answer="답", quotes=[{}])]
        result = followup.offer({"parts": parts}, "복합", 0, self.salt)
        self.assertEqual(result["parts"][0]["followup"]["question"], self.question)
        self.assertNotIn("followup", result["parts"][1])

    def test_conditions_stay_with_original_clause(self):
        question = "(두 상품은 3만 원과 2만 원입니다.) (카드로 결제했습니다.) 부분 취소 시 얼마가 환불되나요?"
        with (patch.object(service.aws_gpu, "enabled", return_value=False),
              patch.object(service, "plan_question", return_value={question: "policy"}) as plan):
            for turn, text, split in [(2, question, False), (0, question, True),
                                      (1, "(교환도 되나요?) 취소하면 환불되나요?", True)]:
                events = service.answer_events("session", "one", text, turn=turn)
                self.assertEqual(next(events), {"stage": "plan"})
                self.assertEqual(next(events), {"stage": "search"})
                self.assertEqual(plan.called, split)
                events.close()
                plan.reset_mock()

    def test_stream_then_json_search(self):
        questions = []

        def events(session, company, question, audit, mode, turn):
            self.assertEqual(turn, len(questions))
            questions.append(question)
            yield {"stage": "plan"}
            yield {"result": {"answer": "어느 열람실을 이용하시나요?", "quotes": []}
                   if len(questions) == 1 else {"answer": "7일", "quotes": [{"id": 1}]}}

        def ask(**kw):
            req = RequestFactory().post("/", kw, HTTP_ACCEPT="application/json" if "continuation" in kw
                                        else "application/x-ndjson")
            req.COOKIES["voc_desk_session"] = "session"
            return views.answer_question(req)

        with (patch.object(service, "read_snapshot", side_effect=lambda: nullcontext(None)),
              patch.object(service, "current_actor", return_value=self.actor) as actor,
              patch.object(service, "answer_events", side_effect=events)):
            response = ask(question=self.question)
            result = json.loads(list(response.streaming_content)[-1])["result"]
            token = result["followup"]["token"]
            answer = json.loads(ask(question="동관", continuation=token).content)
            self.assertEqual(answer, {"answer": "7일", "quotes": [{"id": 1}],
                                      "display_answer": "안녕하세요. 상담사님, “(동관) 도서 대출 기간은?”에 대해 안내드리겠습니다.\n7일"})
            self.assertEqual(questions, [self.question, "(동관) 도서 대출 기간은?"])
            self.assertEqual(actor.call_count, 4)
            actor.return_value = dict(self.actor, can_lookup_policy=False)
            with self.assertRaises(DeskError):
                ask(question="본관", continuation=token)
            self.assertEqual(len(questions), 2)
