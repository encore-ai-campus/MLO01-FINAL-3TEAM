const notice = document.querySelector('[data-settings-notice]');
const remoteDialog = document.querySelector('[data-settings-remote]');
const remoteBody = remoteDialog.querySelector('[data-settings-remote-body]');
const remoteError = remoteDialog.querySelector('[data-settings-dialog-error]');
const noticeKeys = ['saved', 'published', 'changed', 'updated', 'deleted', 'category_action'];
let noticeTimer;
let fetchingDialog = false;

function showNotice(message, error = false) {
  clearTimeout(noticeTimer);
  notice.textContent = message;
  notice.hidden = false;
  notice.setAttribute('role', error ? 'alert' : 'status');
  noticeTimer = setTimeout(() => { notice.hidden = true; }, error ? 6500 : 3600);
}

if (!notice.hidden) {
  showNotice(notice.textContent.trim());
  const url = new URL(location.href);
  for (const key of noticeKeys) url.searchParams.delete(key);
  history.replaceState(history.state, '', url);
}

function rememberInvoker(dialog, button) {
  dialog.addEventListener('close', () => button.focus({preventScroll: true}), {once: true});
}

function refreshSettings(next, rename) {
  const currentName = name => rename && name === rename.previous ? rename.name : name;
  for (const current of document.querySelectorAll('[data-settings-refresh]')) {
    const key = current.dataset.settingsRefresh;
    const replacement = next.querySelector(`[data-settings-refresh="${CSS.escape(key)}"]`);
    if (!replacement) continue;
    if (key === 'policy-categories') {
      const selected = currentName(current.querySelector('select').value);
      const updated = replacement.querySelector('select');
      // Never let the browser pick a different category after the selected one is removed.
      updated.value = Array.from(updated.options).some(option => option.value === selected) ? selected : '';
    } else if (key === 'policy-library') {
      replacement.querySelector('[name="q"]').value = current.querySelector('[name="q"]').value;
      const folders = new Map(Array.from(current.querySelectorAll('details'),
        folder => [currentName(folder.querySelector('summary').textContent), folder.open]));
      for (const folder of replacement.querySelectorAll('details')) {
        const name = folder.querySelector('summary').textContent;
        if (folders.has(name)) folder.open = folders.get(name);
      }
    }
    current.replaceWith(replacement);
  }
}

function loadDialog(page, url) {
  const content = page.querySelector('[data-settings-modal-content]');
  if (!content) return false;
  remoteDialog.dataset.settingsSize = content.dataset.settingsSize || '';
  for (const form of content.querySelectorAll('form')) {
    form.setAttribute('action', new URL(form.getAttribute('action') || url, url));
  }
  for (const link of content.querySelectorAll('a[data-settings-modal]')) {
    link.setAttribute('href', new URL(link.getAttribute('href'), url));
  }
  remoteDialog.querySelector('h2').textContent = page.querySelector('.desk-heading h1, .desk-heading h2, .policy-heading h1')?.textContent;
  remoteBody.replaceChildren(...content.childNodes);
  remoteError.hidden = true;
  remoteBody.dispatchEvent(new Event('settings:loaded'));
  const invalid = remoteBody.querySelector('[aria-invalid="true"]');
  if (invalid) invalid.focus();
  return true;
}

document.addEventListener('click', async event => {
  const cancel = event.target.closest('[data-cancel-delete]');
  if (cancel) {
    const panel = cancel.closest('details');
    panel.open = false;
    panel.querySelector('summary').focus();
    return;
  }
  const close = event.target.closest('[data-settings-close]');
  if (close) {
    close.closest('dialog').close();
    return;
  }

  const button = event.target.closest('[data-settings-dialog]');
  if (button) {
    const dialog = document.getElementById(button.getAttribute('aria-controls'));
    rememberInvoker(dialog, button);
    dialog.showModal();
    return;
  }

  const link = event.target.closest('a[data-settings-modal]');
  if (link) {
    if (link.dataset.settingsModal === 'nested' && !remoteDialog.contains(link)) return;
    if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (fetchingDialog) return;
    fetchingDialog = true;
    try {
      const response = await fetch(link.href);
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (!response.ok || !loadDialog(page, response.url)) {
        location.assign(response.redirected ? response.url : link.href);
        return;
      }
      if (!remoteDialog.open) {
        rememberInvoker(remoteDialog, link);
        remoteDialog.showModal();
      }
    } catch {
      showNotice('설정 화면을 불러오지 못했습니다. 다시 시도해 주세요.', true);
    } finally {
      fetchingDialog = false;
    }
    return;
  }

  if (event.target instanceof HTMLDialogElement) {
    const dialog = event.target;
    const bounds = dialog.getBoundingClientRect();
    if (event.clientX < bounds.left || event.clientX > bounds.right ||
        event.clientY < bounds.top || event.clientY > bounds.bottom) dialog.close();
  }
});

for (const dialog of document.querySelectorAll('dialog[data-settings-reopen]')) {
  const button = document.querySelector(`[data-settings-dialog][aria-controls="${CSS.escape(dialog.id)}"]`);
  if (button) rememberInvoker(dialog, button);
  dialog.showModal();
  dialog.querySelector('[aria-invalid="true"]')?.focus();
}

document.addEventListener('submit', async event => {
  const form = event.target;
  const modal = remoteDialog.contains(form);
  if (!modal && !form.matches('[data-settings-inplace]')) return;
  event.preventDefault();
  if (form.hasAttribute('aria-busy')) return;
  const submit = event.submitter;
  const data = new FormData(form, submit);
  form.setAttribute('aria-busy', 'true');
  if (submit) submit.disabled = true;

  try {
    const headers = modal ? {'X-Settings-Dialog': '1'} : {};
    const response = await fetch(form.getAttribute('action') || location.href, {method: 'POST', body: data, headers});
    const page = new DOMParser().parseFromString(await response.text(), 'text/html');
    const saved = page.querySelector('[data-settings-notice]:not([hidden])');
    if (response.ok && response.redirected && saved) {
      const rename = form.hasAttribute('data-policy-rename')
        ? {previous: data.get('previous'), name: data.get('name').trim()} : null;
      const url = new URL(response.url);
      for (const key of noticeKeys) url.searchParams.delete(key);
      const current = new URL(location.href);
      let refreshed = page;
      // A modal save should keep search filters when it returns to the same list.
      if (modal && current.pathname === url.pathname &&
          (!url.searchParams.has('scope') || (current.searchParams.get('scope') || 'personal') === url.searchParams.get('scope'))) {
        if (current.search !== url.search) {
          try {
            const filtered = await fetch(current);
            if (filtered.ok && !filtered.redirected) {
              refreshed = new DOMParser().parseFromString(await filtered.text(), 'text/html');
            }
          } catch {
            // The save already succeeded. Fall back to its response.
          }
        }
      } else {
        history.replaceState(history.state, '', url);
      }
      refreshSettings(refreshed, rename);
      if (form.matches('[data-display-settings]')) {
        const sidebar = page.querySelector('nav.desk-nav');
        if (sidebar) document.querySelector('nav.desk-nav')?.replaceWith(sidebar);
      }
      if (modal && remoteDialog.open) remoteDialog.close();
      if (form.dataset.policyMove) {
        const row = document.getElementById(`policy-document-${form.dataset.policyMove}`);
        if (row) {
          row.closest('details').open = true;
          row.querySelector('.policy-version-title a')?.focus({preventScroll: true});
          row.scrollIntoView({block: 'nearest'});
        }
        showNotice(`‘${data.get('category')}’ 카테고리로 이동했습니다.`);
      } else {
        showNotice(saved.textContent.trim());
      }
      return;
    }

    if (modal && !response.redirected && loadDialog(page, response.url)) return;
    if (response.redirected) {
      location.assign(response.url);
      return;
    }
    const errors = Array.from(page.querySelectorAll('.errorlist, .desk-content [role="alert"]'));
    const message = errors.map(error => error.textContent.trim()).filter(Boolean).join(' ')
      || '저장하지 못했습니다. 입력 내용을 확인해 주세요.';
    if (modal) {
      remoteError.textContent = message;
      remoteError.hidden = false;
    } else {
      showNotice(message, true);
    }
  } catch {
    if (modal) {
      remoteError.textContent = '저장 결과를 확인할 수 없습니다. 입력 내용을 확인한 뒤 다시 시도해 주세요.';
      remoteError.hidden = false;
    } else {
      showNotice('저장 결과를 확인할 수 없습니다. 다시 시도해 주세요.', true);
    }
  } finally {
    form.removeAttribute('aria-busy');
    if (submit) submit.disabled = false;
  }
});
