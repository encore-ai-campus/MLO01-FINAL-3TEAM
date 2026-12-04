import json
from unittest import TestCase
from unittest.mock import patch

from apps.tickets import discord_closure as closure


class DiscordClosureTests(TestCase):
    job = {"ticket_id": "ticket", "company_id": "shop", "thread_id": "450",
           "connection_id": "100", "parent_id": "300", "source_company_id": "collector",
           "discord_close_notice_id": None}
    thread = {"id": "450", "guild_id": "100", "parent_id": "300", "type": 12,
              "thread_metadata": {"archived": False, "locked": False}}
    locked = {"thread_metadata": {"locked": True, "archived": True}}

    @patch.object(closure, "save_notice")
    @patch.object(closure.delivery, "request_json")
    @patch.object(closure.delivery, "discord_bot_token", return_value="token")
    def test_closed_thread_gets_notice_before_lock(self, token, request, save_notice):
        request.side_effect = [self.thread, {"channel_id": "450", "id": "900"}, self.locked]
        closure.close_thread(self.job)

        self.assertTrue(request.call_args_list[1].args[0].endswith("/450/messages"))
        payload = json.loads(request.call_args_list[1].args[1])
        self.assertEqual(payload["content"], "문의가 종료되었습니다.")
        self.assertEqual(payload["nonce"], "450")
        self.assertTrue(payload["enforce_nonce"])
        save_notice.assert_called_once_with("ticket", "900")
        self.assertEqual(json.loads(request.call_args.args[1]), {"locked": True, "archived": True})
        self.assertEqual(request.call_args.kwargs["method"], "PATCH")

    @patch.object(closure.delivery, "request_json")
    @patch.object(closure.delivery, "discord_bot_token", return_value="token")
    def test_retry_uses_existing_notice_and_validates_thread(self, token, request):
        request.side_effect = [self.thread, self.locked]
        closure.close_thread(dict(self.job, discord_close_notice_id="900"))
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args.kwargs["method"], "PATCH")

        request.reset_mock(side_effect=True)
        request.return_value = dict(self.thread, parent_id="400")
        with self.assertRaises(closure.delivery.DeliveryError):
            closure.close_thread(self.job)
        request.assert_called_once()

    @patch.object(closure.delivery, "request_json")
    @patch.object(closure.delivery, "discord_bot_token", return_value="token")
    def test_archived_thread_is_reopened_for_notice_and_locked_even_if_notice_fails(self, token, request):
        archived = dict(self.thread, thread_metadata={"archived": True, "locked": False})
        request.side_effect = [archived, self.thread, closure.delivery.DeliveryError("unknown"), self.locked]
        with self.assertRaises(closure.delivery.DeliveryError):
            closure.close_thread(self.job)
        self.assertEqual(json.loads(request.call_args_list[1].args[1]), {"archived": False})
        self.assertEqual(json.loads(request.call_args_list[3].args[1]), {"locked": True, "archived": True})
