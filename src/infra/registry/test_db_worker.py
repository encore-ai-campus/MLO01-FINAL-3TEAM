import base64
import hashlib
import json
import unittest
from unittest.mock import Mock

from promote_db_worker import MODULE, publish, render


class Delivery(unittest.TestCase):
    def test_scope_and_hash(self):
        source = MODULE.read_text()
        deploy = json.loads(render(source))
        self.assertEqual(deploy["kind"], "Deployment")
        self.assertEqual(deploy["metadata"]["name"], "db-worker")
        template = deploy["spec"]["template"]
        self.assertEqual(template["metadata"]["annotations"]["delivery.vip/queue-source"], source)
        mount = template["spec"]["containers"][0]["volumeMounts"][0]
        volume, = template["spec"]["volumes"]
        self.assertEqual(mount["name"], volume["name"])
        self.assertEqual(mount["subPath"], volume["downwardAPI"]["items"][0]["path"])
        self.assertTrue(mount["readOnly"])
        with self.assertRaises(ValueError):
            render("#" * 131073)
        self.assertEqual(template["metadata"]["annotations"]["delivery.vip/queue-sha256"],
                         hashlib.sha256(source.encode()).hexdigest())

    def test_unchanged_and_stale(self):
        old = {"content": base64.b64encode(render("pass").encode()).decode(), "sha": "abc"}
        write = Mock()
        publish("a"*40, "pass", Mock(return_value=old), write)
        with self.assertRaises(ValueError):
            publish("a"*40, "x=1", Mock(side_effect=[old, {"object": {"sha": "b"*40}}]), write)
        write.assert_not_called()

    def test_update(self):
        read = Mock(side_effect=[{"content": "", "sha": "old"}, {"object": {"sha": "a"*40}}])
        write = Mock()
        publish("a"*40, "pass", read, write)
        self.assertEqual(json.loads(write.call_args.kwargs["input"])["sha"], "old")
