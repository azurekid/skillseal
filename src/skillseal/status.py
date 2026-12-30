"""Where do I stand? One read-only answer for the start screen, scripts and editors.

Nothing here changes a file or runs a hook. "Protected" therefore means that the
hooks are in place; `skillseal doctor` proves that they block.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .discover import PROJECT_DIRS, discover, project_chain
from .doctor import _current, _handlers, _hook_files, _opencode_argv, _text, project_overrides, written_by_us
from .mcp import Checked, check_all
from .policy import Policy, PolicyError, load_policy, system_policy_path
from .verify import Result, verify_skill

LABELS = {"claude": "Claude Code", "copilot": "GitHub Copilot", "codex": "Codex", "gemini": "Gemini CLI",
          "opencode": "OpenCode"}
_HOMES = {"claude": ".claude", "copilot": ".copilot", "codex": ".codex", "gemini": ".gemini",
          "opencode": ".config/opencode"}

# Agent states
BLOCKING, WATCHING = "blocking", "watching"  # protected, by policy mode
OUTDATED, PROJECT_ONLY, SWITCHED_OFF, UNPROTECTED = "outdated", "project-only", "switched-off", "unprotected"


@dataclass
class Agent:
    name: str
    state: str
    managed: bool = False
    problems: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return LABELS[self.name]

    @property
    def protected(self) -> bool:
        return self.state in (BLOCKING, WATCHING)


@dataclass
class Status:
    project: Path
    policy: Policy
    managed: bool
    error: str = ""  # the policy cannot be used, so every guarded agent blocks
    agents: list[Agent] = field(default_factory=list)
    skills: list[Result] = field(default_factory=list)
    servers: list[Checked] = field(default_factory=list)  # found, also when the policy does not check them

    @property
    def configured(self) -> bool:
        return bool(self.policy.signers)

    @property
    def waiting(self) -> list[Result]:
        return [r for r in self.skills if not r.ok]

    @property
    def waiting_servers(self) -> list[Checked]:
        return [c for c in self.servers if not c.ok] if self.policy.check_mcp_servers else []

    @property
    def next(self) -> str:
        """The one thing worth doing now."""
        if self.error:
            return "fix-policy"
        if not self.configured:
            return "set-up"
        if any(a.state == SWITCHED_OFF for a in self.agents):
            return "fix-project"
        if not self.agents or any(not a.protected for a in self.agents):
            return "protect"
        if self.waiting or self.waiting_servers:
            return "review"
        if self.servers and not self.policy.check_mcp_servers and not self.managed:
            return "check-mcp"
        return "turn-on-blocking" if self.policy.mode != "enforce" else "nothing"

    def to_dict(self) -> dict:
        return {
            "project": str(self.project), "next": self.next, "error": self.error or None,
            "policy": {"mode": self.policy.mode if self.configured else None, "managed": self.managed,
                       "signers": [s.name for s in self.policy.signers]},
            "agents": [{"name": a.name, "label": a.label, "state": a.state, "managed": a.managed,
                        "problems": a.problems} for a in self.agents],
            "skills": {"total": len(self.skills), "approved": len(self.skills) - len(self.waiting),
                       "waiting": [r.to_dict() for r in self.waiting]},
            "mcp": {"checked": self.policy.check_mcp_servers, "total": len(self.servers),
                    "approved": sum(c.ok for c in self.servers), "waiting": [c.to_dict() for c in self.waiting_servers]},
        }


def installed_agents() -> list[str]:
    """Agents that this user appears to have."""
    home = Path(os.path.expanduser("~"))
    found = []
    for name, folder in _HOMES.items():
        present = (home / folder).is_dir() or shutil.which(name) is not None
        if name == "copilot" and not present:
            present = any((home / ".vscode/extensions").glob("github.copilot*"))
        if present:
            found.append(name)
    return found


def _agent(name: str, project: Path, mode: str) -> Agent:
    scopes: set[str] = set()
    current = True
    for scope, path in _hook_files(name, project):
        if not path.is_file():
            continue
        if scope == "project":
            if written_by_us(name, path):
                scopes.add(scope)
        elif name == "opencode":
            if "skillseal" in _text(path):
                scopes.add(scope)
                current = current and _opencode_argv(path) is not None
        else:
            handlers = _handlers(name, path)
            if handlers:
                scopes.add(scope)
                current = current and all(_current(name, h) for h in handlers)
    managed = "managed" in scopes
    problems = [] if managed or not scopes else project_overrides(name, [project])
    if not scopes:
        state = UNPROTECTED
    elif problems:
        state = SWITCHED_OFF
    elif scopes == {"project"}:
        state = PROJECT_ONLY
    elif not current and not managed:
        state = OUTDATED
    else:
        state = BLOCKING if mode == "enforce" else WATCHING
    return Agent(name, state, managed, problems)


def collect(project: Path) -> Status:
    project = project.resolve()
    status = Status(project, Policy(mode="audit"), system_policy_path().exists())
    try:
        status.policy = load_policy(project=project)
        if status.configured:
            status.policy.fingerprint()  # a missing key file is a policy problem, not a skill problem
    except (PolicyError, OSError) as exc:
        status.error = str(exc)
    mode = status.policy.mode
    present = installed_agents()
    everyone = [_agent(name, project, mode) for name in PROJECT_DIRS if name in LABELS]
    status.agents = [a for a in everyone if a.name in present or a.state != UNPROTECTED]
    if not status.error:
        names = [a.name for a in status.agents] or list(LABELS)
        skills = discover(names, project, status.policy.skill_roots, nested=True)
        status.skills = [verify_skill(s, status.policy) for s in skills]
        status.servers = check_all(names, [project], status.policy)
    return status


def in_project(path: str, project: Path) -> bool:
    return Path(os.path.abspath(path)).is_relative_to(project_chain(project)[-1])
