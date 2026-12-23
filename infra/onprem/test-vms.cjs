'use strict';
const assert = require('node:assert/strict');
const {ensureVM} = require('./vm-start.cjs');
for (const state of ['running', 'poweroff', 'saved', 'aborted', 'starting', 'paused', 'stopping', 'unknown']) {
  const commands = [];
  const ready = ensureVM('vm', args => {
    commands.push(args);
    return 'VMState="' + state + '"\r\n';
  });
  assert.equal(ready, state === 'running');
  const expected = [['showvminfo', 'vm', '--machinereadable']];
  if (['poweroff', 'saved', 'aborted'].includes(state)) expected.push(['startvm', 'vm', '--type', 'headless']);
  assert.deepEqual(commands, expected);
}
console.log('8 VM state checks passed');
