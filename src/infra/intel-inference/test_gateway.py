import importlib.util
import json
import pathlib
import unittest

p = pathlib.Path(__file__).with_name("gateway.py")
spec = importlib.util.spec_from_file_location("gateway", p)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.request = {"request_id": "synthetic-1", "analysis_kind": "sentiment"}
        self.body = {**self.request, "model_version": "fixture-v1", "label": "부정"}
        self.headers = {
            "X-Voc-Model-Version": "fixture-v1",
            "X-Voc-Replica-Set": "actualhash",
        }

    def check(self):
        return m.verify_backend(
            json.dumps(self.body).encode(),
            self.headers,
            self.request,
            "fixture-v1",
            "actualhash",
        )

    def test_expected(self):
        self.assertEqual(self.check()["label"], "부정")

    def test_wrong_hash(self):
        self.headers["X-Voc-Replica-Set"] = "otherhash"
        with self.assertRaises(ValueError):
            self.check()

    def test_wrong_version_header(self):
        self.headers["X-Voc-Model-Version"] = "wrong"
        with self.assertRaises(ValueError):
            self.check()

    def test_wrong_version_body(self):
        self.body["model_version"] = "wrong"
        with self.assertRaises(ValueError):
            self.check()

    def test_wrong_request(self):
        self.body["request_id"] = "wrong"
        with self.assertRaises(ValueError):
            self.check()

    def test_wrong_kind(self):
        self.body["analysis_kind"] = "category"
        with self.assertRaises(ValueError):
            self.check()

    def test_missing_identity(self):
        del self.headers["X-Voc-Replica-Set"]
        with self.assertRaises(ValueError):
            self.check()


if __name__ == "__main__":
    unittest.main(verbosity=2)
