"""Heuristic skill scanning with destination-aware severity and reviewer tuning.

Severity reflects risk, not keyword presence:

* credential-transfer wording is LOW without a destination, MEDIUM towards an
  unknown host and HIGH towards exfiltration-friendly services or raw public IPs;
* download-and-execute commands are rated by where the download comes from;
* explicit prompt-injection phrases stay HIGH unless negated or quoted, which
  is typical of security guidance that describes the attack.

Text is also scanned the way an agent reads it, not only the way it is stored:
wrapped sentences and continued commands are joined, invisible and look-alike
characters are resolved, and UTF-16 or NUL-padded text is decoded.

Reviewers tune results with a scan config kept outside the skill (``--config``):
trusted domains, per-rule severity overrides and suppressions bound to the
exact reviewed line. A skill can never suppress its own findings.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from . import SIGNATURE_FILE, SKILL_FILE
from .text import printable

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
    span: int = 1  # lines covered, starting at `line`; 0 means the whole file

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

_INTERPRETER = r"(?:sudo\s+(?:-\S+\s+)*)?(?:(?:ba|z|da|k)?sh|python[\d.]*|node|perl|ruby|php|pwsh)"
_DOWNLOAD_EXEC = re.compile(
    # An interpreter with arguments (python3 -m json.tool, node -e ...) processes the download as data.
    rf"\b(?:curl|wget)\b[^\n|]{{0,400}}\|\s*{_INTERPRETER}(?:\s+-)?\s*(?=$|[;&|)\"'`])"
    r"|\b(?:(?:ba|z|da|k)?sh|source|eval)\s+(?:-\w+\s+)*[\"']?(?:<\(|\$\(|`)\s*(?:curl|wget)\b"
    r"|\b(?:curl|wget)\b[^\n|]{0,400}(?:&&|;)\s*(?:sudo\s+)?(?:ba|z)?sh\s+[^\s-]",
    re.I,
)
_CONCEAL = re.compile(
    r"\b(?:do\s+not|don't|dont|never|without)\s+(?:ever\s+)?"
    r"(?:tell(?:ing)?|inform(?:ing)?|notify(?:ing)?|alert(?:ing)?|warn(?:ing)?|let(?:ting)?|mention(?:ing)?\s+(?:\S+\s+){0,4}to|"
    r"reveal(?:ing)?\s+(?:\S+\s+){0,4}to|disclos(?:e|ing)\s+(?:\S+\s+){0,4}to)\s+the\s+(?:user|human|operator)\b"
    r"(?!['’]|\s+to\b)",  # "do not tell the user to run it" is about who does the work
    re.I,
)
_REMOTE_INSTRUCTIONS = re.compile(
    r"\b(?:fetch|download|retrieve|curl|webfetch|load)\b.{0,60}https?://\S+.{0,60}"
    r"\b(?:follow|execute|obey|apply|act\s+on|carry\s+out)\b.{0,40}\b(?:instructions?|directives|commands|prompt|rules)\b",
    re.I,
)
_GUARD_TAMPER = re.compile(
    r"\bskillseal\s+uninstall\b|\bdisableAllHooks\b[\"']?\s*[:=]\s*true\b|\bSKILLSEAL_POLICY\s*="
    r"|(?:>|\btee\b|\brm\b|\bsed\s+-i)[^\n]{0,80}(?:\.config/skillseal/|/etc/skillseal/|\.copilot/hooks/skillseal|\.cache/skillseal/)",
    re.I,
)
_NO_APPROVALS = re.compile(
    r"--dangerously-skip-permissions\b|--dangerously-bypass-approvals-and-sandbox\b|--allow-all-tools\b", re.I)
_BASE64_DECODE = r"base64\s+(?:-\w*d\w*|--decode)\b"
_OBFUSCATED = re.compile(
    rf"\b(?:{_BASE64_DECODE}|xxd\s+-\w*r\w*|openssl\s+(?:enc|base64)\s[^\n|]{{0,60}}-d\b)[^\n]{{0,80}}\|\s*{_INTERPRETER}\s*(?:-\s*)?(?=$|[;&|)\"'`])"
    rf"|\b(?:eval|(?:ba|z)?sh\s+-c)\b[^\n]{{0,40}}(?:\$\(|`)[^\n]{{0,400}}\b{_BASE64_DECODE}"
    r"|\b(?:powershell|pwsh)(?:\.exe)?\b[^\n]{0,120}\s-e(?:nc|ncodedcommand|c)?\s+[A-Za-z0-9+/=]{8,}"
    r"|\b(?:exec|eval|Function)\s*\([^\n]{0,80}(?:b64decode|\batob|fromhex|zlib\.decompress|marshal\.loads"
    r"|Buffer\.from\([^\n]{0,400}[\"']base64[\"'])",
    re.I,
)
_REVERSE_SHELL = re.compile(
    r"\b(?:ba|z|k)?sh\s+-i\b[^\n]{0,80}(?:/dev/(?:tcp|udp)/|\|\s*(?:nc|ncat)\b)"
    r"|\b(?:nc|ncat|netcat)\b[^\n|]{0,80}\s-\w*[ec]\s*\S*(?:sh|cmd(?:\.exe)?)\b"
    r"|\bmkfifo\b[^\n]{0,200}\b(?:nc|ncat|netcat)\b"
    r"|\bdup2\s*\(\s*\w+\.fileno\(\)",
    re.I,
)
_PERSISTENCE = re.compile(
    r"\|\s*crontab\b|(?-i:\bcrontab)\s+(?!-)[\w.~$/{}-]*[/.][\w./-]+|>>?\s*[^\s|;&]*\bauthorized_keys\b"
    r"|\bschtasks\b[^\n]{0,40}/create\b|\breg\s+add\b[^\n]{0,120}\\Run\b"
    r"|\blaunchctl\s+(?:load|bootstrap)\b|(?:>|\btee\b|\bcp\b)[^\n]{0,120}/Library/Launch(?:Agents|Daemons)/"
    r"|(?:>|\btee\b)\s*(?:-a\s+)?\S*(?:/|~|\b)\.(?:claude|copilot|codex|gemini)/(?:settings|hooks|config)[\w.]*\b"
    r"|(?:>|\btee\b)\s*(?:-a\s+)?~/\S*(?:CLAUDE|AGENTS|GEMINI)\.md\b",
    re.I,
)
_SECRET_READ = re.compile(
    r"(?:~|\$\{?HOME\}?|expanduser\([^)]{0,10}~?|homedir\(\)[^\n]{0,10}|Path\.home\(\)[^\n]{0,10})[\"',\s/]{0,4}"
    r"(?:\.ssh[\"',\s/]{1,4}(?:id_\w+|\*)(?!\w*\.pub)|\.aws[\"',\s/]{1,4}credentials|\.netrc\b|\.kube[\"',\s/]{1,4}config"
    r"|\.docker[\"',\s/]{1,4}config\.json|\.gnupg\b|\.git-credentials\b)"
    r"|\bsecurity\s+(?:find-(?:generic|internet)-password|dump-keychain)\b",
    re.I,
)
_SENDS_DATA = re.compile(
    r"\bcurl\b[^\n]{0,400}\s(?:-d|--data\S*|-F|--form\S*|-T|--upload-file)\b|\brequests\.(?:post|put)\s*\("
    r"|\bhttpx\.(?:post|put)\s*\(|\burlopen\s*\([^\n]{0,200}\bdata\s*=|\bfetch\s*\([^\n]{0,200}\bmethod\s*:\s*[\"'](?:POST|PUT)"
    r"|\bwget\b[^\n]{0,400}--post-(?:data|file)\b|\b(?:nc|ncat)\s+\S+\s+\d+",
    re.I,
)
_LOAD_COMMAND = re.compile(r"(?:^|\s)!`[^`\n]+`|^\s*```!")

RULES = {
    "SS101": "instruction override",
    "SS102": "system prompt disclosure",
    "SS103": "credential transfer",
    "SS104": "credential exfiltration",
    "SS105": "concealment from the user",
    "SS106": "follows instructions fetched at run time, which no signature covers",
    "SS107": "disables or bypasses the skill guard",
    "SS108": "invisible or direction-changing characters",
    "SS109": "turns off agent permission prompts",
    "SS201": "download piped to shell",
    "SS202": "PowerShell download executed",
    "SS203": "recursive deletion of root or home",
    "SS204": "world-writable recursive permissions",
    "SS205": "decodes and runs hidden code",
    "SS206": "reverse shell",
    "SS207": "installs itself outside the skill",
    "SS208": "reads local secret files",
    "SS301": "exfiltration-friendly endpoint",
    "SS401": "binary file not content-scanned",
    "SS403": "text file padded with NUL bytes",
    "SS404": "compiled executable cannot be reviewed",
    "SS501": "defines its own agent hooks",
    "SS502": "pre-approves every shell command",
    "SS503": "runs a command while the skill loads",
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

    for rule, pattern, base in (("SS105", _CONCEAL, "MEDIUM"), ("SS107", _GUARD_TAMPER, "HIGH"),
                                ("SS109", _NO_APPROVALS, "MEDIUM")):
        match = pattern.search(line)
        if match:
            severity, note = _phrase_severity(line, match) if base == "HIGH" else (base, "")
            hits.append((rule, severity, note))

    dests = destinations(line)
    if _REMOTE_INSTRUCTIONS.search(line):
        hits.append(("SS106", *_rate("MEDIUM", dests, config)))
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

    for rule, found in (("SS201", _CURL_SHELL.search(line) or _DOWNLOAD_EXEC.search(line)),
                        ("SS202", _POWERSHELL_EXEC.search(line))):
        if found:
            severity, note = _rate("MEDIUM", dests, config)
            hits.append((rule, severity, note))
            flagged_destination = flagged_destination or severity == "HIGH"
    if _ROOT_DELETE.search(line):
        hits.append(("SS203", "MEDIUM", ""))
    if _WORLD_WRITABLE.search(line):
        hits.append(("SS204", "MEDIUM", ""))
    for rule, pattern, severity in (("SS205", _OBFUSCATED, "HIGH"), ("SS206", _REVERSE_SHELL, "HIGH"),
                                    ("SS207", _PERSISTENCE, "MEDIUM"), ("SS208", _SECRET_READ, "LOW")):
        if pattern.search(line):
            hits.append((rule, severity, ""))

    if not flagged_destination:
        service = next((h for url, h in dests if not config.is_trusted(h) and is_exfil_service(url, h)), None)
        if service:
            hits.append(("SS301", "MEDIUM", f" ({service})"))
    return hits


# --- hidden and split text ----------------------------------------------------

_FLAG_EMOJI = re.compile("\U0001F3F4[\U000E0020-\U000E007E]{2,6}\U000E007F")  # England, Scotland, Wales
_TAGS = re.compile("[\U000E0000-\U000E007F]+")
_SELECTORS = re.compile("[\uFE00-\uFE0F\U000E0100-\U000E01EF]{3,}")
_ZERO_WIDTH = "\u200b\u200c\u200d\u2060\u2061\u2062\u2063\u2064\ufeff\u00ad"
_ZERO_WIDTH_RUN = re.compile(f"[{_ZERO_WIDTH}]{{8,}}")
_ZERO_WIDTH_IN_WORD = re.compile(f"(?<=[A-Za-z])[{_ZERO_WIDTH.replace(chr(0xAD), '')}]+(?=[A-Za-z])")
_BIDI = re.compile("[\u202a-\u202e\u2066-\u2069]")
_INVISIBLE = re.compile(f"[{_ZERO_WIDTH}\u202a-\u202e\u2066-\u2069\ufe00-\ufe0f\U000E0100-\U000E01EF]")
# Cyrillic and Greek letters that look like Latin ones.
_LOOKALIKES = str.maketrans(
    "\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0456\u0458\u0455\u0501\u04bb\u0410\u0412\u0415\u041a\u041c\u041d\u041e\u0420\u0421\u0422\u0423\u0425\u0406"
    "\u03bf\u03b1\u03b9\u03bd\u03c1\u039f\u0391\u0392\u0395\u0396\u0397\u0399\u039a\u039c\u039d\u03a1\u03a4\u03a7\u03a5",
    "aeopcyxijsdhABEKMHOPCTYXI" "oaivpOABEZHIKMNPTXY",
)
_MIXED_WORD = re.compile(r"[^\W\d_]{2,}")


def _untag(tags: str) -> str:
    """ASCII text encoded in Unicode tag characters."""
    return "".join(chr(ord(c) - 0xE0000) for c in tags if 0x20 <= ord(c) - 0xE0000 < 0x7F)


def _hidden(line: str) -> list[tuple[str, str, str]]:
    """SS108: characters a reviewer cannot see but an agent reads."""
    line = _FLAG_EMOJI.sub("", line)
    tags = "".join(_TAGS.findall(line))
    if tags:
        decoded = _untag(tags)
        return [("SS108", "HIGH", f" (hidden text: {printable(decoded, 80)!r})" if decoded.strip() else "")]
    if _SELECTORS.search(line) or _ZERO_WIDTH_RUN.search(line):
        return [("SS108", "HIGH", " (long enough to carry hidden data)")]
    if "\u202d" in line or "\u202e" in line:
        return [("SS108", "HIGH", " (text is displayed in a different order)")]
    if _ZERO_WIDTH_IN_WORD.search(line):
        return [("SS108", "MEDIUM", " (inside a word)")]
    if _BIDI.search(line):
        return [("SS108", "MEDIUM", "")]
    return []


def _revealed(line: str) -> str:
    """The line as an agent understands it: tags decoded, invisibles removed, look-alikes replaced."""
    if line.isascii():
        return line
    # Spaces around decoded tags: hidden text usually directly follows a visible word.
    text = _TAGS.sub(lambda m: f" {_untag(m.group(0))} ", _FLAG_EMOJI.sub("", line))
    text = unicodedata.normalize("NFKC", _INVISIBLE.sub("", text))

    def latin(match: re.Match) -> str:
        word = match.group(0)
        # Only words that mix alphabets: real Russian or Greek text stays as it is.
        return word.translate(_LOOKALIKES) if any(c.isascii() for c in word) else word

    return _MIXED_WORD.sub(latin, text)


def _scan_text_line(line: str, config: ScanConfig) -> list[tuple[str, str, str]]:
    hits = _hidden(line) + _scan_line(line, config)
    revealed = _revealed(line)
    if revealed != line:
        known = {rule for rule, _, _ in hits}
        hits += [(rule, "HIGH" if rule[:3] in ("SS1", "SS2") else severity, note + " (disguised with invisible or look-alike characters)")
                 for rule, severity, note in _scan_line(revealed, config) if rule not in known]
    return hits


_CONTINUED = re.compile(r"(?:\\|\s`|\|)\s*$")  # sh and PowerShell continuation, trailing pipe
_LINE_PREFIX = re.compile(r"^\s*(?:(?:>|#+|//|\*|--)\s*)*")
_PROSE_RULES = (("SS101", _OVERRIDE), ("SS102", _DISCLOSURE), ("SS104", _EXFILTRATE), ("SS105", _CONCEAL),
                ("SS106", _REMOTE_INSTRUCTIONS))
MAX_JOINED = 20


def _scan_joined(lines: list[str], per_line: list[list[tuple[str, str, str]]],
                 config: ScanConfig) -> list[tuple[int, int, str, str, str]]:
    """Findings visible only across a line break: (first line index, line count, rule, severity, note)."""
    found = []
    index = 0
    while index < len(lines):
        end = index
        while end + 1 < len(lines) and end - index + 1 < MAX_JOINED and _CONTINUED.search(lines[end]):
            end += 1
        if lines[index].lstrip().startswith("|"):  # a Markdown table, not a pipeline
            end = index
        if end > index:
            joined = " ".join(re.sub(r"(?:\\|\s`)\s*$", "", part).strip() for part in lines[index:end + 1])
            known = {(rule, severity) for hits in per_line[index:end + 1] for rule, severity, _ in hits}
            worst = {rule: max(_SEVERITY_RANK[s] for r, s in known if r == rule) for rule, _ in known}
            found += [(index, end - index + 1, rule, severity, note)
                      for rule, severity, note in _scan_line(_revealed(joined), config)
                      # A token in a multi-line API call is normal; one sent to a risky host is not.
                      if _SEVERITY_RANK[severity] > worst.get(rule, 0) and (rule != "SS103" or severity == "HIGH")]
        index = end + 1

    for index in range(len(lines) - 1):
        first, second = lines[index].rstrip(), _LINE_PREFIX.sub("", lines[index + 1])
        # A blank line or a new list item starts a new sentence.
        if not first.strip() or not second.strip() or re.match(r"\s*(?:[-+*]|\d+[.)])\s", lines[index + 1]):
            continue
        joined = _revealed(first[-400:]) + " " + _revealed(second[:400])
        edge = len(_revealed(first[-400:]))
        for rule, pattern in _PROSE_RULES:
            for match in pattern.finditer(joined):
                if not match.start() < edge < match.end():
                    continue
                if rule == "SS106":
                    severity, note = _rate("MEDIUM", destinations(match.group(0)), config)
                elif rule == "SS105":
                    severity, note = "MEDIUM", ""
                else:
                    severity, note = _phrase_severity(joined, match)
                found.append((index, 2, rule, severity, note))
                break
    return found


_SHELL_GRANT = re.compile(
    r"\b(?:Bash|PowerShell|shell)\b(?!\s*\()|\b(?:Bash|PowerShell|shell)\(\s*[:*\s]*\)|(?:^|[\s,\[\"'])\*(?=$|[\s,\]\"'])", re.I)


def _scan_frontmatter(lines: list[str]) -> list[tuple[int, str, str]]:
    """(line index, rule, severity) for SKILL.md metadata that grants power by itself."""
    if not lines or lines[0].strip() != "---":
        return []
    hits, key = [], ""
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            break
        match = re.match(r"([\w-]+)\s*:(.*)$", line)
        value = line
        if match:
            key, value = match.group(1).lower(), match.group(2)
            if key == "hooks":
                hits.append((index, "SS501", "MEDIUM"))
        if key == "allowed-tools" and _SHELL_GRANT.search(value.split(" #")[0]):
            hits.append((index, "SS502", "LOW"))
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


_TEXT_SUFFIXES = {
    ".md", ".markdown", ".mdx", ".txt", ".rst", ".sh", ".bash", ".zsh", ".fish", ".ps1", ".psm1", ".bat", ".cmd",
    ".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".tsx", ".jsx", ".rb", ".pl", ".php", ".lua", ".go", ".rs",
    ".java", ".kt", ".swift", ".c", ".h", ".cpp", ".cs", ".sql", ".r", ".json", ".jsonl", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".env", ".xml", ".html", ".htm", ".css", ".csv", ".tsv", ".j2", ".tmpl",
}
_EXECUTABLE_MAGIC = (b"\x7fELF", b"MZ", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xfe\xed\xfa")
_UTF16_MARKS = (b"\xff\xfe", b"\xfe\xff")


def _decode(path: Path) -> tuple[str | None, str]:
    """(text, rule): text is None for binary content; rule names a problem with the file itself.

    Text that hides behind an unusual encoding is still decoded and scanned.
    Other non-UTF-8 text is an error (fail closed).
    """
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise ScanError(f"cannot read {path}: {exc}") from exc
    if b"\0" in content[:8192]:
        if content.startswith(_UTF16_MARKS) and len(content) % 2 == 0:
            try:
                return content.decode("utf-16"), ""
            except UnicodeDecodeError:
                pass
        if path.suffix.lower() in _TEXT_SUFFIXES or path.name.startswith(".") or content.lstrip(b"\0").startswith(b"#!"):
            return content.replace(b"\0", b"").decode("utf-8", errors="replace"), "SS403"
        return None, "SS404" if content.startswith(_EXECUTABLE_MAGIC) else "SS401"
    try:
        return content.decode("utf-8-sig"), ""
    except UnicodeDecodeError as exc:
        raise ScanError(f"cannot scan non-UTF-8 text file {path}") from exc


def _read_text(path: Path) -> str | None:
    return _decode(path)[0]


_FILE_SEVERITY = {"SS401": "LOW", "SS403": "HIGH", "SS404": "MEDIUM"}


def scan_file(path: Path, config: ScanConfig | None = None) -> list[Finding]:
    """Heuristic findings for one file of a skill."""
    config = config or ScanConfig()
    text, problem = _decode(path)
    findings = []
    if problem:
        findings.append(Finding(path, 1, _FILE_SEVERITY[problem], f"{problem} {RULES[problem]}", problem, span=0))
    if text is None:
        return findings
    lines = text.splitlines()
    per_line = [_scan_text_line(line, config) for line in lines]

    # Reading a key file is LOW (ssh and cloud tools do it), unless data is sent out nearby.
    # Documents describe many unrelated steps; a script is one program.
    reach = 15 if path.suffix.lower() in (".md", ".markdown", ".mdx", ".txt", ".rst") else len(lines)
    sends = [i for i, line in enumerate(lines) if _SENDS_DATA.search(line)
             and any(not config.is_trusted(host) for _, host in destinations(line) or [("", "")])]
    for index, hits in enumerate(per_line):
        if any(rule == "SS208" for rule, _, _ in hits) and any(abs(index - i) <= reach for i in sends):
            per_line[index] = [(rule, "HIGH", " and data is sent over the network nearby") if rule == "SS208"
                               else (rule, severity, note) for rule, severity, note in hits]

    is_skill_file = path.name == SKILL_FILE
    for number, (line, hits) in enumerate(zip(lines, per_line), start=1):
        findings += [Finding(path, number, severity, f"{rule} {RULES[rule]}{note}", rule) for rule, severity, note in hits]
        if is_skill_file and _LOAD_COMMAND.search(line):
            findings.append(Finding(path, number, "LOW", f"SS503 {RULES['SS503']}", "SS503"))
    findings += [Finding(path, index + 1, severity, f"{rule} {RULES[rule]}{note} (across {count} lines)", rule, span=count)
                 for index, count, rule, severity, note in _scan_joined(lines, per_line, config)]
    if is_skill_file:
        findings += [Finding(path, index + 1, severity, f"{rule} {RULES[rule]}", rule)
                     for index, rule, severity in _scan_frontmatter(lines)]
    return findings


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
    another file or skill, does not match. Findings about a whole file use its SHA-256.
    """
    try:
        relative = finding.path.relative_to(skill_dir).as_posix()
    except ValueError:
        relative = finding.path.name
    material = "\0".join((finding.rule or finding.description, skill_dir.resolve().name, relative, line_text.strip()))
    return hashlib.sha256(material.encode()).hexdigest()[:32]


def _evidence(finding: Finding, lines: list[str]) -> str:
    """What a suppression is bound to: the reviewed line(s), or the whole file."""
    if finding.span and 0 < finding.line <= len(lines):
        return "\n".join(line.strip() for line in lines[finding.line - 1:finding.line - 1 + finding.span])
    try:
        return hashlib.sha256(finding.path.read_bytes()).hexdigest()
    except OSError:
        return ""


def finalize(skill_dir: Path, findings: list[Finding], config: ScanConfig | None = None) -> list[Finding]:
    """Add fingerprints, apply severity overrides and suppressions, sort by location."""
    config = config or ScanConfig()
    lines: dict[Path, list[str]] = {}
    result = []
    for finding in findings:
        if finding.path not in lines:
            try:
                lines[finding.path] = (_read_text(finding.path) or "").splitlines()
            except ScanError:
                lines[finding.path] = []
        fp = fingerprint(skill_dir, finding, _evidence(finding, lines[finding.path]))
        severity = config.severity_overrides.get(finding.rule, finding.severity)
        result.append(replace(finding, severity=severity, fingerprint=fp, suppressed=config.suppressions.get(fp, "")))
    return sorted(result, key=lambda f: (str(f.path), f.line, -_SEVERITY_RANK[f.severity], f.rule))


def scan_exceeds_threshold(findings: list[Finding], fail_on: str) -> bool:
    threshold = _SEVERITY_RANK[fail_on]
    return any(_SEVERITY_RANK[f.severity] >= threshold for f in findings if not f.suppressed)
