"""Opt-in AgentLens file scanning. No repository content is uploaded by default.

Several skills are uploaded together, so an approval run normally costs one
AgentLens request instead of one per skill (the public service rate-limits
scans). Results stay per skill: a problem in one skill never fails another.

Files AgentLens does not inspect (binaries, unsupported types, very long lines)
are scanned with the local heuristics instead and reported in one LOW note per
skill. SKILL.md itself must be inspected by AgentLens, or the scan fails.

Inside the GitHub Action the scanner still runs once per skill. The action
names every selected skill in ``SKILLSEAL_SCAN_BATCH`` and a run-scoped cache
file in ``SKILLSEAL_SCAN_CACHE``: the first scan uploads the whole batch, later
scans read their result, bound to each skill's exact content digest.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from . import SIGNATURE_FILE, SKILL_FILE
from .cache import skill_digest
from .scan import SEVERITIES, Finding, ScanError
from .verify import _walk

MAX_FILES = 500
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 5 * 1024 * 1024
MAX_RETRY_AFTER = 30  # seconds; longer waits (quota exhausted) are reported, not slept through
RETRIES = 3
BATCH_ENV = "SKILLSEAL_SCAN_BATCH"
CACHE_ENV = "SKILLSEAL_SCAN_CACHE"


def _check_url(url: str) -> None:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment):
        raise ScanError("AgentLens URL must be an HTTPS base URL without credentials, query or fragment")


MAX_LINE = 8192  # AgentLens rejects a whole upload with a longer line


@dataclass
class RemoteResult:
    findings: list[Finding]
    uninspected: list[str]  # relative paths AgentLens did not inspect; scan them locally


@dataclass
class _Skill:
    path: Path
    digest: str
    files: list[tuple[str, bytes]]  # (relative path, content) to upload
    local: list[str]  # relative paths AgentLens cannot accept

    @property
    def size(self) -> int:
        return sum(len(content) for _, content in self.files)


def _inspectable(content: bytes) -> bool:
    """Whether AgentLens can decode the file: UTF-8 text, no NUL, no overlong line."""
    if len(content) > MAX_FILE_BYTES:
        return False
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    return "\x00" not in text and all(len(line) <= MAX_LINE for line in text.splitlines())


def _collect(skill_dir: Path) -> _Skill:
    if not (skill_dir / SKILL_FILE).is_file():
        raise ScanError(f"{skill_dir} has no {SKILL_FILE}")
    paths, problems = _walk(skill_dir)
    problems = [problem for problem in problems if not problem.startswith("git metadata not allowed: ")]
    if problems:
        raise ScanError("; ".join(problems))
    paths = sorted(path for path in paths if Path(path).name != SIGNATURE_FILE
                   and not any(part.lower() == ".git" for part in Path(path).parts))
    if not paths or len(paths) > 500:
        raise ScanError("AgentLens requires between 1 and 500 files per skill")

    boundary = "skillseal-" + uuid.uuid4().hex
    parts = []
    for name, value in (("discover", "true"), ("include_workflows", "false")):
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    submitted: dict[str, Path] = {}
    total = 0
    for relative in paths:
        if any(char in relative for char in ('"', "\r", "\n", "\\")):
            raise ScanError(f"unsupported AgentLens upload filename: {relative!r}")
        try:
            content = (skill_dir / relative).read_bytes()
        except OSError as exc:
            raise ScanError(f"cannot read {skill_dir / relative}: {exc}") from exc
        if _inspectable(content):
            files.append((relative, content))
        elif relative == SKILL_FILE:
            if len(content) > MAX_FILE_BYTES:
                raise ScanError(f"AgentLens accepts at most 256 KiB per file: {relative}")
            raise ScanError(f"{SKILL_FILE} must be UTF-8 text with lines of at most {MAX_LINE} characters")
        else:
            local.append(relative)
    skill = _Skill(skill_dir, skill_digest(skill_dir, paths), files, local)
    if skill.size > MAX_TOTAL_BYTES:
        raise ScanError("AgentLens accepts at most 5 MiB per skill")
    return skill


def _chunks(skills: list[_Skill]) -> list[list[_Skill]]:
    """Pack whole skills into as few requests as AgentLens's per-request limits allow."""
    chunks: list[list[_Skill]] = []
    files = size = 0
    for skill in skills:
        if not chunks or files + len(skill.files) > MAX_FILES or size + skill.size > MAX_TOTAL_BYTES:
            chunks.append([])
            files = size = 0
        chunks[-1].append(skill)
        files += len(skill.files)
        size += skill.size
    return chunks


def _post(url: str, body: bytes, content_type: str) -> object:
    request = Request(url.rstrip("/") + "/api/scan/files", data=body, method="POST",
                      headers={"Content-Type": content_type, "Accept": "application/json"})
    for attempt in range(RETRIES + 1):
        try:
            with urlopen(request, timeout=120) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code != 429:
                raise ScanError(f"AgentLens scan failed: HTTP {exc.code}") from exc
            try:
                wait = int(exc.headers.get("Retry-After", ""))
            except (TypeError, ValueError):
                wait = MAX_RETRY_AFTER + 1
            if wait > MAX_RETRY_AFTER or attempt == RETRIES:
                raise ScanError(f"AgentLens rate limit reached; retry after {wait} seconds") from exc
            time.sleep(max(wait, 1))
        except (URLError, OSError, ValueError, HTTPException) as exc:
            raise ScanError(f"AgentLens scan failed: {exc}") from exc
    raise AssertionError("unreachable")


def _upload(url: str, chunk: list[_Skill]) -> dict[Path, RemoteResult | ScanError]:
    boundary = "skillseal-" + uuid.uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in (("discover", "true"), ("include_workflows", "false"))
    ]
    submitted: dict[str, tuple[Path, str]] = {}  # upload name -> (skill folder, relative path)
    used: set[str] = set()
    for skill in chunk:
        base = skill.path.resolve().name
        prefix, n = base, 1
        while prefix.casefold() in used:  # two skills with the same folder name
            n += 1
            prefix = f"{base}-{n}"
        used.add(prefix.casefold())
        for relative, content in skill.files:
            name = f"{prefix}/{relative}"
            submitted[name] = (skill.path, relative)
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n".encode() + content + b"\r\n"
            )
    parts.append(f"--{boundary}--\r\n".encode())
    report = _post(url, b"".join(parts), f"multipart/form-data; boundary={boundary}")

    if (not isinstance(report, dict) or report.get("status") not in ("complete", "partial")
            or not isinstance(report.get("skipped"), list)):
        raise ScanError("AgentLens did not return a complete scan with no skipped files")
    # A skipped entry naming one uploaded file affects that file only (it is rescanned locally);
    # anything else means the scan as a whole is incomplete.
    partial: set[str] = set()
    for entry in report["skipped"]:
        match = re.fullmatch(r"(.+) \(([^()]*)\)", entry) if isinstance(entry, str) else None
        if not match or match.group(1) not in submitted:
            raise ScanError("AgentLens did not return a complete scan with no skipped files")
        partial.add(match.group(1))
    if report["status"] == "partial" and not partial:
        raise ScanError("AgentLens did not return a complete scan with no skipped files")
    files = report.get("files")
    if not isinstance(files, list):
        raise ScanError("AgentLens response has no file results")
    seen: set[str] = set()
    findings: dict[Path, list[Finding]] = {skill.path: [] for skill in chunk}
    for file in files:
        if not isinstance(file, dict):
            raise ScanError("AgentLens returned an invalid file result")
        name = file.get("path")
        hits = file.get("findings")
        if not isinstance(name, str) or name not in submitted or name in seen or not isinstance(hits, list):
            raise ScanError("AgentLens returned unexpected, duplicate or invalid file results")
        seen.add(name)
        skill_path, relative = submitted[name]
        for hit in hits:
            if not isinstance(hit, dict):
                raise ScanError("AgentLens returned an invalid finding")
            severity, line, rule, message = (hit.get(key) for key in ("severity", "line", "rule", "message"))
            # Line 0 is a file-level finding.
            if (severity not in SEVERITIES or type(line) is not int or line < 0
                    or not isinstance(rule, str) or not rule
                    or not isinstance(message, str) or not message):
                raise ScanError("AgentLens returned an invalid finding")
            findings[skill_path].append(Finding(skill_path / relative, line, severity, f"{rule}: {message}", rule))
    results: dict[Path, RemoteResult | ScanError] = {}
    for skill in chunk:
        unseen = sorted(relative for name, (path, relative) in submitted.items()
                        if path == skill.path and (name not in seen or name in partial))
        if SKILL_FILE in unseen:
            results[skill.path] = ScanError(f"AgentLens did not inspect {SKILL_FILE}")
        else:
            results[skill.path] = RemoteResult(findings[skill.path], sorted(skill.local + unseen))
    return results


def scan_agentlens_many(skill_dirs: list[Path], url: str) -> dict[Path, RemoteResult | ScanError]:
    """Scan several skills in as few requests as possible; each result is per skill."""
    _check_url(url)
    results: dict[Path, RemoteResult | ScanError] = {}
    ready: list[_Skill] = []
    for skill_dir in skill_dirs:
        try:
            ready.append(_collect(skill_dir))
        except ScanError as exc:
            results[skill_dir] = exc
    for chunk in _chunks(ready):
        try:
            results.update(_upload(url, chunk))
        except ScanError as exc:
            results.update({skill.path: exc for skill in chunk})
    return results


def scan_agentlens(skill_dir: Path, url: str) -> RemoteResult:
    result = scan_agentlens_many([skill_dir], url)[skill_dir]
    if isinstance(result, ScanError):
        raise result
    return result


# --- run-scoped batching for the GitHub Action ---------------------------------

def _key(path: Path) -> str:
    return str(path.resolve())


def _encode(result: RemoteResult | ScanError, skill: Path) -> dict:
    if isinstance(result, ScanError):
        return {"error": str(result)}
    return {"uninspected": result.uninspected,
            "findings": [{"relative": f.path.relative_to(skill).as_posix(), "line": f.line, "severity": f.severity,
                          "description": f.description, "rule": f.rule} for f in result.findings]}


def _decode(entry: dict, skill: Path) -> RemoteResult | ScanError:
    if "error" in entry:
        return ScanError(entry["error"])
    return RemoteResult([Finding(skill / f["relative"], f["line"], f["severity"], f["description"], f["rule"])
                         for f in entry["findings"]], list(entry["uninspected"]))


def scan_agentlens_batched(skill_dirs: list[Path], url: str) -> dict[Path, RemoteResult | ScanError]:
    """Like scan_agentlens_many, sharing one upload across the scanner calls of a run when the
    action provides SKILLSEAL_SCAN_BATCH and SKILLSEAL_SCAN_CACHE."""
    cache_file = os.environ.get(CACHE_ENV)
    try:
        batch = [Path(p) for p in json.loads(os.environ.get(BATCH_ENV, "[]"))]
    except (ValueError, TypeError):
        batch = []
    if not cache_file or not batch:
        return scan_agentlens_many(skill_dirs, url)
    _check_url(url)

    try:
        cached = json.loads(Path(cache_file).read_text(encoding="utf-8"))
        if not isinstance(cached, dict) or cached.get("url") != url:
            cached = {"url": url, "skills": {}}
    except (OSError, ValueError):
        cached = {"url": url, "skills": {}}

    def current(skill: Path) -> str | None:
        """Digest of the skill on disk now, or None if it cannot be read like a signed skill."""
        try:
            files, problems = _walk(skill)
            return None if problems else skill_digest(skill, files)
        except OSError:
            return None

    results: dict[Path, RemoteResult | ScanError] = {}
    missing = []
    for skill in skill_dirs:
        entry = cached["skills"].get(_key(skill))
        digest = current(skill)
        if entry and digest is not None and entry.get("digest") == digest:
            results[skill] = _decode(entry, skill)
        else:
            missing.append(skill)
    if missing:
        wanted = {_key(s): s for s in missing}
        for skill in batch:
            entry = cached["skills"].get(_key(skill))
            if _key(skill) not in wanted and not (entry and entry.get("digest") == current(skill)):
                wanted[_key(skill)] = skill
        fresh = scan_agentlens_many(list(wanted.values()), url)
        for skill, result in fresh.items():
            digest = current(skill)
            if digest is not None:
                cached["skills"][_key(skill)] = {"digest": digest, **_encode(result, skill)}
        try:
            Path(cache_file).write_text(json.dumps(cached), encoding="utf-8")
        except OSError:
            pass  # caching only saves requests; results below are still correct
        for skill in missing:
            results[skill] = fresh[wanted[_key(skill)]]
    return results
