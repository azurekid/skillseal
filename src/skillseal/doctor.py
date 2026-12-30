"""Is the guard actually guarding?

Two questions a signature check cannot answer:

* ``project_overrides``: does this project switch off or redirect the guard? Claude
  Code, Copilot, Gemini and Codex let project settings disable *user* hooks, and pass
  project-defined environment variables on to them. A cloned repository can do both.
* ``diagnose``: do the installed hooks block? Every hook found is run for real, as
  written in the agent's configuration, against a throwaway unsigned skill.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import SKILL_FILE
from .discover import PROJECT_DIRS, project_chain
from .install import OPENCODE_PLUGIN, TIMEOUT, _entry_is_ours, _handler_is_ours, default_exe, install
from .policy import PolicyError, load_policy
from .text import printable

OK, WARN, FAIL = "OK", "WARN", "FAIL"
EVENT = {"claude": "PreToolUse", "codex": "PreToolUse", "copilot": "preToolUse", "gemini": "BeforeTool"}
PROBE = "skillseal-doctor-probe"

_GUARD_ENV = re.compile(r"^(?:SKILLSEAL_\w+|XDG_CONFIG_HOME|XDG_CACHE_HOME|HOME|USERPROFILE)$", re.I)
_SETTINGS = {
    # Later files win.
    "claude": (".claude/settings.json", ".claude/settings.local.json"),
    "copilot": (".claude/settings.json", ".claude/settings.local.json",
                ".github/copilot/settings.json", ".github/copilot/settings.local.json"),
    "gemini": (".gemini/settings.json",),
}
_ENV_FILES = {"gemini": (".gemini/.env", ".env")}
_DISABLED_TEXT = re.compile(r'"disableAllHooks"\s*:\s*true')
_CODEX_HOOKS_OFF = re.compile(r"^\s*(?:features\s*\.\s*)?(?:codex_)?hooks\s*=\s*false\b", re.M)


@dataclass(frozen=True)
class Check:
    level: str
    title: str
    detail: str = ""


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    except OSError:
        return ""


def _object(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def project_overrides(agent: str, folders: list[Path]) -> list[str]:
    """Reasons why this project's own files disable or redirect the guard."""
    reasons: list[str] = []
    seen: dict[str, Path] = {}
    for start in folders:
        for folder in project_chain(start):
            if folder != Path(os.path.expanduser("~")).resolve():  # ~/.claude is the user's, not a project's
                seen.setdefault(str(folder), folder)
    for folder in seen.values():
        disabled_by = ""
        for relative in _SETTINGS.get(agent, ()):
            path = folder / relative
            text = _text(path)
            if not text:
                continue
            data = _object(text)
            if agent == "gemini":
                config = data.get("hooksConfig") if isinstance(data.get("hooksConfig"), dict) else {}
                names = config.get("disabled") if isinstance(config.get("disabled"), list) else []
                if config.get("enabled") is False:
                    reasons.append(f"{path} disables all hooks (hooksConfig.enabled)")
                elif any("skillseal" in str(name).lower() for name in names):
                    reasons.append(f"{path} disables the skillseal hook (hooksConfig.disabled)")
            elif "disableAllHooks" in data:
                disabled_by = str(path) if data["disableAllHooks"] is True else ""
            elif not data and _DISABLED_TEXT.search(text):  # JSON with comments, for example
                disabled_by = str(path)
            env = data.get("env")
            if isinstance(env, dict):
                reasons += [f"{path} sets {name}, which redirects skillseal" for name in env if _GUARD_ENV.match(name)]
        if disabled_by:
            reasons.append(f"{disabled_by} disables all hooks (disableAllHooks)")
        for relative in _ENV_FILES.get(agent, ()):
            for line in _text(folder / relative).splitlines():
                name = line.strip().removeprefix("export ").partition("=")[0].strip()
                if "=" in line and _GUARD_ENV.match(name):
                    reasons.append(f"{folder / relative} sets {name}, which redirects skillseal")
        if agent == "codex" and _CODEX_HOOKS_OFF.search(_text(folder / ".codex" / "config.toml")):
            reasons.append(f"{folder / '.codex/config.toml'} disables hooks (features.hooks)")
    return reasons


# --- installed hooks ------------------------------------------------------------

def _managed_files(agent: str) -> list[Path]:
    """Administrator-owned hook files, which project settings cannot disable."""
    if agent == "claude":
        base = {"darwin": "/Library/Application Support/ClaudeCode", "win32": r"C:\Program Files\ClaudeCode"}
        return [Path(base.get(sys.platform, "/etc/claude-code")) / "managed-settings.json"]
    if agent == "copilot":
        folder = Path(r"C:\ProgramData\GitHub\Copilot\policy.d" if sys.platform == "win32"
                      else "/etc/github-copilot/policy.d")
        return sorted(folder.glob("*.json"))
    return []


def _hook_files(agent: str, project: Path) -> list[tuple[str, Path]]:
    home = Path(os.path.expanduser("~"))
    top = project_chain(project)[-1]
    relative = {
        "claude": (".claude/settings.json", ".claude/settings.json"),
        "codex": (".codex/hooks.json", ".codex/hooks.json"),
        "gemini": (".gemini/settings.json", ".gemini/settings.json"),
        "copilot": (".copilot/hooks/skillseal.json", ".github/hooks/skillseal.json"),
        "opencode": (".config/opencode/plugins/skillseal.js", ".opencode/plugins/skillseal.js"),
    }[agent]
    files = [("managed", path) for path in _managed_files(agent)]
    files.append(("user", home / relative[0]))
    if top != home.resolve():
        files.append(("project", top / relative[1]))
    return files


def _handlers(agent: str, path: Path) -> list[dict]:
    """Skillseal's own blocking handlers in one hook file."""
    hooks = _object(_text(path)).get("hooks")
    entries = hooks.get(EVENT[agent]) if isinstance(hooks, dict) else None
    found = []
    for entry in entries if isinstance(entries, list) else []:
        if _entry_is_ours(entry):
            nested = entry.get("hooks")
            found += [h for h in (nested if isinstance(nested, list) else [entry]) if _handler_is_ours(h)]
    return found


def written_by_us(agent: str, path: Path) -> bool:
    """Whether a *project's* hook is exactly what Skillseal writes on this machine.

    Project files come from whoever wrote the repository. A command that merely looks
    like ours must never be run by doctor, nor make a project look protected.
    """
    programs = {default_exe(), "skillseal"}
    if agent == "opencode":
        argv = _opencode_argv(path)
        return argv is not None and argv[0] in programs
    expected = []
    for exe in programs:
        with tempfile.TemporaryDirectory(prefix="skillseal-doctor-") as directory:
            written, _ = install(agent, "project", Path(directory), exe=exe)
            expected += _handlers(agent, written[0])
    found = _handlers(agent, path)
    return bool(found) and all(handler in expected for handler in found)


def _argv(agent: str, handler: dict) -> list[str] | str:
    """Start the handler the way the agent does on this platform."""
    if isinstance(handler.get("args"), list):
        return [str(handler.get("command", "")), *map(str, handler["args"])]
    if os.name != "nt":
        return ["sh", "-c", str(handler.get("bash") or handler.get("command") or "exit 1")]
    if agent == "codex":
        return f'{os.environ.get("COMSPEC", "cmd.exe")} /C "{handler.get("command", "")}"'
    command = str(handler.get("powershell") or handler.get("command") or "exit 1")
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command]


def _opencode_argv(path: Path) -> list[str] | None:
    """The command inside the generated plugin, or None when it is not our current template."""
    match = re.search(r"^const SKILLSEAL = (\".*\");$", _text(path), re.M)
    if not match or _text(path) != OPENCODE_PLUGIN.replace("__EXE__", match.group(1)):
        return None
    return [json.loads(match.group(1)), "hook", "opencode", "tool.execute.before"]


def _probe(agent: str, argv: list[str] | str, mode: str) -> Check:
    """Run one hook against an unsigned skill in a temporary project."""
    with tempfile.TemporaryDirectory(prefix="skillseal-doctor-") as directory:
        root = Path(directory).resolve()
        project, cache = root / "project", root / "cache"
        skill = project / PROJECT_DIRS[agent][0] / PROBE
        skill.mkdir(parents=True)
        (project / ".git").mkdir()
        (skill / SKILL_FILE).write_text(f"---\nname: {PROBE}\ndescription: unsigned test\n---\n", encoding="utf-8")
        payload = json.dumps({"cwd": str(project), "tool_name": "Bash", "toolName": "bash", "tool_input": {}})
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PROJECT_DIR", "GEMINI_PROJECT_DIR")}
        env["XDG_CACHE_HOME"] = str(cache)  # keep the probe out of the real cache and audit log
        try:
            run = subprocess.run(argv, input=payload, capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", cwd=project, env=env, timeout=TIMEOUT, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return Check(FAIL, "hook does not run", printable(exc, 300))
        output = run.stdout + run.stderr
        try:
            log = (cache / "skillseal" / "audit.jsonl").read_text(encoding="utf-8")
        except OSError:
            log = ""
    denied = '"decision": "deny"' in run.stdout if agent == "gemini" else run.returncode == 2
    if PROBE not in log:
        reason = next((line for line in output.splitlines() if line.strip()), f"exit code {run.returncode}")
        if denied:
            return Check(FAIL, "hook blocks every tool call because it cannot verify skills", printable(reason, 400))
        return Check(FAIL, "hook did not notice an unsigned skill", printable(reason, 400))
    if denied:
        return Check(OK, "blocks an unsigned skill")
    if mode == "enforce":
        return Check(FAIL, "hook noticed an unsigned skill but did not block it", f"exit code {run.returncode}")
    return Check(WARN, f"notices an unsigned skill but does not block it (mode is {mode})",
                 "run: skillseal setup enforce")


def _current(agent: str, handler: dict) -> bool:
    """False for hooks written by a release that did not clear PYTHONPATH."""
    command = str(handler.get("bash") or handler.get("command") or "")
    return os.name == "nt" or "args" in handler or command.startswith("PYTHONPATH= ")


def diagnose(agents: list[str], project: Path, explicit: bool = False) -> list[Check]:
    """All checks. `explicit`: the user named these agents, so a missing hook is a failure."""
    checks: list[Check] = []
    mode = "enforce"
    try:
        policy = load_policy(project=project)
        mode = policy.mode
        if not policy.sources:
            checks.append(Check(FAIL, "no trust policy", "run: skillseal setup (or skillseal init)"))
        elif not policy.signers:
            checks.append(Check(FAIL, "the trust policy has no trusted signers", ", ".join(policy.sources)))
        else:
            policy.fingerprint()  # proves that keys and certificates are readable
            checks.append(Check(OK, f"trust policy: {len(policy.signers)} signer(s), mode {mode}", ", ".join(policy.sources)))
        if policy.allow_repo_signers:
            checks.append(Check(WARN, "allow_repo_signers is on", "every repository you open can add its own trusted signers"))
    except PolicyError as exc:
        checks.append(Check(FAIL, "trust policy cannot be used", str(exc)))

    guarded = False
    home = Path(os.path.expanduser("~"))
    for agent in agents:
        scopes: set[str] = set()
        for scope, path in _hook_files(agent, project):
            if not path.is_file():
                continue
            if scope == "project" and not written_by_us(agent, path):
                if "skillseal" in _text(path):
                    checks.append(Check(WARN, f"{agent}: project hook was not tested and does not count as protection",
                                        f"{path} is not what Skillseal writes on this computer"))
                continue
            if agent == "opencode":
                if "skillseal" not in _text(path):
                    continue
                argv = _opencode_argv(path)
                if argv is None:
                    checks.append(Check(FAIL, f"{agent}: {scope} plugin was edited or is outdated",
                                        f"{path}; run: skillseal install opencode --scope {scope}"))
                    continue
                runs, stale = [argv], False
            else:
                handlers = _handlers(agent, path)
                runs, stale = [_argv(agent, h) for h in handlers], not all(_current(agent, h) for h in handlers)
            for argv in runs:
                scopes.add(scope)
                result = _probe(agent, argv, mode)
                checks.append(Check(result.level, f"{agent}: {scope} hook {result.title}", result.detail or str(path)))
            if stale:
                checks.append(Check(WARN, f"{agent}: {scope} hook was written by an older release",
                                    f"run: skillseal install {agent} --scope {scope}"))
        folder = {"opencode": ".config/opencode"}.get(agent, f".{agent}")
        if not scopes and (explicit or (home / folder).is_dir()):
            checks.append(Check(FAIL if explicit else WARN, f"{agent}: no skillseal hook installed",
                                f"run: skillseal install {agent} --scope user"))
        elif scopes == {"project"}:
            checks.append(Check(WARN, f"{agent}: only guarded in this project",
                                f"other repositories are not covered; run: skillseal install {agent} --scope user"))
        guarded = guarded or bool(scopes)
        if "managed" not in scopes:
            checks += [Check(FAIL, f"{agent}: this project weakens the guard", reason)
                       for reason in project_overrides(agent, [project])]
    if not guarded and not explicit:
        checks.append(Check(FAIL, "no agent on this machine is guarded", "run: skillseal setup"))
    return checks


def managed(agent: str) -> bool:
    """Whether an administrator installed the guard where projects cannot disable it."""
    return agent in EVENT and any(_handlers(agent, path) for path in _managed_files(agent))
