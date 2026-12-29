const dropZone = document.querySelector('[data-policy-drop]');
if (dropZone) {
  const input = dropZone.querySelector('input[type="file"]');
  const status = dropZone.querySelector('[role="status"]');
  const prompt = dropZone.querySelector('[data-drop-prompt]');
  const progress = dropZone.querySelector('[data-upload-progress]');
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
      error = '문서 파일 한 개를 선택해 주세요.';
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
    if (!input.disabled && dropZone.contains(event.target)) select(event.dataTransfer.files, true);
  });
  document.addEventListener('dragend', resetDrag);
  window.addEventListener('blur', resetDrag);
  dropZone.addEventListener('click', event => {
    if (!event.target.closest('input, label')) input.click();
  });
  input.addEventListener('change', () => select(input.files, false));
  const submit = input.form.querySelector('button[type="submit"]');
  function sendFile(url, body) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open('POST', url);
      xhr.timeout = 120000;
      xhr.upload.onprogress = event => {
        if (!event.lengthComputable || !event.total) return;
        const percent = Math.floor(event.loaded * 100 / event.total);
        progress.value = percent;
        status.textContent = '파일 전송 중 · ' + percent + '%';
      };
      xhr.onload = () => resolve(xhr.status >= 200 && xhr.status < 300);
      xhr.onerror = xhr.ontimeout = xhr.onabort = reject;
      xhr.send(body);
    });
  }

  async function uploadDirect(file) {
    progress.hidden = false;
    progress.removeAttribute('value');
    status.textContent = '파일 정보 확인 중';
    const fields = new FormData(input.form);
    fields.delete(input.name);
    const hash = await crypto.subtle.digest('SHA-256', await file.arrayBuffer());
    const prepare = new FormData();
    fields.forEach((value, name) => prepare.append(name, value));
    prepare.set('upload_step', 'prepare');
    prepare.set('filename', file.name);
    prepare.set('size', String(file.size));
    prepare.set('sha256', Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join(''));
    const response = await fetch(input.form.action, {
      method: 'POST', body: prepare, redirect: 'error', signal: AbortSignal.timeout(30000),
    });
    const post = await response.json();
    if (!response.ok) return post.error || '문서 정보를 다시 확인해 주세요.';

    const body = new FormData();
    Object.entries(post.fields).forEach(([name, value]) => body.append(name, value));
    body.append('file', file, 'document');
    status.textContent = '파일 전송 중';
    if (!await sendFile(post.url, body)) return '임시 저장에 실패했습니다. 다시 등록해 주세요.';
    progress.removeAttribute('value');
    status.textContent = '파일 전송 완료 · 원본 확인 및 저장 중';

    // Submit the same metadata, without the file, through the usual CSRF-protected view.
    const complete = document.createElement('form');
    complete.method = 'post';
    complete.action = input.form.action;
    fields.set('upload_step', 'complete');
    fields.set('upload_ticket', post.ticket);
    fields.forEach((value, name) => {
      const hidden = document.createElement('input');
      hidden.type = 'hidden';
      hidden.name = name;
      hidden.value = value;
      complete.append(hidden);
    });
    document.body.append(complete);
    complete.submit();
    complete.remove();
  }

  input.form.addEventListener('submit', async event => {
    if (submit.disabled) return event.preventDefault();
    if (!event.defaultPrevented && input.files[0]) {
      submit.disabled = true;
      status.textContent = '문서를 업로드하고 있습니다.';
      status.removeAttribute('data-error');
      if (!input.form.hasAttribute('data-direct-upload')) return;
      event.preventDefault();
      const file = input.files[0];
      const controls = Array.from(input.form.elements).filter(control => !control.disabled);
      const result = uploadDirect(file);
      controls.forEach(control => { control.disabled = true; });
      const error = await result.catch(() => '업로드에 실패했습니다. 인증과 연결 상태를 확인해 주세요.');
      controls.forEach(control => { control.disabled = false; });
      if (error) {
        progress.hidden = true;
        submit.disabled = false;
        status.setAttribute('data-error', '');
        status.textContent = error;
      }
    }
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted && submit.disabled) {
      submit.disabled = false;
      if (progress) progress.hidden = true;
      status.textContent = '';
    }
  });
}
