"""Trust policy: which signers are trusted and how strictly to enforce.

Policy layers, highest authority first:
  1. system   /etc/skillseal/policy.json (Linux/macOS) or %ProgramData%\\skillseal\\policy.json
  2. user     $SKILLSEAL_POLICY, or ~/.config/skillseal/policy.json
  3. repo     <project>/.skillseal/policy.json

When a system or user policy exists it is authoritative. A repository policy is
then only merged in when that policy sets "allow_repo_signers": true, so a
cloned repository can never make your machine trust its own signing key.
Without either, repository roots may be discovered but no signer is trusted.

Agents pass project-controlled environment variables to hooks (Claude Code from
`env` in .claude/settings.json, Gemini CLI from .env). A user policy location that
such a variable moves into the project is therefore refused, not trusted.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .discover import project_chain

MODES = ("enforce", "warn", "audit")
SIGNER_TYPES = ("sigstore", "certificate", "public_key")
GITHUB_ISSUER = "https://token.actions.githubusercontent.com"


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class Signer:
    name: str
    type: str
    identity: str = ""
    issuer: str = ""
    certificate_chain: tuple[str, ...] = ()
    public_key: str = ""
    github_workflow: str = ""

    @classmethod
    def parse(cls, raw: dict, base: Path) -> "Signer":
        if not isinstance(raw, dict):
            raise PolicyError("each trusted_signers entry must be an object")
        kind = raw.get("type")
        if kind not in SIGNER_TYPES:
            raise PolicyError(f"signer type must be one of {SIGNER_TYPES}, got {kind!r}")
        name = str(raw.get("name") or kind)
        if kind == "sigstore":
            identity, issuer = raw.get("identity"), raw.get("issuer")
            if not identity or not issuer:
                raise PolicyError(f"sigstore signer {name!r} needs 'identity' and 'issuer'")
            caller = raw.get("github_workflow", "")
            if not isinstance(caller, str) or (caller and (
                issuer != GITHUB_ISSUER or not caller.startswith("https://github.com/")
                or "/.github/workflows/" not in caller or "@" not in caller
            )):
                raise PolicyError(f"sigstore signer {name!r}: github_workflow needs an exact GitHub workflow URL and GitHub issuer")
            return cls(name, kind, identity=str(identity), issuer=str(issuer), github_workflow=caller)
        if kind == "certificate":
            chain = raw.get("certificate_chain")
            if isinstance(chain, str):
                chain = [chain]
            if not chain:
                raise PolicyError(f"certificate signer {name!r} needs 'certificate_chain'")
            return cls(name, kind, certificate_chain=tuple(str(_resolve(base, c)) for c in chain))
        key = raw.get("public_key")
        if not key:
            raise PolicyError(f"public_key signer {name!r} needs 'public_key'")
        return cls(name, kind, public_key=str(_resolve(base, key)))


@dataclass
class Policy:
    mode: str = "enforce"
    signers: list[Signer] = field(default_factory=list)
    skill_roots: list[str] = field(default_factory=list)
    allow_repo_signers: bool = False
    sources: list[str] = field(default_factory=list)
    revoked_skills: dict[str, str] = field(default_factory=dict)
    require_ca_issued: bool = False
    # False: only the organization's own keys approve skills. Nobody can add a personal key.
    allow_personal_approvals: bool = True
    # MCP servers. Never taken from a repository policy: a project may not approve its own servers.
    check_mcp_servers: bool = False
    approved_mcp_servers: dict[str, dict] = field(default_factory=dict)

    def fingerprint(self) -> str:
        material: dict[str, str] = {}
        for signer in self.signers:
            paths = signer.certificate_chain + ((signer.public_key,) if signer.public_key else ())
            for path in paths:
                try:
                    material[path] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
                except OSError as exc:
                    raise PolicyError(f"cannot read trust material {path}: {exc}") from exc
        blob = json.dumps(
            {"mode": self.mode, "signers": [s.__dict__ for s in self.signers],
             "trust_material": material, "revoked_skills": self.revoked_skills,
             "require_ca_issued": self.require_ca_issued},
            sort_keys=True,
        )
        return hashlib.sha256(blob.encode()).hexdigest()


def _resolve(base: Path, value: str) -> Path:
    p = Path(os.path.expanduser(str(value)))
    return p if p.is_absolute() else (base / p).resolve()


def system_policy_path() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "skillseal" / "policy.json"
    return Path("/etc/skillseal/policy.json")


def user_policy_path() -> Path:
    env = os.environ.get("SKILLSEAL_POLICY")
    if env:
        return Path(env).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "skillseal" / "policy.json"


def repo_policy_path(project: Path) -> Path:
    return project / ".skillseal" / "policy.json"


def _real_home() -> Path:
    """Home folder from the account database: $HOME can be set by a project."""
    try:
        import pwd

        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except (ImportError, KeyError, OSError):
        return Path(os.path.expanduser("~")).resolve()


def inside_project(path: Path, folders: list[Path]) -> Path | None:
    """The project that contains path, if any. A home folder kept in Git is not a project."""
    home = _real_home()
    target = Path(os.path.abspath(path))
    for folder in folders:
        top = project_chain(folder)[-1]
        if home.is_relative_to(top):
            continue
        if target.is_relative_to(top) or target.resolve().is_relative_to(top):
            return top
    return None


def _read(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PolicyError(f"cannot read policy {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise PolicyError(f"policy {path} must be a JSON object")
    return data


def _layer(data: dict, path: Path) -> Policy:
    mode = data.get("mode", "enforce")
    if mode not in MODES:
        raise PolicyError(f"{path}: mode must be one of {MODES}")
    require_ca_issued = data.get("require_ca_issued", False)
    if not isinstance(require_ca_issued, bool):
        raise PolicyError(f"{path}: require_ca_issued must be a boolean")
    allow_repo_signers = data.get("allow_repo_signers", False)
    if not isinstance(allow_repo_signers, bool):
        # bool("false") is True: a quoted value must not silently trust repository signers.
        raise PolicyError(f"{path}: allow_repo_signers must be true or false")
    raw_signers = data.get("trusted_signers", [])
    if not isinstance(raw_signers, list):
        raise PolicyError(f"{path}: trusted_signers must be a list")
    signers = [Signer.parse(s, path.parent) for s in raw_signers]
    roots = data.get("skill_roots", [])
    if not isinstance(roots, list) or not all(isinstance(r, str) and r for r in roots):
        raise PolicyError(f"{path}: skill_roots must be a list of folder paths")
    revoked = data.get("revoked_skills", {})
    if not isinstance(revoked, dict):
        raise PolicyError(f"{path}: revoked_skills must be an object mapping SHA256 digests to reasons")
    for digest, reason in revoked.items():
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise PolicyError(f"{path}: revoked_skills keys must be lowercase SHA256 hex digests")
        if not isinstance(reason, str) or not reason.strip():
            raise PolicyError(f"{path}: each revoked_skills entry needs a nonempty reason")
    personal = data.get("allow_personal_approvals", True)
    if not isinstance(personal, bool):
        raise PolicyError(f"{path}: allow_personal_approvals must be true or false")
    check_mcp = data.get("check_mcp_servers", False)
    if not isinstance(check_mcp, bool):
        raise PolicyError(f"{path}: check_mcp_servers must be true or false")
    servers = data.get("approved_mcp_servers", {})
    if not isinstance(servers, dict) or any(
        len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest) or not isinstance(entry, dict)
        for digest, entry in servers.items()
    ):
        raise PolicyError(f"{path}: approved_mcp_servers must map SHA256 digests to objects (see: skillseal mcp list --json)")
    return Policy(
        mode=mode,
        signers=signers,
        skill_roots=list(roots),
        allow_repo_signers=allow_repo_signers,
        sources=[str(path)],
        revoked_skills=dict(revoked),
        require_ca_issued=require_ca_issued,
        allow_personal_approvals=personal,
        check_mcp_servers=check_mcp,
        approved_mcp_servers=dict(servers),
    )


def _repo_policies(folders: list[Path]) -> list[Policy]:
    """The nearest repository policy of each folder, with skill_roots made absolute."""
    found: dict[str, Policy] = {}
    for start in folders:
        for folder in project_chain(start):
            path = repo_policy_path(folder)
            data = _read(path)
            if data is None:
                continue
            if str(path) not in found:
                policy = _layer(data, path)
                if folder != start.resolve():
                    # Written relative to the repository, not to the subfolder the agent is in.
                    policy.skill_roots = [str(_resolve(folder, r)) for r in policy.skill_roots]
                found[str(path)] = policy
            break
    return list(found.values())


def load_policy(project: Path | None = None, explicit: Path | None = None,
                also: list[Path] | None = None) -> Policy:
    """Build the effective policy. Raises PolicyError on any malformed layer.

    `also` lists more folders of the same agent session (see discover.session_dirs).
    """
    if explicit is not None:
        data = _read(explicit)
        if data is None:
            raise PolicyError(f"policy file not found: {explicit}")
        return _layer(data, explicit)

    folders = [project, *(also or [])] if project is not None else []
    authoritative: Policy | None = None
    system, user = system_policy_path(), user_policy_path()
    data = _read(system)
    if data is not None:
        authoritative = _layer(data, system)
    else:
        owner = inside_project(user, folders)
        if owner is not None:
            raise PolicyError(
                f"the environment (SKILLSEAL_POLICY, XDG_CONFIG_HOME or HOME) places the user policy at {user}, "
                f"inside the project {owner}; a project may not supply its own trust policy "
                "(for a one-off check use --policy)"
            )
        data = _read(user)
        if data is not None:
            authoritative = _layer(data, user)

    repos = _repo_policies(folders)
    # A repo must never be able to trust its own signer or relax the mode: without a
    # system or user policy, only its extra skill_roots are used (and nothing is trusted).
    merged = authoritative if authoritative is not None else Policy()
    for repo in repos:
        merged.skill_roots += [r for r in repo.skill_roots if r not in merged.skill_roots]
        if merged.allow_repo_signers:
            merged.signers += repo.signers
            merged.sources += repo.sources
    return merged
