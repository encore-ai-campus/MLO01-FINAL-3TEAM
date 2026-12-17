function mountLineageMapping(explorer, updateModel) {
  if (!explorer) return () => {};
  const data = JSON.parse(explorer.querySelector(':scope > script[type="application/json"]').textContent);
  const { assetMap } = data;
  const records = { ...data.records, ...assetMap?.records };
  const viewport = explorer.querySelector('[data-map-viewport]');
  const graph = explorer.querySelector('[data-map-graph]');
  const details = explorer.querySelector('[data-map-details]');
  const samples = explorer.querySelector('[data-map-samples]');
  const zoom = explorer.querySelector('[data-map-zoom]');
  const inline = explorer.querySelector('[data-map-inline]');
  const eventTab = explorer.querySelector('[data-map-event-records]');
  const eventPanel = explorer.querySelector('[data-map-event-panel]');
  const softeningTab = explorer.querySelector('[data-map-softening-tab]');
  const softeningHistory = explorer.querySelector('[data-map-softening-history]');
  const summaryTab = explorer.querySelector('[data-map-summary-tab]');
  const summaryPanel = explorer.querySelector('[data-map-summary-panel]');
  const historyTab = explorer.querySelector('[data-map-history-tab]');
  const historyPanel = explorer.querySelector('[data-map-history-panel]');
  const ticketModels = explorer.querySelector('[data-map-ticket-models]');
  let activePanel = summaryPanel ? 'summary' : historyPanel ? 'history' : '';
  const panel = viewport.closest('.mapping-panel');
  const reset = explorer.querySelector('[data-map-reset]');
  const tabs = [...explorer.querySelectorAll('[data-map-view]')];
  const modelList = document.querySelector('[data-map-model-list]');
  const modelChoices = [...(modelList?.querySelectorAll('[data-map-model-version]') ?? [])];
  const params = new URLSearchParams(location.search);

  const assets = {
    bronze: ['voc.bronze_message', 'Bronze · 수집 원본', ['event_id', 'source_message_id', 'raw_payload_json']],
    outbox: ['voc.standardize_outbox', 'Flink · 정제 요청', ['event_id', 'body_version', 'queue_claimed_at', 'queue_result_at', 'queue_completed_at']],
    silver: ['voc.silver_message', 'Silver · 표준화', ['event_id', 'body_text', 'title', 'body_version', 'standardized_at']],
    ticket: ['public.ticket', '업무 데이터 · 티켓', ['ticket_id', 'source_event_id', 'title']],
    message: ['public.ticket_message', '업무 데이터 · 본문', ['ticket_id', 'source_event_id', 'body', 'body_version']],
    input: ['voc.model_text_history', '전처리 · 모델 입력', ['event_id', 'model_text', 'body_version', 'preprocess_version']],
    feature: ['voc.feature_snapshot', '스냅샷 · 피처', ['feature_snapshot_id', 'silver_event_id', 'body', 'body_version', 'preprocess_version']],
    item: ['voc.training_dataset_item', 'Gold · 데이터셋 구성 행', ['dataset_id', 'feature_snapshot_id', 'sentiment_label_id', 'category_label_id']],
    dataset: ['voc.training_dataset', 'Gold · 학습·평가', ['dataset_id', 'dataset_version', 'sha256']],
    run: ['voc.training_run', '학습 실행', ['workflow_ref', 'train_dataset_id', 'eval_dataset_id']],
    model: ['voc.model_version', '등록 모델', ['workflow_ref', 'model_name', 'registry_version']],
    train: ['voc.training_dataset', '학습에 사용한 데이터', ['dataset_id', 'dataset_version', 'row_count']],
    eval: ['voc.training_dataset', '평가에 사용한 데이터', ['dataset_id', 'dataset_version', 'row_count']],
    snapshot_file: ['Parquet 스냅샷', '학습·평가 데이터 파일', ['snapshot_ref', 'sha256', 'row_count']],
    samples: ['데이터셋 구성 행', '저장된 모델 입력', []],
    job: ['voc.classification_job', (data.analysisLabel || '티켓 분류') + ' 요청', ['request_id', 'body_version', 'preprocess_version', 'label']],
    attempt: ['voc.classification_attempt', data.analysisLabel ? data.analysisLabel + ' 응답 모델' : '실제 응답 모델', ['request_id', 'attempt_no', 'served_version']],
    softening_input: ['voc.model_text_history', '순화 입력', ['event_id', 'body_version', 'preprocess_version', 'model_text']],
    softening_result: ['voc.ticket_message_analysis', '순화 실행 · 저장 결과', ['event_id', 'softening_state', 'softening_trace', 'softened_title', 'softened_body']],
    ...assetMap?.nodes,
  };

  const has = id => Boolean(records[id]);
  const sameRevision = (from, to) => has(from) && has(to) && records[from].body_version === records[to].body_version;
  const join = (from, to, label, maps, confirmed, reference = false) => ({ from, to, label, maps, confirmed, reference });
  const links = [
    join('bronze', 'outbox', '수집 이벤트 정제 요청', [['event_id', 'event_id']], has('bronze') && has('outbox')),
    join('outbox', 'silver', 'Flink 표준화 결과 저장', [['event_id', 'event_id'], ['body_version', 'body_version']], sameRevision('outbox', 'silver')),
    join('bronze', 'silver', '수집 이벤트와 표준화 버전 연결', [['event_id', 'event_id']], has('bronze') && has('silver')),
    join('bronze', 'input', '모델 입력과 최초 수집본의 이벤트 연결', [['event_id', 'event_id']], has('bronze') && has('input'), true),
    join('silver', 'ticket', '표준화 이벤트로 티켓 연결', [['event_id', 'source_event_id'], ['title', 'title']], has('silver') && has('ticket')),
    join('silver', 'message', '표준화 본문과 버전 적재', [['event_id', 'source_event_id'], ['body_text', 'body'], ['body_version', 'body_version']], sameRevision('silver', 'message')),
    join('ticket', 'message', '문의 본문이 소속된 티켓', [['ticket_id', 'ticket_id']], has('ticket') && has('message'), true),
    join('silver', 'input', '당시 Silver 스키마 및 본문 버전으로 모델 입력 연결', [['event_id', 'event_id'], ['body_text', 'model_text'], ['body_version', 'body_version']], sameRevision('silver', 'input')),
    join('input', 'feature', '모델 입력과 피처 스냅샷 연결', [['event_id', 'silver_event_id'], ['model_text', 'body'], ['body_version', 'body_version'], ['preprocess_version', 'preprocess_version']], sameRevision('input', 'feature')),
    join('feature', 'item', '실제로 선택된 피처와 확정 라벨', [['feature_snapshot_id', 'feature_snapshot_id']], has('feature') && has('item')),
    join('item', 'dataset', '구성 행이 속한 데이터셋', [['dataset_id', 'dataset_id']], has('item') && has('dataset'), true),
    join('dataset', 'run', '학습·평가 데이터셋 연결', [['dataset_id', 'train_dataset_id'], ['dataset_id', 'eval_dataset_id']], has('dataset') && has('run')),
    join('run', 'model', '학습 실행으로 등록 모델 연결', [['workflow_ref', 'workflow_ref']], has('run') && has('model')),
    join('train', 'run', '학습에 실제 사용한 데이터셋', [['dataset_id', 'train_dataset_id']], has('train')),
    join('eval', 'run', '평가에 실제 사용한 데이터셋', [['dataset_id', 'eval_dataset_id']], has('eval')),
    join(data.purpose, 'snapshot_file', '데이터셋의 파일 참조', [['dataset_id', 'dataset_id'], ['sha256', 'sha256']],
      Boolean(records.snapshot_file?.snapshot_ref), true),
    join('snapshot_file', 'run', '학습 실행이 읽은 스냅샷', [['dataset_id', data.purpose + '_dataset_id']],
      data.snapshotFinalized),
    join('item', 'samples', '선택한 입력의 데이터셋 구성 행', [], has('item'), true),
    join('samples', data.purpose, '이 데이터셋에 포함된 실제 입력', [],
      Boolean(samples?.querySelector('.mapping-sample'))),
    join('input', 'job', '분류가 참조한 본문과 전처리 버전', [['body_version', 'body_version'], ['preprocess_version', 'preprocess_version']], sameRevision('input', 'job')),
    join('feature', 'job', '분류가 참조한 피처 스냅샷', [['feature_snapshot_id', 'feature_snapshot_id']], has('feature') && has('job'), true),
    join('job', 'attempt', '분류 요청에 실제 응답한 모델 확인', [['request_id', 'request_id']], has('attempt') && records.attempt.attempt_no !== null),
    join('softening_input', 'softening_result', '순화가 사용한 본문과 전처리 버전',
      [['event_id', 'event_id'], ['body_version', 'body_version'], ['preprocess_version', 'preprocess_version']],
      has('softening_input') && has('softening_result')),
    ...(assetMap?.links ?? []),
  ];

  const views = {
    ingest: ['원본 수집에서 피처 저장까지', { bronze: [14, 142], outbox: [260, 142], silver: [506, 142],
      ticket: [752, 22], message: [998, 22], input: [752, 244], feature: [998, 244] }],
    model: ['피처 저장에서 모델 등록까지', { feature: [14, 108], item: [260, 132], dataset: [506, 132],
      run: [752, 132], model: [998, 132] }],
    classification: [data.analysisLabel ? data.analysisLabel + ' 실행 이력' : '티켓 분류 결과', { input: [14, 52], job: [260, 52], attempt: [506, 52] }],
    softening: ['원문 순화 실행 이력', { softening_input: [14, 52], softening_result: [260, 52] }],
  };

  const describe = value => value == null || value === '' ? '기록 없음' : String(value);
  const mapKey = (id, column) => id + '.' + column;
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  let currentView = data.initial;
  const inspectDataset = params.get('inspect') === 'dataset';
  const requestedColumn = params.get('column');
  const datasetColumn = assets[data.purpose][2].includes(requestedColumn) ? requestedColumn : undefined;
  let modelFocused = Boolean(samples);
  let datasetOpen = modelFocused && (inspectDataset || params.has('feature'));
  let selection = modelFocused
    ? (inspectDataset && !has('item') ? { id: data.purpose, column: datasetColumn } : { id: 'model' })
    : focusForView();
  let layoutWidth = 0;
  let fullSize = false;
  let inlineRequest;
  let disposeInline;
  let revealDownstream = Boolean(assetMap?.downstream) && !reducedMotion.matches;

  function focusForView() {
    if (currentView === 'classification' && has('job')) return { id: has('attempt') ? 'attempt' : 'job' };
    if (currentView === 'softening') return { id: 'softening_result' };
    return undefined;
  }

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function selectModel(value) {
    if (!has('model')) {
      if (!modelList) {
        location.assign('?view=flow&target=model');
      } else if (modelChoices.length === 1 && modelList.hasAttribute('data-map-complete-list')) {
        updateModel(modelChoices[0].href);
      } else {
        selection = value;
        render();
        details.querySelector('a')?.focus();
      }
      return;
    }

    modelFocused = true;
    selection = value;
    render();
  }

  function control(text, label, className, id, value, pressed) {
    const button = element('button', text, className);
    button.id = 'mapping-' + id;
    button.type = 'button';
    button.setAttribute('aria-label', label);
    button.setAttribute('aria-pressed', String(pressed));
    button.addEventListener('click', () => {
      const [assetName, assetKind] = assets[value.id] ?? [];
      if (inline && value.column && /^(public|voc|voc_monitor)\./.test(assetName)) {
        selection = value;
        render();
        document.getElementById(button.id)?.focus({ preventScroll: true });
        showInlineColumn(assetName, value.column);
        return;
      }
      if (value.id && (
        currentView === 'ingest' || (currentView === 'assets' && !assetMap.downstream && assetKind === 'PostgreSQL 테이블')
      )) {
        const query = new URLSearchParams({ view: 'flow', target: 'assets', source: assetName });
        if (value.column) query.set('column', value.column);
        location.assign('?' + query + '#lineage-map');
        return;
      }
      const datasetNode = modelFocused && (value.id === 'train' || value.id === 'eval');
      if (datasetNode && value.id !== data.purpose) {
        updateModel(datasetURL(value.id, value.column), button.id);
        return;
      }
      datasetOpen = datasetNode || (modelFocused && value.id === 'samples');
      if (currentView === 'model' && value.id === 'model') {
        selectModel(value);
        if (!has('model')) return;
      } else {
        selection = value;
        render();
      }
      document.getElementById(button.id)?.focus({ preventScroll: true });
    });
    return button;
  }

  function clearInlineColumn() {
    inlineRequest?.abort();
    disposeInline?.();
    if (inline) inline.hidden = true;
  }

  function showEventRecords(show, updateURL = false) {
    if (!eventPanel) return;
    eventPanel.hidden = !show;
    panel.hidden = show || Boolean(activePanel);
    if (summaryPanel) summaryPanel.hidden = show || activePanel !== 'summary';
    if (historyPanel) historyPanel.hidden = show || activePanel !== 'history';
    if (ticketModels) ticketModels.hidden = activePanel === 'history';
    if (softeningHistory) softeningHistory.hidden = panel.hidden || currentView !== 'softening';
    summaryTab?.removeAttribute('aria-current');
    historyTab?.removeAttribute('aria-current');
    softeningTab?.removeAttribute('aria-current');
    if (!show && activePanel === 'summary') summaryTab?.setAttribute('aria-current', 'true');
    if (!show && activePanel === 'history') historyTab?.setAttribute('aria-current', 'true');
    if (!panel.hidden && currentView === 'softening') softeningTab?.setAttribute('aria-current', 'true');
    eventTab.setAttribute('aria-pressed', String(show));
    for (const tab of tabs) tab.setAttribute('aria-pressed', String(!panel.hidden && tab.dataset.mapView === currentView));
    if (show) clearInlineColumn();
    if (!updateURL) return;
    const url = new URL(location.href);
    if (show) url.searchParams.set('panel', 'processing');
    else if (activePanel) url.searchParams.set('panel', activePanel);
    else {
      if (currentView === 'softening') url.searchParams.set('panel', 'softening');
      else url.searchParams.delete('panel');
      for (const key of ['summary_run', 'summary_step', 'summary_page', 'compare', 'before_run', 'after_run']) url.searchParams.delete(key);
    }
    if (['#lineage-processing', '#softening-comparison'].includes(url.hash)) url.hash = '';
    if (url.href !== location.href) history.pushState(history.state, '', url);
  }

  async function showInlineColumn(source, column) {
    clearInlineColumn();
    const pending = new AbortController();
    inlineRequest = pending;
    const status = inline.querySelector('[data-map-inline-status]');
    const body = inline.querySelector('[data-map-inline-body]');
    const query = new URLSearchParams({ view: 'flow', target: 'assets', source, column, inline: '1' });
    inline.hidden = false;
    inline.setAttribute('aria-busy', 'true');
    body.replaceChildren();
    status.textContent = `${source}.${column}의 하류 연결을 조회하고 있습니다.`;
    try {
      const response = await fetch('?' + query, { signal: pending.signal });
      if (!response.ok) throw new Error('Column graph unavailable');
      const html = await response.text();
      if (pending.signal.aborted) return;
      const parsed = new DOMParser().parseFromString(html, 'text/html');
      const mapping = parsed.querySelector('#lineage-map-downstream');
      if (!mapping) throw new Error('Column graph missing');
      body.replaceChildren(mapping);
      disposeInline = mountLineageMapping(mapping, updateModel);
      status.textContent = '';
    } catch {
      if (!pending.signal.aborted) status.textContent = '하류 연결을 조회할 수 없습니다. 컬럼을 다시 선택해 주세요.';
    } finally {
      if (inlineRequest === pending) inline.removeAttribute('aria-busy');
    }
  }

  function datasetURL(purpose, column) {
    const params = new URLSearchParams(location.search);
    params.set('purpose', purpose);
    params.set('inspect', 'dataset');
    if (column) params.set('column', column);
    else params.delete('column');
    if (purpose !== data.purpose) {
      params.delete('feature');
      params.delete('page');
    }
    return '?' + params;
  }

  function datasetLink(purpose) {
    const link = element('a', purpose === 'train' ? '학습 데이터셋 구성 행 보기' : '평가 데이터셋 구성 행 보기',
      'settings-inline-link');
    link.href = datasetURL(purpose);
    link.dataset.modelUpdate = '';
    return link;
  }

  function columnTrace(displayed) {
    const start = mapKey(selection.id, selection.column);
    const columns = new Set([start]);
    const connections = new Map();
    for (const direction of [0, 1]) {
      const visited = new Set([start]);
      const pending = [start];
      while (pending.length) {
        const current = pending.shift();
        for (const link of displayed) {
          link.maps.forEach(([from, to], index) => {
            const pair = [mapKey(link.from, from), mapKey(link.to, to)];
            if (pair[direction] !== current) return;
            if (!connections.has(link)) connections.set(link, new Set());
            connections.get(link).add(index);
            const next = pair[1 - direction];
            columns.add(next);
            if (!visited.has(next)) {
              visited.add(next);
              pending.push(next);
            }
          });
        }
      }
    }
    return { columns, connections };
  }

  function showDetails(trace, connected) {
    details.hidden = datasetOpen;
    if (samples) samples.hidden = !datasetOpen;
    for (const link of explorer.querySelectorAll('[data-map-purpose]')) {
      if (datasetOpen && link.dataset.mapPurpose === data.purpose) link.setAttribute('aria-current', 'true');
      else link.removeAttribute('aria-current');
    }
    explorer.querySelector('[data-map-show-run]')?.setAttribute('aria-pressed', String(selection?.id === 'run' && !datasetOpen));
    if (datasetOpen) return;
    if (currentView === 'classification' && !has('job')) {
      details.replaceChildren(element('h3', '분류 실행 상세'),
        element('p', data.hasClassification ? '위 적용 모델 카드에서 실행 이력 확인을 누르면 해당 분류의 기록을 볼 수 있습니다.'
          : '이 티켓에 적용된 분류 실행 기록이 없습니다.'));
      return;
    }
    if (!selection) {
      if (currentView === 'assets') {
        details.replaceChildren(element('h3', '연결 상세'),
          element('p', assetMap.downstream
            ? (assetMap.links.length
              ? '오른쪽에 선택한 자산과 연결된 뷰와 Grafana 패널을 표시합니다. 연결선을 누르면 SQL을 볼 수 있습니다.'
              : '현재 DB와 Grafana 패널 설정에서 확인된 하류 연결이 없습니다.')
            : '노드나 연결선을 누르면 현재 DB의 뷰 정의와 Grafana 패널 설정에 기록된 쿼리를 볼 수 있습니다.'));
        return;
      }
      details.replaceChildren(element('h3', '연결 상세'), element('p', data.selected
        ? '테이블, 컬럼 또는 화살표를 선택하면 조회한 기록을 볼 수 있습니다.'
        : '테이블, 컬럼 또는 화살표를 선택하세요. 조회한 값을 보려면 위에서 티켓이나 모델 버전을 고르세요.'));
      return;
    }

    const { id, column, link } = selection;
    if (modelFocused && id === 'run' && !column) {
      const run = records.run;
      const model = records.model;
      const metric = value => value == null ? '기록 없음' : Number(value).toFixed(3);
      const entries = [
        ['시작 모델', describe(run['시작 모델'])],
        ['학습 데이터', describe(records.train.dataset_version)],
        ['평가 데이터', describe(records.eval.dataset_version)],
        ['감성 Macro F1', metric(run['감성 Macro F1'])],
        ['카테고리 Macro F1', metric(run['카테고리 Macro F1'])],
        ['실행 ID', describe(run.workflow_ref)],
        ['MLflow 실행 ID', describe(run.mlflow_run_id)],
      ];
      const list = element('dl', null, 'mapping-values');
      for (const [label, value] of entries) list.append(element('dt', label), element('dd', value));
      details.replaceChildren(element('h3', '학습 실행 상세'),
        element('p', `${model.model_name} v${model.registry_version}`), list);
      return;
    }
    if (modelFocused && id === 'model') {
      const model = records.model;
      const train = records.train;
      const evaluation = records.eval;
      const trainCount = train.row_count == null ? '' : ` · ${train.row_count}건`;
      details.replaceChildren(
        element('h3', `${model.model_name} v${model.registry_version}의 학습 데이터`),
        element('p', `학습 · ${train.dataset_version}${trainCount}`),
        element('p', `평가 · ${evaluation.dataset_version}`),
        datasetLink('train'),
      );
      if (column) details.append(element('p', `${column} · ${describe(model[column])}`));
      return;
    }
    const field = id ? assets[id][0] + (column ? '.' + column : '') : link.label;
    details.replaceChildren(element('h3', field));
    if (id && records[id]) {
      const record = records[id];
      const traceFields = ['응답 경로', '응답 모델', '요청 모델', '시도 횟수', '기록 시각', '모델 전환 이력', '마지막 실패 사유'];
      const fields = id === 'softening_result' && column === 'softening_trace'
        ? traceFields.map(key => [key, record[key]])
        : column && Object.hasOwn(record, column) ? [[column, record[column]]] : Object.entries(record);
      const list = element('dl', null, 'mapping-values');
      for (const [key, value] of fields) {
        const sql = currentView === 'assets' && /SQL|PromQL/.test(key);
        const item = element('dd', sql ? null : describe(value),
          (currentView === 'softening' && /본문|model_text|softened_body/.test(key)) ||
          key === 'model_text' || key === 'body_text' ? 'ai-trace-text' : undefined);
        if (sql) item.append(element('pre', describe(value), 'mapping-query'));
        list.append(element('dt', key), item);
      }
      details.append(list);
    } else if (id && data.selected) {
      const missing = currentView === 'softening' ? '이 티켓의 원문 순화 기록이 없습니다.'
        : id === 'silver' && data.historicalSilverMissing ? '당시 Silver 본문 기록을 조회할 수 없습니다.'
        : '이 선택에 연결된 기록이 없습니다.';
      details.append(element('p', missing));
    }
    if (id === 'model' && !records.model) {
      if (!modelChoices.length) {
        details.append(element('p', '이 페이지에 선택할 등록 모델 버전이 없습니다.'));
      } else {
        details.append(element('p', '학습 데이터를 확인할 모델 버전을 선택하세요.'));
        const choices = element('div', null, 'mapping-model-choices');
        for (const choice of modelChoices) {
          const link = element('a', choice.textContent, 'desk-button');
          link.href = choice.href;
          link.dataset.modelUpdate = '';
          choices.append(link);
        }
        details.append(choices);
      }
      return;
    }
    if (modelFocused && (id === 'train' || id === 'eval' || id === 'samples')) {
      details.append(datasetLink(id === 'samples' ? data.purpose : id));
    }
    const panelUrl = assetMap?.urls[id ?? link?.to];
    if (panelUrl) {
      const panelLink = element('a', 'Grafana에서 패널 보기', 'settings-inline-link');
      panelLink.href = panelUrl;
      details.append(panelLink);
    }
    if (!connected.size) return;
    const list = element('ul');
    for (const relation of connected) {
      const [from, to] = [assets[relation.from][0], assets[relation.to][0]];
      const status = relation.basis ?? (relation.confirmed ? 'DB 기록 확인' : '매핑 정의');
      const item = element('li', `${from} ${relation.reference ? '↔' : '→'} ${to} · ${relation.label} · ${status}`);
      const fields = element('ul');
      relation.maps.forEach(([source, target], index) => {
        if (!trace || trace.connections.get(relation)?.has(index)) {
          const sourceValue = records[relation.from]?.[source];
          const targetValue = records[relation.to]?.[target];
          const selectedDataset = relation.from !== 'dataset' || target === data.purpose + '_dataset_id';
          const evidence = relation.confirmed && selectedDataset && sourceValue != null && targetValue != null
            ? ` · ${describe(sourceValue)} → ${describe(targetValue)}` : '';
          fields.append(element('li', `${source} → ${target}${evidence}`));
        }
      });
      if (fields.childElementCount) item.append(fields);
      for (const [language, query] of relation.queries ?? []) {
        item.append(element('strong', language), element('pre', describe(query), 'mapping-query'));
      }
      list.append(item);
    }
    details.append(list);
  }

  function assetPositions(width) {
    const positions = {};
    const original = assetMap.positions;
    const tiers = [...new Set(Object.values(original).map(([x]) => x))].sort((a, b) => a - b);
    const center = values => values.reduce((sum, value) => sum + value, 0) / values.length;
    for (const [index, tier] of tiers.entries()) {
      const ids = Object.keys(original).filter(id => original[id][0] === tier);
      const preferred = id => {
        const incoming = assetMap.links.filter(link => link.to === id && positions[link.from]);
        if (incoming.length) return center(incoming.map(link => positions[link.from][1]));
        const outgoing = assetMap.links.filter(link => link.from === id && original[link.to][0] > tier);
        return outgoing.length ? center(outgoing.map(link => original[link.to][1])) : original[id][1];
      };
      const ordered = ids.map(id => [id, preferred(id)]).sort((a, b) => a[1] - b[1]);
      let nextY = 22;
      const x = tiers.length === 1 ? (width - 181) / 2 : 14 + index * (width - 209) / (tiers.length - 1);
      for (const [id, preferredY] of ordered) {
        const y = Math.max(nextY, preferredY);
        positions[id] = [x, y];
        nextY = y + 94;
      }
    }
    return positions;
  }

  function render() {
    layoutWidth = viewport.clientWidth;
    const compactWidth = { classification: 702, softening: 456 };
    const graphWidth = currentView === 'assets'
      ? Math.max(layoutWidth, new Set(Object.values(assetMap.positions).map(([x]) => x)).size * 320)
      : (modelFocused ? 1194 : compactWidth[currentView] ?? 1194);
    if (softeningHistory) softeningHistory.hidden = currentView !== 'softening' || panel.hidden;
    if (currentView === 'softening') softeningTab?.setAttribute('aria-current', 'true');
    else softeningTab?.removeAttribute('aria-current');
    const activeDatasetY = data.purpose === 'train' ? 22 : 390;
    const [title, positions] = modelFocused ? ['모델 버전에서 학습 데이터까지', {
      model: [14, 210], run: [260, 210], train: [506, 22], eval: [506, 390],
      snapshot_file: [752, 210], samples: [752, activeDatasetY],
      ...(has('item') ? {
        item: [998, activeDatasetY], feature: [998, 580],
        ...(has('input') ? { input: [752, 580] } : {}),
        ...(has('silver') ? { silver: [506, 580] } : {}),
        ...(has('bronze') ? { bronze: [260, 580] } : {}),
      } : {}),
    }] : currentView === 'assets' ? [assetMap.title, assetPositions(graphWidth)] : views[currentView];
    const reveal = revealDownstream;
    revealDownstream = false;
    graph.classList.toggle('mapping-reveal', reveal);
    explorer.querySelector('[data-map-heading]').textContent = title;
    for (const tab of tabs) tab.setAttribute('aria-pressed', String(tab.dataset.mapView === currentView));
    const displayed = links.filter(link => positions[link.from] && positions[link.to]
      && (link.from !== 'bronze' || link.to !== 'silver' || modelFocused)
      && (link.from !== 'bronze' || link.to !== 'input' || data.historicalSilverMissing));
    const bypasses = new Map();
    if (currentView === 'assets') {
      const columns = new Set(Object.values(positions).map(([x]) => x));
      for (const link of displayed) {
        const from = positions[link.from][0];
        const to = positions[link.to][0];
        if ([...columns].some(x => x > Math.min(from, to) && x < Math.max(from, to))) {
          bypasses.set(link, 22 + bypasses.size * 34);
        }
      }
      if (bypasses.size) {
        for (const position of Object.values(positions)) position[1] += bypasses.size * 34;
      }
    }
    const trace = selection?.column ? columnTrace(displayed) : null;
    const otherDataset = data.purpose === 'train' ? 'eval' : 'train';
    const connected = new Set(modelFocused && selection?.id === 'model'
      ? displayed.filter(link => link.confirmed && link.from !== otherDataset && link.to !== otherDataset)
      : trace ? trace.connections.keys() : displayed.filter(link => selection?.link
        ? link === selection.link : [link.from, link.to].includes(selection?.id)));
    const activeIds = new Set([...connected].flatMap(link => [link.from, link.to]));
    if (selection?.id) activeIds.add(selection.id);
    const cards = new Map();
    const canvas = element('canvas');
    canvas.width = graphWidth;
    graph.style.width = graphWidth + 'px';
    zoom.hidden = graphWidth <= layoutWidth;
    zoom.setAttribute('aria-pressed', String(fullSize && !zoom.hidden));
    graph.style.zoom = fullSize ? 1 : Math.min(1, layoutWidth / graphWidth);
    canvas.setAttribute('aria-hidden', 'true');
    graph.replaceChildren(canvas);

    for (const value of samples?.querySelectorAll('[data-map-dataset-field]') ?? []) {
      if (selection?.id === data.purpose && value.dataset.mapDatasetField === selection.column) {
        value.setAttribute('aria-current', 'true');
      } else {
        value.removeAttribute('aria-current');
      }
    }
    for (const [id, [x, y]] of Object.entries(positions)) {
      const [name, kind, columns] = assets[id];
      const active = activeIds.has(id);
      const card = element('article', null, `mapping-card${active ? ' is-active' : selection ? ' is-dim' : ''}`);
      if (modelFocused && id === 'model') card.classList.add('mapping-model-root');
      if (reveal && id !== 'model') card.style.setProperty('--map-delay', Math.round(x / 3) + 'ms');
      card.style.left = x + 'px';
      card.style.top = y + 'px';
      const header = control(null, name, 'mapping-card-top', id, { id }, selection?.id === id && !selection.column);
      header.append(element('span', kind), element('strong', name));
      const record = records[id];
      if (modelFocused && id === 'model') header.append(element('small', `${record.model_name} v${record.registry_version}`));
      else if (modelFocused && (id === 'train' || id === 'eval')) header.append(element('small', record.dataset_version));
      else if (id === 'snapshot_file') header.append(element('small', record['저장 상태']));
      else if (id === 'samples') header.append(element('small', '구성 행 열기'));
      else if (data.selected) header.append(element('small', record ? 'DB 기록 확인' : '연결 기록 없음'));
      const fields = element('div', null, 'mapping-columns');
      for (const column of columns) {
        const highlighted = trace?.columns.has(mapKey(id, column));
        const cls = 'mapping-column' + (highlighted ? ' is-active' : '');
        fields.append(control(column, name + '.' + column, cls, id + '-' + column, { id, column },
          selection?.id === id && selection.column === column));
      }
      card.append(header, fields);
      cards.set(id, card);
      graph.append(card);
    }
    canvas.height = Math.max(122, ...[...cards].map(([id, card]) => positions[id][1] + card.offsetHeight + 24));
    graph.style.height = canvas.height + 'px';

    const portY = (link, side, other) => {
      const id = link[side];
      if (currentView !== 'assets' && !modelFocused) return positions[id][1] + 34;
      const edges = displayed.filter(edge => edge[side] === id)
        .sort((a, b) => positions[a[other]][1] - positions[b[other]][1]);
      const height = cards.get(id).offsetHeight;
      return positions[id][1] + height * (edges.indexOf(link) + 1) / (edges.length + 1);
    };
    const ctx = canvas.getContext('2d');
    for (const link of displayed) {
      const [x1, y1] = positions[link.from];
      const [x2, y2] = positions[link.to];
      const vertical = x1 === x2;
      const verticalUp = vertical && y1 > y2;
      const reversed = x1 > x2;
      const width = cards.get(link.from).offsetWidth;
      const [startX, startY] = vertical ? [x1 + width / 2, verticalUp ? y1 : y1 + cards.get(link.from).offsetHeight]
        : [reversed ? x1 : x1 + width, portY(link, 'from', 'to')];
      const [endX, endY] = vertical ? [startX, verticalUp ? y2 + cards.get(link.to).offsetHeight : y2]
        : [reversed ? x2 + cards.get(link.to).offsetWidth : x2, portY(link, 'to', 'from')];
      const midX = (startX + endX) / 2;
      const passesTicket = link.from === 'silver' && link.to === 'message';
      const bypassY = bypasses.get(link);
      const midY = bypassY ?? (passesTicket
        ? positions.ticket[1] + cards.get('ticket').offsetHeight + 30
        : (startY + endY) / 2);
      const active = connected.has(link);
      ctx.strokeStyle = active ? '#2254d6' : selection ? '#b5c2d5' : '#6580aa';
      ctx.fillStyle = ctx.strokeStyle;
      ctx.lineWidth = active ? 2.5 : 1.5;
      ctx.setLineDash(link.reference ? [5, 4] : []);
      ctx.beginPath();
      ctx.moveTo(startX, startY);
      if (bypassY !== undefined) {
        // A direct link over intermediate cards needs its own lane above their column.
        const sign = reversed ? -1 : 1;
        const exitX = startX + 32 * sign;
        const entryX = endX - 32 * sign;
        ctx.bezierCurveTo(exitX, startY, exitX, bypassY, exitX + 16 * sign, bypassY);
        ctx.lineTo(entryX - 16 * sign, bypassY);
        ctx.bezierCurveTo(entryX, bypassY, entryX, endY, endX, endY);
      } else if (passesTicket) {
        ctx.quadraticCurveTo(startX + 50, midY, midX, midY);
        ctx.bezierCurveTo(endX - 25, midY, endX - 32, endY, endX, endY);
      } else {
        ctx.bezierCurveTo(midX, startY, midX, endY, endX, endY);
      }
      ctx.stroke();
      if (!link.reference) {
        ctx.beginPath();
        ctx.moveTo(endX, endY);
        const arrowBack = reversed ? endX + 7 : endX - 7;
        const verticalBack = verticalUp ? endY + 7 : endY - 7;
        ctx.lineTo(vertical ? endX - 4 : arrowBack, vertical ? verticalBack : endY - 4);
        ctx.lineTo(vertical ? endX + 4 : arrowBack, vertical ? verticalBack : endY + 4);
        ctx.fill();
      }
      const badge = control(link.reference ? '↔' : vertical ? (verticalUp ? '↑' : '↓') : reversed ? '←' : '→', link.label,
        'mapping-edge' + (active ? ' is-active' : selection ? ' is-dim' : ''),
        'edge-' + link.from + '-' + link.to, { link }, selection?.link === link);
      const assetCurve = currentView === 'assets' && !vertical && bypassY === undefined;
      // On dense joins keep the button near its source, along the same curve as the line.
      badge.style.left = (assetCurve ? 0.216 * startX + 0.720 * midX + 0.064 * endX : midX) - 14 + 'px';
      badge.style.top = (assetCurve ? 0.648 * startY + 0.352 * endY : midY) - 14 + 'px';
      if (reveal) badge.style.setProperty('--map-delay', Math.round(midX / 3) + 'ms');
      badge.title = link.label;
      graph.append(badge);
    }
    showDetails(trace, connected);
  }

  for (const tab of tabs) {
    tab.addEventListener('click', () => {
      clearInlineColumn();
      activePanel = '';
      currentView = tab.dataset.mapView;
      showEventRecords(false, true);
      modelFocused = false;
      datasetOpen = false;
      selection = focusForView();
      viewport.scrollLeft = 0;
      render();
    });
  }
  reset.addEventListener('click', () => {
    activePanel = '';
    showEventRecords(false, true);
    clearInlineColumn();
    modelFocused = currentView === 'model' && Boolean(samples);
    datasetOpen = false;
    selection = undefined;
    render();
  });
  zoom.addEventListener('click', () => {
    fullSize = !fullSize;
    render();
  });
  explorer.querySelector('[data-map-show-run]')?.addEventListener('click', () => {
    currentView = 'model';
    modelFocused = true;
    datasetOpen = false;
    selection = { id: 'run' };
    render();
    details.focus({ preventScroll: true });
  });
  if (!activePanel) render();
  const restoreEventTab = () => {
    const urlPanel = new URL(location.href).searchParams.get('panel');
    const processing = urlPanel === 'processing' || location.hash === '#lineage-processing';
    if (!processing) {
      activePanel = urlPanel === 'summary' && summaryPanel ? 'summary' : urlPanel === 'history' && historyPanel ? 'history' : '';
    }
    showEventRecords(processing);
    if (!panel.hidden && !layoutWidth) render();
  };
  if (eventTab) {
    eventTab.addEventListener('click', () => showEventRecords(eventPanel.hidden, true));
    window.addEventListener('popstate', restoreEventTab);
    restoreEventTab();
  }
  const resize = new ResizeObserver(() => {
    if (viewport.clientWidth && viewport.clientWidth !== layoutWidth) {
      const activeId = document.activeElement?.id;
      render();
      if (activeId) document.getElementById(activeId)?.focus({ preventScroll: true });
    }
  });
  resize.observe(viewport);
  return () => {
    if (eventTab) window.removeEventListener('popstate', restoreEventTab);
    clearInlineColumn();
    resize.disconnect();
  };
}

(() => {
  const copy = document.querySelector('[data-rag-copy]');
  copy?.addEventListener('click', async () => {
    const input = document.getElementById('rag-run-id');
    const status = document.querySelector('[data-rag-copy-status]');
    try {
      await navigator.clipboard.writeText(input.value);
      status.textContent = '실행 ID 복사됨';
    } catch {
      input.focus();
      input.select();
      status.textContent = '선택한 실행 ID를 복사하세요.';
    }
  });

  const workspace = document.querySelector('[data-model-workspace], [data-ticket-workspace]');
  const ticketWorkspace = workspace?.hasAttribute('data-ticket-workspace');
  const workspaceSelector = ticketWorkspace ? '[data-ticket-workspace]' : '[data-model-workspace]';
  let ticketMappingURL = location.href;
  if (ticketWorkspace) history.replaceState({ ...history.state, ticketMappingURL }, '');
  let request;
  let dispose = mountLineageMapping(document.querySelector('.mapping-explorer'), updateWorkspace);

  async function updateWorkspace(href, focusId, fromHistory = false) {
    if (!workspace) {
      location.assign(href);
      return;
    }
    request?.abort();
    const pending = new AbortController();
    request = pending;
    workspace.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(href, { signal: pending.signal });
      const html = await response.text();
      if (pending.signal.aborted) return;
      const incoming = new DOMParser().parseFromString(html, 'text/html');
      const replacement = incoming.querySelector(workspaceSelector);
      if (!replacement || !response.ok) throw new Error('Lineage workspace unavailable');
      const replacesFocus = workspace.contains(document.activeElement);
      const activeLink = replacesFocus && document.activeElement.closest('a')?.href;
      const scrollY = window.scrollY;
      dispose();
      if (ticketWorkspace) {
        const processing = workspace.querySelector('[data-map-event-panel]');
        const incomingProcessing = replacement.querySelector('[data-map-event-panel]');
        if (processing && incomingProcessing) {
          // Keep the processing controls mounted while updating their links for the selected execution.
          for (const link of incomingProcessing.querySelectorAll('[data-lineage-step]')) {
            const current = processing.querySelector(`[data-lineage-step="${CSS.escape(link.dataset.lineageStep)}"]`);
            if (current) current.href = link.href;
          }
          incomingProcessing.replaceWith(processing);
        }
      }
      workspace.replaceChildren(...replacement.childNodes);
      if (ticketWorkspace) ticketMappingURL = new URL(href, location.href).href;
      if (!fromHistory && new URL(href, location.href).href !== location.href) {
        history.pushState(ticketWorkspace ? { ticketMappingURL } : null, '', href);
      }
      for (const choice of document.querySelectorAll('[data-map-model-version]')) {
        const selected = new URL(choice.href).searchParams.get('run') === new URL(location.href).searchParams.get('run');
        if (selected) choice.setAttribute('aria-current', 'true');
        else choice.removeAttribute('aria-current');
      }
      dispose = mountLineageMapping(workspace.querySelector('.mapping-explorer'), updateWorkspace);
      const matchingLink = activeLink && [...workspace.querySelectorAll('a')].find(link => link.href === activeLink);
      const selectedRow = workspace.querySelector('.mapping-sample [aria-current="true"]');
      const rows = selectedRow?.closest('.mapping-sample-list');
      if (rows) {
        rows.scrollTop += selectedRow.getBoundingClientRect().top - rows.getBoundingClientRect().top - 8;
      }
      const focus = focusId ? document.getElementById(focusId)
        : matchingLink || selectedRow || workspace.querySelector('[data-map-samples]:not([hidden])');
      if (replacesFocus) focus?.focus({ preventScroll: true });
      if (ticketWorkspace) window.scrollTo({ top: scrollY, behavior: 'instant' });
    } catch {
      if (!pending.signal.aborted) {
        if (fromHistory) location.reload();
        else location.assign(href);
      }
    } finally {
      if (request === pending) workspace.removeAttribute('aria-busy');
    }
  }

  if (workspace) {
    document.addEventListener('click', event => {
      const selector = ticketWorkspace
        ? 'a[data-map-softening-tab], a[data-map-softening-link], a[data-map-classification-link], a[data-map-summary-link], a[data-map-history-tab]'
        : 'a[data-map-model-version], a[data-model-update]';
      const link = event.target.closest(selector);
      if (!link || event.defaultPrevented || event.button !== 0
        || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (ticketWorkspace && link.getAttribute('aria-current') === 'true') return;
      updateWorkspace(link.href, link.id || undefined);
    });
    window.addEventListener('popstate', event => {
      if (!ticketWorkspace) {
        updateWorkspace(location.href, undefined, true);
      } else if (event.state?.ticketMappingURL && event.state.ticketMappingURL !== ticketMappingURL) {
        updateWorkspace(event.state.ticketMappingURL, undefined, true);
      }
    });
  }
})();
