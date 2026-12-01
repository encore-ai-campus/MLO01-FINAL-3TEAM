for (const button of document.querySelectorAll('[data-settings-dialog]')) {
  const dialog = document.getElementById(button.getAttribute('aria-controls'));
  button.addEventListener('click', () => dialog.showModal());
  dialog.addEventListener('close', () => button.focus());
  if (dialog.hasAttribute('data-settings-reopen')) {
    dialog.showModal();
    dialog.querySelector('[aria-invalid="true"]')?.focus();
  }
  dialog.querySelector('[data-settings-close]')?.addEventListener('click', () => dialog.close());
  dialog.addEventListener('click', event => {
    if (event.target !== dialog) return;
    const bounds = dialog.getBoundingClientRect();
    if (event.clientX < bounds.left || event.clientX > bounds.right ||
        event.clientY < bounds.top || event.clientY > bounds.bottom) dialog.close();
  });
}

const search = document.querySelector('[data-reply-search]');
search?.elements.category.addEventListener('change', () => search.requestSubmit());
