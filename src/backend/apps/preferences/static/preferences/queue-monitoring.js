(() => {
    const root = document.querySelector("[data-monitoring]");
    if (!root) return;
    const form = root.querySelector("[data-run-form]");
    const label = root.querySelector("[data-progress-label]");
    const progress = root.querySelector("[data-progress]");
    const error = root.querySelector("[data-run-error]");
    const compareSize = root.querySelector("[data-compare-size]");
    const comparison = root.querySelector("[data-comparison]");
    const history = root.querySelector("[data-history]");
    const match = root.querySelector("[data-match]");
    const stageButton = root.querySelector("[data-stage-load]");
    const stageStatus = root.querySelector("[data-stage-status]");
    const stagePanels = root.querySelector("[data-stage-panels]");
    let stageSelection = "";
    let stageRuns = [];
    const number = new Intl.NumberFormat("ko-KR", {maximumFractionDigits: 3});
    const modes = {kafka: "Kafka 사용", postgres: "PostgreSQL 대기열"};
    const states = {queued: "대기", running: "실행 중", done: "완료", failed: "실패", timeout: "시간 초과"};
    let result = {runs: [], latest: {}};
    let busy = false;
    const running = item => ["queued", "running"].includes(item.status);

    function showError(message) {
        error.hidden = !message;
        error.textContent = message || "";
    }

    function fmt(value, unit = "") {
        return value == null ? "—" : number.format(value) + unit;
    }

    function row(values, heading = false) {
        const tr = document.createElement("tr");
        values.forEach((value, index) => {
            const cell = document.createElement(index === 0 && heading ? "th" : "td");
            if (cell.tagName === "TH") cell.scope = "row";
            if (value instanceof Node) cell.append(value);
            else cell.textContent = value;
            tr.append(cell);
        });
        return tr;
    }

    function summaryCell(run) {
        if (!run) return "—";
        const metrics = run.metrics;
        return stack([
            "전체 " + fmt(metrics.elapsed_s, "초") + " · " + fmt(metrics.silver_per_s, "이벤트/초"),
            "PostgreSQL Silver " + fmt(metrics.silver, "건") + " · 전체 P95 " + fmt(metrics.p95_ms, "ms"),
            "검토 " + fmt(metrics.review, "건") + " · 누락 " + fmt(metrics.missing, "건") +
                " · 중복 저장 시도 " + fmt(metrics.duplicates, "건"),
            run.run_id,
        ]);
    }

    function stack(lines) {
        const group = document.createElement("div");
        group.className = "stage-cell";
        for (const [index, line] of lines.entries()) {
            const value = document.createElement(index === 0 ? "strong" : "span");
            value.textContent = line;
            group.append(value);
        }
        return group;
    }

    function compare() {
        const data = result.latest[compareSize.value] || {};
        match.textContent = data.kafka && data.postgres
            ? (data.kafka.metrics.digest === data.postgres.metrics.digest ? "정제 결과 일치" : "정제 결과 불일치")
            : "";
        const selection = [compareSize.value, data.kafka?.run_id, data.postgres?.run_id].join(":");
        if (selection === stageSelection) return;
        stageSelection = selection;
        stageRuns = [data.kafka, data.postgres].filter(Boolean);
        comparison.replaceChildren(row(["전체 요약", summaryCell(data.kafka), summaryCell(data.postgres)], true));
        stagePanels.replaceChildren();
        stageButton.disabled = !stageRuns.length;
        stageStatus.textContent = stageRuns.length ? "선택한 입력 건수의 단계 지표를 열 수 있습니다."
            : "선택한 입력 건수의 완료 실행이 없습니다.";
    }

    const storageLabels = {
        "SQLite 등록": "SQLite 수집 대기열 등록",
        "직접 적재 시작": "PostgreSQL 직접 적재 시작",
        "Bronze·대기열 등록": "PostgreSQL Bronze 저장·정제 대기열 등록",
        "대기열 등록": "PostgreSQL 정제 대기열 등록",
        "정제 결과 등록": "PostgreSQL 대기열에 정제 결과 기록",
        Bronze: "PostgreSQL Bronze",
        Silver: "PostgreSQL Silver",
    };

    function stageCell(stage) {
        if (!stage) return "—";
        const name = stage.name.replace(/SQLite 등록|직접 적재 시작|Bronze·대기열 등록|대기열 등록|정제 결과 등록|Bronze|Silver/g,
                                        label => storageLabels[label]);
        return stack([name, "표본 " + fmt(stage.samples, "건") + " · " + fmt(stage.per_s, "건/초"),
                      "평균 " + fmt(stage.avg_ms, "ms") + " · P95 " + fmt(stage.p95_ms, "ms")]);
    }

    // Each index corresponds to the ordered stages returned by experiment_stages.
    const phases = [
        ["입력 전달", 0, 0], ["Kafka 원문 소비", 1, null],
        ["Bronze 적재", 2, 1], ["Bronze 도달 합계", 3, 2],
        ["정제 작업 전달·선점", 4, 3], ["Flink 결과 생성", 5, 4],
        ["결과 수신", 6, 5], ["Silver 적재", 7, 6], ["정제·저장 합계", 8, 7],
    ];

    stageButton.addEventListener("click", async () => {
        const requested = stageSelection;
        const failures = [];
        const reports = {};
        stageButton.disabled = true;
        stageStatus.textContent = "단계별 저장 기록을 집계하고 있습니다.";
        for (const run of stageRuns) {
            try {
                const response = await fetch(root.dataset.stagesUrl + "?id=" + encodeURIComponent(run.run_id), {cache:"no-store"});
                const payload = await response.json();
                if (!response.ok) throw new Error(payload.error || "단계 지표 조회 실패");
                reports[run.mode] = payload.stages;
            } catch (reason) { failures.push(modes[run.mode] + " · " + reason.message); }
            if (requested !== stageSelection) return;
        }
        stagePanels.replaceChildren(...phases.map(([title, kafka, postgres]) => row([
            title, stageCell(reports.kafka?.[kafka]), stageCell(reports.postgres?.[postgres]),
        ], true)));
        stageStatus.textContent = failures.length ? failures.join(" / ") : "각 행에서 같은 처리 단계의 두 경로를 비교할 수 있습니다.";
        stageButton.disabled = false;
    });

    function render() {
        const run = result.runs[0];
        if (run) {
            const current = run.metrics?.silver || 0;
            const captured = run.metrics?.captured || 0;
            const staging = running(run) && captured < run.count
                ? " · SQLite 등록 " + fmt(captured) + "/" + fmt(run.count) : "";
            const text = modes[run.mode] + " · " + states[run.status] + " · Silver 저장 " + fmt(current) + "/" + fmt(run.count) + staging;
            if (label.textContent !== text) label.textContent = text;
            progress.max = run.count;
            progress.value = current;
        } else {
            label.textContent = "아직 실행 기록이 없습니다.";
        }
        showError(run?.error);
        form.querySelector("button").disabled = busy || result.runs.some(running);
        history.replaceChildren(...result.runs.map(item => row([
            item.run_id, modes[item.mode], fmt(item.count), states[item.status],
            fmt(item.metrics?.silver ?? 0), fmt(item.metrics?.review ?? 0),
            item.error || (item.status === "done" ? "소요 " + fmt(item.metrics.elapsed_s, "초") : "—"),
        ])));
        compare();
    }

    async function request(options) {
        const response = await fetch(root.dataset.url, {cache: "no-store", ...options});
        let data;
        try { data = await response.json(); } catch { throw new Error("로그인 또는 서버 상태를 확인해 주세요."); }
        if (!response.ok) throw new Error(data.error || data.detail?.message || "실험 상태를 불러올 수 없습니다.");
        return data;
    }

    async function poll() {
        try { if (!busy) { result = await request(); if (!busy) render(); } }
        catch (reason) { showError(reason.message); }
        finally { window.setTimeout(poll, 1000); }
    }

    compareSize.addEventListener("change", compare);
    form.addEventListener("submit", async event => {
        event.preventDefault();
        const data = new FormData(form);
        busy = true;
        render();
        try {
            await request({method: "POST", body: data});
            compareSize.value = data.get("count");
            result = await request();
            render();
        } catch (reason) {
            showError(reason.message);
        } finally {
            busy = false;
            form.querySelector("button").disabled = result.runs.some(running);
        }
    });
    poll();
})();
