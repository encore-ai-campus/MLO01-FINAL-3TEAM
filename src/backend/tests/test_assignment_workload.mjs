import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {runInNewContext} from 'node:vm';

function script(name) {
  const url = new URL('../apps/assignment/templates/assignment/' + name + '.html', import.meta.url);
  return readFileSync(url, 'utf8').split('<script>')[1].split('</script>')[0];
}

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
