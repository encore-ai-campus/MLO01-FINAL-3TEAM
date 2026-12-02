import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase
from unittest.mock import patch

from django.test import override_settings
from tokenizers import Tokenizer, models, pre_tokenizers, processors

from apps.semantic import chunking, client
from apps.skills.ollama import instructions
from apps.skills.policy.retrieval import bm25_chunks, hybrid_candidates
from apps.skills.policy.scripts.grounded_answer import INSTRUCTIONS, cited_answer
from apps.tickets import services as ticket_services


def vector(axis):
    return [float(i == axis) for i in range(1024)]


@contextmanager
def fixture_tokenizer():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "tokenizer.json"
        model = Tokenizer(models.WordLevel({"[UNK]": 0, "[EOS]": 1}, unk_token="[UNK]"))
        model.pre_tokenizer = pre_tokenizers.Split(pattern="", behavior="isolated")
        model.post_processor = processors.TemplateProcessing(single="$A [EOS]", special_tokens=[("[EOS]", 1)])
        model.enable_truncation(512)
        model.save(str(path))
        with override_settings(EMBEDDING_TOKENIZER_FILE=str(path), EMBEDDING_QUERY_TOKENIZER_FILE=""):
            yield chunking.load_tokenizer(str(path))


@contextmanager
def fixture_encoder(document_gate=None):
    """HTTP fixtures for the proposed envelope and the existing ticket-only endpoint."""
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append({**body, "path": self.path})
            if self.path == "/query":
                result = vector(0)
            else:
                if document_gate and self.path == "/documents" and body.get("document_type") == "policy":
                    started, resume = document_gate
                    started.set()
                    resume.wait(15)
                rows = []
                for item in reversed(body["items"]):
                    axis = 0 if any(word in item["text"] for word in ("두 번", "중복", "이중")) else 1
                    rows.append({"id": item["id"], "vector": vector(axis)})
                result = {"model": body["model"], "revision": body["revision"], "items": rows}
            raw = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    with fixture_tokenizer(), ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        root = f"http://127.0.0.1:{server.server_port}"
        try:
            with override_settings(EMBEDDING_DOCUMENT_URL=root + "/documents", EMBEDDING_POLICY_QUERY_URL=root + "/policy",
                                   EMBEDDING_TICKET_QUERY_URL=root + "/tickets", EMBEDDING_TICKET_QUERY_FORMAT="common",
                                   EMBEDDING_DOCUMENT_BATCH=1, EMBEDDING_REVISION="fixture", EMBEDDING_API_TOKEN=""):
                yield calls
        finally:
            server.shutdown()
            thread.join()


class SemanticContractTests(TestCase):
    def test_dense_contract_reorders_ids_and_rejects_bad_outputs(self):
        with fixture_encoder():
            self.assertEqual(client.encode("document", ["중복", "일반"], kind="ticket"), [vector(0), vector(1)])
            for revision, id_, values in (("old", "0", vector(0)), ("fixture", "x", vector(0)),
                                          ("fixture", "0", [vector(0)]), ("fixture", "0", [0.0]*128),
                                          ("fixture", "0", [0.0]*1024), ("fixture", "0", [float("nan")]*1024)):
                result = {"model": client.MODEL, "revision": revision, "items": [{"id": id_, "vector": values}]}
                with patch.object(client, "request", return_value=result), self.assertRaises(client.Unavailable):
                    client.encode("query", ["질문"], kind="ticket")

    def test_query_routes_and_legacy_wire_format(self):
        from django.conf import settings
        with fixture_encoder() as calls:
            root = settings.EMBEDDING_DOCUMENT_URL.rsplit("/", 1)[0]
            with override_settings(EMBEDDING_TICKET_QUERY_FORMAT="legacy", EMBEDDING_TICKET_QUERY_URL=root+"/query"):
                self.assertEqual(client.encode("query", ["배송"], kind="ticket"), [vector(0)])
                self.assertEqual(calls[-1], {"model": "fixture", "text": "배송", "path": "/query"})
                client.encode("query", ["조항"], kind="policy")
                self.assertEqual((calls[-1]["path"], calls[-1]["mode"]), ("/policy", "query"))
                self.assertNotIn("document_type", calls[-1])
                for source in ("ticket", "policy"):
                    with self.subTest(source=source):
                        client.encode("document", ["배송"], kind=source)
                        self.assertEqual(calls[-1], {"model": client.MODEL, "revision": "fixture", "mode": "document",
                                                     "document_type": source, "items": [{"id": "0", "text": "배송"}],
                                                     "path": "/documents"})
                with override_settings(EMBEDDING_POLICY_QUERY_URL=""):
                    self.assertFalse(client.enabled("policy"))
                    self.assertEqual(client.search("조항", "a", "policy"), [])

    def test_policy_ingestion_does_not_block_ticket_ingestion_or_queries(self):
        started, release = Event(), Event()
        with fixture_encoder((started, release)) as calls, ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(client.encode, "document", ["규정"]*4, kind="policy")
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(client.encode("document", ["티켓"], kind="ticket"), [vector(1)])
                self.assertEqual(client.encode("query", ["질문"], kind="policy"), [vector(1)])
                self.assertFalse(pending.done())
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=3), [vector(1)]*4)
            self.assertEqual([(call["path"], call.get("document_type")) for call in calls],
                             [("/documents", "policy"), ("/documents", "ticket"), ("/policy", None)])

    def test_long_table_row_preserves_exact_offsets_and_exception_within_token_budget(self):
        body = "처리 기준\n" + "조항🙂" * 1000 + "\n단, 사용한 이용권은 제외한다."
        with fixture_tokenizer() as tokenizer:
            parts = list(chunking.chunks("아주 긴 제목" * 80, body))
            self.assertGreater(len(parts), 3)
            self.assertEqual("".join(body[start:end] for (_, _, start, end), _ in parts), body)
            self.assertIn("사용한 이용권은 제외", parts[-1][1])
            for (line, end_line, start, end), text in parts:
                self.assertEqual(line, 1 + body[:start].count("\n"))
                self.assertEqual(end_line, 1 + body[:end-1].count("\n"))
                self.assertLessEqual(len(tokenizer.encode(text).ids), chunking.DOCUMENT_TOKENS)
            long_query = "첫문장" + "내용" * 900 + "마지막 고객 요청"
            query = chunking.query_text(long_query, "ticket")
            self.assertTrue(query.startswith("첫문장") and query.endswith("마지막 고객 요청"))
            self.assertLessEqual(len(tokenizer.encode(query).ids), 448)
            with self.assertRaises(client.Unavailable):
                chunking.query_text(long_query, "policy")

    def test_generated_claims_must_cite_a_retrieved_line(self):
        section = {"section_id": "s", "title": "규정", "version_no": 1, "heading_path": "제1조",
                   "body_text": "본인 확인", "source_positions": ["표 2 · 1행"]}
        with patch("apps.skills.policy.scripts.grounded_answer.run_skill", return_value={
                "claims": [{"text": "주장", "lines": [99]}]}), self.assertRaises(ValueError):
            cited_answer("질문", [section])

    def test_ticket_middle_is_searched_once_with_the_query_tokenizer(self):
        with fixture_tokenizer() as tokenizer:
            self.assertEqual(list(chunking.query_parts("짧은 문의", "ticket")), ["짧은 문의"])
            for length in (300, 20000):
                raw = "앞\n…\n" + "가" * length + "중간의 주문번호" + "나" * length + "마지막"
                opening, middle = chunking.query_parts(raw, "ticket")
                self.assertTrue(opening.startswith("앞\n…\n") and opening.endswith("마지막"))
                self.assertNotIn("중간의 주문번호", opening)
                self.assertIn("중간의 주문번호", middle)
                self.assertIn(middle, raw)
                for part in (opening, middle):
                    self.assertLessEqual(len(tokenizer.encode(part).ids), 448)

    def test_ticket_candidates_keep_highest_cosine_and_survive_partial_failure(self):
        source = {"body": "원문의 앞과 끝 그리고 중간", "embedding_revision": 1}
        first = [{"ticket_id": "a", "score": 0.5}, {"ticket_id": "b", "score": 0.3}]
        second = [{"ticket_id": "b", "score": 0.8}, {"ticket_id": "c", "score": 0.6}]
        with patch.object(ticket_services, "open_desk") as open_desk, \
                patch.object(ticket_services, "query_parts", return_value=["앞뒤", "중간"]), \
                patch.object(client, "encode", return_value=[vector(0)]), \
                patch.object(client, "search_index") as search:
            desk = open_desk.return_value.__enter__.return_value
            desk.actor = {"company_id": "company"}
            desk.chunk_source.return_value = source
            desk.chunk_matches.side_effect = [first, second]
            search.side_effect = [["h1"], ["h2"]]
            results = ticket_services._chunk_matches("session", "current")
            self.assertEqual(results, [second[0], second[1], first[0]])
            self.assertTrue(all(call.kwargs["exclude"] == "current" for call in search.call_args_list))

            desk.chunk_matches.side_effect = [first]
            search.side_effect = [["h1"], client.Unavailable("timeout")]
            self.assertEqual(ticket_services._chunk_matches("session", "current"), first)
            search.side_effect = [["h1"], ["h2"]]
            desk.chunk_source.side_effect = [source, {**source, "embedding_revision": 2}]
            self.assertEqual(ticket_services._chunk_matches("session", "current"), [])

    def test_bm25_groups_chunks_and_ranks_all_six_by_fusion(self):
        chunks = [("b1", "parts", "선반 연결핀 17개"), ("b2", "parts", "선반 연결핀 17개"),
                  ("c1", "extension", "확장 선반 연결핀"), ("a1", "other", "배송 지연")]
        self.assertEqual(bm25_chunks("연결핀 17", chunks, 2), ["b1", "c1"])
        self.assertEqual(bm25_chunks("없는말", chunks, 2), [])
        rows = {key: {"section_id": key} for key in "abcdefghijklxyz"}
        dense = [rows[key] for key in "abcdefghijkl"]
        lexical = [rows[key] for key in "defghijklxyz"]
        results = hybrid_candidates(dense, lexical)
        self.assertEqual([r["section_id"] for r in results], list("defghi"))

    def test_refund_application_and_ambiguous_period_do_not_use_posting_or_investigation_days(self):
        source = {"section_id": "card", "title": "환불 운영규정", "version_no": 2, "heading_path": "제4조",
                  "source_positions": ["문단 1", "문단 2", "문단 3"],
                  "body_text": "환불 신청 후 2영업일 이내에 카드 명세에 반영됩니다.\n"
                               "취소가 보이지 않으면 4영업일째에 미반영 조사를 요청한다.\n신청일은 따로 기록한다."}
        with patch("apps.skills.policy.scripts.grounded_answer.run_skill") as generate:
            missing = cited_answer("고객이 환불 신청은 몇일내 가능하냐고 물어보는데 어떻게해?", [source])
            self.assertIn("환불 신청 기한을 확인하지 못했습니다", missing["answer"])
            self.assertEqual(missing["quotes"], [])
            clarify = cited_answer("환불 기간이 어떻게 되나요?", [source])
            self.assertEqual(clarify["answer"].count("?"), 1)
            self.assertEqual(clarify["quotes"], [])
            generate.assert_not_called()

    def test_informal_refund_deadline_labels_the_card_example_when_only_posting_is_supported(self):
        source = {"section_id": "card", "title": "카드 결제 규정", "version_no": 2, "heading_path": "제4조",
                  "source_positions": ["문단 1"], "body_text": "카드 명세에는 통상 2~4영업일 안에 반영됩니다."}
        with patch("apps.skills.policy.scripts.grounded_answer.run_skill",
                   return_value={"claims": [{"text": "구매일로부터 2~4영업일 안에 카드 명세에 반영됩니다.", "lines": [1]}]}) as generate:
            result = cited_answer("고객이 환불 몇일내 가능하냐고 물어보는데 어떻게해?", [source])
            self.assertIn("통상 2~4영업일", result["answer"])
            self.assertNotIn("구매일", result["answer"])
            self.assertIn("환불 신청 기한은 검색한 규정에서 확인되지 않습니다.", result["answer"])
            self.assertEqual([q["section_id"] for q in result["quotes"]], ["card"])
            self.assertEqual(cited_answer("계좌 환불 몇일내 가능한가요?", [source])["quotes"], [])
            generate.assert_called_once()

    def test_refund_timing_preserves_conditions_clock_and_units_from_the_current_text(self):
        source = {"section_id": "s", "title": "결제 규정", "heading_path": "환불", "version_no": 3,
                  "source_positions": ["4쪽 · 8행", "4쪽 · 9행"]}
        examples = [
            ("환불 신청은 언제까지 가능한가요?", "미개봉 상품은 수령 후 14일 이내에\n환불을 신청할 수 있습니다.",
             "수령 후 14일 이내에 환불을 신청할 수 있습니다.", ["미개봉", "14일"], "4쪽 · 8행 ~ 4쪽 · 9행"),
            ("카드 취소 후 명세에는 언제 반영돼요?", "대행사의 취소 완료 다음 영업일을 1일째로 센다.\n"
             "카드 명세의 일반적인 반영 범위는 2~4영업일이다.", "카드 명세에 보통 2~4일 안에 반영됩니다.",
             ["취소 완료 다음 영업일", "2~4영업일"], "4쪽 · 8행"),
            ("카드 취소 후 언제 미반영 조사를 요청하나요?", "대행사의 취소 완료 다음 영업일을 1일째로 센다.\n"
             "4영업일이 지나면 결제 담당에게 미반영 조사를 요청한다.", "취소 접수 후 4영업일에 미반영 조사를 요청합니다.",
             ["취소 완료 다음 영업일", "4영업일"], "4쪽 · 8행"),
            ("환불 신청 기한은 언제인가요?", "수령 후 7일 이내에 환불을 신청할 수 있습니다.\n"
             "대행사의 취소 완료 다음 영업일을 1일째로 센다.", "수령 후 7일 이내에 환불을 신청할 수 있습니다.",
             ["수령 후 7일"], "4쪽 · 8행"),
        ]
        for question, body, rewrite, expected, location in examples:
            def generate(_, data, schema):
                return {"claims": [{"text": rewrite, "lines": [r["번호"] for r in data["자료"]]}]}
            with self.subTest(question=question), patch("apps.skills.policy.scripts.grounded_answer.run_skill", generate):
                result = cited_answer(question, [{**source, "body_text": body}])
                for fragment in expected:
                    self.assertIn(fragment, result["answer"])
                self.assertNotIn("취소 접수 후", result["answer"])
                if "수령 후 7일" in expected:
                    self.assertNotIn("취소 완료", result["answer"])
                self.assertNotRegex(result["answer"], r"\[\d+\]")
                self.assertIn(location, [q["location"] for q in result["quotes"]])

    def test_semantic_evidence_uses_matching_long_line_and_skips_cover_metadata(self):
        header = {"section_id": "cover", "title": "안내문", "heading_path": "안내문", "version_no": 1,
                  "body_text": "안내문\nCS-01 제2판 2026년 12월 2일 시행", "source_positions": ["문단 1", "문단 2"]}
        needle = "색상 변경은 고객지원 창구에 요청한다."
        prefix = "포장 번호 " * 1200
        section = {**header, "section_id": "rule", "heading_path": "제8조", "body_text": prefix + needle,
                   "source_positions": ["문단 7"], "hit_spans": [(len(prefix), len(prefix + needle), 1, 1)]}
        def generate(_, data, schema):
            self.assertEqual([r["원문"] for r in data["자료"]], [needle])
            return {"claims": [{"text": "고객지원 창구에 요청해 주세요. [1]", "lines": [1]}]}
        with patch("apps.skills.policy.scripts.grounded_answer.run_skill", generate):
            result = cited_answer("다른 색으로 바꾸려면?", [header, section])
        self.assertEqual(result["answer"], "고객지원 창구에 요청해 주세요.")
        self.assertEqual(result["quotes"][0]["location"], "문단 7")

    def test_card_answer_uses_the_period_and_processing_origin_of_the_cited_edition(self):
        source = {"section_id": "card", "title": "환불 규정", "heading_path": "카드 명세", "version_no": 3,
                  "source_positions": ["문단 1"], "body_text": "결제대행사의 취소 완료 다음 영업일을 1일째로 센다. "
                  "카드 명세의 일반적인 반영 범위는 4~8영업일이다."}
        claim = "카드 명세는 결제대행사의 취소 완료 다음 영업일부터 4~8영업일 내에 반영됩니다."
        with patch("apps.skills.policy.scripts.grounded_answer.run_skill",
                   return_value={"claims": [{"text": claim, "lines": [1]}]}):
            result = cited_answer("카드 환불이 명세에 반영되기까지 며칠인가요?", [source])
        self.assertEqual(result["answer"], "우리 회사의 카드 환불은 결제대행사의 취소 완료 다음 영업일부터 계산해, "
                         "보통 4~8영업일 안에 카드 명세에 반영됩니다.")

    def test_card_questions_exclude_bank_deposits_and_delivery_investigations(self):
        card = {"section_id": "card", "title": "환불 규정", "heading_path": "카드 명세", "version_no": 1,
                "body_text": "카드 환불은 보통 2~4영업일 안에 명세에 반영됩니다.", "source_positions": ["문단 1"]}
        bank = {**card, "section_id": "bank", "heading_path": "계좌 환급",
                "body_text": "계좌 환불은 9영업일 이내에 통장에 입금됩니다."}
        delivery = {**card, "section_id": "delivery", "title": "배송 운영규정", "heading_path": "조사와 회신",
                    "body_text": "배송 조사를 요청한 날의 다음 영업일까지 회신한다.\n환불을 원하면 결제팀에 연결한다.",
                    "source_positions": ["문단 3", "문단 4"]}
        def generate(_, data, schema):
            self.assertEqual([r["원문"] for r in data["자료"]], [card["body_text"]])
            return {"claims": [{"text": card["body_text"], "lines": [1]}]}
        with patch("apps.skills.policy.scripts.grounded_answer.run_skill", generate):
            result = cited_answer("카드 환불은 며칠 뒤에 반영돼요?", [bank, card])
            self.assertEqual(result["quotes"][0]["section_id"], "card")
            self.assertEqual(cited_answer("카드 환불 지연 조사는 언제 요청하나요?", [delivery])["quotes"], [])

    def test_claims_without_the_requested_price_or_with_invented_numbers_are_withheld(self):
        self.assertIn("claims", instructions(INSTRUCTIONS))
        section = {"section_id": "s", "title": "규정", "version_no": 1, "heading_path": "제2조",
                   "body_text": "결제 후 7일 이내 환불한다.", "source_positions": ["2쪽 3행"]}
        for question, sentence in (("배송비는 얼마인가요?", "7일 안에 환불합니다."),
                                   ("기한은 며칠인가요?", "결제 후 30일입니다.")):
            with self.subTest(question=question), patch("apps.skills.policy.scripts.grounded_answer.run_skill",
                    return_value={"claims": [{"text": sentence, "lines": [1]}]}):
                self.assertEqual(cited_answer(question, [section])["quotes"], [])

    def test_fee_claim_and_its_own_citation_must_both_supply_a_price(self):
        question = "배송비는 얼마인가요?"
        section = {"section_id": "s", "title": "배송 규정", "version_no": 1, "heading_path": "제2조",
                   "source_positions": ["1행"]}
        for source, claim, valid in (
                ("상품이 같다는 이유로 주문을 합치지 않는다.", "배송료는 이 유로입니다.", False),
                ("일반 배송은 2유로다.", "배송 규정을 적용한다.", False),
                ("일반 배송은 2유로다.", "배송료는 2유로입니다.", True),
                ("일반 배송은 이 유로다.", "배송료는 이 유로입니다.", True),
                ("반품 운임은 삼천원이다.", "반품 운임은 삼천원입니다.", True)):
            with self.subTest(source=source, claim=claim), patch(
                    "apps.skills.policy.scripts.grounded_answer.run_skill",
                    return_value={"claims": [{"text": claim, "lines": [1]}]}):
                result = cited_answer(question, [{**section, "body_text": source}])
                self.assertEqual(bool(result["quotes"]), valid)
