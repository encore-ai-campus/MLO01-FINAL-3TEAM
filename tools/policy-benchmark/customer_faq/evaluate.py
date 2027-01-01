"""Customer FAQ answer checks. Never infer correctness from the search rank."""
import json
from pathlib import Path
import re


CASES = Path(__file__).with_name("questions.jsonl")


def normalize(text):
    return re.sub(r"[,\s]", "", text.lower().replace("～", "~"))


def matches(text, alternatives):
    # A short amount must not match a suffix, e.g. 3,000 in 13,000.
    for token in alternatives.split("|"):
        if not token:
            raise ValueError("빈 필수 표현")
        prefix = r"(?<!\d)" if token[0].isdigit() else ""
        if re.search(prefix + re.escape(normalize(token)), normalize(text)):
            return True
    return False


def check_action(kind, text, unavailable, quoted):
    if kind == "보류":
        return unavailable and not quoted
    if unavailable:
        return False
    if kind == "안내":
        return quoted
    if kind == "되묻기":
        return bool(re.search(r"[?？]|알려\s*주|말씀해|확인해\s*주|어떻|언제인가|어디인가", text))
    if kind == "조회":
        auth = re.search(r"인증|본인\s*확인|로그인", text)
        lookup = re.search(r"조회|주문\s*상세|배송\s*정보|내역", text)
        return bool(auth and lookup and not re.search(r"(?:운송장|송장).{0,6}\d{6,}", text))
    raise ValueError(f"알 수 없는 평가 유형 {kind}")


def check_evidence(hits, quotes, allowed_version):
    """Reject a stale version even when it has an identical FAQ title or number."""
    if not allowed_version:
        raise ValueError("게시 버전 누락")
    by_id = {}
    for hit in hits:
        if hit["version_id"] != allowed_version or not hit["section_id"]:
            raise ValueError("고객 게시 범위 밖의 검색 결과")
        by_id[hit["section_id"]] = hit
    for quote in quotes:
        hit = by_id.get(quote["section_id"])
        if not hit or any(quote[k] != hit[k] for k in ("title", "heading_path", "version_no")):
            return False
        excerpt = " ".join(quote["text"].split())
        if not excerpt or excerpt not in " ".join(hit["body_text"].split()):
            return False
    return True


def grade(case, search, response, allowed_version):
    if case["q"] != search["q"] or "error" in response:
        raise ValueError("질문 불일치 또는 추론 실패")
    answer = response["answer"].strip()
    quotes = response["quotes"]
    ids = set(case["ids"])
    hits = search["hits"]
    positions = {}
    for pos, hit in enumerate(hits, 1):
        match = re.search(r"(?:^| › )Q(\d+)\s", hit["heading_path"])
        if not match:
            raise ValueError("FAQ 번호 누락")
        if hit["section_id"] in positions:
            raise ValueError("중복 섹션")
        positions[hit["section_id"]] = (int(match[1]), pos)
    rank = min((n for q, n in positions.values() if q in ids), default=None)
    exact = check_evidence(hits, quotes, allowed_version)
    cited = {positions[x["section_id"]][0] for x in quotes} if exact else set()
    permitted = bool(cited) and cited <= ids
    required = case["req"].split() + case.get("check", "").split()
    missing = [key for key in required if not matches(answer, key)]
    banned = bool(case["ban"] and re.search(case["ban"], normalize(answer)))
    action = check_action(case["kind"], answer, bool(response.get("unavailable")), bool(quotes))
    passed = bool(answer and action and not missing and not banned)
    return dict(rank=rank, citations=sorted(cited), missing=missing, banned=banned, action=action,
                exact=exact, permitted=permitted, passed=passed,
                grounded=passed and exact and (permitted or not quotes))


def evaluate_batch(cases, rows, allowed_version):
    """Check pairing, completeness and publication scope before aggregating."""
    if len(rows) != len(cases) or len({c["q"] for c in cases}) != len(cases):
        raise ValueError("평가 수량 또는 질문 중복 확인 필요")
    return [grade(case, row["search"], row["response"], allowed_version)
            for case, row in zip(cases, rows)]


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="검색과 답변을 질문 순서에 맞춘 JSONL")
    parser.add_argument("--version", required=True, help="시험용 공개 FAQ 버전 ID")
    args = parser.parse_args()
    cases = [json.loads(line) for line in CASES.read_text(encoding="utf-8").splitlines()]
    rows = [json.loads(line) for line in args.input.read_text(encoding="utf-8").splitlines()]
    results = evaluate_batch(cases, rows, args.version)
    for key in ("기존", "확장", "독립"):
        group = [r for r, c in zip(results, cases) if c["group"] == key]
        print(key, len(group), "답변 통과", sum(r["passed"] for r in group),
              "근거 동시 통과", sum(r["grounded"] for r in group))
