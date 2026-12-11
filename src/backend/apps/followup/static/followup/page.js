document.querySelectorAll('[data-follow-dialog]').forEach(button => {
  const dialog = document.getElementById(button.dataset.followDialog);
  button.addEventListener('click', () => dialog.showModal());
  dialog.querySelector('[data-close-dialog]').addEventListener('click', () => dialog.close());
  if (dialog.hasAttribute('data-reopen')) dialog.showModal();
});

const detail = document.getElementById('follow-detail');
if (detail && !document.querySelector('dialog[open]')) {
  detail.querySelector('h2').focus({ preventScroll: true });
}

const badges = document.querySelectorAll('[data-scheduled-at]');

function updateSchedule() {
  const now = Date.now();
  for (const badge of badges) {
    const late = Date.parse(badge.dataset.scheduledAt) < now;
    badge.classList.toggle('late', late);
    badge.classList.toggle('waiting', !late);
    badge.textContent = late ? '기한 지남' : '예정';
  }
}

updateSchedule();
window.setInterval(updateSchedule, 1000);
