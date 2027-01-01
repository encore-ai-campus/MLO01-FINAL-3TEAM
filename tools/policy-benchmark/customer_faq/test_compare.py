from collections import Counter
import re
import unittest

import compare
from evaluate import CASES


class ReplayTests(unittest.TestCase):
    def test_independent_questions(self):
        rows = compare.read_rows(compare.INDEPENDENT)
        self.assertEqual(Counter(c["kind"] for c in rows),
                         {"안내": 79, "되묻기": 9, "조회": 6, "보류": 6})
        all_cases = compare.read_rows(CASES) + rows
        self.assertEqual(len({re.sub(r"\W", "", c["q"]) for c in all_cases}), 250)
        for case in rows:
            re.compile(case["ban"])
            self.assertEqual(bool(case["ids"]), case["kind"] != "보류")
            self.assertTrue(all(1 <= n <= 520 for n in case["ids"]))

    def test_dialogues(self):
        rows = compare.read_rows(compare.DIALOGUES)
        self.assertEqual(len({r["first"] for r in rows}), 6)
        for case in rows:
            self.assertTrue(case["expected"] and case["ids"] and case["req"])
            self.assertNotIn(case["followup"], case["first"])

    def test_followup_requires_a_real_ask_and_final_answer(self):
        case = dict(kind="조회", req="송장")
        ask = dict(outcome="ASK", text="어떤 주문인가요?")
        reply = dict(outcome="ANSWER", text="로그인 후 주문 상세에서 송장을 조회하세요.")
        run = compare.dialogue_result
        self.assertTrue(run(case, [ask, reply])["passed"])
        self.assertFalse(run(case, [reply])["passed"])
        self.assertFalse(run(case, [ask, ask])["passed"])
        self.assertFalse(run(case, [ask, dict(reply, text="송장 번호입니다.")])["passed"])
        with self.assertRaises(ValueError):
            run(case, [ask])
        with self.assertRaises(ValueError):
            run(case, [dict(outcome="HANDOFF", text="이관"), reply])

    def test_paired_scores_and_usage(self):
        cases = [dict(q="날씨", ids=[], kind="보류", ban="", req="")]
        response = dict(answer="답변 보류", unavailable=True, quotes=[],
                        calls=[["compose", 20, 10, 5], ["verify", 10, 1, 4]], model="m", ms=10)
        row = dict(embedding_ms=2, search=dict(q="날씨", hits=[], ms=3), response=response)
        old = dict(row, response=dict(response, unavailable=False))
        result = compare.compare(cases, [old], [row], "a", "b")
        self.assertEqual(result["passed"], {"gained": [1], "lost": []})
        self.assertEqual(result["after"]["total_tokens"], 41)
        self.assertEqual(result["after"]["ms"]["p95"], 15)
        for bad in (dict(row, embedding_ms=1), dict(row, response=dict(response, model="x")),
                    dict(row, response=dict(response, calls=[]))):
            with self.assertRaises(ValueError):
                compare.compare(cases, [old], [bad], "a", "b")

    def test_qps_uses_batch_wall_time(self):
        data = [dict(ms=1000, turn=turn, offset=i, rows=[
            dict(ms=900, index=j) for j in compare.REPEAT_INDICES[i:i+4]])
            for turn in (2, 5) for i in (0, 4)]
        self.assertEqual(compare.throughput(data, 4)["qps"], 4)
        with self.assertRaises(ValueError):
            compare.throughput(data[1:], 4)
        data[0]["rows"][0]["error"] = "timeout"
        with self.assertRaises(ValueError):
            compare.throughput(data, 4)
