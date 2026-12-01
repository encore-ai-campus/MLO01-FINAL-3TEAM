import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from django.test import override_settings

from apps.semantic import client, worker
from apps.skills.ollama import instructions
from apps.skills.policy.scripts.grounded_answer import INSTRUCTIONS, cited_answer


def token(axis):
    return [float(d == axis) for d in range(128)]


@contextmanager
def fixture_encoder():
    """Real transport, deterministic token matrices, no production text or ML runtime."""
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(body)
            rows = []
            for item in reversed(body["items"]):
                axis = 0 if any(word in item["text"] for word in ("두 번", "중복", "이중")) else 1
                rows.append({"id": item["id"], "vectors": [token(axis), token(2)], "token_count": 2})
            result = {"model": body["model"], "revision": body["revision"], "items": rows}
            raw = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with override_settings(KURE_ENDPOINT=f"http://127.0.0.1:{server.server_port}/v1/embeddings",
                                   KURE_REVISION="fixture", KURE_API_TOKEN=""):
                yield calls
        finally:
            server.shutdown()
            thread.join()


class SemanticContractTests(TestCase):
    def test_batch_matches_ids_and_rejects_pooled_or_mixed_revision_results(self):
        with fixture_encoder():
            vectors = client.encode("document", ["중복", "일반"])
            self.assertEqual([matrix[0] for matrix in vectors], [token(0), token(1)])
            for revision, matrix in (("old", [token(0)]), ("fixture", token(0)), ("fixture", [[0.0]*128])):
                response = {"revision": revision, "model": client.MODEL,
                            "items": [{"id": "0", "vectors": matrix, "token_count": len(matrix)}]}
                with patch.object(client, "request", return_value=response), self.assertRaises(client.Unavailable):
                    client.encode("query", ["질문"])

    def test_long_row_can_be_located_without_changing_original_content(self):
        body = "처리 기준\n" + "조건" * 1300 + "\n마지막 행"
        parts = list(worker.chunks("규정", body))
        self.assertGreater(len(parts), 3)
        self.assertEqual("".join(body[start:end] for (_, _, start, end), _ in parts), body)
        for (line, end_line, start, end), _ in parts:
            self.assertEqual(line, 1 + body[:start].count("\n"))
            self.assertEqual(end_line, 1 + body[:end-1].count("\n"))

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
