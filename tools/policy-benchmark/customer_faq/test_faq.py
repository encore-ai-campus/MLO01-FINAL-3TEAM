import io
import json
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docx import Document

import build
from evaluate import grade, check_action, matches


def sample():
    doc = Document()
    doc.add_heading("주문", 1)
    for i in (1, 2):
        doc.add_heading(f"Q{i:02}  질문 {i}", 2)
        doc.add_paragraph(f"답변 {i}")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


@patch.object(build, "COUNT", 2)
class RevisionTests(unittest.TestCase):
    change = {"number": 2, "title": "배송비는 얼마인가요?", "paragraphs": ["기본료는 3,000원입니다."]}

    def test_positions_and_template(self):
        data = sample()
        result = build.revise(data, [self.change])
        before, after = [Document(io.BytesIO(data)) for data in (data, result)]
        self.assertEqual(before.paragraphs[1]._p.xml, after.paragraphs[1]._p.xml)
        self.assertEqual(after.paragraphs[3].style.name, "Heading 2")
        self.assertEqual(after.paragraphs[4].text, self.change["paragraphs"][0])

    def test_refuse_unsafe_changes(self):
        source = sample()
        for changes in ([self.change] * 2, [dict(self.change, number=3)], [dict(self.change, paragraphs=[])],
                        [dict(self.change, paragraphs=["답변 1"])], [dict(self.change, title="질문 1")]):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                build.revise(source, changes)

    def test_never_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "FAQ.docx"
            data = sample()
            path.write_bytes(data)
            manifest = dict(changes=[self.change], source_sha256="unknown")
            with self.assertRaises(ValueError):
                build.build(path, path, manifest)
            manifest["source_sha256"] = build.digest(data)
            with self.assertRaises(FileExistsError):
                build.build(path, path, manifest)
            self.assertEqual(path.read_bytes(), data)


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.case = dict(q="기본료", ids=[1], req="3000원", ban="무조건", kind="안내")
        quote = dict(section_id="a", title="FAQ", heading_path="운임 › Q01  기본료", version_no=1)
        hit = dict(quote, version_id="v1", body_text="3,000원입니다.")
        self.search = dict(q="기본료", hits=[hit])
        self.result = dict(answer="3,000원입니다.", quotes=[dict(quote, text="3,000원입니다.")])

    def test_correct_rank_cannot_replace_answer(self):
        self.assertTrue(grade(self.case, self.search, self.result, "v1")["grounded"])
        for text in ("무조건 3,000원", "13,000원", ""):
            score = grade(self.case, self.search, dict(self.result, answer=text), "v1")
            self.assertEqual(score["rank"], 1)
            self.assertFalse(score["passed"])

    def test_scope_and_citations(self):
        with self.assertRaises(ValueError):
            grade(self.case, self.search, self.result, "v2")
        self.result["quotes"][0]["text"] = "30,000원입니다."
        score = grade(self.case, self.search, self.result, "v1")
        self.assertFalse(score["exact"])
        self.assertFalse(score["grounded"])

    def test_actions(self):
        self.assertTrue(check_action("조회", "본인 인증 후 주문 상세에서 조회하세요.", False, False))
        self.assertFalse(check_action("조회", "배송 정보는 확인하셨나요?", False, False))
        self.assertFalse(check_action("되묻기", "기한은 7일입니다.", False, True))
        self.assertTrue(check_action("보류", "근거가 없습니다.", True, False))
        self.assertFalse(check_action("보류", "확인 불가", True, True))
        self.assertTrue(matches("실제 수령일을 알려 주세요.", "수령|받은날"))


class PolicyExamples(unittest.TestCase):
    """Recompute the quoted values from the order, independently of retrieval."""

    @classmethod
    def setUpClass(cls):
        rows = json.loads((build.HERE / "revision.json").read_text(encoding="utf-8"))["changes"]
        cls.items = {row["number"]: row for row in rows}
        if len(cls.items) != len(rows):
            raise AssertionError("중복된 변경 문항")

    def examples(self, start, end):
        for key in range(start, end + 1):
            row = self.items[key]
            yield key, row["title"], row["paragraphs"][0]

    @staticmethod
    def amounts(text):
        return [int(v.replace(",", "")) for v in re.findall(r"(\d[\d,]*)원", text)]

    @staticmethod
    def regional(text):
        return 5000 if "도서산간" in text else 3000 if "제주" in text else 0

    def test_exchange_fee(self):
        for key, title, answer in self.examples(177, 188):
            price, = self.amounts(title)
            fee = (3000 + self.regional(title)) * 2
            delta = 49900 - price
            self.assertIn("M8", answer)
            self.assertEqual(self.amounts(answer), [price, delta, fee, delta + fee, 49900], key)

    def test_parts_without_postage(self):
        for key, title, answer in self.examples(189, 208):
            pins, feet = [int(n) for n in re.findall(r"(\d+)개", title)]
            self.assertEqual(self.amounts(answer)[0], pins * 700 + feet * 900, key)

    def test_shipping_after_coupon(self):
        for key, title, answer in self.examples(249, 260):
            price, coupon, points = self.amounts(title)
            fee = self.regional(title) + (3000 if price - coupon < 50000 else 0)
            self.assertEqual(self.amounts(answer)[:5], [price, coupon, points, fee, price - coupon], key)

    def test_partial_return_control(self):
        manifest = json.loads((build.HERE / "revision.json").read_text(encoding="utf-8"))
        control = build.keep_partial_returns(manifest)
        self.assertEqual(len(control["changes"]), len(manifest["changes"]) - 10)
        self.assertEqual(control["source_sha256"], manifest["source_sha256"])
        self.assertEqual(control["changes"], [
            item for n, item in self.items.items() if n < 321 or n > 330
        ])
        with self.assertRaises(ValueError):
            build.keep_partial_returns(control)

    def test_partial_return(self):
        for key, title, answer in self.examples(321, 330):
            remaining = self.amounts(title)[0]
            lost_free = remaining < 50000 and "면제받은 경우" in answer
            charge = 3000 + self.regional(title) + (3000 if lost_free else 0)
            self.assertEqual(self.amounts(answer), [remaining, charge], key)

    def test_part_totals(self):
        for key, title, answer in self.examples(401, 410):
            units = {name: int(n) for name, n in re.findall(
                r"(기본형|M8|연결핀|받침발) (\d+)(?:세트|봉지)", title)}
            basic, large = units.get("기본형", 0), units.get("M8", 0)
            pins = 4 * basic + 8 * large + 5 * units.get("연결핀", 0)
            feet = 4 * (basic + large) + 5 * units.get("받침발", 0)
            self.assertRegex(answer, rf"연결핀은 총 {pins}개", key)
            self.assertRegex(answer, rf"받침발은 (?:총 |M8 기본 구성인 ){feet}개", key)


class BatchChecks(unittest.TestCase):
    def test_fixed_sets(self):
        from collections import Counter
        from evaluate import CASES

        cases = [json.loads(line) for line in CASES.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(Counter(c["group"] for c in cases), {"기존": 60, "확장": 60, "독립": 30})
        self.assertEqual(len({c["q"] for c in cases}), 150)
        for case in cases:
            re.compile(case["ban"])
            self.assertTrue(all(1 <= i <= 520 for i in case["ids"]))
            self.assertEqual(bool(case["ids"]), case["kind"] != "보류")

    def test_partial_run_is_not_scored(self):
        from evaluate import evaluate_batch
        with self.assertRaises(ValueError):
            evaluate_batch([{"q": "결제"}], [], "v1")

    def test_partial_clarification(self):
        case = dict(q="배송비", ids=[1], kind="되묻기", req="지역", check="금액|상품가", ban="")
        search = dict(q="배송비", hits=[])
        result = dict(answer="배송 지역이 어디인가요?", quotes=[])
        self.assertFalse(grade(case, search, result, "v1")["passed"])
        result["answer"] = "배송 지역과 할인 후 금액을 알려 주세요."
        self.assertTrue(grade(case, search, result, "v1")["passed"])
