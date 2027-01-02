"""Regrade a complete set of stored Agent outputs without running the Agent."""
import json

from evaluation.agent.src.versions import RunIdentity, agent_version, environment_version
from .runner import CheckError, digest, grade, matches, seal
from .services import grading


def regrade(store, source, dataset, services):
    row = store.db.execute("""
        SELECT r.agent_version, a.manifest, r.environment_version, e.manifest,
               r.git_commit_sha, r.dirty, r.selection
        FROM evaluation.evaluation_run r
        JOIN evaluation.agent_version a USING(agent_version)
        JOIN evaluation.environment_version e USING(environment_version)
        WHERE r.run_id=%s AND r.mode='FULL' AND r.status IN ('COMPLETED','INCOMPLETE')
    """, (source,)).fetchone()
    if not row:
        raise CheckError("full stored run required")
    agent_id, config, env_id, env, sha, dirty, selected = row
    agent = agent_version(**config)
    if (agent.identifier != agent_id or "ENV-" + digest(env) != env_id
            or env["dataset"] != dataset.digest or selected != [c.case_id for c in dataset.cases]):
        raise CheckError("source version or dataset")
    rows = store.db.execute("""
        SELECT case_id, snapshot, execution_result FROM evaluation.evaluation_case
        WHERE run_id=%s AND status IN ('SCORED','JUDGE_FAILED')
    """, (source,)).fetchall()
    stored = {cid: (snap, result) for cid, snap, result in rows}
    # Validate the entire batch before sending any case to the Judge.
    results = []
    for case in dataset.cases:
        snap, result = stored.get(case.case_id, (None, None))
        if (snap != case.reference or not result or result.get("status") != "EXECUTED"
                or result.get("input_hash") != seal(snap, result)
                or result.get("invalid") or not matches(result, env, config["model"])):
            raise CheckError("stored judge input")
        fresh = {k: v for k, v in result.items() if k != "judge_attempts"}
        fresh["source_run_id"] = str(source)
        fresh["input_hash"] = seal(snap, fresh)
        results.append(fresh)

    settings = grading()
    environment = environment_version(
        dataset, tenant=env["tenant"], policies=env["policies"], search=env["search"],
        index_revision=env["index_revision"], embedding_revision=env["embedding_revision"],
        **settings)
    required = {q for c in dataset.cases for q in c.reference["policy_reference"]["sections"]}
    services.prepare_retry(json.loads(environment.manifest_json), dataset.policy, required)
    identity = RunIdentity(agent, environment, sha, dirty)
    key = identity.run_id
    store.start(identity, dataset)
    try:
        for case, result in zip(dataset.cases, results):
            store.record(key, case.case_id, result, result["latency_ms"])
            if grade(store, key, case, result, services, env["search"]["k"]):
                return key
        store.finish(key, None if grading() == settings else "INVALID")
    except (Exception, KeyboardInterrupt):
        if not store.db.closed:
            store.finish(key, "ABORTED")
        raise
    return key
