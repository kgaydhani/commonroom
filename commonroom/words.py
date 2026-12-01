"""The owner's typed words, carried back into a session (commonroom#632).

`hook._record_words` appends each prompt to `words/<session>.md` in the room home (commonroom#631), whole. This reads
that file back: the text a compacted session, or one taking a handover brief, is given. It judges nothing and calls no
model: when the whole record fits in `words_carry_tokens` (characters / 4) it is all carried, in order; when it does not,
the first messages and the newest ones are kept and the middle is left out, never only the tail, because what he said
first is often what everything after it depends on (owner, 25 Nov 2026, commonroom#632). The full file's path is always
given.
"""
from __future__ import annotations

import re
from pathlib import Path

from commonroom import places, policy
from commonroom.waytext import fill_way, read_way

SESSION_ID = re.compile(r"[a-zA-Z0-9_-]+")
DEVICE_NAME = re.compile(r"CON|PRN|AUX|NUL|(?:COM|LPT)[0-9]", re.IGNORECASE)
ENTRY = re.compile(r"^(?=\d{4}-\d\d-\d\d \d\d:\d\d )", re.MULTILINE)   # each entry opens with its stamp (hook._record_words)
CARRY = read_way(Path(__file__).resolve().parent / "ways" / "handshake" / "words-carry.md")
HEAD_SHARE = 0.4   # the part of the budget given to his first messages when the record does not fit


def file_of(session) -> Path | None:
    """The words file of `session`, or None when the id is not a safe file name."""
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session) or DEVICE_NAME.fullmatch(session):
        return None
    return places.path_file().parent / "words" / f"{session}.md"


def _fit(entries: list[str], room: int, newest: bool) -> list[str]:
    """Whole entries from the start (or the end, with `newest`) of `entries` while they fit in `room` characters; an entry
    too big for what is left is cut to fit, so one long message never empties the carry."""
    taken: list[str] = []
    for entry in (reversed(entries) if newest else entries):
        if len(entry) > room:
            if not taken and room > 0:
                taken.append(entry[-room:] if newest else entry[:room])
            break
        taken.append(entry)
        room -= len(entry)
    return taken[::-1] if newest else taken


def carry(session) -> str:
    """The words block for `session`: a line saying what is shown and where the rest is, then his messages as typed.
    "" when `words_carry_tokens` is 0, the session has no words file, or the file cannot be read."""
    budget = policy.DEFAULTS["words_carry_tokens"] * 4
    path = file_of(session)
    if budget <= 0 or path is None:
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    entries = [e for e in ENTRY.split(text) if e.strip()]
    if not entries:
        return ""
    if sum(len(e) for e in entries) <= budget:
        shown, left = entries, 0
    else:
        first = _fit(entries, int(budget * HEAD_SHARE), newest=False)
        rest = entries[len(first):]
        last = _fit(rest, budget - sum(len(e) for e in first), newest=True)
        shown, left = first + last, len(entries) - len(first) - len(last)
    body = "".join(e if e.endswith("\n") else e + "\n" for e in shown)
    return fill_way(CARRY, left=str(left), path=str(path)) + "\n" + body.rstrip("\n")
