const dropZone = document.querySelector('[data-policy-drop]');
if (dropZone) {
  const input = dropZone.querySelector('input[type="file"]');
  const status = dropZone.querySelector('[role="status"]');
  const prompt = dropZone.querySelector('[data-drop-prompt]');
  const idlePrompt = prompt.textContent;
  const allowed = input.accept.split(',');
  let dragDepth = 0;

  function showDrag(state) {
    if (state === dropZone.dataset.drag) return;
    if (state) {
      dropZone.dataset.drag = state;
      prompt.textContent = state === 'over' ? '지금 놓으면 파일이 첨부됩니다' : '파일을 이 영역으로 끌어오세요';
    } else {
      delete dropZone.dataset.drag;
      prompt.textContent = idlePrompt;
    }
  }

  function resetDrag() {
    dragDepth = 0;
    showDrag();
  }

  function select(files, dropped) {
    const file = files[0];
    let error = '';
    if (Array.from(files).some(item => !allowed.some(ext => item.name.toLowerCase().endsWith(ext)))) {
      error = input.dataset.unsupported;
    } else if (files.length !== 1) {
      error = '규정 파일 한 개를 선택해 주세요.';
    } else if (!file.size || file.size > Number(input.dataset.maxSize)) {
      error = input.dataset.sizeError;
    }
    if (error) {
      input.value = '';
      input.setAttribute('aria-invalid', 'true');
    } else {
      if (dropped) input.files = files;
      input.removeAttribute('aria-invalid');
    }
    input.setCustomValidity(error);
    status.toggleAttribute('data-error', Boolean(error));
    status.textContent = error || ('선택한 파일 · ' + file.name);
    if (error) input.reportValidity();
  }

  // External file drags can enter and leave child elements separately.
  function hasFiles(event) {
    return Array.from(event.dataTransfer.types).includes('Files');
  }

  function highlight(event) {
    const inside = dropZone.contains(event.target);
    event.preventDefault();
    event.dataTransfer.dropEffect = inside ? 'copy' : 'none';
    showDrag(inside ? 'over' : 'ready');
  }

  document.addEventListener('dragenter', event => {
    if (!hasFiles(event)) return;
    dragDepth += 1;
    highlight(event);
  });
  document.addEventListener('dragover', event => {
    if (hasFiles(event)) highlight(event);
  });
  document.addEventListener('dragleave', event => {
    if (!hasFiles(event)) return;
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) showDrag();
  });
  document.addEventListener('drop', event => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    resetDrag();
    if (dropZone.contains(event.target)) select(event.dataTransfer.files, true);
  });
  document.addEventListener('dragend', resetDrag);
  window.addEventListener('blur', resetDrag);
  dropZone.addEventListener('click', event => {
    if (!event.target.closest('input, label')) input.click();
  });
  input.addEventListener('change', () => select(input.files, false));
  const submit = input.form.querySelector('button[type="submit"]');
  input.form.addEventListener('submit', event => {
    if (submit.disabled) return event.preventDefault();
    if (!event.defaultPrevented && input.files[0]?.name.toLowerCase().endsWith('.pdf')) {
      submit.disabled = true;
      status.textContent = 'PDF를 업로드하고 있습니다.';
    }
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted && submit.disabled) {
      submit.disabled = false;
      status.textContent = '';
    }
  });
}
