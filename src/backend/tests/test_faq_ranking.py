from datetime import date
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from apps.chat import repository
from apps.skills.policy.retrieval import hybrid_candidates


def row(number, text, version="public", title="공통 FAQ"):
    return dict(section_id=number, title=title, heading_path=f"상품 › Q{number}  {text}",
                shared_version=version, hit_span=(0, 3, 1, 1))


def ids(rows):
    return [r["section_id"] for r in rows]


class CommonFaqTests(SimpleTestCase):
    question = "기본형 세 세트랑 A2 한 세트의 부속품이 몇 개인가요?"
    target = "기본형 3세트와 A2 1세트의 부속품은 몇 개인가요?"

    def setUp(self):
        self.items = [row(i, f"기본형 1세트와 A2 {i}세트의 부속품은 몇 개인가요?") for i in range(1, 7)]
        self.items.append(row(7, self.target))

    def rank(self, text, rows):
        return ids(hybrid_candidates(rows, rows, question=text))

    def test_swapped_quantities_and_ordered_retriever_protection(self):
        dense = self.items
        words = dense[2:4] + dense[:2] + dense[4:]
        ranked = hybrid_candidates(dense, words, question=self.question)
        self.assertEqual(ids(ranked), [7, 1, 3, 2, 4, 5])
        self.assertEqual(len(set(ids(ranked))), 6)
        for question in ("A2 1세트와 기본형 3세트의 부속품 수량은?", "기본형 3세트에 A2 1세트 부속품이 몇 개죠?"):
            self.assertEqual(self.rank(question, dense)[0], 7)

    def test_only_the_same_shared_faq_revision_and_unique_conditions(self):
        for rows in (
            [{**item, "shared_version": None} for item in self.items],
            [{**item, "title": "업무 규정"} for item in self.items],
            [dict(self.items[0], shared_version=None), *self.items[1:]],
            self.items[:6] + [row(7, self.target, "other")],
            self.items + [row(8, self.target)],
            [*self.items[:4], row(5, "내부 조항", None), row(6, "다른 문서", "other"), self.items[6]],
        ):
            with self.subTest(rows=ids(rows)):
                ranked = self.rank(self.question, rows)
                if rows[4]["shared_version"] is None:
                    self.assertTrue({5, 6} <= set(ranked))
                else:
                    self.assertEqual(ranked, list(range(1, 7)))

    def test_amount_count_and_exception_questions_are_distinct(self):
        rows = self.items + [row(8, "기본형 3세트와 A2 1세트는 얼마인가요?")]
        self.assertEqual(self.rank("기본형 세 세트랑 A2 한 세트의 가격은?", rows)[0], 8)
        for q in ("기본형 3세트와 A2 1세트의 가격과 부속품 개수는?",
                  "기본형 3세트를 빼고 A2 1세트면 몇 개죠?", "기본형 3세트와 A2 1세트를 취소하면 얼마죠?",
                  "기본형 3세트와 A2 1세트에 할인 500원을 넣으면 얼마죠?",
                  "기본형 3세트와 A2 1세트의 배송지 변경 비용은?"):
            self.assertEqual(self.rank(q, rows)[0], 1, q)

    def test_require_all_shipping_conditions(self):
        rows = [row(1, "육지 30,000원 주문에서 쿠폰 500원을 쓰면 배송비가 얼마죠?"),
                row(2, "제주 30,000원 주문에서 쿠폰 500원을 쓰면 배송비가 얼마죠?"),
                row(3, "제주 30,000원 주문에서 적립금 500원을 쓰면 배송비가 얼마죠?"),
                row(4, "제주 이외 도서산간 30,000원에서 쿠폰 500원을 쓰면 배송비가 얼마죠?")]
        self.assertEqual(self.rank("제주에서 30000원 주문하고 쿠폰 500원 쓰면 배송료는?", rows)[0], 2)
        self.assertEqual(self.rank("제주에서 30000원 주문하고 포인트 500원 쓰면 배송료는?", rows)[0], 3)
        self.assertEqual(self.rank("도서산간 30000원 주문에 쿠폰 500원 쓰면 운임은?", rows)[0], 4)
        for q in ("30000원 주문하고 포인트 500원 쓰면 배송료는?", "제주 30000원일 때 운임이 궁금해요.",
                  "제주와 육지 30000원 주문에 쿠폰 500원 쓰면 운임은?",
                  "육지와 도서산간 30000원 주문에 쿠폰 500원 쓰면 운임은?",
                  "제주와 도서산간 30000원 주문에 쿠폰 500원 쓰면 운임은?"):
            self.assertEqual(self.rank(q, rows)[0], 1)

    def test_delivery_intent_and_specific_examples(self):
        rows = [row(1, "월요일 5시 집하 확인"), row(2, "송장만 나오고 집하가 안 됐어요."),
                row(3, "택배가 같은 터미널에 멈춰 있어요.")]
        self.assertEqual(self.rank("송장만 나오고 기사님이 아직 안 가져가셨어요.", rows)[0], 2)
        self.assertEqual(self.rank("집하 후 터미널에 그대로 있는데 조사해 주세요.", rows)[0], 3)
        for q in ("송장이 나온 뒤 주소를 바꿀 수 있나요?", "송장 번호로 배송비 조회가 되나요?",
                  "화요일 10시에 송장이 나오고 집하가 안 됩니다.", "집하 후 주소 정정이 될까요?"):
            self.assertEqual(self.rank(q, rows)[0], 1, q)
        question = "택배기사가 아직 안 가져갔습니다."
        self.assertEqual(ids(hybrid_candidates(rows, rows[:1], question=question))[0], 1)
        self.assertEqual(ids(hybrid_candidates(rows, rows, question=question))[0], 2)

    def test_worker_and_web_recheck_authorized_sections_without_exposing_scope_hints(self):
        for tables in (repository.WorkerTables, repository.WebTables):
            rows = [dict(r) for r in self.items]
            audit = {}
            with (patch.object(repository, "matched_chunks", return_value=rows),
                  patch.object(repository, "lexical_chunks", return_value=["approved"]),
                  patch.object(repository, "active_sections", return_value=[]) as validate):
                items, _, method = repository.answer_candidates(
                    Mock(), "tenant", self.question, date.today(), ["dense"], "model", "revision", 12,
                    audit=audit, customer_versions=["public"], tables=tables)
            self.assertEqual(method, "hybrid")
            self.assertEqual(ids(items)[0], 7)
            self.assertEqual(validate.call_args_list[0].args[2], ids(items))
            self.assertEqual(validate.call_args_list[0].kwargs["customer_versions"], ["public"])
            self.assertTrue(all("shared_version" not in r for r in items + audit["search"]))
