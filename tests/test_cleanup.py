"""Uninstalling leaves a computer as it was, and never takes the user's own files."""

import json
import shutil
from pathlib import Path

import pytest

from conftest import console_script, make_key, make_skill, write_policy
from skillseal import cleanup, menu
from skillseal.cleanup import remove_everything
from skillseal.install import install
from skillseal.policy import load_policy, user_policy_path
from skillseal.setup import SetupError
from skillseal.status import LABELS


def tree() -> dict[str, bytes]:
    return {str(p.relative_to(Path.home())): p.read_bytes() if p.is_file() else b"" for p in Path.home().rglob("*")}


@pytest.fixture
def project(tmp_path, monkeypatch, isolated_env):
    monkeypatch.setattr(menu, "_default_exe", console_script)
    for name in ("CLAUDE_CONFIG_DIR", "COPILOT_HOME", "COPILOT_SKILLS_DIRS"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "project"
    (path / ".git").mkdir(parents=True)
    for folder in (".claude", ".copilot", ".codex", ".gemini", ".config/opencode"):
        (isolated_env / folder).mkdir(parents=True)
    return path


def set_up(project):
    files, private = menu._key_files(project)
    private.parent.mkdir(parents=True)
    menu._install(list(LABELS), files)
    return private


def test_nothing_is_left_after_a_full_setup(project):
    settings = Path.home() / ".claude/settings.json"
    settings.write_text(json.dumps({"model": "opus", "env": {"TOKEN": "x"}, "hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "my-check"}]}]}}, indent=2) + "\n")
    before = tree()
    private = set_up(project)
    menu._set_mode("enforce")
    (Path.home() / ".cache/skillseal").mkdir(parents=True)
    (Path.home() / ".cache/skillseal/audit.jsonl").write_text("{}\n")
    assert list(settings.parent.glob("*.backup-*")) and private.is_file()
    result = remove_everything()
    after = tree()
    for empty in (".cache",):  # a shared folder, not ours
        after.pop(empty, None)
    assert after == before and result["kept"] == []


def test_removing_twice_or_without_setup_is_harmless(project):
    before = tree()
    assert remove_everything() == {"removed": [], "kept": []}
    assert tree() == before


@pytest.mark.parametrize("broken", ["{", "[]", '{"hooks": {"PreToolUse": 3'])
def test_unreadable_settings_stop_everything(project, broken):
    set_up(project)
    (Path.home() / ".gemini/settings.json").write_text(broken)
    before = tree()
    with pytest.raises(SetupError, match="nothing was removed"):
        remove_everything()
    assert tree() == before


def test_users_own_files_are_kept(project, tmp_path):
    set_up(project)
    kept = menu._put_aside(make_skill(tmp_path / "x"))
    team = Path.home() / ".skillseal-authorities/team/approval-private.pem"
    team.parent.mkdir()
    team.write_text("team key")
    result = remove_everything()
    assert (kept / "SKILL.md").is_file() and team.is_file()
    assert sorted(Path(p).name for p in result["kept"]) == [".skillseal-authorities", "removed"]
    assert [p.name for p in team.parent.parent.iterdir()] == ["team"]


@pytest.mark.parametrize("change", [
    {"revoked_skills": {"sha256:x": "bad"}}, {"extra_skill_roots": ["~/more"]},
    {"trusted_signers": [{"name": "Me", "type": "public_key", "public_key": "/keys/me.pub"}]}])
def test_a_policy_with_own_choices_is_kept_with_its_key(project, change):
    private = set_up(project)
    path = user_policy_path()
    raw = json.loads(path.read_text())
    if "trusted_signers" in change:
        raw["trusted_signers"] += change["trusted_signers"]
    else:
        raw.update(change)
    path.write_text(json.dumps(raw))
    assert remove_everything()["kept"][0] == str(path)
    assert path.is_file() and private.is_file()
    assert not (Path.home() / ".copilot/hooks").exists()  # the hooks are gone all the same


def test_a_policy_cannot_point_the_cleanup_at_other_folders(project, tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "approval.pub").write_text("x")
    write_policy(user_policy_path(), victim / "approval.pub")
    raw = json.loads(user_policy_path().read_text())
    raw["trusted_signers"][0]["name"] = "Personal local key"
    for path in (victim / "approval.pub", Path.home() / ".skillseal-authorities/../.claude/approval.pub"):
        raw["trusted_signers"][0]["public_key"] = str(path)
        user_policy_path().write_text(json.dumps(raw))
        remove_everything()
        assert victim.is_dir() and (Path.home() / ".claude").is_dir() and user_policy_path().is_file()


def test_team_settings_are_removed(project, tmp_path):
    (tmp_path / "team").mkdir()
    _, public = make_key(tmp_path / "team")
    user_policy_path().parent.mkdir(parents=True)
    shutil.copy(public, user_policy_path().parent / "approval.pub")
    write_policy(user_policy_path(), Path("approval.pub"))
    install("claude", "user", project, exe=console_script())
    assert remove_everything()["kept"] == []
    assert not user_policy_path().parent.exists() and not (Path.home() / ".claude/settings.json").exists()


def test_managed_computer_is_left_alone(project, tmp_path, monkeypatch):
    set_up(project)
    system = tmp_path / "system.json"
    system.write_text("{}")
    monkeypatch.setattr(cleanup, "system_policy_path", lambda: system)
    before = tree()
    with pytest.raises(SetupError, match="organization manages"):
        remove_everything()
    assert tree() == before


def test_approved_mcp_servers_do_not_keep_the_settings(project):
    from skillseal import mcp

    (project / ".mcp.json").write_text('{"mcpServers": {"docs": {"command": "docs"}}}')
    set_up(project)
    found, = mcp.check_all(["claude"], [project], load_policy(project=project))
    mcp.approve(found)
    remove_everything()
    assert not user_policy_path().exists()
