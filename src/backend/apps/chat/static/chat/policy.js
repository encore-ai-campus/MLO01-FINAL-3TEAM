const widget = document.querySelector('[data-policy-widget]');
if (widget) {
  const launch = widget.querySelector('.policy-launch');
  const panel = widget.querySelector('#policy-panel');
  const form = panel.querySelector('form');
  const input = form.elements.question;
  const status = panel.querySelector('[data-status]');
  const results = panel.querySelector('[data-results]');
  const response = panel.querySelector('[data-response]');
  const content = panel.querySelector('.policy-content');
  let requestId = 0;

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

  async function request(url, options) {
    const res = await fetch(url, options);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail?.message || '요청을 처리하지 못했습니다.');
    return data;
  }

  async function readSection(section, question) {
    const id = ++requestId;
    status.textContent = '선택한 조항을 읽고 있습니다…';
    response.replaceChildren();
    try {
      const url = widget.dataset.answer.replace('00000000-0000-0000-0000-000000000000', section);
      const data = await request(url, {method: 'POST', headers: {'X-CSRFToken': form.elements.csrfmiddlewaretoken.value},
                                       body: new URLSearchParams({question})});
      if (id !== requestId) return;
      const source = data.source;
      results.hidden = true;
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
        results.hidden = false;
        results.querySelector('button')?.focus();
        status.textContent = '답변을 받을 조항을 선택하세요.';
      });
      response.append(back);
      status.textContent = '답변을 확인하세요.';
      content.scrollTop = 0;
    } catch (error) {
      if (id === requestId) status.textContent = error.message;
    }
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    const question = input.value.trim();
    if (!question) return;
    const id = ++requestId;
    status.textContent = '시행 중인 규정을 검색하고 있습니다…';
    results.replaceChildren();
    results.hidden = false;
    response.replaceChildren();
    try {
      const data = await request(widget.dataset.search, {
        method: 'POST', headers: {'X-CSRFToken': form.elements.csrfmiddlewaretoken.value},
        body: new URLSearchParams({question}),
      });
      if (id !== requestId) return;
      const methods = {hybrid: '의미와 키워드로 찾은 규정', semantic: '의미 검색으로 찾은 규정', keyword: '키워드로 찾은 규정'};
      status.textContent = data.items.length
        ? (methods[data.candidate_method || data.method] || methods.keyword)
        : '현재 시행 중인 규정에서 근거를 찾지 못했습니다.';
      if (data.items.length) {
        response.append(element('h3', '답변'), element('p', data.answer));
        for (const quote of data.quotes) {
          const details = element('details', '');
          details.append(element('summary', '[' + quote.id + '] ' + quote.title + ' · v' + quote.version_no),
                         element('small', quote.heading_path + ' · ' + quote.location), element('blockquote', quote.text));
          response.append(details);
        }
      }
      for (const item of data.items) {
        const button = element('button', '');
        button.type = 'button';
        button.className = 'policy-result';
        button.append(element('strong', item.title + ' · ' + item.heading_path), element('small', item.excerpt || item.source_locator));
        button.addEventListener('click', () => readSection(item.section_id, question));
        results.append(button);
      }
    } catch (error) {
      if (id === requestId) status.textContent = error.message;
    }
  });
}
