"""Check Kubernetes termination reporting without calling a cluster or a database."""
import json
import unittest
from unittest.mock import mock_open, patch

from config.db_release.privileges import Blocked, Preflight


class PreflightNoticeTest(unittest.TestCase):
    def setUp(self):
        self.check = Preflight(None)
        self.check.version = "V0010__ticket_read_all_v1.json"
        self.check.fail("public.permission", "INSERT (code,name)")
        self.check.fail("public.permission", "INSERT (code,name)")
        self.check.version = "V0011__agent_question_limit_v1.json"
        self.check.fail("voc.agent_step(uuid,text)", "OWNER")

    @patch.dict("os.environ", {"KUBERNETES_SERVICE_HOST": "fixture"})
    def test_metadata_only_and_bounded(self):
        for number in range(300):
            self.check.fail(f"public.table_{number}", "OWNER")
        with patch("builtins.open", mock_open()) as output, self.assertRaisesRegex(Blocked, "V0010__"):
            self.check.check()
        self.assertEqual(output.call_args.args[0], "/dev/termination-log")
        payload = "".join(call.args[0] for call in output().write.call_args_list)
        self.assertLess(len(payload.encode()), 4096)
        self.assertEqual(json.loads(payload)["vip_preflight"][:2], [
            ["V0010", "public.permission", "INSERT (code,name)"],
            ["V0011", "voc.agent_step", "OWNER"],
        ])

    @patch.dict("os.environ", {"KUBERNETES_SERVICE_HOST": "fixture"})
    def test_write_error_still_blocks(self):
        with patch("builtins.open", side_effect=OSError), self.assertRaisesRegex(Blocked, "INSERT"):
            self.check.check()

    @patch.dict("os.environ", {"KUBERNETES_SERVICE_HOST": ""})
    def test_local_preflight_does_not_write(self):
        with patch("builtins.open") as output, self.assertRaises(Blocked):
            self.check.check()
        output.assert_not_called()
