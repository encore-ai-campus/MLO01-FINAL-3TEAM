'use strict';

const STORAGE_KEY = 'operator-console:demo:v1';
const sections = {
  monitor: ['서버 관제', '업무 웹, AI 모델과 데이터 파이프라인의 상태를 확인합니다.'],
  deploy: ['서버 배포', '서비스별 버전을 배포하고 이전 정상 버전으로 되돌릴 수 있습니다.'],
  incident: ['오류 대응', '경보를 확인하고 담당자, 조치 내역과 진행 상태를 기록합니다.'],
  customer: ['고객사 관리', '고객사를 등록하거나 삭제하고 최초 슈퍼 어드민 초대 상태를 확인합니다.'],
};
const services = {
  web: { name: '업무 웹', release: 'v1.12.0', active: 'v1.11.4', previous: 'v1.11.3', unit: '요청/분', flow: [1272, 1310, 1254, 1385, 1360, 1440, 1390, 1500, 1460, 1510, 1415, 1426], error: 0.18, latency: 186, color: '#3b4654' },
  model: { name: 'AI 모델', release: 'v2.8.0', active: 'v2.7.2', previous: 'v2.7.1', unit: '추론/분', flow: [401, 430, 420, 481, 441, 484, 435, 464, 449, 458, 381, 412], error: 0.36, latency: 292, color: '#625479' },
  pipeline: { name: '데이터 파이프라인', release: 'v1.7.0', active: 'v1.6.3', previous: 'v1.6.2', unit: '이벤트/분', flow: [2620, 3010, 2780, 3240, 2870, 2630, 2760, 3180, 2800, 3110, 3000, 2840], error: 0.72, latency: 428, color: '#357060' },
};
const ranges = {
  1: { label: '최근 1시간', ticks: ['55분 전', '40분 전', '25분 전', '10분 전', '현재'], flow: 1, error: 1, latency: 1 },
  6: { label: '최근 6시간', ticks: ['6시간 전', '4시간 전', '3시간 전', '1시간 전', '현재'], flow: .87, error: .82, latency: .94 },
  24: { label: '최근 24시간', ticks: ['24시간 전', '18시간 전', '12시간 전', '6시간 전', '현재'], flow: .78, error: .71, latency: .88 },
};
const grafanaBoards = [
  ['파이프라인', 'voc-pipeline/pipeline'],
  ['AI 추론', 'voc-inference/inference'],
  ['카나리 배포', 'voc-deployment/deployment'],
];
const operationStatuses = { running: ['진행 중', 'info'], success: ['성공', 'good'], failed: ['실패', 'bad'] };
const incidentStatuses = { open: ['접수', 'bad'], working: ['대응 중', 'warn'], closed: ['해결', 'good'] };
const stepAfter = { open: 'working', working: 'closed' };
const main = document.querySelector('#main');
const dialog = document.querySelector('#dialog');
const notice = document.querySelector('#notice');
const number = new Intl.NumberFormat('ko-KR');
const date = new Intl.DateTimeFormat('ko-KR', {
  month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
});

function seed() {
  const reference = Date.UTC(2026, 10, 30, 1, 42);
  return {
    active: Object.fromEntries(Object.entries(services).map(([id, service]) => [id, service.active])),
    operations: Object.entries(services).map(([id, service], index) => ({
      id: 'seed-' + id, service: id, type: 'deploy', from: service.previous, to: service.active,
      status: 'success', createdAt: reference - (index + 1) * 19 * 60_000,
    })),
    incidents: [
      { id: 'INC-1042', service: 'pipeline', title: '수집 지연 임계치 초과', severity: '주의',
        description: '데이터 파이프라인의 수집 지연이 시연 임계치를 초과했습니다. 최근 버전 변경과 처리 지표를 확인하세요.',
        status: 'open', assignee: '', note: '', createdAt: reference - 8 * 60_000 },
      { id: 'INC-1041', service: 'model', title: 'AI 추론 응답 지연', severity: '주의',
        description: 'AI 추론 P95 응답 시간이 상승했습니다. 현행 버전의 배포 이력과 응답 지표를 확인하세요.',
        status: 'working', assignee: '이운영', note: '추론 시간대를 확인하고 있습니다.', createdAt: reference - 24 * 60_000 },
      { id: 'INC-1040', service: 'web', title: '업무 웹 오류율 증가', severity: '주의',
        description: '업무 웹의 일시적인 오류율 증가를 확인했습니다.',
        status: 'closed', assignee: '김운영', note: '오류율이 정상 범위로 돌아온 것을 확인했습니다.', createdAt: reference - 65 * 60_000 },
    ],
    customers: [{ id: 'CO-001', name: '다온스테이', email: 'admin@daonstay.example', invitedAt: reference - 82 * 60_000 }],
  };
}

function readState() {
  try {
    const saved = localStorage.getItem(STORAGE_KEY);
    return saved ? JSON.parse(saved) : seed();
  } catch {
    return seed();
  }
}

let state = readState();
let range = '1';
let monitorService = 'web';
let notificationTimer;
let completionTimer;
let chartObserver;

function save(next) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    state = next;
  } catch {
    throw new Error('브라우저 저장 공간을 사용할 수 없습니다.');
  }
}

function resolveOperations(next) {
  const ready = next.operations.filter(item => item.status === 'running' && item.completeAt <= Date.now());
  for (const item of ready) {
    item.status = item.willFail ? 'failed' : 'success';
    if (item.status === 'success') next.active[item.service] = item.to;
  }
  return ready;
}

function schedule() {
  clearTimeout(completionTimer);
  const pending = state.operations.filter(item => item.status === 'running');
  if (!pending.length) return;
  const due = Math.min(...pending.map(item => item.completeAt));
  completionTimer = setTimeout(() => {
    refresh();
    updateOperationViews();
  }, Math.max(0, due - Date.now()));
}

function refresh() {
  state = readState();
  if (resolveOperations(state).length) {
    try {
      save(state);
    } catch (error) {
      showNotice(error.message);
    }
  }
  schedule();
}

function showNotice(message) {
  clearTimeout(notificationTimer);
  notice.textContent = message;
  notificationTimer = setTimeout(() => { notice.textContent = ''; }, 3800);
}

function route() {
  const [candidate, selection] = location.hash.slice(1).split('/');
  return { section: Object.hasOwn(sections, candidate) ? candidate : 'monitor', selection };
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, character => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[character]);
}

function badge(label, tone = '') {
  return `<span class="badge ${tone}">${label}</span>`;
}

function definition(items) {
  return `<dl class="definition">${items.map(([term, value]) => `<dt>${term}</dt><dd>${value}</dd>`).join('')}</dl>`;
}

function panelHeader(title, subtitle = '', action = '') {
  return `<div class="panel-head"><div><h2>${title}</h2>${subtitle ? `<p class="section-subtitle">${subtitle}</p>` : ''}</div>${action}</div>`;
}

function table(label, headers, rows) {
  return `<div class="table-wrap"><table aria-label="${label}"><thead><tr>${headers.map(header => `<th scope="col">${header}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(row => `<tr>${row.map(cell => `<td>${cell}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}

function serviceHealth(id) {
  if (state.operations.some(item => item.service === id && item.status === 'running')) return ['배포 중', 'info'];
  if (state.incidents.some(item => item.service === id && item.status !== 'closed')) return ['주의', 'warn'];
  return ['정상', 'good'];
}

function metrics(id) {
  const service = services[id];
  const period = ranges[range];
  return {
    flow: service.flow.map((point, index) => Math.round(point * period.flow + (1 - period.flow) * 260 * Math.sin(index * 1.24))),
    error: (service.error * period.error).toFixed(2) + '%',
    latency: Math.round(service.latency * period.latency) + ' ms',
  };
}

function eventLink(incident) {
  return `<li><a href="#incident/${incident.id}"><span><strong>${incident.title}</strong>
    <small>${services[incident.service].name} · ${date.format(incident.createdAt)}</small></span>${badge(...incidentStatuses[incident.status])}</a></li>`;
}

function monitorView() {
  const [title, description] = sections.monitor;
  const selectedMetrics = metrics(monitorService);
  const selectedService = services[monitorService];
  const activeAlerts = state.incidents.filter(item => item.status !== 'closed');
  const serviceButtons = Object.entries(services).map(([id, service]) => {
    const rate = metrics(id).flow.at(-1);
    return `<button type="button" class="service" data-service="${id}" aria-pressed="${id === monitorService}">
      <span class="service-top"><span>${service.name}</span>${badge(...serviceHealth(id))}</span>
      <span class="service-meta"><span><strong>${number.format(rate)}</strong><small>${service.unit}</small></span><canvas class="spark" data-spark="${id}" aria-hidden="true"></canvas></span>
    </button>`;
  }).join('');
  return `<div class="page-head"><div><h1>${title}</h1><p>${description}</p></div>
    <div class="range" role="group" aria-label="관제 시간 범위">${Object.entries(ranges).map(([id, period]) => `<button type="button" data-range="${id}" aria-pressed="${range === id}">${period.label}</button>`).join('')}</div></div>
    <div class="monitor-stack">
      <section class="panel">${panelHeader('서비스 요약')}
        <div class="service-grid" role="group" aria-label="관제 서비스">${serviceButtons}</div>
      </section>
      <section class="panel">${panelHeader('처리량 추이', selectedService.name + ' · ' + ranges[range].label, `<span class="chart-legend" style="--chart-color: ${selectedService.color}">처리량</span>`)}
        <canvas class="chart" id="throughput-chart" role="img" aria-label="${selectedService.name} 처리량 추이. 시작 ${number.format(selectedMetrics.flow[0])}, 최저 ${number.format(Math.min(...selectedMetrics.flow))}, 최고 ${number.format(Math.max(...selectedMetrics.flow))}, 현재 ${number.format(selectedMetrics.flow.at(-1))} ${selectedService.unit}"></canvas>
        <div class="metric-strip">
          <div class="metric"><span>현재 처리량</span><strong>${number.format(selectedMetrics.flow.at(-1))}</strong></div>
          <div class="metric"><span>오류율</span><strong>${selectedMetrics.error}</strong></div>
          <div class="metric"><span>P95 응답 시간</span><strong>${selectedMetrics.latency}</strong></div>
        </div>
      </section>
      <div class="split even monitor-support">
        <section class="panel">${panelHeader('확인할 경보', '', '<a class="text-link" href="#incident">전체 보기</a>')}
          ${activeAlerts.length ? `<ul class="event-list">${activeAlerts.map(eventLink).join('')}</ul>` : '<p class="empty">대응이 필요한 경보가 없습니다.</p>'}
        </section>
        <section class="panel">${panelHeader('Grafana 상세 보기')}
          <ul class="grafana-list">${grafanaBoards.map(([title, path]) => `<li><a href="http://127.0.0.1:13000/d/${path}" target="_blank" rel="noopener noreferrer"><strong class="grafana-label"><i class="grafana-mark"></i>${title}</strong><span class="external-label">새 탭</span></a></li>`).join('')}</ul>
        </section>
      </div>
      <section class="panel">${panelHeader('서비스 상태')}
        ${table('서비스 상태', ['서비스', '운영 상태', '현재 버전', '처리량', '오류율', 'P95 응답 시간'], Object.entries(services).map(([id, service]) => {
          const data = metrics(id);
          return [service.name, badge(...serviceHealth(id)), `<span class="mono">${state.active[id]}</span>`, `${number.format(data.flow.at(-1))} ${service.unit}`, data.error, data.latency];
        }))}</section>
    </div>`;
}

function drawChart(canvas, values, color, ticks = null) {
  const { width, height } = canvas.getBoundingClientRect();
  if (!width || !height) return;
  const ratio = devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  const ctx = canvas.getContext('2d');
  ctx.scale(ratio, ratio);
  const left = ticks ? 43 : 2;
  const right = width - (ticks ? 10 : 2);
  const top = ticks ? 14 : 4;
  const base = height - (ticks ? 28 : 4);
  const interval = Math.max(...values) > 1000 ? 100 : 25;
  const step = ticks ? Math.ceil(Math.max(...values) / 4 / interval) * interval : 1;
  const high = ticks ? step * 4 : Math.max(...values) * 1.025;
  const low = ticks ? 0 : Math.min(...values) * .98;
  const x = index => left + index / (values.length - 1) * (right - left);
  const y = value => base - (value - low) / (high - low) * (base - top);

  if (ticks) {
    ctx.font = '11px -apple-system, sans-serif';
    ctx.textBaseline = 'middle';
    ctx.fillStyle = '#626262';
    ctx.strokeStyle = '#ebebeb';
    for (let value = 0; value <= high; value += step) {
      const row = y(value);
      ctx.textAlign = 'right';
      ctx.fillText(number.format(value), left - 7, row);
      ctx.beginPath();
      ctx.moveTo(left, row);
      ctx.lineTo(right, row);
      ctx.stroke();
    }
    for (const [index, label] of ticks.entries()) {
      if (width < 420 && index % 2 === 1) continue;
      ctx.textAlign = index === 0 ? 'left' : index === ticks.length - 1 ? 'right' : 'center';
      ctx.fillText(label, left + index / (ticks.length - 1) * (right - left), base + 17);
    }
  }

  ctx.beginPath();
  ctx.moveTo(x(0), y(values[0]));
  values.slice(1).forEach((value, index) => ctx.lineTo(x(index + 1), y(value)));
  ctx.strokeStyle = color;
  ctx.lineWidth = ticks ? 2.5 : 1.65;
  ctx.lineJoin = 'round';
  ctx.stroke();
  ctx.lineTo(right, base);
  ctx.lineTo(left, base);
  const gradient = ctx.createLinearGradient(0, top, 0, base);
  gradient.addColorStop(0, color + '38');
  gradient.addColorStop(1, color + '05');
  ctx.fillStyle = gradient;
  ctx.fill();
  if (ticks) {
    ctx.beginPath();
    ctx.arc(right, y(values.at(-1)), 4, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
  }
}

function bindCharts() {
  const chart = main.querySelector('#throughput-chart');
  const sparklines = main.querySelectorAll('[data-spark]');
  const draw = () => {
    drawChart(chart, metrics(monitorService).flow, services[monitorService].color, ranges[range].ticks);
    for (const spark of sparklines) {
      const id = spark.dataset.spark;
      drawChart(spark, metrics(id).flow, services[id].color);
    }
  };
  draw();
  chartObserver = new ResizeObserver(draw);
  chartObserver.observe(chart);
}

function enabledActions(id) {
  const running = state.operations.some(item => item.service === id && item.status === 'running');
  const previous = state.operations.find(item => item.service === id && item.status === 'success')?.from;
  return { running, previous: previous === state.active[id] ? undefined : previous };
}

function operationTable(items) {
  if (!items.length) return '<p class="empty">표시할 작업이 없습니다.</p>';
  return table('배포 이력', ['요청 시각', '서비스', '작업', '변경 전', '대상 버전', '결과'], items.map(item => [
    date.format(item.createdAt), services[item.service].name, item.type === 'rollback' ? '롤백' : '배포',
    `<span class="mono">${item.from}</span>`, `<span class="mono">${item.to}</span>`, badge(...operationStatuses[item.status]),
  ]));
}

function deploymentControls(id) {
  const { running, previous } = enabledActions(id);
  const release = services[id].release === state.active[id] ? null : services[id].release;
  return `${definition([
      ['현재 버전', `<span class="mono">${state.active[id]}</span>`],
      ['배포 가능 버전', release ? `<span class="mono">${release}</span>` : '현재 버전이 최신입니다.'],
      ['이전 정상 버전', previous ? `<span class="mono">${previous}</span>` : '이전 버전 없음'],
    ])}
    ${running ? '<p class="explainer" role="status">이 서비스의 작업이 진행 중입니다.</p>' : ''}
    <div class="actions"><button class="button" type="button" data-action="rollback" ${running || !previous ? 'disabled' : ''}>롤백 검토</button>
    <button class="button primary" type="button" data-action="deploy" ${running || !release ? 'disabled' : ''}>배포 검토</button></div>`;
}

function deploymentSelection(selection) {
  return Object.hasOwn(services, selection) ? selection : 'web';
}

function deploymentView(selection) {
  const [title, description] = sections.deploy;
  const id = deploymentSelection(selection);
  return `<div class="page-head"><div><h1>${title}</h1><p>${description}</p></div></div>
    <section class="panel">${panelHeader('배포 대상')}
      <div class="fields two"><label><span id="deploy-service-label">서비스</span><select id="deploy-service" aria-labelledby="deploy-service-label">${Object.entries(services).map(([key, service]) =>
        `<option value="${key}" ${key === id ? 'selected' : ''}>${service.name}</option>`).join('')}</select></label>
        <div id="deploy-controls">${deploymentControls(id)}</div></div>
    </section>
    <section class="panel table-panel">${panelHeader('배포 이력', '최근 요청부터 표시합니다.')}<div id="deployment-history">${operationTable(state.operations)}</div></section>`;
}

function updateDeployment() {
  const controls = main.querySelector('#deploy-controls');
  if (!controls) return;
  const id = deploymentSelection(route().selection);
  controls.innerHTML = deploymentControls(id);
  main.querySelector('#deployment-history').innerHTML = operationTable(state.operations);
}

function alertOperations(incident) {
  return operationTable(state.operations.filter(item => item.service === incident.service).slice(0, 4));
}

function incidentView(selection) {
  const [title, description] = sections.incident;
  const incident = state.incidents.find(item => item.id === selection) ?? state.incidents[0];
  const current = incident.status;
  const next = stepAfter[current];
  const openCount = state.incidents.filter(item => item.status !== 'closed').length;
  return `<div class="page-head"><div><h1>${title}</h1><p>${description}</p></div></div>
    <div class="split even">
      <section class="panel">${panelHeader('경보 목록', '대응이 필요한 경보 ' + openCount + '건')}
        <ul class="record-list">${state.incidents.map(item => `<li><a href="#incident/${item.id}" ${item.id === incident.id ? 'aria-current="true"' : ''}>
        <span><strong>${item.title}</strong><small>${item.id} · ${services[item.service].name} · ${date.format(item.createdAt)}</small></span>${badge(...incidentStatuses[item.status])}</a></li>`).join('')}</ul>
      </section>
      <section class="panel">${panelHeader(incident.title, incident.id, badge(incident.severity, 'warn'))}
        ${definition([['영향 서비스', services[incident.service].name], ['접수 시각', date.format(incident.createdAt)], ['경보 내용', incident.description],
          ...(incident.updatedAt ? [['마지막 저장', date.format(incident.updatedAt)]] : [])])}
        <ol class="steps" aria-label="오류 대응 단계">${Object.entries(incidentStatuses).map(([key, [label]]) =>
          `<li ${key === current ? 'aria-current="step"' : ''}>${label}</li>`).join('')}</ol>
        <form id="incident-form" data-incident="${incident.id}" data-status="${current}">
          <div class="fields"><label>담당자<input name="assignee" maxlength="60" value="${escapeHtml(incident.assignee)}" placeholder="담당자 이름"></label>
          <label>조치 메모<textarea name="note" maxlength="1000" placeholder="확인한 내용과 조치를 기록하세요.">${escapeHtml(incident.note)}</textarea></label></div>
          <p class="app-error" role="alert"></p>
          <div class="actions"><button class="button" type="submit" value="save">기록 저장</button>
          ${next ? `<button class="button primary" type="submit" value="advance">${current === 'open' ? '대응 시작' : '해결 처리'}</button>` : ''}</div>
        </form>
      </section>
    </div>
    <section class="panel table-panel">${panelHeader('최근 배포 작업', services[incident.service].name, `<a class="button" href="#deploy/${incident.service}">배포 화면 열기</a>`)}
      <div id="alert-operations" data-incident="${incident.id}">${alertOperations(incident)}</div>
    </section>`;
}

function customerView() {
  const [title, description] = sections.customer;
  return `<div class="page-head"><div><h1>${title}</h1><p>${description}</p></div></div>
    <section class="panel">${panelHeader('신규 고객사 등록')}
      <form id="customer-form">
        <div class="fields two"><label>고객사명<input name="name" required maxlength="100" placeholder="예: 한결스테이"></label>
        <label>최초 슈퍼 어드민 이메일<input type="email" name="email" required maxlength="254" placeholder="admin@example.com"></label></div>
        <p class="explainer">시연 환경에서는 이메일 발송 안내만 표시됩니다.</p>
        <p class="app-error" role="alert"></p>
        <div class="actions"><button class="button primary" type="submit">등록 및 초대 생성</button></div>
      </form>
    </section>
    <section class="panel table-panel" id="customer-list">${customerList()}</section>`;
}

function customerList() {
  const heading = panelHeader('고객사 목록', '등록 고객사 ' + state.customers.length + '곳');
  if (!state.customers.length) return heading + '<p class="empty">등록된 고객사가 없습니다.</p>';

  const rows = state.customers.map(item => {
    const name = escapeHtml(item.name);
    const action = `<button class="button" type="button" data-action="delete-customer" data-customer="${escapeHtml(item.id)}" aria-label="${name} 삭제">삭제</button>`;
    return [name, escapeHtml(item.email), '슈퍼 어드민', badge('대기', 'info'), date.format(item.invitedAt), action];
  });
  return heading + table('고객사 목록', ['고객사', '최초 관리자 이메일', '역할', '초대 상태', '등록 시각', '관리'], rows);
}

function render() {
  chartObserver?.disconnect();
  const { section, selection } = route();
  const alertCount = state.incidents.filter(item => item.status !== 'closed').length;
  document.querySelector('#nav-count').textContent = String(alertCount || '');
  document.querySelector('#header-alert').setAttribute('aria-label', `오류 대응 경보 ${alertCount}건`);
  for (const link of document.querySelectorAll('[data-nav]')) {
    if (link.dataset.nav === section) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  if (section === 'deploy') main.innerHTML = deploymentView(selection);
  else if (section === 'incident') main.innerHTML = incidentView(selection);
  else if (section === 'customer') main.innerHTML = customerView();
  else {
    main.innerHTML = monitorView();
    bindCharts();
  }
}

function openDialog(title, description, content, action, label, danger = false) {
  dialog.innerHTML = `<form id="confirm-form" data-action="${action}">
    <h2 id="dialog-title">${title}</h2>
    <p class="section-subtitle">${description}</p>
    ${content}
    <p class="app-error" role="alert"></p>
    <div class="actions"><button class="button" type="button" data-action="cancel" autofocus>취소</button>
    <button class="button ${danger ? 'danger' : 'primary'}" type="submit">${label}</button></div>
  </form>`;
  dialog.showModal();
}

function confirmOperation(type) {
  refresh();
  const service = deploymentSelection(route().selection);
  const { running, previous } = enabledActions(service);
  const target = type === 'rollback' ? previous : services[service].release;
  if (running || !target || target === state.active[service]) {
    updateDeployment();
    return;
  }
  const deploying = type === 'deploy';
  openDialog(
    deploying ? '배포 확인' : '롤백 확인',
    deploying ? '시연용 배포를 요청합니다.' : '시연 환경의 이전 정상 버전으로 되돌립니다.',
    definition([['대상 서비스', services[service].name], ['변경 전', state.active[service]], ['변경 후', target]]) +
      (deploying ? '<div class="fields"><label>시연 결과<select name="result"><option value="success">성공</option><option value="failed">실패</option></select></label></div>' : ''),
    type, deploying ? '배포 요청' : '롤백 요청', !deploying,
  );
  Object.assign(dialog.querySelector('form').dataset, { service, from: state.active[service], target });
}

function submitOperation(form) {
  refresh();
  const { action, service, from, target } = form.dataset;
  const { running, previous } = enabledActions(service);
  const allowedTarget = action === 'rollback' ? previous : services[service].release;
  if (running) throw new Error('이 서비스의 작업이 이미 진행 중입니다.');
  if (state.active[service] !== from || allowedTarget !== target || from === target) {
    throw new Error('배포 정보가 바뀌었습니다. 창을 닫고 다시 확인해 주세요.');
  }
  const createdAt = Date.now();
  const item = {
    id: 'op-' + createdAt + '-' + service, service, type: action, from, to: target,
    status: 'running', createdAt, completeAt: createdAt + 1800,
    willFail: new FormData(form).get('result') === 'failed',
  };
  save({ ...state, operations: [item, ...state.operations] });
  schedule();
  dialog.close();
  updateDeployment();
  showNotice(action === 'rollback' ? '롤백을 요청했습니다.' : '배포를 요청했습니다.');
}

function submitIncident(form, shouldAdvance) {
  refresh();
  const item = state.incidents.find(incident => incident.id === form.dataset.incident);
  if (item.status !== form.dataset.status) throw new Error('경보 상태가 바뀌었습니다. 화면을 새로고침해 주세요.');
  const fields = new FormData(form);
  const assignee = fields.get('assignee').trim();
  const note = fields.get('note').trim();
  const status = shouldAdvance ? stepAfter[item.status] : item.status;
  if (shouldAdvance && status === 'closed' && (!assignee || !note)) {
    throw new Error('해결 처리 전에 담당자와 조치 메모를 입력해 주세요.');
  }
  const updated = { ...item, assignee, note, status, updatedAt: Date.now() };
  save({ ...state, incidents: state.incidents.map(incident => incident.id === item.id ? updated : incident) });
  render();
  showNotice(shouldAdvance ? '경보를 ' + incidentStatuses[status][0] + ' 상태로 변경했습니다.' : '조치 내역을 저장했습니다.');
}

function customerKey(name) {
  return name.normalize('NFKC').trim().replace(/\s+/g, ' ').toLocaleLowerCase('ko');
}

function submitCustomer(form) {
  refresh();
  const fields = new FormData(form);
  const name = fields.get('name').trim().replace(/\s+/g, ' ');
  const email = fields.get('email').trim().toLowerCase();
  if (!name) throw new Error('고객사명을 입력해 주세요.');
  if (state.customers.some(item => customerKey(item.name) === customerKey(name))) {
    throw new Error('같은 이름의 고객사가 이미 등록되어 있습니다.');
  }
  const item = { id: 'CO-' + crypto.randomUUID(), name, email, invitedAt: Date.now() };
  save({ ...state, customers: [item, ...state.customers] });
  render();
  showCustomerMailDialog('고객사를 등록하고 최초 슈퍼 어드민 초대를 생성했습니다.');
}

function confirmCustomerDeletion(id) {
  refresh();
  const customer = state.customers.find(item => item.id === id);
  if (!customer) {
    main.querySelector('#customer-list').innerHTML = customerList();
    showNotice('이미 삭제된 고객사입니다.');
    return;
  }

  openDialog('고객사 삭제', `${escapeHtml(customer.name)}을(를) 고객사 목록에서 삭제하시겠습니까?`, '', 'delete-customer', '삭제', true);
  dialog.querySelector('form').dataset.customer = id;
}

function deleteCustomer(id) {
  refresh();
  if (!state.customers.some(item => item.id === id)) throw new Error('이미 삭제된 고객사입니다.');

  save({ ...state, customers: state.customers.filter(item => item.id !== id) });
  dialog.close();
  main.querySelector('#customer-list').innerHTML = customerList();
  showCustomerMailDialog('고객사가 삭제되었습니다.');
}

function showCustomerMailDialog(description) {
  main.querySelector('#customer-form input').focus();
  dialog.innerHTML = `<h2 id="dialog-title">이메일이 발송되었습니다</h2>
    <p class="section-subtitle">${description} 시연 환경에서는 실제 이메일이 발송되지 않습니다.</p>
    <div class="actions"><button class="button primary" type="button" data-action="cancel" autofocus>확인</button></div>`;
  dialog.showModal();
}

document.addEventListener('click', event => {
  const button = event.target.closest('button');
  if (!button || button.disabled) return;
  const { action, service, range: selectedRange } = button.dataset;
  if (service || selectedRange) {
    if (service) monitorService = service;
    if (selectedRange) range = selectedRange;
    render();
    const selector = service ? `[data-service="${service}"]` : `[data-range="${selectedRange}"]`;
    main.querySelector(selector)?.focus({ preventScroll: true });
  } else if (action === 'cancel') dialog.close();
  else if (action === 'deploy' || action === 'rollback') confirmOperation(action);
  else if (action === 'delete-customer') confirmCustomerDeletion(button.dataset.customer);
  else if (action === 'reset') {
    openDialog('시연 데이터 초기화', '배포 이력, 오류 대응 기록, 고객사 등록 내역을 처음 시연 상태로 되돌립니다.', '', 'reset', '초기화', true);
  }
});

document.addEventListener('change', event => {
  if (event.target.id === 'deploy-service') location.hash = 'deploy/' + event.target.value;
});

document.addEventListener('submit', event => {
  const form = event.target;
  if (!form.matches('#confirm-form, #incident-form, #customer-form')) return;
  event.preventDefault();
  const error = form.querySelector('.app-error');
  error.textContent = '';
  try {
    if (form.id === 'confirm-form' && form.dataset.action === 'reset') {
      save(seed());
      range = '1';
      monitorService = 'web';
      schedule();
      dialog.close();
      render();
      if (location.hash !== '#monitor') location.hash = 'monitor';
      showNotice('시연 데이터를 초기화했습니다.');
    } else if (form.id === 'confirm-form' && form.dataset.action === 'delete-customer') {
      deleteCustomer(form.dataset.customer);
    } else if (form.id === 'confirm-form') submitOperation(form);
    else if (form.id === 'incident-form') submitIncident(form, event.submitter?.value === 'advance');
    else if (form.id === 'customer-form') submitCustomer(form);
  } catch (failure) {
    error.textContent = failure.message;
  }
});

window.addEventListener('hashchange', () => {
  const serviceSelectorFocused = document.activeElement.id === 'deploy-service';
  refresh();
  render();
  if (serviceSelectorFocused) main.querySelector('#deploy-service')?.focus();
});
window.addEventListener('storage', event => {
  if (event.key !== STORAGE_KEY && event.key !== null) return;
  refresh();
  updateOperationViews();
});

function updateOperationViews() {
  const { section } = route();
  if (section === 'deploy') updateDeployment();
  if (section === 'monitor') render();
  const alert = main.querySelector('#alert-operations');
  if (alert) alert.innerHTML = alertOperations(state.incidents.find(item => item.id === alert.dataset.incident));
}

refresh();
render();
