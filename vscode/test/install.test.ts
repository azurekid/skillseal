import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import test, { beforeEach } from 'node:test';
import { bundled, forget, newer, place, programFile, programFolder, readRecord, removeProgram, stillUsed, unpack, writeRecord } from '../src/install';

const windows = process.platform === 'win32';
const posix = { skip: windows && 'uses a shell script as the program' };
let home: string, temp: string;

beforeEach(() => {
  temp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'skillseal-test-')));
  home = path.join(temp, 'home');
  fs.mkdirSync(home);
  Object.assign(process.env, { HOME: home, USERPROFILE: home, LOCALAPPDATA: path.join(home, 'AppData', 'Local') });
});

/** A stand-in for the unpacked program. */
function program(version: string): string {
  const folder = path.join(fs.mkdtempSync(path.join(temp, 'build-')), 'skillseal');
  fs.mkdirSync(path.join(folder, '_internal'), { recursive: true });
  fs.writeFileSync(path.join(folder, path.basename(programFile())), `#!/bin/sh\necho "skillseal ${version}"\n`, { mode: 0o755 });
  fs.writeFileSync(path.join(folder, '_internal', 'version'), version);
  return folder;
}
const installed = () => fs.readFileSync(path.join(programFolder(), '_internal', 'version'), 'utf8');
function extension(version: string, says = version, damage = false): string {
  const folder = path.join(temp, 'extension'), bundle = path.join(folder, 'bundle'), built = program(says);
  fs.rmSync(folder, { recursive: true, force: true });
  fs.mkdirSync(bundle, { recursive: true });
  execFileSync('tar', ['-czf', path.join(bundle, 'p.tar.gz'), '-C', path.dirname(built), 'skillseal']);
  const sha256 = createHash('sha256').update(fs.readFileSync(path.join(bundle, 'p.tar.gz'))).digest('hex');
  fs.writeFileSync(path.join(bundle, 'program.json'), JSON.stringify({ file: 'p.tar.gz', version, sha256 }));
  if (damage) { fs.appendFileSync(path.join(bundle, 'p.tar.gz'), 'x'); }
  return folder;
}

test('versions are compared as numbers', () => {
  assert.ok(newer('0.10.0', '0.9.9') && newer('1.0.0', '0.99.0') && !newer('0.6.0', '0.6.0') && !newer('0.5.9', '0.6.0'));
});

test('the included program is checked before it is used', posix, async () => {
  const storage = path.join(temp, 'storage');
  assert.equal(bundled(path.join(temp, 'none')), undefined);
  const unpacked = await unpack(bundled(extension('0.6.0'))!, storage);
  assert.ok(fs.existsSync(path.join(unpacked, 'skillseal')));
  fs.rmSync(storage, { recursive: true });
  await assert.rejects(unpack(bundled(extension('0.6.0', '0.6.0', true))!, storage), /damaged/);
  await assert.rejects(unpack(bundled(extension('0.6.0', '0.5.0'))!, storage), /0\.5\.0 instead of 0\.6\.0/);
  assert.deepEqual(fs.existsSync(storage) ? fs.readdirSync(storage) : [], [], 'nothing is left in the storage');
});

test('install, update and remove leave nothing behind', async () => {
  await place(program('1'));
  assert.equal(installed(), '1');
  await place(program('2'));
  assert.equal(installed(), '2');
  assert.deepEqual(fs.readdirSync(path.dirname(programFolder())), ['skillseal']);
  if (!windows) { assert.equal(fs.readlinkSync(path.join(home, '.local', 'bin', 'skillseal')), programFile()); }
  await removeProgram();
  assert.ok(!fs.existsSync(programFolder()));
  if (!windows) { assert.deepEqual(fs.readdirSync(path.join(home, '.local', 'bin')), []); }
  await removeProgram(); // again is harmless
});

test('a failed update keeps the old program', async () => {
  await place(program('1'));
  await assert.rejects(place(path.join(temp, 'does-not-exist')));
  assert.equal(installed(), '1');
  assert.deepEqual(fs.readdirSync(path.dirname(programFolder())), ['skillseal']);
});

test('something else in our place is not touched', async () => {
  fs.mkdirSync(programFolder(), { recursive: true });
  fs.writeFileSync(path.join(programFolder(), 'mine.txt'), 'x');
  await assert.rejects(place(program('1')), /is not Skillseal/);
  await removeProgram();
  assert.ok(fs.existsSync(path.join(programFolder(), 'mine.txt')));
});

test('another program named skillseal on the PATH is kept', posix, async () => {
  const other = path.join(home, '.local', 'bin', 'skillseal');
  fs.mkdirSync(path.dirname(other), { recursive: true });
  fs.writeFileSync(other, 'mine');
  await place(program('1'));
  await removeProgram();
  assert.equal(fs.readFileSync(other, 'utf8'), 'mine');
});

test('the program stays while another editor uses the extension', () => {
  const code = path.join(temp, 'code'), cursor = path.join(temp, 'cursor');
  for (const folder of [code, cursor]) { fs.mkdirSync(path.join(folder, 'azurekid.skillseal-0.6.0-x'), { recursive: true }); }
  const mine = path.join(code, 'azurekid.skillseal-0.6.0-x'), theirs = path.join(cursor, 'azurekid.skillseal-0.6.0-x');
  writeRecord({ program: true }, mine);
  assert.equal(stillUsed(readRecord(), mine), false);
  writeRecord({}, theirs);
  assert.deepEqual(readRecord(), { editors: [code, cursor], program: true, setup: false });
  assert.equal(stillUsed(readRecord(), mine), true);
  fs.writeFileSync(path.join(cursor, '.obsolete'), JSON.stringify({ 'azurekid.skillseal-0.6.0-x': true }));
  assert.equal(stillUsed(readRecord(), mine), false);
  fs.mkdirSync(path.join(code, 'azurekid.skillseal-0.7.0-x')); // an update in the same editor
  assert.equal(stillUsed(readRecord(), mine), true);
});

test('an unreadable record means: not ours', () => {
  fs.mkdirSync(path.join(home, '.skillseal'));
  fs.writeFileSync(path.join(home, '.skillseal', 'vscode.json'), '{"program": "yes", "editors": [1]');
  assert.deepEqual(readRecord(), { editors: [], program: false, setup: false });
  forget();
  assert.ok(!fs.existsSync(path.join(home, '.skillseal')));
});

test('uninstalling the extension leaves a terminal setup alone, and removes its own', posix, async () => {
  const script = path.resolve('dist', 'uninstall.js');
  const log = path.join(temp, 'asked');
  const uninstall = async () => {
    execFileSync(process.execPath, [script, '--type=extension-post-uninstall'], { env: { ...process.env, PATH: '/usr/bin:/bin' } });
    for (let i = 0; i < 50 && fs.existsSync(path.join(home, '.skillseal', 'vscode.json')); i++) { await new Promise(r => setTimeout(r, 100)); }
  };
  const answering = (ok: boolean) => {
    const folder = program('1');
    fs.writeFileSync(path.join(folder, 'skillseal'), `#!/bin/sh\ncat >> '${log}'\necho '{"protocol": 1, "ok": ${ok}, "message": "no"}'\n`, { mode: 0o755 });
    return folder;
  };
  await place(answering(true));
  writeRecord({}, path.join(temp, 'x', 'azurekid.skillseal-1'));
  await uninstall();
  assert.ok(fs.existsSync(programFile()) && !fs.existsSync(log));

  await place(answering(false)); // the hooks could not be removed: then the program must stay
  writeRecord({ program: true }, path.join(temp, 'x', 'azurekid.skillseal-1'));
  await uninstall();
  assert.ok(fs.existsSync(programFile()));
  assert.match(fs.readFileSync(path.join(home, '.skillseal', 'uninstall-problem.txt'), 'utf8'), /was not removed: no/);
  fs.rmSync(path.join(home, '.skillseal', 'uninstall-problem.txt'));

  await place(answering(true));
  await uninstall();
  assert.ok(!fs.existsSync(programFolder()) && !fs.existsSync(path.join(home, '.skillseal')));
  assert.match(fs.readFileSync(log, 'utf8'), /"action":"uninstall"/);
});
