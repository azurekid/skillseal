// Puts the program that comes with the extension in its fixed place, and takes it away again.
// The place is the same as for the terminal installers, and outside the extension's own folder:
// the agents' hooks call this program, so it has to survive updates of the extension.
import { execFile } from 'node:child_process';
import { createHash, randomBytes } from 'node:crypto';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { promisify } from 'node:util';
import { cleanEnv } from './program';

const run = promisify(execFile);
const windows = process.platform === 'win32';
const EXE = windows ? 'skillseal.exe' : 'skillseal';
const ID = 'azurekid.skillseal';

export interface Bundle { archive: string; version: string; sha256: string }
/** What this extension did on this computer, so that uninstalling undoes that and nothing else. */
export interface Record { editors: string[]; program: boolean; setup: boolean }

export function programFolder(): string {
  return windows ? path.join(process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData', 'Local'), 'Programs', 'skillseal')
    : path.join(os.homedir(), '.local', 'share', 'skillseal');
}
export function programFile(): string { return path.join(programFolder(), EXE); }
function link(): string { return path.join(os.homedir(), '.local', 'bin', 'skillseal'); }

/** The included program, or undefined in the package for systems without a ready-made program. */
export function bundled(extension: string): Bundle | undefined {
  try {
    const { file, version, sha256 } = JSON.parse(fs.readFileSync(path.join(extension, 'bundle', 'program.json'), 'utf8'));
    return { archive: path.join(extension, 'bundle', path.basename(file)), version, sha256 };
  } catch {
    return undefined;
  }
}

export function newer(a: string, b: string): boolean {
  const [x, y] = [a, b].map(v => v.split('.').map(n => parseInt(n, 10) || 0));
  for (let i = 0; i < 3; i++) { if ((x[i] ?? 0) !== (y[i] ?? 0)) { return (x[i] ?? 0) > (y[i] ?? 0); } }
  return false;
}

export async function versionOf(exe: string): Promise<string> {
  const { stdout } = await run(exe, ['--version'], { cwd: os.homedir(), env: cleanEnv(), timeout: 60_000, windowsHide: true });
  const found = /^skillseal (\d+\.\d+\.\d+)/.exec(stdout.trim());
  if (!found) { throw new Error('The program does not answer as expected.'); }
  return found[1];
}

/** Unpack and check the program in the extension's own storage. Returns the unpacked folder. */
export async function unpack(bundle: Bundle, storage: string): Promise<string> {
  const actual = createHash('sha256').update(await fs.promises.readFile(bundle.archive)).digest('hex');
  if (actual !== bundle.sha256) { throw new Error('The program in this extension is damaged. Reinstall the extension.'); }
  await fs.promises.mkdir(storage, { recursive: true });
  const folder = await fs.promises.mkdtemp(path.join(storage, 'program-'));
  try {
    // Part of Windows 10 and newer, macOS and Linux. By full path, so that PATH does not matter.
    const tar = windows ? path.join(process.env.SystemRoot || 'C:\\Windows', 'System32', 'tar.exe') : ['/usr/bin/tar', '/bin/tar'].find(f => fs.existsSync(f)) ?? 'tar';
    await run(tar, ['-xf', bundle.archive, '-C', folder], { windowsHide: true, timeout: 180_000 });
    const program = path.join(folder, 'skillseal');
    const version = await versionOf(path.join(program, EXE));
    if (version !== bundle.version) { throw new Error(`The extension contains version ${version} instead of ${bundle.version}.`); }
    return program;
  } catch (error) {
    await discard(path.join(folder, 'skillseal'));
    throw error;
  }
}

export async function discard(program: string): Promise<void> {
  await fs.promises.rm(path.dirname(program), { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }).catch(() => undefined);
}

function present(file: string): fs.Stats | undefined {
  try { return fs.lstatSync(file); } catch { return undefined; }
}

/** Move an unpacked program into place. The previous version returns if anything fails. */
export async function place(program: string): Promise<void> {
  const target = programFolder();
  const now = present(target);
  if (now && (!now.isDirectory() || !fs.existsSync(path.join(target, EXE)))) {
    throw new Error(`${target} already exists and is not Skillseal. Move it first.`);
  }
  await fs.promises.mkdir(path.dirname(target), { recursive: true });
  const id = randomBytes(4).toString('hex');
  const next = path.join(path.dirname(target), `.skillseal-new-${id}`), old = path.join(path.dirname(target), `.skillseal-old-${id}`);
  try {
    // Copy first: the storage may be on another disk, and the switch itself must be instant.
    await fs.promises.cp(program, next, { recursive: true, verbatimSymlinks: true });
    if (now) {
      try {
        await retry(() => fs.promises.rename(target, old));
      } catch {
        throw new Error('The program is in use. Close your AI agents and try again.');
      }
    }
    try {
      await retry(() => fs.promises.rename(next, target));
    } catch (error) {
      if (now) { await fs.promises.rename(old, target); }
      throw error;
    }
  } finally {
    for (const folder of [next, old]) { await fs.promises.rm(folder, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }).catch(() => undefined); }
  }
  if (!windows && !present(link())) {
    await fs.promises.mkdir(path.dirname(link()), { recursive: true });
    await fs.promises.symlink(programFile(), link());
  }
}

/** Virus scanners on Windows hold new files for a moment. */
async function retry(work: () => Promise<void>): Promise<void> {
  for (let attempt = 1; ; attempt++) {
    try { return await work(); } catch (error) {
      if (!windows || attempt === 6) { throw error; }
      await new Promise(done => setTimeout(done, 250 * attempt));
    }
  }
}

export async function removeProgram(): Promise<void> {
  const target = programFolder();
  if (!windows && present(link())?.isSymbolicLink() && fs.readlinkSync(link()) === programFile()) { await fs.promises.unlink(link()); }
  if (present(target)?.isDirectory() && fs.existsSync(programFile())) {
    await fs.promises.rm(target, { recursive: true, force: true, maxRetries: 10, retryDelay: 300 });
  }
}

// --- what this extension did ----------------------------------------------------------------

function recordFile(): string { return path.join(os.homedir(), '.skillseal', 'vscode.json'); }

export function readRecord(): Record {
  try {
    const raw = JSON.parse(fs.readFileSync(recordFile(), 'utf8'));
    return { editors: Array.isArray(raw.editors) ? raw.editors.filter((e: unknown) => typeof e === 'string') : [], program: raw.program === true, setup: raw.setup === true };
  } catch {
    return { editors: [], program: false, setup: false };
  }
}

export function writeRecord(change: Partial<Record>, extension: string): void {
  const before = readRecord();
  const after = { ...before, ...change, editors: [...new Set([...before.editors, path.dirname(extension)])] };
  if (JSON.stringify(before) === JSON.stringify(after)) { return; }
  fs.mkdirSync(path.dirname(recordFile()), { recursive: true });
  fs.writeFileSync(recordFile(), JSON.stringify(after, null, 2) + '\n');
}

export function forget(): void {
  fs.rmSync(recordFile(), { force: true });
  try { fs.rmdirSync(path.dirname(recordFile())); } catch { /* holds the user's removed skills */ }
}

/** Whether another copy of this extension (another editor, or a newer version) still needs the program. */
export function stillUsed(record: Record, leaving: string): boolean {
  return record.editors.some(folder => {
    let obsolete: { [name: string]: unknown } = {};
    try { obsolete = JSON.parse(fs.readFileSync(path.join(folder, '.obsolete'), 'utf8')) ?? {}; } catch { /* nothing is waiting for removal */ }
    try {
      return fs.readdirSync(folder).some(name => name.toLowerCase().startsWith(`${ID}-`) && !obsolete[name] && path.join(folder, name) !== leaving);
    } catch {
      return false;
    }
  });
}
