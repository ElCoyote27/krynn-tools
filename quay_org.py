"""Shared org-name validation for Quay tooling.

Import this instead of re-implementing the regex. Keeps SQL injection
surface closed and behaviour identical across all entry points.
"""

import re
import sys

ORG_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
# Quay allows up to 255 chars but we accept the realistic 1-128
ORG_MAX_LEN = 128


def checked_org(name: str) -> str:
    """Validate and return an org name, or exit(2) with a clear error."""
    if not name or not isinstance(name, str):
        print(f"[ERROR] Organization name is empty", file=sys.stderr)
        sys.exit(2)
    name = name.strip()
    if len(name) > ORG_MAX_LEN:
        print(f"[ERROR] Organization name too long ({len(name)} > {ORG_MAX_LEN})", file=sys.stderr)
        sys.exit(2)
    if not ORG_NAME_RE.fullmatch(name):
        print(f"[ERROR] Organization name {name!r} contains characters this tool will not embed in SQL "
              f"(allowed: A-Za-z0-9_.-)", file=sys.stderr)
        sys.exit(2)
    return name


def redact(s: str, keep: int = 4) -> str:
    """Return a redacted view of a secret for logs (e.g. AKIA****)."""
    if not s:
        return "(empty)"
    if len(s) <= keep:
        return "***"
    return s[:keep] + "***" + f" ({len(s)} chars)"
