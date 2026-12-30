// Runs once after the extension was uninstalled, without VS Code's own functions.
// VS Code stops this script after a few seconds and deletes its folder, so the work is done by a
// copy in the temporary folder that continues on its own.
import { spawn } from 'node:child_process';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { forget, programFile, readRecord, removeProgram, stillUsed } from './install';
import { ask, find } from './program';

async function cleanUp(leaving: string): Promise<void> {
  const record = readRecord();
  if (stillUsed(record, leaving)) { return; }
  if (!record.program && !record.setup) { return forget(); } // set up in a terminal: not ours to remove
  const exe = fs.existsSync(programFile()) ? programFile() : find('', []);
  await ask(exe, { action: 'uninstall' }, () => undefined); // stops here when hooks could not be removed
  if (record.program) { await removeProgram(); }
  forget();
}

function hand(): void {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'skillseal-uninstall-'));
  const copy = path.join(folder, 'uninstall.js');
  fs.copyFileSync(__filename, copy);
  spawn(process.execPath, [copy, path.dirname(__dirname)], {
    cwd: os.tmpdir(), detached: true, stdio: 'ignore', windowsHide: true, env: { ...process.env, ELECTRON_RUN_AS_NODE: '1' },
  }).unref();
}

const leaving = process.argv[2];
if (path.basename(path.dirname(__filename)).startsWith('skillseal-uninstall-') && leaving) {
  cleanUp(leaving).catch(error => {
    // Protection is still complete. Leave a note where people look for Skillseal's files.
    try { fs.writeFileSync(path.join(os.homedir(), '.skillseal', 'uninstall-problem.txt'), `Skillseal was not removed: ${error?.message ?? error}\n`); } catch { /* nowhere to write */ }
  }).finally(() => fs.rmSync(path.dirname(__filename), { recursive: true, force: true }));
} else {
  hand();
}
