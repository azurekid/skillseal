"""One request, one answer: the interface that editor extensions use.

`skillseal editor` reads a JSON object from stdin and prints a JSON object. It offers what
the start screen offers, through the same functions, so an editor cannot approve what the
start screen would refuse. The editor must ask the user before every action that changes
something. `read` lists the files the user opened, `accepted` the rules of the warnings the user
accepted one by one, and `create_key` that the user wants a personal key. Without them, nothing is approved.
"""

from __future__ import annotations

import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

from . import __version__, mcp, menu, status as state
from .cleanup import remove_everything
from .doctor import FAIL, diagnose
from .review import PLAIN, RISKS, UNKNOWN_RISK, Review, look_at, remember
from .scan import ScanError
from .setup import SetupError, _apply
from .sign import SignError
from .text import printable

PROTOCOL = 1


def _review(review: Review, project: Path) -> dict:
    findings, texts = [], {}
    for finding in review.warnings:
        name = review.place(finding)
        lines = texts.setdefault(name, review.text(name))
        findings.append({"file": name, "line": finding.line, "severity": finding.severity, "rule": finding.rule,
                         "text": PLAIN.get(finding.rule, printable(finding.description, 200)),
                         "risk": RISKS.get(finding.rule, UNKNOWN_RISK),
                         "code": lines[finding.line - 1].strip()[:300] if 0 < finding.line <= len(lines) else ""})
    return {
        "path": str(review.path), "name": printable(review.name), "description": printable(review.description, 300),
        "why": printable(review.why, 300), "problem": printable(review.problem, 300) or None, "digest": review.digest,
        "files": review.files, "must_read": review.must_read, "abilities": review.abilities, "declined": bool(review.declined),
        "findings": findings, "can_approve": review.can_approve,
        "replaces_signature": review.replaces_signature, "in_project": state.in_project(str(review.path), project),
    }


def _approver(now: state.Status) -> str:
    """Who can approve here: you, your team (you may add your own key) or only your organization."""
    if now.error or not now.configured:
        return "nobody"
    if menu._can_approve(now):
        return "you"
    return "organization" if menu._only_organization(now) else "team"


def _status(now: state.Status, _: dict) -> dict:
    return {**now.to_dict(), "approver": _approver(now)}


def _server(checked: mcp.Checked, now: state.Status) -> dict:
    server = checked.server
    found = mcp.warnings(server)
    return {
        "name": printable(server.name), "source": str(server.source), "line": mcp.line_of(server), "kind": server.kind,
        "agents": [state.LABELS.get(a, a) for a in server.agents], "why": printable(checked.why, 600),
        "summary": mcp.summary(server), "status": checked.status, "digest": checked.digest,
        "details": [{"label": label, "value": value} for label, value in mcp.details(server)] if not server.problem else [],
        "findings": [{"severity": w.severity, "rule": w.rule, "text": w.text, "risk": mcp.RISKS.get(w.rule) or RISKS.get(w.rule, UNKNOWN_RISK), "place": printable(w.place)} for w in found],
        "can_approve": not server.problem and not mcp.refused(found) and not now.managed,
        "remove": printable(mcp.how_to_remove(server)),
    }


def _reviews(now: state.Status, _: dict) -> dict:
    return {"reviews": [_review(look_at(r), now.project) for r in now.waiting],
            "servers": [_server(c, now) for c in now.waiting_servers]}


def _agents(request: dict) -> list[str]:
    agents = request.get("agents")
    if not isinstance(agents, list) or not agents or any(a not in state.LABELS for a in agents):
        raise SetupError(f"Choose one or more agents: {', '.join(state.LABELS)}")
    return list(dict.fromkeys(agents))


def _waiting(now: state.Status, request: dict) -> Review:
    """Only skills that Skillseal found itself; never an arbitrary folder."""
    for result in now.waiting:
        if result.path == request.get("path"):
            return look_at(result)
    raise SetupError("This skill is no longer waiting for approval.")


def _setup(now: state.Status, request: dict) -> dict:
    agents = _agents(request)
    if now.managed:
        raise SetupError("Your organization manages Skillseal on this computer. Ask your administrator.")
    if now.error:
        raise SetupError(now.error)
    if now.configured:
        raise SetupError("Skillseal is already set up on this computer.")
    files, private = menu._key_files(now.project)
    private.parent.mkdir(parents=True, mode=0o700)
    menu._install(agents, files)
    return _check(agents, now.project)


def _protect(now: state.Status, request: dict) -> dict:
    if not now.configured or now.error:
        raise SetupError(now.error or "Set up Skillseal first.")
    agents = _agents(request)
    menu._install(agents, {})
    return _check(agents, now.project)


def _strings(request: dict, name: str) -> set[str]:
    value = request.get(name)
    return {v for v in value if isinstance(v, str)} if isinstance(value, list) else set()


def _approve(now: state.Status, request: dict) -> dict:
    review = _waiting(now, request)
    if review.digest != request.get("digest") or not review.digest:
        raise SetupError(f"{review.name} changed while you were reviewing it. Review it again.")
    if not review.can_approve:
        raise SetupError(review.problem or "Skillseal will not approve this skill: it has serious warnings.")
    not_ready = review.not_ready(_strings(request, "read"), _strings(request, "accepted"))
    if not_ready:
        raise SetupError(not_ready)
    approver = _approver(now)
    if approver in ("nobody", "organization"):
        raise SetupError("Your organization decides which skills are approved. Ask your administrator."
                         if approver == "organization" else now.error or "Set up Skillseal first.")
    if approver == "team":
        if request.get("create_key") is not True:
            raise SetupError("Your team approves skills. Ask them, or create a personal approval key.")
        files, key = menu._key_files(now.project, review.path)
        key.parent.mkdir(parents=True, mode=0o700)
        _apply(files)
    else:
        keys = menu._existing_private_keys(now.policy)
        if len(keys) > 1:
            raise SetupError("You have more than one approval key. Run skillseal in a terminal to choose one.")
        key = keys[0][1]
    menu._approve(review, key, now.project)
    return {}


def _approve_server(now: state.Status, request: dict) -> dict:
    checked = next((c for c in now.waiting_servers if c.digest and c.digest == request.get("digest")), None)
    if checked is None:
        raise SetupError("This MCP server changed or is no longer waiting for approval. Review it again.")
    if {w.rule for w in mcp.warnings(checked.server)} - _strings(request, "accepted"):
        raise SetupError("This MCP server has warnings. Answer each of them before approving.")
    mcp.approve(checked)  # refuses serious warnings, changes and managed computers
    return {}


def _servers(now: state.Status, request: dict) -> dict:
    if not isinstance(request.get("on"), bool):
        raise SetupError("Say whether MCP servers must be checked: true or false.")
    mcp.set_checking(request["on"])
    return {}


def _decline(now: state.Status, request: dict) -> dict:
    return {"moved_to": str(menu._decline(_waiting(now, request)))}


def _blocking(now: state.Status, request: dict) -> dict:
    if not isinstance(request.get("on"), bool):
        raise SetupError("Say whether blocking must be on: true or false.")
    if not now.configured or now.error:
        raise SetupError(now.error or "Set up Skillseal first.")
    menu._set_mode("enforce" if request["on"] else "audit")
    return _check([a.name for a in now.agents if a.protected], now.project) if request["on"] else {}


def _test(now: state.Status, _: dict) -> dict:
    return _check([a.name for a in now.agents if a.state != state.UNPROTECTED], now.project)


def _check(agents: list[str], project: Path) -> dict:
    """Prove that the hooks work, per agent."""
    checks = diagnose(agents, project, explicit=True)
    tests, titles = [], tuple(f"{a}:" for a in agents)
    for agent in agents:
        mine = [c for c in checks if c.title.startswith(f"{agent}:")]
        failed = next((c for c in mine if c.level == FAIL), None)
        result = "failed" if failed else "notices" if any("does not block" in c.title for c in mine) else "blocks"
        tests.append({"agent": agent, "label": state.LABELS[agent], "result": result,
                      "detail": printable(f"{failed.title.partition(': ')[2]}. {failed.detail}") if failed else ""})
    problems = [printable(f"{c.title}: {c.detail}") for c in checks if c.level == FAIL and not c.title.startswith(titles)]
    return {"tests": tests, "problems": problems}


ACTIONS = {"status": _status, "reviews": _reviews, "setup": _setup, "protect": _protect, "approve": _approve,
           "approve-server": _approve_server, "check-servers": _servers, "decline": _decline, "blocking": _blocking, "test": _test}


def answer(request: object) -> dict:
    if isinstance(request, dict) and request.get("action") == "uninstall":
        return remove_everything()  # without a status: it must also work when settings are broken
    if not isinstance(request, dict) or request.get("action") not in ACTIONS:
        raise SetupError(f"Unknown action. Choose one of: {', '.join([*ACTIONS, 'uninstall'])}")
    project = Path(str(request.get("project") or ""))
    if not project.is_absolute() or not project.is_dir():
        raise SetupError("The project must be the full path of a folder.")
    return ACTIONS[request["action"]](state.collect(project), request)


def run() -> int:
    """Always one JSON object on stdout; exit 1 when the request was refused."""
    base = {"protocol": PROTOCOL, "version": __version__}
    with redirect_stdout(sys.stderr):  # messages for people must not end up in the JSON
        try:
            result = {**base, "ok": True, **answer(json.loads(sys.stdin.buffer.read().decode("utf-8")))}
        except (OSError, ValueError, SignError, ScanError) as exc:
            result = {**base, "ok": False, "message": printable(exc, 1000)}
    print(json.dumps(result))  # ASCII only, whatever the code page of the console is
    return 0 if result["ok"] else 1
