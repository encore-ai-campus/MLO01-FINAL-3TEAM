document.addEventListener('change', event => {
  const form = event.target.closest('[data-reply-search]');
  if (form && event.target === form.elements.category) form.requestSubmit();
});
