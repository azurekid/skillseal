"""MCP servers: which ones an agent starts, and whether you approved exactly that.

An MCP server gives an agent tools. It is a program that runs on this computer, or an
address the agent talks to, and an agent's settings or a project's files name it. The
approval covers the whole entry: name, command, arguments, variables, headers and address.

A command such as `node server.js` means something else in every folder. An approval of a
program that a project or plugin brings along therefore counts in that folder only, and also
covers the files that the command names.

Approvals are kept in the user or system policy, never in a project. Nothing here starts or
contacts a server, so what a server does, and how it describes its tools, is not checked.

Locations and formats follow the vendors' documentation (2026-12).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from .discover import SKIP_DIRS, _main_checkout, project_chain
from .policy import Policy
from .text import printable

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

APPROVED, NEW, CHANGED, UNREADABLE = "approved", "new", "changed", "unreadable"
PROJECT, USER, PLUGIN = "project", "user", "plugin"

MAX_CONFIG_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 256 * 1024 * 1024
PLUGIN_DEPTH = 6
_TOGGLES = {"enabled", "disabled"}  # switching a server off and on is not a new version of it


@dataclass(frozen=True)
class Server:
    name: str
    source: Path  # the file that names it
    definition: dict = field(default_factory=dict, hash=False)
    folder: Path | None = None  # the project or plugin whose files it can run
    kind: str = USER
    agents: tuple[str, ...] = ()
    problem: str = ""  # why it cannot be checked at all


@dataclass(frozen=True)
class Checked:
    server: Server
    status: str
    digest: str = ""
    was: str = ""  # what was approved before, for a changed server

    @property
    def ok(self) -> bool:
        return self.status == APPROVED

    @property
    def why(self) -> str:
        if self.status == UNREADABLE:
            return f"It cannot be checked: {self.server.problem}"
        if self.status == CHANGED:
            return "It is different from what you approved" + (f": {self.was}" if self.was else "")
        return "New: you have not approved this MCP server"

    def to_dict(self) -> dict:
        return {"name": self.server.name, "source": str(self.server.source), "agents": list(self.server.agents),
                "kind": self.server.kind, "status": self.status, "digest": self.digest}


# --- reading settings ----------------------------------------------------------------------

_COMMENTS = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.S)
_COMMAS = re.compile(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])', re.S)


def _parse(path: Path, text: str) -> object:
    if path.suffix == ".toml":
        return tomllib.loads(text)
    try:
        return json.loads(text)
    except ValueError:  # most agents also accept comments and trailing commas
        text = _COMMENTS.sub(lambda m: m[0] if m[0][0] == '"' else " ", text)
        return json.loads(_COMMAS.sub(lambda m: m[0] if m[0][0] == '"' else "", text))


def _read(path: Path) -> tuple[dict, str]:
    """(content, problem). A missing file has neither."""
    problem = ""
    for attempt in range(2):
        try:
            if not path.is_file():
                return {}, ""
            if path.stat().st_size > MAX_CONFIG_BYTES:
                return {}, "the file is too large"
            text = path.read_text(encoding="utf-8-sig")
            data = _parse(path, text) if text.strip() else {}
            return (data, "") if isinstance(data, dict) else ({}, "the file has an unexpected form")
        except (OSError, ValueError, RecursionError) as exc:
            problem = printable(exc, 200)
        if not attempt:
            time.sleep(0.05)  # the agent may be writing it right now
    return {}, problem


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _strings(value: object) -> set[str]:
    return {v for v in value if isinstance(v, str)} if isinstance(value, list) else set()


def _runs_code(definition: dict) -> bool:
    return any(k in definition for k in ("command", "bundle")) or any("helper" in k.lower() for k in definition)


def _entries(raw: object, source: Path, kind: str, folder: Path | None = None, skip: Iterable[str] = ()) -> Iterator[Server]:
    """Servers in a {name: definition} object. No agent can start an entry that is not an object."""
    for name, definition in _dict(raw).items():
        if isinstance(definition, dict) and name not in skip:
            yield Server(name, source, definition, folder if _runs_code(definition) else None, kind)


def _broken(source: Path, problem: str, kind: str) -> list[Server]:
    return [Server(source.name, source, kind=kind, problem=problem)] if problem else []


def _homes(default: str, variable: str) -> list[Path]:
    """The agent's own folder. A variable moves it, and a project may have set that variable: read both."""
    moved = os.environ.get(variable, "")
    return list(dict.fromkeys([Path(os.path.expanduser(default)), *([Path(moved).expanduser()] if moved else [])]))


def _agreed(lists: list[set[str]]) -> set[str]:
    """Names on every list. If one place says a server is on, it counts as on."""
    return set.intersection(*lists) if lists else set()


# --- plugins ----------------------------------------------------------------------------------

_MANIFESTS = (".claude-plugin/plugin.json", ".codex-plugin/plugin.json", ".github/plugin/plugin.json", ".plugin/plugin.json", "plugin.json")
_PLUGIN_CONFIGS = (".mcp.json", "mcp.json", ".github/mcp.json")


def _is_plugin(folder: Path) -> bool:
    return any((folder / name).is_file() for name in (*_MANIFESTS, *_PLUGIN_CONFIGS))


def _plugins(base: Path) -> Iterator[Path]:
    """Plugin folders below base, visiting each real folder once."""
    level, visited = [base], set()
    for _ in range(PLUGIN_DEPTH + 1):
        below: list[Path] = []
        for folder in level:
            real = os.path.realpath(folder)
            if real in visited or (folder / ".orphaned_at").exists():  # Claude Code's mark for an old version
                continue
            visited.add(real)
            if folder != base and _is_plugin(folder):
                yield folder
                continue
            try:
                below += sorted(Path(e.path) for e in os.scandir(folder) if e.name not in SKIP_DIRS and e.is_dir())
            except OSError:
                continue
        level = below


def _plugin_servers(root: Path, off: Iterable[str] = ()) -> Iterator[Server]:
    names = {root.name}
    found: list[Server] = []
    for relative in _PLUGIN_CONFIGS:
        data, problem = _read(root / relative)
        found += _broken(root / relative, problem, PLUGIN)
        found += _entries(data.get("mcpServers", data), root / relative, PLUGIN, root)
    for relative in _MANIFESTS:
        manifest = root / relative
        data, problem = _read(manifest)
        found += _broken(manifest, problem, PLUGIN)
        if isinstance(data.get("name"), str):
            names.add(data["name"])
        declared = data.get("mcpServers")
        for item in declared if isinstance(declared, list) else [declared]:
            if isinstance(item, dict):
                found += _entries(item, manifest, PLUGIN, root)
            elif isinstance(item, str) and item.endswith(".json"):
                extra, problem = _read(root / item)
                found += _broken(root / item, problem, PLUGIN)
                found += _entries(extra.get("mcpServers", extra), root / item, PLUGIN, root)
            elif isinstance(item, str) and item:
                found.append(Server(item.rsplit("/", 1)[-1], manifest, {"bundle": item}, root, PLUGIN))
    hidden = {name.split(":", 2)[2] for name in off if name.startswith("plugin:") and name.count(":") >= 2 and name.split(":", 2)[1] in names}
    yield from (s for s in found if s.name not in hidden or s.problem)


# --- where each agent looks -----------------------------------------------------------------------

def _claude(folders: list[Path], started: Path) -> Iterator[Server]:
    homes = _homes("~/.claude", "CLAUDE_CONFIG_DIR")
    known = {os.path.normcase(os.path.normpath(f)): f for f in folders}
    for folder in folders:
        main = _main_checkout(folder)
        if main is not None:
            known.setdefault(os.path.normcase(os.path.normpath(main)), main)
    # Servers the user switched off. With two sets of settings (a project can add the second one),
    # both must say so.
    settings = [_strings(_read(h / "settings.json")[0].get("disabledMcpjsonServers"))
                for h in homes if (h / "settings.json").is_file()]
    states = []
    for config in dict.fromkeys([Path(os.path.expanduser("~/.claude.json")), *(h / ".claude.json" for h in homes)]):
        data, problem = _read(config)
        yield from _broken(config, problem, USER)
        if data:
            states.append((config, data, [(known[key], _dict(entry)) for path, entry in _dict(data.get("projects")).items()
                                          if (key := os.path.normcase(os.path.normpath(path))) in known]))

    def agreed(key: str) -> set[str]:
        return _agreed([_agreed([_strings(entry.get(key)) for _, entry in mine]) for _, _, mine in states])

    off = agreed("disabledMcpServers")
    # The agent certainly reads the project settings of the folder it was started in, but maybe not of folders above it.
    rejected = _agreed(settings) | agreed("disabledMcpjsonServers")
    for name in ("settings.json", "settings.local.json"):
        rejected |= _strings(_read(started / ".claude" / name)[0].get("disabledMcpjsonServers"))
    for config, data, mine in states:
        yield from _entries(data.get("mcpServers"), config, USER, skip=off)
        for folder, entry in mine:
            yield from _entries(entry.get("mcpServers"), config, USER, folder, off)
    for folder in folders:
        data, problem = _read(folder / ".mcp.json")
        yield from _broken(folder / ".mcp.json", problem, PROJECT)
        yield from _entries(data.get("mcpServers"), folder / ".mcp.json", PROJECT, folder, rejected)
    roots: dict[str, Path] = {}
    cache = os.environ.get("CLAUDE_CODE_PLUGIN_CACHE_DIR", "")
    for base in [*(h / "plugins" for h in homes), *([Path(cache).expanduser()] if cache else [])]:
        for installs in _dict(_read(base / "installed_plugins.json")[0].get("plugins")).values():
            for install in installs if isinstance(installs, list) else [installs]:
                path = _dict(install).get("installPath")
                if isinstance(path, str) and os.path.isabs(path) and os.path.isdir(path):
                    roots.setdefault(os.path.realpath(path), Path(path))
        for part in ("cache", "synced"):  # not "marketplaces": those are catalogs of plugins you did not install
            for root in _plugins(base / part):
                roots.setdefault(os.path.realpath(root), root)
    for skills in [*(h / "skills" for h in homes), *(f / ".claude/skills" for f in folders)]:
        for manifest in sorted(skills.glob("*/.claude-plugin/plugin.json")) if skills.is_dir() else []:
            roots.setdefault(os.path.realpath(manifest.parent.parent), manifest.parent.parent)
    for root in roots.values():
        yield from _plugin_servers(root, off)


def _vscode_profiles() -> list[Path]:
    if sys.platform == "darwin":
        base = Path(os.path.expanduser("~/Library/Application Support"))
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or os.path.expanduser("~/AppData/Roaming"))
    else:
        base = Path(os.path.expanduser("~/.config"))
    return [base / name / "User" / "mcp.json" for name in ("Code", "Code - Insiders")]


def _copilot(folders: list[Path], started: Path) -> Iterator[Server]:
    homes = _homes("~/.copilot", "COPILOT_HOME")
    off = _agreed([_strings(_read(h / "settings.json")[0].get("disabledMcpServers")) for h in homes if h.is_dir()])
    for config in (h / "mcp-config.json" for h in homes):
        data, problem = _read(config)
        yield from _broken(config, problem, USER)
        yield from _entries(data.get("mcpServers"), config, USER, skip=off)
    for folder in folders:
        for config in (folder / ".mcp.json", folder / ".github/mcp.json"):
            data, problem = _read(config)
            yield from _broken(config, problem, PROJECT)
            yield from _entries(data.get("mcpServers"), config, PROJECT, folder, off)
            # Copilot also accepts a file without the "mcpServers" level.
            bare = {k: v for k, v in data.items() if k != "mcpServers" and isinstance(v, dict) and ("command" in v or "url" in v)}
            yield from _entries(bare, config, PROJECT, folder, off)
    # VS Code can hand its own servers to Copilot. Copilot's "disabled" list may not apply to them.
    for config, folder in [*((f / ".vscode/mcp.json", f) for f in folders), *((p, None) for p in _vscode_profiles())]:
        data, problem = _read(config)
        yield from _broken(config, problem, PROJECT if folder else USER)
        yield from _entries(data.get("servers"), config, PROJECT if folder else USER, folder)
    for home in homes:
        for root in _plugins(home / "installed-plugins"):
            yield from _plugin_servers(root)


def _codex(folders: list[Path], started: Path) -> Iterator[Server]:
    homes = _homes("~/.codex", "CODEX_HOME")
    for config, folder in [*((h / "config.toml", None) for h in homes), *((f / ".codex/config.toml", f) for f in folders)]:
        data, problem = _read(config)
        servers = {n: d for n, d in _dict(data.get("mcp_servers")).items() if _dict(d).get("enabled") is not False}
        yield from _broken(config, problem, PROJECT if folder else USER)
        yield from _entries(servers, config, PROJECT if folder else USER, folder)
    for home in homes:
        for root in _plugins(home / "plugins"):
            yield from _plugin_servers(root)


def _gemini(folders: list[Path], started: Path) -> Iterator[Server]:
    home = Path(os.path.expanduser("~/.gemini"))
    off = _strings(_dict(_read(home / "settings.json")[0].get("mcp")).get("excluded"))
    for config, folder in [(home / "settings.json", None), *((f / ".gemini/settings.json", f) for f in folders)]:
        data, problem = _read(config)
        kind = PROJECT if folder else USER
        yield from _broken(config, problem, kind)
        yield from _entries(data.get("mcpServers"), config, kind, folder, off)
        command = _dict(data.get("mcp")).get("serverCommand")
        if isinstance(command, str) and command.strip():
            yield Server("mcp.serverCommand", config, {"command": command}, folder, kind)
    extensions = home / "extensions"
    for root in sorted(p for p in extensions.iterdir() if p.is_dir()) if extensions.is_dir() else []:
        install, _ = _read(root / ".gemini-extension-install.json")
        if install.get("type") == "link" and isinstance(install.get("source"), str):
            root = Path(install["source"])
        config = root / "gemini-extension.json"
        data, problem = _read(config)
        yield from _broken(config, problem, PLUGIN)
        yield from _entries(data.get("mcpServers"), config, PLUGIN, root, off)


def _opencode(folders: list[Path], started: Path) -> Iterator[Server]:
    names = ("opencode.json", "opencode.jsonc")
    places: list[tuple[Path, Path | None]] = []
    for home in _homes("~/.config/opencode", "OPENCODE_CONFIG_DIR"):
        places += [(home / n, None) for n in ("config.json", *names)]
    if os.environ.get("OPENCODE_CONFIG"):
        places.append((Path(os.environ["OPENCODE_CONFIG"]).expanduser(), None))
    places += [(f / part / n, f) for f in folders for part in ("", ".opencode") for n in names]
    for config, folder in places:
        data, problem = _read(config)
        kind = PROJECT if folder else USER
        yield from _broken(config, problem, kind)
        direct = _dict(data.get("mcp"))
        servers = _dict(direct.get("servers"))
        # Version 2 nests servers and uses "disabled"; version 1 lists them directly and uses "enabled".
        yield from _entries({n: d for n, d in servers.items() if _dict(d).get("disabled") is not True}, config, kind, folder)
        yield from _entries({n: d for n, d in direct.items() if ("command" in _dict(d) or "url" in _dict(d))
                             and _dict(d).get("enabled") is not False}, config, kind, folder)


_AGENTS = {"claude": _claude, "copilot": _copilot, "codex": _codex, "gemini": _gemini, "opencode": _opencode}


def find(agents: Iterable[str], dirs: list[Path]) -> list[Server]:
    """Every server that these agents can start in this session, once per entry.

    `dirs` are the session's folders, the one the agent was started in last (see discover.session_dirs).
    """
    folders = list(dict.fromkeys(folder for d in dirs for folder in project_chain(d)))
    found: dict[tuple, Server] = {}
    for agent in agents:
        for server in _AGENTS[agent](folders, dirs[-1].resolve()) if agent in _AGENTS else ():
            # The user's own settings are read first, so a home folder kept in Git is not taken for a project.
            key = (os.path.realpath(server.source), server.name, _canonical(server.definition), server.kind == PLUGIN)
            known = found.get(key)
            if known is None:
                found[key] = replace(server, agents=(agent,))
            elif agent not in known.agents:
                found[key] = replace(known, agents=(*known.agents, agent))
    return list(found.values())


# --- what exactly is approved -------------------------------------------------------------------------

_ROOTS = re.compile(r"\$\{(?:(?:CLAUDE_|COPILOT_)?PLUGIN_ROOT|CLAUDE_PROJECT_DIR|extensionPath|workspacePath|workspaceFolder|PWD)(?::-[^}]*)?\}")
_SEPARATORS = re.compile(r"\$\{(?:/|pathSeparator)\}")
_RUNNERS = {"npm", "pnpm", "yarn", "bun"}


def _canonical(definition: dict) -> str:
    return json.dumps({k: v for k, v in definition.items() if k not in _TOGGLES}, sort_keys=True, default=str)


def _split(text: str) -> list[str]:
    try:
        return shlex.split(text, posix=os.name != "nt")
    except ValueError:
        return text.split()


def _command(definition: dict) -> list[str]:
    """Command and arguments as one list, however the agent spells them."""
    command, args = definition.get("command"), definition.get("args")
    words = [str(w) for w in command] if isinstance(command, list) else [command] if isinstance(command, str) else []
    return words + ([str(w) for w in args] if isinstance(args, list) else _split(args) if isinstance(args, str) else [])


def _variables(definition: dict) -> dict[str, str]:
    return {str(k): str(v) for key in ("env", "environment") for k, v in _dict(definition.get(key)).items()}


def _headers(definition: dict) -> dict[str, str]:
    return {str(k): str(v) for key in ("headers", "http_headers", "requestInit") for k, v in _dict(definition.get(key)).items()}


def _helpers(definition: dict) -> list[str]:
    return [" ".join(map(str, v)) if isinstance(v, list) else str(v) for k, v in definition.items() if "helper" in k.lower() and v]


def _address(definition: dict) -> str:
    return next((str(definition[k]) for k in ("url", "httpUrl", "serverUrl", "tcp") if isinstance(definition.get(k), str)), "")


def local_files(server: Server) -> dict[str, Path]:
    """Files of the project or plugin that the entry names. Other files they load are not found."""
    if server.folder is None:
        return {}
    folder = server.folder

    def place(text: str) -> str:
        return _SEPARATORS.sub("/", _ROOTS.sub(lambda _: str(folder), text))

    words = _command(server.definition)
    names = [w for word in words for w in (word, word.partition("=")[2], *(_split(word) if " " in word else ()))]
    for text in (*_variables(server.definition).values(), *_helpers(server.definition)):
        names += _split(text) + [w.partition("=")[2] for w in _split(text)]
    for i, word in enumerate(words[:-1]):
        if word == "-m":  # python -m package.module
            module = words[i + 1].replace(".", "/")
            names += [f"{module}.py", f"{module}/__main__.py"]
    if words and re.sub(r"\.(cmd|exe)$", "", os.path.basename(words[0]).lower()) in _RUNNERS:
        names.append("package.json")  # its scripts are the real command
    if isinstance(server.definition.get("bundle"), str):
        names.append(server.definition["bundle"])
    bases = [folder]
    if isinstance(server.definition.get("cwd"), str):
        bases.insert(0, folder / place(server.definition["cwd"]))
    found: dict[str, Path] = {}
    real = os.path.realpath(folder)
    for name in dict.fromkeys(place(n) for n in names):
        if not name or len(name) > 1000 or "\0" in name or "://" in name:
            continue
        for base in bases:
            path = Path(os.path.normpath(base / name))
            try:
                inside = path.is_relative_to(folder) or Path(os.path.realpath(path)).is_relative_to(real)
                if inside and path.is_file():
                    found[Path(os.path.relpath(path, folder)).as_posix()] = path
            except (OSError, ValueError):
                continue
    return found


def _file_digest(path: Path) -> str:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"{path.name} is too large to check")
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def digests(server: Server) -> tuple[str, str]:
    """(the entry in this place, the same entry in any folder). They are equal if it has no local files to run."""
    files = {name: _file_digest(path) for name, path in local_files(server).items()}

    def digest(folder: Path | None) -> str:
        where = os.path.normcase(os.path.realpath(folder)) if folder else ""
        content = json.dumps({"name": server.name, "definition": _canonical(server.definition), "files": files, "folder": where},
                             sort_keys=True)
        return hashlib.sha256(b"skillseal-mcp-v1\0" + content.encode()).hexdigest()

    return digest(server.folder), digest(None)


def check(server: Server, policy: Policy) -> Checked:
    if server.problem:
        return Checked(server, UNREADABLE)
    try:
        here, anywhere = digests(server)
    except (OSError, ValueError) as exc:
        return Checked(replace(server, problem=printable(exc, 200)), UNREADABLE)
    if here in policy.approved_mcp_servers or anywhere in policy.approved_mcp_servers:
        return Checked(server, APPROVED, here)
    for entry in policy.approved_mcp_servers.values():
        if entry.get("name") == server.name and entry.get("source") == str(server.source):
            shown = summary(server)
            was = entry.get("summary", "")
            return Checked(server, CHANGED, here, f"it was {was}" if was and was != shown else
                           "a file it runs or one of its settings changed")
    return Checked(server, NEW, here)


def check_all(agents: Iterable[str], dirs: list[Path], policy: Policy) -> list[Checked]:
    return [check(server, policy) for server in find(agents, dirs)]


# --- what a person needs to know ---------------------------------------------------------------------------

_SECRET_NAME = re.compile(r"token|secret|passw|api[-_]?key|auth|credential|cookie|private[-_]?key|(?:^|[-_])(?:key|pat|pwd)$", re.I)
_SECRET_VALUE = re.compile(r"\b(?:gh[pousr]_|github_pat_|glpat-|sk-|xox[abprs]-|AKIA|npm_|eyJ)[\w.-]{8,}|\bBearer\s+[\w.~+/-]{8,}")
# A value that is taken from somewhere else. `${NAME:-default}` is not: the default can be the password.
_REFERENCE = re.compile(r"(?:(?:Bearer|Basic|token)\s+)?(?:\$\{(?:env:|input:)?[\w-]+\}|\$\w+|\{(?:env|file):[^}]*\}|%\w+%)", re.I)
_VARIABLE = re.compile(r"\$\{?\w|\{env:|\{file:|%\w+%")
_HOME = re.compile(r"\$\{?(?:HOME|USERPROFILE|APPDATA|LOCALAPPDATA)\b\}?|%(?:USERPROFILE|APPDATA|LOCALAPPDATA)%", re.I)
HIDDEN = "(hidden)"


def _is_secret(name: str, value: str) -> bool:
    if _REFERENCE.fullmatch(value.strip()):
        return False
    return bool(_SECRET_VALUE.search(value)) or (len(value) >= 8 and bool(_SECRET_NAME.search(name)))


def _shown_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return url.partition("?")[0]
    host = parts.netloc.rpartition("@")[2]
    query = "&".join(p.partition("=")[0] + "=" + HIDDEN for p in parts.query.split("&")) if parts.query else ""
    return f"{parts.scheme}://{host}{parts.path}" + (f"?{query}" if query else "") if parts.scheme else url


def _shown_command(words: list[str]) -> str:
    shown, previous = [], ""
    for word in words:
        name, equals, value = word.partition("=")
        if "://" in word:
            word = _shown_url(word)
        elif equals and _is_secret(name.lstrip("-"), value):
            word = f"{name}={HIDDEN}"
        elif _is_secret(previous.lstrip("-") if previous.startswith("-") else "", word):
            word = HIDDEN
        shown.append(f'"{word}"' if not word or re.search(r"\s", word) else word)
        previous = word
    return " ".join(shown)


def summary(server: Server) -> str:
    """The command or address in one line, without passwords."""
    definition = server.definition
    text = _shown_url(_address(definition)) if _address(definition) else _shown_command(_command(definition)) or str(definition.get("bundle", ""))
    return printable(text or "(no command or address)", 500)


def details(server: Server) -> list[tuple[str, str]]:
    """What a person should see before approving. Secrets are never shown."""
    definition = server.definition
    rows = [("Connects to" if _address(definition) else "Runs", summary(server))]
    for label, values in (("Variable", _variables(definition)), ("Header", _headers(definition))):
        rows += [(label, printable(f"{name} = {HIDDEN if _is_secret(name, value) else value}", 300)) for name, value in values.items()]
    rows += [("Also runs", printable(_shown_command(_split(helper)), 300)) for helper in _helpers(definition)]
    if definition.get("cwd"):
        rows.append(("In folder", printable(definition["cwd"], 300)))
    files = list(local_files(server))
    if files:
        rows.append(("Checked files", printable(", ".join(files), 300)))
    return rows


@dataclass(frozen=True)
class Notice:
    rule: str
    severity: str
    text: str
    place: str = ""


TEXTS = {
    "SS601": "Can download a newer version by itself, so it can change after you approve it",
    "SS602": "Sends data without encryption",
    "SS603": "Has a password or key written in a file of the project",
    "SS604": "Changes how programs on this computer start",
    "SS605": "Runs commands through a command shell",
    "SS606": "Its tools may run without asking you first",
    "SS607": "Its program or address depends on a setting that can change after you approve it",
    "SS608": "Is a package that Skillseal cannot look into",
}
RISKS = {
    "SS601": "The maker, or someone who breaks in there, can send you a different program tomorrow without a new question.",
    "SS602": "Others on the network can read and change what your agent sends and receives.",
    "SS603": "Everyone who gets this project also gets the password or key.",
    "SS604": "Another program than the one you see here can be started.",
    "SS605": "What really runs can be different from what it looks like.",
    "SS606": "Your agent can change or send things with these tools before you notice.",
    "SS607": "Someone who changes that setting decides which program or service your agent uses.",
    "SS608": "You approve a program that nobody looked at.",
}
_LOADERS = {"node_options", "ld_preload", "ld_library_path", "dyld_insert_libraries", "dyld_library_path", "pythonpath",
            "pythonstartup", "bash_env", "path", "npm_config_registry", "pip_index_url", "uv_index_url", "uv_default_index"}
_SHELLS = {"sh", "bash", "zsh", "dash", "fish", "powershell", "pwsh"}
_NPM_PINNED = re.compile(r"(?:@[^/@]+/)?[^/@]+@v?\d+\.\d+\.\d+(?:[-+][\w.+-]+)?")
_PY_PINNED = re.compile(r"[\w.-]+(?:\[[\w,.-]+\])?(?:==|@)v?\d[\w.+!-]*")
_COMMIT = re.compile(r"[#@][0-9a-f]{40}\b")
_DOCKER_VALUES = {"-e", "--env", "--env-file", "-v", "--volume", "--mount", "--name", "--network", "--net", "-p", "--publish",
                  "-w", "--workdir", "-u", "--user", "--entrypoint", "--platform", "--add-host", "-l", "--label", "--pull",
                  "-m", "--memory", "--cpus", "-h", "--hostname", "--cap-add", "--cap-drop", "--security-opt", "--gpus", "--tmpfs"}
_PY_VALUES = {"--python", "-p", "--index-url", "--default-index", "--index", "--extra-index-url", "--directory", "--project", "--env-file"}
_PY_PACKAGES = {"--from", "--with", "--spec"}
_NPM_VALUES = {"--registry", "--cache", "--prefix", "-c", "--call", "--userconfig"}
_NPM_PACKAGES = {"-p", "--package"}


def _program(word: str) -> str:
    return re.sub(r"\.(?:exe|cmd|bat|ps1)$", "", re.split(r"[\\/]", word)[-1].lower())


def _unwrapped(words: list[str]) -> list[str]:
    """Without `cmd /c` and `env A=b` in front."""
    while words:
        if _program(words[0]) == "cmd" and len(words) > 2 and words[1].lower() in ("/c", "/k"):
            words = words[2:] if len(words) > 3 else _split(words[2])
        elif _program(words[0]) == "env":
            words = words[1:]
            while words and (words[0].startswith("-") or "=" in words[0]):
                words = words[1:]
        else:
            break
    return words


def _requested(words: list[str], values: set[str], packages: set[str]) -> list[str]:
    """Packages named by options, or else by the first word that is not an option."""
    named: list[str] = []
    i = 0
    while i < len(words):
        name, equals, value = words[i].partition("=")
        if name in packages:
            named.append(value if equals else words[i + 1] if i + 1 < len(words) else "")
            i += 1 if equals else 2
        elif name.startswith("-"):
            i += 2 if name in values and not equals else 1
        else:
            return named or [words[i]]
    return named


def _floating(words: list[str]) -> bool:
    """Does this command fetch whatever version is the newest at that moment?"""
    words = _unwrapped(words)
    if not words:
        return False
    program, rest = _program(words[0]), words[1:]
    first = rest[0] if rest else ""
    if (program == "npm" and first in ("exec", "x")) or (program in ("pnpm", "yarn") and first == "dlx") or (program == "bun" and first == "x"):
        program, rest = "npx", rest[1:]
    elif program == "uv" and rest[:2] == ["tool", "run"]:
        program, rest = "uvx", rest[2:]
    elif program == "pipx" and first == "run":
        program, rest = "uvx", rest[1:]
    if program in ("npx", "bunx", "pnpx"):
        wanted, pinned = _requested(rest, _NPM_VALUES, _NPM_PACKAGES), _NPM_PINNED
    elif program == "uvx":
        wanted, pinned = _requested(rest, _PY_VALUES, _PY_PACKAGES), _PY_PINNED
    elif program in ("docker", "podman") and "run" in rest:
        image = (_requested(rest[rest.index("run") + 1:], _DOCKER_VALUES, set()) or [""])[0]
        tag = image.rsplit("/", 1)[-1].partition(":")[2]
        return "@sha256:" not in image and not re.search(r"\d", tag)
    else:
        return False
    return any(not (pinned.fullmatch(w) or _COMMIT.search(w) or w.startswith((".", "/"))) for w in wanted)


def warnings(server: Server) -> list[Notice]:
    """Things worth knowing, worst first. HIGH and CRITICAL are refused, as for skills."""
    from .review import PLAIN
    from .scan import ScanConfig, ScanError, _scan_text_line, scan_file

    if server.problem:
        return []
    definition, found = server.definition, []

    def add(rule: str, severity: str = "MEDIUM") -> None:
        found.append(Notice(rule, severity, TEXTS[rule]))

    words = _command(definition)
    if len(words) == 1 and " " in words[0]:
        words = _split(words[0])
    bare, address = _unwrapped(words), _address(definition)
    if _floating(words):
        add("SS601")
    if re.match(r"(?:http|ws)://(?!(?:localhost|127\.\d+\.\d+\.\d+|\[::1\])(?:[:/]|$))", address, re.I):
        add("SS602")
    private = {**_variables(definition), **_headers(definition)}
    if server.kind == PROJECT and any(_is_secret(name, value) for name, value in private.items()):
        add("SS603")
    if any(name.lower() in _LOADERS for name in _variables(definition)):
        add("SS604")
    if bare and _program(bare[0]) in _SHELLS and len(bare) > 1 and not os.path.splitext(bare[1])[1]:
        add("SS605")
    if definition.get("trust") is True or definition.get("autoApprove") or definition.get("alwaysAllow"):
        add("SS606")
    program = _HOME.sub("", _SEPARATORS.sub("", _ROOTS.sub("", bare[0]))) if bare else ""
    if _VARIABLE.search(program) or re.match(r"(?:\w+://)?[^/]*(?:\$\{|\{env:)", address):
        add("SS607")
    if "bundle" in definition:
        add("SS608")
    for text in (" ".join(words), address, *_variables(definition).values(), *_helpers(definition)):
        for rule, severity, note in _scan_text_line(text, ScanConfig()) if text else ():
            if severity != "LOW":
                found.append(Notice(rule, severity, PLAIN.get(rule, printable(note, 200))))
    for name, path in local_files(server).items():
        try:
            results = scan_file(path)
        except ScanError:
            continue
        found += [Notice(f.rule, f.severity, PLAIN.get(f.rule, printable(f.description, 200)), f"{name} line {f.line}")
                  for f in results if f.severity != "LOW"]
    order = {"CRITICAL": 0, "HIGH": 1}
    return sorted(dict.fromkeys(found), key=lambda w: order.get(w.severity, 2))


def refused(found: list[Notice]) -> bool:
    return any(w.severity in ("HIGH", "CRITICAL") for w in found)


def line_of(server: Server) -> int:
    """Where the entry starts in its file, or 1."""
    try:
        lines = server.source.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return 1
    wanted = (json.dumps(server.name), json.dumps(server.name, ensure_ascii=False), f"mcp_servers.{server.name}]")
    return next((i for i, line in enumerate(lines, start=1) if any(w in line for w in wanted)), 1)


def how_to_remove(server: Server) -> str:
    if server.kind == PLUGIN:
        return "Uninstall or disable the plugin that brings it."
    return f"Remove its entry from {server.source}, or switch the server off in your agent."


# --- changing the policy --------------------------------------------------------------------------------------

def _change(edit) -> None:
    from .policy import system_policy_path, user_policy_path
    from .setup import SetupError, _atomic, _json

    if system_policy_path().exists():
        raise SetupError("Your organization decides which MCP servers are approved. Ask your administrator.")
    target = user_policy_path().expanduser().absolute()
    if target.is_symlink():
        raise SetupError(f"Refusing a symbolic-link settings path: {target}")
    if not target.is_file():
        raise SetupError("Set up Skillseal first.")
    raw = json.loads(target.read_text(encoding="utf-8"))
    edit(raw)
    _atomic(target, _json(raw))


def set_checking(on: bool) -> None:
    _change(lambda raw: raw.update(check_mcp_servers=on))


def approve(checked: Checked, anywhere: bool = False) -> None:
    """Approve what was shown. Replaces an earlier approval of the same entry, so going back needs a new one."""
    from .setup import SetupError

    server = checked.server
    if server.problem or not checked.digest:
        raise SetupError(checked.why)
    if refused(warnings(server)):
        raise SetupError(f"Skillseal will not approve {printable(server.name)}: it has serious warnings.")
    here, everywhere = digests(server)
    if here != checked.digest:
        raise SetupError(f"{printable(server.name)} changed while you were reviewing it. Review it again.")

    def edit(raw: dict) -> None:
        kept = {d: e for d, e in _dict(raw.get("approved_mcp_servers")).items()
                if not (_dict(e).get("name") == server.name and _dict(e).get("source") == str(server.source))}
        kept[everywhere if anywhere else here] = {"name": server.name, "source": str(server.source), "summary": summary(server)}
        raw["approved_mcp_servers"] = kept

    _change(edit)


def withdraw(checked: Checked) -> None:
    here, everywhere = digests(checked.server)

    def edit(raw: dict) -> None:
        raw["approved_mcp_servers"] = {d: e for d, e in _dict(raw.get("approved_mcp_servers")).items() if d not in (here, everywhere)}

    _change(edit)
