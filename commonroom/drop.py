"""`room drop` (commonroom#592, docs/layer.md): one cheap door for what happened somewhere the room cannot see.

The owner hands over a link or a paragraph, from another vendor's phone app or anywhere else, and it lands as a note in
a place's inbox, marked with where it came from. The room reads no other vendor's app and makes no model call: the text
is stored as given and the place's own session reads it. A place's inbox is `<room home>/place-inbox/<name>-<hash>/inbox`
(the home place keeps its inbox in its own folder, `<room home>/home/inbox`), so nothing is written into the owner's
folders. A note with no place goes to the home place."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from commonroom import handshake, home, ledger as ledger_mod, places, sessions

FOLDER = "place-inbox"
SENDER = "drop"


class DropError(Exception):
    pass


def resolve(data: dict, which: str | None) -> dict:
    """The saved place named or pathed `which`; the home place when None. Raises DropError when none or several match."""
    if which is None:
        homes = [p for p in data["places"].values() if p.get("home")]
        if not homes:
            raise DropError("there is no home place yet: run `room home`, or name a place.")
        return homes[0]
    key = sessions.path_key(which) if "/" in which or "\\" in which else None
    matches = [p for k, p in data["places"].items() if k == key or (key is None and Path(p["path"]).name.lower() == which.lower())]
    if len(matches) != 1:
        raise DropError(f"no place {which!r}" if not matches else f"{which!r} names {len(matches)} places: give the path")
    return matches[0]


def is_place(data: dict, which: str) -> bool:
    try:
        resolve(data, which)
    except DropError:
        return False
    return True


def inbox_owner(place: dict, room_home: Path | None = None) -> Path:
    """The folder whose `inbox/` holds this place's notes."""
    if place.get("home"):
        return Path(place["path"])
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", Path(place["path"]).name).strip("-")[:40] or "place"
    digest = hashlib.sha1(sessions.path_key(place["path"]).encode("utf-8")).hexdigest()[:8]
    return (room_home if room_home is not None else ledger_mod.default_path().parent) / FOLDER / f"{name}-{digest}"


def origin_of(text: str) -> str:
    return "link" if re.fullmatch(r"https?://\S+", text.strip()) else "text"


def drop(data: dict, which: str | None, text: str, source: str | None = None, now: float | None = None,
         room_home: Path | None = None) -> tuple[dict, Path]:
    """Leave `text` as a note in the place's inbox, with its origin in the front matter."""
    if not text.strip():
        raise DropError("the drop is empty.")
    place = resolve(data, which)
    extra = {"origin": origin_of(text), "source": source or "unknown"}
    path = handshake.write_note(inbox_owner(place, room_home), text, SENDER, None, now, "drop", extra)
    return place, path
