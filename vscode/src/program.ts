// Finds and calls the skillseal program. Everything that matters for security happens there.
import { spawn } from 'node:child_process';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';

export const PROTOCOL = 1;

export class Missing extends Error { }
export class Outdated extends Error { }
/** The program refused, with a message for the user. */
export class Refused extends Error { }

/** Places to look, in order. Only absolute folders: a project must not be able to supply the program. */
export function candidates(setting: string, env: NodeJS.ProcessEnv, home: string, platform: NodeJS.Platform): string[] {
  const p = platform === 'win32' ? path.win32 : path.posix;
  if (setting.trim()) { return p.isAbsolute(setting.trim()) ? [setting.trim()] : []; }
  const name = platform === 'win32' ? 'skillseal.exe' : 'skillseal';
  const standard = platform === 'win32'
    ? [p.join(env.LOCALAPPDATA || p.join(home, 'AppData', 'Local'), 'Programs', 'skillseal'), p.join(home, '.local', 'bin')]
    : [p.join(home, '.local', 'share', 'skillseal'), p.join(home, '.local', 'bin'), '/opt/homebrew/bin', '/usr/local/bin'];
  const listed = (env.PATH ?? env.Path ?? '').split(p.delimiter).filter(d => p.isAbsolute(d));
  return [...new Set([...standard, ...listed])].map(d => p.join(d, name));
}

export function contains(folder: string, file: string): boolean {
  const relative = path.relative(folder, file);
  return relative !== '..' && !relative.startsWith('..' + path.sep) && !path.isAbsolute(relative);
}

/** The same file? VS Code writes `c:\\` where other programs write `C:\\`; relative() knows that Windows ignores case. */
export function same(a: string, b: string, p: path.PlatformPath = path): boolean { return p.relative(a, b) === ''; }

/** `avoid`: the open folders. A program inside one of them is never started. */
export function find(setting: string, avoid: string[]): string {
  const real = (f: string) => { try { return fs.realpathSync(f); } catch { return f; } };
  const inside = (f: string) => avoid.map(real).some(d => d !== real(os.homedir()) && contains(d, real(f)));
  for (const file of candidates(setting, process.env, os.homedir(), process.platform)) {
    try {
      fs.accessSync(file, fs.constants.X_OK);
      if (fs.statSync(file).isFile() && !inside(file)) { return file; }
    } catch { /* try the next one */ }
  }
  throw new Missing('The skillseal program was not found.');
}

/** The environment without variables that could replace the program's own code. */
export function cleanEnv(): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...process.env };
  delete env.PYTHONPATH;
  delete env.PYTHONHOME;
  return env;
}

export function ask<T>(exe: string, request: object, log: (line: string) => void, timeout = 180_000): Promise<T> {
  const env = cleanEnv();
  const key = Object.keys(env).find(k => k.toUpperCase() === 'PATH') ?? 'PATH';
  env[key] = path.dirname(exe) + path.delimiter + (env[key] ?? '');
  return new Promise((resolve, reject) => {
    const child = spawn(exe, ['editor'], { cwd: os.homedir(), env, windowsHide: true, timeout });
    const out: Buffer[] = [], err: Buffer[] = [];
    child.stdout.on('data', d => out.push(d));
    child.stderr.on('data', d => err.push(d));
    child.stdin.on('error', () => { /* an old version exits without reading */ });
    child.on('error', e => reject(new Error(`skillseal did not start: ${e.message}`)));
    child.on('close', (code, signal) => {
      const errors = Buffer.concat(err).toString('utf8').trim();
      if (errors) { log(errors); }
      let reply: any;
      try { reply = JSON.parse(Buffer.concat(out).toString('utf8')); } catch { /* handled below */ }
      if (!reply) {
        // Versions before 0.6.0 do not know the command and answer with their usage text.
        reject(errors.includes('invalid choice') ? new Outdated(errors) : new Error(signal ? 'skillseal took too long to answer.' : `skillseal ended unexpectedly (${code}).`));
      } else if (reply.protocol !== PROTOCOL) {
        reject(new Outdated(`skillseal ${reply.version} speaks protocol ${reply.protocol}; this extension needs ${PROTOCOL}.`));
      } else if (!reply.ok) {
        reject(new Refused(reply.message));
      } else {
        resolve(reply as T);
      }
    });
    child.stdin.end(JSON.stringify(request));
  });
}
