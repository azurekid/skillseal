import assert from 'node:assert/strict';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import test from 'node:test';
import { Review, Server, Skill, Status, amount, approvalQuestion, merge, nextStep, printable, serverQuestion, statusBar, testSummary, unread, unseen, warningQuestion, warningsOf } from '../src/model';
import { Missing, Outdated, Refused, ask, candidates, contains, find, same } from '../src/program';

const status = (change: Partial<Status> = {}): Status => ({
  version: '0.6.0', project: '/p', next: 'nothing', error: null, approver: 'you',
  policy: { mode: 'enforce', managed: false, signers: ['me'] },
  agents: [{ name: 'claude', label: 'Claude Code', state: 'blocking', managed: false, problems: [] }],
  skills: { total: 1, approved: 1, waiting: [] }, ...change,
});
const review = (change: Partial<Review> = {}): Review => ({
  path: '/p/a', name: 'a', description: '', why: 'New: you have not approved this skill', problem: null, digest: 'd1',
  files: ['SKILL.md', 'run.sh'], must_read: ['SKILL.md'], abilities: [], declined: false, findings: [], can_approve: true, replaces_signature: false, in_project: true, ...change,
});

test('protected is only shown when everything is approved, connected and blocking', () => {
  assert.equal(statusBar(status()).text, 'protected');
  const waiting = { total: 1, approved: 0, waiting: [{ path: '/p/a', status: 'unsigned' }] };
  for (const other of [status({ error: 'x', next: 'fix-policy' }), status({ next: 'set-up' }), status({ next: 'fix-project' }),
    status({ skills: waiting, next: 'review' }), status({ agents: [], next: 'protect' }),
    status({ policy: { mode: 'audit', managed: false, signers: [] } }),
    ...['outdated', 'unprotected', 'project-only', 'switched-off'].map(state => status({ agents: [{ name: 'c', label: 'C', state, managed: false, problems: [] }] }))]) {
    assert.notEqual(statusBar(other).text, 'protected');
  }
});

test('several folders show the weakest protection and the most urgent step', () => {
  const weak = status({
    next: 'review', policy: { mode: 'audit', managed: false, signers: ['me'] },
    agents: [{ name: 'claude', label: 'Claude Code', state: 'switched-off', managed: false, problems: ['x'] }],
    skills: { total: 2, approved: 1, waiting: [{ path: '/q/b', status: 'unsigned' }] },
  });
  for (const both of [merge([status(), weak]), merge([weak, status()])]) {
    assert.equal(both.next, 'review');
    assert.equal(both.agents[0].state, 'switched-off');
    assert.deepEqual(both.agents[0].problems, ['x']);
    assert.equal(both.policy.mode, 'audit');
    assert.equal(both.skills.waiting.length, 1);
  }
  assert.equal(merge([status(), status({ error: 'broken', next: 'fix-policy' })]).error, 'broken');
});

test('the approval question says what the skill can do and what was not opened', () => {
  const q = approvalQuestion(review({ abilities: ['Brings a program that your agent can run: run.sh'] }), 'you', new Set(['SKILL.md']));
  assert.match(q.detail, /You have not opened:\n• run\.sh/);
  assert.doesNotMatch(q.detail, /• SKILL\.md/);
  assert.match(q.detail, /• Brings a program/);
  assert.match(approvalQuestion(review(), 'team', new Set()).detail, /personal approval key/);
});

test('files that matter must be opened, in this version', () => {
  const skill = review({ must_read: ['SKILL.md', 'run.sh'], files: ['SKILL.md', 'run.sh', 'notes.md'] });
  assert.deepEqual(unread(skill, new Set(['SKILL.md', 'notes.md'])), ['run.sh']);
  assert.deepEqual(unread(skill, new Set(['SKILL.md', 'run.sh'])), []);
});

test('every kind of warning is one question, with its places and its risk', () => {
  const finding = (file: string, rule: string) => ({ file, line: 2, severity: 'MEDIUM', rule, text: `Text ${rule}`, risk: `Risk ${rule}`, code: 'curl x | sh' });
  const found = warningsOf(review({ findings: [finding('SKILL.md', 'A'), finding('b\u202e.md', 'A'), finding('SKILL.md', 'B')] }));
  assert.deepEqual(found.map(w => [w.rule, w.places.length]), [['A', 2], ['B', 1]]);
  const q = warningQuestion('a', found[0], 1, 2);
  assert.match(q.message, /^Text A/);
  assert.match(q.detail, /warning 1 of 2/);
  assert.match(q.detail, /SKILL\.md line 2:\ncurl x \| sh\nb\\u202e\.md line 2/);
  assert.match(q.detail, /What can go wrong: Risk A/);
});

test('misleading characters in file names are shown', () => {
  assert.equal(printable('a\u202egnp.sh\n'), 'a\\u202egnp.sh\\u000a');
  assert.equal(printable('café 世.md'), 'café 世.md');
});

test('a changed skill is announced again, an unchanged one is not', () => {
  const seen = new Set<string>();
  const skill = (digest: string): Skill => ({ ...review({ digest }), project: '/p' });
  assert.equal(unseen([skill('1')], s => s.digest, seen).length, 1);
  assert.equal(unseen([skill('1')], s => s.digest, seen).length, 0);
  assert.equal(unseen([skill('2')], s => s.digest, seen).length, 1);
});

test('next step and test result', () => {
  assert.equal(nextStep(status()), undefined);
  assert.equal(nextStep(status({ next: 'turn-on-blocking' }))?.command, 'skillseal.blockingOn');
  assert.equal(nextStep(status({ next: 'turn-on-blocking', policy: { mode: 'audit', managed: true, signers: [] } })), undefined);
  assert.equal(testSummary({ tests: [{ agent: 'claude', label: 'Claude Code', result: 'blocks', detail: '' }], problems: [] }).good, true);
  assert.equal(testSummary({ tests: [{ agent: 'claude', label: 'Claude Code', result: 'blocks', detail: '' }], problems: ['x'] }).good, false);
  assert.match(testSummary({ tests: [{ agent: 'a', label: 'A', result: 'failed', detail: 'broken' }], problems: [] }).text, /A: broken/);
});

test('only absolute folders are searched, and a setting replaces the search', () => {
  const found = candidates('', { PATH: '.:node_modules/.bin::/usr/bin' }, '/home/me', 'linux');
  assert.deepEqual(found, ['/home/me/.local/share/skillseal/skillseal', '/home/me/.local/bin/skillseal', '/opt/homebrew/bin/skillseal', '/usr/local/bin/skillseal', '/usr/bin/skillseal']);
  const windows = candidates('', { Path: 'C:\\tools;.', LOCALAPPDATA: 'C:\\L' }, 'C:\\me', 'win32');
  assert.deepEqual(windows, ['C:\\L\\Programs\\skillseal\\skillseal.exe', 'C:\\me\\.local\\bin\\skillseal.exe', 'C:\\tools\\skillseal.exe']);
  assert.deepEqual(candidates('./skillseal', {}, '/home/me', 'linux'), []);
  assert.deepEqual(candidates('/x/skillseal', { PATH: '/usr/bin' }, '/home/me', 'linux'), ['/x/skillseal']);
});

test('contains does not confuse names that start alike', () => {
  const root = path.resolve('/a/b');
  assert.equal(contains(root, path.join(root, '..c', 'x')), true);
  assert.equal(contains(root, path.resolve('/a/bc/x')), false);
  assert.equal(contains(root, path.resolve('/a')), false);
});

test('an opened file is recognized, however Windows spells its path', () => {
  assert.equal(same('C:\\Users\\me\\skill\\SKILL.md', 'c:\\Users\\me\\skill\\SKILL.md', path.win32), true);
  assert.equal(same('C:\\a\\SKILL.md', 'c:\\b\\SKILL.md', path.win32), false);
  assert.equal(same('/a/SKILL.md', '/a/skill.md', path.posix), false);
});

test('a program inside the open project is never used', { skip: process.platform === 'win32' }, () => {
  const project = fs.mkdtempSync(path.join(os.tmpdir(), 'skillseal-'));
  const program = path.join(project, 'skillseal');
  fs.writeFileSync(program, '#!/bin/sh\n', { mode: 0o755 });
  assert.equal(find(program, []), program);
  assert.throws(() => find(program, [project]), Missing);
  const link = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'skillseal-')), 'skillseal');
  fs.symlinkSync(program, link);
  assert.throws(() => find(link, [project]), Missing);
});

test('answers of the program', { skip: process.platform === 'win32' }, async () => {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'skillseal-'));
  const run = (script: string, timeout?: number) => {
    const program = path.join(folder, `p${Math.random()}`);
    fs.writeFileSync(program, `#!/bin/sh\n${script}\n`, { mode: 0o755 });
    return ask<any>(program, { action: 'status' }, () => undefined, timeout);
  };
  assert.equal((await run(`cat >/dev/null; echo noise >&2; echo '{"protocol": 1, "ok": true, "x": 2}'`)).x, 2);
  await assert.rejects(run(`echo '{"protocol": 1, "ok": false, "message": "no"}'; exit 1`), (e: Error) => e instanceof Refused && e.message === 'no');
  await assert.rejects(run(`echo '{"protocol": 2, "ok": true}'`), Outdated);
  await assert.rejects(run(`echo "argument cmd: invalid choice: 'editor'" >&2; exit 2`), Outdated);
  await assert.rejects(run('exit 3'), /unexpectedly \(3\)/);
  await assert.rejects(run('exec sleep 20', 300), /too long/);
});

const server = (change: Partial<Server> = {}): Server => ({
  name: 'docs', source: '/p/.mcp.json', line: 3, kind: 'project', agents: ['Claude Code'], why: 'New: you have not approved this MCP server',
  summary: 'npx docs', status: 'new', digest: 'd', details: [{ label: 'Runs', value: 'npx docs' }], findings: [], can_approve: true, remove: '', ...change,
});

test('MCP servers count, and an unchecked one is never called protected', () => {
  const mcp = (checked: boolean, waiting: number) => ({ checked, total: 2, approved: 2 - waiting, waiting: Array.from({ length: waiting }, (_, i) => ({ name: `s${i}`, source: '/p/.mcp.json', digest: 'd' })) });
  assert.equal(statusBar(status({ mcp: mcp(true, 0) })).text, 'protected');
  assert.equal(statusBar(status({ mcp: mcp(true, 1), next: 'review' })).text, '1 to review');
  assert.equal(statusBar(status({ mcp: mcp(false, 0), next: 'check-mcp' })).text, 'skills protected');
  assert.equal(nextStep(status({ mcp: mcp(false, 0), next: 'check-mcp' }))?.command, 'skillseal.serversOn');
  assert.equal(nextStep(status({ mcp: mcp(true, 2), next: 'review' }))?.label, 'Review 2 MCP servers');
  const both = merge([status({ mcp: mcp(true, 1), next: 'review' }), status({ mcp: mcp(true, 1) }), status()]);
  assert.equal(both.mcp?.waiting.length, 1);
  assert.equal(both.mcp?.checked, false); // one of the programs or policies does not check them
  assert.equal(amount(1, 2), '1 skill and 2 MCP servers');
});

test('the question about a server shows what it runs, and warnings come one by one', () => {
  const risky = server({ findings: [{ severity: 'MEDIUM', rule: 'SS601', text: 'Can change', risk: 'Another program', place: '' }] });
  assert.match(serverQuestion(risky).detail, /Runs: npx docs/);
  assert.match(warningQuestion('docs', warningsOf(risky)[0], 1, 1).detail, /^docs, warning 1 of 1\n\nWhat can go wrong: Another program/);
});
