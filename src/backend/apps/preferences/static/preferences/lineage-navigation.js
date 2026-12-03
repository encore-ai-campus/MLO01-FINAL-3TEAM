function ordinaryClick(event) {
  return event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey;
}

const processingRecords = document.querySelector('[data-lineage-records]');
if (processingRecords) {
  const openRecords = () => { processingRecords.open = true; };
  document.querySelector('[data-open-lineage-records]')?.addEventListener('click', event => {
    if (ordinaryClick(event)) openRecords();
  });
  if (location.hash === '#lineage-processing') openRecords();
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
  const prefix = gateway ? 'd.' : '';
  const fields = [
    [prefix + 'id', 'source_message_id', '메시지 ID 유지', 'Discord 메시지 ID를 공통 모델의 원본 ID로 저장합니다.'],
    [prefix + 'channel_id', 'source_channel_id', '채널 ID 유지', 'Discord 채널 ID를 공통 채널 필드에 저장합니다.'],
    [prefix + 'timestamp', 'occurred_at', '발생 시각 표준화', 'Discord의 발생 시각과 시스템 수신 시각을 별도로 보존합니다.'],
    [prefix + 'content', 'body_text', '본문 표준화', '본문 앞뒤 공백을 정리한 저장값을 같은 마스킹 기준으로 보여줍니다.'],
  ];

  const labels = [new Map(), new Map([
    ['occurred_at', { index: 2, text: ['발생 시각'] }],
    ['received_at', { index: 2, text: ['시스템 수신 시각'] }],
    ['body_text', { index: 3, text: [
      ...(typeof raw.content === 'string' && raw.content !== silver.body_text && raw.content.trim() === silver.body_text
        ? ['앞뒤 공백 제거됨'] : []),
      '마스킹 유지',
    ] }],
  ])];
  const lines = panels.map((panel, side) => {
    const values = panel.textContent.split('\n');
    panel.replaceChildren();
    return values.map((value, lineIndex) => {
      const row = document.createElement('span');
      row.className = 'lineage-json-line';
      const pattern = side === 1 ? /^ {2}"([^"]+)":/ : gateway ? /^ {6}"([^"]+)":/ : /^ {4}"([^"]+)":/;
      const field = pattern.exec(value)?.[1];
      const key = field && side === 0 ? prefix + field : field;
      const text = document.createElement('span');
      text.className = 'lineage-json-text';
      text.textContent = value;
      row.append(text);
      const annotation = labels[side].get(key);
      const badges = annotation?.text.map(label => {
        const badge = document.createElement('span');
        badge.className = 'lineage-field-badge';
        badge.textContent = label;
        badge.hidden = true;
        row.append(badge);
        return badge;
      }) ?? [];
      if (key) row.dataset.jsonField = key;
      if (lineIndex) panel.append('\n');
      panel.append(row);
      return { row, key, badges, annotation };
    });
  });

  const controls = comparison.querySelector('[data-field-controls]');
  const bridge = comparison.querySelector('[data-field-bridge]');
  const previous = comparison.querySelector('[data-field-previous]');
  const next = comparison.querySelector('[data-field-next]');
  const buttons = [...comparison.querySelectorAll('[data-field-select]')];
  const [source, rule, target, description] = bridge.children;
  let selected = -1;

  function select(index) {
    selected = index;
    comparison.classList.toggle('lineage-field-selected', index >= 0);
    const mapping = fields[index] ?? ['Bronze 원본', 'Silver v4', '필드 대응', '아래 표에서 필드를 선택하면 두 JSON에서 대응하는 줄을 확인할 수 있습니다.'];
    [source.textContent, target.textContent, rule.textContent, description.textContent] = mapping;
    buttons.forEach((button, position) => {
      button.setAttribute('aria-pressed', String(index === position));
      button.closest('tr').classList.toggle('lineage-field-current', index === position);
    });
    previous.disabled = index <= 0;
    next.disabled = index === fields.length - 1;
    lines.forEach((panelLines, side) => {
      panelLines.forEach(({ row, key, badges, annotation }) => {
        row.classList.toggle('lineage-json-focus', index >= 0 && key === mapping[side]);
        badges.forEach(badge => { badge.hidden = annotation.index !== index; });
      });
    });
  }

  buttons.forEach((button, index) => {
    button.disabled = false;
    button.addEventListener('click', () => select(index));
  });
  previous.addEventListener('click', () => select(selected - 1));
  next.addEventListener('click', () => select(selected + 1));
  controls.hidden = false;
  bridge.hidden = false;
  select(-1);
}
