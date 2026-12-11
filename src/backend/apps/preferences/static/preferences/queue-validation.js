(() => {
    const root = document.querySelector("[data-validation]");
    const form = root.querySelector("[data-validation-form]");
    const status = root.querySelector("[data-validation-status]");
    const error = root.querySelector("[data-validation-error]");
    const number = new Intl.NumberFormat("ko-KR", {maximumFractionDigits: 2});
    const isChannel = root.dataset.validation === "channel";
    let ident = new URL(location.href).searchParams.get("id") || "";
    let submitting = false;
    let channelRecord;

    function showError(message) {
        error.textContent = message || "";
        error.hidden = !message;
    }
    function selectRun(id) {
        ident = id;
        const url = new URL(location.href);
        if (id) url.searchParams.set("id", id); else url.searchParams.delete("id");
        history.replaceState(null, "", url);
    }
    function set(selector, value) {
        root.querySelector(selector).textContent = value;
    }
    function table(selector, rows) {
        const body = root.querySelector(selector);
        body.replaceChildren(...rows.map(values => {
            const row = document.createElement("tr");
            for (const value of values) {
                const cell = row.insertCell();
                cell.textContent = value;
            }
            return row;
        }));
    }
    function renderChannel(data) {
        if (!channelRecord?.id && data.id) form.elements.channel.value = data.channel;
        channelRecord = data;
        form.querySelector("[value=replay]").disabled = !data.id || form.elements.channel.value !== data.channel;
        if (!data.id) {
            status.textContent = "아직 수집 기록이 없습니다.";
            return;
        }
        const outcome = data.duplicate === true ? " · 재수신 중복 차단" : data.duplicate === false ? " · 재수신 등록" : "";
        status.textContent = "수신 시도 " + data.attempts + "회 · 등록 " + data.capture + "건" + outcome;
        set("[data-event-identity]", "이벤트 ID " + data.id);
        const detail = root.querySelector("[data-processing-link]");
        detail.href = "?view=validation&tab=processing&id=" + encodeURIComponent(data.id);
        detail.hidden = false;
        set("[data-source]", JSON.stringify(data.source, null, 2));
        set("[data-offset]", data.delivery
            ? data.delivery.topic + " · 파티션 " + data.delivery.partition_id + " · 오프셋 " + data.delivery.kafka_offset
            : "Kafka 수신 기록 대기 중");
        set("[data-broker]", data.broker ? JSON.stringify(data.broker, null, 2)
            : data.delivery ? "브로커에서 이 오프셋을 읽을 수 없습니다." : "브로커 읽기 대기 중");
        table("[data-event-fields]", data.fields.map(([key, value, valid]) => [key, value || "—", valid ? "통과" : "실패"]));
    }

    const stages = [
        ["input", "합성 수집 입력", "load-input"], ["kafka", "Kafka 원문 수신", "load-kafka"],
        ["ticket", "티켓 DB 저장 완료", "load-ticket"],
    ];
    function chart(series, width, target, duration) {
        const svg = root.querySelector("[data-load-chart]");
        const ns = "http://www.w3.org/2000/svg";
        svg.replaceChildren();
        const maxX = Math.max(1, duration, ...series.map(([second]) => second + width));
        const maxY = Math.max(1, target, ...series.map(([, , rate]) => rate));
        const x = value => 50 + 680 * value / maxX;
        const y = value => 210 - 176 * value / maxY;
        function draw(type, attrs, text) {
            const el = document.createElementNS(ns, type);
            for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
            if (text) el.textContent = text;
            svg.append(el);
        }
        for (let step = 0; step <= 4; step++) {
            const level = maxY * step / 4;
            const sec = maxX * step / 4;
            draw("line", {x1:50, x2:730, y1:y(level), y2:y(level), class:"load-grid"});
            draw("text", {x:43, y:y(level) + 4, "text-anchor":"end"}, number.format(level));
            draw("text", {x:x(sec), y:231, "text-anchor":"middle"}, number.format(Math.round(sec)) + "초");
        }
        draw("line", {x1:50, x2:x(duration), y1:y(target), y2:y(target), class:"load-target"});
        for (const [key, , css] of stages) {
            const points = new Map(series.filter(([, stage]) => stage === key).map(([second, , rate]) => [second, rate]));
            const line = [];
            for (let sec = 0; sec < maxX; sec += width) {
                const level = y(points.get(sec) || 0);
                line.push(x(sec) + "," + level, x(Math.min(sec + width,maxX)) + "," + level);
            }
            draw("polyline", {points:line.join(" "), class:css});
        }
    }
    function renderLoad(data) {
        const select = root.querySelector("[data-load-history]");
        const run = data.run;
        select.replaceChildren(...data.history.map(row => new Option(
            row.run_id + " · " + row.rate + "건/초 · " + row.duration + "초", row.run_id
        )));
        if (run) select.value = run.run_id;
        const states = {queued:"준비 중",running:"입력 중",draining:"티켓 저장 대기",done:"완료",timeout:"시간 초과",failed:"실패"};
        form.querySelector("button").disabled = submitting || data.history.some(row => ["queued","running","draining"].includes(row.status));
        if (!run || !run.total) {
            status.textContent = run ? states[run.status] : "아직 실행 기록이 없습니다.";
            return;
        }
        status.textContent = states[run.status] + " · 목표 " + number.format(run.rate * run.duration) + "건 · 입력 " +
            number.format(run.total.input) + "건 · 티켓 저장 " + number.format(run.total.ticket) + "건";
        showError(run.error);
        table("[data-load-results]", stages.map(([key, name]) => [
            name, number.format(run.total[key]) + "건",
            number.format(run.during[key] / run.duration) + "건/초",
            number.format(Math.max(0, ...run.series.filter(([, stage]) => stage === key).map(([, , rate]) => rate))) + "건/초",
        ]));
        set("[data-plot-caption]", "실행 시작부터의 경과 시간 · " + run.width + "초 구간 평균(건/초) · 점선은 입력 목표");
        chart(run.series, run.width, run.rate, run.duration);
    }
    async function request(options) {
        const response = await fetch(root.dataset.url + (ident && !options ? "?id=" + encodeURIComponent(ident) : ""),
                                     {cache:"no-store", ...options});
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || data.detail?.message || "검증 기록을 불러올 수 없습니다.");
        (options ? selectRun : isChannel ? renderChannel : renderLoad)(options ? data.id : data);
    }
    async function poll() {
        try { if (!submitting) await request(); }
        catch (reason) { showError(reason.message); }
        finally { window.setTimeout(poll, isChannel ? 4000 : 5000); }
    }
    form.addEventListener("submit", async event => {
        event.preventDefault();
        if (submitting) return;
        const body = new FormData(form, event.submitter);
        if (isChannel) body.set("id", channelRecord?.id || "");
        submitting = true;
        showError("");
        try {
            await request({method:"POST", body});
            await request();
        } catch (reason) { showError(reason.message); }
        finally { submitting = false; await request().catch(() => {}); }
    });
    if (isChannel) {
        form.elements.channel.addEventListener("change", () => {
            form.querySelector("[value=replay]").disabled = !channelRecord?.id || form.elements.channel.value !== channelRecord.channel;
        });
    } else {
        root.querySelector("[data-load-history]").addEventListener("change", event => {
            selectRun(event.target.value);
            request().catch(reason => showError(reason.message));
        });
        const capacity = root.querySelector("[data-capacity]");
        const storageKey = "voc-local-load-assumptions";
        try {
            for (const [key, value] of Object.entries(JSON.parse(localStorage.getItem(storageKey) || "{}"))) {
                if (capacity.elements[key]) capacity.elements[key].value = value;
            }
        } catch {}
        function estimate() {
            const values = Object.fromEntries(new FormData(capacity));
            try { localStorage.setItem(storageKey, JSON.stringify(values)); } catch {}
            if (!capacity.checkValidity() || !values.scope) {
                set("[data-capacity-result]", "산정 대기 · 상담사 수 기준과 문의량·피크 값을 입력하세요.");
                return;
            }
            const agents = +values.agents * (values.scope === "company" ? +values.companies : 1);
            const daily = agents * +values.daily;
            const rate = daily * +values.peak / 100 * +values.events / (+values.minutes * 60);
            set("[data-capacity-result]", "전체 상담사 " + number.format(agents) + "명 · 일 문의 " +
                number.format(daily) + "건 · 피크 추정 " + number.format(rate) + " 이벤트/초 (목표 600 이벤트/초)");
        }
        capacity.addEventListener("input", estimate);
        capacity.addEventListener("submit", event => event.preventDefault());
        estimate();
    }
    poll();
})();
