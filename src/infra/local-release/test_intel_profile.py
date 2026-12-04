from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import release


class IntelReleaseTests(unittest.TestCase):
    def test_install_profile_overrides_existing_percent_on_redeploy(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "percent"
            worker = {"image": "example"}
            release.apply_intel_profile(worker, {}, path)
            self.assertEqual(worker, {"image": "example"})
            for percent in (5, 25, 50, 100, 0):
                path.write_text(str(percent))
                release.apply_intel_profile(worker, {"enabled": True, "trafficEnabled": True}, path)
                self.assertEqual(worker["intelSentimentPercent"], percent)
            path.write_text("101")
            with self.assertRaises(ValueError):
                release.apply_intel_profile(worker, {"trafficEnabled": True}, path)
            path.write_text("5")
            with self.assertRaises(release.ReleaseDeferred):
                release.apply_intel_profile(worker, {"enabled": True, "trafficEnabled": False}, path)
