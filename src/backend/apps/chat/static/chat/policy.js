const widget = document.querySelector('[data-policy-widget]');
if (widget) {
  const launch = widget.querySelector('.policy-launch');
  const panel = widget.querySelector('#policy-panel');
  const form = panel.querySelector('form');
  const input = form.elements.question;
  const status = panel.querySelector('[data-status]');
  const progress = panel.querySelector('[data-progress]');
  const alternatives = panel.querySelector('[data-alternatives]');
  const results = panel.querySelector('[data-results]');
  const response = panel.querySelector('[data-response]');
  const content = panel.querySelector('.policy-content');
  let requestId = 0;
  let controller;

  const stageLabels = {
    search: '시행 중인 규정을 검색하는 중',
    compose: '찾은 조항으로 답변을 작성하는 중',
    verify: '인용할 조항과 적용 버전을 확인하는 중',
  };

  function begin(message) {
    controller?.abort();
    controller = new AbortController();
    progress.replaceChildren(element('li', message));
    progress.hidden = false;
    status.textContent = '';
    response.setAttribute('aria-busy', 'true');
    return ++requestId;
  }

  function finish(id) {
    if (id !== requestId) return;
    progress.hidden = true;
    progress.replaceChildren();
    response.removeAttribute('aria-busy');
  }

  function toggle(open) {
    panel.hidden = !open;
    launch.setAttribute('aria-expanded', String(open));
    launch.textContent = open ? '규정 찾기 닫기' : '사내 규정 찾기';
    (open ? input : launch).focus();
  }
  launch.addEventListener('click', () => toggle(panel.hidden));
  panel.querySelector('[data-close]').addEventListener('click', () => toggle(false));
  panel.addEventListener('keydown', event => { if (event.key === 'Escape') toggle(false); });

  function element(tag, content) {
    const node = document.createElement(tag);
    node.textContent = content;
    return node;
  }

  function showAnswer(data) {
    const answer = element('p', data.answer);
    answer.className = 'policy-answer';
    response.append(answer);
    if (!data.quotes.length) return;
    response.append(element('h3', '관련 조항'));
    const sections = new Map();
    for (const quote of data.quotes) {
      let details = sections.get(quote.section_id);
      if (!details) {
        details = document.createElement('details');
        const headings = quote.heading_path.split(' › ');
        const article = headings.findLast(heading => /^제\s*\d+\s*조/.test(heading)) || headings.at(-1);
        const clause = article.replace(/^(제\s*\d+\s*조(?:의\s*\d+)?)\s*[（(](.+)[）)]$/, '$1 〈$2〉');
        const label = clause === quote.title ? quote.title : quote.title + ' · ' + clause;
        details.append(element('summary', label), element('small',
          '등록 버전 v' + quote.version_no + (quote.effective_from ? ' · ' + quote.effective_from + ' 시행' : '')));
        sections.set(quote.section_id, details);
        response.append(details);
      }
      details.append(element('small', quote.location), element('blockquote', quote.text));
    }
  }

  async function request(url, options, onStage) {
    const res = await fetch(url, options);
    if (res.ok && res.headers.get('content-type')?.includes('application/x-ndjson')) {
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      try {
        while (true) {
          const {value, done} = await reader.read();
          buffer += decoder.decode(value, {stream: !done});
          const lines = buffer.split('\n');
          buffer = lines.pop();
          for (const line of lines) {
            const event = JSON.parse(line);
            if (event.error) throw new Error(event.error);
            if (event.result) return event.result;
            if (stageLabels[event.stage]) onStage?.(stageLabels[event.stage]);
          }
          if (done) throw new Error('답변 연결이 끊겼습니다. 다시 검색해 주세요.');
        }
      } finally {
        reader.releaseLock();
      }
    }
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail?.message || '요청을 처리하지 못했습니다.');
    return data;
  }

  async function readSection(section, question) {
    const id = begin('선택한 조항을 읽는 중');
    response.replaceChildren();
    try {
      const url = widget.dataset.answer.replace('00000000-0000-0000-0000-000000000000', section);
      const data = await request(url, {method: 'POST', headers: {'X-CSRFToken': form.elements.csrfmiddlewaretoken.value},
                                       body: new URLSearchParams({question}), signal: controller.signal});
      if (id !== requestId) return;
      const source = data.source;
      alternatives.hidden = true;
      response.append(element('h3', '답변'), element('p', data.answer),
        element('h3', '근거'), element('p', source.title + ' · v' + source.version_no + ' · ' + source.effective_from + ' 시행'),
        element('small', source.heading_path + ' · ' + source.source_locator));
      if (data.partial) response.append(element('small', '선택한 조항의 일부를 바탕으로 발췌했습니다.'));
      for (const quote of data.quotes) {
        const details = element('details', '');
        details.append(element('summary', quote.location), element('blockquote', quote.text));
        response.append(details);
      }
      const original = element('details', '');
      original.open = !data.quotes.length;
      original.append(element('summary', '조항 원문 보기'), element('p', source.body_text));
      response.append(original);
      const back = element('button', '다른 조항 선택');
      back.type = 'button';
      back.className = 'desk-button';
      back.addEventListener('click', () => {
        response.replaceChildren();
        alternatives.hidden = false;
        alternatives.open = true;
        results.querySelector('button')?.focus();
        status.textContent = '답변을 받을 조항을 선택하세요.';
      });
      response.append(back);
      status.textContent = '답변을 확인하세요.';
      content.scrollTop = 0;
    } catch (error) {
      if (id === requestId) status.textContent = error.message;
    } finally {
      finish(id);
    }
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    const question = input.value.trim();
    if (!question) return;
    const id = begin('질문을 보내는 중');
    results.replaceChildren();
    alternatives.open = false;
    alternatives.hidden = true;
    response.replaceChildren();
    try {
      const data = await request(widget.dataset.search, {
        method: 'POST', headers: {'X-CSRFToken': form.elements.csrfmiddlewaretoken.value,
          Accept: window.ReadableStream ? 'application/x-ndjson' : 'application/json'},
        body: new URLSearchParams({question}), signal: controller.signal,
      }, label => { if (id === requestId) progress.append(element('li', label)); });
      if (id !== requestId) return;
      status.textContent = '';
      if (data.parts) {
        for (const part of data.parts) {
          response.append(element('h3', part.label || part.question));
          showAnswer(part);
        }
      } else {
        showAnswer(data);
      }
      content.scrollTop = 0;
      for (const part of data.parts || [{...data, question}]) {
        if (!part.unavailable || !part.items?.length) continue;
        alternatives.hidden = false;
        if (data.parts) results.append(element('h3', part.question));
        for (const item of part.items) {
          const button = element('button', '');
          button.type = 'button';
          button.className = 'policy-result';
          button.append(element('strong', item.title + ' · ' + item.heading_path), element('small', item.excerpt || item.source_locator));
          button.addEventListener('click', () => readSection(item.section_id, part.question));
          results.append(button);
        }
      }
    } catch (error) {
      if (id === requestId) status.textContent = error.message;
    } finally {
      finish(id);
    }
  });
}
