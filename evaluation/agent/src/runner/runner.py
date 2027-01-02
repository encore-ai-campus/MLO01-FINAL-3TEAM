"""Sequential runs. Persist each turn before judging it; never recollect on retry."""
import json
from datetime import datetime, timezone
from hashlib import sha256
from time import monotonic

from evaluation.agent.src.dataset import PolicyReference, parse_case
from evaluation.agent.src.storage.display import preview
from evaluation.agent.src.evaluator.evaluator import Report, evaluate, summarize
from evaluation.agent.src.versions import canonical


class CheckError(Exception):
    """Only static diagnostic labels may reach the CLI."""


class Revoked(CheckError):
    """Explicit withdrawal disallows further recovery."""


def digest(value):
    return sha256(canonical(value).encode()).hexdigest()


def seal(snapshot, result):
    return digest([snapshot, {k: v for k, v in result.items() if k not in ("judge_attempts", "input_hash")}])


def matches(result, manifest, model):
    versions = {(p["document_id"], p["version_id"]) for p in manifest["policies"]}
    return (all(not s.get("model") or s["model"] == model for s in result.get("steps", []))
            and all(h.get("company_id") == manifest["tenant"] and
                    (h.get("document_id"), h.get("version_id")) in versions
                    for part in result.get("retrieval", []) for h in part.get("hits", [])))


def grade(store, key, case, result, services, k, retry=False):
    report = evaluate(case, result, services.judge, k=k)
    for attempt in report.attempts:
        attempt["cost_usd"] = services.price(attempt)
    with store.db.transaction():
        store.score(key, case.case_id, **report.storage(), retry=retry)
        if report.invalid:
            store._finish(key, "INVALID")
    return report.invalid


def run(store, dataset, services, *, case_id=None, scenario=None):
    identity = services.identity(dataset)
    key = identity.run_id
    env = json.loads(identity.environment.manifest_json)
    model = json.loads(identity.agent.manifest_json)["model"]
    store.start(identity, dataset, case_id=case_id, scenario=scenario)
    try:
        for case in dataset.cases:
            if case_id and case_id != case.case_id or scenario and scenario != case.scenario:
                continue
            started = monotonic()
            try:
                result = services.collect(case.agent_input, policy=services.policy, now=datetime.now(timezone.utc))
            except Exception as exc:
                result = dict(status="EXECUTION_FAILED", error=type(exc).__name__,
                              latency_ms=round((monotonic()-started)*1000))
            if result.get("invalid") or not matches(result, env, model):
                store.record(key, case.case_id, {"error": "SOURCE_CHANGED"}, result["latency_ms"], "UNAVAILABLE")
                store.finish(key, "INVALID")
                return key
            result["display"] = preview(case, result)
            result["input_hash"] = seal(case.reference, result)
            store.record(key, case.case_id, result, result["latency_ms"], result["status"])
            if result["status"] == "EXECUTED" and grade(store, key, case, result, services, env["search"]["k"]):
                return key
        try:
            fresh = services.identity(dataset)
        except CheckError:
            store.finish(key, "INVALID")
            return key
        store.finish(key, None if identity.unchanged(fresh.agent, fresh.environment) else "INVALID")
    except (Exception, KeyboardInterrupt):
        if not store.db.closed:
            store.finish(key, "ABORTED")
        raise
    return key


def retry(store, key, services):
    row = store.db.execute("""SELECT r.status, r.environment_version, e.manifest
        FROM evaluation.evaluation_run r JOIN evaluation.environment_version e USING(environment_version)
        WHERE r.run_id=%s""", (key,)).fetchone()
    if not row or row[0] not in ("INCOMPLETE", "COMPLETED"):
        raise CheckError("retry run state")
    pending = store.db.execute("""SELECT case_id,snapshot,execution_result FROM evaluation.evaluation_case
        WHERE run_id=%s AND status='JUDGE_FAILED' ORDER BY case_id""", (key,)).fetchall()
    if not pending:
        return key
    status, version, env = row
    if status != "INCOMPLETE" or "ENV-" + digest(env) != version:
        raise CheckError("stored environment")
    for case_id, snapshot, result in pending:
        if (not result or case_id != snapshot.get("case_id") or
                result.get("input_hash") != seal(snapshot, result)):
            raise CheckError("stored judge input")
        parse_case(snapshot)
    refs = [snapshot["policy_reference"] for _, snapshot, _ in pending]
    policies = {PolicyReference.parse(ref) for ref in refs}
    if len(policies) != 1:
        raise CheckError("mixed stored FAQ references")
    try:
        services.prepare_retry(env, policies.pop(), {q for ref in refs for q in ref["sections"]})
    except Revoked:
        store.revoke_retry(key)
        return key
    for case_id, snapshot, original in pending:
        result = store.claim_retry(key, case_id)
        if result is None:
            continue
        if result.get("input_hash") != original["input_hash"] or seal(snapshot, result) != original["input_hash"]:
            raise CheckError("changed judge input")
        if grade(store, key, parse_case(snapshot), result, services, env["search"]["k"], retry=True):
            break
    return key


def summary(db, key):
    mode, status, count, cost = db.execute("""SELECT mode,status,expected_count,cost_usd
        FROM evaluation.evaluation_run WHERE run_id=%s""", (key,)).fetchone()
    rows = db.execute("""SELECT case_id,c.status,snapshot->'expected'->>'final_action',
        execution_result->'final'->>'action',latency_ms,metric_name,s.status,s.score
        FROM evaluation.evaluation_case c LEFT JOIN evaluation.evaluation_score s USING(case_result_id)
        WHERE run_id=%s ORDER BY case_id""", (key,))
    reports, pending = {}, []
    for cid, state, wanted, action, ms, name, metric_status, score in rows:
        if cid not in reports:
            if state != "SCORED":
                pending.append(cid)
            reports[cid] = Report({}, None, [], False, None if action is None else action == "HANDOFF", wanted == "HANDOFF", ms)
        if name == "task_verdict":
            reports[cid].success = bool(score) if score is not None else None
        elif name:
            reports[cid].scores[name] = dict(status=metric_status, score=float(score) if score is not None else None)
    return dict(run_id=str(key), mode=mode, status=status, selected=count,
                cost_usd=str(cost) if cost is not None else None,
                failed=[cid for cid, r in reports.items() if r.success is False],
                unscored=pending, **summarize(reports))
