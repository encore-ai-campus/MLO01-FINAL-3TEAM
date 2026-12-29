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
from apps.skills.policy.catalog import catalog_answer, requests_catalog
from apps.skills.policy.retrieval import bm25_chunks, hybrid_candidates
from apps.skills.policy.scripts.grounded_answer import INSTRUCTIONS, cited_answer, question_parts
from apps.tickets import services as ticket_services


class PolicyCatalogTests(TestCase):
    def test_catalog_greets_once_and_keeps_titles_verbatim(self):
        self.assertTrue(requests_catalog("회사 사내 규정 리스트 알려줘"))
        self.assertTrue(requests_catalog("안녕하세요. 등록된 규정 제목만 알려주세요."))
        reply = catalog_answer(["창고 인계 v2", "결제 확인"])
        self.assertTrue(reply.startswith("안녕하세요."))
        self.assertIn("2건", reply)
        self.assertTrue(reply.endswith("1. 창고 인계 v2\n2. 결제 확인"))
        self.assertIn("시행일", catalog_answer([]))

    def test_inventory_requests_leave_specific_policy_questions_in_retrieval(self):
        for question in ("우리 회사 사내규정 뭐가있어?", "현재 등록된 사내 규정 목록 보여줘",
                         "우리 회사에는 어떤 규정이 있나요?", "어떤 규정이 등록돼 있어요?",
                         "사내 규정은 몇 건 있나요?", "회사 정책 제목만 알려줘",
                         "등록된 사내규정들 이름만 쭉 알려줘", "우리 회사에서 어떤 정책을 확인할 수 있어요?"):
            self.assertTrue(requests_catalog(question), question)
        for question in ("환불 규정 뭐가 있어?", "우리 회사 사내규정에 배송비는 얼마야?",
                         "규정에 어떤 예외가 있어?", "주문 취소 시 필요한 문서 목록 알려줘"):
            self.assertFalse(requests_catalog(question), question)


class PolicyDecisionTests(TestCase):
    def test_two_deadlines_in_either_order_and_completed_application_is_context(self):
        from apps.skills.policy.refund_timing import APPLICATION, POSTING, refund_stage

        for question, stages in [
            ("발송 전 환불 접수 기한과 청구서에 환불이 표시되는 시점은?", [APPLICATION, POSTING]),
            ("환불 입금은 언제이고 미사용 콘텐츠의 환불 신청 기한은?", [POSTING, APPLICATION]),
            ("환불 신청하고 카드 명세에 언제 뜨나요?", [POSTING]),
        ]:
            with self.subTest(question=question):
                self.assertEqual([refund_stage(part) for part in question_parts(question)], stages)

    def test_same_section_scope_and_model_rewrite_cannot_swap_product(self):
        # Different title, time limits and wording from the benchmark documents.
        source = {"section_id": "handbook", "title": "이용 해제 안내서", "heading_path": "청약 철회",
                  "version_no": 7, "source_positions": ["가", "나"],
                  "body_text": "실물 물건은 발송 전 9일 이내에 환불을 신청한다. "
                               "디지털 콘텐츠는 11일 이내에 환불을 신청한다.\n"
                               "수령 후 실물 물건은 13일 이내에 환불을 신청한다."}
        def generate(_, data, schema):
            self.assertEqual(len(data["자료"]), 1)
            self.assertNotIn("9일", data["자료"][0]["원문"])
            self.assertNotIn("13일", data["자료"][0]["원문"])
            return {"claims": [{"text": "실물 물건은 11일 이내에 환불을 신청한다.", "lines": [1]}]}

        with patch("apps.skills.policy.scripts.grounded_answer.run_skill", generate):
            reply = cited_answer("다운로드 상품의 환불 신청 기한은?", [source])
        self.assertIn("디지털 콘텐츠는 11일", reply["answer"])
        self.assertNotIn("실물", reply["answer"])
        self.assertEqual([quote["location"] for quote in reply["quotes"]], ["가"])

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
        self.assertIn("고리 6개, 받침 3개", result["answer"])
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
        self.assertIn("요청하지 않습니다", result["answer"])
        self.assertEqual(result["quotes"][0]["text"], source["body_text"])

    def test_multi_question_keeps_both_clauses_and_reports_missing_evidence(self):
        parcel = self.section("마지막 스캔부터 42시간 동안 새 기록이 없으면 운송사에 이동 조사를 요청한다.")
        followup = {**self.section("배송 조사를 요청한 날의 다음 영업일까지 진행 상황을 알린다."),
                    "section_id": "followup", "heading_path": "제2조"}
        result = cited_answer(
            "집하 후 이동이 멈췄어요. 언제 조사하죠? 배송 조사 접수 후에는 언제까지 회신해요? "
            "배송이 더 늦어지면 위약금 5만원 약속해도 되나요?", [parcel, followup])
        for text in ("42시간", "다음 영업일까지", "지급 기준을 확인하지 못했습니다"):
            self.assertIn(text, result["answer"])
        self.assertEqual([q["section_id"] for q in result["quotes"]], ["s", "followup"])
        self.assertEqual([q["id"] for q in result["quotes"]], [1, 2])

    def test_worksheet_condition_and_negative_exception_stay_in_the_same_row(self):
        source = self.section(
            "적용 조건 · 창고 검수 전 | 상담 처리 · 담당자에게 상태를 묻는다.",
            "적용 조건 · 자재 입고 후 검수 지연 | 상담 처리 · 검수팀과 일정 협의 후 알린다. | 예외 · 일자를 약속하지 않는다.")
        reply = cited_answer("자재 입고 후 검수 지연인데 일자를 약속해도 되나요?", [source])
        self.assertIn("협의 후 알립니다", reply["answer"])
        self.assertIn("약속하지 않습니다", reply["answer"])
        self.assertEqual(reply["quotes"][0]["location"], "2행")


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
    def test_receipt_hint_only_affects_policy_search_for_partial_cancellation(self):
        with fixture_tokenizer():
            for question in (
                "품목 하나만 취소했어요. 영수증을 다시 받고 싶어요.",
                "일부 상품만 취소한 결제 증빙은 어디에 있죠?",
                "한 개만 취소한 뒤 매출전표를 재발행하려면요?",
                "부분취소 영수증을 출력하고 싶어요.",
            ):
                with self.subTest(question=question):
                    self.assertEqual(chunking.query_text(question, "policy"), question + " 결제 영수증 발급")
                    self.assertEqual(chunking.query_text(question, "ticket"), question)
            for question in (
                "일부 취소한 적립금은 언제 돌아오나요?",
                "카드와 포인트로 결제하고 한 상품만 취소하면 어디로 환불되나요?",
                "현금영수증 발급을 취소하려면요?",
                "주문 전체를 취소한 영수증을 받으려면요?",
            ):
                self.assertEqual(chunking.query_text(question, "policy"), question)

    def test_optional_receipt_terms_never_displace_user_text_or_exceed_budget(self):
        with fixture_tokenizer() as tokenizer:
            question = "부분 취소 영수증 "
            question += "가" * (chunking.QUERY_TOKENS - len(tokenizer.encode(question).ids))
            self.assertEqual(chunking.query_text(question, "policy"), question)
            with self.assertRaises(client.Unavailable):
                chunking.query_text(question + "끝", "policy")

    def test_only_scoped_ticket_documents_send_event_header(self):
        event = "29853654-919a-49f6-ab33-781534a312ed"
        with fixture_encoder(), patch.object(client, "request", wraps=client.request) as send:
            for kind, scope, expected in (("ticket", ("company", "ticket"), event),
                                          ("ticket", None, None), ("policy", None, None)):
                client.encode("document", ["배송"], kind=kind, ticket_scope=scope, trace_id=event)
                self.assertEqual(send.call_args.kwargs["headers"].get("X-VIP-Trace-ID"), expected)
                self.assertNotIn(event, json.dumps(send.call_args.args[2]))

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

    def test_policy_vectors_preserve_context_and_citable_rows_without_indexing_header(self):
        header = "표식 | 수량 | 반출 제한"
        row = "표식 · V8 | 수량 · 2개 | 반출 제한 · 주말에는 제외한다."
        second = row.replace("V8", "V9").replace("2개", "4개")
        body = "\n".join((header, row, second))
        with fixture_tokenizer():
            original = list(chunking.chunks("자료", body))
            policy = list(chunking.chunks("자료", body, policy=True))
            self.assertEqual(policy[:1], original)
            self.assertEqual([body[start:end] for (_, _, start, end), _ in policy[1:]], [row, second])
            self.assertEqual([bounds[:2] for bounds, _ in policy[1:]], [(2, 2), (3, 3)])
            self.assertEqual(list(chunking.chunks("자료", row, policy=True)), list(chunking.chunks("자료", row)))

    def test_prose_vectors_cover_distinct_rules_with_wrapped_text_and_exceptions(self):
        heading = "보관 방법"
        rule = "유리 원판은 진열장이 아닌\n보호함에 보관한다.\n다만, 파손된 원판은 별도로 격리한다."
        other = "열람 신청은 자료실에서 접수한다."
        row = "매체 · 종이 | 위치 · 문서함"
        body = "\n".join((heading, rule, other, row))
        with fixture_tokenizer() as tokenizer:
            whole = list(chunking.chunks(heading, body))
            parts = list(chunking.chunks(heading, body, policy=True))
            self.assertEqual(parts[:len(whole)], whole)
            spans = {body[start:end]: (first, last) for (first, last, start, end), _ in parts[len(whole):]}
            self.assertEqual(spans, {rule: (2, 4), other: (5, 5), row: (6, 6)})
            for (_, _, start, end), text in parts:
                self.assertEqual(text, heading + "\n" + body[start:end])
                self.assertLessEqual(len(tokenizer.encode(text).ids), chunking.DOCUMENT_TOKENS)
            # A complete long rule stays available through its original token windows.
            long_rule = "가나다" * 900 + " 끝이다."
            context = list(chunking.chunks(heading, long_rule + "\n" + other))
            policy = list(chunking.chunks(heading, long_rule + "\n" + other, policy=True))
            self.assertTrue(all(window in policy for window in context))
            self.assertEqual(len(policy), len(set(policy)))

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
        source = {"body": "원문의 앞과 끝 그리고 중간", "embedding_revision": 1,
                  "ticket_domain": "domain", "created_us": 100, "ticket_no": 22}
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
            self.assertEqual([c.kwargs["ticket_scope"] for c in search.call_args_list], [("domain", 100, 22)] * 2)

            desk.chunk_matches.side_effect = [first]
            search.side_effect = [["h1"], client.Unavailable("timeout")]
            self.assertEqual(ticket_services._chunk_matches("session", "current"), first)
            search.side_effect = [["h1"], ["h2"]]
            desk.chunk_source.side_effect = [source, {**source, "embedding_revision": 2}]
            self.assertEqual(ticket_services._chunk_matches("session", "current"), [])

    def test_bm25_groups_chunks_and_fusion_keeps_leaders_from_both_retrievers(self):
        chunks = [("b1", "parts", "선반 연결핀 17개"), ("b2", "parts", "선반 연결핀 17개"),
                  ("c1", "extension", "확장 선반 연결핀"), ("a1", "other", "배송 지연")]
        self.assertEqual(bm25_chunks("연결핀 17", chunks, 2), ["b1", "c1"])
        self.assertEqual(bm25_chunks("없는말", chunks, 2), [])
        rows = {key: {"section_id": key} for key in "abcdefghijklxyz"}
        dense = [rows[key] for key in "abcdefghijkl"]
        lexical = [rows[key] for key in "defghijklxyz"]
        results = hybrid_candidates(dense, lexical)
        self.assertEqual(results[:4], [rows[key] for key in "defg"])
        self.assertCountEqual(results[4:], dense[:2])
        exact_first = hybrid_candidates(dense, [rows["x"], *lexical[:8]])
        self.assertIn(rows["x"], exact_first)
        self.assertEqual(len(exact_first), 6)

    def test_calendar_paraphrase_preserves_the_document_rule(self):
        source = {"section_id": "studio", "title": "연습실 대관", "version_no": 3,
                  "heading_path": "예약 변경", "source_positions": ["문단 7"],
                  "body_text": "대관 예약 변경 기한은 영업일로 계산하며, 이 시설은 토요일과 공휴일도 영업일에 포함합니다."}
        matches = bm25_chunks("대관 기한에 빨간 날이나 주말도 세나요?",
                              [("p", "studio", source["body_text"]), ("q", "other", "악기 보관 지침")], 2)
        self.assertEqual(matches, ["p"])
        with patch("apps.skills.policy.scripts.grounded_answer.run_skill", return_value=""):
            result = cited_answer("대관 예약 변경 기한에 토요일과 공휴일도 포함하나요?", [source])
        self.assertIn("공휴일도 영업일에 포함", result["answer"])
        self.assertEqual(result["quotes"][0]["location"], "문단 7")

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
            self.assertEqual(cited_answer("카드사 앱에 취소 금액이 보이려면 얼마나 걸려요?", [source]), result)
            self.assertEqual(cited_answer("카드 취소는 끝났는데 이용 내역에 언제 떠요?", [source]), result)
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
