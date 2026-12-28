'use strict';
// Run as the owner of the VirtualBox profile. Never import, reset or stop a VM.
const {execFileSync} = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

function ensureVM(name, run) {
  const state = /^VMState="([^"]+)"\r?$/m.exec(run(['showvminfo', name, '--machinereadable']))?.[1];
  if (state === 'running') return true;
  if (['poweroff', 'saved', 'aborted'].includes(state)) {
    run(['startvm', name, '--type', 'headless']);
  }
  return false;
}

async function main() {
  const id = process.argv[2];
  if (!/^0[123]$/.test(id)) throw new Error('Expected assigned host suffix');
  const cmd = path.join(process.env.ProgramFiles, 'Oracle', 'VirtualBox', 'VBoxManage.exe');
  const run = args => execFileSync(cmd, args, {
    windowsHide: true, encoding: 'utf8', timeout: 90000, stdio: ['ignore', 'pipe', 'pipe']
  });
  const targets = ['vip-k3s-' + id, 'vip-db-' + id];
  for (let attempt = 0; attempt < 20; attempt++) {
    const ready = targets.map(name => {
      try { return ensureVM(name, run); } catch { return false; }
    });
    fs.writeFileSync(path.join(__dirname, 'vm-start.json'), JSON.stringify({
      at: new Date().toISOString(), targets, ready, attempt
    }));
    if (ready.every(Boolean)) return;
    await wait(15000);
  }
  process.exitCode = 1;
}
module.exports = {ensureVM};
if (require.main === module) main().catch(() => { process.exitCode = 1; });
