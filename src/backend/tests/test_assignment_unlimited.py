from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.assignment import services
from apps.assignment.presentation.forms import AssignmentPolicyForm


class UnlimitedTests(SimpleTestCase):
    def test_form_round_trip(self):
        form = AssignmentPolicyForm({"enabled": "on", "unlimited": "on", "refill_mode": "after_all"})
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["batch_size"], services.UNLIMITED)
        self.assertEqual(form.cleaned_data["refill_mode"], "immediate")
        self.assertTrue(AssignmentPolicyForm(initial={"batch_size": services.UNLIMITED}).initial["unlimited"])
        self.assertFalse(AssignmentPolicyForm({"refill_mode": "immediate"}).is_valid())

    @patch.object(services, "workload_changed")
    def test_capacity(self, changed):
        for random in [True, False]:
            for size, count, expected in [(services.UNLIMITED, 301, 1), (100, 100, 0), (100, 99, 1)]:
                rows = [dict(active_count=count, batch_size=size, staff_user_id=1, refill_mode="immediate")]
                with override_settings(VOC_POC_RANDOM_ASSIGNMENT=random), patch.object(
                    services.repo, "team_policies", return_value=rows
                ), patch.object(services.repo, "fill_staff_batch", side_effect=[1, 0]):
                    changed.reset_mock()
                    self.assertEqual(services.refill_team(None, 1, None), expected)
                    self.assertEqual(changed.call_count, int(bool(expected)))
