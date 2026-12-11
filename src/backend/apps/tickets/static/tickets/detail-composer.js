const composer = document.querySelector(".detail-composer");
if (composer && !composer.hasAttribute("data-compose-locked")) {
  const modeToggle = composer.querySelector("#detail-mode-toggle");
  const modeOptions = composer.querySelector("#detail-mode-options");
  const modeButtons = [...composer.querySelectorAll("[data-compose-mode]")];
  const quickOpen = composer.querySelector("#detail-quick-open");
  const quickPanel = composer.querySelector("#detail-quick-panel");
  const quickSearch = composer.querySelector("#detail-quick-search");
  const quickResults = composer.querySelector("#detail-quick-results");
  const quickEmpty = composer.querySelector("#detail-quick-empty");
  const quickData = composer.querySelector("#detail-quick-data");
  const replies = quickData ? JSON.parse(quickData.textContent) : [];
  const submit = composer.querySelector(".detail-reply-submit");
  const replySubmitLabel = submit.textContent;
  const replyAvailable = composer.dataset.replyAvailable === "true";
  const emojiToggle = composer.querySelector("#detail-emoji-toggle");
  const emojiOptions = composer.querySelector("#detail-emoji-options");
  const uploadButtons = [...composer.querySelectorAll("[data-compose-upload]")];
  const attachmentList = composer.querySelector("#detail-attachment-list");
  const attachmentError = composer.querySelector("#detail-attachment-error");
  const characterCount = composer.querySelector("#detail-character-count");
  const imageTypes = ["image/png", "image/jpeg", "image/gif", "image/webp"];
  const allowedTypes = [...imageTypes, "application/pdf"];
  const fileLimit = 10 * 1024 * 1024;
  const drafts = new Map([...composer.querySelectorAll("[data-compose-draft]")].map(draft => [
    draft.dataset.composeDraft, {draft, body: draft.querySelector("textarea"), upload: draft.querySelector('input[type="file"]'), files: []},
  ]));
  let mode = "reply";
  let quickSource = "";
  let slashRange = null;
  let matches = [];
  let activeIndex = 0;

  const current = () => drafts.get(mode);
  const setExpanded = (button, panel, expanded) => {
    panel.hidden = !expanded;
    button.setAttribute("aria-expanded", String(expanded));
  };
  const hideMode = () => setExpanded(modeToggle, modeOptions, false);
  const hideEmoji = () => setExpanded(emojiToggle, emojiOptions, false);

  function updateCount() {
    characterCount.textContent = current().body.value.length.toLocaleString("ko-KR") + " / 2,000";
  }

  function closeQuick() {
    if (quickPanel) setExpanded(quickOpen, quickPanel, false);
    quickSource = "";
    slashRange = null;
  }

  function setMode(next) {
    mode = next;
    for (const [id, {draft}] of drafts) {
      draft.hidden = id !== mode;
      draft.disabled = draft.hidden || (id === "reply" && !replyAvailable);
    }
    const isMemo = mode === "memo";
    modeToggle.querySelector("span").textContent = isMemo ? "내부메모" : "답변하기";
    modeToggle.querySelector("use").setAttribute("href", isMemo ? "#desk-note" : "#desk-reply");
    for (const button of modeButtons) {
      button.setAttribute("aria-pressed", String(button.dataset.composeMode === mode));
    }
    const canWrite = isMemo || replyAvailable;
    for (const button of [submit, emojiToggle, ...uploadButtons]) button.disabled = !canWrite;
    submit.textContent = isMemo ? "메모 저장" : replySubmitLabel;
    hideEmoji();
    closeQuick();
    clearAttachmentError();
    renderFiles();
    updateCount();
  }

  function insertText(body, value, start = body.selectionStart, end = body.selectionEnd) {
    const remaining = body.maxLength - (body.value.length - end + start);
    body.setRangeText(value.slice(0, Math.max(0, remaining)), start, end, "end");
    body.focus();
    updateCount();
  }

  function useReply(index) {
    const reply = matches[index];
    if (!reply) return;
    const range = quickSource === "slash" ? slashRange : null;
    if (mode !== "reply") setMode("reply");
    const {body} = current();
    closeQuick();
    insertText(body, reply.body, range?.start, range?.end);
  }

  function highlightReply() {
    [...quickResults.querySelectorAll("button")].forEach((button, index) => {
      button.classList.toggle("is-active", index === activeIndex);
    });
  }

  function showQuick(query, source) {
    quickSource = source;
    const words = query.trim().toLocaleLowerCase("ko-KR").split(/\s+/u);
    matches = replies.filter(({name, body}) => {
      const text = (name + " " + body).toLocaleLowerCase("ko-KR");
      return words.every(word => text.includes(word));
    });
    activeIndex = 0;
    quickSearch.hidden = source === "slash";
    quickEmpty.hidden = matches.length > 0;
    quickResults.replaceChildren(...matches.map((reply, index) => {
      const item = document.createElement("li");
      const button = document.createElement("button");
      const title = document.createElement("strong");
      const preview = document.createElement("span");
      title.textContent = reply.name;
      preview.textContent = reply.body;
      button.type = "button";
      button.append(title, preview);
      button.addEventListener("click", () => useReply(index));
      item.append(button);
      return item;
    }));
    quickResults.scrollTop = 0;
    highlightReply();
    setExpanded(quickOpen, quickPanel, true);
  }

  function updateSlash() {
    if (!replyAvailable || mode !== "reply" || quickSource === "search") return;
    const {body} = current();
    const caret = body.selectionStart;
    const command = body.value.slice(0, caret).match(/(?:^|\s)\/([^\s/]+)$/u);
    if (!command || caret !== body.selectionEnd) {
      if (quickSource === "slash") closeQuick();
      return;
    }
    const tail = body.value.slice(caret).match(/^[^\s/]*/u)[0];
    slashRange = {start: caret - command[1].length - 1, end: caret + tail.length};
    showQuick(command[1], "slash");
  }

  function quickKeys(event) {
    if (!quickSource || event.isComposing) return;
    if (event.key === "Escape") {
      event.preventDefault();
      const focus = quickSource === "search" ? modeToggle : current().body;
      closeQuick();
      focus.focus();
    } else if (event.key === "Enter" && !event.shiftKey && (matches.length || quickSource === "search")) {
      event.preventDefault();
      useReply(activeIndex);
    } else if (["ArrowUp", "ArrowDown"].includes(event.key) && matches.length) {
      event.preventDefault();
      activeIndex = (activeIndex + (event.key === "ArrowUp" ? -1 : 1) + matches.length) % matches.length;
      highlightReply();
      quickResults.children[activeIndex].scrollIntoView({block: "nearest"});
    }
  }

  modeToggle.addEventListener("click", () => {
    hideEmoji();
    closeQuick();
    setExpanded(modeToggle, modeOptions, modeOptions.hidden);
  });
  for (const button of modeButtons) {
    button.addEventListener("click", () => {
      setMode(button.dataset.composeMode);
      hideMode();
      if (current().body.disabled) modeToggle.focus();
      else current().body.focus();
    });
  }
  quickOpen.addEventListener("click", () => {
    hideMode();
    hideEmoji();
    quickSearch.value = "";
    showQuick("", "search");
    quickSearch.focus();
  });
  quickSearch?.addEventListener("input", () => showQuick(quickSearch.value, "search"));
  quickSearch?.addEventListener("keydown", quickKeys);

  for (const {body} of drafts.values()) {
    body.addEventListener("input", event => {
      updateCount();
      if (!event.isComposing) updateSlash();
    });
    body.addEventListener("compositionend", updateSlash);
    body.addEventListener("click", updateSlash);
    body.addEventListener("keydown", quickKeys);
    body.addEventListener("keyup", event => {
      if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) updateSlash();
    });
  }

  for (const emoji of ["😀", "🙂", "😊", "🙌", "👍", "🙏", "✅", "💬", "📦", "🎉", "❤️", "😥"]) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = emoji;
    button.addEventListener("click", () => {
      hideEmoji();
      insertText(current().body, emoji);
    });
    emojiOptions.append(button);
  }
  emojiToggle.addEventListener("click", () => {
    hideMode();
    closeQuick();
    setExpanded(emojiToggle, emojiOptions, emojiOptions.hidden);
    if (!emojiOptions.hidden) emojiOptions.querySelector("button").focus();
  });

  function clearAttachmentError(message = "") {
    attachmentError.textContent = message;
    attachmentError.hidden = !message;
  }

  function syncUpload(state) {
    const selection = new DataTransfer();
    for (const file of state.files) selection.items.add(file);
    state.upload.files = selection.files;
  }

  function renderFiles() {
    const state = current();
    attachmentList.replaceChildren(...state.files.map((file, index) => {
      const row = document.createElement("li");
      const name = document.createElement("span");
      const remove = document.createElement("button");
      name.textContent = file.name;
      remove.type = "button";
      remove.textContent = "×";
      remove.setAttribute("aria-label", file.name + " 삭제");
      remove.addEventListener("click", () => {
        state.files.splice(index, 1);
        syncUpload(state);
        clearAttachmentError();
        renderFiles();
        (attachmentList.querySelector("button") || uploadButtons[1]).focus();
      });
      row.append(name, remove);
      return row;
    }));
    attachmentList.parentElement.hidden = !state.files.length;
  }

  for (const button of uploadButtons) {
    button.addEventListener("click", () => {
      const types = button.dataset.composeUpload === "image" ? imageTypes : allowedTypes;
      const {upload} = current();
      upload.accept = types.join(",");
      upload.click();
    });
  }
  for (const state of drafts.values()) {
    state.upload.addEventListener("change", () => {
      const incoming = [...state.upload.files];
      const accepted = state.upload.accept.split(",");
      const unique = new Map([...state.files, ...incoming].map(file => [
        JSON.stringify([file.name, file.size, file.lastModified]), file,
      ]));
      const files = [...unique.values()];
      let error = "";
      if (incoming.some(file => !accepted.includes(file.type))) {
        error = "PNG·JPEG·GIF·WebP 이미지" + (accepted.includes("application/pdf") ? " 또는 PDF를 첨부해 주세요." : "를 선택해 주세요.");
      } else if (files.reduce((size, file) => size + file.size, 0) > fileLimit) {
        error = "첨부파일의 전체 크기는 10 MiB까지 허용됩니다.";
      } else {
        state.files = files;
      }
      syncUpload(state);
      clearAttachmentError(error);
      renderFiles();
    });
  }

  document.addEventListener("pointerdown", event => {
    if (!modeOptions.hidden && !modeOptions.contains(event.target) && !modeToggle.contains(event.target)) hideMode();
    if (!emojiOptions.hidden && !emojiOptions.contains(event.target) && !emojiToggle.contains(event.target)) hideEmoji();
    if (quickSource && !quickPanel.contains(event.target) && !quickOpen.contains(event.target)
        && !(quickSource === "slash" && event.target === current().body)) closeQuick();
  });
  composer.addEventListener("keydown", event => {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    if (!modeOptions.hidden) {
      hideMode();
      modeToggle.focus();
    } else if (!emojiOptions.hidden) {
      hideEmoji();
      emojiToggle.focus();
    } else if (quickSource) {
      closeQuick();
      modeToggle.focus();
    }
  });
  updateCount();

  const grip = composer.closest(".detail-compose-area").querySelector(".detail-grip");
  let drag = null;
  const resize = pixels => {
    composer.style.setProperty("--compose-editor-height", Math.max(0, Math.min(420, pixels)) + "px");
  };
  grip.addEventListener("pointerdown", event => {
    drag = {y: event.clientY, height: current().body.offsetHeight};
    grip.setPointerCapture(event.pointerId);
  });
  grip.addEventListener("pointermove", event => {
    if (drag) resize(drag.height + drag.y - event.clientY);
  });
  grip.addEventListener("lostpointercapture", () => { drag = null; });
  grip.addEventListener("keydown", event => {
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
    event.preventDefault();
    resize(current().body.offsetHeight + (event.key === "ArrowUp" ? 16 : -16));
  });
}
