"""The owner's person file (commonroom#573, docs/layer.md conclusion 2): one small file in the room home, `person.md`,
with one dated line per fact. The room-wide targets `person_max_lines` and `person_max_tokens` in
commonroom/ways/policy.toml are reported, not enforced. Tokens are estimated as characters / 4, rounded up.

Line format: `YYYY-MM-DD text`. `add` refuses a line that looks like a secret (`SECRET_PATTERNS`)."""
from __future__ import annotations

import os
import re
import tempfile
from datetime import date
from pathlib import Path

from commonroom import ledger as ledger_mod, policy

FILENAME = "person.md"
MAX_LINES = policy.DEFAULTS["person_max_lines"]
MAX_TOKENS = policy.DEFAULTS["person_max_tokens"]
CACHE_READ_USD_PER_TOKEN = 0.0000002  # Estimate from the #629 scout report.
# What looks like a token or password. Short on purpose: a refusal costs the owner one reworded line.
SECRET_PATTERNS = (
    ("a GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("an API key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}|\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{30,}")),
    ("a Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),
    ("a bearer token", re.compile(r"\bbearer\s+[A-Za-z0-9._~+/=-]{16,}", re.I)),
    ("a password or secret", re.compile(r"\b(?:pass(?:word|wd)?|pwd|secret|token|api[_ -]?key)\b\s*(?:is\s*)?[:=]\s*\S{4,}", re.I)),
)
LONG_RUN = re.compile(r"\b[A-Za-z0-9+/_-]{40,}\b")  # Checked apart: a path or URL is let through.
DATED = re.compile(r"^\d{4}-\d{2}-\d{2} \S")


class PersonError(Exception):
    """A change refused; the message says why."""


def path(home: Path | None = None) -> Path:
    return (home if home is not None else ledger_mod.default_path().parent) / FILENAME


def tokens(lines: list[str]) -> int:
    """Estimated tokens: characters / 4 rounded up, counting each line's newline."""
    return -(-sum(len(x) + 1 for x in lines) // 4)


def target_overages(line_count: int, token_count: int) -> list[str]:
    """Describe each exceeded target, including the size and the amount over."""
    return [f"{count} {unit} ({count - target} over the target of {target})"
            for count, target, unit in ((line_count, MAX_LINES, "lines"),
                                        (token_count, MAX_TOKENS, "estimated tokens"))
            if count > target]


def load(home: Path | None = None) -> list[str]:
    target = path(home)
    if not target.exists():
        return []
    return [x for x in target.read_text(encoding="utf-8").splitlines() if x.strip()]


def save(lines: list[str], home: Path | None = None) -> None:
    target = path(home)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=FILENAME, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("".join(x + "\n" for x in lines))
    os.replace(tmp, target)


def _is_path_like(run: str) -> bool:
    """A folder path or URL: `/` separators, short word-like parts, no `+`. A base64 blob fails this."""
    if "/" not in run or "+" in run:
        return False
    parts = [x for x in run.split("/") if x]
    return all(len(x) < 40 and not (len(x) >= 16 and re.search(r"[a-z]", x) and re.search(r"[A-Z]", x)
                                    and re.search(r"\d", x)) for x in parts)


def secret_kind(text: str) -> str | None:
    kind = next((kind for kind, rx in SECRET_PATTERNS if rx.search(text)), None)
    if kind:
        return kind
    if any(not _is_path_like(m.group()) for m in LONG_RUN.finditer(text)):
        return "a long random string"
    return None


def add(text: str, home: Path | None = None, today: date | None = None) -> list[str]:
    """Add one dated line and return the file's lines. Refuse empty text and suspected secrets."""
    text = " ".join(text.split())
    if not text:
        raise PersonError("nothing to add: the line is empty")
    kind = secret_kind(text)
    if kind:
        raise PersonError(f"refused: the line looks like {kind}. The person file holds no secrets; reword it.")
    lines = load(home)
    new = f"{(today or date.today()).isoformat()} {text}"
    after = lines + [new]
    save(after, home)
    return after


def stale(lines: list[str], today: date, days: int) -> list[tuple[int, str]]:
    """The (1-based number, line) of each line dated more than `days` before `today`. Reads only; a line whose date
    does not parse is not flagged. Nothing is ever deleted here (commonroom#574)."""
    found = []
    for i, line in enumerate(lines, 1):
        try:
            age = (today - date.fromisoformat(line[:10])).days
        except ValueError:
            continue
        if age > days:
            found.append((i, line))
    return found


def from_note(note: dict, home: Path | None = None, today: date | None = None) -> list[str]:
    """Turn a note of kind `correction` (as `handshake.read_notes` returns it) into one dated line, through `add`, so the
    same secret check applies. The line is the note's first non-empty line, dated by the note when it has a date."""
    if note.get("kind") != "correction":
        raise PersonError(f"refused: {note.get('name')} is a note of kind {note.get('kind') or 'none'}, not a correction.")
    first = next((x for x in (note.get("text") or "").splitlines() if x.strip()), "")
    if not first:
        raise PersonError(f"nothing to add: {note.get('name')} has no text")
    when = date.fromtimestamp(note["at"]) if note.get("dated") else today
    return add(first, home, when)


def remove(n: int, home: Path | None = None) -> str:
    """Remove line `n` (1-based) and return it. Raises PersonError when there is no such line."""
    lines = load(home)
    if not 1 <= n <= len(lines):
        raise PersonError(f"no line {n}: the file has {len(lines)}")
    gone = lines.pop(n - 1)
    save(lines, home)
    return gone
