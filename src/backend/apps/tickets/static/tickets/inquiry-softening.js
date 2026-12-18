(() => {
  const detail = document.querySelector("[data-inquiry-display-url]");
  if (!detail) return;
  const displayUrl = new URL(detail.dataset.inquiryDisplayUrl, window.location.href);
  const messages = detail.querySelector(".detail-messages");
  const incoming = detail.querySelector("#detail-incoming-inquiry");
  const messageReview = detail.querySelector("[data-message-sentiment-review]");
  const messageReviewError = messageReview?.querySelector("[data-inquiry-error]");
  const messageClock = new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Asia/Seoul",
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  let messageToggle;
  const snapshots = new WeakMap();
  const textElement = panel => panel.querySelector("#ticket-detail-title, [data-inquiry-body-text]");
  const failed = state => state === "순화 실패" || state === "감성 분석 실패";
  const originalAvailable = state => state === "순화됨" || failed(state);
  let refreshRequest;

  function remembered(panel) {
    if (!snapshots.has(panel)) {
      snapshots.set(panel, {
        id: panel.dataset.messageId, state: panel.dataset.analysisState,
        version: panel.dataset.analysisVersion, sentiment: panel.dataset.messageSentiment || "",
        text: textElement(panel).textContent,
      });
    }
    return snapshots.get(panel);
  }

  function updateChoices(sentiment) {
    for (const option of messageReview.querySelectorAll("[data-inquiry-sentiment]")) {
      const selected = option.dataset.inquirySentiment === sentiment;
      option.disabled = selected || messageReview.hasAttribute("data-saving");
      option.setAttribute("aria-pressed", String(selected));
    }
  }

  function closeMessageChoices() {
    messageToggle?.setAttribute("aria-expanded", "false");
    messageToggle = null;
    messageReview.hidden = true;
  }

  function toggleMessageChoices(button) {
    if (messageToggle === button) {
      closeMessageChoices();
      return;
    }
    if (messageReview.hasAttribute("data-saving")) return;
    closeMessageChoices();
    const panel = button.closest("[data-inquiry-part='body']");
    panel.querySelector(".detail-message-content").append(messageReview);
    messageToggle = button;
    button.setAttribute("aria-expanded", "true");
    messageReviewError.hidden = true;
    messageReview.hidden = false;
    updateChoices(remembered(panel).sentiment);
    messageReview.querySelector("[data-inquiry-sentiment]:enabled")?.focus();
  }

  function update(panel, id, state, version, text, canRetry, sentiment = "") {
    const previous = remembered(panel);
    if (previous.id === id && previous.state === state && previous.version === version &&
        previous.text === text && previous.sentiment === sentiment) return;
    snapshots.set(panel, {id, state, version, text, sentiment});
    panel.dataset.messageId = id || "";
    if (panel.dataset.inquiryPart === "body") panel.dataset.messageSentiment = sentiment;
    textElement(panel).textContent = text;
    const action = panel.querySelector("[data-inquiry-original]");
    if (action) {
      action.hidden = !id || !originalAvailable(state);
      action.disabled = false;
      action.textContent = "원문보기";
      action.setAttribute("aria-pressed", "false");
      panel.querySelector("[data-inquiry-error]").hidden = true;
    }
    const gpuNotice = panel.querySelector("[data-gpu-notice]");
    if (gpuNotice) gpuNotice.hidden = state !== "순화 실패";
    const badge = panel.querySelector("[data-softened-label]");
    if (badge) badge.hidden = state !== "순화됨";
    const sentimentBadge = panel.querySelector("[data-inquiry-sentiment-badge]");
    if (sentimentBadge) {
      sentimentBadge.dataset.emotion = sentiment;
      sentimentBadge.textContent = sentiment;
      sentimentBadge.hidden = !sentiment;
    }
    const bar = panel.querySelector("[data-message-sentiment-toggle]");
    if (bar) {
      bar.hidden = !id || !sentiment;
      bar.setAttribute("aria-label", sentiment ? `메시지 감성 변경 (현재 ${sentiment})` : "메시지 감성 변경");
      if (bar === messageToggle) {
        if (bar.hidden) closeMessageChoices();
        else updateChoices(sentiment);
      }
    }
    const retry = panel.querySelector("[data-inquiry-retry]");
    if (retry) {
      retry.hidden = !canRetry || !failed(state);
      retry.disabled = false;
    }
  }

  function refresh() {
    if (document.hidden) return;
    refreshRequest ??= readDisplay().finally(() => { refreshRequest = null; });
    return refreshRequest;
  }

  async function readDisplay() {
    try {
      const response = await fetch(displayUrl, {headers: {"Accept": "application/json"}, cache: "no-store"});
      if (!response.ok) return;
      const {ticket, messages: rows, can_retry: canRetry} = await response.json();
      const heading = detail.querySelector("[data-inquiry-part='title']");
      update(heading, ticket.title_message_id, ticket.title_analysis_state || "",
        ticket.title_analysis_version || "", ticket.title, false);
      const sentiment = detail.querySelector(".detail-meta [data-emotion]");
      sentiment.dataset.emotion = ticket.sentiment_label;
      sentiment.textContent = ticket.sentiment_label;
      const existing = new Map(Array.from(messages.querySelectorAll("[data-inquiry-part='body']"),
        panel => [panel.dataset.messageId, panel]));
      for (const row of rows) {
        const id = row.ticket_message_uuid;
        let panel = existing.get(id);
        if (!panel) {
          panel = incoming.content.firstElementChild.cloneNode(true);
          panel.dataset.messageCreatedAt = row.created_at;
          const time = panel.querySelector("time");
          time.dateTime = row.source_received_at || row.created_at;
          const received = messageClock.format(new Date(time.dateTime)).replaceAll("-", "/");
          time.dataset.receivedTooltipText = received;
          time.textContent = received.slice(-8, -3);
          const successor = Array.from(messages.children).find(other =>
            other.matches(".detail-thread-notice") ||
              (other.dataset.messageCreatedAt && Date.parse(other.dataset.messageCreatedAt) > Date.parse(row.created_at)));
          messages.insertBefore(panel, successor || null);
        }
        update(panel, id, row.analysis_state || "", row.analysis_version || "", row.body, canRetry,
          row.message_sentiment || "");
      }
    } catch {
      // A later poll refreshes the view after a transient network failure.
    }
  }

  document.addEventListener("click", event => {
    if (messageToggle && !messageToggle.contains(event.target) && !messageReview.contains(event.target)) {
      closeMessageChoices();
    }
  });
  detail.addEventListener("keydown", event => {
    if (event.key !== "Escape" || !messageToggle) return;
    const origin = messageToggle;
    closeMessageChoices();
    origin.focus();
  });

  detail.addEventListener("click", async event => {
    const button = event.target.closest(
      "[data-inquiry-original], [data-inquiry-retry], [data-inquiry-sentiment], [data-message-sentiment-toggle]",
    );
    if (!button) return;
    if (button.hasAttribute("data-message-sentiment-toggle")) {
      toggleMessageChoices(button);
      return;
    }
    const sentiment = button.dataset.inquirySentiment;
    const origin = messageToggle;
    const panel = button.closest("[data-inquiry-part]");
    if (!panel) return;
    const current = remembered(panel);
    if (!current.id) return;
    const text = textElement(panel);
    const error = sentiment ? messageReviewError : panel.querySelector("[data-inquiry-error]");
    error.hidden = true;
    if (!sentiment && button.getAttribute("aria-pressed") === "true") {
      text.textContent = current.text;
      button.textContent = "원문보기";
      button.setAttribute("aria-pressed", "false");
      return;
    }
    const retry = button.hasAttribute("data-inquiry-retry");
    const endpoint = sentiment ? "sentiment" : retry ? "retry-analysis" : "original";
    const url = new URL("messages/" + encodeURIComponent(current.id) + "/" + endpoint, displayUrl);
    const write = Boolean(sentiment) || retry;
    if (!write) url.searchParams.set("field", panel.dataset.inquiryPart);
    if (sentiment) {
      messageReview.setAttribute("data-saving", "");
      updateChoices(current.sentiment);
    }
    button.disabled = true;
    try {
      const headers = {"Accept": "application/json"};
      if (write) headers["X-CSRFToken"] = detail.querySelector("[data-inquiry-csrf] input").value;
      if (sentiment) headers["Content-Type"] = "application/json";
      const body = sentiment ? JSON.stringify({sentiment, analysis_version: current.version}) : undefined;
      const response = await fetch(url, {method: write ? "POST" : "GET", headers, body, cache: "no-store"});
      if (!response.ok) throw new Error("요청 실패");
      if (write) {
        if (refreshRequest) await refreshRequest;
        await refresh();
        if (sentiment && !messageReview.hidden) {
          closeMessageChoices();
          origin?.focus();
        }
      } else {
        const original = await response.json();
        if (remembered(panel) !== current) return;
        text.textContent = original.text;
        button.textContent = failed(current.state) ? "상태 보기" : "순화본 보기";
        button.setAttribute("aria-pressed", "true");
      }
    } catch {
      error.textContent = sentiment ? "감성을 변경하지 못했습니다."
        : retry ? "다시 시도할 수 없습니다." : "원문을 불러오지 못했습니다.";
      error.hidden = false;
    } finally {
      if (sentiment) {
        messageReview.removeAttribute("data-saving");
        updateChoices(remembered(panel).sentiment);
      } else {
        button.disabled = false;
      }
    }
  });
  window.setInterval(refresh, 3000);
})();
