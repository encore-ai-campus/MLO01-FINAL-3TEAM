const badges = {
  syncing: ["동기화 중", "active"], preparing: ["새 Pod 준비 중", "active"],
  checking: ["검사 중", "active"], paused: ["검증 보류", "active"],
  failed: ["배포 실패", "fail"], rolling_back: ["롤백 중", "fail"],
  rolled_back: ["롤백 완료", "fail"], promoted: ["승격 완료", "pass"],
};
const checkStates = {
  passed: ["통과", "pass"], failed: ["실패", "fail"], running: ["진행 중", "active"],
  waiting: ["대기", ""], skipped: ["미실행", ""], unavailable: ["기록 없음", ""],
};
const metrics = [
  ["http_samples", "HTTP 요청 수", "건", 1],
  ["model_samples", "모델 실행 수", "건", 1],
  ["error_rate", "HTTP 오류율", "%", 100],
  ["http_p95", "HTTP 응답 p95", "ms", 1000],
  ["model_p95", "모델 추론 p95", "ms", 1000],
  ["cpu", "평균 CPU", "%", 100],
  ["memory", "최고 메모리", "%", 100],
];
const rendered = new WeakMap();

function el(tag, content, css) {
  const node = document.createElement(tag);
  if (Array.isArray(content)) node.append(...content);
  else if (content != null) node.textContent = content;
  if (css) node.className = css;
  return node;
}

function label(text, tone = "") {
  return el("span", text, `canary-run-status ${tone}`);
}

function role(name) {
  const tag = el("span", name, "canary-model-role");
  tag.dataset.modelRole = name.toLowerCase();
  return tag;
}

function modelLabels(run) {
  if (run.state === "promoted") {
    const heading = el("tr", [el("td"), el("th", "승격 전"), el("td"), el("th", "승격 후")]);
    const arrow = el("td", "→", "canary-promotion-arrow");
    arrow.rowSpan = 2;
    arrow.setAttribute("aria-hidden", "true");
    const stable = el("tr", [el("th", [role("Stable")]), el("td", run.previous_stable || "—"),
      arrow, el("td", run.stable || "—", "canary-promotion-new")]);
    const candidate = el("tr", [el("th", [role("Canary")]), el("td", run.candidate || run.stable || "—"), el("td", "—")]);
    for (const cell of heading.querySelectorAll("th")) cell.scope = "col";
    for (const row of [stable, candidate]) row.firstChild.scope = "row";
    return el("table", [el("thead", [heading]), el("tbody", [stable, candidate])], "canary-promotion-models");
  }
  const candidate = run.state === "rolled_back" ? "" : run.candidate;
  return el("dl", [el("div", [el("dt", [role("Stable")]), el("dd", run.stable || "—")]),
    el("div", [el("dt", [role("Canary")]), el("dd", candidate || "—")])], "canary-run-models");
}

function gauge(text, segments, completed, kind) {
  const track = el("div", segments.map((state) => el("span", "", state)), "canary-run-segments");
  track.style.setProperty("--segments", segments.length);
  track.setAttribute("role", "progressbar");
  track.setAttribute("aria-label", text);
  track.setAttribute("aria-valuemin", "0");
  track.setAttribute("aria-valuemax", String(segments.length));
  track.setAttribute("aria-valuenow", String(completed));
  return el("div", [el("p", text, "canary-run-muted"), track], `canary-run-gauge ${kind}`);
}

function stageToggle(key, title, status, defaultOpen, opened) {
  const box = el("details", [el("summary", [el("span", title), label(...status)])]);
  box.dataset.checkKey = key;
  box.open = opened.get(key) ?? defaultOpen;
  return box;
}

function metricRows(readings, thresholds) {
  const output = [];
  const fmt = (value, factor, unit) => Number.isFinite(value)
    ? `${(value * factor).toLocaleString("ko", {maximumFractionDigits: unit === "건" ? 0 : 2})}${unit}` : "—";
  for (const [key, name, unit, factor] of metrics) {
    const [stable, candidate] = readings[key] ?? [];
    let bounds = [null, null];
    if (key.endsWith("_samples")) bounds = [thresholds.minSamples, thresholds.minSamples];
    else if (key === "error_rate") bounds = [0.05, thresholds.httpErrorPercent / 100];
    else if (key === "cpu") bounds[1] = thresholds.cpuPercent / 100;
    else if (key === "memory") bounds[1] = thresholds.memoryPercent / 100;
    else if (Number.isFinite(stable)) bounds[1] = stable * thresholds[key === "http_p95" ? "httpP95Ratio" : "modelP95Ratio"];
    const sample = key.endsWith("_samples");
    const failed = (value, bound) => Number.isFinite(value) && Number.isFinite(bound)
      && (sample ? value < bound : value > bound);
    const stableFailed = failed(stable, bounds[0]);
    const candidateFailed = failed(candidate, bounds[1]);
    const bound = Number.isFinite(bounds[1]) ? `${fmt(bounds[1], factor, unit)} ${sample ? "이상" : "이하"}` : "—";
    const header = el("th", name);
    header.scope = "row";
    output.push(el("tr", [header, el("td", fmt(stable, factor, unit), stableFailed ? "failed" : ""),
      el("td", fmt(candidate, factor, unit), candidateFailed ? "failed" : ""),
      el("td", bound, candidateFailed ? "failed" : "")]));
  }
  const headings = ["지표", "Stable", "Canary", "기준"].map((name) => {
    const header = el("th", name);
    header.scope = "col";
    return header;
  });
  return el("div", [el("table", [el("thead", [el("tr", headings)]), el("tbody", output)], "canary-check-metrics")],
    "canary-check-scroll");
}

function stagesView(run, opened) {
  const list = el("section", [el("h3", "트래픽 단계별 검사")], "canary-run-checks");
  for (const [index, stage] of run.stages.entries()) {
    const autoOpen = index === (run.failed_stage ?? run.stage);
    const badge = stage.state === "passed" ? [`${stage.passed}/${stage.check_count} 통과`, "pass"] : checkStates[stage.state];
    const group = stageToggle(`stage-${index}`, `Canary ${stage.weight}%`, badge, autoOpen, opened);
    const rows = el("div", [], "canary-test-list");
    for (const [number, check] of stage.checks.entries()) {
      const item = stageToggle(`check-${index}-${number}`, `검사 ${number + 1}`,
        checkStates[check.state], autoOpen && ["running", "failed"].includes(check.state), opened);
      if (check.reason) item.append(el("p", check.reason, "canary-run-failure"));
      if (check.at) {
        const time = new Date(check.at);
        if (!Number.isNaN(time.valueOf())) item.append(el("p", time.toLocaleString("ko", {timeZone: "Asia/Seoul"}), "canary-run-muted"));
      }
      if (Object.keys(check.metrics).length) item.append(metricRows(check.metrics, run.thresholds));
      else item.append(el("p", check.state === "running" ? "이 검사 구간의 요청을 수집하고 있습니다." : "표시할 측정값이 없습니다.", "canary-run-muted"));
      rows.append(item);
    }
    group.append(rows);
    list.append(group);
  }
  return list;
}

function deploymentFlow(run) {
  const rollback = ["rolling_back", "rolled_back"].includes(run.state);
  const stopped = rollback && !run.pod_failed && run.failed_stage == null;
  const steps = ["Argo CD 동기화", "새 Pod 준비", stopped ? "단계별 검사 중단" : "단계별 검사", "배포 결과"];
  const tones = run.state === "syncing" ? ["current"] : run.state === "preparing" ? ["done", "current"]
    : run.state === "failed" ? ["failed"] : run.state === "promoted" ? ["done", "done", "done", "done"]
    : rollback ? ["done", run.pod_failed ? "failed" : "done", run.pod_failed ? "" : "failed",
      run.state === "rolled_back" ? "reverted" : "current"]
    : ["done", "done", "current"];
  return el("ol", steps.map((name, index) => el("li", name, tones[index])), "canary-run-flow");
}

function outcomeView(run) {
  const rollback = ["rolling_back", "rolled_back"].includes(run.state);
  const stage = run.stages[run.stage];
  const isChecking = ["checking", "paused"].includes(run.state);
  const panel = el("section", [el("h3", run.state === "rolling_back" ? "롤백 진행"
    : run.state === "checking" ? "검사 진행" : badges[run.state][0])],
  `canary-run-panel ${rollback ? "rollback" : run.state === "promoted" ? "promoted" : ""}`);
  const failed = run.stages[run.failed_stage];
  if (failed) {
    const number = failed.checks.findIndex((row) => row.state === "failed") + 1;
    panel.append(el("p", `Canary ${failed.weight}%${number ? ` · 검사 ${number} 실패` : " · 검사 실패"}`));
  } else if (isChecking && stage) {
    const number = Math.min(stage.check_count, stage.passed + 1);
    panel.append(el("p", `Canary ${stage.weight}% · 검사 ${number}/${stage.check_count} ${run.state === "paused" ? "보류" : "진행 중"}`),
      el("p", `전체 ${run.stages.length}단계 중 ${run.stage + 1}단계`, "canary-run-muted"));
  } else if (run.state === "promoted") {
    panel.append(el("p", "새 Stable이 트래픽 100%를 처리합니다."));
  }
  if ((rollback || !isChecking && run.state !== "promoted") && run.reason) panel.append(el("p", run.reason, "canary-run-muted"));
  panel.append(modelLabels(run));
  if (rollback) {
    const progress = run.recovery;
    const done = progress.filter(Boolean).length;
    panel.append(gauge(`${done}/${progress.length} 단계 완료`,
      progress.map((finished) => finished ? "filled" : ""), done, "rollback"), el("ul", [
      ["Stable로 트래픽 복귀", progress[0] ? "완료" : "복귀 중", progress[0]],
      ["Canary Pod 정리", progress[1] ? "완료" : "진행 중", progress[1]],
      ["다음 배포 준비", progress[2] ? "변경 적용 가능" : "대기", progress[2]],
    ].map(([name, state, done]) => el("li", [el("span", name), label(state, done ? "pass" : "active")])), "canary-recovery-steps"));
  } else if (isChecking && stage) {
    const segments = run.stages.map((step, index) => {
      if (index < run.stage || step.state === "passed") return "filled";
      return index === run.stage ? "current" : "";
    });
    const done = segments.filter((segment) => segment === "filled").length;
    panel.append(gauge(`${done}/${segments.length} 트래픽 단계 완료`, segments, done, "checking"));
  }
  return panel;
}

export function renderLatestDeployment(form, data, progress) {
  const body = form.querySelector("[data-latest-deployment]");
  const badge = form.querySelector("[data-deployment-badge]");
  const run = data ?? {state: "idle"};
  const signature = JSON.stringify([run, progress]);
  const previous = rendered.get(body);
  if (previous?.signature === signature) return;
  rendered.set(body, {signature, id: run.id});
  const opened = previous?.id === run.id ? new Map(
    [...body.querySelectorAll("details[data-check-key]")].map((node) => [node.dataset.checkKey, node.open]),
  ) : new Map();
  badge.hidden = !badges[run.state];
  if (badge.hidden) {
    body.replaceChildren(el("p", progress?.message || "최근 배포가 없습니다.", "canary-run-muted"));
    return;
  }
  const [text, tone] = badges[run.state];
  badge.textContent = text;
  badge.className = `canary-run-status ${tone}`;
  body.replaceChildren(deploymentFlow(run), outcomeView({...run, stages: run.stages ?? []}));
  if (run.stages?.length) body.append(stagesView(run, opened));
}
