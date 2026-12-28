from threading import Event
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from apps.semantic import client
from apps.tickets import services


@override_settings(EMBEDDING_QUERY_REVISION="qwen3:test", EMBEDDING_TICKET_QUERY_FORMAT="legacy",
                   EMBEDDING_TICKET_QUERY_URL="http://test/query", VOC_TICKET_EMBEDDING_URL="http://test",
                   EMBEDDING_POLICY_QUERY_URL="http://test/policy")
class PendingTests(SimpleTestCase):
    def setUp(self):
        client._queries.clear()
        self.addCleanup(client._queries.clear)

    def test_polls_share_work_with_fallback_but_not_another_company(self):
        release = Event()
        def slow(*args, **kwargs):
            self.assertEqual(kwargs["query_timeout"], 45)
            self.assertTrue(release.wait(3))
            return [[1.0]]
        with patch.object(client, "_TICKET_WAIT", 0.01), patch.object(client, "encode", side_effect=slow) as encode:
            try:
                for company in ("a", "a", "b", "c"):
                    with self.assertRaises(client.TicketPending):
                        client.ticket_vector("문의", company)
                with self.assertRaises(client.TicketPending):
                    client.ticket_vector("문의", "a", stored_model="qwen3:test")
                self.assertEqual(len(client._pending), 2)
            finally:
                jobs = list(client._pending.values())
                release.set()
                for job in jobs:
                    job.result(timeout=2)
            client.ticket_vector("문의", "a").clear()
            self.assertEqual(client.ticket_vector("문의", "a", stored_model="qwen3:test"), [1.0])
            self.assertEqual(encode.call_count, 2)
            self.assertFalse(client._pending)

    def test_bad_vectors_are_not_reused_and_policy_timeout_is_unchanged(self):
        with patch.object(client, "request", side_effect=[[0.0], [1.] + [0.] * 1023, client.Unavailable()]) as http:
            with self.assertRaises(client.Unavailable):
                client.ticket_vector("문의", "a", stored_model="qwen3:test")
            self.assertEqual(len(client.ticket_vector("문의", "a")), 1024)
            with self.assertRaises(client.Unavailable):
                client.cached_query("문의", "policy", "a")
            self.assertEqual([c.kwargs["timeout"] for c in http.call_args_list], [45, 45, 6])

    def test_pending_second_part_returns_preview_then_combines_both_hits(self):
        desk = MagicMock()
        desk.actor = {"company_id": "tenant"}
        desk.chunk_source.return_value = {"body": "긴 문의", "ticket_domain": "d", "created_us": 42, "ticket_no": 1}
        desk.keyword_preview.return_value = ["키워드"]
        desk.chunk_matches.side_effect = [[{"ticket_id":"a","score":0.7}], [{"ticket_id":"b","score":0.9}]]
        with patch.object(services, "open_desk") as opened, patch.object(client, "enabled", return_value=True), \
                patch.object(services, "query_parts", return_value=["양끝", "중간"]), \
                patch.object(client, "ticket_vector", side_effect=[[1], client.TicketPending, [1], [2]]), \
                patch.object(client, "search_index", return_value=["hit"]), \
                patch.object(services, "_stored_similar_tickets") as fallback:
            opened.return_value.__enter__.return_value = desk
            self.assertEqual(services.find_similar_tickets("token", 1, keyword_preview=True),
                             {"status":"preparing", "tickets":["키워드"]})
            result = services.find_similar_tickets("token", 1)
            self.assertEqual([row["ticket_id"] for row in result["tickets"]], ["b", "a"])
            fallback.assert_not_called()
            desk.keyword_preview.assert_called_once_with(1)

    def test_pending_api_never_returns_keyword_rows(self):
        with patch.object(client, "enabled", return_value=False), \
                patch.object(services, "_stored_similar_tickets", side_effect=client.TicketPending):
            self.assertEqual(services.find_similar_tickets("token", 1), {"status":"preparing","tickets":[]})

    def test_changed_ticket_is_rechecked_before_returning_results(self):
        desk = MagicMock()
        desk.actor = {"company_id": "tenant"}
        row = dict(ready=True, body="original", embedding_model="qwen3:test", embedding_revision=1)
        desk.similar_source.side_effect = [row, dict(row, body="changed")]
        with patch.object(services, "open_desk") as opened, patch.object(client, "ticket_vector", return_value=[1]):
            opened.return_value.__enter__.return_value = desk
            self.assertEqual(services._stored_similar_tickets("token", 1), {"status":"preparing","tickets":[]})
            desk.similar_results.assert_not_called()
