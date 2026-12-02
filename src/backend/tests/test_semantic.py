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
from apps.skills.policy.scripts.grounded_answer import INSTRUCTIONS, cited_answer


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

    def test_claims_without_the_requested_price_or_with_invented_numbers_are_withheld(self):
        self.assertIn("claims", instructions(INSTRUCTIONS))
        section = {"section_id": "s", "title": "규정", "version_no": 1, "heading_path": "제2조",
                   "body_text": "결제 후 7일 이내 환불한다.", "source_positions": ["2쪽 3행"]}
        for question, sentence in (("배송비는 얼마인가요?", "7일 안에 환불합니다."),
                                   ("기한은 며칠인가요?", "결제 후 30일입니다.")):
            with self.subTest(question=question), patch("apps.skills.policy.scripts.grounded_answer.run_skill",
                    return_value={"claims": [{"text": sentence, "lines": [1]}]}):
                self.assertEqual(cited_answer(question, [section])["quotes"], [])
