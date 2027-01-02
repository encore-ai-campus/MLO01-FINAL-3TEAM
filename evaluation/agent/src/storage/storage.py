"""Transactional evaluation store. Use an idle psycopg 3 connection per runner."""

import json
from hashlib import sha256

from psycopg.types.json import Jsonb

from evaluation.agent.src.versions import canonical


def _digest(value):
    return sha256(canonical(value).encode()).hexdigest()


def _versions(db, run):
    a = json.loads(run.agent.manifest_json)
    e = json.loads(run.environment.manifest_json)
    for version, config, prefix in ((run.agent, a, "AG-"), (run.environment, e, "ENV-")):
        if version.identifier != prefix + _digest(config):
            raise ValueError("version digest mismatch")
    agent = (run.agent.identifier, a["model"], a["finetuning"], _digest(a["prompts"]),
             _digest(a["code"]), Jsonb(a))
    environment = (run.environment.identifier, e["dataset"], e["judge_model"], e["judge_effort"],
                   _digest(e["judge_prompt"]), _digest(e["evaluator_code"]), _digest(e["scoring_rules"]),
                   Jsonb(e["policies"]), Jsonb(e))
    db.execute("""INSERT INTO evaluation.agent_version
        (agent_version,model_name,finetuning_version,prompt_hash,code_hash,manifest)
        VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""", agent)
    db.execute("""INSERT INTO evaluation.environment_version
        (environment_version,dataset_hash,judge_model,judge_reasoning_effort,judge_prompt_hash,
         evaluator_code_hash,scoring_rules_hash,policy_versions,manifest)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""", environment)
    match = db.execute("""SELECT 1 FROM evaluation.agent_version a, evaluation.environment_version e
        WHERE (a.agent_version,a.model_name,a.finetuning_version,a.prompt_hash,a.code_hash,a.manifest)
            = (%s,%s,%s,%s,%s,%s)
        AND (e.environment_version,e.dataset_hash,e.judge_model,e.judge_reasoning_effort,
             e.judge_prompt_hash,e.evaluator_code_hash,e.scoring_rules_hash,e.policy_versions,e.manifest)
            = (%s,%s,%s,%s,%s,%s,%s,%s,%s)""", agent + environment).fetchone()
    if not match:
        raise ValueError("stored version conflict")


class Store:
    def __init__(self, connection):
        if not connection.autocommit or connection.info.transaction_status:
            raise ValueError("use an idle autocommit connection")
        self.db = connection

    def start(self, run, dataset, *, case_id=None, scenario=None):
        if case_id is not None and scenario is not None:
            raise ValueError("select either case or scenario")
        if dataset.digest != json.loads(run.environment.manifest_json)["dataset"]:
            raise ValueError("wrong dataset")
        cases = [c for c in dataset.cases if (case_id is None or c.case_id == case_id)
                 and (scenario is None or c.scenario == scenario)]
        if not cases:
            raise ValueError("empty selection")
        with self.db.transaction():
            _versions(self.db, run)
            self.db.execute("""INSERT INTO evaluation.evaluation_run
                (run_id,agent_version,environment_version,git_commit_sha,dirty,comparable,
                 mode,selection,expected_count) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (run.run_id, run.agent.identifier, run.environment.identifier, run.git_commit_sha,
                 run.dirty, run.agent.comparable and run.environment.comparable,
                 "FULL" if case_id is None and scenario is None else "PARTIAL",
                 Jsonb([c.case_id for c in cases]), len(cases)))
            with self.db.cursor() as cur:
                cur.executemany("""INSERT INTO evaluation.evaluation_case
                    (run_id,case_id,scenario,snapshot) VALUES (%s,%s,%s,%s)""",
                    [(run.run_id, c.case_id, c.scenario, Jsonb(c.reference)) for c in cases])

    def _lock(self, run_id, status):
        if not self.db.execute("""SELECT 1 FROM evaluation.evaluation_run
            WHERE run_id=%s AND status=%s FOR UPDATE""", (run_id, status)).fetchone():
            raise ValueError("invalid run state")

    def record(self, run_id, case_id, result, latency_ms, status="EXECUTED"):
        if status not in {"EXECUTED", "EXECUTION_FAILED", "UNAVAILABLE"}:
            raise ValueError("invalid execution status")
        with self.db.transaction():
            self._lock(run_id, "RUNNING")
            if not self.db.execute("""UPDATE evaluation.evaluation_case
                SET execution_result=%s,latency_ms=%s,status=%s
                WHERE run_id=%s AND case_id=%s AND status='PENDING'""",
                (Jsonb(result), latency_ms, status, run_id, case_id)).rowcount:
                raise ValueError("case not pending")

    def revoke_retry(self, run_id):
        """Approval for the entire run was withdrawn before any retry."""
        with self.db.transaction():
            self._lock(run_id, "INCOMPLETE")
            self.db.execute("""UPDATE evaluation.evaluation_score s
                SET status='UNAVAILABLE', evaluation_reason='DENIED'
                FROM evaluation.evaluation_case c
                WHERE c.run_id=%s AND c.case_result_id=s.case_result_id
                AND c.status='JUDGE_FAILED' AND s.status='JUDGE_FAILED'""", (run_id,))
            self.db.execute("""UPDATE evaluation.evaluation_case SET status='UNAVAILABLE'
                WHERE run_id=%s AND status='JUDGE_FAILED'""", (run_id,))
            self._finish(run_id, "INVALID")

    def claim_retry(self, run_id, case_id):
        with self.db.transaction():
            self._lock(run_id, "INCOMPLETE")
            row = self.db.execute("""UPDATE evaluation.evaluation_case SET status='RETRYING'
                WHERE run_id=%s AND case_id=%s AND status='JUDGE_FAILED'
                RETURNING execution_result""", (run_id, case_id)).fetchone()
            return row[0] if row else None

    def score(self, run_id, case_id, scores, success, *, retry=False, attempts=()):
        if not scores:
            raise ValueError("no scores")
        with self.db.transaction():
            self._lock(run_id, "INCOMPLETE" if retry else "RUNNING")
            row = self.db.execute("""SELECT case_result_id FROM evaluation.evaluation_case
                WHERE run_id=%s AND case_id=%s AND status=%s FOR UPDATE""",
                (run_id, case_id, "RETRYING" if retry else "EXECUTED")).fetchone()
            if not row:
                raise ValueError("invalid case state")
            for name, item in scores.items():
                self.db.execute("""INSERT INTO evaluation.evaluation_score
                    (case_result_id,metric_name,status,score,details,evaluation_reason)
                    VALUES (%s,%s,%s,%s,%s,%s)
                    ON CONFLICT(case_result_id,metric_name) DO UPDATE SET
                    status=excluded.status,score=excluded.score,details=excluded.details,
                    evaluation_reason=excluded.evaluation_reason
                    WHERE evaluation.evaluation_score.status='JUDGE_FAILED'""",
                    (row[0], name, item["status"], item.get("score"), Jsonb(item.get("details", {})),
                     item.get("reason")))
            states = {s for s, in self.db.execute(
                "SELECT status FROM evaluation.evaluation_score WHERE case_result_id=%s", row)}
            status = ("UNAVAILABLE" if "UNAVAILABLE" in states else
                      "JUDGE_FAILED" if "JUDGE_FAILED" in states else "SCORED")
            if (status == "SCORED") != (success is not None) or states == {"NOT_APPLICABLE"}:
                raise ValueError("inconsistent task result")
            self.db.execute("""UPDATE evaluation.evaluation_case SET status=%s,task_success=%s,
                execution_result=jsonb_set(execution_result,'{judge_attempts}',
                    coalesce(execution_result->'judge_attempts','[]'::jsonb) || %s)
                WHERE case_result_id=%s""", (status, success, Jsonb(list(attempts)), row[0]))
            if retry:
                self._finish(run_id, None)

    def _finish(self, run_id, override):
        return self.db.execute("""UPDATE evaluation.evaluation_run r SET finished_at=clock_timestamp(),
            cost_usd=(SELECT CASE WHEN count(*)=count(a->>'cost_usd')
                         THEN coalesce(sum((a->>'cost_usd')::numeric),0) END
                    FROM evaluation.evaluation_case c
                    CROSS JOIN LATERAL jsonb_array_elements(c.execution_result->'judge_attempts') a
                    WHERE c.run_id=r.run_id),
            status=coalesce(%s, CASE WHEN expected_count=(SELECT count(task_success)
                FROM evaluation.evaluation_case c WHERE c.run_id=r.run_id)
                THEN 'COMPLETED' ELSE 'INCOMPLETE' END)
            WHERE run_id=%s RETURNING status""", (override, run_id)).fetchone()[0]

    def finish(self, run_id, override=None):
        if override not in (None, "INVALID", "ABORTED"):
            raise ValueError("invalid terminal state")
        with self.db.transaction():
            self._lock(run_id, "RUNNING")
            return self._finish(run_id, override)
