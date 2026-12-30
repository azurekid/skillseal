import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as vscode from 'vscode';
import {
  AGENT_TEXT, Agent, NOT_SET_UP, CheckReply, McpServer, Review, Server, Skill, Status, amount, approvalQuestion, count, merge, names,
  nextStep, printable, serverKey, serverQuestion, statusBar, testSummary, unread, unseen, warningQuestion, warningsOf,
} from './model';
import { bundled, discard, forget, newer, place, programFile, programFolder, readRecord, removeProgram, unpack, versionOf, writeRecord } from './install';
import { Missing, Outdated, Refused, ask, contains, find, same } from './program';

type State = 'loading' | 'missing' | 'outdated' | 'failed' | 'setup' | 'ready';
type Node = { kind: 'step' } | { kind: 'policy' } | { kind: 'agent'; agent: Agent }
  | { kind: 'server'; server: McpServer } | { kind: 'skill'; skill: Skill } | { kind: 'file'; skill: Skill; file: string };

const LABELS: Record<string, string> = {
  claude: 'Claude Code', copilot: 'GitHub Copilot', codex: 'Codex', gemini: 'Gemini CLI', opencode: 'OpenCode',
};
const SKILL_FOLDERS = '{.claude,.agents,.github,.copilot,.codex,.gemini,.opencode}';

export interface Api { state(): State; status(): Status | undefined; skills(): Skill[]; servers(): McpServer[]; refresh(): Promise<void> }

export function activate(context: vscode.ExtensionContext): Api {
  const app = new App(context);
  void app.start();
  return { state: () => app.state, status: () => app.status, skills: () => app.skills, servers: () => app.servers, refresh: () => app.refresh() };
}

export function deactivate(): void { /* nothing keeps running */ }

class App {
  state: State = 'loading';
  status: Status | undefined;
  skills: Skill[] = [];
  servers: McpServer[] = [];
  private readonly log = vscode.window.createOutputChannel('Skillseal');
  private readonly bar = vscode.window.createStatusBarItem('skillseal.status', vscode.StatusBarAlignment.Left, 0);
  private readonly problems = vscode.languages.createDiagnosticCollection('skillseal');
  private readonly protection = new Tree(node => this.item(node), () => this.protectionNodes());
  private readonly reviewing = new Tree(node => this.item(node), parent => this.skillNodes(parent));
  private readonly skillsView: vscode.TreeView<Node>;
  private readonly seen = new Set<string>();
  private readonly opened = new Map<string, Set<string>>(); // "path\ndigest" -> files the user looked at
  private running: Promise<void> | undefined;
  private again = false;
  private timer: NodeJS.Timeout | undefined;
  private lastCheck = 0;
  private shown = '';

  constructor(private readonly context: vscode.ExtensionContext) {
    this.skillsView = vscode.window.createTreeView('skillseal.skills', { treeDataProvider: this.reviewing });
    this.bar.name = 'Skillseal';
    this.bar.command = 'skillseal.protection.focus';
    context.subscriptions.push(this.log, this.bar, this.problems, this.skillsView,
      vscode.window.registerTreeDataProvider('skillseal.protection', this.protection));
    const commands: Record<string, (node?: Node) => unknown> = {
      refresh: () => this.refresh(), setup: () => this.setup(), update: () => this.update(), team: () => this.team(), removeAll: () => this.removeAll(), protect: () => this.protect(),
      approve: n => this.approve(n), decline: n => this.decline(n), removeServer: n => this.removeServer(n),
      serversOn: () => this.serversOn(), serversOff: () => this.serversOff(), read: n => this.read(n),
      blockingOn: () => this.blockingOn(), blockingOff: () => this.blockingOff(), test: () => this.test(),
      terminal: () => this.terminal(), explain: () => this.explain(), showLog: () => this.log.show(),
    };
    for (const [name, run] of Object.entries(commands)) {
      context.subscriptions.push(vscode.commands.registerCommand(`skillseal.${name}`, (node?: Node) => this.guard(() => run(node))));
    }
    context.subscriptions.push(
      vscode.workspace.onDidChangeWorkspaceFolders(() => this.soon()),
      vscode.workspace.onDidChangeConfiguration(e => { if (e.affectsConfiguration('skillseal')) { this.soon(); } }),
      vscode.window.onDidCloseTerminal(() => this.soon()),
      vscode.window.onDidChangeWindowState(w => { if (w.focused && Date.now() - this.lastCheck > 30_000) { this.soon(); } }),
      vscode.window.onDidChangeActiveTextEditor(e => this.noteOpened(e)),
      { dispose: () => clearTimeout(this.timer) },
    );
    this.watch();
    this.show();
  }

  private folders(): string[] {
    const open = (vscode.workspace.workspaceFolders ?? []).filter(f => f.uri.scheme === 'file').map(f => f.uri.fsPath);
    return open.length ? open : [os.homedir()];
  }

  private program(): string {
    // Only the user's own value counts, also if a workspace manages to set one.
    const setting = vscode.workspace.getConfiguration('skillseal').inspect<string>('path')?.globalValue ?? '';
    return find(setting, (vscode.workspace.workspaceFolders ?? []).map(f => f.uri.fsPath));
  }

  /** Keep the program as new as the extension. Never go back to an older version. */
  async start(): Promise<void> {
    const bundle = bundled(this.context.extensionPath);
    try {
      writeRecordIfUsed(this.context.extensionPath);
      if (bundle && this.program() === programFile() && newer(bundle.version, await versionOf(programFile()))) {
        await this.install();
        this.log.appendLine(`Updated the program to ${bundle.version}.`);
      }
    } catch (error) {
      if (!(error instanceof Missing)) { this.log.appendLine(`The program was not updated: ${error instanceof Error ? error.message : error}`); }
    }
    await this.refresh();
  }

  /** Put the included program in place, and remember if it was not there before. */
  private async install(unpacked?: string): Promise<void> {
    const bundle = bundled(this.context.extensionPath);
    if (!bundle) { throw new Refused('This package has no program for this computer. See the installation guide.'); }
    const program = unpacked ?? await unpack(bundle, this.context.globalStorageUri.fsPath);
    const before = fs.existsSync(programFile());
    try {
      await place(program);
    } finally {
      await discard(program);
    }
    writeRecord(before ? {} : { program: true }, this.context.extensionPath);
  }

  /** `skillseal` works in VS Code's own terminals, whatever the system's PATH is. */
  private offerInTerminal(): void {
    const variables = this.context.environmentVariableCollection;
    variables.description = 'Makes the skillseal command available.';
    if (fs.existsSync(programFile())) { variables.append('PATH', path.delimiter + programFolder()); } else { variables.clear(); }
  }

  private call<T>(action: string, project: string, more: object = {}): Promise<T> {
    return ask<T>(this.program(), { action, project, ...more }, line => this.log.appendLine(line));
  }

  // --- keeping up to date -------------------------------------------------------------

  private watch(): void {
    const home = vscode.Uri.file(os.homedir());
    const patterns: vscode.GlobPattern[] = [
      `**/${SKILL_FOLDERS}/skills/**`, '**/.claude/settings*.json', '**/.skillseal/policy.json',
      // Not ~/.claude.json: Claude Code writes to it all the time. Returning to the window checks it.
      '**/{.mcp,opencode}.json', '**/opencode.jsonc', '**/{.github,.vscode}/mcp.json', '**/.gemini/settings.json', '**/.codex/config.toml',
      ...[['.copilot', 'mcp-config.json'], ['.codex', 'config.toml'], ['.gemini', 'settings.json'], ['.config/opencode', 'opencode.json*']].map(
        ([d, file]) => new vscode.RelativePattern(vscode.Uri.joinPath(home, d), file)),
      ...['.claude', '.agents', '.copilot', '.codex', '.gemini', '.config/opencode'].map(d => new vscode.RelativePattern(vscode.Uri.joinPath(home, d, 'skills'), '**')),
      new vscode.RelativePattern(vscode.Uri.joinPath(home, '.config', 'skillseal'), 'policy.json'),
    ];
    for (const pattern of patterns) {
      const watcher = vscode.workspace.createFileSystemWatcher(pattern);
      watcher.onDidChange(() => this.soon());
      watcher.onDidCreate(() => this.soon());
      watcher.onDidDelete(() => this.soon());
      this.context.subscriptions.push(watcher);
    }
  }

  private soon(): void {
    clearTimeout(this.timer);
    this.timer = setTimeout(() => void this.refresh(), 700);
  }

  /** One check at a time. A request during a check starts one more, so the result is never old. */
  refresh(): Promise<void> {
    if (this.running) {
      this.again = true;
      return this.running;
    }
    this.running = (async () => {
      do {
        this.again = false;
        await this.check();
      } while (this.again);
    })().finally(() => { this.running = undefined; });
    return this.running;
  }

  private async check(): Promise<void> {
    this.lastCheck = Date.now();
    this.offerInTerminal();
    try {
      const folders = this.folders();
      const all = await Promise.all(folders.map(f => this.call<Status>('status', f)));
      const status = merge(all);
      const skills = new Map<string, Skill>(), servers = new Map<string, McpServer>();
      if (status.next !== 'set-up' && !status.error) {
        for (const [i, folder] of folders.entries()) {
          if (!all[i].skills.waiting.length && !all[i].mcp?.waiting.length) { continue; }
          const { reviews, servers: found } = await this.call<{ reviews: Review[]; servers?: Server[] }>('reviews', folder);
          for (const s of found ?? []) { if (!servers.has(serverKey(s))) { servers.set(serverKey(s), { ...s, project: folder }); } }
          for (const r of reviews) { if (!skills.has(r.path)) { skills.set(r.path, { ...r, project: folder }); } }
        }
      }
      this.status = status;
      this.skills = [...skills.values()].sort((a, b) => Number(b.in_project) - Number(a.in_project) || a.name.localeCompare(b.name));
      this.servers = [...servers.values()].sort((a, b) => Number(b.kind === 'project') - Number(a.kind === 'project') || a.name.localeCompare(b.name));
      this.state = status.next === 'set-up' ? 'setup' : 'ready';
    } catch (error) {
      this.status = undefined;
      this.skills = [];
      this.servers = [];
      this.state = error instanceof Missing ? (bundled(this.context.extensionPath) ? 'setup' : 'missing') : error instanceof Outdated ? 'outdated' : 'failed';
      this.log.appendLine(error instanceof Error ? error.message : String(error));
    }
    this.show();
    this.tell();
  }

  // --- showing ------------------------------------------------------------------------

  private show(): void {
    const s = this.status;
    // Drawing the same list again can swallow a click on one of its buttons.
    const now = JSON.stringify([this.state, s, this.skills, this.servers]);
    if (now === this.shown) { return; }
    this.shown = now;
    const context: Record<string, unknown> = {
      state: this.state, blocking: s?.policy.mode === 'enforce', managed: !!s?.policy.managed, mcp: !!s?.mcp?.checked,
    };
    for (const [key, value] of Object.entries(context)) { void vscode.commands.executeCommand('setContext', `skillseal.${key}`, value); }

    const fallback: Partial<Record<State, [string, string, string]>> = {
      loading: ['loading~spin', 'checking', 'Skillseal is checking your skills.'],
      missing: ['shield', 'not installed', 'The Skillseal program is not installed.'],
      outdated: ['shield', 'update needed', 'This extension needs a newer Skillseal program.'],
      failed: ['warning', 'check failed', 'Skillseal could not check this project.'],
    };
    const bar = s ? statusBar(s) : NOT_SET_UP;
    const [icon, text, tooltip] = fallback[this.state] ?? [bar.icon, bar.text, bar.tooltip];
    const level = fallback[this.state] ? (this.state === 'failed' ? 'warning' : 'ok') : bar.level;
    this.bar.text = `$(${icon}) Skillseal: ${text}`;
    this.bar.tooltip = tooltip;
    this.bar.accessibilityInformation = { label: `Skillseal: ${text}. ${tooltip}` };
    this.bar.backgroundColor = level === 'ok' ? undefined : new vscode.ThemeColor(`statusBarItem.${level}Background`);
    this.bar.show();

    const waiting = this.skills.length + this.servers.length;
    this.skillsView.badge = waiting ? { value: waiting, tooltip: `${amount(this.skills.length, this.servers.length)} to review` } : undefined;
    const approved = amount(s?.skills.total ?? 0, s?.mcp?.checked ? s.mcp.total : 0);
    this.skillsView.message = this.state !== 'ready' || waiting || s?.error ? undefined
      : approved ? `Nothing to review. ${approved} approved.` : 'No skills found here, so nothing to approve.';
    this.protection.changed();
    this.reviewing.changed();

    this.problems.clear();
    const byFile = new Map<string, vscode.Diagnostic[]>();
    for (const skill of this.skills) {
      for (const f of skill.findings) {
        const line = Math.max(0, f.line - 1);
        const serious = f.severity !== 'MEDIUM';
        const problem = new vscode.Diagnostic(new vscode.Range(line, 0, line, 1000), f.text,
          serious ? vscode.DiagnosticSeverity.Error : vscode.DiagnosticSeverity.Warning);
        problem.source = 'Skillseal';
        problem.code = f.rule;
        const file = path.join(skill.path, f.file);
        byFile.set(file, [...(byFile.get(file) ?? []), problem]);
      }
    }
    for (const server of this.servers) {
      const line = Math.max(0, server.line - 1);
      const list = server.findings.map(f => {
        const problem = new vscode.Diagnostic(new vscode.Range(line, 0, line, 1000), `${server.name}: ${f.text}` + (f.place ? ` (${f.place})` : ''),
          f.severity !== 'MEDIUM' ? vscode.DiagnosticSeverity.Error : vscode.DiagnosticSeverity.Warning);
        problem.source = 'Skillseal';
        problem.code = f.rule;
        return problem;
      });
      if (list.length) { byFile.set(server.source, [...(byFile.get(server.source) ?? []), ...list]); }
    }
    for (const [file, list] of byFile) { this.problems.set(vscode.Uri.file(file), list); }
  }

  private tell(): void {
    const fresh = unseen(this.skills, s => `${s.path}\n${s.digest}`, this.seen), servers = unseen(this.servers, serverKey, this.seen);
    const total = fresh.length + servers.length;
    if (!total || !vscode.workspace.getConfiguration('skillseal').get('notifyNewSkills', true)) { return; }
    const what = total > 1 ? `${amount(fresh.length, servers.length)} need your approval.`
      : fresh.length ? `The skill ${fresh[0].name} needs your approval. ${fresh[0].why}.` : `The MCP server ${servers[0].name} needs your approval. ${servers[0].why}.`;
    const stopped = this.status?.policy.mode === 'enforce' ? ' Protected agents stop until you approve or decline ' + (total === 1 ? 'it.' : 'them.') : '';
    void vscode.window.showWarningMessage(`Skillseal: ${what}${stopped}`, 'Review').then(answer => {
      if (answer) { void vscode.commands.executeCommand('skillseal.skills.focus'); }
    });
  }

  private protectionNodes(): Node[] {
    if (this.state !== 'ready' || !this.status) { return []; }
    return [...(nextStep(this.status) ? [{ kind: 'step' } as Node] : []),
      ...this.status.agents.map(agent => ({ kind: 'agent', agent }) as Node), { kind: 'policy' }];
  }

  private skillNodes(parent?: Node): Node[] {
    if (!parent) { return this.state === 'ready' ? [...this.skills.map(skill => ({ kind: 'skill', skill }) as Node), ...this.servers.map(server => ({ kind: 'server', server }) as Node)] : []; }
    return parent.kind === 'skill' ? parent.skill.files.map(file => ({ kind: 'file', skill: parent.skill, file })) : [];
  }

  private item(node: Node): vscode.TreeItem {
    const icon = (name: string, color?: string) => new vscode.ThemeIcon(name, color ? new vscode.ThemeColor(color) : undefined);
    const green = 'testing.iconPassed', yellow = 'problemsWarningIcon.foreground', red = 'problemsErrorIcon.foreground';
    if (node.kind === 'step') {
      const step = nextStep(this.status!)!;
      const item = new vscode.TreeItem(step.label);
      item.description = step.detail || 'recommended';
      item.tooltip = step.detail ? `${step.label}: ${step.detail}` : step.label;
      item.iconPath = icon('arrow-right', 'textLink.foreground');
      item.command = { command: step.command, title: step.label };
      return item;
    }
    if (node.kind === 'policy') {
      const s = this.status!;
      const on = s.policy.mode === 'enforce';
      const item = new vscode.TreeItem(s.error ? 'Approval settings cannot be used' : on ? 'Blocking is on' : 'Blocking is off');
      item.description = s.error ? '' : s.policy.managed ? 'managed by your organization' : on ? '' : 'nothing is stopped';
      item.tooltip = s.error ? printable(s.error) : `Approved by: ${s.policy.signers.map(printable).join(', ')}`;
      item.iconPath = s.error ? icon('error', red) : on ? icon('lock', green) : icon('eye', yellow);
      return item;
    }
    if (node.kind === 'agent') {
      const { agent } = node;
      const item = new vscode.TreeItem(agent.label);
      item.description = AGENT_TEXT[agent.state] + (agent.managed ? ', managed by your organization' : '');
      item.tooltip = [`${agent.label}: ${item.description}`, ...agent.problems.map(printable)].join('\n');
      item.iconPath = agent.state === 'blocking' ? icon('pass', green) : ['switched-off', 'unprotected'].includes(agent.state) ? icon('error', red) : icon('warning', yellow);
      return item;
    }
    if (node.kind === 'server') {
      const { server } = node;
      const item = new vscode.TreeItem(server.name);
      const warnings = [...new Set(server.findings.map(f => f.text))];
      item.id = serverKey(server);
      item.contextValue = server.can_approve ? 'server.approvable' : 'server.refused';
      item.description = 'MCP server, ' + (server.status === 'changed' ? 'changed, ' : '')
        + (!server.can_approve ? 'cannot be approved' : warnings.length ? count(warnings.length, 'warning') : 'no warnings found');
      item.iconPath = !server.can_approve ? icon('error', red) : warnings.length ? icon('warning', yellow) : icon('plug', undefined);
      item.tooltip = [server.name, server.summary, printable(server.source), `Used by ${names(server.agents)}`, '', `${server.why}.`, ...warnings.map(w => `• ${w}`),
        ...(server.can_approve ? [] : [server.remove])].join('\n');
      item.command = { command: 'skillseal.read', title: 'Read', arguments: [node] };
      return item;
    }
    if (node.kind === 'file') {
      const item = new vscode.TreeItem(printable(node.file));
      const found = node.skill.findings.filter(f => f.file === node.file).length;
      const opened = this.openedFiles(node.skill).has(node.file);
      item.description = [...(found ? [count(found, 'warning')] : []), ...(opened ? ['read'] : node.skill.must_read.includes(node.file) ? ['read this first'] : [])].join(', ');
      item.iconPath = icon(found ? 'warning' : opened ? 'check' : 'file', found ? yellow : undefined);
      item.command = { command: 'skillseal.read', title: 'Read', arguments: [node] };
      return item;
    }
    const { skill } = node;
    const item = new vscode.TreeItem(skill.name, vscode.TreeItemCollapsibleState.Collapsed);
    const warnings = [...new Set(skill.findings.map(f => f.text))];
    item.id = `${skill.path}\n${skill.digest}`;
    const mine = ['you', 'team'].includes(this.status!.approver);
    item.contextValue = !skill.can_approve ? 'skill.refused' : mine ? 'skill.approvable' : 'skill.organization';
    item.description = (skill.declined ? 'declined before, ' : skill.why.startsWith('It is different') ? 'changed, ' : '')
      + (!skill.can_approve ? 'cannot be approved' : warnings.length ? count(warnings.length, 'warning') : 'no warnings found');
    item.iconPath = !skill.can_approve ? icon('error', red) : warnings.length ? icon('warning', yellow) : icon('question', undefined);
    item.tooltip = [skill.name, skill.description, printable(skill.path), '', `${skill.why}.`, ...(skill.problem ? [skill.problem] : []),
      ...warnings.map(w => `• ${w}`), ...skill.abilities.map(a => `• ${a}`), ...(!skill.can_approve ? ['Skillseal will not approve this. Decline it, or ask its maker for a fixed version.']
        : mine ? [] : ['Your organization approves skills. Ask your administrator.'])].join('\n');
    item.command = { command: 'skillseal.read', title: 'Read', arguments: [node] };
    return item;
  }

  // --- actions ------------------------------------------------------------------------

  /** Problems become a message; the views are then brought up to date. */
  private async guard(run: () => unknown): Promise<unknown> {
    try {
      return await run();
    } catch (error) {
      const text = error instanceof Error ? error.message : String(error);
      this.log.appendLine(text);
      void vscode.window.showErrorMessage(`Skillseal: ${text}`, ...(error instanceof Refused ? [] : ['Show Log'])).then(a => { if (a) { this.log.show(); } });
      void this.refresh();
      return undefined;
    }
  }

  private async confirm(message: string, detail: string, yes: string): Promise<boolean> {
    return await vscode.window.showWarningMessage(message, { modal: true, detail }, yes) === yes;
  }

  private busy<T>(title: string, work: () => Promise<T>): Thenable<T> {
    return vscode.window.withProgress({ location: vscode.ProgressLocation.Notification, title: `Skillseal: ${title}` }, work);
  }

  private async report(reply: CheckReply, reopen: boolean): Promise<void> {
    const { good, text } = testSummary(reply);
    if (!good) {
      this.log.appendLine(text);
      void vscode.window.showErrorMessage(`Skillseal: the test found a problem. ${text}`, 'Show Log').then(a => { if (a) { this.log.show(); } });
      return;
    }
    const codex = reply.tests.some(t => t.agent === 'codex') ? ' In Codex, also type /hooks and approve Skillseal.' : '';
    void vscode.window.showInformationMessage(`Skillseal: ${text}` + (reopen ? ` Close and reopen your agents once, so they load the check.${codex}` : ''));
  }

  private async pickAgents(title: string, selected: string[]): Promise<string[] | undefined> {
    const picked = await vscode.window.showQuickPick(
      Object.entries(LABELS).map(([name, label]) => ({ label, name, picked: selected.includes(name), description: this.status?.agents.some(a => a.name === name) ? 'found on this computer' : '' })),
      { canPickMany: true, title, placeHolder: 'Select the agents you use', ignoreFocusOut: true });
    return picked?.length ? picked.map(p => p.name) : undefined;
  }

  /** One click and one confirmation. Everything is prepared first, so the question can be exact. */
  private async setup(): Promise<void> {
    if (this.state !== 'setup') { return void vscode.commands.executeCommand('skillseal.protection.focus'); }
    const project = this.folders()[0];
    let exe: string | undefined, unpacked: string | undefined;
    try { exe = this.program(); } catch (error) { if (!(error instanceof Missing)) { throw error; } }
    try {
      const status = await this.busy('looking for your AI agents...', async () => {
        if (!exe) { unpacked = await unpack(bundled(this.context.extensionPath)!, this.context.globalStorageUri.fsPath); }
        return ask<Status>(exe ?? path.join(unpacked!, path.basename(programFile())), { action: 'status', project }, line => this.log.appendLine(line));
      });
      if (status.next !== 'set-up') { // set up before, only the program was gone
        if (unpacked && await this.confirm('Put the Skillseal program back?', `Skillseal was set up on this computer before. The program goes to ${shown(programFolder())}.`, 'Continue')) { await this.install(unpacked); }
        return void await this.refresh();
      }
      let agents = status.agents.map(a => a.name);
      if (!agents.length) {
        const picked = await this.pickAgents('No AI agent was found. Which agents do you use?', []);
        if (!picked) { return; }
        agents = picked;
      }
      const choose = 'Choose Agents...';
      const question = () => vscode.window.showInformationMessage(`Protect ${names(agents.map(a => LABELS[a]))}?`, {
        modal: true,
        detail: [
          ...(unpacked ? [`• Installs the Skillseal program in ${shown(programFolder())}`] : []),
          '• Creates your personal approval key',
          '• Adds a check to your agents. Their other settings stay as they are.',
          '', 'Nothing is blocked until you turn that on. You can undo everything.',
        ].join('\n'),
      }, 'Protect', choose);
      let answer = await question();
      while (answer === choose) {
        agents = await this.pickAgents('Which agents do you use?', agents) ?? agents;
        answer = await question();
      }
      if (answer !== 'Protect') { return; }
      const reply = await this.busy('setting up and testing...', async () => {
        const added = !!unpacked && !fs.existsSync(programFile());
        if (unpacked) { await this.install(unpacked); }
        try {
          const done = await this.call<CheckReply>('setup', project, { agents });
          writeRecord({ setup: true }, this.context.extensionPath);
          return done;
        } catch (error) {
          if (added) { await removeProgram(); forget(); } // do not leave half an installation
          throw error;
        }
      });
      await this.refresh();
      await this.report(reply, true);
      if (this.skills.length) { await vscode.commands.executeCommand('skillseal.skills.focus'); }
    } finally {
      if (unpacked) { await discard(unpacked); }
    }
  }

  private async update(): Promise<void> {
    if (vscode.workspace.getConfiguration('skillseal').inspect<string>('path')?.globalValue) {
      throw new Refused('The setting skillseal.path points to an old version. Clear that setting, or update that program.');
    }
    await this.busy('updating the program...', () => this.install());
    await this.refresh();
  }

  private async team(): Promise<void> {
    if (!this.installed()) {
      if (!await this.confirm('Install the Skillseal program?', `It goes to ${shown(programFolder())}. Team setup then continues in a terminal, where you choose "My team".`, 'Continue')) { return; }
      await this.busy('installing the program...', () => this.install());
    }
    this.terminal();
  }

  private installed(): boolean {
    try { return !!this.program(); } catch { return false; }
  }

  /** The same cleanup as uninstalling the extension, but at once and also for a setup made in a terminal. */
  private async removeAll(): Promise<void> {
    const yes = await this.confirm('Remove Skillseal from this computer?', [
      'Your AI agents can then use any skill.', '',
      'This removes:', '• the check in your agents. Their other settings stay as they are.', '• the Skillseal program',
      '• your settings, log and personal approval key. If you come back, you approve your skills again.', '',
      'Your skills stay, also those you removed with Skillseal.',
    ].join('\n'), 'Remove');
    if (!yes) { return; }
    const { kept } = await this.busy('removing...', async () => {
      const result = this.installed() ? await this.call<{ kept: string[] }>('uninstall', this.folders()[0]) : { kept: [] };
      await removeProgram();
      forget();
      return result;
    });
    await this.refresh();
    const rest = kept.length ? ` Kept, because it holds your own files: ${kept.map(shown).join(', ')}` : '';
    const elsewhere = this.installed() ? ' The program was installed in another way and is still there.' : '';
    void vscode.window.showInformationMessage(`Skillseal was removed. Close and reopen your agents.${rest}${elsewhere}`, 'Uninstall Extension').then(answer => {
      if (answer) { void vscode.commands.executeCommand('workbench.extensions.uninstallExtension', this.context.extension.id); }
    });
  }

  private async protect(): Promise<void> {
    if (!this.status) { return; }
    const open = this.status.agents.filter(a => ['unprotected', 'outdated', 'project-only'].includes(a.state)).map(a => a.name);
    const agents = await this.pickAgents('Which agents should Skillseal protect?', open);
    if (!agents || !await this.confirm(`Add the Skillseal check to ${names(agents.map(a => LABELS[a]))}?`, 'Your other settings stay as they are.', 'Protect')) { return; }
    const reply = await this.busy('connecting and testing...', () => this.call<CheckReply>('protect', this.folders()[0], { agents }));
    await this.refresh();
    await this.report(reply, true);
  }

  private skillOf(node?: Node): Skill | undefined {
    if (node?.kind !== 'skill' && node?.kind !== 'file') { return undefined; }
    return this.skills.find(s => s.path === node.skill.path);
  }

  private async openServer(server: McpServer): Promise<void> {
    const line = Math.max(0, server.line - 1);
    await vscode.window.showTextDocument(vscode.Uri.file(server.source), { preview: true, selection: new vscode.Range(line, 0, line, 0) });
  }

  private async approveServer(server: McpServer): Promise<void> {
    const accepted = await this.answerWarnings(server, () => this.openServer(server));
    if (!accepted) { return; }
    const { message, detail } = serverQuestion(server);
    const open = 'Open Its Settings';
    // The first button is the default, and that is never the approval.
    const answer = await vscode.window.showWarningMessage(message, { modal: true, detail }, open, 'Approve');
    if (answer === open) { return this.openServer(server); }
    if (answer !== 'Approve') { return; }
    await this.busy(`approving ${server.name}...`, () => this.call('approve-server', server.project, { digest: server.digest, accepted }));
    await this.refresh();
    vscode.window.setStatusBarMessage(`$(check) Skillseal: approved ${server.name}`, 5000);
  }

  private async removeServer(node?: Node): Promise<void> {
    if (node?.kind !== 'server') { return; }
    const answer = await vscode.window.showInformationMessage(`Remove the MCP server ${node.server.name}`, { modal: true, detail: node.server.remove }, 'Open Its Settings');
    if (answer) { await this.openServer(node.server); }
  }

  private async serversOn(): Promise<void> {
    const total = this.status?.mcp?.total ?? 0;
    const detail = 'An MCP server gives your agent tools. It is a program on this computer or a service on the internet. Skillseal will ask you to approve each one, and again when it changes.'
      + (this.status?.policy.mode === 'enforce' && total ? `\n\nBlocking is on, so your agents stop until you have approved or removed ${total === 1 ? 'the MCP server' : `the ${total} MCP servers`} found here.` : '');
    if (!await this.confirm('Check MCP servers too?', detail, 'Check Them')) { return; }
    await this.call('check-servers', this.folders()[0], { on: true });
    await this.refresh();
    if (this.servers.length) { await vscode.commands.executeCommand('skillseal.skills.focus'); }
  }

  private async serversOff(): Promise<void> {
    if (!await this.confirm('Stop checking MCP servers?', 'Your agents can then use any MCP server. Your approvals are kept.', 'Stop Checking')) { return; }
    await this.call('check-servers', this.folders()[0], { on: false });
    await this.refresh();
  }

  private async read(node?: Node): Promise<void> {
    if (node?.kind === 'server') { return this.openServer(node.server); }
    const skill = this.skillOf(node);
    if (!skill) { return; }
    const file = node!.kind === 'file' ? node!.file : skill.files[0];
    if (!file) { throw new Refused(skill.problem ?? 'This skill has no readable files.'); }
    const uri = vscode.Uri.file(path.join(skill.path, file));
    try {
      // Always as plain text: a preview would hide comments from the reader.
      this.noteOpened(await vscode.window.showTextDocument(uri, { preview: true }));
    } catch {
      await vscode.commands.executeCommand('vscode.open', uri); // not text, for example a picture
      this.openedFiles(skill).add(file);
    }
  }

  private noteOpened(editor?: vscode.TextEditor): void {
    const file = editor?.document.uri.scheme === 'file' ? editor.document.uri.fsPath : undefined;
    for (const skill of file ? this.skills : []) {
      const name = skill.files.find(f => same(path.join(skill.path, f), file!));
      if (name && !this.openedFiles(skill).has(name)) {
        this.openedFiles(skill).add(name);
        this.reviewing.changed();
      }
    }
  }

  private openedFiles(skill: Skill): Set<string> {
    const key = `${skill.path}\n${skill.digest}`;
    if (!this.opened.has(key)) { this.opened.set(key, new Set()); }
    return this.opened.get(key)!;
  }

  private async approve(node?: Node): Promise<void> {
    if (node?.kind === 'server') {
      const server = this.servers.find(s => serverKey(s) === serverKey(node.server));
      return server ? this.approveServer(server) : undefined;
    }
    const skill = this.skillOf(node);
    if (!skill || !this.status) { return; }
    if (vscode.workspace.textDocuments.some(d => d.isDirty && d.uri.scheme === 'file' && contains(skill.path, d.uri.fsPath))) {
      throw new Refused(`Save your changes to ${skill.name} first, then review it again.`);
    }
    const approver = this.status.approver;
    const opened = this.openedFiles(skill);
    const toRead = unread(skill, opened);
    if (toRead.length) {
      const list = toRead.map(f => `• ${printable(f)}`).join('\n');
      const detail = `Your agent will do what this skill says, so read it before you decide. Still to open:\n${list}\n\nThen choose Approve again. Not sure what it means? Do not approve it: ask someone who knows, or decline it.`;
      if (await this.confirm(`Read ${skill.name} first`, detail, 'Open It')) { await this.read({ kind: 'file', skill, file: toRead[0] }); }
      return;
    }
    const accepted = await this.answerWarnings(skill, place => this.showLine(skill, place), () => this.decline(node));
    if (!accepted) { return; }
    const { message, detail } = approvalQuestion(skill, approver, opened);
    const confirm = approver === 'team' ? 'Create Key and Approve' : 'Approve';
    // The first button is the default, and that is never the approval.
    const answer = await vscode.window.showWarningMessage(message, { modal: true, detail }, 'Read Again', confirm);
    if (answer === 'Read Again') { return this.read(node); }
    if (answer !== confirm) { return; }
    await this.busy(`approving ${skill.name}...`, () => this.call('approve', skill.project, {
      path: skill.path, digest: skill.digest, read: [...opened], accepted, create_key: approver === 'team',
    }));
    await this.refresh();
    vscode.window.setStatusBarMessage(`$(check) Skillseal: approved ${skill.name}`, 5000);
  }

  /** Every kind of warning is its own question. Returns the accepted rules, or nothing after the first doubt. */
  private async answerWarnings(item: Skill | McpServer, show: (place: { file?: string; line?: number }) => Promise<void>, decline?: () => Promise<void>): Promise<string[] | undefined> {
    const warnings = warningsOf(item);
    for (const [i, warning] of warnings.entries()) {
      await show(warning.places[0]);
      const { message, detail } = warningQuestion(item.name, warning, i + 1, warnings.length);
      const answer = await vscode.window.showWarningMessage(message, { modal: true, detail }, 'I Am Not Sure', 'I Expected This');
      if (answer === 'I Expected This') { continue; }
      if (answer) {
        void vscode.window.showInformationMessage(`Skillseal: ${item.name} is not approved. Ask its maker why this is needed` + (decline ? ', or decline it.' : '.'), ...(decline ? ['Decline'] : []))
          .then(a => { if (a) { void this.guard(decline!); } });
      }
      return undefined;
    }
    return warnings.map(w => w.rule);
  }

  private async showLine(skill: Skill, place: { file?: string; line?: number }): Promise<void> {
    if (!place.file) { return; }
    const at = new vscode.Position(Math.max(0, (place.line ?? 1) - 1), 0);
    try {
      await vscode.window.showTextDocument(vscode.Uri.file(path.join(skill.path, place.file)), { preview: true, selection: new vscode.Range(at, at) });
    } catch { /* not text; the question names the file */ }
  }

  private async decline(node?: Node): Promise<void> {
    const skill = this.skillOf(node);
    if (!skill) { return; }
    const detail = 'Your agents can no longer use it. The skill moves to the folder .skillseal/removed in your home folder, and Skillseal remembers that you declined this version.'
      + (skill.in_project ? '\n\nIt is part of this project. If you share the project with Git, this shows up as a deleted folder.' : '');
    if (!await this.confirm(`Decline ${skill.name}?`, detail, 'Decline')) { return; }
    const { moved_to } = await this.call<{ moved_to: string }>('decline', skill.project, { path: skill.path });
    await this.refresh();
    void vscode.window.showInformationMessage(`Skillseal: declined ${skill.name}. It is now in ${shown(moved_to)}`);
  }

  private async blockingOn(): Promise<void> {
    if (!this.status) { return; }
    const servers = this.status.mcp?.checked ? this.servers.length : (this.status.mcp?.total ?? 0), waiting = this.skills.length + servers;
    const detail = 'From now on, your agents stop working as soon as they find a skill or MCP server you did not approve. This applies to every project on this computer. You can turn it off again.'
      + (waiting ? `\n\n${amount(this.skills.length, servers)} found here still ${waiting === 1 ? 'needs' : 'need'} approval, so your agents stop right away.` : '');
    if (!await this.confirm('Turn on blocking?', detail, 'Turn On')) { return; }
    const reply = await this.busy('turning on blocking and testing...', () => this.call<CheckReply>('blocking', this.folders()[0], { on: true }));
    await this.refresh();
    await this.report(reply, true);
  }

  private async blockingOff(): Promise<void> {
    if (!await this.confirm('Turn blocking off?', 'Your agents can then use skills and MCP servers you did not approve. Skillseal only keeps a log.', 'Turn Off')) { return; }
    await this.call('blocking', this.folders()[0], { on: false });
    await this.refresh();
  }

  private async test(): Promise<void> {
    await this.report(await this.busy('testing with an unapproved skill...', () => this.call<CheckReply>('test', this.folders()[0])), false);
  }

  private async explain(): Promise<void> {
    const s = this.status;
    if (!s) { return; }
    if (s.error) {
      const answer = await vscode.window.showErrorMessage('Your approval settings cannot be used, so protected agents block everything.', { modal: true, detail: printable(s.error) }, 'Open in Terminal');
      return answer ? this.terminal() : undefined;
    }
    await vscode.window.showWarningMessage('This project switches protection off', {
      modal: true,
      detail: [...new Set(s.agents.flatMap(a => a.problems))].map(p => `• ${printable(p)}`).join('\n')
        + '\n\nIf you did not do this yourself, do not use an AI agent in this project until you trust its maker. To fix it, remove those lines from the file.',
    });
  }

  private terminal(): void {
    // The program is started directly, so no shell has to interpret its path.
    vscode.window.createTerminal({ name: 'Skillseal', shellPath: this.program(), cwd: this.folders()[0] }).show();
  }
}

/** A path as people know it: ~ for the home folder. */
function shown(file: string): string {
  const home = os.homedir();
  return printable(contains(home, file) ? path.join('~', path.relative(home, file)) : file);
}

/** Register this editor when Skillseal was put on this computer by the extension, here or in another editor. */
function writeRecordIfUsed(extension: string): void {
  const record = readRecord();
  if (record.program || record.setup) { writeRecord({}, extension); }
}

class Tree implements vscode.TreeDataProvider<Node> {
  private readonly emitter = new vscode.EventEmitter<void>();
  readonly onDidChangeTreeData = this.emitter.event;
  constructor(private readonly item: (node: Node) => vscode.TreeItem, private readonly nodes: (parent?: Node) => Node[]) { }
  changed(): void { this.emitter.fire(); }
  getTreeItem(node: Node): vscode.TreeItem { return this.item(node); }
  getChildren(parent?: Node): Node[] { return this.nodes(parent); }
}
