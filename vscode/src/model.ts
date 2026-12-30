// What the extension knows, and how it says it. No VS Code and no files, so it is easy to test.

export interface Agent { name: string; label: string; state: string; managed: boolean; problems: string[] }
export interface Status {
  version: string; project: string; next: string; error: string | null;
  policy: { mode: string | null; managed: boolean; signers: string[] };
  agents: Agent[];
  skills: { total: number; approved: number; waiting: { path: string; status: string }[] };
  approver: 'you' | 'team' | 'organization' | 'nobody';
}
export interface Finding { file: string; line: number; severity: string; rule: string; text: string }
export interface Review {
  path: string; name: string; description: string; why: string; problem: string | null; digest: string;
  files: string[]; findings: Finding[]; can_approve: boolean; replaces_signature: boolean; in_project: boolean;
}
export interface TestResult { agent: string; label: string; result: 'blocks' | 'notices' | 'failed'; detail: string }
export interface CheckReply { tests: TestResult[]; problems: string[] }

/** A skill with the folder it was found from; the program needs both. */
export interface Skill extends Review { project: string }

// The order in which steps make sense; the same as in the program.
const STEPS = ['fix-policy', 'set-up', 'fix-project', 'protect', 'review', 'turn-on-blocking', 'nothing'];
const AGENT_STATES = ['switched-off', 'unprotected', 'outdated', 'project-only', 'watching', 'blocking'];

export const AGENT_TEXT: Record<string, string> = {
  'blocking': 'protected',
  'watching': 'watching only',
  'outdated': 'needs an update',
  'project-only': 'only in this project',
  'switched-off': 'switched off by this project',
  'unprotected': 'not protected',
};

/** One answer for a window with several folders: the most urgent step and the weakest protection. */
export function merge(all: Status[]): Status {
  const first = all[0];
  const agents = new Map<string, Agent>();
  for (const agent of all.flatMap(s => s.agents)) {
    const known = agents.get(agent.name);
    if (!known) {
      agents.set(agent.name, { ...agent, problems: [...agent.problems] });
      continue;
    }
    known.problems = [...new Set([...known.problems, ...agent.problems])];
    if (AGENT_STATES.indexOf(agent.state) < AGENT_STATES.indexOf(known.state)) { known.state = agent.state; }
  }
  const waiting = [...new Map(all.flatMap(s => s.skills.waiting).map(w => [w.path, w])).values()];
  return {
    ...first,
    next: all.map(s => s.next).sort((a, b) => STEPS.indexOf(a) - STEPS.indexOf(b))[0],
    error: all.find(s => s.error)?.error ?? null,
    policy: { ...first.policy, mode: all.every(s => s.policy.mode === 'enforce') ? 'enforce' : first.policy.mode === 'enforce' ? 'audit' : first.policy.mode },
    agents: [...agents.values()],
    skills: { total: all.reduce((n, s) => n + s.skills.total, 0), approved: all.reduce((n, s) => n + s.skills.approved, 0), waiting },
  };
}

export function count(n: number, noun: string): string { return `${n} ${noun}${n === 1 ? '' : 's'}`; }

export function names(items: string[]): string {
  return items.length < 2 ? items.join('') : `${items.slice(0, -1).join(', ')} and ${items[items.length - 1]}`;
}

/** File names come from whoever made the skill: show characters that could mislead. */
export function printable(text: string): string {
  return text.replace(/[\p{C}\p{Zl}\p{Zp}]/gu, c => `\\u${c.codePointAt(0)!.toString(16).padStart(4, '0')}`);
}

export interface Bar { icon: string; text: string; tooltip: string; level: 'ok' | 'warning' | 'error' }

export const NOT_SET_UP: Bar = { icon: 'shield', text: 'not set up', tooltip: 'Protect your AI agents from skills you did not approve.', level: 'warning' };

export function statusBar(s: Status): Bar {
  const waiting = s.skills.waiting.length;
  const blocking = s.policy.mode === 'enforce';
  if (s.error) { return { icon: 'error', text: 'settings problem', tooltip: 'Your approval settings cannot be used, so protected agents block everything.', level: 'error' }; }
  if (s.next === 'set-up') { return NOT_SET_UP; }
  if (s.next === 'fix-project') { return { icon: 'warning', text: 'switched off here', tooltip: 'This project switches protection off. Be careful with AI agents here.', level: 'error' }; }
  if (waiting) {
    return {
      icon: blocking ? 'error' : 'eye', text: `${waiting} to review`, level: 'warning',
      tooltip: `${count(waiting, 'skill')} ${waiting === 1 ? 'needs' : 'need'} your approval.` + (blocking ? ' Protected agents stop until you approve or remove them.' : ' Nothing is blocked yet.'),
    };
  }
  const open = s.agents.filter(a => !['blocking', 'watching'].includes(a.state));
  if (!s.agents.length) { return { icon: 'shield', text: 'no agent found', tooltip: 'No AI agent was found on this computer.', level: 'warning' }; }
  if (open.length) { return { icon: 'shield', text: `${count(open.length, 'agent')} not protected`, tooltip: `Not fully protected: ${names(open.map(a => a.label))}.`, level: 'warning' }; }
  if (!blocking) { return { icon: 'eye', text: 'watching', tooltip: 'Skillseal is watching. Blocking is still off.', level: 'ok' }; }
  return { icon: 'verified', text: 'protected', tooltip: 'Your agents only use skills you approved.', level: 'ok' };
}

export interface Step { label: string; command: string; detail: string }

/** The one thing worth doing now, if any. */
export function nextStep(s: Status): Step | undefined {
  const waiting = s.skills.waiting.length;
  switch (s.next) {
    case 'fix-policy': return { label: 'Show what is wrong', command: 'skillseal.explain', detail: '' };
    case 'fix-project': return { label: 'See why protection is off here', command: 'skillseal.explain', detail: '' };
    case 'protect': return { label: s.agents.length ? `Protect ${names(s.agents.filter(a => !['blocking', 'watching'].includes(a.state)).map(a => a.label))}` : 'Choose an agent to protect', command: 'skillseal.protect', detail: '' };
    case 'review': return { label: `Review ${count(waiting, 'skill')}`, command: 'skillseal.skills.focus', detail: '' };
    case 'turn-on-blocking': return s.policy.managed ? undefined : { label: 'Turn on blocking', command: 'skillseal.blockingOn', detail: '' };
    default: return undefined;
  }
}

export interface Question { message: string; detail: string; confirm: string }

/** The last question before an approval. `opened` holds the files the user has looked at in this version. */
export function approvalQuestion(skill: Review, approver: Status['approver'], opened: ReadonlySet<string>): Question {
  const lines = [skill.why + '.'];
  const warnings = [...new Set(skill.findings.map(f => f.text))];
  if (warnings.length) { lines.push('Warnings:\n' + warnings.map(w => `• ${w}`).join('\n')); }
  const unread = skill.files.filter(f => !opened.has(f)).map(printable);
  if (unread.length) {
    lines.push('You have not opened:\n' + unread.slice(0, 5).map(f => `• ${f}`).join('\n') + (unread.length > 5 ? `\n• and ${unread.length - 5} more` : ''));
  }
  if (skill.replaces_signature) { lines.push('This replaces the signature that came with the skill.'); }
  if (approver === 'team') { lines.push('Your team approves skills. This creates a personal approval key that counts on this computer only.'); }
  lines.push('Your approval is for this exact version. Any change needs a new approval.');
  return {
    message: warnings.length ? `Approve ${skill.name} despite the warnings?` : `Approve ${skill.name}?`,
    detail: lines.join('\n\n'),
    confirm: approver === 'team' ? 'Create Key and Approve' : warnings.length ? 'Approve Anyway' : 'Approve',
  };
}

export function clean(skills: Skill[]): Skill[] { return skills.filter(s => s.can_approve && !s.findings.length); }

/** Skills the user has not been told about yet; a changed version counts as new. */
export function unseen(skills: Skill[], seen: Set<string>): Skill[] {
  const fresh = skills.filter(s => !seen.has(`${s.path}\n${s.digest}`));
  for (const s of fresh) { seen.add(`${s.path}\n${s.digest}`); }
  return fresh;
}

export function testSummary(reply: CheckReply): { good: boolean; text: string } {
  const failed = reply.tests.filter(t => t.result === 'failed');
  if (failed.length || reply.problems.length) {
    return { good: false, text: [...failed.map(t => `${t.label}: ${t.detail}`), ...reply.problems].join('\n') };
  }
  const blocks = reply.tests.filter(t => t.result === 'blocks').map(t => t.label);
  const notices = reply.tests.filter(t => t.result === 'notices').map(t => t.label);
  return {
    good: true,
    text: [blocks.length ? `Tested with an unapproved skill: ${names(blocks)} ${blocks.length === 1 ? 'blocks' : 'block'} it.` : '',
      notices.length ? `Tested with an unapproved skill: ${names(notices)} ${notices.length === 1 ? 'notices' : 'notice'} it. Blocking is still off.` : ''].filter(Boolean).join(' '),
  };
}
