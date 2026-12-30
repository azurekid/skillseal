"""Safe rendering of untrusted names.

File and folder names come from whoever wrote the skill, and Skillseal prints
them to terminals, CI logs and (through hooks) into the agent's own context.
A name must not be able to forge an output line, hide text with terminal escape
codes or start a GitHub Actions workflow command.
"""

from __future__ import annotations


def printable(value: object, limit: int = 1000) -> str:
    """One line of visible text: control, invisible and bidi characters are escaped."""
    out = "".join(c if c.isprintable() else c.encode("unicode_escape", "backslashreplace").decode() for c in str(value))
    return out if len(out) <= limit else out[:limit] + "..."
