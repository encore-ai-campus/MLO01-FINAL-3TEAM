function createTicketCategoryPicker() {
  const picker = document.getElementById('ticket-category-picker');
  const fallback = document.getElementById('ticket-category-fallback');
  if (!picker || !fallback) return null;

  const columns = picker.querySelector('.ticket-category-columns');
  const chips = picker.querySelector('.ticket-category-chips');
  const leaves = [];
  let branchId = 0;
  let openPath = [];

  function readBranch(item, ancestors = []) {
    const group = item.firstElementChild;
    const label = group.querySelector(':scope > summary').textContent.trim();
    const path = [...ancestors, label];
    const directChoices = [...group.querySelectorAll(':scope > label')].map(element => {
      const input = element.querySelector('input');
      const label = element.textContent.trim();
      const choice = {id: input.value, label, input, path: [...path, label].join(' > ')};
      leaves.push(choice);
      return choice;
    });
    const id = 'branch-' + branchId++;
    const list = group.querySelector(':scope > ul');
    const children = list ? [...list.children].map(child => readBranch(child, path)) : [];
    return {id, label, children, directChoices, choices: directChoices.concat(children.flatMap(child => child.choices))};
  }

  const roots = [...fallback.firstElementChild.children].map(item => readBranch(item));

  function newButton(label, key, style, fn) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = style;
    button.textContent = label;
    button.dataset.categoryFocus = key;
    button.addEventListener('click', fn);
    return button;
  }

  function changeChoices(choices, focusKey) {
    const check = !choices.every(choice => choice.input.checked);
    for (const choice of choices) choice.input.checked = check;
    render(focusKey);
  }

  function choiceButton(label, key, choices) {
    const button = newButton(label, key, 'ticket-category-row', () => changeChoices(choices, key));
    const count = choices.filter(choice => choice.input.checked).length;
    button.setAttribute('aria-pressed', count === choices.length ? 'true' : count ? 'mixed' : 'false');
    if (count) {
      const mark = document.createElement('span');
      mark.textContent = count === choices.length ? '✓' : '−';
      mark.setAttribute('aria-hidden', 'true');
      button.append(mark);
    }
    return button;
  }

  function makeColumn(branches, parent, depth) {
    const column = document.createElement('div');
    column.className = 'ticket-category-column';
    column.setAttribute('role', 'group');
    column.setAttribute('aria-label', parent ? `${parent.label} 하위 분류` : '상위 분류');
    if (parent && parent.choices.length > 1) {
      column.append(choiceButton('전체', parent.id + '-all', parent.choices));
    }
    for (const branch of branches) {
      const button = newButton(branch.label, branch.id, 'ticket-category-row', () => {
        openPath.splice(depth, openPath.length, branch);
        render(branch.id, depth);
      });
      button.setAttribute('aria-expanded', String(openPath[depth] === branch));
      button.classList.toggle('is-current', openPath[depth] === branch);
      const arrow = document.createElement('span');
      arrow.textContent = '›';
      arrow.setAttribute('aria-hidden', 'true');
      button.append(arrow);
      column.append(button);
    }
    for (const choice of parent?.directChoices ?? []) {
      column.append(choiceButton(choice.label, choice.id, [choice]));
    }
    return column;
  }

  function render(focusKey, changedDepth = Infinity) {
    const scroll = [...columns.children].map(column => column.scrollTop);
    const selected = leaves.filter(choice => choice.input.checked);
    const nextColumns = [makeColumn(roots, null, 0)];
    openPath.forEach((branch, depth) => nextColumns.push(makeColumn(branch.children, branch, depth + 1)));
    columns.replaceChildren(...nextColumns);
    nextColumns.forEach((column, depth) => {
      if (depth <= changedDepth) column.scrollTop = scroll[depth] ?? 0;
    });
    if (changedDepth !== Infinity) {
      const childColumn = nextColumns[changedDepth + 1];
      columns.scrollLeft = Math.max(columns.scrollLeft, childColumn.offsetLeft + childColumn.offsetWidth - columns.clientWidth);
    }

    chips.replaceChildren(...selected.map((choice, index) => {
      const button = newButton(choice.label + ' ×', 'remove-' + choice.id, 'ticket-category-chip', () => {
        const sibling = selected[index + 1] ?? selected[index - 1];
        choice.input.checked = false;
        render(sibling ? 'remove-' + sibling.id : openPath.at(-1)?.id ?? roots[0]?.id);
      });
      button.title = choice.path;
      button.setAttribute('aria-label', choice.path + ' 선택 해제');
      return button;
    }));
    chips.hidden = !selected.length;
    if (focusKey) {
      [...picker.querySelectorAll('button')].find(button => button.dataset.categoryFocus === focusKey)
        ?.focus({preventScroll: true});
    }
  }

  function restore() {
    openPath = [];
    let branches = roots;
    while (branches.length) {
      const branch = branches.find(item => item.choices.some(choice => choice.input.checked)) ?? branches[0];
      openPath.push(branch);
      if (branch.directChoices.some(choice => choice.input.checked)
          && !branch.children.some(child => child.choices.some(choice => choice.input.checked))) break;
      branches = branch.children;
    }
    columns.scrollLeft = 0;
    render();
  }

  restore();
  fallback.hidden = true;
  picker.hidden = false;
  return {restore};
}
