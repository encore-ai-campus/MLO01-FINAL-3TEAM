import {strict as assert} from "node:assert";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInNewContext} from "node:vm";

const script = readFileSync(new URL("../apps/chat/static/chat/categories.js", import.meta.url), "utf8");

function controls(sizes, modal = false) {
  // Only model the selectors, event handling and state used by the editor.
  function element(children = {}) {
    return Object.assign(new EventTarget(), {
      focus() {},
      classList: {toggle() {}},
      querySelector: key => children[key],
      querySelectorAll: key => children[key] || [],
    });
  }

  const groups = sizes.map(size => {
    const rows = Array.from({length: size}, () => ({checked: false}));
    const details = element(), toggle = element();
    const group = element({
      "[data-bulk-documents]": details,
      "[data-bulk-folder]": toggle,
      '[name="selected"]': rows,
    });
    return {group, details, toggle, rows};
  });
  const master = element(), clear = element(), count = element(), expand = element();
  const buttons = [{}, {}, {}], destination = {};
  const editor = element({
    ".bulk-group": groups.map(item => item.group),
    "[data-bulk-all]": master,
    "[data-bulk-clear]": clear,
    "[data-bulk-count]": count,
    "[data-bulk-expand]": expand,
    ".bulk-buttons button": buttons,
    '[name="destination"]': destination,
  });
  const body = element({"[data-policy-bulk]": editor});
  const document = modal ? element({"[data-settings-remote-body]": body}) : body;
  runInNewContext(script, {document});
  if (modal) body.dispatchEvent(new Event("settings:loaded"));
  function choose(row, checked = true) {
    row.checked = checked;
    row.dispatchEvent?.(new Event("change"));
    editor.dispatchEvent(new Event("change"));
  }
  return {groups, count, master, clear, expand, actions: [...buttons, destination], choose};
}

test("a newly loaded modal preserves selections across collapsed folders until cleared", () => {
  const {groups, master, clear, expand, count, choose, actions} = controls([2, 1, 0], true);
  assert.ok(actions.every(control => control.disabled));
  assert.equal(groups[2].toggle.disabled, true);
  expand.dispatchEvent(new Event("click"));
  assert.ok(groups.every(group => group.details.open));
  choose(groups[0].rows[1]);
  choose(groups[1].toggle);
  expand.dispatchEvent(new Event("click"));
  assert.ok(groups.every(group => !group.details.open));
  assert.equal(master.indeterminate, true);
  assert.equal(groups[0].toggle.indeterminate, true);
  assert.equal(groups[1].rows[0].checked, true);
  assert.equal(count.textContent, "2개 선택");
  assert.ok(actions.every(control => !control.disabled));
  clear.dispatchEvent(new Event("click"));
  assert.equal(master.indeterminate, false);
  assert.equal(count.textContent, "0개 선택");
  assert.ok(actions.every(control => control.disabled));
});

test("selecting more than 100 documents disables every bulk action until corrected", () => {
  const {groups, master, count, actions, choose} = controls([100, 1]);
  choose(master);
  assert.ok(actions.every(control => control.disabled));
  assert.match(count.textContent, /100개 이하/);
  choose(groups[1].toggle, false);
  assert.equal(count.textContent, "100개 선택");
  assert.ok(actions.every(control => !control.disabled));
});
