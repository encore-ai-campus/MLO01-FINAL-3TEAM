"""Session-bound counselor retrieval and generation, independent of HTTP transport."""
import logging
import re
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import copy_context
from threading import BoundedSemaphore

from django.conf import settings
from django.db import DatabaseError
from django.utils import timezone

from apps.accounts.services import current_actor
from apps.chat import followup, presentation, repository, trace
from apps.chat.identifiers import mask_identifiers
from apps.rag.counselor import next_question
from apps.semantic import client as semantic
from apps.skills import aws_gpu
from apps.skills.ollama import SkillRoute, skill_request
from apps.skills.policy.agent import combine_answers, needs_review, safe_answer
from apps.skills.policy.catalog import catalog_answer
from apps.skills.policy.planning import MAX_PARTS, TOO_MANY, comparison_peers, plan_question
from config.database import read_snapshot
from config.http import DeskError
from config.timing import Queries, current, policy_stage

from . import answer_scope, context_rules, financial, priority, routing


class CounselorRAG:
    """Use the signed-in staff session. Never accept a caller-selected role or company."""

    def __init__(self, session):
        self._session = session

    def _scope(self, question, continuation=""):
        with read_snapshot() as cursor:
            actor = counselor(self._session, cursor)
        if (not isinstance(question, str) or "\x00" in question
                or not 1 <= len(question.strip()) <= followup.MAX_LENGTH):
            raise DeskError(422, "INVALID_QUESTION", "질문은 1~400자로 입력해 주세요.")
        if not isinstance(continuation, str) or len(continuation) > 8192:
            raise DeskError(422, "INVALID_FOLLOWUP", "이전 질문을 확인해 주세요.")
        salt = followup.scope(actor, self._session)
        question, turn = followup.resolve(question.strip(), continuation, salt)
        # Direct SDK calls and pre-existing signed continuations bypass form cleaning.
        return actor, mask_identifiers(question), turn, salt

    def stream(self, question, *, continuation="", mode="auto"):
        # Authenticate before a streaming response can send the HTTP status.
        actor, question, turn, salt = self._scope(question, continuation)
        if mode == "auto" and settings.VOC_POLICY_ROUTING not in ("shadow", "active", "comparison"):
            mode = routing.legacy_mode(question)
        if mode not in ("auto", "standard", "detailed"):
            raise DeskError(422, "INVALID_MODE", "답변 형식을 확인해 주세요.")
        return traced_answer_events(self._session, actor, question, turn=turn, salt=salt, mode=mode)

    def answer(self, question, *, continuation="", mode="auto"):
        events = self.stream(question, continuation=continuation, mode=mode)
        return next(event["result"] for event in events if "result" in event)

    def retrieve(self, question, *, top_k=6):
        """Return current candidate metadata only, without a generative model call."""
        actor, question, _, _ = self._scope(question)
        if type(top_k) is not int or not 1 <= top_k <= 6:
            raise DeskError(422, "INVALID_LIMIT", "검색 건수는 1~6으로 지정해 주세요.")
        company = actor["company_id"]
        items, _, method = policy_matches(self._session, company, [question], None)[question]
        with read_snapshot() as cursor:
            check_scope(self._session, cursor, company)
            valid = repository.active_ids(cursor, company, [x["section_id"] for x in items], timezone.localdate())
        visible = [x for x in items if str(x["section_id"]) in valid][:top_k]
        fields = {"section_id", "title", "category", "version_no", "effective_from", "heading_path", "source_locator"}
        return {"items": [{k: v for k, v in item.items() if k in fields} for item in visible],
                "candidate_method": method}


def check_scope(session, cursor, company):
    if counselor(session, cursor)["company_id"] != company:
        raise DeskError(409, "POLICY_SCOPE_CHANGED", "조회 권한이 변경되었습니다. 다시 질문해 주세요.")


def counselor(session, cursor):
    actor = current_actor(session, cursor)
    if not actor["can_lookup_policy"]:
        raise DeskError(403, "POLICY_FORBIDDEN", "상담 권한이 필요합니다.")
    return actor


# Worker slots below cover only the extra threads. Count inline requests as
# well, including supplemental searches, when parallel lookup is enabled.
_dense_capacity = BoundedSemaphore(4)


def policy_hits(question, company, versions, *, include_scores=False):
    if not versions:
        return []
    limited = settings.VOC_POLICY_PARALLEL_SEARCH
    if limited:
        with policy_stage("dense_capacity_wait"):
            if not _dense_capacity.acquire(timeout=4):
                return []
    try:
        return semantic.search(question, company, "policy", versions=versions, include_scores=include_scores)
    except semantic.Unavailable:
        return []
    finally:
        if limited:
            _dense_capacity.release()


# Bound background HTTP work per process. Saturated requests retain the
# sequential path instead of queuing extra futures or opening DB connections.
_SEARCH_THREADS = 4
_search_pool = ThreadPoolExecutor(max_workers=_SEARCH_THREADS, thread_name_prefix="policy-vector")
_search_slots = BoundedSemaphore(_SEARCH_THREADS)


def _dense_hits(clauses, company, versions, include_scores):
    return {part: policy_hits(part, company, versions, include_scores=include_scores) for part in clauses}


def _release_search_slot(_future):
    _search_slots.release()


def _start_dense(clauses, company, versions, include_scores):
    # A compound query would hold a snapshot for several full BM25 scans.
    if len(clauses) != 1 or not versions or not _search_slots.acquire(blocking=False):
        return None
    try:
        future = _search_pool.submit(copy_context().run, _dense_hits, clauses, company, versions, include_scores)
    except BaseException:
        _search_slots.release()
        raise
    future.add_done_callback(_release_search_slot)
    return future


def _compound_hits(clauses, company, versions, include_scores):
    """Overlap one extra HTTP search outside both snapshots, never share a DB cursor."""
    if len(clauses) < 2 or not settings.VOC_POLICY_PARALLEL_SEARCH:
        return _dense_hits(clauses, company, versions, include_scores)

    # copy_context alone shares the mutable request counters. Capture the first
    # clause separately and merge its timings only after the HTTP work finishes.
    parent = current.get()
    metrics = Queries(policy={}) if parent and parent.policy is not None else None
    token = current.set(metrics)
    try:
        first = _start_dense(clauses[:1], company, versions, include_scores)
    finally:
        current.reset(token)
    if first is None:
        return _dense_hits(clauses, company, versions, include_scores)
    try:
        remaining = _dense_hits(clauses[1:], company, versions, include_scores)
    finally:
        # Join without masking a simultaneous exception on the request thread.
        wait([first])
        if metrics is not None:
            parent.embedding_traces.extend(metrics.embedding_traces)
            for name, stage in metrics.policy.items():
                dest = parent.policy.setdefault(name, {"calls": 0, "ms": 0})
                dest["calls"] += stage["calls"]
                dest["ms"] = round(dest["ms"] + stage["ms"], 3)
    return {**first.result(), **remaining}


_scope_slots = BoundedSemaphore(2)


def supplement_hits(part, company, candidate, kind, allowed):
    # The primary search populated the tenant-scoped query cache. No DB cursor
    # is held while waiting for an optional filtered vector lookup.
    if not allowed or not _scope_slots.acquire(blocking=False):
        return None
    try:
        vectors = policy_hits(part, company, allowed)
        if vectors:
            return kind, vectors, candidate.branch(kind)
    except semantic.Unavailable:
        return None
    finally:
        _scope_slots.release()


def policy_matches(session, company, clauses, audit):
    # Only HTTP work runs on the worker. Never share a cursor across threads
    # or wait on inference while a read-only transaction is open.
    lexical = {}
    pending = {} if settings.VOC_POLICY_SCOPE_COVERAGE else None
    include_scores = audit is not None
    with read_snapshot() as cursor:
        check_scope(session, cursor, company)
        today = timezone.localdate()
        versions = repository.active_versions(cursor, company, today) if semantic.enabled("policy") else []
        future = _start_dense(clauses, company, versions, include_scores)
        if future is not None:
            with policy_stage("bm25_prefetch"):
                lexical = {part: repository.lexical_chunks(cursor, company, part, today, semantic.MODEL,
                                                           semantic.query_revision(), semantic.SEARCH_GROUP_LIMIT,
                                                           include_scores=include_scores)
                           for part in clauses}

    # Preserve the answer order. Identical subquestions need only one HTTP lookup.
    parts = list(dict.fromkeys(clauses))
    hits = future.result() if future is not None else _compound_hits(parts, company, versions, include_scores)
    with read_snapshot() as cursor:
        check_scope(session, cursor, company)
        today = timezone.localdate()
        if versions and set(versions) != set(repository.active_versions(cursor, company, today)):
            raise DeskError(409, "POLICY_SCOPE_CHANGED", "규정이 변경되었습니다. 다시 질문해 주세요.")
        # Never hold a snapshot while waiting for compound query embeddings.
        # BM25 is useful only for parts with vector candidates.
        if len(parts) > 1 and settings.VOC_POLICY_PARALLEL_SEARCH:
            ranked = [part for part in parts if hits[part]]
            if len(ranked) > 1:
                with policy_stage("bm25_prefetch"):
                    lexical = repository.lexical_batch(cursor, company, ranked, today, semantic.MODEL,
                                                       semantic.query_revision(), semantic.SEARCH_GROUP_LIMIT,
                                                       include_scores=include_scores)
        matches = {
            part: repository.answer_candidates(cursor, company, part, today, hits[part], semantic.MODEL,
                                               semantic.query_revision(), semantic.SEARCH_GROUP_LIMIT,
                                               staff_lexical_hits=lexical.get(part), pending=pending,
                                               audit=audit[part] if audit is not None else None)
            for part in parts
        }
        # Resolve only deficient scopes using this snapshot's authorized versions.
        missing = {kind for _, kind in (pending or {}).values()}
        scopes = {kind: repository.scope_versions(cursor, company, versions, kind) for kind in missing}
    extras = {}
    for part, (candidate, kind) in (pending or {}).items():
        extra = supplement_hits(part, company, candidate, kind, scopes[kind])
        if extra:
            extras[part] = extra
    if extras:
        # A slow lookup must not extend the lifetime of a grant or a publication.
        with read_snapshot() as cursor:
            check_scope(session, cursor, company)
            today = timezone.localdate()
            if set(versions) != set(repository.active_versions(cursor, company, today)):
                raise DeskError(409, "POLICY_SCOPE_CHANGED", "규정이 변경되었습니다. 다시 질문해 주세요.")
            for part, extra in extras.items():
                matches[part] = repository.answer_candidates(
                    cursor, company, part, today, hits[part], semantic.MODEL, semantic.query_revision(),
                    semantic.SEARCH_GROUP_LIMIT, staff_lexical_hits=pending[part][0], supplement=extra,
                    audit=audit[part] if audit is not None else None)
    if settings.VOC_POLICY_RULE_PRIORITY:
        for part, match in matches.items():
            ranked = priority.prioritize(part, match)
            if ranked is not match:
                matches[part] = ranked
                if audit is not None:
                    audit[part]["rule_priority"] = True
    if settings.VOC_POLICY_GROUNDING:
        for part, match in matches.items():
            if len(match[1]) > 1 and not any(map(needs_review, match[1])):
                matches[part] = financial.prioritize_subject(part, match)
    return matches


def trace_result(actor, question, result, audit):
    if "lineage" in actor["restricted_menu_codes"]:
        return result
    try:
        url = trace.save(actor["company_id"], question, result, audit)
    except DatabaseError:
        logging.getLogger(__name__).exception("Policy answer trace could not be saved")
        return result
    return {**result, "trace_url": url} if url else result


def traced_answer_events(session, actor, question, *, turn=0, salt=None, mode="standard"):
    audit = {}
    company = actor["company_id"]
    for event in answer_events(session, company, question, audit=audit, mode=mode, turn=turn):
        if "result" in event:
            latest = current_actor(session)
            if (latest["company_id"] != company or not latest["can_lookup_policy"]
                    or latest["staff_user_id"] != actor["staff_user_id"]):
                raise DeskError(409, "POLICY_SCOPE_CHANGED", "조회 권한이 변경되었습니다. 다시 질문해 주세요.")
            with policy_stage("audit"):
                result = trace_result(latest, question, event["result"], audit)
            if salt:
                result = followup.offer(result, question, turn, salt)
            event = {"result": presentation.for_display(result, latest, question)}
        yield event


def gpu_notice(message):
    return {"result": {"answer": message, "quotes": [], "items": [], "unavailable": True,
                       "method": "unavailable", "candidate_method": "unavailable"}}


def answer_events(session, company, question, *, audit=None, mode="standard", turn=0):
    yield {"stage": "plan"}
    # ASGI may advance each frame in a separate context. Keep the choice on
    # this generator and release the context variable before every yield.
    if aws_gpu.enabled() and not aws_gpu.in_service_hours():
        yield gpu_notice(aws_gpu.HOURS)
        return
    route = SkillRoute()
    with policy_stage("plan"), skill_request(route):
        # A signed follow-up adds facts to one unresolved clause. Splitting
        # those facts into a new question loses the original conditions.
        keep_context = turn > 0 and not re.search(r"[?？]\s*\S|(?:^|\n)\s*\d+[.)]\s+", question)
        if settings.VOC_COUNSELOR_NEXT_QUESTION:
            keep_context = keep_context or next_question.shipment_context(question)
        plan = {question: "policy"} if keep_context else plan_question(question)
    if route.gpu_notice:
        yield gpu_notice(route.gpu_notice)
        return
    parts = list(plan)
    if len(parts) > MAX_PARTS:
        yield {"result": {"answer": TOO_MANY, "quotes": [], "items": [], "method": "clarify", "candidate_method": "clarify"}}
        return
    clauses = [part for part in parts if plan[part] == "policy"]
    if audit is None and mode == "auto":
        audit = {}
    if audit is not None:
        audit.update({part: {} for part in parts})
    yield {"stage": "search"}
    if not clauses:
        with read_snapshot() as cursor:
            check_scope(session, cursor, company)
            titles = repository.active_titles(cursor, company, timezone.localdate())
        inventory = {"answer": catalog_answer(titles), "quotes": [], "items": [], "candidate_method": "catalog"}
        yield {"result": {**combine_answers(dict.fromkeys(parts, inventory)), "items": [],
                          "method": "catalog", "candidate_method": "catalog"}}
        return
    with policy_stage("search"):
        matches = policy_matches(session, company, clauses, audit)
    yield {"stage": "compose"}
    with policy_stage("compose"):
        peers = comparison_peers(question)
        with skill_request(route):
            answers = {}
            for part, (_, sources, _) in matches.items():
                if route.gpu_notice:
                    break
                entry = audit[part] if audit is not None else {}
                selected = mode
                if mode == "auto":
                    with policy_stage("routing"):
                        entry["routing"] = routing.decide(
                            question, sources, entry.get("search", []), strategy=settings.VOC_POLICY_ROUTING,
                            peer=peers.get(part), review=bool(sources and needs_review(sources[0])))
                    if entry.get("rule_priority"):
                        entry["routing"]["reason_codes"].append("RULE_PRIORITY")
                    selected = entry["routing"]["selected_mode"]
                if settings.VOC_POLICY_CONTEXT_RULES and selected == "standard" and not peers.get(part):
                    focused = context_rules.for_generation(part, sources)
                    if focused is not sources and "routing" in entry:
                        reason = "BEFORE_PICKUP" if context_rules.before_pickup(part) else "DUPLICATE_APPROVAL"
                        entry["routing"]["reason_codes"].append(reason)
                    sources = focused
                if (settings.VOC_POLICY_GROUNDING and selected == "standard" and not peers.get(part)
                        and len(sources) > 1 and not any(map(needs_review, sources))):
                    sources = financial.select_case(part, sources)
                focus = None
                if (settings.VOC_POLICY_CONTEXT_RULES and not peers.get(part)
                        and not any(map(needs_review, sources))):
                    focus = answer_scope.select(part, sources)
                prior = None
                if not focus and len(clauses) == 2 and len(answers) == 1:
                    first, answer = next(iter(answers.items()))
                    prior = answer_scope.shared_quote(first, part, answer, peers.get(part))
                result = safe_answer(focus.question if focus else part, [focus.source] if focus else sources,
                                     peer=peers.get(part), detailed=selected == "detailed", prior=prior,
                                     audit=entry if audit is not None else None)
                answers[part] = answer_scope.explain_recipient(result, focus)
    if route.gpu_notice:
        yield gpu_notice(route.gpu_notice)
        return
    methods = {part: method for part, (_, _, method) in matches.items()}
    items = {item["section_id"]: item for candidates, _, _ in matches.values() for item in candidates}
    yield {"stage": "verify"}
    with policy_stage("revalidate"):
        # Recheck every contributing clause after inference. Only the affected part needs a retry.
        with read_snapshot() as cursor:
            check_scope(session, cursor, company)
            today = timezone.localdate()
            valid = repository.active_ids(cursor, company, list(items), today)
            for part, (_, sources, _) in matches.items():
                if any(str(source["section_id"]) not in valid for source in sources):
                    answers[part] = {"answer": "검색한 규정이 변경되었습니다. 이 질문을 다시 검색해 주세요.", "quotes": [], "unavailable": True}
            catalog_parts = set(parts).difference(clauses)
            if catalog_parts:
                inventory = catalog_answer(repository.active_titles(cursor, company, today))
                for part in catalog_parts:
                    answers[part] = {"answer": inventory, "quotes": []}
                    methods[part] = "catalog"
    requested_fields = set()
    for part in parts:
        block = answers[part]
        block["candidate_method"] = methods[part]
        if audit is not None:
            audit[part]["method"] = methods[part]
            if settings.VOC_COUNSELOR_NEXT_QUESTION:
                next_question.attach(block, audit[part], question, requested_fields)
            if "routing" in audit[part]:
                routing.finish(audit[part]["routing"], block)
        if block.get("unavailable") and part in matches:
            block["items"] = [item for item in matches[part][0] if str(item["section_id"]) in valid]
    result = answer_scope.group_repeats(combine_answers({part: answers[part] for part in parts}))
    candidate_method = methods[parts[0]] if len(set(methods.values())) == 1 else "mixed"
    method = "semantic" if candidate_method in {"semantic", "hybrid"} else candidate_method
    yield {"result": {**result, "items": [item for key, item in items.items() if str(key) in valid],
                      "method": method, "candidate_method": candidate_method}}
