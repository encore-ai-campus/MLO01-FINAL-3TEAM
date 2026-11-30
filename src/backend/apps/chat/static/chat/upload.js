const dropZone = document.querySelector('[data-policy-drop]');
if (dropZone) {
  const input = dropZone.querySelector('input[type="file"]');
  dropZone.addEventListener('dragover', event => {
    event.preventDefault();
    dropZone.classList.add('is-dragging');
  });
  dropZone.addEventListener('dragleave', () => dropZone.classList.remove('is-dragging'));
  dropZone.addEventListener('drop', event => {
    event.preventDefault();
    dropZone.classList.remove('is-dragging');
    const files = event.dataTransfer.files;
    if (files.length === 1) {
      input.files = files;
      input.setCustomValidity('');
    } else {
      input.setCustomValidity('DOCX 파일 한 개를 선택해 주세요.');
      input.reportValidity();
    }
  });
  input.addEventListener('change', () => input.setCustomValidity(''));
}
