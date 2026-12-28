import hashlib
import json
import unittest

import render_serving as serving


class ServingTest(unittest.TestCase):
    def test_category_follows_immutable_source(self):
        cm = serving.render("category-config")
        self.assertTrue(cm["immutable"])
        contents = cm["data"]["category_gemma.py"].encode()
        self.assertEqual(contents, serving.SOURCE.read_bytes())
        name = "vip-category-gemma-" + hashlib.sha256(contents).hexdigest()[:12]
        self.assertEqual(cm["metadata"]["name"], name)
        pod = serving.render("category")["spec"]["template"]["spec"]
        self.assertEqual(pod["volumes"][0]["configMap"]["name"], name)
        self.assertTrue(pod["containers"][0]["volumeMounts"][0]["readOnly"])
        self.assertNotIn("env", pod["containers"][0])

    def test_assignment_keeps_command_and_policy(self):
        for bad in [None, "vip-web:latest", "other@sha256:" + "a" * 64]:
            with self.assertRaises(ValueError):
                serving.render("assign", bad)
        image = "ghcr.io/encore-ai-campus/mlo01-final-3team/vip-web@sha256:" + "1" * 64
        pod = serving.render("assign", image)["spec"]["template"]["spec"]
        self.assertEqual(pod["containers"], [
            {"name": "assign", "image": image, "imagePullPolicy": "IfNotPresent"}])

    def test_scoped_routes(self):
        pod = serving.render("sentiment")["spec"]["template"]["spec"]
        routes = pod["containers"][0]["env"]
        self.assertEqual(routes[1]["value"], routes[0]["value"] + "/vip-intel-identity-preview")
        self.assertTrue(routes[0]["value"].endswith(".svc.cluster.local."))
        self.assertEqual(pod["topologySpreadConstraints"][0]["matchLabelKeys"], ["pod-template-hash"])
        self.assertNotIn("PERCENT", json.dumps(pod))
        self.assertIn(".svc.cluster.local.:8080", json.dumps(serving.render("embedding")))
