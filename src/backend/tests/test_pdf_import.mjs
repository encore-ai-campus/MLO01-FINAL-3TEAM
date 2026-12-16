import {strict as assert} from "node:assert";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInNewContext} from "node:vm";

const script = readFileSync(new URL("../apps/chat/static/chat/pdf_import.js", import.meta.url), "utf8");

function page(responses) {
  const callbacks = [];
  const bar = {removeAttribute() { delete this.value; }};
  const nodes = {progress: bar, "[data-count]": {}, "[data-phase]": {}, "[data-offline]": {}};
  const location = {href: "/imports/job/", reload() { this.reloaded = true; }};
  runInNewContext(script, {
    document: {querySelector: () => ({querySelector: selector => nodes[selector]})},
    location, AbortSignal,
    setTimeout: callback => callbacks.push(callback),
    fetch: async (url, options) => {
      assert.equal(url, location.href);
      assert.equal(options.headers.Accept, "application/json");
      return responses.shift();
    },
  });
  return {nodes, location, callbacks, tick: () => callbacks.shift()()};
}

test("PDF status keeps real page counts through an outage and opens the preview on completion", async () => {
  const {nodes, location, callbacks, tick} = page([
    {ok: true, json: async () => ({state: "queued", total_pages: 0})},
    {ok: true, json: async () => ({state: "processing", processed_pages: 3, total_pages: 8, percent: 37})},
    {ok: false, status: 503},
    {ok: true, json: async () => ({state: "completed", processed_pages: 8, total_pages: 8, percent: 100})},
  ]);
  await tick();
  assert.equal(nodes.progress.value, undefined);
  await tick();
  assert.equal(nodes["[data-count]"].textContent, "3 / 8쪽 · 37%");
  await tick();
  assert.equal(nodes["[data-offline]"].hidden, false);
  assert.equal(nodes.progress.value, 37);
  await tick();
  assert.equal(nodes.progress.value, 100);
  assert.ok(location.reloaded);
  assert.equal(callbacks.length, 0);
});

test("failure or loss of access stops polling and reloads the protected page", async () => {
  for (const response of [{ok: true, json: async () => ({state: "failed"})}, {redirected: true}, {status: 403}]) {
    const {location, callbacks, tick} = page([response]);
    await tick();
    assert.ok(location.reloaded);
    assert.equal(callbacks.length, 0);
  }
});
