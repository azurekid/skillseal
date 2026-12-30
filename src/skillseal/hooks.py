"""Runtime enforcement through each agent's hook system.

Rule enforced everywhere: while any skill the agent can load is unsigned,
tampered or signed by an untrusted signer, or any MCP server it can start is not
approved (if the policy checks those), no tool call may run (and in
Claude Code no prompt or slash command expands either). This holds even for
agents that inject skills without a tool call (Copilot, Codex, OpenClaw).

Every hook command is wrapped so that a crash or a missing skillseal binary
also blocks (exit 2) instead of silently allowing the action. The hook also
ends itself before the agent's own timeout, because some agents (Copilot)
allow the call when a hook times out.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

from .cache import cache_path
from .discover import discover, session_dirs, touched_dirs
from .mcp import Checked, check_all
from .policy import Policy, inside_project, load_policy
from .text import printable
from .verify import Result, verify_skill

# Seconds before the hook decides by itself; must stay below install.TIMEOUT.
DEADLINE = 45
MAX_AUDIT_BYTES = 5 * 1024 * 1024

BLOCKING_EVENTS = {
    "claude": {"PreToolUse", "UserPromptSubmit", "UserPromptExpansion"},
    "codex": {"PreToolUse"},
    "copilot": {"preToolUse", "PreToolUse"},
    "gemini": {"BeforeTool"},
    "opencode": {"tool.execute.before"},
    "openclaw": {"before_tool_call"},
}


def check(agent: str, cwd: Path, policy: Policy, also: list[Path] | None = None,
          use_cache: bool = True) -> list[Result]:
    skills = discover([agent], cwd, policy.skill_roots, also)
    return [r for r in (verify_skill(s, policy, use_cache) for s in skills) if not r.ok]


def explain(failures: list[Result], servers: list[Checked] | None = None, limit: int = 8) -> str:
    lines = []
    if failures:
        n = len(failures)
        lines.append(f"skillseal: {n} skill{'s' if n != 1 else ''} not approved (unsigned, changed, revoked or untrusted signer):")
        for r in failures[:limit]:
            why = r.reasons[0] if r.reasons else r.status
            lines.append(f"  - {printable(r.path, 300)}: {r.status}: {printable(why, 300)}")
        if n > limit:
            lines.append(f"  ... and {n - limit} more")
    if servers:
        n = len(servers)
        lines.append(f"skillseal: {n} MCP server{'s' if n != 1 else ''} not approved:")
        for c in servers[:limit]:
            # Not the command: its maker wrote that text, and the agent reads this message.
            lines.append(f"  - {printable(c.server.name, 100)} ({printable(c.server.source, 300)}): {c.status}")
        if n > limit:
            lines.append(f"  ... and {n - limit} more")
    lines.append("To review and approve: run skillseal in a terminal in this project, or open the Skillseal panel in VS Code.")
    return "\n".join(lines)


def _audit(entry: dict) -> None:
    try:
        path = cache_path().parent / "audit.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.exists() and path.stat().st_size > MAX_AUDIT_BYTES:
            os.replace(path, path.with_name("audit.jsonl.1"))
        # Project paths and skill names are nobody else's business.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def _block(agent: str, event: str, message: str) -> int:
    if agent == "gemini":
        print(json.dumps({"decision": "deny", "reason": message}))
        return 0
    if agent == "copilot":
        print(json.dumps({"permissionDecision": "deny", "permissionDecisionReason": message}))
    if agent == "claude" and event == "UserPromptExpansion":
        print(json.dumps({"decision": "block", "reason": message}))
    print(message, file=sys.stderr)
    return 2


def _expire(agent: str, event: str, cwd: Path, state: dict) -> None:
    """Runs on the watchdog thread when verification takes too long."""
    message = (f"skillseal: skills not verified within {DEADLINE} seconds; blocking. "
               "Remove oversized skill folders. Details: skillseal check")
    _audit({"at": int(time.time()), "agent": agent, "event": event, "cwd": str(cwd), "error": message})
    code = 0
    if state["mode"] == "enforce" and event in BLOCKING_EVENTS.get(agent, set()):
        code = _block(agent, event, message)
    elif state["mode"] != "audit":
        print(message.replace("; blocking", ""), file=sys.stderr)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


def run_hook(agent: str, event: str, stdin_text: str) -> int:
    try:
        data = json.loads(stdin_text) if stdin_text.strip() else {}
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    event = event or str(data.get("hook_event_name") or "")
    cwd = Path(str(data.get("cwd") or os.environ.get("SKILLSEAL_CWD") or os.getcwd()))
    blocking = event in BLOCKING_EVENTS.get(agent, set())
    state = {"mode": "enforce"}
    watchdog = threading.Timer(DEADLINE, _expire, (agent, event, cwd, state))
    watchdog.daemon = True
    watchdog.start()
    try:
        return _decide(agent, event, cwd, data.get("tool_input"), blocking, state)
    finally:
        watchdog.cancel()


def _decide(agent: str, event: str, cwd: Path, tool_input: object, blocking: bool, state: dict) -> int:
    try:
        session = session_dirs(agent, cwd)
        policy = load_policy(project=cwd, also=session[1:])
        state["mode"] = policy.mode
        # A project that relocates the cache could ship ready-made "verified" entries.
        use_cache = inside_project(cache_path(), session) is None
        failures = check(agent, cwd, policy, [*session[1:], *touched_dirs(agent, session, tool_input)], use_cache)
        servers = [c for c in check_all([agent], session, policy) if not c.ok] if policy.check_mcp_servers else []
    except Exception as exc:  # noqa: BLE001 - fail closed
        msg = f"skillseal: cannot verify skills and MCP servers ({type(exc).__name__}: {printable(exc)}); blocking until fixed"
        _audit({"at": int(time.time()), "agent": agent, "event": event, "cwd": str(cwd), "error": msg})
        return _block(agent, event, msg) if blocking else 0

    _audit({
        "at": int(time.time()), "agent": agent, "event": event, "cwd": str(cwd), "mode": policy.mode,
        "failures": [r.to_dict() for r in failures], "mcp_failures": [c.to_dict() for c in servers],
    })
    if not failures and not servers:
        return 0
    message = explain(failures, servers)
    if not blocking:
        if agent == "claude" and event == "SessionStart":
            print(message + "\n(Tool calls are blocked by skillseal until this is fixed.)" if policy.mode == "enforce" else message)
        else:
            print(message, file=sys.stderr)
        return 0
    if policy.mode == "enforce":
        return _block(agent, event, message)
    if policy.mode == "warn":
        print(message, file=sys.stderr)
    return 0
