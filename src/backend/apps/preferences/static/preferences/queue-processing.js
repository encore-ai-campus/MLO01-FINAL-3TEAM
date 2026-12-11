(() => {
    const root = document.querySelector("[data-processing]");
    const get = selector => root.querySelector(selector);
    const search = get("[data-processing-search]");
    const replay = get("[data-processing-replay]");
    const button = replay.querySelector("button[type=submit]");
    const samples = get("[data-processing-samples]");
    const error = get("[data-processing-error]");
    const number = new Intl.NumberFormat("ko-KR");
    const tabs = [...root.querySelectorAll("[role=tab]")];
    let qualityLoaded = false;
    let qualityLoading = false;
    let eventId = new URL(location.href).searchParams.get("id") || "";
    let revision = 0;
    let publishing = false;
    let selectedEvent;
    function updateReplayButton() {
        const available = replay.elements.kind.value === "flink" ? selectedEvent?.can_replay_flink : selectedEvent?.can_replay;
        button.disabled = publishing || !available;
    }

    function set(selector, value) { get(selector).textContent = value; }

    function metrics(selector, items) {
        get(selector).replaceChildren(...items.map(([label, value]) => {
            const item = document.createElement("div");
            const name = document.createElement("dt");
            const data = document.createElement("dd");
            name.textContent = label;
            data.textContent = value;
            item.append(name, data);
            return item;
        }));
    }

    function showPanel(id, updateUrl = false) {
        if (!tabs.some(tab => tab.getAttribute("aria-controls") === id)) id = "processing-detail";
        for (const tab of tabs) {
            const panel = tab.getAttribute("aria-controls");
            const current = panel === id;
            tab.setAttribute("aria-selected", String(current));
            tab.tabIndex = current ? 0 : -1;
            get("#" + panel).hidden = !current;
        }
        get("[data-processing-picker]").hidden = id === "processing-quality";
        if (updateUrl && location.hash !== "#" + id) {
            const url = new URL(location.href);
            url.hash = id;
            history.pushState(null, "", url);
        }
        if (id === "processing-quality" && !qualityLoaded) refreshQuality();
    }

    function rows(selector, values) {
        const target = get(selector);
        target.replaceChildren();
        for (const row of values) {
            const tr = target.insertRow();
            for (const value of row) {
                const cell = tr.insertCell();
                if (value instanceof Node) cell.append(value);
                else cell.textContent = value ?? "—";
            }
        }
    }

    function displayError(message) {
        error.textContent = message || "";
        error.hidden = !message;
    }

    async function read(url, options) {
        const response = await fetch(url, {cache:"no-store", ...options});
        const json = await response.json();
        if (!response.ok) throw new Error(json.error || json.detail?.message || "검증 기록을 불러올 수 없습니다.");
        return json;
    }

    function renderDetail(data) {
        samples.replaceChildren(new Option("이벤트 선택", ""), ...data.samples.map(item =>
            new Option(item.channel + " · " + item.id, item.id)));
        const event = data.event;
        selectedEvent = event;
        updateReplayButton();
        if (!event) {
            set("[data-processing-status]", "실험 이벤트가 없습니다. 채널 이벤트 검증에서 합성 문의를 수신해 주세요.");
            return;
        }
        eventId = event.id;
        samples.value = event.id;
        search.elements.id.value = event.id;
        const {bronze, silver, counts} = event;
        set("[data-processing-status]", "이벤트 ID " + event.id);
        metrics("[data-processing-timeline]", [
            ["Bronze", bronze?.received_at || "대기"], ["Flink 요청 발행", event.request_at || "대기"],
            ["Silver", silver?.standardized_at || (event.reviews?.length ? "검토 기록 있음" : "대기")],
            ["티켓", event.ticket_number ? "#" + event.ticket_number : "저장 기록 없음"],
        ]);
        set("[data-processing-bronze]", bronze ? JSON.stringify(bronze, null, 2) : "저장 기록 없음");
        set("[data-processing-silver]", silver ? JSON.stringify(silver, null, 2) : "저장 기록 없음");
        const values = [silver?.source_message_id, silver?.source_channel_type, silver?.occurred_at, silver?.body_text];
        rows("[data-processing-map]", (event.source_fields || []).map(([label, value], index) => [label, value, values[index]]));
        metrics("[data-processing-counts]", [
            ["Kafka 관측", number.format(counts.kafka) + "회"],
            ["원문 중복 미반영", number.format(counts.raw_duplicates) + "회"],
            ["Silver 중복 미반영", number.format(counts.silver_duplicates) + "회"],
            ["Bronze", Number(!!bronze) + "건"], ["Silver", Number(!!silver) + "건"],
            ["티켓", Number(!!event.ticket_number) + "건"], ["배정", number.format(event.assignment_count) + "건"],
        ]);
        rows("[data-processing-deliveries]", event.deliveries.map(item => [
            item.topic, item.partition_id, item.kafka_offset, item.duplicate ? "중복 미반영" : "관측", item.recorded_at,
        ]));
    }

    async function loadDetail(id = eventId) {
        const request = ++revision;
        const data = await read(root.dataset.detailUrl + "?id=" + encodeURIComponent(id));
        if (request === revision) renderDetail(data);
        return data;
    }

    function select(id) {
        if (publishing) return;
        const url = new URL(location.href);
        if (id) url.searchParams.set("id", id);
        else url.searchParams.delete("id");
        history.replaceState(null, "", url);
        eventId = id;
        selectedEvent = null;
        updateReplayButton();
        set("[data-processing-ack]", "");
        loadDetail().then(() => displayError("")).catch(reason => {
            set("[data-processing-status]", "선택한 이벤트의 기록을 열 수 없습니다.");
            displayError(reason.message);
        });
    }

    async function loadQuality() {
        const {summary, reasons} = await read(root.dataset.qualityUrl);
        metrics("[data-quality-summary]", [
            ["수집 입력", summary.captured], ["Bronze", summary.bronze], ["정제 성공", summary.silver],
            ["정제 검토", summary.review], ["처리 대기", summary.pending], ["티켓 투영 보류", summary.projection_issues],
        ].map(([label, count]) => [label, number.format(count) + "건"]));
        rows("[data-quality-reasons]", reasons.length ? reasons.map(issue => {
            const link = document.createElement("a");
            const url = new URL(location.href);
            url.searchParams.set("id", issue.example_id);
            url.hash = "processing-detail";
            link.href = url;
            link.textContent = issue.example_id;
            link.addEventListener("click", e => {
                if (publishing || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
                e.preventDefault();
                select(issue.example_id);
                showPanel("processing-detail", true);
                get("#processing-detail-tab").focus();
            });
            return [issue.stage, issue.reason, number.format(issue.total), link];
        }) : [["—", "기록된 검토·투영 보류 사유가 없습니다.", "—", "—"]]);
    }

    search.addEventListener("submit", e => { e.preventDefault(); select(search.elements.id.value.trim()); });
    samples.addEventListener("change", () => select(samples.value));
    get("[data-processing-refresh]").addEventListener("click", () => loadDetail().catch(reason => displayError(reason.message)));
    async function refreshQuality() {
        if (qualityLoading) return;
        qualityLoading = true;
        try {
            await loadQuality();
            qualityLoaded = true;
        } catch (reason) { displayError(reason.message); }
        finally { qualityLoading = false; }
    }
    get("[data-quality-refresh]").addEventListener("click", refreshQuality);
    tabs.forEach((tab, index) => {
        const panel = () => tab.getAttribute("aria-controls");
        tab.addEventListener("click", () => showPanel(panel(), true));
        tab.addEventListener("keydown", e => {
            const next = {ArrowLeft:(index + tabs.length - 1) % tabs.length,
                          ArrowRight:(index + 1) % tabs.length, Home:0, End:tabs.length - 1}[e.key];
            if (next == null) return;
            e.preventDefault();
            tabs[next].focus();
            tabs[next].click();
        });
    });
    window.addEventListener("hashchange", () => showPanel(location.hash.slice(1)));
    replay.elements.kind.addEventListener("change", updateReplayButton);
    replay.addEventListener("submit", async e => {
        e.preventDefault();
        if (publishing || !eventId || button.disabled) return;
        publishing = true;
        button.disabled = true;
        const body = new FormData(replay);
        body.set("id", eventId);
        displayError("");
        try {
            const ack = await read(root.dataset.detailUrl, {method:"POST", body});
            set("[data-processing-ack]", "발행 확인 · " + ack.topic + " · 파티션 " + ack.partition + " · 오프셋 " + ack.offset);
            for (let i = 0; i < 10; i++) {
                const data = await loadDetail();
                if (data.event?.deliveries.some(item => item.topic === ack.topic && item.partition_id === ack.partition && item.kafka_offset === ack.offset)) {
                    return;
                }
                await new Promise(resolve => setTimeout(resolve, 750));
            }
            set("[data-processing-ack]", "발행 확인 · DB 소비 기록을 기다리는 중입니다.");
        } catch (reason) { displayError(reason.message); }
        finally { publishing = false; await loadDetail().catch(() => {}); }
    });
    loadDetail().catch(reason => displayError(reason.message));
    showPanel(location.hash.slice(1));
})();
