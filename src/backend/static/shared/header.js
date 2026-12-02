(() => {
  const header = document.querySelector('[data-desk-header]');
  const popovers = [...header.querySelectorAll('[data-desk-popover]')];
  const account = header.querySelector('.desk-account-popover');

  function close(popover, focus = false) {
    popover.open = false;
    const statusMenu = popover.querySelector('.desk-status-menu');
    if (statusMenu) statusMenu.open = false;
    if (focus) popover.querySelector('summary').focus();
  }

  for (const popover of popovers) {
    popover.addEventListener('toggle', () => {
      if (popover.open) {
        for (const other of popovers) if (other !== popover) close(other);
      } else close(popover);
    });
    popover.querySelector('[data-close-popover]')?.addEventListener('click', () => close(popover, true));
  }
  document.addEventListener('click', event => {
    for (const popover of popovers) if (popover.open && !popover.contains(event.target)) close(popover);
  });
  header.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const current = popovers.find(popover => popover.open && popover.contains(event.target));
    if (!current) return;
    const statusMenu = current.querySelector('.desk-status-menu[open]');
    if (statusMenu && statusMenu.contains(event.target)) {
      statusMenu.open = false;
      statusMenu.querySelector('summary').focus();
    } else close(current, true);
  });

  if (account) {
    const buttons = [...account.querySelectorAll('[data-pick-status]')];
    const key = 'ticats.presence.' + header.dataset.staffId;
    const avatar = account.querySelector('[data-current-status]');
    const summary = account.querySelector('summary');
    const name = account.querySelector('[data-account-name]').textContent;
    function setStatus(status) {
      const active = buttons.find(button => button.dataset.pickStatus === status) || buttons[0];
      avatar.dataset.status = active.dataset.pickStatus;
      summary.setAttribute('aria-label', '내 계정 ' + name + ' · ' + active.textContent.trim());
      for (const button of buttons) button.setAttribute('aria-pressed', String(active === button));
    }
    try { setStatus(localStorage.getItem(key)); } catch { setStatus('online'); }
    for (const button of buttons) button.addEventListener('click', () => {
      const status = button.dataset.pickStatus;
      try { localStorage.setItem(key, status); } catch { /* Use in-memory display on this page. */ }
      setStatus(status);
      close(account, true);
    });
    window.addEventListener('storage', event => { if (event.key === key) setStatus(event.newValue); });
  }

  const logout = header.querySelector('#desk-logout-confirm');
  if (logout) {
    header.querySelector('#desk-logout').addEventListener('click', () => {
      close(account);
      logout.showModal();
    });
    logout.querySelector('[data-cancel-logout]').addEventListener('click', () => logout.close());
    logout.addEventListener('close', () => account.querySelector('summary').focus());
  }

  const notifications = header.querySelector('[data-notifications-url]');
  if (!notifications) return;
  const bell = notifications.querySelector('summary');
  const badge = notifications.querySelector('[data-alert-count]');
  const counter = notifications.querySelector('[data-alert-heading-count]');
  const message = notifications.querySelector('[data-alert-message]');
  const list = notifications.querySelector('[data-alert-list]');
  const followupBadge = document.querySelector('[data-followup-badge]');
  const icons = { transfer: 'desk-transfer', review: 'desk-inbox', followup: 'desk-clock', assignment: 'desk-person' };
  const timeFormat = new Intl.DateTimeFormat('ko-KR', { dateStyle: 'short', timeStyle: 'short', timeZone: 'Asia/Seoul' });
  let items = null;
  let previous = '';
  let loading = false;

  function element(tag, className, value) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value) node.textContent = value;
    return node;
  }

  function notificationRow(item) {
    const row = element('li');
    const link = element('a');
    link.href = item.url;
    if (item.unread && item.read_url) {
      link.addEventListener('click', () => {
        const csrf = header.querySelector('[name="csrfmiddlewaretoken"]')?.value;
        if (csrf) fetch(item.read_url, { method: 'POST', headers: { 'X-CSRFToken': csrf }, keepalive: true }).catch(() => {});
      });
    }
    const icon = element('span', 'desk-alert-icon');
    icon.setAttribute('aria-hidden', 'true');
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    const use = document.createElementNS(svg.namespaceURI, 'use');
    use.setAttribute('href', '#' + icons[item.kind]);
    svg.append(use);
    icon.append(svg);
    const time = element('time', 'desk-alert-time', timeFormat.format(new Date(item.occurred_at)));
    time.dateTime = item.occurred_at;
    if (item.unread) time.setAttribute('data-new', '');
    link.append(icon, element('span', 'desk-alert-kind', item.label), time,
      element('strong', 'desk-alert-title', item.title), element('span', 'desk-alert-body', item.body));
    row.append(link);
    return row;
  }

  function render() {
    if (!items) return;
    const now = Date.now();
    const visible = items.filter(item => Date.parse(item.occurred_at) <= now);
    const signature = JSON.stringify(visible);
    if (signature === previous) return;
    previous = signature;
    const unread = visible.filter(item => item.unread);
    const count = unread.length;
    const activeLink = list.contains(document.activeElement) && document.activeElement.closest('a');
    const scroll = list.scrollTop;
    list.replaceChildren(...visible.map(notificationRow));
    if (activeLink) {
      const match = [...list.querySelectorAll('a')].find(link => link.href === activeLink.href);
      (match || list).focus({ preventScroll: true });
    }
    list.scrollTop = scroll;
    list.hidden = !visible.length;
    message.textContent = '표시할 알림이 없습니다.';
    message.hidden = !!visible.length;
    bell.setAttribute('aria-label', count ? '알림 · 새 알림 ' + count + '건' : '알림');
    badge.hidden = counter.hidden = !count;
    badge.textContent = count > 99 ? '99+' : String(count);
    counter.textContent = '새 알림 ' + count + '건';
    if (followupBadge) {
      const total = new Set(unread.map(item => item.tracked_ticket).filter(Boolean)).size;
      followupBadge.textContent = String(total);
      followupBadge.hidden = !total;
      followupBadge.setAttribute('aria-label', '업데이트가 있는 추적 티켓 ' + total + '건');
    }
  }

  async function refresh() {
    if (loading) return;
    loading = true;
    try {
      const response = await fetch(notifications.dataset.notificationsUrl);
      if (!response.ok) throw new Error();
      items = (await response.json()).items;
      render();
    } catch {
      if (!items) message.textContent = '알림을 불러오지 못했습니다. 메뉴를 다시 열어 주세요.';
    } finally { loading = false; }
  }
  refresh();
  notifications.addEventListener('toggle', () => { if (notifications.open) refresh(); });
  window.addEventListener('focus', refresh);
  window.addEventListener('pageshow', event => { if (event.persisted) refresh(); });
  window.setInterval(() => { if (!document.hidden) refresh(); }, 30000);
  window.setInterval(render, 1000);
})();
