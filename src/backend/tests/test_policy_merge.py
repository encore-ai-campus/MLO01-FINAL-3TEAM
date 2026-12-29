"""Compatibility of the customer worker and counselor paths after the RAG split."""
from datetime import date
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from apps.chat import repository
from apps.skills import aws_gpu, ollama
from apps.skills.policy import agent, planning


def section(key, text):
    return {"section_id": key, "title": "이용 안내", "heading_path": "운영 시간",
            "body_text": text, "source_positions": ["1행"], "version_no": 1}


class PolicyPathTests(SimpleTestCase):
    def test_worker_keeps_planning_selection_and_its_own_generator(self):
        query = "야간 상담 종료 시간은?"
        answer = "야간 상담은 22시에 종료됩니다."
        sources = [section("day", "주간 상담은 18시에 종료됩니다."), section("night", answer)]
        paths = []

        def generate(path, data, schema):
            paths.append(path)
            if path == planning.PLAN:
                return {"parts": [{"question": query}]}
            if path.name == "select_evidence.md":
                return {"evidence": [item["번호"] for item in data["자료"] if item["원문"] == answer]}
            self.assertEqual([(item["번호"], item["원문"]) for item in data["자료"]], [(1, answer)])
            if path.name == "compose.md":
                return {"claims": [{"text": answer, "lines": [1]}]}
            return {"lines": [1]}

        with (patch.object(agent, "run_skill", side_effect=AssertionError("web generator")),
              patch.object(planning, "run_skill", side_effect=AssertionError("web planner")),
              patch.object(agent, "search_text", side_effect=AssertionError("staff synonyms")),
              patch.object(agent, "missing_condition", side_effect=AssertionError("staff follow-up"))):
            self.assertEqual(planning.plan_question(query, generate=generate), {query: "policy"})
            result = agent.single_answer(query, sources, generate=generate)
        self.assertEqual([p.name for p in paths],
                         ["question_plan.md", "select_evidence.md", "compose.md", "verify_answer.md"])
        self.assertTrue(all(p.parent.name == "policy" for p in paths))
        self.assertEqual([row["section_id"] for row in result["quotes"]], ["night"])

    def test_worker_failures_propagate_and_clarification_uses_original_prompt(self):
        with self.assertRaises(OSError):
            planning.plan_question("운영 시간은?", generate=Mock(side_effect=OSError("offline")))
        generate = Mock(side_effect=[{"claims": []}, {"question": "어느 지점인가요?"}])
        result = agent.single_answer("영업시간은?", [section("a", "지점별 운영 시간이 다릅니다.")],
                                     generate=generate)
        self.assertEqual(result["quotes"], [])
        self.assertEqual(generate.call_args.args[0], agent.INSTRUCTIONS.with_name("clarify.md"))

    @override_settings(VOC_LLM_PROVIDER="aws_gpu")
    def test_counselor_both_calls_use_the_shared_limit(self):
        text = "야간 상담은 22시에 종료됩니다."
        with (patch.object(ollama, "policy_slot") as slot,
              patch.object(aws_gpu, "generate", side_effect=[{"claims": [{"text": text, "lines": [1]}]},
                                                           {"lines": [1]}]) as gpu,
              patch.object(ollama, "instructions", wraps=ollama.instructions) as instructions,
              ollama.skill_request()):
            result = agent.single_answer("야간 상담 시간은?", [section("night", text)])
        self.assertTrue(result["quotes"])
        self.assertEqual(gpu.call_count, 2)
        self.assertEqual(slot.call_count, 2)
        self.assertEqual([call.args[0] for call in instructions.call_args_list],
                         [agent.INSTRUCTIONS.parent / "counselor" / "compose.md", agent.VERIFY])

    def test_customer_cannot_reuse_prefetch_even_in_worker_audit(self):
        row = {"section_id": "one", "hit_span": (0, 3, 1, 1)}
        with (patch.object(repository, "matched_chunks", return_value=[row]) as match,
              patch.object(repository, "lexical_chunks", return_value=["public"]) as lexical,
              patch.object(repository, "active_sections", return_value=[]) as sections):
            repository.answer_candidates(Mock(), "company", "환불", date.today(), ["dense"], "model", "rev", 6,
                                         customer_versions=["shared"], tables=repository.WorkerTables,
                                         staff_lexical_hits=["private"], audit={})
        lexical.assert_called_once()
        self.assertEqual(match.call_args.args[2], ["public"])
        self.assertEqual(sections.call_count, 2)
        for call in (*match.call_args_list, *sections.call_args_list, lexical.call_args):
            self.assertIs(call.kwargs["tables"], repository.WorkerTables)
            self.assertEqual(call.kwargs["customer_versions"], ["shared"])
