from unittest.mock import patch

from django.test import SimpleTestCase

from apps.skills.policy import agent, capacity
from config.timing import Queries, current


class PairTests(SimpleTestCase):
    def test_lazy_pair_and_release_after_verification_error(self):
        with patch.object(capacity, "_connect") as connect:
            with capacity.answer_turn():
                connect.assert_not_called()
            with self.assertRaises(ValueError), capacity.answer_turn():
                with capacity.policy_slot():
                    pass
                connect.return_value.close.assert_not_called()
                with capacity.policy_slot():
                    raise ValueError("verify")
            connect.assert_called_once()
            connect.return_value.close.assert_called_once()
            with capacity.policy_slot():
                pass
            self.assertEqual(connect.call_count, 2)
            self.assertEqual(connect.return_value.close.call_count, 2)

    def test_measure_connection_and_lock_only_once_per_turn(self):
        state = Queries(policy={})
        token = current.set(state)
        self.addCleanup(current.reset, token)
        with patch.object(capacity, "_connect"), capacity.answer_turn():
            for _ in range(2):
                with capacity.policy_slot():
                    pass
        for key in ("policy_gpu_wait", "slot_connect", "slot_lock"):
            self.assertEqual(state.policy[key]["calls"], 1)

    def test_each_question_gets_a_new_lease(self):
        def compose(*args, **kwargs):
            for _ in range(2):
                with capacity.policy_slot():
                    pass
            return {"answer": "OK", "quotes": []}
        with patch.object(agent, "single_answer", side_effect=compose), patch.object(capacity, "_connect") as connect:
            for _ in range(2):
                agent.safe_answer("질문", [])
            self.assertEqual(connect.call_count, 2)
            self.assertEqual(connect.return_value.close.call_count, 2)
