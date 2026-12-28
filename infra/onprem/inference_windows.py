"""Read-only, rolling seven-day comparison. Never persist events or log lines."""
import argparse
import json
import math
import os
import re
import subprocess
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode

KST = timezone(timedelta(hours=9))
MODELS = {"sentiment", "category", "embedding"}
TRACE = re.compile(r"\btrace_id=([0-9a-f-]{36}) kind=(sentiment|category|embedding) backend=(aws_gpu|intel)\b")
SERVICES = (("voc-live-ml", "voc-live-classification-klue-v1"), ("voc-embedding", "embedding-api"))
QUERY = """
BEGIN READ ONLY;
SET LOCAL statement_timeout = '8s';
WITH tickets AS (
  SELECT t.company_id, b.event_id, b.received_at, t.embedding IS NOT NULL AS has_vector
  FROM public.ticket t JOIN voc.bronze_message b ON b.event_id=t.source_event_id
  WHERE b.received_at >= to_timestamp(%(begin)d) AND b.received_at < to_timestamp(%(end)d)
), first_jobs AS (
  SELECT DISTINCT ON (t.company_id,t.event_id,o.analysis_kind)
         t.*,o.analysis_kind, o.queued_at,
         CASE WHEN o.analysis_kind='embedding' AND t.has_vector THEN o.published_at
              WHEN j.state='succeeded' AND j.applied THEN j.finished_at END AS done,
         o.body_version, o.preprocess_version
  FROM tickets t
  LEFT JOIN voc.ticket_analysis_outbox o USING(company_id,event_id)
  LEFT JOIN voc.classification_job j USING(company_id,event_id,analysis_kind,body_version,preprocess_version)
  ORDER BY t.company_id,t.event_id,o.analysis_kind,o.queued_at,o.body_version,o.preprocess_version
)
SELECT event_id, extract(epoch FROM received_at), count(analysis_kind),
       CASE WHEN count(done)=3 AND count(DISTINCT (body_version,preprocess_version))=1
                  AND min(done)>=received_at AND max(done)<to_timestamp(%(end)d)
            THEN round(1000*extract(epoch FROM (max(done)-received_at)),2) END
FROM first_jobs GROUP BY company_id,event_id,received_at;
ROLLBACK;
"""


def read(*args, cwd=None):
    result = subprocess.run(args, cwd=cwd, timeout=45, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError("read failed")
    return result.stdout


def web_samples(series):
    """Deduplicate repeated scrapes by collector time, even for equal TTFBs."""
    data = {}
    for item in series:
        name = item["metric"]["__name__"]
        if name in data:
            raise ValueError("ambiguous latency target")
        data[name] = dict(item["values"])
    status = data["vip_latency_http_success"]
    ttfb = data.get("vip_latency_first_byte_seconds", {})
    samples = {}
    for scrape, when in data["vip_latency_sample_seconds"].items():
        stamp = float(when)
        if scrape not in status or not 0 <= scrape - stamp < 75:
            continue
        value = float(ttfb.get(scrape, "nan"))
        ok = float(status[scrape]) == 1 and math.isfinite(value) and value > 0
        samples[stamp] = 1000 * value if ok else None
    return sorted(samples.items())


def prometheus(folder, api, params):
    url = "http://127.0.0.1:9090/api/v1/" + api + "?" + urlencode(params)
    doc = json.loads(read("docker", "compose", "exec", "-T", "prometheus", "wget",
                          "-qO-", url, cwd=folder))
    return doc["data"]["result"]


def get_web(folder, end):
    selector = '{job="vip-latency",__name__=~"vip_latency_(first_byte_seconds|sample_seconds|http_success)",route=~"login|"}[7d]'
    return web_samples(prometheus(folder, "query", {"query": selector, "time": end}))


def cpu_table(folder, cutoff, end):
    # Use complete, aligned 5-minute windows and require >= 15 of 20 expected samples.
    first = ((max(cutoff, end - 7*86400) + 299) // 300 + 1) * 300
    if first > end:
        return []
    records = defaultdict(dict)
    for key in ("cpu_pressure_some_avg10_percent", "schedstat_wait_seconds_per_second"):
        series = 'vip_' + key + '{job="fleet"}[5m]'
        query = f"avg_over_time({series}) and (count_over_time({series}) >= 15)"
        for item in prometheus(folder, "query_range", {"query": query, "start": first,
                                                        "end": end, "step": 300}):
            node = item["metric"]["node"]
            if not re.fullmatch("vip-(k3s|db)-0[123]", node):
                continue
            for ts, number in item["values"]:
                if math.isfinite(float(number)):
                    records[node, ts][key] = float(number)
    groups = defaultdict(list)
    for (node, ts), pair in records.items():
        if len(pair) == 2:
            groups[node, window(ts-1)].append((pair["cpu_pressure_some_avg10_percent"],
                                                pair["schedstat_wait_seconds_per_second"]*1000))
    lines = ["", "## 배포 후 VM별 CPU 대기", "",
             "각 칸은 5분 구간 수 · 평균 PSI(%) · 초당 누적 대기(ms)다. 지표별 15표본 이상인 구간만 사용한다. "
             "PSI는 Linux some avg10의 평균이며 누적 대기는 여러 vCPU에서 동시에 발생할 수 있다.", "",
             "| VM | GPU 예약 | 예약 외 |", "|---|---:|---:|"]
    for role in ("k3s", "db"):
        for i in (1, 2, 3):
            node = f"vip-{role}-0{i}"
            cells = []
            for period in ("GPU 예약", "예약 외"):
                pairs = groups[node, period]
                cells.append(" · ".join([str(len(pairs))] + [
                    f"{sum(vals) / len(vals):.2f}" for vals in zip(*pairs)
                ]) if pairs else "—")
            lines.append(f"| {node} | {cells[0]} | {cells[1]} |")
    return lines


def get_routes(admin):
    traces = defaultdict(lambda: defaultdict(set))
    unavailable = 0
    for namespace, deploy in SERVICES:
        try:
            lines = read(admin, "k", "-n", namespace, "logs", "deploy/"+deploy,
                         "--all-pods=true", "--since=168h", "--tail=10000").splitlines()
        except (RuntimeError, subprocess.TimeoutExpired):
            unavailable += 1
            continue
        for line in lines:
            if match := TRACE.search(line):
                event, kind, backend = match.groups()
                traces[event][kind].add(backend)
    return traces, unavailable


def route(found):
    if set(found) != MODELS:
        return "미확인"
    backends = set().union(*found.values())
    return {frozenset(["aws_gpu"]): "AWS", frozenset(["intel"]): "Intel"}.get(
        frozenset(backends), "혼합")


def window(ts):
    dt = datetime.fromtimestamp(ts, KST)
    # Historical samples must keep their original schedule.
    if dt < datetime(2026, 12, 28, tzinfo=KST):
        return "GPU 예약" if dt.weekday() < 5 and 13 <= dt.hour < 18 else "예약 외"
    return "GPU 예약" if 9 <= dt.hour < 18 else "예약 외"


def fmt(values, p95=False):
    if not values or (p95 and len(values) < 20):
        return "—"
    val = sorted(values)[math.ceil(len(values)*.95)-1] if p95 else median(values)
    return f"{val:,.2f}"


def summarize(web, rows, traces, begin, end):
    samples, tickets, routes = defaultdict(list), defaultdict(list), defaultdict(list)
    for when, value in web:
        if begin <= when < end:
            samples[window(when)].append(value)
    for line in rows.splitlines():
        key, when, count, duration = line.split("|")
        stamp = float(when)
        if not begin <= stamp < end:
            continue
        value = float(duration) if duration and int(count) == 3 else None
        tickets[window(stamp)].append(value)
        if value is not None:
            routes[route(traces.get(key, {}))].append(value)
    lines = []
    for name in ("GPU 예약", "예약 외"):
        probes = [v for v in samples[name] if v is not None]
        done = [v for v in tickets[name] if v is not None]
        lines.append(f"| {name} | {len(probes)}/{len(samples[name])} | {fmt(probes)} | "
                     f"{fmt(probes, True)} | {len(done)}/{len(tickets[name])} | {fmt(done)} | {fmt(done, True)} |")
    lines += ["", "세 모델의 성공 로그가 모두 연결된 티켓을 실행 경로별로 집계했다.", "",
              "| 실행 경로 | 건수 | 티켓 중앙값 | 티켓 P95 |", "|---|---:|---:|---:|"]
    for name in ("AWS", "Intel", "혼합", "미확인"):
        values = routes[name]
        lines.append(f"| {name} | {len(values)} | {fmt(values)} | {fmt(values, True)} |")
    return lines


def kst(ts):
    return datetime.fromtimestamp(ts, KST).strftime("%Y-%m-%d %H:%M")


def render(web, rows, traces, unavailable, cutoff, end, cpu=()):
    begin = end - 7*86400
    if not web or end-web[-1][0] > 180:
        raise ValueError("login samples stale")
    lines = ["# V.I.P 운영 시간대별 성능", "",
             f"**{kst(end)} KST 갱신** · 최근 7일 · 단위 ms · 배포 기준 {kst(cutoff)} KST",
             "", f"로그인 관측 범위는 {kst(web[0][0])}부터 {kst(web[-1][0])}까지다. "
             f"모델 서비스 로그 조회 실패는 {unavailable}곳이다.", "",
             "한국 시간 2026-12-28부터 매일 09시 이상 18시 미만을 GPU 예약으로 구분했다. 이전 기록은 평일 13~18시 기준이다. 준비 지연이나 CPU 대체가 가능하므로 시간대만으로 실행 장치를 판정하지 않는다."]
    for title, left, right in [("배포 이후", max(cutoff, begin), end),
                               ("배포 이전 참고", begin, min(cutoff, end))]:
        if left >= right:
            continue
        lines += ["", f"## {title}", "", "| 접수 시간대 | 웹 성공/관측 | 웹 중앙값 | 웹 P95 | 티켓 완료/접수 | 티켓 중앙값 | 티켓 P95 |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        lines += summarize(web, rows, traces, left, right)
    lines.extend(cpu)
    lines += ["", "## 집계 기준", "",
              "- 웹은 30초 간격으로 수집한 로그인 첫 바이트 응답이다. 수집 시각이 같은 표본은 한 번만 세며 실패는 지연 계산에서 뺀다. 수집 공백은 분모에 넣지 않는다.",
              "- 티켓은 Bronze 접수부터 감성·카테고리 반영과 임베딩 발행 중 마지막 시점까지다. 최초 작업의 본문·전처리 버전이 같고 세 결과가 있어야 완료로 집계한다. 수동 분류와 진행 중인 건 등은 분모에만 포함될 수 있다.",
              "- 운영 경로로 접수한 검증 문의도 포함한다. 각 모델의 성공 로그를 공통 ID로 대조한다. 로그 교체, 보존 한도, 추적 기능 배포 전 누락은 미확인으로 남는다.",
              "- 중앙값은 한 건부터 표시한다. P95는 20건 이상에서 오름차순 95% 지점의 올림 순번으로 계산한다. 표본이 부족하면 —로 표시한다.",
              "- 웹과 티켓의 표본은 서로 독립적이며 시간대별 부하와 요청 구성이 다르다. 이 표만으로 GPU의 인과 효과를 계산하지 않는다.", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--compose-dir", required=True, type=Path)
    parser.add_argument("--admin", required=True)
    parser.add_argument("--cutover", required=True, type=datetime.fromisoformat)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.cutover.tzinfo is None:
        parser.error("include cutover UTC offset")
    end = int(datetime.now(KST).timestamp())
    web = get_web(args.compose_dir, end)
    rows = read(args.admin, "db", "-qAtc", QUERY % {"begin": end-7*86400, "end": end})
    traces, missing = get_routes(args.admin)
    cutoff = int(args.cutover.timestamp())
    cpu = cpu_table(args.compose_dir, cutoff, end)
    content = render(web, rows, traces, missing, cutoff, end, cpu)
    with NamedTemporaryFile(mode="w", dir=args.output.parent, delete=False, encoding="utf-8") as f:
        f.write(content)
    os.replace(f.name, args.output)


if __name__ == "__main__":
    main()
