(() => {
  const explorer = document.querySelector('.mapping-explorer');
  if (!explorer) return;
  const data = JSON.parse(explorer.querySelector('#lineage-map-data').textContent);
  const { assetMap } = data;
  const records = { ...data.records, ...assetMap?.records };
  const viewport = explorer.querySelector('[data-map-viewport]');
  const graph = explorer.querySelector('[data-map-graph]');
  const details = explorer.querySelector('[data-map-details]');
  const samplesTemplate = explorer.querySelector('[data-map-samples]');
  const tabs = [...explorer.querySelectorAll('[data-map-view]')];
  const modelList = document.querySelector('[data-map-model-list]');
  const modelChoices = [...(modelList?.querySelectorAll('[data-map-model-version]') ?? [])];
  const params = new URLSearchParams(location.search);

  const assets = {
    bronze: ['voc.bronze_message', 'Bronze · 수집 원본', ['event_id', 'source_message_id', 'raw_payload_json']],
    outbox: ['voc.standardize_outbox', 'Flink · 정제 요청', ['event_id', 'body_version', 'published_at']],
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
    job: ['voc.classification_job', '티켓 분류 요청', ['request_id', 'body_version', 'preprocess_version', 'label']],
    attempt: ['voc.classification_attempt', '실제 응답 모델', ['request_id', 'attempt_no', 'served_version']],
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
      Boolean(samplesTemplate?.content.querySelector('.mapping-sample'))),
    join('input', 'job', '분류가 참조한 본문과 전처리 버전', [['body_version', 'body_version'], ['preprocess_version', 'preprocess_version']], sameRevision('input', 'job')),
    join('feature', 'job', '분류가 참조한 피처 스냅샷', [['feature_snapshot_id', 'feature_snapshot_id']], has('feature') && has('job'), true),
    join('job', 'attempt', '분류 요청에 실제 응답한 모델 확인', [['request_id', 'request_id']], has('attempt') && records.attempt.attempt_no !== null),
    ...(assetMap?.links ?? []),
  ];

  const views = {
    ingest: ['원본 수집에서 피처 저장까지', { bronze: [14, 142], outbox: [260, 142], silver: [506, 142],
      ticket: [752, 22], message: [998, 22], input: [752, 244], feature: [998, 244] }],
    model: ['피처 저장에서 모델 등록까지', { feature: [14, 108], item: [260, 132], dataset: [506, 132],
      run: [752, 132], model: [998, 132] }],
    classification: ['수집 원문에서 적용된 분류 결과까지', { bronze: [14, 142], silver: [260, data.historicalSilverMissing ? 16 : 142],
      input: [506, 142], ...(has('feature') ? { feature: [506, 310] } : {}), job: [752, 142], attempt: [998, 142] }],
    ...(assetMap ? { assets: [assetMap.title, assetMap.positions] } : {}),
  };

  const describe = value => value == null || value === '' ? '기록 없음' : String(value);
  const mapKey = (id, column) => id + '.' + column;
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  const memberY = data.purpose === 'train' ? 74 : 270;
  const samplesX = 752;
  let currentView = data.initial;
  const focusOnLoad = currentView === 'model' && has('model') && params.get('focus') === 'model';
  const inspectDataset = params.get('inspect') === 'dataset';
  const requestedColumn = params.get('column');
  const datasetColumn = assets[data.purpose][2].includes(requestedColumn) ? requestedColumn : undefined;
  let modelFocused = focusOnLoad && (inspectDataset || reducedMotion.matches);
  let selection = modelFocused ? (inspectDataset ? { id: data.purpose, column: datasetColumn } : { id: 'model' }) : undefined;
  let layoutWidth = 0;
  let revealDownstream = Boolean(assetMap?.downstream) && !reducedMotion.matches;

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function selectModel(value) {
    if (!has('model')) {
      if (!modelList) {
        location.assign('?view=flow&target=model&pick=model#lineage-map');
      } else if (modelChoices.length === 1 && modelList.hasAttribute('data-map-complete-list')) {
        location.assign(modelChoices[0].href);
      } else {
        selection = value;
        render();
        details.querySelector('a')?.focus();
      }
      return;
    }

    const before = !modelFocused ? graph.querySelector('#mapping-model').closest('.mapping-card').getBoundingClientRect() : null;
    modelFocused = true;
    selection = value;
    if (before) viewport.scrollLeft = 0;
    render(before);
  }

  function control(text, label, className, id, value, pressed) {
    const button = element('button', text, className);
    button.id = 'mapping-' + id;
    button.type = 'button';
    button.setAttribute('aria-label', label);
    button.setAttribute('aria-pressed', String(pressed));
    button.addEventListener('click', () => {
      const [assetName, assetKind] = assets[value.id] ?? [];
      if (value.id && (
        currentView === 'ingest' || (currentView === 'assets' && !assetMap.downstream && assetKind === 'PostgreSQL 테이블')
      )) {
        const query = new URLSearchParams({ view: 'flow', target: 'assets', source: assetName });
        if (value.column) query.set('column', value.column);
        location.assign('?' + query + '#lineage-map');
        return;
      }
      if (modelFocused && (value.id === 'train' || value.id === 'eval') && value.id !== data.purpose) {
        location.assign(datasetURL(value.id, 'lineage-map', value.column));
        return;
      }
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

  function datasetURL(purpose, anchor, column) {
    const params = new URLSearchParams(location.search);
    params.set('purpose', purpose);
    params.set('focus', 'model');
    params.set('inspect', 'dataset');
    if (column) params.set('column', column);
    else params.delete('column');
    if (purpose !== data.purpose) {
      params.delete('feature');
      params.delete('page');
    }
    return '?' + params + '#' + anchor;
  }

  function datasetLink(purpose) {
    const link = element('a', purpose === 'train' ? '학습 데이터셋 구성 행 보기' : '평가 데이터셋 구성 행 보기',
      'settings-inline-link');
    link.href = purpose === data.purpose ? '#trace-rows-heading' : datasetURL(purpose, 'trace-rows-heading');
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
      const fields = column && Object.hasOwn(record, column) ? [[column, record[column]]] : Object.entries(record);
      const list = element('dl', null, 'mapping-values');
      for (const [key, value] of fields) {
        const sql = currentView === 'assets' && /SQL|PromQL/.test(key);
        const item = element('dd', sql ? null : describe(value));
        if (sql) item.append(element('pre', describe(value), 'mapping-query'));
        list.append(element('dt', key), item);
      }
      details.append(list);
    } else if (id && data.selected) {
      details.append(element('p', id === 'silver' && data.historicalSilverMissing
        ? '당시 Silver 본문 기록을 조회할 수 없습니다.' : '이 선택에 연결된 기록이 없습니다.'));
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
          choices.append(link);
        }
        details.append(choices);
      }
      return;
    }
    if (modelFocused && (id === 'train' || id === 'eval')) details.append(datasetLink(id));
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

  function render(previousBox) {
    layoutWidth = viewport.clientWidth;
    const sampleWidth = Math.max(210, Math.min(layoutWidth - 24, Math.max(400, layoutWidth - samplesX - 16)));
    const sampleRight = samplesX + sampleWidth;
    const [title, positions] = modelFocused ? ['모델 버전에서 학습 데이터까지', {
      model: [20, 162], run: [260, 162], train: [506, 74], eval: [506, 270],
      snapshot_file: [260, 355],
      samples: [samplesX, data.purpose === 'train' ? 50 : 115],
      ...(has('item') ? { item: [sampleRight + 50, memberY], feature: [sampleRight + 296, memberY] } : {}),
    }] : views[currentView];
    const enteringModel = Boolean(previousBox) && !reducedMotion.matches;
    const reveal = enteringModel || revealDownstream;
    revealDownstream = false;
    graph.classList.toggle('mapping-model-summary', modelFocused);
    graph.classList.toggle('mapping-reveal', reveal);
    explorer.querySelector('[data-map-heading]').textContent = title;
    for (const tab of tabs) tab.setAttribute('aria-pressed', String(tab.dataset.mapView === currentView));
    const displayed = links.filter(link => positions[link.from] && positions[link.to]
      && (link.from !== 'bronze' || link.to !== 'silver' || currentView === 'classification')
      && (link.from !== 'bronze' || link.to !== 'input' || data.historicalSilverMissing));
    const trace = selection?.column ? columnTrace(displayed) : null;
    const connected = new Set(modelFocused && selection?.id === 'model'
      ? displayed.filter(link => link.confirmed && link.from !== 'eval' && link.to !== 'eval')
      : trace ? trace.connections.keys() : displayed.filter(link => selection?.link
        ? link === selection.link : [link.from, link.to].includes(selection?.id)));
    const activeIds = new Set([...connected].flatMap(link => [link.from, link.to]));
    if (selection?.id) activeIds.add(selection.id);
    const cards = new Map();
    const canvas = element('canvas');
    canvas.width = currentView === 'assets' ? Math.max(...Object.values(positions).map(([x]) => x)) + 210
      : modelFocused ? sampleRight + (has('item') ? 498 : 16) : 1194;
    canvas.height = currentView === 'assets' ? Math.max(180, ...Object.values(positions).map(([, y]) => y + 95))
      : modelFocused ? 550 : 476;
    graph.style.width = canvas.width + 'px';
    graph.style.height = canvas.height + 'px';
    canvas.setAttribute('aria-hidden', 'true');
    graph.replaceChildren(canvas);

    for (const [id, [x, y]] of Object.entries(positions)) {
      if (id === 'samples') {
        const samples = samplesTemplate.content.firstElementChild.cloneNode(true);
        if (selection?.id === data.purpose && selection.column) {
          for (const value of samples.querySelectorAll('[data-map-dataset-field]')) {
            if (value.dataset.mapDatasetField === selection.column) value.setAttribute('aria-current', 'true');
          }
        }
        samples.style.left = x + 'px';
        samples.style.top = y + 'px';
        samples.style.width = sampleWidth + 'px';
        if (enteringModel) samples.style.setProperty('--map-delay', '280ms');
        cards.set(id, samples);
        graph.append(samples);
        graph.style.height = Math.max(canvas.height, y + samples.offsetHeight + 24) + 'px';
        continue;
      }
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
    if (enteringModel) {
      const card = cards.get('model');
      const current = card.getBoundingClientRect();
      card.animate([
        { transform: `translate(${previousBox.left - current.left}px, ${previousBox.top - current.top}px) scale(.87)` },
        { transform: 'translate(0, 0) scale(1)' },
      ], { duration: 460, easing: 'cubic-bezier(.2,.8,.2,1)' });
    }

    const ctx = canvas.getContext('2d');
    for (const link of displayed) {
      const [x1, y1] = positions[link.from];
      const [x2, y2] = positions[link.to];
      const vertical = x1 === x2;
      const verticalUp = vertical && y1 > y2;
      const reversed = x1 > x2;
      const width = cards.get(link.from).offsetWidth;
      const [startX, startY] = vertical ? [x1 + width / 2, verticalUp ? y1 : y1 + cards.get(link.from).offsetHeight]
        : [reversed ? x1 : x1 + width, link.from === 'samples' ? y2 + 34 : y1 + 34];
      const [endX, endY] = vertical ? [startX, verticalUp ? y2 + cards.get(link.to).offsetHeight : y2]
        : [reversed ? x2 + cards.get(link.to).offsetWidth : x2, y2 + 34];
      const midX = (startX + endX) / 2;
      const passesTicket = link.from === 'silver' && link.to === 'message';
      const midY = passesTicket
        ? positions.ticket[1] + cards.get('ticket').offsetHeight + 30
        : (startY + endY) / 2;
      const active = connected.has(link);
      ctx.strokeStyle = active ? '#2254d6' : selection ? '#b5c2d5' : '#6580aa';
      ctx.fillStyle = ctx.strokeStyle;
      ctx.lineWidth = active ? 2.5 : 1.5;
      ctx.setLineDash(link.reference ? [5, 4] : []);
      ctx.beginPath();
      ctx.moveTo(startX, startY);
      if (passesTicket) {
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
      badge.style.left = midX - 14 + 'px';
      badge.style.top = midY - 14 + 'px';
      if (reveal) badge.style.setProperty('--map-delay', Math.round(midX / 3) + 'ms');
      badge.title = link.label;
      graph.append(badge);
    }
    showDetails(trace, connected);
  }

  for (const tab of tabs) {
    tab.addEventListener('click', () => {
      currentView = tab.dataset.mapView;
      modelFocused = false;
      selection = undefined;
      viewport.scrollLeft = 0;
      render();
    });
  }
  explorer.querySelector('[data-map-reset]').addEventListener('click', () => {
    modelFocused = false;
    selection = undefined;
    render();
  });
  render();
  if (samplesTemplate) {
    new ResizeObserver(() => {
      if (modelFocused && viewport.clientWidth !== layoutWidth) {
        const activeId = document.activeElement?.id;
        render();
        if (activeId) document.getElementById(activeId)?.focus({ preventScroll: true });
      }
    }).observe(viewport);
  }
  if (focusOnLoad && !modelFocused) {
    requestAnimationFrame(() => requestAnimationFrame(() => {
      if (currentView === 'model' && !selection) selectModel({ id: 'model' });
    }));
  } else if (currentView === 'model' && !has('model') && params.get('pick') === 'model') {
    selectModel({ id: 'model' });
  }
})();
