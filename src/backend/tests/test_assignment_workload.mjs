import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {runInNewContext} from 'node:vm';

function script(name) {
  const url = new URL('../apps/assignment/templates/assignment/' + name + '.html', import.meta.url);
  return readFileSync(url, 'utf8').split('<script>')[1].split('</script>')[0];
}

test('workload refreshes on return and manual request without scheduling polling', async () => {
  const listeners = {};
  const addEventListener = (name, cb) => { listeners[name] = cb; };
  const button = {}, dialog = {}, form = {};
  const note = {parentElement: {classList: {remove() {}}}};
  const selected = {value: 'ticket', checked: true};
  const out = {
    addEventListener() {}, contains: () => false, dispatchEvent() {},
    querySelectorAll: () => [selected],
    set innerHTML(value) { selected.checked = false; },
  };
  const document = {
    hidden: false, addEventListener,
    querySelector: key => ({'#work-data': out, '#sync-text': note, '#reload-work': button}[key] || null),
    getElementById: id => ({move: dialog, 'move-form': form}[id] || {}),
  };
  let calls = 0;
  runInNewContext(script('workload'), {
    document, window: {addEventListener}, location: {href: 'https://example.test/settings/workload/'},
    Event, URL, AbortSignal,
    fetch: async () => {
      calls++;
      return {ok: true, text: async () => '<div data-work-summary></div>'};
    },
    setTimeout: () => assert.fail('scheduled refresh'), setInterval: () => assert.fail('scheduled poll'),
  });
  listeners.pageshow({persisted: false});
  document.hidden = true;
  listeners.visibilitychange();
  assert.equal(calls, 0);
  document.hidden = false;
  listeners.visibilitychange();
  await new Promise(setImmediate);
  assert.equal(calls, 1);
  assert.equal(selected.checked, true);
  listeners.pageshow({persisted: true});
  await new Promise(setImmediate);
  await button.onclick();
  assert.equal(calls, 3);
  assert.equal(note.textContent, '화면 진입 시 갱신');
});

for (const count of [1, 63, 100]) {
  test('release keeps all ' + count + ' tickets in one request under 8 KiB', async () => {
    const ids = Array.from({length: count}, () => randomUUID());
    const owner = randomUUID(), csrf = 'a'.repeat(64);
    let click, body, reloads = 0;
    const controls = {small: {}, '[type=submit]': {}, '[type=button]': {}};
    const form = {querySelector: key => controls[key]};
    const elements = {'release-form': form, 'release-box': {showModal() {}}, feedback: {id: 'feedback'}};
    runInNewContext(script('release'), {
      URLSearchParams, location: {reload: () => reloads++},
      document: {
        getElementById: id => elements[id] || {},
        querySelectorAll: () => ids.map(value => ({value})),
        addEventListener: (_, fn) => { click = fn; },
      },
      FormData: class { constructor() { return [['csrfmiddlewaretoken', csrf]]; } },
      fetch: async (_, request) => {
        body = request.body;
        return Response.json({count, assigned: 0, returned: 0});
      },
    });
    click({target: {closest: () => ({dataset: {owner}})}});
    await form.onsubmit({preventDefault() {}});
    assert.equal(reloads, 1);
    assert.ok(body instanceof URLSearchParams);
    assert.deepEqual(body.getAll('ticket'), ids);
    assert.equal(body.get('expected'), owner);
    assert.equal(body.get('csrfmiddlewaretoken'), csrf);
    assert.ok(Buffer.byteLength(body.toString()) < 8192);
  });
}
