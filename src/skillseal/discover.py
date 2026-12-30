"""Where each agent loads skills from (verified against vendor docs, 2026-10).

Project roots are searched in the working directory and every parent up to
the repository root. Every folder that contains SKILL.md is a skill; skillseal
does not descend into a skill once found, so nested files belong to it.

A session's skills are not only those above the current directory: `cd` changes the
directory a hook reports but not what was loaded at startup, and Claude Code loads
`<subdir>/.claude/skills` once it works on files there.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from . import SKILL_FILE

AGENTS = ("claude", "copilot", "codex", "gemini", "opencode", "openclaw")

PROJECT_DIRS: dict[str, tuple[str, ...]] = {
    "claude": (".claude/skills",),
    "copilot": (".github/skills", ".claude/skills", ".agents/skills"),
    "codex": (".agents/skills",),
    "gemini": (".gemini/skills", ".agents/skills"),
    "opencode": (".opencode/skills", ".claude/skills", ".agents/skills"),
    "openclaw": ("skills", ".agents/skills"),
}

USER_DIRS: dict[str, tuple[str, ...]] = {
    "claude": ("~/.claude/skills", "~/.claude/plugins"),
    "copilot": ("~/.copilot/skills", "~/.copilot/installed-plugins", "~/.claude/skills", "~/.agents/skills"),
    "codex": ("~/.agents/skills", "/etc/codex/skills"),
    "gemini": ("~/.gemini/skills", "~/.agents/skills", "~/.gemini/extensions"),
    "opencode": ("~/.config/opencode/skills", "~/.claude/skills", "~/.agents/skills"),
    "openclaw": ("~/.agents/skills", "~/.openclaw/skills"),
}

# Set by the agent itself: where the session started. The hook's "cwd" follows `cd`,
# while the skills loaded at startup stay loaded.
PROJECT_DIR_ENV = {"claude": "CLAUDE_PROJECT_DIR", "gemini": "GEMINI_PROJECT_DIR"}
# Agents that also load skills from project folders *below* the working directory.
NESTED_AGENTS = {"claude"}

# Variables with which a user moves an agent's own folder, and what to search in it.
MOVED_DIRS: dict[str, tuple[str, tuple[str, ...]]] = {
    "claude": ("CLAUDE_CONFIG_DIR", ("skills", "plugins")),
    "copilot": ("COPILOT_HOME", ("skills", "installed-plugins")),
}

MAX_DEPTH = 8
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv"}


def project_chain(cwd: Path) -> list[Path]:
    """cwd and its parents up to (and including) the git repository root."""
    cwd = cwd.resolve()
    chain = []
    for p in (cwd, *cwd.parents):
        chain.append(p)
        if (p / ".git").exists():
            return chain
    return [cwd]


def session_dirs(agent: str, cwd: Path) -> list[Path]:
    """The working directory, plus the directory the agent session started in."""
    dirs = [cwd]
    started = os.environ.get(PROJECT_DIR_ENV.get(agent, ""), "")
    if started and os.path.isabs(started):
        dirs.append(Path(started))
    return dirs


def touched_dirs(agent: str, dirs: list[Path], tool_input: object) -> list[Path]:
    """Project folders between a file a tool call touches and the session's folders.

    Claude Code loads `<subdir>/.claude/skills` the first time it works on a file in
    that subdirectory, so those skills are verified before the call that loads them.
    """
    if agent not in NESTED_AGENTS or not isinstance(tool_input, dict):
        return []
    tops = [project_chain(d)[-1] for d in dirs]
    found: dict[str, Path] = {}
    for key in ("file_path", "notebook_path", "path"):
        raw = tool_input.get(key)
        if not isinstance(raw, str) or not raw or "\0" in raw:
            continue
        target = Path(os.path.normpath(dirs[0] / os.path.expanduser(raw)))
        # Both spellings: a symlink inside the project can point elsewhere, and the other way round.
        for path in (target, target.resolve()):
            for top in tops:
                if path != top and path.is_relative_to(top):
                    for folder in (path, *path.parents):
                        if folder == top:
                            break
                        found.setdefault(str(folder), folder)
    return list(found.values())


def _main_checkout(root: Path) -> Path | None:
    """The main checkout of a linked git worktree, whose skills Claude Code falls back to."""
    pointer = root / ".git"
    try:
        if not pointer.is_file() or pointer.stat().st_size > 4096:
            return None
        text = pointer.read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    if not text.startswith("gitdir:"):
        return None
    git_dir = Path(os.path.normpath(root / text.removeprefix("gitdir:").strip()))
    if git_dir.parent.name == "worktrees" and git_dir.parent.parent.name == ".git":
        return git_dir.parent.parent.parent
    return None


def _nested_bases(cwd: Path) -> list[Path]:
    """Folders below cwd that hold a `.claude/skills` directory."""
    if Path(os.path.expanduser("~")).resolve().is_relative_to(cwd):
        return []  # a home folder (or /) is not a project; walking all of it helps nobody
    found = []
    for dirpath, dirnames, _ in os.walk(cwd, followlinks=False):
        if ".claude" in dirnames and os.path.isdir(os.path.join(dirpath, ".claude", "skills")):
            found.append(Path(dirpath))
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and d != ".claude")
    return found


def _configured_dirs(agent: str, base: Path) -> list[Path]:
    """Skill folders that the user's environment or agent settings add."""
    found: list[Path] = []
    variable, names = MOVED_DIRS.get(agent, ("", ()))
    moved = os.environ.get(variable, "") if variable else ""
    if moved:
        found += [base / os.path.expanduser(moved) / name for name in names]
    if agent == "copilot":
        listed: list = os.environ.get("COPILOT_SKILLS_DIRS", "").split(",")
        try:
            settings = json.loads((Path(moved or "~/.copilot").expanduser() / "settings.json").read_text(encoding="utf-8"))
            extra = settings.get("skillDirectories") if isinstance(settings, dict) else None
            listed += extra if isinstance(extra, list) else []
        except (OSError, ValueError):
            pass
        found += [base / os.path.expanduser(d.strip()) for d in listed if isinstance(d, str) and d.strip()]
    return found


def roots_for(agents: list[str], cwd: Path, extra: list[str] | None = None,
              also: list[Path] | None = None, nested: bool = False) -> list[Path]:
    seen: dict[str, Path] = {}

    def add(path: Path) -> None:
        seen.setdefault(str(path), path)

    bases = [cwd, *(also or [])]
    chains: dict[str, Path] = {}
    for base in bases:
        for folder in project_chain(base):
            chains.setdefault(str(folder), folder)
    for agent in agents:
        for folder in chains.values():
            for rel in PROJECT_DIRS[agent]:
                add(folder / rel)
        if agent in NESTED_AGENTS:
            for base in bases:
                main = _main_checkout(project_chain(base)[-1])
                if main is not None:
                    for rel in PROJECT_DIRS[agent]:
                        add(main / rel)
            if nested:
                for folder in _nested_bases(cwd.resolve()):
                    for rel in PROJECT_DIRS[agent]:
                        add(folder / rel)
        for raw in USER_DIRS[agent]:
            add(Path(os.path.expanduser(raw)))
        for folder in _configured_dirs(agent, cwd):
            add(folder)
    for raw in extra or []:
        p = Path(os.path.expanduser(raw))
        for candidate in ([p] if p.is_absolute() else [base / p for base in bases]):
            add(candidate)
    return [p for p in seen.values() if p.is_dir()]


def find_skills(root: Path) -> list[Path]:
    """Skill folders under root. Breadth-first, visiting each real folder once.

    Symlinked folders are followed because skill installers use them. Visiting a folder
    once keeps a repository full of symlink loops from stalling the hook, and
    breadth-first order means the first visit is always at the smallest depth.
    """
    found: list[Path] = []
    visited: set[str] = set()
    level = [root]
    for depth in range(MAX_DEPTH + 1):
        below: list[Path] = []
        for folder in level:
            real = os.path.realpath(folder)
            if real in visited:
                continue
            visited.add(real)
            try:
                entries = sorted(os.scandir(folder), key=lambda e: e.name)
            except OSError:
                entries = []
            # Some agents also accept other spellings such as skill.md. Report those folders too:
            # verification then fails with a clear reason instead of the skill going unnoticed.
            if os.path.isfile(folder / SKILL_FILE) or any(
                e.name.casefold() == SKILL_FILE.casefold() and _is(e, "file") for e in entries
            ):
                found.append(folder)
                continue
            for e in entries:
                if not _is(e, "dir"):
                    continue
                if e.name in SKIP_DIRS:
                    # Never descend into these, but a skill *named* like one is still a skill:
                    # skipping it would let an agent load a folder skillseal never verifies.
                    if os.path.isfile(os.path.join(e.path, SKILL_FILE)):
                        found.append(Path(e.path))
                    continue
                below.append(Path(e.path))
        level = below
    return found


def _is(entry: os.DirEntry, kind: str) -> bool:
    try:
        return entry.is_file(follow_symlinks=True) if kind == "file" else entry.is_dir(follow_symlinks=True)
    except OSError:
        return False


def discover(agents: list[str], cwd: Path, extra: list[str] | None = None,
             also: list[Path] | None = None, nested: bool = False) -> list[Path]:
    """Every skill the agents can load, once per real folder.

    `also` adds more starting folders (see session_dirs); `nested` also searches below cwd.
    """
    skills: dict[str, Path] = {}
    for root in roots_for(agents, cwd, extra, also, nested):
        for s in find_skills(root):
            try:
                key = str(s.resolve())
            except (OSError, RuntimeError):
                key = str(s)
            skills.setdefault(key, s)
    return list(skills.values())
