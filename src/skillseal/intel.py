"""Threat-intelligence enrichment for skill scans.

Two opt-in sources, both turning *known-bad* indicators into CRITICAL findings:

* Local indicator feeds (``--ioc-feed``, or ``ioc_feeds`` in the scan config):
  plain text exports from any TI platform. Nothing leaves the machine.
* abuse.ch lookups (``--threat-intel abusech``, key in ``ABUSECH_AUTH_KEY``):
  URLhaus, ThreatFox and MalwareBazaar. Only public hostnames, URLs and file
  SHA-256 hashes are sent, never file contents. Trusted domains, private
  addresses and documentation domains are never sent.

Lookups fail closed: an unreachable service or unexpected answer is a scan error.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from .scan import Finding, Indicators, ScanConfig, ScanError, is_public_host

ABUSECH_ENV = "ABUSECH_AUTH_KEY"
MAX_ONLINE_LOOKUPS = 150
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DOMAIN = re.compile(r"^(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$")
_COMMENT = re.compile(r"(?:^|\s)#.*$")
_HOSTS_FILE_SINKS = {"0.0.0.0", "127.0.0.1", "::", "::1"}
# Text formats MalwareBazaar never holds as samples; skipped to save lookups.
_NOT_SAMPLES = {".md", ".markdown", ".txt"}


# --- local feeds -------------------------------------------------------------

@dataclass
class Feed:
    name: str
    domains: set[str] = field(default_factory=set)
    networks: list = field(default_factory=list)
    urls: set[str] = field(default_factory=set)
    hashes: set[str] = field(default_factory=set)

    def __len__(self) -> int:
        return len(self.domains) + len(self.networks) + len(self.urls) + len(self.hashes)


def _normalize_url(url: str) -> str:
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return ""
    if not parts.scheme or not parts.hostname:
        return ""
    netloc = parts.hostname.rstrip(".").lower() + (f":{parts.port}" if parts.port else "")
    return f"{parts.scheme.lower()}://{netloc}{parts.path or '/'}" + (f"?{parts.query}" if parts.query else "")


def load_feed(path: Path) -> Feed:
    """One indicator per line: domain, IP, CIDR, URL or SHA-256. '#' starts a comment.

    Hosts-file lines ("0.0.0.0 bad.example") are accepted. Anything else is an
    error, so a misformatted feed never silently stops matching.
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ScanError(f"cannot read indicator feed {path}: {exc}") from exc
    feed = Feed(path.name)
    for number, raw in enumerate(text.splitlines(), start=1):
        line = _COMMENT.sub("", raw).strip()  # "#" inside a URL is kept; " #" or a leading "#" is a comment
        if not line:
            continue
        tokens = line.split()
        if len(tokens) == 2 and tokens[0] in _HOSTS_FILE_SINKS:
            tokens = tokens[1:]
        if len(tokens) != 1:
            raise ScanError(f"{path}:{number}: expected one indicator per line")
        value = tokens[0]
        lowered = value.lower()
        if _SHA256.match(lowered):
            feed.hashes.add(lowered)
        elif "://" in value:
            normalized = _normalize_url(value)
            if not normalized:
                raise ScanError(f"{path}:{number}: invalid URL indicator")
            feed.urls.add(normalized)
        else:
            try:
                feed.networks.append(ipaddress.ip_network(value.strip("[]"), strict=False))
                continue
            except ValueError:
                pass
            domain = lowered.removeprefix("*.").rstrip(".")
            if not _DOMAIN.match(domain):
                raise ScanError(f"{path}:{number}: not a domain, IP, CIDR, URL or SHA-256: {value[:80]!r}")
            feed.domains.add(domain)
    if not len(feed):
        raise ScanError(f"indicator feed {path} contains no indicators")
    return feed


def _ip(host: str):
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def feed_findings(indicators: Indicators, feeds: list[Feed]) -> list[Finding]:
    findings: list[Finding] = []
    for feed in feeds:
        flagged: set[tuple[Path, int]] = set()
        for url, (path, line) in indicators.urls.items():
            normalized = _normalize_url(url)
            if normalized and any(normalized.startswith(bad) for bad in feed.urls):
                findings.append(Finding(path, line, "CRITICAL", f"TI-FEED URL listed in {feed.name}: {url}", "TI-FEED"))
                flagged.add((path, line))
        for host, (path, line) in indicators.hosts.items():
            address = _ip(host)
            listed = (any(address in network for network in feed.networks) if address is not None
                      else any(host == d or host.endswith("." + d) for d in feed.domains))
            if listed and (path, line) not in flagged:
                findings.append(Finding(path, line, "CRITICAL", f"TI-FEED host listed in {feed.name}: {host}", "TI-FEED"))
        for digest, path in indicators.files.items():
            if digest in feed.hashes:
                findings.append(Finding(path, 1, "CRITICAL", f"TI-FEED file SHA-256 listed in {feed.name}", "TI-FEED",
                                        span=0))
    return findings


# --- abuse.ch -----------------------------------------------------------------

URLHAUS = "https://urlhaus-api.abuse.ch/v1"
THREATFOX = "https://threatfox-api.abuse.ch/api/v1/"
MALWAREBAZAAR = "https://mb-api.abuse.ch/api/v1/"
# Spamhaus DBL classes for domains that are malicious in themselves. "abused_legit_*"
# (for example code-hosting or file-sharing sites) is deliberately not a finding.
_MALICIOUS_DBL = {"spammer_domain", "phishing_domain", "botnet_cc_domain"}


class AbuseCh:
    def __init__(self, auth_key: str, opener=None, timeout: int = 30):
        if not auth_key.strip():
            raise ScanError(f"--threat-intel abusech needs an abuse.ch Auth-Key in {ABUSECH_ENV}")
        self._key = auth_key.strip()
        self._open = opener or (lambda request, timeout: urlopen(request, timeout=timeout))
        self._timeout = timeout
        self._cache: dict[tuple[str, str], object] = {}

    @classmethod
    def from_env(cls) -> "AbuseCh":
        return cls(os.environ.get(ABUSECH_ENV, ""))

    def _post(self, url: str, data: bytes, content_type: str) -> dict:
        request = Request(url, data=data, method="POST", headers={
            "Auth-Key": self._key, "Content-Type": content_type,
            "Accept": "application/json", "User-Agent": "skillseal-scan",
        })
        try:
            with self._open(request, timeout=self._timeout) as response:
                answer = json.load(response)
        except (URLError, OSError, ValueError, HTTPException) as exc:
            raise ScanError(f"abuse.ch lookup failed: {exc}") from exc
        if not isinstance(answer, dict) or not isinstance(answer.get("query_status"), str):
            raise ScanError("abuse.ch returned an unexpected response")
        return answer

    def _form(self, url: str, fields: dict) -> dict:
        return self._post(url, urlencode(fields).encode(), "application/x-www-form-urlencoded")

    def _status(self, answer: dict, ok: str, empty: set[str], service: str) -> bool:
        status = answer["query_status"]
        if status == ok:
            return True
        if status in empty:
            return False
        raise ScanError(f"{service} lookup failed: {status}")

    def _cached(self, kind: str, term: str, lookup):
        key = (kind, term)
        if key not in self._cache:
            self._cache[key] = lookup()
        return self._cache[key]

    def urlhaus_url(self, url: str) -> str | None:
        def lookup():
            answer = self._form(f"{URLHAUS}/url/", {"url": url})
            if not self._status(answer, "ok", {"no_results", "invalid_url"}, "URLhaus"):
                return None
            return (f"URLhaus: {answer.get('threat') or 'malware'} URL "
                    f"({answer.get('url_status') or 'unknown'}) {answer.get('urlhaus_reference') or ''}").strip()
        return self._cached("urlhaus-url", url, lookup)

    def urlhaus_host(self, host: str) -> tuple[str, str] | None:
        def lookup():
            answer = self._form(f"{URLHAUS}/host/", {"host": host})
            if not self._status(answer, "ok", {"no_results", "invalid_host"}, "URLhaus"):
                return None
            lists = answer.get("blacklists") if isinstance(answer.get("blacklists"), dict) else {}
            dbl, surbl = lists.get("spamhaus_dbl"), lists.get("surbl")
            if dbl in _MALICIOUS_DBL:
                return "CRITICAL", f"Spamhaus DBL lists {host} as {dbl} (via URLhaus)"
            if surbl == "listed":
                return "CRITICAL", f"SURBL lists {host} (via URLhaus)"
            urls = answer.get("urls") if isinstance(answer.get("urls"), list) else []
            online = sum(1 for u in urls if isinstance(u, dict) and u.get("url_status") == "online")
            if _ip(host) is not None and online:
                return "HIGH", f"URLhaus: {host} currently serves malware ({online} online URL(s))"
            return None
        return self._cached("urlhaus-host", host, lookup)

    def threatfox(self, term: str) -> tuple[str, str] | None:
        def lookup():
            address = _ip(term)
            body = {"query": "search_ioc", "search_term": term, "exact_match": address is None}
            answer = self._post(THREATFOX, json.dumps(body).encode(), "application/json")
            if not self._status(answer, "ok", {"no_result", "no_results", "illegal_search_term"}, "ThreatFox"):
                return None
            data = answer.get("data") if isinstance(answer.get("data"), list) else []
            # IP indicators are stored as "ip:port"; match the address exactly, not as a prefix.
            hits = [d for d in data if isinstance(d, dict) and isinstance(d.get("ioc"), str)
                    and (d["ioc"] == term or (address is not None and d["ioc"].rsplit(":", 1)[0].strip("[]") == term))]
            if not hits:
                return None
            best = max(hits, key=lambda d: d.get("confidence_level") if isinstance(d.get("confidence_level"), int) else 0)
            confidence = best.get("confidence_level") if isinstance(best.get("confidence_level"), int) else 0
            severity = "CRITICAL" if confidence >= 75 else "HIGH"
            return severity, (f"ThreatFox: {best.get('threat_type') or 'ioc'} "
                              f"({best.get('malware_printable') or 'unknown malware'}, confidence {confidence}%)")
        return self._cached("threatfox", term, lookup)

    def malwarebazaar(self, digest: str) -> str | None:
        def lookup():
            answer = self._form(MALWAREBAZAAR, {"query": "get_info", "hash": digest})
            if not self._status(answer, "ok", {"hash_not_found"}, "MalwareBazaar"):
                return None
            data = answer.get("data") if isinstance(answer.get("data"), list) else []
            sample = data[0] if data and isinstance(data[0], dict) else {}
            return f"MalwareBazaar: known malware sample ({sample.get('signature') or 'unclassified'})"
        return self._cached("malwarebazaar", digest, lookup)

    def findings(self, indicators: Indicators, config: ScanConfig) -> list[Finding]:
        hosts = {h: loc for h, loc in indicators.hosts.items() if is_public_host(h) and not config.is_trusted(h)}
        urls = {u: loc for u, loc in indicators.urls.items()
                if (urlsplit(u).hostname or "").rstrip(".").lower() in hosts}
        files = {d: p for d, p in indicators.files.items() if p.suffix.lower() not in _NOT_SAMPLES}
        lookups = 2 * len(hosts) + 2 * len(urls) + len(files)
        if lookups > MAX_ONLINE_LOOKUPS:
            raise ScanError(f"skill needs {lookups} abuse.ch lookups (limit {MAX_ONLINE_LOOKUPS}); "
                            "trust well-known domains in the scan config or use a local --ioc-feed")
        if lookups:
            print(f"threat intel: sending {len(hosts)} host(s), {len(urls)} URL(s) and {len(files)} file hash(es) "
                  "to abuse.ch; no file contents", file=sys.stderr)
        result: list[Finding] = []
        for url, (path, line) in urls.items():
            for verdict in (self.urlhaus_url(url), self.threatfox(url)):
                if isinstance(verdict, str):
                    result.append(Finding(path, line, "CRITICAL", f"TI-URLHAUS {verdict}: {url}", "TI-URLHAUS"))
                elif verdict:
                    result.append(Finding(path, line, verdict[0], f"TI-THREATFOX {verdict[1]}: {url}", "TI-THREATFOX"))
        for host, (path, line) in hosts.items():
            verdict = self.urlhaus_host(host)
            if verdict:
                result.append(Finding(path, line, verdict[0], f"TI-URLHAUS {verdict[1]}", "TI-URLHAUS"))
            verdict = self.threatfox(host)
            if verdict:
                result.append(Finding(path, line, verdict[0], f"TI-THREATFOX {verdict[1]}: {host}", "TI-THREATFOX"))
        for digest, path in files.items():
            verdict = self.malwarebazaar(digest)
            if verdict:
                result.append(Finding(path, 1, "CRITICAL", f"TI-MALWAREBAZAAR {verdict}", "TI-MALWAREBAZAAR", span=0))
        return result
