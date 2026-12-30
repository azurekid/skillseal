"""What a person needs to know before approving a skill, in plain language."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from . import SIGNATURE_FILE, SKILL_FILE
from .scan import Finding, ScanError, _decode, destinations, finalize, scan_skill, skill_files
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

# What can go wrong, for someone who has to decide about a warning.
RISKS = {
    "SS101": "Your agent may stop following you and do what the maker of the skill wants.",
    "SS102": "Others can learn how your agent is set up and use that against you.",
    "SS103": "Someone else can sign in as you.",
    "SS104": "Someone else can sign in as you.",
    "SS105": "Your agent can do things that you never hear about.",
    "SS106": "Whoever controls that website can give your agent new instructions tomorrow. Your approval does not cover those.",
    "SS107": "Your agent can then use skills that you never approved.",
    "SS108": "The skill can tell your agent something that you do not see when you read it.",
    "SS109": "An agent can change files and run commands without asking you.",
    "SS201": "You cannot see what will run. The program can change at any time and can do everything that you can do on this computer.",
    "SS202": "You cannot see what will run. The program can change at any time and can do everything that you can do on this computer.",
    "SS203": "You can lose your files.",
    "SS204": "Other people and programs on this computer can change those files.",
    "SS205": "You cannot see what will run.",
    "SS206": "Someone else can use this computer as if they were you.",
    "SS207": "It keeps running, also after you remove the skill.",
    "SS208": "Whoever gets those keys or passwords can sign in as you.",
    "SS301": "Your files or passwords can be sent to someone you do not know.",
    "SS403": "It can contain something that a check does not see.",
    "SS404": "Nobody can read what this program does. It can do everything that you can do on this computer.",
    "SS501": "These commands run by themselves, without your agent or you asking for them.",
}
UNKNOWN_RISK = "Skillseal cannot tell whether this is safe here."

_SCRIPTS = {".sh", ".bash", ".zsh", ".fish", ".ps1", ".psm1", ".bat", ".cmd", ".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts",
            ".rb", ".pl", ".php", ".lua"}
_COMMANDS = re.compile(r"^\s*(?:```|~~~)\s*(?:ba|z|fi|power)?sh(?:ell)?\b|^\s*(?:```|~~~)\s*(?:console|cmd|bat|pwsh|python)\b", re.I | re.M)
MUST_READ = 10  # more than this is not read but clicked through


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
    changed: list[str] = field(default_factory=list)  # files that differ from the version you approved, if known
    abilities: list[str] = field(default_factory=list)  # what it can make an agent do, as far as its files show
    must_read: list[str] = field(default_factory=list)  # files to open before approving
    declined: str = ""  # the day you declined exactly this version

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
            grouped.setdefault(text, []).append(f"{printable(self.place(finding))} line {finding.line}")
        return [(text, ", ".join(places[:3]) + (f" and {len(places) - 3} more" if len(places) > 3 else ""))
                for text, places in grouped.items()]

    def place(self, finding: Finding) -> str:
        try:
            return finding.path.relative_to(self.path).as_posix()
        except ValueError:
            return finding.path.name

    def not_ready(self, read: Iterable[str], accepted: Iterable[str]) -> str:
        """Why this person cannot approve yet, or nothing. A last check: it cannot prove that they understood."""
        read, accepted = set(read), set(accepted)
        unread = [f for f in self.must_read if f not in read]
        if unread:
            return "Read this first: " + ", ".join(map(printable, unread))
        if {f.rule for f in self.warnings} - accepted:
            return "This skill has warnings. Answer each of them before approving."
        return ""

    def text(self, relative: str) -> list[str]:
        """Lines of a file, with invisible and control characters made visible."""
        try:
            content, _ = _decode(self.path / relative)
        except ScanError as exc:
            return [printable(exc)]
        if content is None:
            return ["(not a text file)"]
        return [printable(line.expandtabs(4), 4000) for line in content.splitlines()] or ["(empty)"]


def _names(items: list[str], limit: int = 5) -> str:
    shown = [printable(i, 100) for i in items[:limit]]
    return ", ".join(shown) + (f" and {len(items) - limit} more" if len(items) > limit else "")


def _allowed_tools(text: str) -> str:
    """The tools that a skill may use without a question, from `allowed-tools`."""
    text = "\n".join(text.splitlines())  # also for files with Windows line endings
    head = re.match(r"\s*---\s*\n(.*?)\n---\s*(?:\n|$)", text, re.S)
    found = re.search(r"^allowed-tools\s*:[ \t]*(.*(?:\n[ \t]*- .*)*)", head[1], re.M | re.I) if head else None
    return " ".join(re.sub(r"\n[ \t]*- ", ", ", found[1]).strip(" ,[]").split()) if found else ""


def _look_inside(review: Review) -> None:
    """Fill in what the files show: abilities, and which files matter most for the decision."""
    scripts, readable, hosts, commands, tools = [], [], [], False, ""
    for name in review.files:
        text, _ = _decode(review.path / name)
        if text is None:
            continue
        readable.append(name)
        if Path(name).suffix.lower() in _SCRIPTS or text.startswith("#!"):
            scripts.append(name)
        commands = commands or bool(_COMMANDS.search(text))
        hosts += [host for line in text.splitlines() for _, host in destinations(line)]
        if name == SKILL_FILE:
            tools = _allowed_tools(text)
    if any(f.rule == "SS503" for f in review.findings):
        review.abilities.append("Runs a command as soon as your agent loads it")
    if tools:
        review.abilities.append(f"Lets your agent use these tools without asking you: {printable(tools, 200)}")
    if scripts:
        review.abilities.append(f"Brings {'a program' if len(scripts) == 1 else f'{len(scripts)} programs'} that your agent can run: {_names(scripts)}")
    if commands:
        review.abilities.append("Tells your agent which commands to run")
    if hosts:
        review.abilities.append(f"Names these internet addresses: {_names(list(dict.fromkeys(hosts)))}")
    # Not enough for a warning, but a person who decides has to know.
    remarks: dict[str, list[str]] = {}
    for finding in review.findings:
        if finding.severity == "LOW" and finding.rule in (*PLAIN, "SS401"):
            text = PLAIN.get(finding.rule, "Contains files that are not text, so they were not checked")
            remarks.setdefault(text, []).append(review.place(finding) + ("" if finding.rule == "SS401" else f" line {finding.line}"))
    review.abilities += [f"{text}: {_names(places, 3)}" for text, places in remarks.items()]
    if not review.abilities:
        review.abilities.append("Gives your agent instructions. No programs, commands or internet addresses were found in it")
    suspicious = [review.place(f) for f in review.findings]
    # After a change you know the rest already. If it is not certain what changed, everything counts.
    known = review.changed and all(name in review.files for name in review.changed)
    wanted = [SKILL_FILE, *suspicious, *(review.changed if known else scripts)]
    review.must_read = [name for name in dict.fromkeys(wanted) if name in readable][:MUST_READ]


# --- skills you declined ----------------------------------------------------------------

def declined_path() -> Path:
    return Path.home() / ".skillseal" / "declined.json"


def _declined() -> dict:
    try:
        found = json.loads(declined_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}  # only a reminder: a skill is never allowed because of this file
    return found if isinstance(found, dict) else {}


def remember(review: Review, declined: bool) -> None:
    """Note that this exact version was declined, or forget that after an approval."""
    known = _declined()
    if not review.digest or (not declined and review.digest not in known):
        return
    known.pop(review.digest, None)
    if declined:
        known[review.digest] = {"name": review.name, "on": time.strftime("%Y-%m-%d")}
    from .setup import _atomic, _json

    _atomic(declined_path(), _json(known))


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
        reasons = " ".join(result.reasons)
        if not re.search(r"\bremoved: ", reasons):
            review.changed = [name.strip() for names in re.findall(r"\b(?:changed|added): ([^;]+)", reasons) for name in names.split(", ")]
        _look_inside(review)
        note = _declined().get(review.digest)
        if isinstance(note, dict):
            review.declined = printable(note.get("on", ""), 20) or "earlier"
            review.why = f"You declined exactly this version ({review.declined})"
    except (ScanError, SignError) as exc:
        review.problem = f"It cannot be checked: {exc}"
        if result.status == INVALID and result.reasons:
            review.problem = result.reasons[0]
    return review
