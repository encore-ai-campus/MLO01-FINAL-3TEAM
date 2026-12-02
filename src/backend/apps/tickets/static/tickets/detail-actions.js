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
  const upload = document.querySelector("#detail-message-upload");
  const fileList = document.querySelector("#detail-selected-files");
  const acceptedFiles = upload.accept;
  const acceptedImages = acceptedFiles.split(",").filter(mime => mime.startsWith("image/")).join(",");
  for (const trigger of composer.querySelectorAll("[data-upload]")) {
    trigger.addEventListener("click", () => {
      upload.accept = trigger.dataset.upload === "image" ? acceptedImages : acceptedFiles;
      upload.click();
    });
  }
  function showFiles() {
    fileList.replaceChildren();
    Array.from(upload.files).forEach((file, index) => {
      const row = document.createElement("li");
      row.append(document.createTextNode(file.name + " "));
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "제거";
      remove.setAttribute("aria-label", file.name + " 제거");
      remove.addEventListener("click", () => {
        const remaining = new DataTransfer();
        Array.from(upload.files).forEach((entry, position) => {
          if (position !== index) remaining.items.add(entry);
        });
        upload.files = remaining.files;
        showFiles();
      });
      row.append(remove);
      fileList.append(row);
    });
  }
  upload.addEventListener("change", showFiles);
  composer.querySelectorAll("[data-emoji]").forEach(button => {
    button.addEventListener("click", () => {
      const emoji = button.dataset.emoji;
      const start = responseBody.selectionStart;
      const end = responseBody.selectionEnd;
      if (responseBody.value.length - (end - start) + emoji.length > responseBody.maxLength) return;
      responseBody.setRangeText(emoji, start, end, "end");
      button.closest("details").open = false;
      responseBody.focus();
      updateCount();
    });
  });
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

const similar = detail?.querySelector("[data-similar-url]");
if (similar) {
  const status = similar.querySelector("[data-similar-status]");
  const results = similar.querySelector("[data-similar-results]");
  const count = similar.querySelector("[data-similar-count]");
  const retry = similar.querySelector("[data-similar-retry]");
  let request;
  let poll;
  async function loadSimilar() {
    if (!similar.open || request) return;
    const current = new AbortController();
    request = current;
    retry.hidden = true;
    status.textContent = "유사 티켓을 찾는 중…";
    try {
      const response = await fetch(similar.dataset.similarUrl, { credentials: "same-origin", signal: current.signal, cache: "no-store" });
      if (!response.ok || response.redirected) throw new Error("Similar tickets unavailable");
      const fragment = document.createElement("template");
      fragment.innerHTML = await response.text();
      if (current.signal.aborted) return;
      const list = fragment.content.querySelector("[data-result-count]");
      if (!list) throw new Error("Invalid similar tickets response");
      if (results.querySelector("dialog[open]")) {
        poll = window.setTimeout(loadSimilar, 5000);
        return;
      }
      count.textContent = list.dataset.resultCount + "건";
      const preparing = list.dataset.resultStatus === "preparing";
      count.hidden = preparing && list.dataset.resultCount === "0";
      results.replaceChildren(list);
      if (preparing) {
        status.textContent = count.hidden ? "유사 티켓 검색을 준비하고 있습니다." : "벡터 검색 준비 중입니다. 키워드가 일치하는 티켓을 표시합니다.";
        poll = window.setTimeout(loadSimilar, 5000);
        return;
      }
      status.textContent = list.dataset.resultCount === "0" ? "유사 티켓이 없습니다." : "";
    } catch {
      if (current.signal.aborted) return;
      status.textContent = "유사 티켓을 불러오지 못했습니다.";
      retry.hidden = false;
    } finally {
      if (request === current) request = null;
    }
  }
  similar.addEventListener("toggle", () => {
    request?.abort();
    request = null;
    window.clearTimeout(poll);
    results.replaceChildren();
    count.hidden = true;
    if (similar.open) loadSimilar();
  });
  retry.addEventListener("click", loadSimilar);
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
