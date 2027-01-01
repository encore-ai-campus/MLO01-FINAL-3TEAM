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
  let searchResult;
  let context;
  const reset = form.querySelector('[data-new-question]');
  const submit = form.querySelector('[type="submit"]');
  const label = form.querySelector('label[for="policy-question"]');
  const mode = form.querySelector('.policy-mode');
  const modeHint = form.querySelector('#policy-mode-hint');
  const descriptions = {
    auto: '‘자세히’, ‘예외까지’ 등을 입력하면 상세로 답변합니다.',
    standard: '핵심 결론과 근거를 간결하게 안내합니다.',
    detailed: '근거가 있는 예외와 처리 절차도 함께 안내합니다.',
  };
  function syncMode() {
    modeHint.textContent = descriptions[form.elements.mode.value];
  }
  mode.addEventListener('change', syncMode);
  syncMode();
  const placeholder = input.placeholder;

  function setContext(next) {
    context = next;
    reset.hidden = !context;
    label.textContent = context ? '추가 조건 입력' : '질문 또는 키워드';
    submit.textContent = context ? '다시 검색' : '검색';
    input.maxLength = context?.remaining || 400;
    input.placeholder = context ? '개인정보 없이 조건만 입력하세요' : placeholder;
    if (next) {
      input.value = '';
      if (!panel.hidden) input.focus();
    }
  }

  reset.addEventListener('click', () => {
    controller?.abort();
    requestId += 1;
    finish(requestId);
    setContext(null);
    input.value = '';
    status.textContent = '';
    searchResult = null;
    response.replaceChildren();
    results.replaceChildren();
    alternatives.hidden = true;
    input.focus();
  });

  const stageLabels = {
    plan: '질문 분석 중 · 무엇을 확인할지 정리하고 있어요.',
    search: '검색 중 · 현재 시행 중인 규정을 찾고 있어요.',
    compose: '답변 작성 중 · 질문에 적용되는 조건을 살펴보고 있어요.',
    verify: '확인 중 · 인용할 조항과 규정 버전을 대조하고 있어요.',
  };

  function begin(message) {
    controller?.abort();
    controller = new AbortController();
    progress.hidden = false;
    progress.textContent = message;
    content.scrollTop = 0;
    status.textContent = '';
    response.setAttribute('aria-busy', 'true');
    return ++requestId;
  }

  function finish(id) {
    if (id !== requestId) return;
    progress.hidden = true;
    progress.textContent = '';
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

  function showGreeting(text, parent) {
    const greeting = element('p', text);
    greeting.className = 'policy-greeting';
    parent.append(greeting);
  }

  function showText(data, parent) {
    const text = data.display_answer || data.answer;
    const lines = text.split('\n');
    if (data.display_answer && lines.length > 1 && lines[0].startsWith('안녕하세요,')) {
      showGreeting(lines.shift(), parent);
    }
    const grouped = data.details?.length > 1 && lines.length === data.details.length;
    const answer = element(grouped ? 'ul' : 'p', '');
    answer.className = 'policy-answer';
    if (grouped) {
      for (const line of lines) answer.append(element('li', line));
    } else {
      answer.textContent = lines.join('\n');
    }
    if (data.followup || data.unavailable) answer.classList.add('policy-notice');
    parent.append(answer);
  }

  function showAnswer(data, parent) {
    showText(data, parent);
    if (data.quotes.length && data.customer_check?.prompt) {
      const check = element('aside', '');
      check.className = 'policy-customer-check';
      check.append(element('strong', '고객에게 확인할 사항'),
        element('p', data.customer_check.prompt),
        element('small', '고객에게 전달할 질문입니다. 규정 찾기에 실제 번호를 입력하지 마세요.'));
      parent.append(check);
    }
    if (data.followup?.prompt) parent.append(element('p', data.followup.prompt));
    if (data.followup && parent !== response) {
      const add = element('button', '이 항목에 조건 추가');
      add.type = 'button';
      add.className = 'desk-button';
      add.addEventListener('click', () => setContext(data.followup));
      parent.append(add);
    }
    if (!data.quotes.length) return;
    parent.append(element('strong', '관련 조항'));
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
        parent.append(details);
      }
      details.append(element('small', quote.location), element('blockquote', quote.text));
    }
  }

  function renderAnswer(data) {
    response.replaceChildren();
    if (data.greeting) showGreeting(data.greeting, response);
    if (!data.parts) {
      showAnswer(data, response);
      return;
    }
    const labels = {confirmed: '확인됨', unconfirmed: '근거 미확인', needs_clarification: '추가 정보 필요'};
    if (data.coverage) {
      const {confirmed, total} = data.coverage;
      response.append(element('p', total + '개 항목 중 ' + confirmed + '개 확인'));
    }
    for (const [index, part] of data.parts.entries()) {
      if (part.shared_with) continue;
      const group = element('section', '');
      group.className = 'policy-part';
      const labelsForGroup = data.parts.flatMap((item, i) =>
        i === index || item.shared_with === index + 1 ? [item.label || '항목 ' + (i + 1)] : []);
      group.append(element('h3', labelsForGroup.join(' · ')));
      if (labels[part.status]) group.append(element('small', labels[part.status]));
      showAnswer(part, group);
      response.append(group);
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
    setContext(null);
    const id = begin('선택하신 조항에서 이 질문의 근거를 확인할게요.');
    response.replaceChildren();
    try {
      const url = widget.dataset.answer.replace('00000000-0000-0000-0000-000000000000', section);
      const data = await request(url, {method: 'POST', headers: {'X-CSRFToken': form.elements.csrfmiddlewaretoken.value},
                                       body: new URLSearchParams({question}), signal: controller.signal});
      if (id !== requestId) return;
      const source = data.source;
      alternatives.hidden = true;
      showText(data, response);
      response.append(element('h3', '근거'), element('p', source.title + ' · v' + source.version_no + ' · ' + source.effective_from + ' 시행'),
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
        if (searchResult) {
          setContext(searchResult.followup);
          renderAnswer(searchResult);
        }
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

  // Server repeats this check for the API, older clients and signed continuations.
  function maskIdentifiers(text) {
    const label = /(?:(?:주문|운송장|송장|배송|택배|등기)\s*(?:번호|넘버|no\.?|id|#)|(?:order|tracking|waybill)\s*(?:number|no\.?|id|#)|운송장|송장)(?:은|는|이|가|로)?[\s:=：#\]()（「-]*/;
    const value = /[0-9]+(?:-[0-9]+| +[0-9]{2,}(?![0-9:]|원|시간|분|초|개월|년|월|일|시|건|개|%))*(?![a-z0-9_-])|[a-z0-9]+(?:[-_][a-z0-9]+)*/;
    const candidate = new RegExp('(' + label.source + ')?(' + value.source + ')', 'gi');
    const folded = text.replace(/[０-９]/g, ch => String(ch.charCodeAt(0) - 0xff10)).replace(/[‐‑–—－]/g, '-').replace(/[\u3000\u00a0\t]/g, ' ');
    return folded.replace(candidate, (match, prefix, code, offset) => {
      const digits = code.replace(/\D/g, '').length;
      const original = text.slice(offset, offset + match.length);
      if (!digits || (!prefix && digits < 10 && !/^(?:ORD|TRK)-/i.test(code))) return original;
      if (digits <= 3 && /^(?:,\d|원|만원|개월|시간|분|초|년|월|일|시|건|개|%|번지)/.test(text.slice(offset + match.length))) return original;
      return original.slice(0, -code.length) + '[번호]';
    });
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    const question = maskIdentifiers(input.value.trim());
    if (!question) return;
    input.value = question;
    const params = new URLSearchParams({question, mode: form.elements.mode.value});
    if (context) params.set('continuation', context.token);
    const combined = context ? '(' + question + ') ' + context.question : question;
    const id = begin('질문하신 내용을 사내 규정에서 확인할게요.');
    searchResult = null;
    results.replaceChildren();
    alternatives.open = false;
    alternatives.hidden = true;
    response.replaceChildren();
    try {
      const data = await request(widget.dataset.search, {
        method: 'POST', headers: {'X-CSRFToken': form.elements.csrfmiddlewaretoken.value,
          Accept: window.ReadableStream ? 'application/x-ndjson' : 'application/json'},
        body: params, signal: controller.signal,
      }, label => { if (id === requestId) progress.textContent = label; });
      if (id !== requestId) return;
      status.textContent = '';
      searchResult = data;
      if (context) input.value = '';
      setContext(data.followup);
      renderAnswer(data);
      content.scrollTop = 0;
      const parts = data.parts || [{...data, question: combined}];
      for (const [index, part] of parts.entries()) {
        if (!part.unavailable || !part.items?.length) continue;
        alternatives.hidden = false;
        if (data.parts) results.append(element('h3', part.label || '항목 ' + (index + 1)));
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
