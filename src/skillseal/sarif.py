"""SARIF 2.1.0 export, so findings show up in GitHub code scanning and other review tools."""

from __future__ import annotations

from pathlib import Path

from . import __version__
from .scan import RULES, Finding

_LEVEL = {"LOW": "note", "MEDIUM": "warning", "HIGH": "error", "CRITICAL": "error"}
_SCORE = {"LOW": "3.0", "MEDIUM": "5.5", "HIGH": "8.0", "CRITICAL": "9.5"}  # GitHub's severity bands


def _uri(path: Path) -> dict:
    absolute = path.resolve()
    try:
        return {"uri": Path(absolute.relative_to(Path.cwd().resolve())).as_posix(), "uriBaseId": "%SRCROOT%"}
    except ValueError:
        return {"uri": absolute.as_uri()}


def to_sarif(findings: list[Finding]) -> dict:
    rules: dict[str, dict] = {}
    results = []
    for finding in findings:
        rule = finding.rule or "unknown"
        rules.setdefault(rule, {
            "id": rule, "shortDescription": {"text": RULES.get(rule, rule)},
            "properties": {"tags": ["security"], "security-severity": _SCORE[finding.severity]},
        })
        region = {"startLine": max(finding.line, 1)}
        if finding.span > 1:
            region["endLine"] = finding.line + finding.span - 1
        result = {
            "ruleId": rule, "level": _LEVEL[finding.severity], "message": {"text": finding.description},
            "locations": [{"physicalLocation": {"artifactLocation": _uri(finding.path), "region": region}}],
            "partialFingerprints": {"skillseal/v1": finding.fingerprint},
        }
        if finding.suppressed:
            result["suppressions"] = [{"kind": "external", "justification": finding.suppressed}]
        results.append(result)
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json", "version": "2.1.0",
        "runs": [{"tool": {"driver": {"name": "skillseal", "version": __version__,
                                      "informationUri": "https://github.com/azurekid/skillseal",
                                      "rules": list(rules.values())}},
                  "results": results}],
    }
