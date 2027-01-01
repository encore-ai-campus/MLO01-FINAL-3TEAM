"""Read and persist the sources used by a completed policy answer."""
import json
import math
import re
from urllib.parse import urlencode

from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.urls import reverse
from django.utils import timezone

from config.database import fetch_rows
from .original_column import original_column

AVAILABLE = """
    FROM knowledge.answer_trace r
    WHERE r.company_id=%s AND NOT EXISTS (
        SELECT 1 FROM unnest(r.version_ids) version(id)
        WHERE NOT EXISTS (
            SELECT 1 FROM knowledge.document_version v
            WHERE v.company_id=r.company_id AND v.version_id=version.id AND v.published_at IS NOT NULL
        )
    )
"""
STAGES = (
    ("answer", "최종 답변"),
    ("citations", "최종 인용 조항"),
    ("generation", "생성에 전달된 조항"),
    ("search", "검색 청크"),
    ("parsed", "파싱 결과"),
    ("original", "원본 문서"),
)
METHODS = {"hybrid": "벡터 + BM25 검색", "semantic": "벡터 검색", "keyword": "키워드 검색",
           "selected": "직접 선택한 조항", "catalog": "규정 목록 조회", "clarify": "추가 질문 필요", "mixed": "항목별 검색 방식 혼합"}


def save(company, question, result, parts):
    version_ids = list(dict.fromkeys(row["version_id"] for part in parts.values() for row in part.get("parsed", [])))
    payload = {"question": question, "answer": result["answer"], "citations": result["quotes"],
               "method": result.get("candidate_method"), "parts": parts}
    with transaction.atomic(), connection.cursor() as cursor:
        if version_ids:
            cursor.execute("""
                SELECT version_id FROM knowledge.document_version
                WHERE company_id=%s AND version_id=ANY(%s::uuid[]) AND published_at IS NOT NULL
                ORDER BY version_id FOR KEY SHARE
            """, (company, version_ids))
            if cursor.rowcount != len(version_ids):
                return None
        cursor.execute("""
            INSERT INTO knowledge.answer_trace(company_id, version_ids, payload)
            VALUES (%s, %s::uuid[], %s::jsonb) RETURNING run_id
        """, (company, version_ids, json.dumps(payload, cls=DjangoJSONEncoder, ensure_ascii=False)))
        run = cursor.fetchone()[0]
    return reverse("preferences:lineage") + "?" + urlencode({
        "view": "flow", "target": "ai", "kind": "policy", "execution": run,
    })


RUN_PAGE_SIZE = 10


def search_runs(cursor, company, *, question="", day=None, page=1):
    conditions = []
    params = [company]
    if question:
        conditions.append(" AND strpos(lower(r.payload ->> 'question'), lower(%s)) > 0")
        params.append(question)
    if day:
        conditions.append(" AND (r.created_at AT TIME ZONE %s)::date = %s")
        params.extend((timezone.get_current_timezone_name(), day))
    cursor.execute("SELECT r.run_id, r.created_at, r.payload ->> 'question' AS question" + AVAILABLE
                   + "".join(conditions) + " ORDER BY r.created_at DESC, r.run_id DESC LIMIT %s OFFSET %s",
                   (*params, RUN_PAGE_SIZE + 1, (page - 1) * RUN_PAGE_SIZE))
    rows = fetch_rows(cursor)
    return rows[:RUN_PAGE_SIZE], len(rows) > RUN_PAGE_SIZE


def get(cursor, company, execution):
    cursor.execute("SELECT run_id, created_at, payload::text" + AVAILABLE + " AND r.run_id=%s", (company, execution))
    row = cursor.fetchone()
    if not row:
        return None
    run_id, created_at, payload = row
    return {"id": run_id, "created_at": created_at, **json.loads(payload)}


def original(cursor, company, execution, version):
    cursor.execute(f"""
        SELECT v.original_name, v.source_format, v.{original_column(cursor)}
        FROM knowledge.answer_trace r
        JOIN knowledge.document_version v ON v.company_id=r.company_id AND v.version_id=ANY(r.version_ids)
        WHERE r.company_id=%s AND r.run_id=%s AND v.version_id=%s AND v.published_at IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM unnest(r.version_ids) ref(id)
              WHERE NOT EXISTS (
                  SELECT 1 FROM knowledge.document_version source
                  WHERE source.company_id=r.company_id AND source.version_id=ref.id
                    AND source.published_at IS NOT NULL
              )
          )
    """, (company, execution, version))
    return cursor.fetchone()


ROUTE_MODES = {"auto": "자동", "standard": "일반", "detailed": "상세",
               "clarify": "추가 질문", "abstain": "답변 보류"}
ROUTE_REASONS = {
    "CUSTOMER_CHECK": "답변과 함께 고객에게 확인할 질문을 제안함",
    "DUPLICATE_APPROVAL": "승인 상태와 주문 연결을 함께 확인하는 조항으로 한정",
    "BEFORE_PICKUP": "첫 집하 전 조항으로 답변 근거 한정",
    "RULE_PRIORITY": "개별 계산 사례보다 일반 규정 우선",
    "UNSUPPORTED_TARGET": "질문에서 요구한 항목을 근거에서 확인할 수 없음",
    "NO_EVIDENCE": "적용 가능한 근거가 없음",
    "NEEDS_CONDITION": "적용 조건 확인 필요",
    "EXPLICIT_DETAIL": "상세 설명 요청",
    "COMPARISON": "두 대상 비교",
    "SINGLE_RULE": "별도의 상세 설명 조건이 감지되지 않음",
    "MULTIPLE_EVIDENCE": "두 검색 방식에서 여러 후보 조항이 겹침",
    "SEARCH_DISAGREEMENT": "벡터와 BM25의 1위 조항이 다름",
    "COMPLEMENTARY_TERMS": "상위 두 근거가 질문의 서로 다른 표현을 보완함",
    "LIMITED_EXTRA_TERMS": "추가 조항에서 새롭게 일치하는 질문 표현이 적음",
    "FALLBACK": "두 검색 결과를 비교할 수 없어 기존 방식을 사용함",
    "REVIEW_REQUIRED": "원문 검토 필요",
    "WORKED_CASES": "사례의 날짜·금액이 섞일 수 있어 일반 방식 유지",
    "EXCEPTION": "최상위 조항에 예외 조건이 있음",
}


def _routing_view(route):
    """Display known labels only. Older traces have no routing metadata."""
    if not isinstance(route, dict) or not route:
        return None
    codes = route.get("reason_codes")
    if not isinstance(codes, list):
        codes = []

    def label(mapping, field, default="기록 없음"):
        key = route.get(field)
        return mapping.get(key, default) if isinstance(key, str) else default

    return {
        "strategy": label({"shadow": "비교 기록", "active": "운영 적용", "comparison": "비교 질문만 적용"}, "strategy"),
        "requested": label(ROUTE_MODES, "requested_mode"),
        "selected": label(ROUTE_MODES, "selected_mode"),
        "recommended": label(ROUTE_MODES, "recommended_mode"),
        "outcome": label({"answered": "답변 완료", "answered_with_followup": "답변 완료 · 추가 확인",
                          "clarify": "추가 질문", "abstain": "답변 보류"}, "outcome", None),
        "reasons": [ROUTE_REASONS[c] for c in codes if isinstance(c, str) and c in ROUTE_REASONS],
    }


ROUTING_RUN_LIMIT = 50


def routing_history(cursor, company):
    """Inspect a bounded window of authorized answers without loading question text."""
    cursor.execute("""
        SELECT r.run_id, r.created_at, jsonb_path_query_array(r.payload, '$.parts.*.routing')::text
    """ + AVAILABLE + " ORDER BY r.created_at DESC, r.run_id DESC LIMIT %s", (company, ROUTING_RUN_LIMIT))
    decisions = []
    runs = cursor.fetchall()
    for execution, when, routes in runs:
        for route in json.loads(routes):
            labels = _routing_view(route)
            if (not labels or route.get("requested_mode") != "auto" or route.get("strategy") not in ("active", "shadow", "comparison")
                    or route.get("selected_mode") not in ("standard", "detailed")
                    or route.get("recommended_mode") not in ("standard", "detailed", "clarify", "abstain")):
                continue
            metrics = {}
            for key in ("top1_score", "score_gap", "rank_agreement", "latency_ms", "section_count", "document_count"):
                value = route.get(key)
                if type(value) in (float, int) and abs(value) < 1e9 and math.isfinite(value):
                    metrics[key] = value
            decisions.append({
                **labels, **metrics, "when": when, "execution": str(execution),
                "different": labels["selected"] != labels["recommended"],
            })
    return {
        "run_count": len(runs), "run_limit": ROUTING_RUN_LIMIT, "decisions": decisions,
        "auto_runs": len({d["execution"] for d in decisions}),
        "different": sum(d["different"] for d in decisions),
        "detailed": sum(d["selected"] == ROUTE_MODES["detailed"] for d in decisions),
        "answered": sum(d["outcome"] in {"답변 완료", "답변 완료 · 추가 확인"} for d in decisions),
    }


def prepare(run):
    run["method_label"] = METHODS.get(run.get("method"))
    for part in run["parts"].values():
        part["method_label"] = METHODS.get(part.get("method"))
        part["routing_view"] = _routing_view(part.get("routing"))
        parsed = {row["section_id"]: row for row in part.get("parsed", [])}
        for hit in part.get("search", []):
            if hit.get("hit_span") and (section := parsed.get(hit["section_id"])):
                _, _, first, last = hit["hit_span"]
                positions = section["source_positions"]
                if 1 <= first <= last <= len(positions):
                    hit["position"] = " ~ ".join(dict.fromkeys((positions[first-1], positions[last-1])))
        for row in parsed.values():
            pages = dict.fromkeys(int(match[1]) for location in [row["source_locator"], *row["source_positions"]]
                                  if (match := re.match(r"^(\d+)쪽", location)))
            row["pages"] = list(pages)
            row["original_url"] = reverse("policy:trace_original", args=[run["id"], row["version_id"]])
