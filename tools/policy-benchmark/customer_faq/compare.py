"""Compare paired customer FAQ replays, without access to the live system."""
import argparse
import json
import math
from pathlib import Path
from statistics import mean

from evaluate import check_action, evaluate_batch, matches

HERE = Path(__file__).parent
INDEPENDENT = HERE / "independent.jsonl"
DIALOGUES = HERE / "dialogues.jsonl"
# Indices into the original 150 cases, including two observed regressions.
REPEAT_INDICES = (4, 17, 82, 101, 112, 116, 139, 141)
WIDTHS = (1, 2, 4, 2, 1, 4)


def read_rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def measure(row):
    response = row["response"]
    calls = response["calls"]
    times = (row["embedding_ms"], row["search"]["ms"], response["ms"])
    if not all(math.isfinite(v) and v >= 0 for v in times):
        raise ValueError("지연 시간 누락 또는 음수")
    if not calls or not response["model"]:
        raise ValueError("모델 또는 사용량 누락")
    inp = out = 0
    for _, prompt, generated, _ in calls:
        if not all(type(v) is int and v >= 0 for v in (prompt, generated)):
            raise ValueError("토큰 사용량 오류")
        inp += prompt
        out += generated
    return dict(ms=sum(times), answer_ms=times[-1], input_tokens=inp, output_tokens=out,
                tokens=inp + out)


def summary(values):
    ordered = sorted(values)
    return dict(mean=mean(values), p50=ordered[math.ceil(len(values) * .50) - 1],
                p95=ordered[math.ceil(len(values) * .95) - 1])


def compare(cases, before, after, version_before, version_after):
    if not cases:
        raise ValueError("빈 질문 세트")
    scores = [evaluate_batch(cases, rows, version)
              for rows, version in ((before, version_before), (after, version_after))]
    if len({row["response"]["model"] for row in before + after}) != 1:
        raise ValueError("모델 불일치")
    for a, b in zip(before, after):
        if a["embedding_ms"] != b["embedding_ms"]:
            raise ValueError("동일 질문의 임베딩 측정값을 공유해야 합니다")
    result = {"count": len(cases)}
    for name, rows, grades in zip(("before", "after"), (before, after), scores):
        data = [measure(row) for row in rows]
        result[name] = dict(
            passed=sum(g["passed"] for g in grades),
            grounded=sum(g["grounded"] for g in grades),
            retrieved=sum(bool(g["rank"]) for g in grades),
            eligible=sum(bool(c["ids"]) for c in cases),
            total_tokens=sum(r["tokens"] for r in data),
            **{k: summary([r[k] for r in data]) for k in data[0]},
        )
    for key in ("passed", "grounded"):
        result[key] = dict(
            gained=[i for i, (a, b) in enumerate(zip(*scores), 1) if not a[key] and b[key]],
            lost=[i for i, (a, b) in enumerate(zip(*scores), 1) if a[key] and not b[key]],
        )
    return result


def dialogue_result(case, turns):
    """Only count a completed follow-up after the actual worker requested it."""
    if not 1 <= len(turns) <= 2:
        raise ValueError("대화 길이 오류")
    route = [row["outcome"] for row in turns]
    if any(step not in {"ASK", "ANSWER", "HANDOFF"} for step in route):
        raise ValueError("완료되지 않은 워커 실행")
    if (len(route) == 2) != (route[0] == "ASK"):
        raise ValueError("후속 발화 연결 오류")
    if any(not row["text"].strip() for row in turns):
        raise ValueError("대화 응답 누락")
    text = turns[-1]["text"]
    missing = [k for k in case["req"].split() if not matches(text, k)]
    # The graph returns a decision rather than citation objects. Do not infer
    # citation accuracy or successful account authentication from this check.
    if case["kind"] not in ("조회", "안내"):
        raise ValueError("대화 유형 오류")
    lookup_ok = case["kind"] != "조회" or check_action("조회", text, False, False)
    return dict(route=route, passed=route == ["ASK", "ANSWER"] and not missing and lookup_ok)


def throughput(batches, width):
    """One variant and one width. Each round must cover the same ordered questions."""
    if width not in set(WIDTHS):
        raise ValueError("알 수 없는 동시 요청 수")
    expected = [(turn, offset) for turn, n in enumerate(WIDTHS) if n == width
                for offset in range(0, len(REPEAT_INDICES), width)]
    if [(b["turn"], b["offset"]) for b in batches] != expected:
        raise ValueError("반복 누락 또는 순서 오류")
    latency = []
    wall = 0
    for batch in batches:
        rows, elapsed = batch["rows"], batch["ms"]
        start = batch["offset"]
        if tuple(r["index"] for r in rows) != REPEAT_INDICES[start:start + width]:
            raise ValueError("반복 문항 불일치")
        if not math.isfinite(elapsed) or elapsed <= 0:
            raise ValueError("묶음 소요 시간 오류")
        for row in rows:
            if "error" in row or not 0 < row["ms"] <= elapsed:
                raise ValueError("답변 오류 또는 측정 오류")
            latency.append(row["ms"])
        wall += elapsed
    return dict(count=len(latency), qps=1000 * len(latency) / wall, **summary(latency))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for stage in ("before", "after"):
        parser.add_argument(stage, type=Path)
        parser.add_argument("--version-" + stage, required=True)
    args = parser.parse_args()
    print(json.dumps(compare(read_rows(INDEPENDENT), read_rows(args.before), read_rows(args.after),
                             args.version_before, args.version_after), indent=2))
