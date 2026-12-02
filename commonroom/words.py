"""The owner's typed words, carried back into a session (commonroom#632).

`hook._record_words` appends each prompt to `words/<session>.md` in the room home (commonroom#631), whole. This reads
that file back: the text a compacted session, or one taking a handover brief, is given. It judges nothing and calls no
model: when the whole record fits it is all carried, in order; when it does not,
the first messages and the newest ones are kept and the middle is left out, never only the tail, because what he said
first is often what everything after it depends on (owner, 25 Nov 2026, commonroom#632). The full file's path is always
given, with a read instruction when the inline record is incomplete. The room it has is the smaller of
`words_carry_tokens` (characters / 4) and what Claude Code passes on inline:
past that it gives the session only a file path and a short preview, which would lose nearly all of it.
"""
from __future__ import annotations

import re
from pathlib import Path

from commonroom import places, policy
from commonroom.waytext import fill_way, read_way

SESSION_ID = re.compile(r"[a-zA-Z0-9_-]+")
DEVICE_NAME = re.compile(r"CON|PRN|AUX|NUL|(?:COM|LPT)[0-9]", re.IGNORECASE)
ENTRY = re.compile(r"^(?=\d{4}-\d\d-\d\d \d\d:\d\d )", re.MULTILINE)   # each entry opens with its stamp (hook._record_words)
WAYS = Path(__file__).resolve().parent / "ways" / "handshake"
CARRY = read_way(WAYS / "words-carry.md")
READ_ALL = read_way(WAYS / "words-carry-partial.md")
HEAD_SHARE = 0.4   # the part of the budget given to his first messages when the record does not fit
HOOK_CHARS = 10000    # a hook's additionalContext, whole: https://code.claude.com/docs/en/hooks
SHELL_CHARS = 25000   # a command's output, about 30,000 less CRLFs: https://code.claude.com/docs/en/tools-reference
CUT = "…"             # marks the side of a message that was cut


def size(text: str) -> int:
    """The length Claude Code counts: UTF-16 units, so an emoji is two."""
    return len(text.encode("utf-16-le")) // 2


def _cut(entry: str, room: int, newest: bool) -> str:
    """The start (or the end, with `newest`) of `entry`, marked, at most `room` long."""
    keep = room - size(CUT)
    part = entry[-keep:] if newest else entry[:keep]
    while size(part) > keep:
        excess = (size(part) - keep + 1) // 2
        part = part[excess:] if newest else part[:-excess]
    return CUT + part if newest else part + CUT


def file_of(session) -> Path | None:
    """The words file of `session`, or None when the id is not a safe file name."""
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session) or DEVICE_NAME.fullmatch(session):
        return None
    return places.path_file().parent / "words" / f"{session}.md"


def _fit(entries: list[str], room: int, newest: bool) -> list[str]:
    """Whole entries from the start (or the end, with `newest`) of `entries` while they fit in `room`; an entry too big
    for what is left is cut to fit when it would otherwise be the only one, so one long message never empties the carry."""
    taken: list[str] = []
    for entry in (reversed(entries) if newest else entries):
        if size(entry) > room:
            if not taken and room > size(CUT):
                taken.append(_cut(entry, room, newest))
            break
        taken.append(entry)
        room -= size(entry)
    return taken[::-1] if newest else taken


def carry(session, limit: int) -> str:
    """The words block for `session`, at most `limit` long: a line saying what is shown and where the rest is, then his
    messages as typed. "" when `words_carry_tokens` is 0, the session has no words file, or the file cannot be read."""
    tokens = policy.DEFAULTS["words_carry_tokens"]
    path = file_of(session)
    if tokens <= 0 or path is None:
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    entries = [e for e in ENTRY.split(text) if e.strip()]
    if not entries:
        return ""
    body = "".join(entries).rstrip("\n")
    header = fill_way(CARRY, left=0, action="All:", path=path)
    if size(body) <= min(tokens * 4, limit - size(header) - 1):
        return header + "\n" + body

    # Reserve for the largest possible omission count and the newline a cut first entry gains.
    head = size(fill_way(CARRY, left=len(entries), action=READ_ALL, path=path)) + 2
    budget = min(tokens * 4, limit - head)
    first = _fit(entries, int(budget * HEAD_SHARE), newest=False)
    last = _fit(entries[len(first):], budget - sum(map(size, first)), newest=True)
    shown = first + last
    if not shown:
        return ""
    body = "".join(e if e.endswith("\n") else e + "\n" for e in shown)
    header = fill_way(CARRY, left=len(entries) - len(shown), action=READ_ALL, path=path)
    return header + "\n" + body.rstrip("\n")
