import {strict as assert} from "node:assert";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInNewContext} from "node:vm";

const script = readFileSync(new URL("../apps/preferences/static/preferences/settings.js", import.meta.url), "utf8");

function refresh(key, current, replacement, rename) {
  const context = {
    CSS: {escape: value => value},
    document: {
      addEventListener() {},
      querySelector: () => ({hidden: true, querySelector() {}}),
      querySelectorAll: selector => selector === "[data-settings-refresh]" ? [current] : [],
    },
  };
  current.dataset = {settingsRefresh: key};
  current.replaceWith = node => { current.replacedBy = node; };
  runInNewContext(script, context);
  context.refreshSettings({querySelector: () => replacement}, rename);
  assert.equal(current.replacedBy, replacement);
}

test("category refresh keeps a valid selection and clears a deleted one", () => {
  for (const [selected, expected] of [["배송", ""], ["환불", "환불"], ["", ""]]) {
    const updated = {value: "예약", options: [{value: ""}, {value: "예약"}, {value: "환불"}]};
    refresh("policy-categories", {querySelector: () => ({value: selected})}, {querySelector: () => updated});
    assert.equal(updated.value, expected);
  }
});

test("renaming a category retains the selection and the expanded folder", () => {
  const rename = {previous: "배송", name: "배송 및 교환"};
  const updated = {value: "", options: [{value: ""}, {value: rename.name}]};
  refresh("policy-categories", {querySelector: () => ({value: rename.previous})}, {querySelector: () => updated}, rename);
  assert.equal(updated.value, rename.name);
  const folder = (textContent, open) => ({querySelector: () => ({textContent}), open});
  const library = item => ({querySelector: () => ({value: ""}), querySelectorAll: () => [item]});
  const after = folder(rename.name, false);
  refresh("policy-library", library(folder(rename.previous, true)), library(after), rename);
  assert.equal(after.open, true);
});

test("library refresh keeps unsent search text and the open state of surviving folders", () => {
  const folder = (textContent, open) => ({querySelector: () => ({textContent}), open});
  const library = (search, folders) => ({querySelector: () => search, querySelectorAll: () => folders});
  const search = {value: ""};
  const folders = [folder("미분류", true), folder("예약", false), folder("환불", true)];
  refresh("policy-library",
    library({value: "배송비"}, [folder("배송", false), folder("환불", false), folder("예약", true)]),
    library(search, folders));
  assert.equal(search.value, "배송비");
  assert.deepEqual(folders.map(item => item.open), [true, true, false]);
});
