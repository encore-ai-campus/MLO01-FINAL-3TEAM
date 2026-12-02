const filters = document.getElementById('analytics-filters');
if (filters) {
  filters.addEventListener('change', () => filters.requestSubmit());
  filters.querySelector('button').hidden = true;
}

function showChartTooltip(plot, tooltip, anchor, label, values) {
  const title = document.createElement('strong');
  title.textContent = label;
  tooltip.replaceChildren(title, ...values.map(value => {
    const line = document.createElement('div');
    line.textContent = value;
    return line;
  }));
  tooltip.hidden = false;
  const bounds = plot.getBoundingClientRect();
  const offset = 10;
  tooltip.style.left = Math.max(0, Math.min(anchor.x - bounds.left + offset, bounds.width - tooltip.offsetWidth)) + 'px';
  const above = anchor.y - bounds.top - tooltip.offsetHeight - offset;
  tooltip.style.top = (above >= 0 ? above : anchor.y - bounds.top + offset) + 'px';
}

for (const chart of document.querySelectorAll('[data-hover-chart]')) {
  const plot = chart.querySelector('.analytics-hover-plot');
  const svg = plot.querySelector('svg');
  const tooltip = plot.querySelector('.analytics-chart-tooltip');
  const columns = [...chart.querySelectorAll('thead th')].slice(1).map(cell => cell.textContent.trim());
  const names = chart.dataset.hoverChart === 'daily' ? ['신규 접수', '답변완료'] : columns;
  const samples = [...chart.querySelectorAll('tbody tr')].map(row => {
    const [label, ...values] = [...row.cells].map(cell => cell.textContent.trim());
    return {label, counts: new Map(columns.map((name, index) => [name, values[index]])), points: []};
  });
  for (const point of svg.querySelectorAll('[data-point-index]')) {
    samples[Number(point.dataset.pointIndex)]?.points.push(point);
  }
  if (!samples.length || samples.some(sample => !sample.points.length)) continue;

  let current = -1;

  function clearHighlight() {
    for (const point of samples[current]?.points ?? []) {
      point.classList.remove('analytics-hover-point', 'is-overlap');
    }
    current = -1;
    tooltip.hidden = true;
  }

  function highlight(index) {
    if (index === current) return;
    const matrix = svg.getScreenCTM();
    if (!matrix) return;
    clearHighlight();
    current = index;
    const {label, counts, points} = samples[index];
    for (const [i, point] of points.entries()) {
      point.classList.add('analytics-hover-point');
      const overlap = points.slice(i + 1).some(next => next.cy.baseVal.value === point.cy.baseVal.value);
      point.classList.toggle('is-overlap', overlap);
    }
    const x = points[0].cx.baseVal.value;
    const y = Math.min(...points.map(point => point.cy.baseVal.value));
    const anchor = new DOMPoint(x, y).matrixTransform(matrix);
    showChartTooltip(plot, tooltip, anchor, label, names.map(name => `${name} ${counts.get(name) ?? '—'}`));
  }

  svg.addEventListener('pointermove', event => {
    const matrix = svg.getScreenCTM();
    if (!matrix) return;
    const {x, y} = new DOMPoint(event.clientX, event.clientY).matrixTransform(matrix.inverse());
    if (x < 47 || x > 590 || y < 40 || y > 214) {
      clearHighlight();
      return;
    }
    const nearest = samples.reduce((best, sample, index) =>
      Math.abs(sample.points[0].cx.baseVal.value - x) < Math.abs(samples[best].points[0].cx.baseVal.value - x) ? index : best, 0);
    highlight(nearest);
  });
  svg.addEventListener('pointerleave', clearHighlight);
  svg.addEventListener('blur', clearHighlight);
  svg.addEventListener('keydown', event => {
    if (event.key === 'Escape') clearHighlight();
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    event.preventDefault();
    const next = current < 0 ? 0 : current + (event.key === 'ArrowLeft' ? -1 : 1);
    highlight(Math.max(0, Math.min(next, samples.length - 1)));
  });
}

for (const chart of document.querySelectorAll('[data-hover-donut]')) {
  const plot = chart.querySelector('.analytics-hover-plot');
  const donut = plot.querySelector('.analytics-donut');
  const tooltip = plot.querySelector('.analytics-chart-tooltip');
  const rows = [...chart.querySelectorAll('[data-donut-count]')].map(row => ({
    count: Number(row.dataset.donutCount),
    label: row.children[1].textContent.trim(),
    value: row.children[2].textContent.trim(),
  })).filter(row => row.count > 0);
  const total = rows.reduce((sum, row) => sum + row.count, 0);
  let cumulative = 0;
  const segments = rows.map(row => {
    const start = cumulative / total;
    cumulative += row.count;
    return {...row, start, end: cumulative / total};
  });
  if (!segments.length) continue;

  let current = -1;

  function clearHighlight() {
    current = -1;
    donut.style.removeProperty('--donut-dim');
    tooltip.hidden = true;
  }

  function highlight(index) {
    if (index === current) return;
    current = index;
    const {start, end, label, value} = segments[index];
    const dim = 'rgb(255 255 255 / 68%)';
    donut.style.setProperty('--donut-dim', `conic-gradient(${dim} 0turn ${start}turn, transparent ${start}turn ${end}turn, ${dim} ${end}turn 1turn)`);
    const bounds = donut.getBoundingClientRect();
    const radius = (bounds.width + donut.firstElementChild.getBoundingClientRect().width) / 4;
    const midpoint = Math.PI * (start + end);
    const anchor = {
      x: bounds.left + bounds.width / 2 + radius * Math.sin(midpoint),
      y: bounds.top + bounds.height / 2 - radius * Math.cos(midpoint),
    };
    showChartTooltip(plot, tooltip, anchor, label, [value]);
  }

  donut.addEventListener('pointermove', event => {
    const bounds = donut.getBoundingClientRect();
    const x = event.clientX - bounds.left - bounds.width / 2;
    const y = event.clientY - bounds.top - bounds.height / 2;
    const distance = Math.hypot(x, y);
    const innerRadius = donut.firstElementChild.getBoundingClientRect().width / 2;
    if (distance < innerRadius || distance > bounds.width / 2) {
      clearHighlight();
      return;
    }
    const turn = (Math.atan2(x, -y) / (2 * Math.PI) + 1) % 1;
    highlight(segments.findIndex(segment => turn < segment.end));
  });
  donut.addEventListener('pointerleave', clearHighlight);
  donut.addEventListener('blur', clearHighlight);
  donut.addEventListener('keydown', event => {
    if (event.key === 'Escape') clearHighlight();
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    event.preventDefault();
    const next = current < 0 ? 0 : current + (event.key === 'ArrowLeft' ? -1 : 1);
    highlight(Math.max(0, Math.min(next, segments.length - 1)));
  });
}
