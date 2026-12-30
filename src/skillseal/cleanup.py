"""Remove what Skillseal wrote to this account, and nothing else.

Hooks go first. A hook whose program is gone blocks every tool call, so if one agent's
settings cannot be cleaned, everything stays in place and the caller must keep the program.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from .cache import cache_path
from .install import _strip_ours, uninstall
from .policy import system_policy_path, user_policy_path
from .review import declined_path
from .setup import SetupError

_AGENT_FILES = {
    "claude": ".claude/settings.json", "codex": ".codex/hooks.json", "gemini": ".gemini/settings.json",
    "copilot": ".copilot/hooks/skillseal.json", "opencode": ".config/opencode/plugins/skillseal.js",
}
_KEY_FILES = {"approval-private.pem", "approval.pub"}


def _backups(path: Path) -> list[Path]:
    """Copies that _apply made before it changed the file."""
    ours = re.compile(re.escape(path.name) + r"\.backup-[0-9a-f]{8}")
    return [p for p in path.parent.iterdir() if ours.fullmatch(p.name)] if path.parent.is_dir() else []


def _remove_empty(*folders: Path) -> None:
    for folder in folders:
        try:
            folder.rmdir()
        except OSError:
            pass  # missing, or it holds something that is not ours


def _remove_hooks(home: Path) -> list[Path]:
    problems, removed = [], []
    for agent, relative in _AGENT_FILES.items():
        path = home / relative
        try:
            if path.suffix == ".json" and path.is_file():
                _strip_ours(json.loads(path.read_text(encoding="utf-8") or "{}"))  # fail before the first change
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            problems.append(f"{path}: {exc}")
    if problems:
        raise SetupError("These settings cannot be read, so nothing was removed. " + "; ".join(problems))
    for agent, relative in _AGENT_FILES.items():
        path = home / relative
        removed += uninstall(agent, "user", home)
        if path in removed and path.is_file() and not path.is_symlink() and path.read_text(encoding="utf-8").strip() == "{}":
            path.unlink()  # only our hooks were in it
        for backup in _backups(path):
            backup.unlink()
    _remove_empty(home / ".copilot/hooks", home / ".config/opencode/plugins")
    return removed


def _remove_trust(home: Path) -> tuple[list[Path], list[Path]]:
    """The user policy and personal keys. A policy with anything of the user's own is kept."""
    target = user_policy_path().expanduser().absolute()
    removed: list[Path] = []
    kept: list[Path] = []
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            signers = [s for s in raw.get("trusted_signers", [])]
            own = bool(raw.get("revoked_skills")) or bool(set(raw) - {"mode", "allow_repo_signers", "trusted_signers", "revoked_skills",
                                                                            "check_mcp_servers", "approved_mcp_servers", "allow_personal_approvals"})
        except (ValueError, AttributeError, TypeError):
            return removed, [target]
        keys_home = (home / ".skillseal-authorities").resolve()
        for signer in signers:
            public = Path(str(signer.get("public_key", ""))) if isinstance(signer, dict) else Path()
            folder = public.parent
            if public == Path("approval.pub") or public == target.parent / "approval.pub":
                continue  # a team's public key, installed next to the policy
            if (isinstance(signer, dict) and signer.get("name") == "Personal local key" and public.name == "approval.pub"
                    and folder.is_dir() and not folder.is_symlink() and folder.resolve().parent == keys_home):
                if {p.name for p in folder.iterdir()} <= _KEY_FILES:
                    removed.append(folder)
                    continue
            own = True
        if own:
            return [], [target]
        for folder in removed:
            shutil.rmtree(folder)
        for path in (target, target.parent / "approval.pub", *_backups(target)):
            if path.is_file():
                path.unlink()
                removed.append(path)
    _remove_empty(target.parent, home / ".skillseal-authorities")
    return removed, kept


def remove_everything() -> dict:
    """Undo setup for this user. Returns what was removed and what was kept on purpose."""
    if system_policy_path().exists():
        raise SetupError("Your organization manages Skillseal on this computer. Ask your administrator.")
    home = Path.home()
    removed = _remove_hooks(home)
    trust, kept = _remove_trust(home)
    removed += trust
    cache = cache_path().parent
    if cache.is_dir() and not cache.is_symlink():
        shutil.rmtree(cache, ignore_errors=True)
        removed.append(cache)
    if declined_path().is_file():
        declined_path().unlink()
        removed.append(declined_path())
    # Skills the user put aside, team packages and team keys are the user's own work.
    _remove_empty(home / ".skillseal/removed", home / ".skillseal")
    kept += [p for p in (home / ".skillseal/removed", home / ".skillseal/exports", home / ".skillseal-authorities") if p.is_dir()]
    return {"removed": [str(p) for p in removed], "kept": [str(p) for p in kept]}
