const deskHome = document.querySelector('#desk-home-view');
const deskCards = document.querySelector('#desk-cards');
const cardElements = new Map([...deskCards.children].map(card => [card.dataset.card, card]));
const storageKey = 'voc.work-home.' + deskHome.dataset.owner + '.v1';

function validCards(cards) {
  return Array.isArray(cards) && cards.length === cardElements.size &&
    new Set(cards.map(card => card?.id)).size === cardElements.size &&
    cards.every(card => cardElements.has(card?.id) && typeof card.visible === 'boolean');
}

function loadDeskCards() {
  const serverCards = JSON.parse(document.querySelector('#desk-saved-cards').textContent);
  if (validCards(serverCards)) return serverCards;
  try {
    const cards = JSON.parse(localStorage.getItem(storageKey));
    if (validCards(cards)) return cards;
  } catch {
    // Use the default order when old browser storage is unavailable.
  }
  return [...cardElements.keys()].map(id => ({id, visible: true}));
}

function openLegacySettings() {
  if (location.hash === '#02-02') {
    location.replace(document.querySelector('#desk-display-link').href);
  }
}

const savedCards = loadDeskCards();
const pairedCards = ['performance', 'tickets'];
const paired = pairedCards.every(id => savedCards.some(card => card.id === id && card.visible));
let pairPlaced = false;
for (const {id, visible} of savedCards) {
  const element = cardElements.get(id);
  element.hidden = !visible;
  if (paired && pairedCards.includes(id)) {
    if (!pairPlaced) deskCards.append(...pairedCards.map(key => cardElements.get(key)));
    pairPlaced = true;
  } else {
    deskCards.append(element);
  }
}
document.querySelector('#desk-empty').hidden = savedCards.some(card => card.visible);

window.addEventListener('hashchange', openLegacySettings);
openLegacySettings();

const assigned = cardElements.get('tickets');
if (!assigned.hidden) {
  const ticketList = assigned.querySelector('[data-home-ticket-list]');
  const count = assigned.querySelector('[data-home-ticket-count]');
  const status = assigned.querySelector('[data-home-ticket-status]');
  const preview = assigned.querySelector('[data-home-ticket-preview]');
  const title = preview.querySelector('[data-home-preview-title]');
  const previewStatus = preview.querySelector('[data-home-preview-status]');
  const inquiry = preview.querySelector('[data-home-preview-inquiry]');
  const body = preview.querySelector('[data-home-preview-body]');
  const detailLink = preview.querySelector('[data-home-preview-link]');
  let pendingPreview;

  async function openPreview(ticket) {
    pendingPreview?.abort();
    const controller = new AbortController();
    pendingPreview = controller;
    title.textContent = `#${ticket.ticket_number} ${ticket.title}`;
    body.textContent = '';
    inquiry.hidden = true;
    detailLink.hidden = true;
    previewStatus.textContent = '본문을 불러오는 중입니다.';
    preview.showModal();

    const uuid = encodeURIComponent(ticket.ticket_uuid);
    try {
      const url = assigned.dataset.detailApi.replace('TICKET_UUID', uuid);
      const response = await fetch(url, {signal: controller.signal});
      if (!response.ok) throw new Error();
      const {messages} = await response.json();
      if (controller.signal.aborted) return;
      const message = messages.find(row => row.sender_type === 'customer' && row.message_type === 'inquiry');
      body.textContent = message?.body ?? '';
      inquiry.hidden = !body.textContent.trim();
      previewStatus.textContent = inquiry.hidden ? '표시할 고객 문의 본문이 없습니다.' : '';
      detailLink.href = detailLink.dataset.detailUrl.replace('00000000-0000-0000-0000-000000000000', uuid) + '?scope=mine';
      detailLink.hidden = false;
    } catch {
      if (!controller.signal.aborted) previewStatus.textContent = '티켓 본문을 불러오지 못했습니다.';
    }
  }

  preview.addEventListener('close', () => {
    if (!preview.open) pendingPreview?.abort();
  });
  preview.addEventListener('click', event => {
    if (event.target !== preview) return;
    const panel = preview.getBoundingClientRect();
    if (event.clientX < panel.left || event.clientY < panel.top) preview.close();
  });

  (async () => {
    try {
      const url = new URL(assigned.dataset.homeTicketsUrl, location.href);
      url.searchParams.set('scope', 'mine');
      const response = await fetch(url);
      if (!response.ok) throw new Error();
      const {items, total} = await response.json();
      status.textContent = items.length ? '' : '내게 할당된 티켓이 없습니다.';
      count.textContent = `${total}건`;
      count.hidden = false;
      for (const ticket of items.slice(0, 5)) {
        const item = document.createElement('li');
        const button = document.createElement('button');
        const subtitle = document.createElement('small');
        const name = document.createElement('strong');
        button.type = 'button';
        button.setAttribute('aria-haspopup', 'dialog');
        subtitle.textContent = `#${ticket.ticket_number} · ${ticket.status}`;
        name.textContent = ticket.title;
        button.append(name, subtitle);
        button.addEventListener('click', () => openPreview(ticket));
        item.append(button);
        ticketList.append(item);
      }
    } catch {
      status.textContent = '할당된 티켓을 불러오지 못했습니다.';
    }
  })();
}
