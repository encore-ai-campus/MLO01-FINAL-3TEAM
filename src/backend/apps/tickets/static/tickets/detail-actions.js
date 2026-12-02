const responseBody = document.querySelector("#ticket-reply-body");
const composer = responseBody?.form;
if (composer) {
  const suggestion = document.querySelector("#ticket-quick-reply");
  const memoToggle = document.querySelector("#detail-memo-toggle");
  const type = composer.elements.message_type;
  const send = composer.querySelector('[data-send-label]');
  const drafts = { reply: "", memo: "" };
  drafts[type.value] = responseBody.value;

  function setMemo(enabled) {
    drafts[type.value] = responseBody.value;
    type.value = enabled ? "memo" : "reply";
    responseBody.value = drafts[type.value];
    memoToggle.setAttribute("aria-pressed", String(enabled));
    const recipient = composer.querySelector('[data-gmail-recipient]');
    if (recipient) recipient.hidden = enabled;
    send.textContent = enabled ? '메모 저장' : send.hasAttribute('data-retry') ? '다시 보내기' : '전송';
    responseBody.setAttribute("aria-label", enabled ? "내부 메모 내용" : "답변 내용");
    responseBody.placeholder = enabled ? "내부 메모를 입력해 주세요." : "답변을 입력해 주세요.";
    updateCount();
  }
  const count = document.querySelector("#detail-character-count");
  function updateCount() {
    count.textContent = responseBody.value.length.toLocaleString("ko-KR") + " / 2,000";
  }
  responseBody.addEventListener("input", updateCount);
  updateCount();
  memoToggle?.addEventListener("click", () => setMemo(type.value !== "memo"));
  suggestion?.addEventListener("change", () => {
    if (!suggestion.value) return;
    setMemo(false);
    responseBody.value = suggestion.value;
    updateCount();
    responseBody.focus();
  });
}

const summaryToggle = document.querySelector('#ticket-summary-toggle');
if (summaryToggle) {
  const panel = document.querySelector('#ticket-summary-panel');
  const status = panel.querySelector('[role="status"]');
  const retry = panel.querySelector('button');
  const coverage = panel.querySelector('[data-partial]');
  let pending = null;

  async function requestSummary() {
    const response = await fetch(summaryToggle.dataset.url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {'X-CSRFToken': panel.querySelector('[name="csrfmiddlewaretoken"]').value, 'Accept': 'application/json'},
      body: new URLSearchParams({view: 'handover'}),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail?.message || '요약을 불러오지 못했습니다.');
    return data;
  }

  async function showSummary() {
    panel.hidden = !summaryToggle.checked;
    retry.hidden = true;
    coverage.hidden = true;
    if (panel.hidden) {
      status.textContent = '';
      return;
    }
    status.textContent = '문의 내용을 요약하고 있습니다…';
    if (pending) return;
    pending = requestSummary();
    try {
      const summary = await pending;
      if (summaryToggle.checked) {
        status.textContent = summary.text;
        coverage.hidden = !summary.partial;
      }
    } catch (error) {
      if (summaryToggle.checked) {
        status.textContent = error instanceof TypeError || error instanceof SyntaxError
          ? '요약을 불러오지 못했습니다.' : error.message;
        retry.hidden = false;
      }
    } finally {
      pending = null;
    }
  }

  function resetSummary() {
    summaryToggle.checked = false;
    panel.hidden = true;
    status.textContent = '';
    coverage.hidden = true;
    retry.hidden = true;
  }
  resetSummary();
  window.addEventListener('pageshow', event => { if (event.persisted) resetSummary(); });
  summaryToggle.addEventListener('change', showSummary);
  retry.addEventListener('click', showSummary);
}

const grip = document.querySelector('.detail-grip');
if (grip && responseBody) {
  let drag = null;
  const resize = pixels => { responseBody.style.height = Math.max(64, Math.min(420, pixels)) + 'px'; };
  grip.addEventListener('pointerdown', event => {
    drag = {y: event.clientY, height: responseBody.offsetHeight};
    grip.setPointerCapture(event.pointerId);
  });
  grip.addEventListener('pointermove', event => {
    if (drag) resize(drag.height + drag.y - event.clientY);
  });
  grip.addEventListener('lostpointercapture', () => { drag = null; });
  grip.addEventListener('keydown', event => {
    if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return;
    event.preventDefault();
    resize(responseBody.offsetHeight + (event.key === 'ArrowUp' ? 16 : -16));
  });
}

const detail = document.querySelector(".ticket-detail");
detail?.addEventListener("click", event => {
  const opener = event.target.closest("[data-detail-dialog]");
  if (opener) {
    document.getElementById(opener.dataset.detailDialog)?.showModal();
  } else if (event.target.closest("[data-close-dialog]")) {
    event.target.closest("dialog")?.close();
  } else if (event.target.classList.contains("detail-ticket-preview")) {
    const dialog = event.target;
    const { left, right, top, bottom } = dialog.getBoundingClientRect();
    if (event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom) dialog.close();
  }
});
detail?.querySelector("dialog[data-reopen]")?.showModal();

const sidebarGrip = detail?.querySelector(".detail-sidebar-resize");
if (sidebarGrip) {
  const layout = detail.querySelector(".ticket-detail-body");
  const sidebar = sidebarGrip.parentElement;
  const panel = sidebarGrip.nextElementSibling;
  const styles = getComputedStyle(layout);
  const minWidth = parseFloat(styles.getPropertyValue("--ticket-sidebar-min"));
  const maxShare = parseFloat(styles.getPropertyValue("--ticket-sidebar-max")) / 100;
  const maxWidth = () => Math.max(minWidth, Math.floor(layout.clientWidth * maxShare));
  const sidebarWidth = () => Math.round(sidebar.getBoundingClientRect().width);

  function updateGrip() {
    if (!sidebarGrip.getClientRects().length) return;
    const width = sidebarWidth();
    sidebarGrip.setAttribute("aria-valuemin", minWidth);
    sidebarGrip.setAttribute("aria-valuemax", maxWidth());
    sidebarGrip.setAttribute("aria-valuenow", width);
    sidebarGrip.setAttribute("aria-valuetext", width + "픽셀");
  }

  function setSidebarWidth(width) {
    const clamped = Math.min(maxWidth(), Math.max(minWidth, width));
    layout.style.setProperty("--ticket-sidebar-width", clamped + "px");
    updateGrip();
  }

  let drag;
  sidebarGrip.addEventListener("pointerdown", event => {
    if (event.button !== 0 || drag) return;
    drag = {id: event.pointerId, x: event.clientX, width: sidebarWidth()};
    sidebarGrip.setPointerCapture(event.pointerId);
  });
  sidebarGrip.addEventListener("pointermove", event => {
    if (drag?.id === event.pointerId) setSidebarWidth(drag.width + drag.x - event.clientX);
  });
  sidebarGrip.addEventListener("lostpointercapture", () => { drag = null; });
  sidebarGrip.addEventListener("keydown", event => {
    const widths = {
      ArrowLeft: sidebarWidth() + 16,
      ArrowRight: sidebarWidth() - 16,
      Home: minWidth,
      End: maxWidth(),
    };
    if (!Object.hasOwn(widths, event.key)) return;
    event.preventDefault();
    setSidebarWidth(widths[event.key]);
  });

  new ResizeObserver(updateGrip).observe(layout);
  panel.addEventListener("toggle", updateGrip);
  updateGrip();
}

const similar = detail?.querySelector("[data-similar-url]");
if (similar) {
  const status = similar.querySelector("[data-similar-status]");
  const results = similar.querySelector("[data-similar-results]");
  const count = similar.querySelector("[data-similar-count]");
  const retry = similar.querySelector("[data-similar-retry]");
  let request;
  let poll;

  function pollWhileOpen() {
    if (similar.open) poll = window.setTimeout(loadSimilar, 5000);
  }

  async function loadSimilar() {
    if (request) return;
    if (results.querySelector("dialog[open]")) {
      pollWhileOpen();
      return;
    }
    const current = new AbortController();
    request = current;
    retry.hidden = true;
    if (count.hidden) {
      count.textContent = "조회 중";
      count.hidden = false;
    }
    if (!results.firstElementChild) status.textContent = "유사 티켓을 찾는 중…";
    try {
      const response = await fetch(similar.dataset.similarUrl, {
        credentials: "same-origin", signal: current.signal, cache: "no-store",
      });
      if (!response.ok || response.redirected) throw new Error("Similar tickets unavailable");
      const fragment = document.createElement("template");
      fragment.innerHTML = await response.text();
      if (current.signal.aborted) return;
      const list = fragment.content.querySelector("[data-result-count]");
      if (!list) throw new Error("Invalid similar tickets response");
      if (results.querySelector("dialog[open]")) {
        pollWhileOpen();
        return;
      }
      const { resultCount, resultStatus } = list.dataset;
      count.textContent = resultCount + "건";
      results.replaceChildren(list);
      if (resultStatus === "preparing") {
        status.textContent = resultCount === "0" ? "유사 티켓 검색을 준비하고 있습니다."
          : "벡터 검색 준비 중입니다. 키워드가 일치하는 티켓을 표시합니다.";
        pollWhileOpen();
      } else {
        status.textContent = resultCount === "0" ? "유사 티켓이 없습니다." : "";
      }
    } catch {
      if (current.signal.aborted) return;
      count.textContent = "조회 실패";
      status.textContent = "유사 티켓을 불러오지 못했습니다.";
      retry.hidden = false;
    } finally {
      if (request === current) request = null;
    }
  }

  similar.addEventListener("toggle", () => {
    window.clearTimeout(poll);
    if (similar.open) {
      loadSimilar();
    } else {
      request?.abort();
      request = null;
    }
  });
  retry.addEventListener("click", loadSimilar);
  loadSimilar();
}

document.querySelectorAll("[data-recipient-search]").forEach(search => {
  const recipients = document.getElementById(search.dataset.recipientSearch);
  search.addEventListener("input", () => {
    const query = search.value.trim().toLocaleLowerCase("ko-KR");
    for (const option of recipients.options) {
      option.hidden = Boolean(option.value && !option.textContent.toLocaleLowerCase("ko-KR").includes(query));
    }
    if (recipients.selectedOptions[0]?.hidden) recipients.value = "";
  });
});
