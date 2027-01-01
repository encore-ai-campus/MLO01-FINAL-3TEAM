import json
from pathlib import Path
import tempfile
import unittest

import build_dashboards as legacy
import operations_dashboards as ops


class OperationsDashboardsTests(unittest.TestCase):
    def test_exact_managed_inventory_and_reproducibility(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            (path / "inference.json").write_text("{}")
            (path / "data-quality.json").write_text("{}")
            (path / "unmanaged.json").write_text("{}")
            ops.generate(legacy, path)
            expected = {f"{name}.json" for name in ops.PAGES} | {"agent-evaluation.json"}
            self.assertEqual({p.name for p in path.glob("*.json")}, expected | {"unmanaged.json"})
            before = {p.name: p.read_bytes() for p in path.glob("*.json")}
            ops.generate(legacy, path)
            self.assertEqual(before, {p.name: p.read_bytes() for p in path.glob("*.json")})
            for name in expected:
                self.assertEqual(before[name], (legacy.ROOT / name).read_bytes())

    def test_navigation_and_layout(self):
        docs = ops.documents(legacy)
        self.assertEqual(len(docs), 8)
        for d in docs:
            with self.subTest(uid=d["uid"]):
                self.assertIn(ops.TAG, d["tags"])
                self.assertFalse(d["editable"])
                self.assertEqual([x["url"] for x in d["links"]],
                                 ["/d/voc-" + n for n in ops.MAIN])
                self.assertEqual(d["timezone"], "Asia/Seoul")
                ps = d["panels"]
                all_panels = ps + [c for p in ps for c in p.get("panels", [])]
                self.assertEqual(len({p["id"] for p in all_panels}), len(all_panels))
                for i, p in enumerate(ps):
                    a = p["gridPos"]
                    self.assertLessEqual(a["x"] + a["w"], 24)
                    for q in ps[i+1:]:
                        b = q["gridPos"]
                        overlap = (a["x"] < b["x"]+b["w"] and b["x"] < a["x"]+a["w"]
                                   and a["y"] < b["y"]+b["h"] and b["y"] < a["y"]+a["h"])
                        self.assertFalse(overlap, (d["uid"], p["title"], q["title"]))
                for p in all_panels:
                    for t in p.get("targets", []):
                        self.assertIn(t.get("datasource", p.get("datasource")), (ops.PROM, ops.SQL))
                        if "rawSql" in t:
                            self.assertIn("voc_monitor.", t["rawSql"])
                            self.assertNotIn("SELECT '미수집' AS", t["rawSql"])
                        if "expr" in t:
                            self.assertNotIn("or vector(0)", t["expr"])

    def test_liquid_primary_layout_and_sources(self):
        from liquid_dashboards import panels_recursive
        docs = ops.documents(legacy)
        for d in docs[:-1]:
            with self.subTest(uid=d["uid"]):
                self.assertIn("voc-liquid-glass", d["tags"])
                primary = [p for p in d["panels"] if p["type"] != "row"]
                self.assertEqual(len(primary), 9 if d["uid"] == "voc-agent-decisions" else 13)
                self.assertEqual(sum(p["type"] == "stat" for p in primary), 6)
                self.assertLessEqual(max(p["gridPos"]["y"] + p["gridPos"]["h"] for p in primary), 21)
                self.assertTrue(d["panels"][-1]["collapsed"])
                self.assertTrue(d["panels"][-1]["panels"])
                for panel in panels_recursive(d["panels"]):
                    for target in panel.get("targets", []):
                        self.assertNotIn("vip_archive_db_", target.get("expr", ""))
                        self.assertNotIn("Archive Prometheus", json.dumps(target))
                    if panel["type"] == "volkovlabs-echarts-panel":
                        self.assertEqual(panel["pluginVersion"], "7.1.0")
        self.assertEqual(docs[-1]["uid"], "voc-pipeline-stage")
        self.assertEqual(docs[-1]["panels"][0]["id"], 21)

    def test_cicd_navigation_and_collection(self):
        docs = ops.documents(legacy)
        for doc in docs:
            links = [link for link in doc["links"] if link["url"] == "/d/voc-cicd"]
            self.assertEqual(len(links), 1)
            self.assertEqual(links[0]["title"], "06 · CI/CD")
            self.assertTrue(links[0]["keepTime"])
        ci = next(doc for doc in docs if doc["uid"] == "voc-cicd")
        self.assertEqual(len(ci["links"]), 7)
        self.assertEqual(ci["time"]["from"], "now-6h")
        queries = [t["expr"] for p in ci["panels"] for t in p.get("targets", [])]
        for q in queries:
            if "voc_actions_" in q:
                self.assertIn("timestamp(voc_actions_collector_up)", q)
                self.assertIn(" < 180", q)
        for arch in ("amd64", "arm64"):
            self.assertTrue(any(f'arch="{arch}"' in q for q in queries))
        self.assertTrue(any("voc_ops_release_matches" in q for q in queries))

    def test_agent_outcomes_group_by_reason_and_format(self):
        import sqlite3
        panels = {p["id"]: p for p in ops.agent_decisions()["panels"]}
        self.assertNotIn(9, panels)
        panel = panels[8]
        query = panel["targets"][0]["rawSql"].replace(ops.PERIOD, "BETWEEN 1 AND 2")
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("ATTACH ':memory:' AS voc_monitor")
        db.execute("CREATE TABLE voc_monitor.agent_decisions "
                   "(started_at, tools, decide_result, commit_result, commit_reason)")
        db.executemany("INSERT INTO voc_monitor.agent_decisions VALUES (1, ?, ?, ?, ?)", [
            ("HANDOFF", "HANDOFF", "HANDOFF", "CUSTOMER_REQUEST"),
            ("HANDOFF", "HANDOFF", "HANDOFF", "CUSTOMER_REQUEST"),
            ("HANDOFF", "HANDOFF", "HANDOFF", "UNSUPPORTED_REQUEST"),
            ("END", "END", "END", "CUSTOMER_RESOLVED"),
            ("SEARCH", "SEARCH", "ANSWER", None),
        ])
        self.assertCountEqual(db.execute(query).fetchall(), [
            ("HANDOFF", "HANDOFF", "HANDOFF", "CUSTOMER_REQUEST", 2),
            ("HANDOFF", "HANDOFF", "HANDOFF", "UNSUPPORTED_REQUEST", 1),
            ("END", "END", "END", "—", 1),
            ("SEARCH", "SEARCH", "ANSWER", "—", 1),
        ])
        fields = panel["fieldConfig"]
        self.assertTrue(fields["defaults"]["custom"]["wrapText"])
        mappings = {o["matcher"]["options"]: prop["value"][0]["options"]
                    for o in fields["overrides"] for prop in o["properties"] if prop["id"] == "mappings"}
        self.assertEqual(mappings["이관 사유"]["UNSUPPORTED_REQUEST"]["text"], "지원하지 않는 요청")
        for column in ("도구 선택", "결정", "최종 결과"):
            self.assertEqual({k: v["color"] for k, v in mappings[column].items()},
                             {"END": "purple", "ASK": "yellow", "ANSWER": "green", "HANDOFF": "red", "SEARCH": "blue"})

    def test_agent_call_history(self):
        doc = ops.agent_decisions()
        self.assertEqual(doc["templating"]["list"][0]["name"], "ticket")
        queries = {p["id"]: p["targets"][0]["rawSql"] for p in doc["panels"] if "targets" in p}
        self.assertTrue({10, 11, 12, 16, 17}.isdisjoint(queries))
        self.assertEqual({i for i,q in queries.items() if "agent_decisions_calls" in q}, {18})
        detail = queries[18]
        for field in ("순서", "시각", "도구 선택", "결정", "사유 코드", "선택 근거", "판단 맥락"):
            self.assertIn(f'AS "{field}"', detail)
        self.assertIn("ticket_id::text = ${ticket:sqlstring}", detail)
        self.assertIn("PARTITION BY ticket_id ORDER BY started_at,run_id,ordinal", detail)
        self.assertIn("tool_reason_code", detail)
        self.assertIn("context_value", detail)
        self.assertNotIn("decision_context", detail)
        self.assertIn("ELSE result_code", detail)

    def test_agent_reader_boundary(self):
        from liquid_dashboards import panels_recursive
        for panel in panels_recursive(ops.agent_decisions()["panels"]):
            for target in panel.get("targets", []):
                query = target["rawSql"]
                self.assertIn("voc_monitor.agent_decisions", query)
                self.assertIn(ops.PERIOD, query)
                self.assertNotIn("tool_arguments", query)
                self.assertNotIn("voc.agent_", query)

    def test_measurement_contracts(self):
        docs = {x["uid"]: x for x in ops.documents(legacy)}
        from liquid_dashboards import panels_recursive
        panel = {x["id"]: x for x in panels_recursive(docs["voc-deployment"]["panels"])}
        self.assertIn("voc_ops_traefik_weight_percent", panel[14]["targets"][0]["expr"])
        self.assertIn("traefik_service_requests_total", panel[3]["targets"][0]["expr"])
        self.assertIn("> 0", panel[3]["targets"][0]["expr"])
        self.assertIn("replica_set", panel[7]["targets"][0]["expr"])
        self.assertIn("voc_model_ready", panel[8]["targets"][0]["expr"])
        self.assertIn("voc_model_container_memory_ratio", panel[12]["targets"][0]["expr"])
        self.assertTrue(panel[14]["targets"][0]["instant"])
        self.assertTrue(panel[7]["targets"][0]["range"])
        self.assertIn("voc_monitor.training_quality", json.dumps(docs["voc-model-guard"]))
        self.assertNotIn("voc_monitor.evaluation", json.dumps(docs["voc-model-guard"]))


if __name__ == "__main__":
    unittest.main()
