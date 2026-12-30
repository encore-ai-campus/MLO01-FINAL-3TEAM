(() => {
  function setMaster(input, rows) {
    const count = rows.filter(row => row.checked).length;
    input.disabled = !rows.length;
    input.checked = count > 0 && count === rows.length;
    input.indeterminate = count > 0 && count < rows.length;
    return count;
  }

  function initialize(container) {
    const editor = container.querySelector('[data-policy-bulk]');
    const error = container.querySelector('.bulk-warning[role="alert"]');
    if (error) error.focus();
    if (!editor) {
      if (!error && container !== document) container.querySelector('.bulk-confirm h3')?.focus();
      return;
    }
    const master = editor.querySelector('[data-bulk-all]');
    const clear = editor.querySelector('[data-bulk-clear]');
    const count = editor.querySelector('[data-bulk-count]');
    const expand = editor.querySelector('[data-bulk-expand]');
    const folders = Array.from(editor.querySelectorAll('.bulk-group'), group => ({
      details: group.querySelector('[data-bulk-documents]'),
      toggle: group.querySelector('[data-bulk-folder]'),
      rows: Array.from(group.querySelectorAll('[name="selected"]')),
    }));
    const all = folders.flatMap(folder => folder.rows);
    const buttons = editor.querySelectorAll('.bulk-buttons button');
    const destination = editor.querySelector('[name="destination"]');
    const expanded = () => folders.every(folder => folder.details.open);
    const updateExpand = () => { expand.textContent = expanded() ? '모두 접기' : '모두 펼치기'; };
    const update = () => {
      for (const folder of folders) setMaster(folder.toggle, folder.rows);
      const size = setMaster(master, all);
      count.textContent = size > 100 ? size + '개 선택 · 100개 이하로 줄여 주세요' : size + '개 선택';
      count.classList.toggle('is-over-limit', size > 100);
      clear.hidden = !size;
      for (const button of buttons) button.disabled = !size || size > 100;
      destination.disabled = !size || size > 100;
    };
    for (const control of editor.querySelectorAll('[data-bulk-enhance]')) control.hidden = false;
    for (const {details, toggle, rows} of folders) {
      if (rows.some(row => row.checked)) details.open = true;
      details.addEventListener('toggle', updateExpand);
      toggle.addEventListener('change', () => {
        for (const row of rows) row.checked = toggle.checked;
      });
    }
    master.addEventListener('change', () => {
      for (const row of all) row.checked = master.checked;
    });
    editor.addEventListener('change', update);
    clear.addEventListener('click', () => {
      for (const row of all) row.checked = false;
      update();
      master.focus({preventScroll: true});
    });
    expand.addEventListener('click', () => {
      const open = !expanded();
      for (const {details} of folders) details.open = open;
      updateExpand();
    });
    updateExpand();
    update();
  }

  // Settings replaces the dialog body on each navigation, including validation failures.
  initialize(document);
  const body = document.querySelector('[data-settings-remote-body]');
  body?.addEventListener('settings:loaded', () => initialize(body));
})();
