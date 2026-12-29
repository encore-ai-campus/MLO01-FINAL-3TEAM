import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {runInNewContext} from 'node:vm';
import {webcrypto} from 'node:crypto';
import {File} from 'node:buffer';

const script = readFileSync(new URL('../apps/chat/static/chat/upload.js', import.meta.url), 'utf8');

async function run({direct = true, failure, size = 30000} = {}) {
  let submit, metadata, stored, completed, halfway;
  const button = {disabled: false};
  const status = {removeAttribute() {}, setAttribute() {}};
  const bar = {hidden: true, removeAttribute() { delete this.value; }};
  const form = {
    action: '/manage/', querySelector: () => button, hasAttribute: () => direct,
    addEventListener(type, fn) { if (type === 'submit') submit = fn; },
  };
  const file = new File([new Uint8Array(size)], '문서.png');
  const input = {form, name: 'document', accept: '.png', files: [file], addEventListener() {}};
  form.elements = [button, input];
  const zone = {
    querySelector(key) {
      if (key.startsWith('input')) return input;
      return key === '[data-upload-progress]' ? bar : status;
    },
    addEventListener() {},
  };
  class Fields extends FormData {
    constructor(source) {
      super();
      if (source) {
        this.append('document', file);
        this.append('csrfmiddlewaretoken', 'test');
        this.append('document_kind', 'internal');
      }
    }
  }
  const document = {
    querySelector: () => zone, addEventListener() {}, body: {append() {}},
    createElement: () => ({
      fields: {}, append(el) { this.fields[el.name] = el.value; },
      submit() { completed = this.fields; }, remove() {},
    }),
  };
  const fetch = async (url, {body}) => {
    metadata = Object.fromEntries(body);
    return {ok: failure !== 'prepare',
      json: () => ({url: 'https://storage.invalid/', fields: {key: 'object'}, ticket: 'signed'})};
  };
  class Transfer {
    upload = {};
    open(method, url) { this.url = url; }
    send(body) {
      stored = body;
      this.upload.onprogress({lengthComputable: true, loaded: 6, total: 10});
      halfway = bar.value;
      if (failure === 'timeout') return this.ontimeout();
      this.status = failure === 'storage' ? 503 : 204;
      this.onload();
    }
  }
  runInNewContext(script, {
    document, window: {addEventListener() {}}, XMLHttpRequest: Transfer,
    FormData: Fields, fetch, crypto: webcrypto, AbortSignal,
  });
  const event = {preventDefault() { this.defaultPrevented = true; }};
  await submit(event);
  assert.equal(Boolean(event.defaultPrevented), direct);
  if (!direct) {
    assert.equal(metadata, undefined);
    assert.equal(stored, undefined);
    return;
  }
  assert.equal(metadata.document, undefined);
  assert.equal(metadata.size, String(size));
  assert.equal(metadata.sha256.length, 64);
  if (failure !== 'prepare') {
    assert.equal(halfway, 60);
    assert.deepEqual([...stored.keys()], ['key', 'file']);
    assert.equal(stored.get('file').size, size);
  } else {
    assert.equal(stored, undefined);
  }
  if (failure) {
    assert.equal(completed, undefined);
    assert.equal(button.disabled, false);
    assert.equal(input.disabled, false);
    assert.equal(bar.hidden, true);
  } else {
    assert.deepEqual(completed, {csrfmiddlewaretoken: 'test', document_kind: 'internal',
      upload_step: 'complete', upload_ticket: 'signed'});
  }
}

test('버킷 미설정 시 기존 폼 사용', () => run({direct: false}));
test('20 MiB 원본은 저장소에만 전송하고 웹에는 메타데이터만 전송', () => run({size: 20 * 1024 * 1024}));
for (const failure of ['prepare', 'storage', 'timeout']) {
  test(failure + ' 실패 시 완료 요청 없이 재시도 허용', () => run({failure}));
}
