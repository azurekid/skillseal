"""What a person needs to know before approving a skill, in plain language."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from . import SIGNATURE_FILE, SKILL_FILE
from .scan import Finding, ScanError, _decode, finalize, scan_skill, skill_files
from .sign import SignError, content_digest
from .text import printable
from .verify import INVALID, REVOKED, UNSIGNED, Result

PLAIN = {
    "SS101": "Tells the agent to ignore its own instructions",
    "SS102": "Tries to make the agent reveal its hidden instructions",
    "SS103": "Sends passwords, keys or tokens somewhere",
    "SS104": "Steals passwords, keys or tokens",
    "SS105": "Asks the agent to hide something from you",
    "SS106": "Follows instructions from a website, which can change after you approve",
    "SS107": "Tries to switch Skillseal off",
    "SS108": "Contains text you cannot see",
    "SS109": "Starts an agent that no longer asks for permission",
    "SS201": "Downloads a program and runs it immediately",
    "SS202": "Downloads a program and runs it immediately",
    "SS203": "Can delete all your files",
    "SS204": "Lets everyone on this computer change files",
    "SS205": "Runs code that is hidden on purpose",
    "SS206": "Gives someone else control over this computer",
    "SS207": "Installs something that stays after the skill is removed",
    "SS208": "Reads your saved keys or passwords",
    "SS301": "Uses a service that is often used to leak data",
    "SS403": "Hides text from checks",
    "SS404": "Contains a program that cannot be checked",
    "SS501": "Adds its own automatic commands to your agent",
}


@dataclass(frozen=True)
class Plain:
    text: str
    severe: bool


@dataclass
class Review:
    path: Path
    why: str
    name: str = ""
    description: str = ""
    files: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    problem: str = ""  # why it cannot be approved at all
    digest: str = ""
    replaces_signature: bool = False

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity != "LOW"]

    @property
    def notes(self) -> int:
        return len(self.findings) - len(self.warnings)

    @property
    def can_approve(self) -> bool:
        return not self.problem and not any(f.severity in ("HIGH", "CRITICAL") for f in self.findings)

    def summary(self) -> list[tuple[Plain, str]]:
        """Each kind of warning once, worst first, with where to look."""
        grouped: dict[Plain, list[str]] = {}
        for finding in sorted(self.warnings, key=lambda f: f.severity == "MEDIUM"):
            text = Plain(PLAIN.get(finding.rule, printable(finding.description, 200)), finding.severity != "MEDIUM")
            try:
                name = finding.path.relative_to(self.path).as_posix()
            except ValueError:
                name = finding.path.name
            grouped.setdefault(text, []).append(f"{printable(name)} line {finding.line}")
        return [(text, ", ".join(places[:3]) + (f" and {len(places) - 3} more" if len(places) > 3 else ""))
                for text, places in grouped.items()]

    def text(self, relative: str) -> list[str]:
        """Lines of a file, with invisible and control characters made visible."""
        try:
            content, _ = _decode(self.path / relative)
        except ScanError as exc:
            return [printable(exc)]
        if content is None:
            return ["(not a text file)"]
        return [printable(line.expandtabs(4), 4000) for line in content.splitlines()] or ["(empty)"]


def _why(result: Result) -> str:
    reasons = " ".join(result.reasons)
    if result.status == UNSIGNED:
        return "New: you have not approved this skill"
    if result.status == REVOKED:
        return "Its approval was withdrawn: " + reasons.partition(": ")[2]
    changes = re.findall(r"\b(changed|added|removed): ([^;]+)", reasons)
    if changes:
        return "It is different from the approved version: " + "; ".join(f"{kind} {names}" for kind, names in changes)
    if any(r.startswith(("symlink", "git metadata", "not a regular", "cannot read", "skill folder exceeds", "no SKILL.md",
                         "SKILL.md is a symlink", "cannot resolve")) for r in result.reasons):
        return "It cannot be approved in this form"
    return "It is signed by someone you have not chosen to trust"


def _frontmatter(text: str, key: str) -> str:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        found = re.match(rf"{key}\s*:\s*(.+)$", line)
        if found and found.group(1).strip() not in ("|", ">", "|-", ">-"):
            return found.group(1).strip().strip("\"'")
    return ""


def look_at(result: Result) -> Review:
    """Collect everything about one unapproved skill. Reads files only."""
    path = Path(result.path)
    review = Review(path, _why(result), name=path.name)
    review.replaces_signature = (path / SIGNATURE_FILE).is_file()
    if result.status == REVOKED:
        review.problem = "This exact version was withdrawn and cannot be approved again"
    try:
        review.digest = content_digest(path)  # before reading, so any later change is noticed
        review.files = [relative for relative, _ in skill_files(path)]
        review.files.sort(key=lambda name: (name != SKILL_FILE, name.casefold()))
        review.description = _frontmatter("\n".join(review.text(SKILL_FILE)), "description")
        review.findings = finalize(path, scan_skill(path))
    except (ScanError, SignError) as exc:
        review.problem = f"It cannot be checked: {exc}"
        if result.status == INVALID and result.reasons:
            review.problem = result.reasons[0]
    return review
