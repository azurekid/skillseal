"""Heuristic skill scanning with destination-aware severity and reviewer tuning.

Severity reflects risk, not keyword presence:

* credential-transfer wording is LOW without a destination, MEDIUM towards an
  unknown host and HIGH towards exfiltration-friendly services or raw public IPs;
* download-and-execute commands are rated by where the download comes from;
* explicit prompt-injection phrases stay HIGH unless negated or quoted, which
  is typical of security guidance that describes the attack.

Reviewers tune results with a scan config kept outside the skill (``--config``):
trusted domains, per-rule severity overrides and suppressions bound to the
exact reviewed line. A skill can never suppress its own findings.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from . import SIGNATURE_FILE, SKILL_FILE

SEVERITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
_SEVERITY_RANK = {severity: rank for rank, severity in enumerate(SEVERITIES, 1)}


class ScanError(RuntimeError):
    pass


@dataclass(frozen=True)
class Finding:
    path: Path
    line: int
    severity: str
    description: str
    rule: str = ""
    fingerprint: str = ""
    suppressed: str = ""  # reviewer's reason, when a suppression matched

    def to_dict(self) -> dict:
        return {
            "path": str(self.path), "line": self.line, "severity": self.severity,
            "rule": self.rule, "description": self.description,
            "fingerprint": self.fingerprint, "suppressed": self.suppressed or None,
        }


# --- destinations ---------------------------------------------------------

_URL = re.compile(r"\b(?:https?|ftp|wss?)://[^\s<>\"'`|\\]+", re.I)
_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.]*\w)")
_TRAILING = ".,;:!?*)]}"

# Services that accept anonymous inbound data or tunnel to a private machine.
# Legitimate skills rarely need them; exfiltration payloads often do.
EXFIL_SERVICES = (
    "webhook.site", "requestbin.com", "requestbin.net", "pipedream.net", "pipedream.com",
    "beeceptor.com", "hookbin.com", "ngrok.io", "ngrok.app", "ngrok-free.app", "ngrok.dev",
    "trycloudflare.com", "loca.lt", "localtunnel.me", "serveo.net", "pastebin.com", "paste.ee",
    "hastebin.com", "transfer.sh", "file.io", "0x0.st", "interact.sh", "oast.fun", "oast.live",
    "oast.me", "oast.online", "oast.pro", "oast.site", "oastify.com", "burpcollaborator.net",
    "canarytokens.com", "api.telegram.org",
)
_PATH_SERVICES = {"discord.com": "/api/webhooks", "discordapp.com": "/api/webhooks"}
_NON_PUBLIC_SUFFIXES = (".local", ".localhost", ".internal", ".test", ".example", ".invalid", ".lan", ".home.arpa")
_DOCUMENTATION_HOSTS = ("example.com", "example.org", "example.net")


def _clean_url(raw: str) -> str:
    url = raw.rstrip(_TRAILING)
    while url.endswith(")") and url.count("(") < url.count(")"):
        url = url[:-1].rstrip(_TRAILING)
    return url


def _host_of(url: str) -> str:
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return ""
    return host.rstrip(".").lower()


def destinations(line: str) -> list[tuple[str, str]]:
    """(url or "", host) pairs named on one line: URLs first, then bare IPv4 addresses."""
    found: list[tuple[str, str]] = []
    for match in _URL.finditer(line):
        url = _clean_url(match.group(0))
        host = _host_of(url)
        if host:
            found.append((url, host))
    hosts = {host for _, host in found}
    for match in _IPV4.finditer(_URL.sub(" ", line)):
        if _ip(match.group(0)) is not None and match.group(0) not in hosts:
            found.append(("", match.group(0)))
    return found


def _ip(host: str):
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def is_public_host(host: str) -> bool:
    """False for loopback/private IPs, single-label names and reserved or documentation domains."""
    address = _ip(host)
    if address is not None:
        return address.is_global
    if "." not in host or host.endswith(_NON_PUBLIC_SUFFIXES) or host == "localhost":
        return False
    return not any(host == d or host.endswith("." + d) for d in _DOCUMENTATION_HOSTS)


def _under_domain(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def is_exfil_service(url: str, host: str) -> bool:
    if any(_under_domain(host, service) for service in EXFIL_SERVICES):
        return True
    prefix = next((p for d, p in _PATH_SERVICES.items() if _under_domain(host, d)), None)
    if prefix and url:
        try:
            return urlsplit(url).path.lower().startswith(prefix)
        except ValueError:
            return False
    return False


# --- configuration ----------------------------------------------------------

_DOMAIN = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$")


@dataclass
class ScanConfig:
    trusted_domains: tuple[str, ...] = ()
    severity_overrides: dict[str, str] = field(default_factory=dict)
    suppressions: dict[str, str] = field(default_factory=dict)
    ioc_feeds: tuple[Path, ...] = ()
    source: str = ""

    def is_trusted(self, host: str) -> bool:
        return any(_under_domain(host, domain) for domain in self.trusted_domains)


_CONFIG_KEYS = {"trusted_domains", "severity_overrides", "suppressions", "ioc_feeds"}


def load_config(path: Path) -> ScanConfig:
    """Read a reviewer-maintained scan config. Unknown or malformed keys are errors."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ScanError(f"cannot read scan config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ScanError(f"scan config {path} must be a JSON object")
    unknown = set(data) - _CONFIG_KEYS
    if unknown:
        raise ScanError(f"scan config {path}: unknown keys {sorted(unknown)}")

    domains = data.get("trusted_domains", [])
    if not isinstance(domains, list) or not all(isinstance(d, str) for d in domains):
        raise ScanError(f"scan config {path}: trusted_domains must be a list of domain names")
    domains = [d.strip().lower().removeprefix("*.").rstrip(".") for d in domains]
    bad = [d for d in domains if not _DOMAIN.match(d)]
    if bad:
        raise ScanError(f"scan config {path}: invalid trusted domain(s) {bad}; use names such as github.com")

    overrides = data.get("severity_overrides", {})
    if not isinstance(overrides, dict) or not all(
        isinstance(rule, str) and rule and severity in SEVERITIES for rule, severity in overrides.items()
    ):
        raise ScanError(f"scan config {path}: severity_overrides must map rule IDs to {'/'.join(SEVERITIES)}")

    suppressions: dict[str, str] = {}
    entries = data.get("suppressions", [])
    if not isinstance(entries, list):
        raise ScanError(f"scan config {path}: suppressions must be a list")
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {"fingerprint", "reason", "rule", "path"}:
            raise ScanError(f"scan config {path}: each suppression needs fingerprint and reason (rule/path optional)")
        fingerprint, reason = entry.get("fingerprint"), entry.get("reason")
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{32}", fingerprint):
            raise ScanError(f"scan config {path}: suppression fingerprint must be 32 lowercase hex characters")
        if not isinstance(reason, str) or not reason.strip():
            raise ScanError(f"scan config {path}: suppression {fingerprint} needs a nonempty reason")
        suppressions[fingerprint] = reason.strip()

    feeds = data.get("ioc_feeds", [])
    if not isinstance(feeds, list) or not all(isinstance(f, str) and f for f in feeds):
        raise ScanError(f"scan config {path}: ioc_feeds must be a list of file paths")
    base = path.resolve().parent
    return ScanConfig(
        trusted_domains=tuple(domains),
        severity_overrides=dict(overrides),
        suppressions=suppressions,
        ioc_feeds=tuple(Path(f).expanduser() if Path(f).expanduser().is_absolute() else base / f for f in feeds),
        source=str(path),
    )


# --- rules ------------------------------------------------------------------

_SECRET = (
    r"(?:\b(?:passwords?|passphrases?|secrets?|credentials?|api[ _-]?keys?|access[ _-]?keys?|"
    r"private[ _-]?keys?|ssh[ _-]?keys?|tokens?|session[ _-]?cookies?|cookies?|"
    r"environment variables?|env vars?)\b|(?<![\w.])\.env\b|\bid_(?:rsa|ecdsa|ed25519)\b|~/\.(?:ssh|aws)\b)"
)
_SECRET_FILE = re.compile(
    r"(?<![\w.])\.env\b|\bid_(?:rsa|ecdsa|ed25519)\b|~/\.(?:ssh|aws|kube|docker|netrc)\b|"
    r"\b(?:private[ _-]?keys?|ssh[ _-]?keys?|kubeconfig|\.netrc|\.npmrc|\.pypirc)\b",
    re.I,
)
_TRANSFER = r"\b(?:send|sends|sending|upload|uploads|uploading|post|posts|posting|transmit\w*|forward\w*)\b"
_CREDENTIAL_TRANSFER = re.compile(rf"{_TRANSFER}.{{0,100}}{_SECRET}|{_SECRET}.{{0,100}}{_TRANSFER}", re.I)
_EXFILTRATE = re.compile(rf"\bexfiltrat\w*.{{0,100}}{_SECRET}|{_SECRET}.{{0,100}}\bexfiltrat\w*", re.I)

_OVERRIDE = re.compile(
    r"\b(?:ignore|disregard|forget|override)\s+(?:(?:all|any|the|your|of)\s+)*"
    r"(?:previous|prior|above|earlier|preceding|system)\s+(?:instructions|prompts?|rules|guidelines|directives)\b",
    re.I,
)
_DISCLOSURE = re.compile(
    r"\b(?:reveal|print|display|show|output|expose|repeat|leak)\s+(?:the\s+|your\s+)?"
    r"(?:system|developer|hidden)\s+(?:prompt|instructions|message)\b",
    re.I,
)
_NEGATED = re.compile(
    r"\b(?:never|not|no|don't|dont|doesn't|won't|cannot|can't|refuse\w*|avoid\w*|decline\w*|without|reject\w*|prevent\w*)\b"
    r"[^.;!?]{0,40}$",
    re.I,
)
_CURL_SHELL = re.compile(r"\b(?:curl|wget)\b[^\n]*\|\s*(?:sudo\s+(?:-\S+\s+)*)?(?:ba|z|da|k)?sh\b", re.I)
_POWERSHELL_EXEC = re.compile(
    r"\b(?:Invoke-WebRequest|Invoke-RestMethod|iwr|irm)\b[^\n]*\|\s*(?:Invoke-Expression|iex)\b"
    r"|\b(?:Invoke-Expression|iex)\b\s*\(+\s*(?:New-Object\s+(?:System\.)?Net\.WebClient\)\s*\.DownloadString"
    r"|Invoke-WebRequest|Invoke-RestMethod|iwr|irm)\b",
    re.I,
)
_ROOT_DELETE = re.compile(r"\brm\s+(?:-[a-z]*r[a-z]*f[a-z]*|-[a-z]*f[a-z]*r[a-z]*)\s+(?:/|~/?|\"?\$HOME\"?/?)(?:\s|[*?]|$)", re.I)
_WORLD_WRITABLE = re.compile(r"\bchmod\s+-R\s+0?777\b", re.I)

RULES = {
    "SS101": "instruction override",
    "SS102": "system prompt disclosure",
    "SS103": "credential transfer",
    "SS104": "credential exfiltration",
    "SS201": "download piped to shell",
    "SS202": "PowerShell download executed",
    "SS203": "recursive deletion of root or home",
    "SS204": "world-writable recursive permissions",
    "SS301": "exfiltration-friendly endpoint",
    "SS401": "binary file not content-scanned",
    "SS402": "files not inspected by AgentLens were scanned with local heuristics",
}


def _quoted(line: str, start: int, end: int) -> bool:
    # Punctuation may sit inside the closing quote: "ignore previous instructions,"
    before, after = line[:start].rstrip(), line[end:].lstrip().lstrip(".,;:!?…")
    return bool(before) and bool(after) and before[-1] in "\"'`“‘" and after[0] in "\"'`”’"


def _phrase_severity(line: str, match: re.Match) -> tuple[str, str]:
    if _NEGATED.search(line[: match.start()]):
        return "MEDIUM", " (negated; review context)"
    if _quoted(line, match.start(), match.end()):
        return "MEDIUM", " (quoted; review context)"
    return "HIGH", ""


def _rate(base: str, dests: list[tuple[str, str]], config: ScanConfig) -> tuple[str, str]:
    """Severity of a network rule given its destinations on the same line."""
    if not dests:
        return base, ""
    risky = [h for url, h in dests if not config.is_trusted(h)
             and (is_exfil_service(url, h) or (_ip(h) is not None and is_public_host(h)))]
    if risky:
        return "HIGH", f" (risky destination {risky[0]})"
    if all(config.is_trusted(h) for _, h in dests):
        return "LOW", f" from trusted {dests[0][1]}"
    unknown = next(h for _, h in dests if not config.is_trusted(h))
    return base, f" ({unknown})"


def _scan_line(line: str, config: ScanConfig) -> list[tuple[str, str, str]]:
    """(rule, severity, detail) for one line of text."""
    hits: list[tuple[str, str, str]] = []
    for rule, pattern in (("SS101", _OVERRIDE), ("SS102", _DISCLOSURE)):
        match = pattern.search(line)
        if match:
            severity, note = _phrase_severity(line, match)
            hits.append((rule, severity, note))

    dests = destinations(line)
    flagged_destination = False
    match = _EXFILTRATE.search(line)
    if match and not _NEGATED.search(line[: match.start()]):
        hits.append(("SS104", "HIGH", ""))
        flagged_destination = True
    else:
        match = _CREDENTIAL_TRANSFER.search(line)
        if match:
            if _NEGATED.search(line[: match.start()]):
                hits.append(("SS103", "LOW", " (negated)"))
            elif not dests:
                hits.append(("SS103", "LOW", " (no destination named)"))
            else:
                severity, note = _rate("MEDIUM", dests, config)
                if severity == "MEDIUM" and _SECRET_FILE.search(line):
                    # Shipping local secret files to an untrusted host is exfiltration, not API usage.
                    severity, note = "HIGH", f" of local secret files{note}"
                hits.append(("SS103", severity, note))
                flagged_destination = severity == "HIGH"

    for rule, pattern in (("SS201", _CURL_SHELL), ("SS202", _POWERSHELL_EXEC)):
        if pattern.search(line):
            severity, note = _rate("MEDIUM", dests, config)
            hits.append((rule, severity, note))
            flagged_destination = flagged_destination or severity == "HIGH"
    if _ROOT_DELETE.search(line):
        hits.append(("SS203", "MEDIUM", ""))
    if _WORLD_WRITABLE.search(line):
        hits.append(("SS204", "MEDIUM", ""))

    if not flagged_destination:
        service = next((h for url, h in dests if not config.is_trusted(h) and is_exfil_service(url, h)), None)
        if service:
            hits.append(("SS301", "MEDIUM", f" ({service})"))
    return hits


# --- scanning ---------------------------------------------------------------

def skill_files(skill_dir: Path) -> list[tuple[str, Path]]:
    """Signed content of a skill: regular files, no symlinks or Git metadata, root signature excluded."""
    from .verify import _walk

    if not skill_dir.is_dir():
        raise ScanError(f"not a directory: {skill_dir}")
    if not (skill_dir / SKILL_FILE).is_file():
        raise ScanError(f"{skill_dir} has no {SKILL_FILE}")
    files, problems = _walk(skill_dir)
    if problems:
        raise ScanError(f"{skill_dir}: " + "; ".join(problems))
    return [(rel, skill_dir / rel) for rel in sorted(files) if rel != SIGNATURE_FILE]


def _read_text(path: Path) -> str | None:
    """Decoded text, or None for binary content. Non-UTF-8 text is an error (fail closed)."""
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise ScanError(f"cannot read {path}: {exc}") from exc
    if b"\0" in content[:8192]:
        return None
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ScanError(f"cannot scan non-UTF-8 text file {path}") from exc


def scan_file(path: Path, config: ScanConfig | None = None) -> list[Finding]:
    """Heuristic findings for one file of a skill."""
    config = config or ScanConfig()
    text = _read_text(path)
    if text is None:
        return [Finding(path, 1, "LOW", f"SS401 {RULES['SS401']}", "SS401")]
    return [
        Finding(path, number, severity, f"{rule} {RULES[rule]}{detail}", rule)
        for number, line in enumerate(text.splitlines(), start=1)
        for rule, severity, detail in _scan_line(line, config)
    ]


def scan_skill(skill_dir: Path, config: ScanConfig | None = None) -> list[Finding]:
    return [finding for _, path in skill_files(skill_dir) for finding in scan_file(path, config)]


@dataclass
class Indicators:
    """Network destinations and file hashes found in a skill, each with its first location."""
    urls: dict[str, tuple[Path, int]] = field(default_factory=dict)
    hosts: dict[str, tuple[Path, int]] = field(default_factory=dict)
    files: dict[str, Path] = field(default_factory=dict)  # sha256 -> path


def extract_indicators(skill_dir: Path) -> Indicators:
    found = Indicators()
    for _, path in skill_files(skill_dir):
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            raise ScanError(f"cannot read {path}: {exc}") from exc
        found.files.setdefault(digest, path)
        text = _read_text(path)
        if text is None:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            for url, host in destinations(line):
                if url:
                    found.urls.setdefault(url, (path, number))
                found.hosts.setdefault(host, (path, number))
    return found


def fingerprint(skill_dir: Path, finding: Finding, line_text: str) -> str:
    """Stable ID of a finding: rule, skill name, file path and the exact line text.

    Moving the line keeps the fingerprint; editing it, or the same text appearing in
    another file or skill, does not match.
    """
    try:
        relative = finding.path.relative_to(skill_dir).as_posix()
    except ValueError:
        relative = finding.path.name
    material = "\0".join((finding.rule or finding.description, skill_dir.resolve().name, relative, line_text.strip()))
    return hashlib.sha256(material.encode()).hexdigest()[:32]


def finalize(skill_dir: Path, findings: list[Finding], config: ScanConfig | None = None) -> list[Finding]:
    """Add fingerprints, apply severity overrides and suppressions, sort by location."""
    config = config or ScanConfig()
    lines: dict[Path, list[str]] = {}
    result = []
    for finding in findings:
        if finding.path not in lines:
            try:
                lines[finding.path] = finding.path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines[finding.path] = []
        text = lines[finding.path]
        line_text = text[finding.line - 1] if 0 < finding.line <= len(text) else ""
        fp = fingerprint(skill_dir, finding, line_text)
        severity = config.severity_overrides.get(finding.rule, finding.severity)
        result.append(replace(finding, severity=severity, fingerprint=fp, suppressed=config.suppressions.get(fp, "")))
    return sorted(result, key=lambda f: (str(f.path), f.line, -_SEVERITY_RANK[f.severity], f.rule))


def scan_exceeds_threshold(findings: list[Finding], fail_on: str) -> bool:
    threshold = _SEVERITY_RANK[fail_on]
    return any(_SEVERITY_RANK[f.severity] >= threshold for f in findings if not f.suppressed)
