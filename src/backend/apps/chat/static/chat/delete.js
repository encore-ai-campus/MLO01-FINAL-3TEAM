const deleteDialog = document.getElementById('policy-delete-confirm');
if (deleteDialog && typeof deleteDialog.showModal === 'function') {
  deleteDialog.close();
  deleteDialog.showModal();
  deleteDialog.addEventListener('cancel', event => {
    event.preventDefault();
    window.location.assign(deleteDialog.querySelector('[data-cancel]').href);
  });
}
