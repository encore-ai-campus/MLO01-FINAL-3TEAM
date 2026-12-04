const filters = document.getElementById('ticket-filters');
const dialog = document.getElementById('filter-dialog');
const opener = document.getElementById('open-filters');
const clear = document.getElementById('clear-filters');
const cancel = document.getElementById('cancel-filters');
const custom = document.getElementById('custom-period');
const dates = document.getElementById('custom-dates');
const start = filters.elements.start;
const end = filters.elements.end;
const categoryPicker = createTicketCategoryPicker();

function updatePeriod() {
  dates.hidden = !custom.checked;
  start.disabled = end.disabled = !custom.checked;
  start.required = end.required = custom.checked;
  end.setCustomValidity('');
  if (custom.checked && start.value && end.value) {
    const days = (end.valueAsNumber - start.valueAsNumber) / 86400000 + 1;
    if (days < 1) end.setCustomValidity('종료일은 시작일보다 빠를 수 없습니다.');
    if (days > 365) end.setCustomValidity('최대 365일까지 조회할 수 있습니다.');
  }
}
if (typeof dialog.showModal === 'function') {
  dialog.append(filters);
  document.getElementById('inline-filters').hidden = true;
  opener.hidden = clear.hidden = cancel.hidden = false;
  opener.addEventListener('click', () => {
    filters.reset();
    categoryPicker?.restore();
    updatePeriod();
    dialog.showModal();
  });
  cancel.addEventListener('click', () => dialog.close());
  clear.addEventListener('click', () => {
    for (const checkbox of filters.querySelectorAll('input[type=checkbox]')) {
      checkbox.checked = checkbox.hasAttribute('data-default-filter');
    }
    filters.querySelector('input[name="days"]').checked = true;
    start.value = end.value = '';
    categoryPicker?.restore();
    updatePeriod();
  });
}
filters.addEventListener('input', updatePeriod);
filters.addEventListener('formdata', event => {
  for (const name of ['days', 'start', 'end']) {
    if (!event.formData.get(name)) event.formData.delete(name);
  }
});
updatePeriod();
for (const select of document.querySelectorAll('#ticket-page-size, #ticket-sort')) {
  select.addEventListener('change', () => select.form.requestSubmit());
}

const ticketTable = document.querySelector('.ticket-table');
const columns = [...ticketTable.querySelectorAll('col')];
const headers = [...ticketTable.tHead.rows[0].cells];
const grips = [];
let activeResize;
const minColumnShare = 4.5;
const minColumnShares = headers.map(header => Number(header.dataset.minShare) || minColumnShare);
const columnWidthsKey = 'ticats:ticket-list:column-widths:v1:' + ticketTable.dataset.columnOwner;

function restoreColumnWidths() {
  try {
    const widths = JSON.parse(localStorage.getItem(columnWidthsKey));
    if (Array.isArray(widths) && widths.length === columns.length
        && widths.every(width => Number.isFinite(width) && width >= minColumnShare - 0.05)
        && Math.abs(widths.reduce((total, width) => total + width, 0) - 100) < 0.1) {
      const adjusted = widths.map((width, index) => Math.max(width, minColumnShares[index]));
      const excess = adjusted.reduce((total, width, index) => total + width - widths[index], 0);
      const available = adjusted.reduce((total, width, index) => total + width - minColumnShares[index], 0);
      columns.forEach((column, index) => {
        const spare = adjusted[index] - minColumnShares[index];
        column.style.width = (adjusted[index] - excess * spare / available) + '%';
      });
    }
  } catch {
    // Keep the default widths if browser storage is unavailable or invalid.
  }
}

function saveColumnWidths() {
  try {
    localStorage.setItem(columnWidthsKey, JSON.stringify(columns.map(column => parseFloat(column.style.width))));
  } catch {
    // Resizing still works when browser storage is unavailable.
  }
}

restoreColumnWidths();

function measureBoundary(index) {
  const table = ticketTable.getBoundingClientRect().width;
  const left = headers[index].getBoundingClientRect().width;
  const right = headers[index + 1].getBoundingClientRect().width;
  const min = table * minColumnShares[index] / 100;
  const rightMin = table * minColumnShares[index + 1] / 100;
  return {table, left, total: left + right, min, max: left + right - rightMin};
}

function syncColumnGrips() {
  grips.forEach((grip, index) => {
    const {left, min, max} = measureBoundary(index);
    grip.setAttribute('aria-valuemin', Math.round(min));
    grip.setAttribute('aria-valuemax', Math.round(max));
    grip.setAttribute('aria-valuenow', Math.round(left));
    grip.setAttribute('aria-valuetext', Math.round(left) + '픽셀');
  });
}

function moveBoundary(index, width, {table, total, min, max}) {
  const left = Math.min(max, Math.max(min, width));
  columns[index].style.width = left / table * 100 + '%';
  columns[index + 1].style.width = (total - left) / table * 100 + '%';
  syncColumnGrips();
}

headers.slice(0, -1).forEach((header, index) => {
  const grip = document.createElement('span');
  grip.className = 'ticket-column-grip';
  grip.tabIndex = 0;
  grip.setAttribute('role', 'separator');
  grip.setAttribute('aria-orientation', 'vertical');
  const next = headers[index + 1];
  const nextLabel = next.querySelector('.ticket-sort-title') ? '업데이트' : next.textContent.trim();
  grip.setAttribute('aria-label', header.textContent.trim() + ' / ' + nextLabel + ' 열 경계');
  header.append(grip);
  grips.push(grip);

  grip.addEventListener('pointerdown', event => {
    if (event.button !== 0 || activeResize) return;
    activeResize = {grip, id: event.pointerId, x: event.clientX, sizes: measureBoundary(index)};
    grip.dataset.resizing = '';
    grip.setPointerCapture(event.pointerId);
  });
  grip.addEventListener('pointermove', event => {
    if (activeResize?.grip !== grip || activeResize.id !== event.pointerId) return;
    const {x, sizes} = activeResize;
    if (event.clientX === x && !activeResize.changed) return;
    activeResize.changed = true;
    moveBoundary(index, sizes.left + event.clientX - x, sizes);
  });
  grip.addEventListener('lostpointercapture', () => {
    if (activeResize?.grip !== grip) return;
    delete grip.dataset.resizing;
    if (activeResize.changed) saveColumnWidths();
    activeResize = null;
  });
  grip.addEventListener('keydown', event => {
    const sizes = measureBoundary(index);
    const widths = {ArrowLeft: sizes.left - 16, ArrowRight: sizes.left + 16, Home: sizes.min, End: sizes.max};
    if (!Object.hasOwn(widths, event.key)) return;
    event.preventDefault();
    moveBoundary(index, widths[event.key], sizes);
    saveColumnWidths();
  });
});
new ResizeObserver(syncColumnGrips).observe(ticketTable);
syncColumnGrips();

// Keep server-rendered relative dates current while the same page remains open.
const kst = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23'
});
function refreshTimes() {
  const now = Date.now();
  const today = kst.format(now);
  for (const element of document.querySelectorAll('time[data-relative]')) {
    const instant = Date.parse(element.dateTime);
    const minutes = Math.floor((now - instant) / 60000);
    const hours = Math.floor(minutes / 60);
    const days = Math.floor(hours / 24);
    const date = kst.format(instant);
    let text;
    if (minutes < 1) text = '1분 미만';
    else if (minutes < 60) text = minutes + '분 전';
    else if (hours < 24) text = hours + '시간 전';
    else if (days <= 7) text = days + '일 전';
    else if (date.slice(0, 4) !== today.slice(0, 4)) text = '지난해';
    else if (date.slice(5, 7) !== today.slice(5, 7)) text = '지난달';
    else text = '지난주';
    element.textContent = text;
  }
}
setInterval(refreshTimes, 30000);
