"""T15. Run with the same disposable database as test_storage."""
import json
import os
import unittest
from pathlib import Path

from . import test_storage
from evaluation.agent.src.storage.display import preview
from evaluation.agent.tests.test_evaluator import turn
from evaluation.agent.src.versions import RunIdentity, agent_version, environment_version

DOC = json.loads((Path(__file__).resolve().parents[3] /
                  "src/monitoring/grafana/dashboards/agent-evaluation.json").read_text())
PANELS = {p["id"]: p for p in DOC["panels"] + [c for r in DOC["panels"] for c in r.get("panels", [])]}


class DisplayTests(unittest.TestCase):
    def test_redaction(self):
        case = test_storage.load_dataset().cases[0]
        for text in ("비밀번호는 secret", "Bearer token", "someone@example.org"):
            result = turn(1)
            result["final"]["text"] = text
            self.assertEqual(preview(case, result)["final"], "[비공개]")


@unittest.skipUnless(os.getenv("EVALUATION_TEST_DSN"), "requires isolated vip_upgrade_ci")
class Dashboard(unittest.TestCase):
    login = test_storage.StorageTests.login
    setUp = test_storage.StorageTests.setUp

    def seed(self, model="Gemma", misses=1, kind="FULL", tenant="dashboard-test"):
        agent = agent_version(model=model, revision="1", finetuning="BASE",
                              prompts="fixture", code="fixture", inference={"temperature": 0})
        env = environment_version(self.data, tenant=tenant, policies=[{"faq": 2}], search={"k": 5},
                index_revision="1", embedding_revision="1", judge_model="fixture", judge_effort="medium",
                judge_prompt="p", evaluator_code="v", scoring_rules="rules")
        run = RunIdentity(agent, env, "fixture", False)
        key = run.run_id
        partial = kind == "PARTIAL"
        self.store.start(run, self.data, case_id="GD-01" if partial else None)
        for i, case in enumerate(self.data.cases[:1 if partial else 20], 1):
            result = turn(i)
            result["display"] = preview(case, result)
            self.store.record(key, case.case_id, result, 100*i)
            if kind == "INCOMPLETE" and i == 20:
                continue
            scores = {name: dict(status="SCORED", score=int(i > misses), reason="합성 검증")
                      for name in ("decision","first_attempt")}
            self.store.score(key, case.case_id, scores, i > misses)
        self.store.finish(key)
        return agent.identifier, str(key), env.identifier

    def query(self, panel, base, target, **kwargs):
        sql = panel if isinstance(panel, str) else PANELS[panel]["targets"][0]["rawSql"]
        values = dict(env=target[2], baseline_agent=base[0], baseline_run=base[1],
                      target_agent=target[0], target_run=target[1], sample="GD-01", outcome="ALL")
        values.update(kwargs)
        for k, v in values.items():
            sql = sql.replace("${" + k + ":sqlstring}", "'" + v.replace("'", "''") + "'")
        sql = sql.replace("$__timeFrom()", "'2000-01-01'").replace("$__timeTo()", "'2100-01-01'")
        return self.reader.execute(sql).fetchall()

    def test_scope(self):
        base = self.seed(misses=4)
        self.assertIsNone(self.query(9, base, base)[0][-1])
        notice = self.query(19,base,base)[0][0]
        self.assertIn("1건" if len(self.query(12,base,base)) == 1 else "◯",notice)
        target = self.seed()
        self.assertEqual(len(self.query(14,base,target,sample="ALL")),20)
        self.assertEqual(self.query(12,base,target)[1][0],"🔵")
        self.assertEqual(self.query(12,base,target,baseline_run="NONE")[1][0],"◯")
        self.assertEqual(self.query(12,base,target)[0][0],"🟢")
        self.assertEqual(self.query(12,base,target)[0][-4],base[1])
        self.assertEqual(self.query(12,base,target)[1][-4],"NONE")
        self.assertEqual(self.query(10,base,target)[0][-1],"=")
        self.assertEqual(self.query(9,target,base)[0][-1],-15)
        other = self.seed(model="Other",tenant="other")
        self.assertEqual(self.query(10,other,target)[0][1:],("Gemma","Other","≠"))
        self.assertIn("환경이 달라",self.query(19,other,target)[0][0])
        self.assertIsNone(self.query(9,other,target)[0][-1])
        for var in DOC["templating"]["list"]:
            if var["type"] == "query":
                self.query(var["query"], base, target)
        for panel in PANELS.values():
            if panel.get("targets"):
                self.query(panel["id"], base, target)
        self.assertEqual(self.query(9, base, target)[0][1:], ("95% (19/20)","80% (16/20)",15))
        self.assertEqual(self.query(13, base, target)[0][1], "GD-01")
        for code, count in [("ALL",20),("PASS",19),("FAIL",1),("PENDING",0)]:
            rows = self.query(13, base, target, outcome=code)
            self.assertEqual(sum(row[1] is not None for row in rows), count)
            self.assertEqual([row[-1] for row in rows[:4]], ["ALL","PASS","FAIL","PENDING"])
            self.assertEqual([row[-1] for row in rows if (row[0] or "").startswith("●")], [code])
        self.assertEqual(self.query(1, base, target), [(20,)])
        self.assertEqual(self.query(1, base, self.seed(kind="PARTIAL")), [(1,)])
        self.assertTrue(all(v is None for _, v, _ in self.query(14, base, target)))
        for invalid in [self.seed(tenant="other"), self.seed(kind="PARTIAL"), self.seed(kind="INCOMPLETE")]:
            self.assertIsNone(self.query(9, invalid, target)[0][-1])
        self.assertFalse(self.query(9, base, invalid))
        self.assertFalse(self.query(1, base, target, target_run="x' OR '1'='1"))
