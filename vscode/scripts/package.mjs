// Builds the installable package.
//   node scripts/package.mjs                              for systems without a ready-made program
//   node scripts/package.mjs <target> <archive>  with the program included
// Targets are VS Code's: win32-x64, win32-arm64, darwin-arm64, darwin-x64, linux-x64, linux-arm64.
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const [target, archive] = process.argv.slice(2);
// The extension and the program are released together, with the same version.
const { version } = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
const bundle = path.join(root, 'bundle');
fs.rmSync(bundle, { recursive: true, force: true });
if (target) {
  if (!archive) { throw new Error('Usage: package.mjs <target> <archive>'); }
  fs.mkdirSync(bundle);
  const file = path.basename(archive);
  fs.copyFileSync(archive, path.join(bundle, file));
  const sha256 = createHash('sha256').update(fs.readFileSync(archive)).digest('hex');
  fs.writeFileSync(path.join(bundle, 'program.json'), JSON.stringify({ file, version, sha256 }, null, 2) + '\n');
}
const vsce = path.join(root, 'node_modules', '@vscode', 'vsce', 'vsce');
const { status } = spawnSync(process.execPath, [vsce, 'package', '--no-dependencies', '--out', `skillseal-vscode${target ? `-${target}` : ''}.vsix`,
  ...(target ? ['--target', target] : [])], { cwd: root, stdio: 'inherit' });
process.exit(status ?? 1);
