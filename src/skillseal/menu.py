"""The start screen: shows where you stand and offers the next step.

Everything runs through the same functions as the commands. Nothing changes without a
confirmation that names what will change.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

from . import SIGNATURE_FILE, mcp, policy as policies, status as state, ui
from .cli import _default_exe, _print_result, main
from .discover import AGENTS, discover, project_chain
from .doctor import FAIL, diagnose
from .review import Review, look_at
from .text import printable
from .scan import ScanError, scan_exceeds_threshold, scan_skill
from .setup import SetupError, _answer, _apply, _confirm, _hook_plan, _json, approval_policy, join_team
from .sign import SignError, content_digest, remove_signature, sign_skill
from .verify import Result, verify_skill


def _choose(title: str, choices: tuple[str, ...]) -> int:
    """1-based choice, or 0 for back."""
    picked = ui.select(title, [ui.Option(label) for label in choices])
    return 0 if picked is None else picked + 1


def _path(question: str, default: str = "") -> Path:
    answer = _answer(None, question, default).strip()
    if len(answer) >= 2 and answer[0] == answer[-1] and answer[0] in "\"'":
        answer = answer[1:-1]
    if not answer:
        raise SetupError("No path supplied. Nothing changed.")
    return Path(answer).expanduser().resolve()


def _project() -> Path:
    path = _path("Project folder", str(Path.cwd()))
    if not path.is_dir():
        raise SetupError(f"Project folder does not exist: {path}")
    return path


def _project_skills(project: Path, policy: policies.Policy) -> list[Path]:
    repo = project_chain(project)[-1]
    roots = [repo]
    for raw in policy.skill_roots:
        root = Path(raw).expanduser()
        roots.append(root if root.is_absolute() else project / root)
    skills = discover(list(AGENTS), project, policy.skill_roots, nested=True)
    return sorted(
        (
            skill
            for skill in skills
            if any(
                Path(os.path.abspath(skill)).is_relative_to(Path(os.path.abspath(root)))
                for root in roots
            )
        ),
        key=lambda skill: str(skill).casefold(),
    )


def _existing_private_keys(policy: policies.Policy) -> list[tuple[str, Path]]:
    from cryptography.hazmat.primitives import serialization

    matches: list[tuple[str, Path]] = []
    for signer in policy.signers:
        if signer.type != "public_key":
            continue
        public_path = Path(signer.public_key)
        candidates = {
            public_path.with_suffix(".pem"),
            public_path.with_name(f"{public_path.stem}-private.pem"),
            public_path.with_name("approval-private.pem"),
        }
        try:
            trusted_public = serialization.load_pem_public_key(public_path.read_bytes())
        except (OSError, ValueError):
            continue
        trusted_bytes = trusted_public.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        for candidate in sorted(candidates):
            try:
                private_key = serialization.load_pem_private_key(candidate.read_bytes(), password=None)
            except (OSError, ValueError, TypeError):
                continue
            private_bytes = private_key.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            if private_bytes == trusted_bytes:
                matches.append((signer.name, candidate.resolve()))
                break
    return matches


def _key_files(project: Path, skill: Path | None = None) -> tuple[dict[Path, bytes], Path]:
    """Files that create and trust a personal key: (content by path, private key path)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    effective = policies.load_policy(project=project)
    if effective.require_ca_issued:
        raise SetupError("CA-issued certificates or Sigstore are required. A personal raw key cannot be used.")
    if policies.system_policy_path().exists():
        raise SetupError("This machine has a managed system policy. Ask its administrator to authorize a signer.")
    target = policies.user_policy_path().expanduser().absolute()
    raw = (json.loads(target.read_text(encoding="utf-8")) if target.exists()
           else {**approval_policy("Personal local key"), "check_mcp_servers": True})
    authority = Path.home() / ".skillseal-authorities" / uuid.uuid4().hex
    if authority.resolve().is_relative_to(project_chain(project)[-1]) or (
        skill is not None and authority.resolve().is_relative_to(skill)
    ):
        raise SetupError("The private key must stay outside the project. Choose a project below, not containing, your home folder.")
    private_path, public_path = authority / "approval-private.pem", authority / "approval.pub"
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    raw["trusted_signers"] = [*(raw.get("trusted_signers", []) if target.exists() else []),
                              {"name": "Personal local key", "type": "public_key", "public_key": str(public_path)}]
    return {
        private_path: key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ),
        public_path: public,
        target: _json(raw),
    }, private_path


def _personal_key(project: Path, skill: Path | None = None) -> Path:
    files, private_path = _key_files(project, skill)
    target = policies.user_policy_path().expanduser().absolute()
    print(f"\nPrivate key (never share or commit): {private_path}")
    print(f"Adds a personal signer to: {target}")
    print("Existing signers, withdrawn approvals and the blocking setting are kept.")
    print("This key can approve skills on this computer.")
    _confirm("Create and trust this personal signing key?", False)
    private_path.parent.mkdir(parents=True, mode=0o700)
    _apply(files)
    print(f"Personal key saved: {private_path}")
    return private_path


def _sign_local(project: Path | None = None) -> int:
    """Advanced signing: choose the key, certificate or Sigstore identity yourself."""
    project = project or _project()
    policy = policies.load_policy(project=project)
    skills = _project_skills(project, policy)
    if not skills:
        raise SetupError(f"No skills found in {project}. Add or open a skill folder containing SKILL.md, then retry.")
    selected = _choose("Discovered skills", tuple(str(skill) for skill in skills))
    if not selected:
        return 0
    skill = skills[selected - 1]
    print(f"\nScanning {skill}. No files are uploaded or skill scripts executed.")
    print("A rejected or failed scan removes any existing approval signature.")
    try:
        findings = scan_skill(skill)
    except ScanError:
        remove_signature(skill)
        raise
    for finding in findings:
        print(f"[{finding.severity}] {printable(finding.path)}:{finding.line}: {printable(finding.description)}")
    if scan_exceeds_threshold(findings, "HIGH"):
        remove_signature(skill)
        raise SetupError("Scan found HIGH/CRITICAL findings. Existing approval removed; review before signing.")
    print("No HIGH/CRITICAL findings. This heuristic scan is not a safety guarantee.")
    choice = _choose("Local signing method", (
        "Use an existing private key",
        "Use an existing CA-issued certificate and private key",
        "Create and trust a personal local key",
        "Use Sigstore (online identity login / transparency log)",
    ))
    if not choice:
        return 0
    if choice in (1, 3) and policy.require_ca_issued:
        raise SetupError("Policy requires CA-issued certificates or Sigstore. Raw-key signing is not offered under this policy.")
    method = {1: "key", 2: "certificate", 3: "key", 4: "sigstore"}[choice]
    private = certificate = None
    chain = None
    if choice == 1:
        matches = _existing_private_keys(policy)
        if len(matches) == 1:
            signer_name, private = matches[0]
            print(f"Using the matching private key for trusted signer {signer_name}: {private}")
        elif len(matches) > 1:
            selected = _choose(
                "Matching trusted private keys",
                tuple(f"{name}: {path}" for name, path in matches),
            )
            if not selected:
                return 0
            _, private = matches[selected - 1]
        else:
            private = _path("Private-key PEM path (not its contents)")
    elif choice == 2:
        private = _path("Private-key PEM path (not its contents)")
    if private is not None:
        if private.is_relative_to(project_chain(project)[-1]) or private.is_relative_to(skill):
            raise SetupError("Move the private key outside the project and skill folder before signing.")
    if choice == 2:
        certificate = _path("Signing certificate PEM path")
        chain = [_path("CA chain PEM bundle path")]
    print(f"\nApprove the entire folder: {skill}")
    print("Signing replaces its existing approval signature. It does not make unsafe instructions safe.")
    if choice == 4:
        print("Sigstore requires online authentication and publishes signing metadata to a transparency log.")
    _confirm("Have you reviewed these files and want to sign them?", False)
    if choice == 3:
        private = _personal_key(project, skill)
        policy = policies.load_policy(project=project)
    signature = sign_skill(skill, method=method, private_key=private,
                           signing_certificate=certificate, certificate_chain=chain)
    print(f"Signed: {signature}")
    result = verify_skill(skill, policy, use_cache=False)
    _print_result(result)
    if not result.ok:
        print("Signed, but NOT approved by your current policy. No signer was automatically trusted.", file=sys.stderr)
        return 1
    print("Signature verified against your current policy.")
    return 0


# --- start screen -------------------------------------------------------------------

_AGENT_LINES = {
    state.BLOCKING: ("ok", "protected"),
    state.WATCHING: ("warn", "watching only, does not block yet"),
    state.OUTDATED: ("warn", "protection needs an update"),
    state.PROJECT_ONLY: ("warn", "protected in this project only"),
    state.SWITCHED_OFF: ("bad", "this project switches protection off"),
    state.UNPROTECTED: ("bad", "not protected"),
}


def _names(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def _short(path: object) -> str:
    text = str(path)
    home = os.path.expanduser("~")
    return printable("~" + text[len(home):] if text.startswith(home + os.sep) else text)


def _show(now: state.Status) -> None:
    ui.heading("Skillseal", "home folder" if now.project == Path.home().resolve() else _short(now.project))
    ui.console().print()
    if now.error:
        ui.line("bad", "Your approval settings cannot be used, so protected agents block everything.")
        ui.say("    " + printable(now.error), "dim")
        return
    if not now.configured:
        ui.say("  Skills are instructions your AI agent follows. Skillseal makes sure it only")
        ui.say("  uses the ones you approved, exactly as you approved them.")
        ui.console().print()
        found = [a.label for a in now.agents]
        ui.line("warn", "Not set up yet." + (f" Found on this computer: {_names(found)}." if found else ""))
        return
    width = max((len(a.label) for a in now.agents), default=0)
    for agent in now.agents:
        kind, text = _AGENT_LINES[agent.state]
        ui.line(kind, f"{agent.label:{width}}  {text}", "managed by your organization" if agent.managed else "")
    if not now.agents:
        ui.line("warn", "No AI agent found on this computer.")
    waiting = len(now.waiting)
    if waiting:
        ui.line("warn", f"{waiting} of {_count(len(now.skills), 'skill')} {'needs' if waiting == 1 else 'need'} your approval")
    elif now.skills:
        ui.line("ok", f"{_count(len(now.skills), 'skill')} approved")
    else:
        ui.line("ok", "No skills found here, so nothing to approve")
    servers = len(now.waiting_servers)
    if servers:
        ui.line("warn", f"{servers} of {_count(len(now.servers), 'MCP server')} {'needs' if servers == 1 else 'need'} your approval")
    elif now.servers and now.policy.check_mcp_servers:
        ui.line("ok", f"{_count(len(now.servers), 'MCP server')} approved")
    elif now.servers:
        ui.line("warn", f"{_count(len(now.servers), 'MCP server')} found, not checked yet", "MCP servers give your agent tools")


def _all_set(now: state.Status) -> str:
    return "Everything is set." if now.next == "nothing" else ""


Action = tuple[ui.Option, Callable[[state.Status], object]]


def _actions(now: state.Status) -> list[Action]:
    """What can be done now, most useful first."""
    items: list[Action] = []
    if now.error:
        return [(ui.Option("Show what is wrong", "recommended"), _explain_policy), (ui.Option("More..."), _more)]
    if not now.configured:
        return [(ui.Option("Set up Skillseal", "recommended, about a minute"), _set_up),
                (ui.Option("See how it works", "a safe demonstration"), lambda _: main(["demo"])),
                (ui.Option("More..."), _more)]
    off = [a for a in now.agents if a.state == state.SWITCHED_OFF]
    if off:
        items.append((ui.Option("See why protection is off in this project"), _explain_project))
    open_agents = [a.label for a in now.agents if not a.protected and a.state != state.SWITCHED_OFF]
    if open_agents or not now.agents:
        items.append((ui.Option(f"Protect {_names(open_agents)}" if open_agents else "Choose an agent to protect"), _protect))
    if now.waiting:
        items.append((ui.Option(f"Review {_count(len(now.waiting), 'skill')}"), _review))
    if now.waiting_servers:
        items.append((ui.Option(f"Review {_count(len(now.waiting_servers), 'MCP server')}"), _review_servers))
    if now.next == "check-mcp":
        items.append((ui.Option("Check MCP servers too", "you approve them one by one"), _check_servers))
    if not now.waiting and not now.waiting_servers and now.policy.mode != "enforce" and any(a.protected for a in now.agents) and not now.managed:
        items.append((ui.Option("Turn on blocking", "anything unapproved then stops your agent"), _turn_on))
    if items:
        first, action = items[0]
        items[0] = (ui.Option(first.label, "recommended" + (f", {first.hint}" if first.hint else "")), action)
    elif now.next == "nothing":
        items.append((ui.Option("Test the protection", "tries an unapproved skill on every agent"), _test))
    items.append((ui.Option("More..."), _more))
    return items


def run_menu(plain: bool = False) -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("The menu needs an interactive terminal. Use skillseal --help for scriptable commands.", file=sys.stderr)
        return 2
    ui.plain = plain
    ui.prepare()
    project = Path.cwd()
    while True:
        ui.clear()
        now = state.collect(project)
        _show(now)
        items = _actions(now)
        picked = ui.select(_all_set(now), [option for option, _ in items], back="Quit")
        if picked is None:
            return 0
        result = _run(items[picked][1], now)
        if isinstance(result, Path):
            project = result


def _run(action: Callable[[state.Status], object], now: state.Status) -> object:
    """Run one action. Problems are shown, then the start screen returns."""
    try:
        result = action(now)
    except (OSError, ValueError, SignError, ScanError) as exc:
        ui.console().print()
        ui.line("bad", printable(exc))
        result = None
    if result is not _BACK:
        ui.pause()
    return result


_BACK = object()  # the user chose "back": nothing to read, so do not pause


# --- set up ---------------------------------------------------------------------------

def _pick_agents(now: state.Status) -> list[str] | None:
    names = list(state.LABELS)
    present = {names.index(a.name) for a in now.agents}
    chosen = ui.checklist("Which agents do you use?", list(state.LABELS.values()), present)
    return None if chosen is None else [names[i] for i in sorted(chosen)]


def _set_up(now: state.Status) -> object:
    who = ui.select("Who decides which skills are safe?", [
        ui.Option("I do", "just me, on this computer"),
        ui.Option("My team, and I received a setup file", "skillseal-team.zip"),
        ui.Option("My team, and I manage the approvals", "uses a GitHub repository"),
    ])
    if who is None:
        return _BACK
    if who == 2:
        ui.say("This prepares a repository that checks and approves skills for your team.")
        return main(["setup", "organization", "--project", str(_project())])
    agents = [a.name for a in now.agents]
    if not agents:
        picked = _pick_agents(now)
        if picked is None:
            return _BACK
        agents = picked
    if who == 1:
        return _join(now, agents)
    if now.managed:
        raise SetupError("Your organization manages Skillseal on this computer. Ask your administrator.")

    labels = _names([state.LABELS[a] for a in agents])
    files, private = _key_files(now.project)
    ui.heading("This is what will happen")
    ui.line("", "Create your personal approval key", f"in {_short(private.parent.parent)}, outside your projects")
    ui.line("", f"Add a check to {labels}", "your other settings stay as they are")
    ui.line("", "Start in watch-only mode, so nothing is blocked until you say so")
    question = ui.select("Continue?", [ui.Option("Yes, set it up"), ui.Option("Choose other agents")], back="No, go back")
    if question is None:
        return _BACK
    if question == 1:
        picked = _pick_agents(now)
        if picked is None:
            return _BACK
        agents = picked
    private.parent.mkdir(parents=True, mode=0o700)
    _install(agents, files)
    _report(agents, now.project)
    return None


def _join(now: state.Status, agents: list[str]) -> object:
    candidates = [p for folder in (now.project, Path.home() / "Downloads", Path.home() / "Desktop")
                  for p in sorted(folder.glob("skillseal-team*.zip")) if p.is_file()]
    bundle = None
    if candidates:
        picked = ui.select("Use this setup file?", [ui.Option(_short(p)) for p in candidates] + [ui.Option("Another file...")])
        if picked is None:
            return _BACK
        bundle = candidates[picked] if picked < len(candidates) else None
    bundle = bundle or _path("Path to the setup file (you can drag it into this window)")
    result = join_team(bundle, agents[0], _exe(), False, now.project)
    _install(agents[1:], {})
    _report(agents, now.project)
    return result


def _exe() -> str:
    exe = _default_exe()
    if exe == "skillseal":
        raise SetupError("Skillseal cannot find its own program. Open a new terminal window and try again.")
    return exe


def _install(agents: list[str], files: dict[Path, bytes]) -> None:
    """Write everything in one step: if one file fails, none of them change."""
    exe = _exe()
    plan: dict[Path, bytes] = dict(files)
    for agent in agents:
        plan.update(_hook_plan(agent, exe))
    _apply(plan)


def _protect(now: state.Status) -> object:
    agents = [a.name for a in now.agents if not a.protected and a.state != state.SWITCHED_OFF]
    if not agents:
        picked = _pick_agents(now)
        if picked is None:
            return _BACK
        agents = picked
    labels = _names([state.LABELS[a] for a in agents])
    if not ui.confirm(f"Add the Skillseal check to {labels}? Your other settings stay as they are.", "Yes, protect", default=True):
        return _BACK
    _install(agents, {})
    _report(agents, now.project)
    return None


def _report(agents: list[str], project: Path) -> bool:
    """Prove that the hooks work, in one line per agent."""
    ui.heading("Testing with an unapproved skill")
    good = True
    checks = diagnose(agents, project, explicit=True)
    for agent in agents:
        mine = [c for c in checks if c.title.startswith(f"{agent}:")]
        problems = [c for c in mine if c.level == FAIL]
        good = good and not problems
        if problems:
            ui.line("bad", f"{state.LABELS[agent]}: {printable(problems[0].title.partition(': ')[2])}")
            ui.say("    " + printable(problems[0].detail), "dim")
        elif any("does not block" in c.title for c in mine):
            ui.line("ok", f"{state.LABELS[agent]} notices it", "blocking is still off")
        else:
            ui.line("ok", f"{state.LABELS[agent]} blocks it")
    for check in checks:
        if check.level == FAIL and not check.title.startswith(tuple(f"{a}:" for a in agents)):
            good = False
            ui.line("bad", printable(check.title), printable(check.detail))
    if good:
        ui.console().print()
        ui.say("Close and reopen your agents once, so they load the check.")
        if "codex" in agents:
            ui.say("Codex: type /hooks and approve Skillseal.")
    return good


# --- review ------------------------------------------------------------------------------

def _review(now: state.Status) -> object:
    waiting = sorted(now.waiting, key=lambda r: (not state.in_project(r.path, now.project), r.path.casefold()))
    ui.say(f"Checking {_count(len(waiting), 'skill')} on this computer. Nothing is uploaded or run.", "dim")
    reviews = [look_at(result) for result in waiting]
    clean = [r for r in reviews if r.can_approve and not r.warnings]
    can_sign = _can_approve(now)
    if can_sign and len(clean) > 1:
        ui.heading(f"{len(clean)} of {len(reviews)} skills have no warnings")
        for review in clean[:15]:
            ui.line("", printable(review.name), _short(review.path))
        if len(clean) > 15:
            ui.line("", f"and {len(clean) - 15} more")
        ui.say("No warnings does not mean safe. Only approve skills from a source you trust.", "dim")
        picked = ui.select("How do you want to review?", [
            ui.Option("One by one", "recommended"),
            ui.Option(f"Approve these {len(clean)} together", "I know where they come from"),
        ])
        if picked is None:
            return _BACK
        if picked == 1:
            key = _approval_key(now)
            for review in clean:
                _approve(review, key, now.project)
            reviews = [r for r in reviews if r not in clean]
    note = ""
    for number, review in enumerate(reviews, start=1):
        done = _review_one(review, f"Skill {number} of {len(reviews)}", now, can_sign, note)
        note = done or ""
        if done is None:
            break
    left = len(state.collect(now.project).waiting)
    ui.clear()
    ui.console().print()
    if note:
        ui.line("ok", printable(note))
    ui.line("warn" if left else "ok", f"{_count(left, 'skill')} still to review" if left else "No skills left to review")
    return None


def _review_one(review: Review, title: str, now: state.Status, can_sign: bool, note: str = "") -> str | None:
    """Show one skill until it is dealt with. Returns what was done, or None to stop."""
    has_read = False
    while True:
        ui.clear()
        if note:
            ui.console().print()
            ui.line("ok", printable(note))
        ui.heading(printable(review.name), title)
        if review.description:
            ui.say("  " + printable(review.description, 300))
        ui.say(f"  {_short(review.path)}  ({_count(len(review.files), 'file')})", "dim")
        ui.console().print()
        ui.line("warn", printable(review.why, 300))
        if review.problem:
            ui.line("bad", printable(review.problem, 300))
        for text, places in review.summary():
            ui.line("bad" if text.severe else "warn", text.text, places)
        if review.notes:
            ui.line("", f"{_count(review.notes, 'smaller remark')}", "run skillseal scan to see all")
        if review.can_approve and not review.warnings:
            ui.line("ok", "No warnings found", "still read it: a check cannot know what you want")
        options = [ui.Option("Read the files")]
        if review.can_approve and can_sign:
            options.append(ui.Option("Approve", "this exact version"))
        elif review.can_approve:
            ui.line("", "Your team approves skills. Ask them, or approve it for this computer only.")
            options.append(ui.Option("Approve for this computer only", "creates a personal approval key"))
        else:
            ui.line("", "Skillseal will not approve this. Remove it, or ask its maker for a fixed version.")
        options += [ui.Option("Skip for now"), ui.Option("Remove this skill", "moves it to a safe place")]
        # Reading comes first; after that, approving is the likely next step.
        ready = has_read and review.can_approve and not review.warnings
        picked = ui.select("", options, default=1 if ready else 0, back="Stop reviewing")
        if picked is None:
            return None
        label = options[picked].label
        if label == "Skip for now":
            return ""
        if label == "Remove this skill":
            if not ui.confirm(f"Take {printable(review.name)} away from your agents?", "Yes, remove it"):
                continue
            moved = _put_aside(review.path)
            return f"Removed {review.name}. It is now in {_short(moved)}"
        if label == "Read the files":
            _read(review)
            has_read, note = True, ""
            continue
        if review.replaces_signature:
            ui.say(f"This replaces the signature that came with the skill ({SIGNATURE_FILE}).")
        if review.warnings and not ui.confirm("Approve it despite the warnings above?", "Yes, I have read the files"):
            continue
        try:
            _approve(review, _approval_key(now), now.project)
        except (OSError, ValueError, SignError) as exc:
            ui.line("bad", printable(exc))
            ui.pause()
            return ""
        return f"Approved {review.name}"


def _read(review: Review) -> None:
    position = 0
    while True:
        picked = ui.select("Which file?", [ui.Option(printable(f)) for f in review.files], position)
        if picked is None:
            return
        position = min(picked + 1, len(review.files) - 1)
        ui.read_lines(printable(review.files[picked]), review.text(review.files[picked]))


def _check_servers(now: state.Status) -> object:
    ui.say("An MCP server gives your agent tools. It is a program on this computer or a service on")
    ui.say("the internet. Skillseal will ask you to approve each one, and again when it changes.")
    if now.policy.mode == "enforce":
        ui.line("warn", "Blocking is on, so your agents stop until you have approved or removed them.")
    if not ui.confirm("Check MCP servers from now on?", "Yes, check them", default=True):
        return _BACK
    mcp.set_checking(True)
    return _review_servers(state.collect(now.project)) if now.servers else None


def _ignore_servers(now: state.Status) -> object:
    if not ui.confirm("Stop checking MCP servers? Your agents can then use any MCP server.", "Yes, stop checking"):
        return _BACK
    mcp.set_checking(False)
    ui.line("warn", "MCP servers are no longer checked. Your approvals are kept.")
    return None


def _review_servers(now: state.Status) -> object:
    waiting = sorted(now.waiting_servers, key=lambda c: (c.server.kind != mcp.PROJECT, c.server.name.casefold()))
    note = ""
    for number, checked in enumerate(waiting, start=1):
        done = _review_server(checked, f"MCP server {number} of {len(waiting)}", now, note)
        note = done or ""
        if done is None:
            break
    left = len(state.collect(now.project).waiting_servers)
    ui.clear()
    ui.console().print()
    if note:
        ui.line("ok", printable(note))
    ui.line("warn" if left else "ok", f"{_count(left, 'MCP server')} still to review" if left else "No MCP servers left to review")
    return None


def _review_server(checked: mcp.Checked, title: str, now: state.Status, note: str = "") -> str | None:
    """Show one MCP server until it is dealt with. Returns what was done, or None to stop."""
    server = checked.server
    found = mcp.warnings(server)
    while True:
        ui.clear()
        if note:
            ui.console().print()
            ui.line("ok", printable(note))
        ui.heading(printable(server.name), title)
        for label, value in mcp.details(server) if not server.problem else ():
            ui.say(f"  {label}: {value}")
        labels = [state.LABELS.get(a, a) for a in server.agents]
        ui.say(f"  Used by {_names(labels)}, from {_short(server.source)}", "dim")
        ui.console().print()
        ui.line("warn", printable(checked.why, 600))
        for warning in found:
            ui.line("bad" if warning.severity != "MEDIUM" else "warn", warning.text, printable(warning.place))
        options = []
        if server.problem or mcp.refused(found):
            ui.line("", "Skillseal will not approve this.")
        elif now.managed:
            ui.line("", "Your organization decides which MCP servers are approved. Ask your administrator.")
        else:
            if not found:
                ui.line("ok", "No warnings found", "Skillseal does not look at what the server does")
            options.append(ui.Option("Approve", "exactly this, on this computer"))
        options += [ui.Option("Skip for now"), ui.Option("How do I remove it?")]
        picked = ui.select("", options, default=next(i for i, o in enumerate(options) if o.label == "Skip for now"), back="Stop reviewing")
        if picked is None:
            return None
        label = options[picked].label
        if label == "Skip for now":
            return ""
        if label == "How do I remove it?":
            ui.say(printable(mcp.how_to_remove(server)))
            ui.pause()
            continue
        if found and not ui.confirm("Approve it despite the warnings above?", "Yes, I trust its maker"):
            continue
        try:
            mcp.approve(checked)
        except (OSError, ValueError) as exc:
            ui.line("bad", printable(exc))
            ui.pause()
            return ""
        return f"Approved {server.name}"


def _put_aside(skill: Path) -> Path:
    """Move a skill out of reach of every agent. Nothing is deleted."""
    target = Path.home() / ".skillseal" / "removed" / f"{skill.name}-{uuid.uuid4().hex[:8]}"
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if skill.is_symlink():
        os.symlink(os.path.realpath(skill), target, target_is_directory=True)
        skill.unlink()  # only the link: the folder it points to belongs to something else
    else:
        shutil.move(skill, target)
    return target


def _can_approve(now: state.Status) -> bool:
    return not now.managed and not now.policy.require_ca_issued and bool(_existing_private_keys(now.policy))


def _approval_key(now: state.Status) -> Path:
    keys = _existing_private_keys(policies.load_policy(project=now.project))
    if not keys:
        if now.managed or now.policy.require_ca_issued:
            raise SetupError("Your organization decides which skills are approved. Ask your administrator.")
        return _personal_key(now.project)
    if len(keys) == 1:
        return keys[0][1]
    picked = ui.select("Which key do you want to approve with?", [ui.Option(printable(n), _short(p)) for n, p in keys])
    if picked is None:
        raise SetupError("Cancelled. Nothing was approved.")
    return keys[picked][1]


def _approve(review: Review, key: Path, project: Path) -> None:
    skill = review.path
    if key.is_relative_to(project_chain(project)[-1]) or key.is_relative_to(skill.resolve()):
        raise SetupError("Your approval key is inside the project. Move it outside before approving.")
    if content_digest(skill) != review.digest:
        raise SetupError(f"{review.name} changed while you were reviewing it. Review it again.")
    sign_skill(skill, method="key", private_key=key)
    result: Result = verify_skill(skill, policies.load_policy(project=project), use_cache=False)
    if not result.ok:
        raise SetupError(f"{review.name} was signed but is still not approved: {'; '.join(result.reasons[:2])}")
    ui.line("ok", f"Approved {printable(review.name)}")


# --- blocking and explanations ----------------------------------------------------------------

def _set_mode(mode: str) -> None:
    if policies.system_policy_path().exists():
        raise SetupError("Your organization manages this setting. Ask your administrator.")
    target = policies.user_policy_path().expanduser().absolute()
    raw = json.loads(target.read_text(encoding="utf-8"))
    raw["mode"] = mode
    if mode == "enforce":
        raw.setdefault("check_mcp_servers", True)  # the question names MCP servers too
    _apply({target: _json(raw)})


def _turn_on(now: state.Status) -> object:
    ui.say("From now on, your agents stop working as soon as they find a skill or MCP server you")
    ui.say("did not approve. This applies to every project on this computer. Run skillseal in that")
    ui.say("project to approve it, or turn blocking off again under More.")
    if now.waiting:
        ui.console().print()
        ui.line("warn", f"{_count(len(now.waiting), 'skill')} found here still need approval, so your agents stop right away.")
    servers = sum(not c.ok for c in now.servers)
    if servers:
        ui.line("warn", f"{_count(servers, 'MCP server')} found here still need approval too.")
    if not ui.confirm("Turn on blocking?", "Yes, turn it on", default=not now.waiting and not servers):
        return _BACK
    _set_mode("enforce")
    _report([a.name for a in now.agents if a.protected], now.project)
    return None


def _turn_off(now: state.Status) -> object:
    if not ui.confirm("Turn blocking off? Your agents can then use skills you did not approve.", "Yes, only watch"):
        return _BACK
    _set_mode("audit")
    ui.line("warn", "Blocking is off. Skillseal only keeps a log.")
    return None


def _test(now: state.Status) -> object:
    _report([a.name for a in now.agents if a.state != state.UNPROTECTED], now.project)
    return None


def _explain_policy(now: state.Status) -> object:
    ui.heading("What is wrong")
    ui.say(printable(now.error))
    ui.console().print()
    ui.say(f"Your settings file: {_short(policies.user_policy_path())}")
    backups = sorted(policies.user_policy_path().parent.glob("policy.json.backup-*"), key=lambda p: p.stat().st_mtime)
    if backups:
        ui.say(f"Most recent backup: {_short(backups[-1])}")
    return None


def _explain_project(now: state.Status) -> object:
    ui.heading("This project switches protection off")
    for reason in dict.fromkeys(r for a in now.agents for r in a.problems):
        ui.line("bad", printable(reason))
    ui.console().print()
    ui.say("If you did not do this yourself, be careful: do not use an AI agent in this")
    ui.say("project until you trust its maker. To fix it, remove those lines from the file.")
    return None


def _remove(now: state.Status) -> object:
    from .install import uninstall

    guarded = [a for a in now.agents if a.state not in (state.UNPROTECTED, state.PROJECT_ONLY) and not a.managed]
    if not guarded:
        ui.say("No agent is protected by your own settings.")
        return None
    picked = ui.select("Remove protection from which agent?", [ui.Option(a.label) for a in guarded])
    if picked is None:
        return _BACK
    agent = guarded[picked]
    if not ui.confirm(f"{agent.label} can then use any skill. Continue?", "Yes, remove it"):
        return _BACK
    uninstall(agent.name, "user", now.project)
    ui.line("warn", f"{agent.label} is no longer protected. Your approvals and key are kept.")
    return None


def _change_project(_: state.Status) -> object:
    return _path("Project folder (you can drag it into this window)")


def _add_agent(now: state.Status) -> object:
    picked = _pick_agents(now)
    if picked is None:
        return _BACK
    _install(picked, {})
    _report(picked, now.project)
    return None


def _command_help(_: state.Status) -> object:
    from .cli import build_parser

    build_parser().print_help()
    print("\nCheck before an agent starts: skillseal run --agent copilot -- copilot")
    print("An approval says you trust a skill. It does not prove that the skill is safe.")
    return None


def _more(now: state.Status) -> object:
    items: list[Action] = [(ui.Option("Open another project"), _change_project)]
    if now.configured and not now.error:
        items += [
            (ui.Option("Test the protection", "tries an unapproved skill on every agent"), _test),
            (ui.Option("List all skills, MCP servers and trusted approvers"), lambda s: main(["check", "--cwd", str(s.project)])),
            (ui.Option("Protect more agents"), _add_agent),
        ]
        if now.policy.mode == "enforce" and not now.managed:
            items.append((ui.Option("Turn blocking off", "watch only"), _turn_off))
        elif not now.managed and any(a.protected for a in now.agents):
            items.append((ui.Option("Turn on blocking"), _turn_on))
        if not now.managed:
            items.append((ui.Option("Stop checking MCP servers"), _ignore_servers) if now.policy.check_mcp_servers
                         else (ui.Option("Check MCP servers too"), _check_servers))
        items += [
            (ui.Option("Remove protection from an agent"), _remove),
            (ui.Option("Approve with a certificate, Sigstore or another key"), lambda s: _sign_local(s.project)),
        ]
    items += [
        (ui.Option("Prepare team approvals on GitHub"),
         lambda s: main(["setup", "organization", "--project", str(s.project)])),
        (ui.Option("Demonstration"), lambda _: main(["demo"])),
        (ui.Option("Commands for the terminal"), _command_help),
    ]
    picked = ui.select("More", [option for option, _ in items])
    return _BACK if picked is None else items[picked][1](now)
