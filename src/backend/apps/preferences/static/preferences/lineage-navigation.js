function ordinaryClick(event) {
  return event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey;
}

const lineageSteps = [...document.querySelectorAll('[data-lineage-step]')];
const lineagePanels = [...document.querySelectorAll('[data-lineage-panel]')];

const traceGraph = document.querySelector('[data-trace-graph]');
if (traceGraph) {
  const links = [...traceGraph.querySelectorAll('[data-trace-node], [data-trace-edge]')];
  const details = [...traceGraph.querySelectorAll('[data-trace-detail]')];

  function showTraceDetail(hash, focus = false) {
    const selected = details.find(panel => '#' + panel.id === hash) ?? details[0];
    for (const panel of details) panel.hidden = panel !== selected;
    for (const link of links) {
      if (link.hash === '#' + selected.id) link.setAttribute('aria-current', 'true');
      else link.removeAttribute('aria-current');
    }
    if (focus) selected.focus();
  }

  for (const link of links) {
    link.addEventListener('click', event => {
      if (!ordinaryClick(event)) return;
      event.preventDefault();
      if (location.hash !== link.hash) history.pushState(null, '', link.hash);
      showTraceDetail(link.hash, true);
    });
  }
  showTraceDetail(location.hash);
  window.addEventListener('hashchange', () => showTraceDetail(location.hash));
}

if (lineageSteps.length) {
  function showLineageStep(key) {
    const selected = lineageSteps.find(link => link.dataset.lineageStep === key) ?? lineageSteps[0];
    for (const link of lineageSteps) {
      if (link === selected) link.setAttribute('aria-current', 'step');
      else link.removeAttribute('aria-current');
    }
    for (const panel of lineagePanels) {
      panel.hidden = panel.dataset.lineagePanel !== selected.dataset.lineageStep;
    }
  }

  for (const link of lineageSteps) {
    link.addEventListener('click', event => {
      if (!ordinaryClick(event)) return;
      event.preventDefault();
      if (link.getAttribute('aria-current') === 'step') return;
      history.pushState(null, '', link.href);
      showLineageStep(link.dataset.lineageStep);
    });
  }
  window.addEventListener('popstate', () => {
    showLineageStep(new URL(location.href).searchParams.get('step'));
  });
}

for (const comparison of document.querySelectorAll('[data-lineage-fields]')) {
  const panels = [...comparison.querySelectorAll('.lineage-comparison pre code')];
  if (panels.length !== 2) continue;

  const [bronze, silver] = panels.map(panel => JSON.parse(panel.textContent));
  const gateway = bronze.raw_payload_json?.d != null;
  const raw = gateway ? bronze.raw_payload_json.d : bronze.raw_payload_json;
  if (!raw) continue;
  const bodyVisible = comparison.hasAttribute('data-body-visible');
  let bodyStatus = '마스킹 유지';
  if (bodyVisible) {
    if (typeof raw.content !== 'string' || typeof silver.body_text !== 'string') {
      bodyStatus = '비교할 본문 기록 없음';
    } else if (raw.content === silver.body_text) {
      bodyStatus = '변경 없음';
    } else if (raw.content.trim() === silver.body_text) {
      bodyStatus = '앞뒤 공백만 변경';
    } else {
      bodyStatus = '본문 변경';
    }
  }
  comparison.querySelector('[data-body-status]').textContent = bodyStatus;
  const lines = panels.map((panel, side) => {
    const values = panel.textContent.split('\n');
    panel.replaceChildren();
    return values.map((value, lineIndex) => {
      const row = document.createElement('span');
      row.className = 'lineage-json-line';
      const topLevel = /^ {2}"([^"]+)":/.exec(value)?.[1];
      const nested = side === 0 && (gateway ? /^ {6}"([^"]+)":/ : /^ {4}"([^"]+)":/).exec(value)?.[1];
      const key = topLevel || (nested ? (gateway ? 'd.' : '') + nested : undefined);
      row.textContent = value;
      if (lineIndex) panel.append('\n');
      panel.append(row);
      return { row, key };
    });
  });

  const controls = comparison.querySelector('[data-field-controls]');
  const previous = comparison.querySelector('[data-field-previous]');
  const next = comparison.querySelector('[data-field-next]');
  const buttons = [...comparison.querySelectorAll('[data-field-select]')].filter(button => {
    const target = button.dataset.silverField;
    if (target === 'body_text' && !bodyVisible) return true;
    const sources = button.dataset.fieldSelect.split(' ');
    const equal = sources.length === 1 && sources[0] === target &&
      Object.hasOwn(bronze, target) && Object.hasOwn(silver, target) && bronze[target] === silver[target];
    if (equal) button.closest('tr').hidden = true;
    return !equal;
  });
  let selected = -1;

  function select(index) {
    selected = index;
    const button = buttons[index];
    const keys = [button.dataset.fieldSelect.split(' '), [button.dataset.silverField]];
    buttons.forEach((button, position) => {
      button.setAttribute('aria-pressed', String(index === position));
      button.closest('tr').classList.toggle('lineage-field-current', index === position);
    });
    previous.disabled = index <= 0;
    next.disabled = index === buttons.length - 1;
    lines.forEach((panelLines, side) => {
      panelLines.forEach(({ row, key }) => {
        row.classList.toggle('lineage-json-focus', keys[side].includes(key));
      });
    });
  }

  buttons.forEach((button, index) => {
    button.disabled = false;
    button.addEventListener('click', () => select(index));
  });
  previous.addEventListener('click', () => select(selected - 1));
  next.addEventListener('click', () => select(selected + 1));
  controls.hidden = buttons.length < 2;
  if (buttons.length) {
    select(Math.max(0, buttons.findIndex(button => button.dataset.silverField === 'body_text')));
  }
}
