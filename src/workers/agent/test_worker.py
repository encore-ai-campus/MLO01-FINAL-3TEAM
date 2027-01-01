from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock, patch

from .domain import Clarification, Conversation, Decision, Evidence
from .worker import Job, Ports, build_worker


class WorkerTests(TestCase):
    def setUp(self):
        self.job = Job("a", "ticket", 1, "lease")
        self.c = Conversation("a", "ticket", 1, (("customer", "문의"),))
        self.load = Mock(return_value=self.c)
        self.intent = Mock()
        self.evidence = Evidence("a", "7일", True, True, True)
        self.search = Mock(return_value=self.evidence)
        self.reserve = Mock(return_value=True)
        self.handoff = Mock(return_value=True)
        self.current = Mock(return_value=True)
        self.finish = Mock(return_value=True)
        self.record = Mock()
        self.worker = build_worker(Ports(self.load, self.intent, self.search,
                                         self.reserve, self.handoff, self.current, self.finish, self.record))

    def invoke(self, name, **args):
        self.intent.return_value = {"name": name, "arguments": args}
        return self.worker.invoke({"job": self.job})["outcome"]

    def test_end_never_reserves_or_searches(self):
        self.load.return_value = replace(self.c, questions=10)
        self.assertEqual(self.invoke("END", tool_reason_code="CUSTOMER_RESOLVED",
                                     decision_context={"closing_type": "RESOLVED"}), "END")
        self.finish.assert_called_once_with(self.job, Decision("END", "CUSTOMER_RESOLVED"))
        self.intent.assert_called_once()
        self.search.assert_not_called()
        self.reserve.assert_not_called()
        self.handoff.assert_not_called()

    def test_invalid_end(self):
        from .domain import parse_tool
        for args in ({}, {"tool_reason_code": "CUSTOMER_REQUEST"},
                     {"tool_reason_code": "CUSTOMER_RESOLVED", "text": "x"}):
            self.assertIsNone(parse_tool({"name": "END", "arguments": args}, 0))

    def test_model_evidence(self):
        import json
        from jsonschema import Draft202012Validator
        from .domain import tool_evidence
        from .runtime import TOOLS, audit_tool

        schemas = {t["function"]["name"]: t["function"]["parameters"] for t in TOOLS}
        for schema in schemas.values():
            Draft202012Validator.check_schema(schema)
            fields = schema["properties"]["decision_context"]["properties"]
            for spec in fields.values():
                self.assertEqual(len(spec["enum"]), len(set(spec["enum"])))
        for name, action, code, context, outcome in [
            ("END", {}, "CUSTOMER_ACKNOWLEDGEMENT", {"closing_type": "ACKNOWLEDGEMENT"}, "END"),
            ("END", {}, "CONVERSATION_CLOSED", {"closing_type": "CLOSED"}, "END"),
            ("ASK", {"question": "언제 구매하셨나요?"}, "MISSING_INFORMATION",
             {"missing_information": "PURCHASE_DATE"}, "ASK"),
            ("SEARCH", {"query": "환불 정책"}, "POLICY_LOOKUP", {"policy_topic": "REFUND"}, "ANSWER"),
            ("HANDOFF", {"reason": "CUSTOMER_REQUEST"}, "CUSTOMER_REQUEST",
             {"request_type": "HUMAN"}, "HANDOFF"),
        ]:
            args = dict(action, tool_reason_code=code, decision_context=context)
            Draft202012Validator(schemas[name]).validate(args)
            raw = {"name": name, "arguments": args}
            self.assertEqual(self.invoke(name, **args), outcome)
            self.assertEqual(json.loads(audit_tool(raw)[1]), action)
            result = tool_evidence(raw)
            self.assertEqual((result[0], result[2]), (code, context))
            self.assertTrue(result[1])
        self.search.assert_called_once_with("a", "환불 정책")

    def test_bad_evidence_never_changes_action_or_leaks(self):
        from .domain import tool_evidence
        for code in (None, [], "CUSTOMER_REQUEST", "private@example.org"):
            args = dict(query="배송", tool_reason_code=code, decision_context={"policy_topic": "private@example.org"})
            self.assertEqual(self.invoke("SEARCH", **args), "ANSWER")
            self.assertEqual(tool_evidence({"name": "SEARCH", "arguments": args}), (None, None, None))
        args["tool_reason_code"] = "POLICY_LOOKUP"
        self.assertIsNone(tool_evidence({"name": "SEARCH", "arguments": args})[2])
        self.load.return_value = replace(self.c, questions=10)
        args = dict(question="구매일?", tool_reason_code="MISSING_INFORMATION",
                    decision_context={"missing_information": "PURCHASE_DATE"})
        self.assertEqual(self.invoke("ASK", **args), "HANDOFF")
        self.assertEqual(tool_evidence({"name": "ASK", "arguments": args})[0], "MISSING_INFORMATION")

    def test_audit_redaction(self):
        import json
        from .runtime import audit_tool
        name, encoded = audit_tool({"name": "ASK", "arguments": {
            "question": "환불 test@example.org 010-1234-5678 비밀번호=secret https://example.org"}})
        self.assertEqual(name, "ASK")
        self.assertEqual(json.loads(encoded)["question"].split(), ["환불"] + ["[MASKED]"] * 4)
        self.assertEqual(audit_tool({"name": "SEARCH", "arguments": {"query": {"key": "x"}}}),
                         ("SEARCH", None))

    def test_ask(self):
        self.assertEqual(self.invoke("ASK", question="사용 여부는?"), "ASK")
        self.reserve.assert_called_once_with(self.job, Decision("ASK", "사용 여부는?"))
        self.search.assert_not_called()

    def test_policy_question_shares_limit_and_tenant_check(self):
        self.search.return_value = Clarification("b", "반품 사유는 무엇인가요?")
        self.assertEqual(self.invoke("SEARCH", query="반품비"), "HANDOFF")
        self.search.return_value = Clarification("a", "반품 사유는 무엇인가요?")
        self.load.return_value = replace(self.c, questions=10)
        self.assertEqual(self.invoke("SEARCH", query="반품비"), "HANDOFF")
        self.handoff.assert_called_with(self.job, Decision("HANDOFF", "MAX_QUESTIONS"))
        self.reserve.assert_not_called()

    def test_sensitive_ask_is_blocked_before_reservation(self):
        from .runtime import Runner
        runner = Runner(Mock(), "fixture")
        runner.job = self.job
        runner.step = Mock(return_value="HANDOFF")
        for text in ("실명은 무엇인가요?", "생일은 언제인가요?", "거주지는 어디인가요?",
                     "전화 번호는?", "카드 비밀번호는?", "e-mail?"):
            self.assertTrue(runner.complete(self.job, Decision("ASK", text)))
            runner.step.assert_called_with("HANDOFF", "UNSAFE_OUTPUT")

    def test_policy_clarification_guards(self):
        from . import runtime
        runner = runtime.Runner(Mock(), "fixture")
        runner.input = self.c
        runner.generate = Mock(return_value={"needed": True})
        self.search.side_effect = runner.search
        q = "단순 변심인가요, 제품 불량인가요?"
        result = {"answer": q, "quotes": []}
        def answer(*args, audit, **kwargs):
            audit["generation"] = [{"text": "단순 변심은 고객 부담, 제품 불량은 무료"}]
            return result

        with (patch.object(runtime, "plan_question", return_value={"반품비":"policy"}) as plan,
              patch.object(runtime.customer_policy, "search", return_value=[{}]),
              patch.object(runtime, "single_answer", side_effect=answer),
              patch.object(runtime.customer_policy, "still_allowed", return_value=True) as allowed):
            for text in ("", "예", "환불이 가능합니다.", "계좌 번호는?", "전화번호는?",
                         "실명은 무엇인가요?", "생일은 언제인가요?", "거주지는 어디인가요?",
                         "구매일은? 사용 여부는?", "https://invalid.test?", "배송비는 5000원인가요?"):
                result["answer"] = text
                self.assertEqual(self.invoke("SEARCH", query="반품비"), "HANDOFF", text)
            result["answer"] = q
            result["unavailable"] = True
            self.assertEqual(self.invoke("SEARCH", query="반품비"), "HANDOFF")
            del result["unavailable"]
            runner.input = replace(self.c, turns=(("agent", q), ("customer", "몰라요")))
            self.assertEqual(self.invoke("SEARCH", query="반품비"), "HANDOFF")
            runner.input = self.c
            plan.return_value = {"반품비":"policy", "교환":"policy"}
            self.assertEqual(self.invoke("SEARCH", query="반품비"), "HANDOFF")
            runner.generate.assert_not_called()
            plan.return_value = {"반품비":"policy"}
            runner.input = replace(self.c, turns=(("customer", "불량입니다"),))
            runner.generate.return_value = {"needed": False}
            self.assertEqual(self.invoke("SEARCH", query="반품비"), "HANDOFF")
            self.assertEqual(runner.generate.call_args.args[1]["대화"], runner.input.turns)
            runner.input = self.c
            runner.generate.return_value = {"needed": True}
            allowed.return_value = False
            self.assertEqual(self.invoke("SEARCH", query="반품비"), "HANDOFF")
            self.reserve.assert_not_called()
            allowed.return_value = True
            self.assertEqual(self.invoke("SEARCH", query="반품비"), "ASK")
            self.reserve.assert_called_once_with(self.job, Decision("ASK", q))

    def test_sixth_through_tenth_questions_allowed(self):
        for prior in range(5, 10):
            self.load.return_value = replace(self.c, questions=prior)
            self.assertEqual(self.invoke("ASK", question="사용 여부는?"), "ASK")
            self.search.return_value = Clarification("a", "반품 사유는 무엇인가요?")
            self.assertEqual(self.invoke("SEARCH", query="반품비"), "ASK")
        self.handoff.assert_not_called()

    def test_question_limit_preserves_search(self):
        self.load.return_value = replace(self.c, questions=10)
        self.assertEqual(self.invoke("ASK", question="사용 여부는?"), "HANDOFF")
        self.handoff.assert_called_once_with(self.job, Decision("HANDOFF", "MAX_QUESTIONS"))
        self.assertEqual(self.invoke("SEARCH", query="환불"), "ANSWER")
        self.search.assert_called_once_with("a", "환불")
        self.assertEqual([c.args[1] for c in self.record.call_args_list],
                         [Decision("HANDOFF", "MAX_QUESTIONS"), Decision("SEARCH", "환불")])
        self.reserve.assert_called_once_with(self.job, Decision("ANSWER", "7일"))

    def test_human_requested(self):
        self.assertEqual(self.invoke("HANDOFF", reason="CUSTOMER_REQUEST"), "HANDOFF")
        self.reserve.assert_not_called()

    def test_invalid_tools_retry_once(self):
        for name, args in [("BAD", {}), ("ASK", {}), ("SEARCH", {"query": "x", "company": "b"}),
                           ("ANSWER", {"answer": "x"}), ("HANDOFF", {"reason": "invented"})]:
            with self.subTest(name=name):
                self.intent.reset_mock()
                self.handoff.reset_mock()
                self.assertEqual(self.invoke(name, **args), "HANDOFF")
                self.assertEqual(self.intent.call_count, 2)
                self.handoff.assert_called_once_with(self.job, Decision("HANDOFF", "INFERENCE_FAILED"))
        self.reserve.assert_not_called()
        self.search.assert_not_called()

    def test_insufficient_evidence(self):
        for changes in [dict(company="b"), dict(public=False), dict(active=False),
                        dict(verified=False), dict(answer=" ")]:
            self.search.return_value = replace(self.evidence, **changes)
            self.assertEqual(self.invoke("SEARCH", query="환불"), "HANDOFF")
        self.reserve.assert_not_called()

    def test_stale_load(self):
        self.load.return_value = replace(self.c, revision=2)
        self.assertEqual(self.invoke("ASK", question="x"), "STALE")
        self.intent.assert_not_called()

    def test_stale_during_retry(self):
        self.current.side_effect = [True, False]
        self.assertEqual(self.invoke("BAD"), "STALE")
        self.assertEqual(self.intent.call_count, 1)
        self.handoff.assert_not_called()

    def test_ownership_changed_at_commit(self):
        self.reserve.return_value = False
        self.assertEqual(self.invoke("SEARCH", query="환불"), "STALE")
        self.handoff.assert_not_called()

    def test_attachment_before_inference(self):
        self.load.return_value = replace(self.c, attachment_required=True)
        self.assertEqual(self.invoke("SEARCH", query="ignored"), "HANDOFF")
        self.handoff.assert_called_once_with(self.job, Decision("HANDOFF", "ATTACHMENT_REQUIRED"))
        self.intent.assert_not_called()
        self.search.assert_not_called()
        self.reserve.assert_not_called()

    def test_attachment_or_context_limit(self):
        for flag in ("attachment_required", "over_limit"):
            self.load.return_value = replace(self.c, **{flag: True})
            self.assertEqual(self.invoke("ASK", question="?"), "HANDOFF")
        self.intent.assert_not_called()


class AcceptanceBoundaryTests(TestCase):
    def test_day_rule_requires_single_intact_clause(self):
        from .runtime import apply_refund_window, refund_elapsed
        quote = {"text":"미사용 상품은 구매 후 23일 이내에 환불할 수 있습니다."}
        self.assertIn("기간입니다",apply_refund_window(23,[quote]))
        self.assertIn("지났습니다",apply_refund_window(24,[quote]))
        self.assertIsNone(apply_refund_window(24,[quote,quote]))
        self.assertIsNone(apply_refund_window(24,[{"text":quote["text"]+" 단, 주문 제작 제외"}]))
        for text in ("산 지 3일 됐는데 사용했어요", "어제 샀는데 배송비가 있나요?", "구매한 지 4일 됐고 어제 샀어요"):
            self.assertIsNone(refund_elapsed([("customer",text+" 미사용 환불")]))
        self.assertIsNone(refund_elapsed([("agent","어제 샀고 미사용 환불?"),("customer","기간 문의")]))

    def test_negated_refund_facts_are_not_exact(self):
        from .runtime import refund_elapsed
        for text in ("미사용 상품인데 산 지 10일 되지 않았어요. 환불되나요?",
                     "어제 샀는데 미사용이 아닙니다. 환불되나요?",
                     "미사용이고 산 지 7일 정도 됐어요. 환불되나요?"):
            self.assertIsNone(refund_elapsed([("customer",text)]))
        self.assertEqual(refund_elapsed([("customer","미사용이고 산 지 10일 됐어요. 환불되나요?")]),10)

    def test_budgets_include_queue_and_reject_late_result(self):
        from contextlib import nullcontext
        from unittest.mock import patch
        from .runtime import Runner
        from . import runtime
        for compare,elapsed,start,limit,ok in ((True,59.999,0,60,True),(True,60,0,60,False),
                                               (True,30,150,30,False),(False,301,0,300,False)):
            with self.subTest(elapsed=elapsed),patch.object(runtime,"time") as clock:
                clock.monotonic.return_value=start
                def model(payload,timeout):
                    self.assertEqual(timeout,limit)
                    clock.monotonic.return_value=start+elapsed
                    return "fixture",{}
                runner=Runner(lambda:nullcontext(Mock()),"test",compare=compare,model=model)
                runner.job=Mock()
                runner.deadline=180 if compare else float("inf")
                runner.current=Mock(return_value=True)
                runner.ordinal=0
                runner.run_id="fixture"
                if ok:
                    self.assertEqual(runner.call("fixture","test",[],{}),"fixture")
                else:
                    with self.assertRaises(TimeoutError):
                        runner.call("fixture","test",[],{})
                    self.assertEqual(runner.last_error,"TIMEOUT")

    def test_search_failure_never_sends_an_answer(self):
        c=Conversation("a","ticket",1,(("customer","정책 문의"),))
        j=Job("a","ticket",1,"lease")
        reserve,handoff=Mock(),Mock(return_value=True)
        ports=Ports(lambda _:c,lambda _:{"name":"SEARCH","arguments":{"query":"환불"}},
                    Mock(side_effect=OSError("offline")),reserve,handoff,lambda _:True,Mock())
        build_worker(ports).invoke({"job":j})
        reserve.assert_not_called()
        handoff.assert_called_once_with(j,Decision("HANDOFF","INSUFFICIENT_EVIDENCE"))


class TokenBudgetTests(TestCase):
    def test_exact_budget_includes_template_and_tools(self):
        import json
        from io import BytesIO
        from unittest.mock import patch
        from . import runtime

        for tools in ([], runtime.TOOLS):
            payload = dict(model=runtime.ENDPOINT.resolve_model(), max_tokens=512,
                           messages=[{"role":"user","content":"가상 문의"}],
                           chat_template_kwargs={"enable_thinking":False})
            if tools:
                payload.update(tools=tools, tool_choice="auto")
            for count in (3583, 3584, 3585):
                with self.subTest(count=count, tools=bool(tools)), patch.object(runtime.CLIENT, "open") as send:
                    send.return_value = BytesIO(json.dumps({"count":count, "max_model_len":4096}).encode())
                    if count > 3584:
                        with self.assertRaises(runtime.ContextLimit):
                            runtime.chat(payload, 60)
                    else:
                        runtime.check_context(payload, 60)
                    send.assert_called_once()
                    req = send.call_args.args[0]
                    self.assertEqual(req.full_url, "http://127.0.0.1:18317/tokenize")
                    self.assertEqual(json.loads(req.data), {k:v for k,v in payload.items()
                                                           if k not in ("max_tokens","tool_choice")})

    def test_bad_token_count_never_starts_generation(self):
        from io import BytesIO
        from unittest.mock import patch
        from . import runtime

        with patch.object(runtime.CLIENT, "open", return_value=BytesIO(b'{"count":-1,"max_model_len":4096}')) as send:
            with self.assertRaises(ValueError):
                runtime.chat({"max_tokens":512}, 60)
            send.assert_called_once()

    def test_tokenization_consumes_call_budget(self):
        from unittest.mock import patch
        from . import runtime

        with patch.object(runtime, "check_context"), patch.object(runtime.CLIENT, "open") as send, \
                patch.object(runtime.time, "monotonic", side_effect=[0,60]):
            with self.assertRaises(TimeoutError):
                runtime.chat({}, 60)
            send.assert_not_called()


class RestartTests(TestCase):
    def test_health_probes_renew_ownership_until_ready(self):
        from io import BytesIO
        from unittest.mock import patch
        from . import runtime

        runner = runtime.Runner(Mock(), "fixture")
        runner.job = Mock()
        runner.current = Mock(return_value=True)
        with patch.object(runtime.CLIENT, "open", side_effect=[OSError(), BytesIO()]) as probe, \
                patch.object(runtime.time, "sleep"):
            runner.wait_for_restart(runtime.time.monotonic() + 10)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(runner.current.call_count, 2)

    def test_recovery_stops_when_lease_is_lost(self):
        from unittest.mock import patch
        from . import runtime

        runner = runtime.Runner(Mock(), "fixture")
        runner.job = Mock()
        runner.current = Mock(return_value=False)
        with patch.object(runtime.CLIENT, "open") as probe:
            with self.assertRaises(runtime.LostJob):
                runner.wait_for_restart(runtime.time.monotonic() + 10)
            probe.assert_not_called()
