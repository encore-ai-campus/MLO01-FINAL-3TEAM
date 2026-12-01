const dropZone = document.querySelector('[data-policy-drop]');
if (dropZone) {
  const input = dropZone.querySelector('input[type="file"]');
  const status = dropZone.querySelector('[role="status"]');
  const allowed = input.accept.split(',');
  const select = (files, dropped) => {
    const file = files[0];
    let error = '';
    if (Array.from(files).some(item => !allowed.some(ext => item.name.toLowerCase().endsWith(ext)))) {
      error = input.dataset.unsupported;
    } else if (files.length !== 1) {
      error = '규정 파일 한 개를 선택해 주세요.';
    } else if (!file.size || file.size > Number(input.dataset.maxSize)) {
      error = '내용이 있는 8 MiB 이하의 파일을 선택해 주세요.';
    }
    if (error) {
      input.value = '';
    } else if (dropped) {
      input.files = files;
    }
    input.setCustomValidity(error);
    status.toggleAttribute('data-error', Boolean(error));
    status.textContent = error || ('선택한 파일 · ' + file.name);
    if (error) input.reportValidity();
  };
  dropZone.addEventListener('dragover', event => {
    event.preventDefault();
    event.dataTransfer.dropEffect = 'copy';
    dropZone.classList.add('is-dragging');
  });
  dropZone.addEventListener('dragleave', event => {
    if (!dropZone.contains(event.relatedTarget)) dropZone.classList.remove('is-dragging');
  });
  dropZone.addEventListener('drop', event => {
    event.preventDefault();
    dropZone.classList.remove('is-dragging');
    select(event.dataTransfer.files, true);
  });
  input.addEventListener('change', () => select(input.files, false));
}
