"""Exercise the rendered Helm queries with Prometheus' rule test runner."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

import yaml


CHART = Path(__file__).resolve().parents[2] / "helm/voc-classification"
NS = "voc-live-ml"
NAME = "voc-live-classification-sentiment"


def series(labels, values):
    return {"series": labels, "values": values}


def observations(*, canary_calls=100, stable_errors=0, canary_errors=0, http_slow=False,
                 model_slow=False, cpu=12, memory=0.5, missing_cpu=False):
    samples = [series(f'up{{job="voc-sentiment-traefik",namespace="{NS}"}}', "1x22")]
    for lane, calls, errors in (("stable", 100, stable_errors), ("canary", canary_calls, canary_errors)):
        http = f'job="voc-sentiment-traefik",namespace="{NS}",service="{NS}-{NAME}-{lane}-8080@kubernetescrd",method="POST"'
        model = f'job="voc-sentiment-model",namespace="{NS}",lane="{lane}",replica_set="{lane}"'
        for code, increment in (("200", calls - errors), ("500", errors)):
            samples.append(series(f'traefik_service_requests_total{{{http},code="{code}"}}', f"0+{increment}x22"))
        samples.extend([
            series(f'up{{{model}}}', "1x22"),
            series(f'voc_model_canary_prediction_seconds_count{{{model}}}', f"0+{calls}x22"),
            series(f'voc_model_container_memory_ratio{{{model}}}', f"{memory}x22" if lane == "canary" else "0.5x22"),
        ])
        if not (lane == "canary" and missing_cpu):
            samples.extend([
                series(f'voc_model_container_cpu_seconds_total{{{model}}}', f"0+{cpu}x22" if lane == "canary" else "0+12x22"),
                series(f'voc_model_container_cpu_limit_cores{{{model}}}', "2x22"),
            ])
        for metric, labels, slow in (
            ("traefik_service_request_duration_seconds_bucket", http, http_slow),
            ("voc_model_canary_prediction_seconds_bucket", model, model_slow),
        ):
            for limit in ("0.1", "0.5", "+Inf"):
                increment = 0 if limit == "0.1" and lane == "canary" and slow else calls
                samples.append(series(f'{metric}{{{labels},le="{limit}"}}', f"0+{increment}x22"))
    return samples


class SentimentAnalysisTests(unittest.TestCase):
    def test_stage_schedule_and_prometheus_decisions(self):
        rendered = subprocess.check_output([
            "helm", "template", "voc-live-classification", str(CHART), "-n", NS,
            "--set", "sentimentRollout.enabled=true,sentimentRollout.trafficEnabled=true",
            "--set-string", "sentimentRollout.prometheusAddress=http://prometheus:9090",
            "--set-json", 'sentimentRollout.policy.steps=[{"weight":10,"waitSeconds":330},'
                         '{"weight":50,"waitSeconds":120,"checkCount":2}]',
        ], text=True)
        resources = list(yaml.safe_load_all(rendered))
        rollout = next(resource for resource in resources if resource["kind"] == "Rollout")
        steps = rollout["spec"]["strategy"]["canary"]["steps"]
        self.assertEqual([next(iter(step)) for step in steps], ["setWeight", "analysis", "setWeight", "analysis"])
        retention = {resource["metadata"]["name"]: resource["spec"]["measurementRetention"][0]["limit"]
                     for resource in resources if resource["kind"] == "AnalysisTemplate"}
        templates = {resource["metadata"]["name"]: resource["spec"]["metrics"][0]
                     for resource in resources if resource["kind"] == "AnalysisTemplate"}
        for step, duration, count in ((steps[1], "330s", 3), (steps[3], "120s", 2)):
            template = step["analysis"]["templates"][0]["templateName"]
            metric = templates[template]
            self.assertEqual(retention[template], count)
            self.assertEqual(metric["initialDelay"], duration)
            self.assertEqual(metric["interval"], duration)
            self.assertEqual(metric["count"], count)
            self.assertEqual(metric["consecutiveSuccessLimit"], count)
            self.assertEqual(metric["failureLimit"], 0)
            self.assertEqual(metric["consecutiveErrorLimit"], 0)
        query = templates[NAME]["provider"]["prometheus"]["query"]
        query = query.replace("{{args.stable-hash}}", "stable").replace("{{args.canary-hash}}", "canary")
        def select_slot(index):
            return f'sum(({query}) and on(slot) label_replace(vector(1), "slot", "{index:02d}", "", ""))'

        verdict_query = select_slot(0)
        scenarios = [
            ({}, 1),
            ({"canary_calls": 0.5}, 2),
            ({"canary_errors": 6}, 3),
            ({"http_slow": True}, 4),
            ({"model_slow": True}, 5),
            ({"cpu": 27}, 6),
            ({"memory": 0.9}, 7),
            ({"missing_cpu": True}, 8),
            ({"stable_errors": 8}, -8),
        ]
        cases = [{
            "interval": "15s",
            "input_series": observations(**overrides),
            "promql_expr_test": [{"expr": verdict_query, "eval_time": "330s",
                                  "exp_samples": [{"labels": "{}", "value": expected}]}],
        } for overrides, expected in scenarios]
        cases[0]["promql_expr_test"].extend([
            {"expr": f"count({query})", "eval_time": "330s", "exp_samples": [{"labels": "{}", "value": 15}]},
            {"expr": select_slot(13), "eval_time": "330s",
             "exp_samples": [{"labels": "{}", "value": 13 * (2**32) + 0.5}]},
        ])
        cases[7]["promql_expr_test"].append(
            {"expr": select_slot(12), "eval_time": "330s",
             "exp_samples": [{"labels": "{}", "value": 12 * (2**32) - 1}]},
        )
        previous_window = observations()
        for sample in previous_window:
            values = sample["values"]
            if "+" in values:
                start, step = values.removesuffix("x22").split("+")
                last = float(start) + 22 * float(step)
                sample["values"] += f" {last}x21"
            else:
                sample["values"] = values.replace("x22", "x44")
        cases.append({
            "interval": "15s",
            "input_series": previous_window,
            "promql_expr_test": [{"expr": verdict_query, "eval_time": "660s",
                                  "exp_samples": [{"labels": "{}", "value": 2}]}],
        })
        with TemporaryDirectory() as directory:
            tests = Path(directory) / "analysis.yaml"
            tests.write_text(yaml.safe_dump({"evaluation_interval": "15s", "tests": cases}))
            if os.getenv("CANARY_PROMTOOL_DOCKER") == "1":
                command = ["docker", "run", "--rm", "--network", "none", "-v", f"{tests}:/analysis.yaml:ro",
                           "--entrypoint", "/bin/promtool", "prom/prometheus:v3.5.1",
                           "test", "rules", "/analysis.yaml"]
            else:
                command = ["promtool", "test", "rules", str(tests)]
            subprocess.run(command, check=True)


if __name__ == "__main__":
    unittest.main()
