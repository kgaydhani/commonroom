"""Project configuration: `room.toml` in the project repo, layered over defaults."""
from __future__ import annotations

import copy
import os
import re
import tomllib
from pathlib import Path, PurePosixPath, PureWindowsPath

DEFAULTS = {
    # `board`: where the project's items live. "github" (the default) is its repo's issues; "local" keeps them in files in the
    # project's room folder and needs no `repo` (commonroom#455).
    "project": {"name": None, "repo": None, "mission": "", "board": "github"},
    # `approve`: how much of the planner's work waits for the owner (commonroom#413). "never" (the default) runs every
    # `status:ready` item; "item" starts a builder or scout only on an issue that also has `owner:approved`; "plan" also
    # accepts an item whose `Plan: #N` line names an open `kind:plan` issue that has `owner:approved` (commonroom#430).
    "goal": {"milestone": None, "approve": "never"},
    "budget": {
        # Claude is shared with the owner's own sessions, so it keeps reserves and is paced.
        "claude": {"reserve_weekly": 25, "reserve_5h": 10, "pace": True, "weekly_slack": 8, "front_load": 0.3},
        # Codex may be run dry by default.
        "codex": {"reserve_weekly": 0, "reserve_5h": 0, "pace": False, "weekly_slack": 0, "front_load": 1.0},
    },
    "freshness_seconds": 600,
    "breakers": {"no_output_runs": 3, "task_failures": 2},
    # A second Claude slot builds in parallel only when the queue is deep and weekly use is well under pace.
    "parallel": {"claude_slots": 2, "min_ready": 3, "min_pace_headroom": 15, "max_5h": 60},
    # While the owner uses Claude elsewhere on this machine, extra slots yield and no new work starts above this
    # share of the 5-hour window, so the owner's own sessions keep room to breathe.
    "owner": {"active_minutes": 20, "new_work_cap_5h": 70},
    # Reasoning effort per role (`claude --effort`). Unlisted roles use the CLI's default. Recorded on every run.
    "effort": {"director": "high", "auditor": "high"},
    "director_share_max": 0.15,
    # The headless director also steers on a cadence, with no other trigger: every `steer_every_hours` since its
    # last run (0 turns it off). commonroom#41. `wake_on_change`: a list of `{ path, key, say }`; when the project's JSON
    # file at `path` holds a new value under `key`, the director is woken with the `say` fields quoted (commonroom#688).
    "director": {"steer_every_hours": 3},
    # Shown by `room status`; the director keeps the ready queue under it (commonroom#654: 15 drained in half a day).
    "board": {"ready_cap": 25},
    # Worker logs in `~/.commonroom/logs` older than `keep_days` (at least 1) are deleted by housekeeping (commonroom#162).
    "logs": {"keep_days": 14},
    # `test` is the project's test command. `ci = false` declares the repo has no GitHub CI: housekeeping then merges on
    # a reviewer's approval that states a passing run of `test` on the PR head (dispatch.tested_on_head).
    "checks": {},
    "dispatch": {"hold_while": [], "hold_while_max_hours": 6},
    # `background = [<role>, ...]` lists on-demand roles whose `role:<name>` issues run only in spare allowance, after
    # builds, reviews and research: the gate passes, pace headroom is at least `[parallel] min_pace_headroom`, the owner
    # is away, and no other autonomous run on the provider is running. `background_window = "HH:MM-HH:MM"` (local time,
    # may wrap midnight) limits them to those hours. Unset: no background roles (commonroom#157).
    "roles": {},
    # A guest project rides on a host project's plan (commonroom#31). `host` is the host's folder: the guest uses the
    # host's budget gate and is held by the host's room-wide stops. `max` caps the guest's share of autonomous run time
    # per provider over the trailing `hours`, unless no other project has used that provider for `idle_minutes`.
    # Empty: the project is not a guest and has the whole allowance (unchanged behaviour).
    "share": {},
    # `director_paths`: globs of repo-relative files. A PR that changes one merges only once a `[agent:director]`
    # `REVIEW: APPROVE` follows its last commit, on top of the usual approval (commonroom#49). Empty: no extra gate.
    # `director_paths_additive`: globs (a subset of `director_paths`) where a PR whose patch only adds lines needs no
    # stamp for that file; a removed or changed line, or an unreadable patch, still does (commonroom#672). Empty: none.
    "merge": {},
    # `scratch_env`: environment variables a Codex worker gets pointed at `<worktree>/.scratch/<name lowercased>`,
    # because its sandbox writes only inside the worktree (commonroom#81). Empty: the environment is unchanged.
    "codex": {},
    # `issue` and `deadlines` (local "HH:MM"): the owner's digest is due on that issue by each deadline. A missed one
    # wakes the director to post it (commonroom#82). Empty: no check.
    "bulletin": {},
    # `ntfy_topic` (and optional `ntfy_server`): owner notifications that reach a phone through ntfy (commonroom#151).
    # Empty: nothing is sent.
    "notify": {},
    # `[schedule.<role>]`: open a `role:<role>` + `status:ready` issue in the goal milestone at each `at` local time
    # ("HH:MM" or a list) or every `every_hours` (commonroom#151). Empty: nothing is scheduled.
    "schedule": {},
    # `commands`: argv lists `room tick` runs in the project folder on every heartbeat; "{python}" is the room's
    # interpreter (commonroom#151). Empty: nothing runs.
    "heartbeat": {},
    # `landed`: an argv list run in the project folder ("{python}", "{since}" = UTC ISO start of the 24 h window); each
    # non-empty line it prints is one thing that landed. The progress breaker counts those instead of merges
    # (commonroom#246). Unset: a merge is what landed.
    "progress": {},
    # Per-merge targets the dashboard and digest measure against (commonroom#211). Only reported: nothing is gated on them.
    "targets": {"review_runs_per_merge": 2, "input_tokens_per_merge": 4000000},
}

# The heartbeat names the project it was started for here, so a guest rides on whichever project is the host now
# (commonroom#151). It only overrides `[share] host` in a project that has a `[share]` table.
HOST_ENV = "COMMONROOM_HOST"

APPROVE = ("never", "item", "plan")
APPROVED = "owner:approved"
PLAN = "kind:plan"
# `Plan: #<n>` on a line of its own in an item's body names its plan; prose further along a line doesn't (commonroom#430).
PLAN_LINE = re.compile(r"^[ \t]*Plan:[ \t]*#(\d+)[ \t\r]*$", re.I | re.M)


def plan_of(body: str | None) -> int | None:
    """The plan an item's body names with a `Plan: #<n>` line, or None."""
    m = PLAN_LINE.search(body or "")
    return int(m.group(1)) if m else None


CAPABILITY = "kind:capability"
WAIVED = "owner:waived"
# `Scout: #<n>` on a line of its own names the closed scout item that answered "does this already exist?" (commonroom#439).
SCOUT_LINE = re.compile(r"^[ \t]*Scout:[ \t]*#(\d+)[ \t\r]*$", re.I | re.M)


def scout_of(body: str | None) -> int | None:
    """The scout item an item's body names with a `Scout: #<n>` line, or None."""
    m = SCOUT_LINE.search(body or "")
    return int(m.group(1)) if m else None


class ConfigError(ValueError):
    """A `room.toml` value the room does not accept; the message names the key."""


# What a guest takes from its host, so both pass through one budget gate.
GATE_KEYS = ("budget", "owner", "freshness_seconds")


def merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = value
    return result


def find_config(start: Path | None = None) -> Path | None:
    here = (start or Path.cwd()).resolve()
    for folder in (here, *here.parents):
        candidate = folder / "room.toml"
        if candidate.is_file():
            return candidate
    return None


def load(path: Path | None = None, follow_host: bool = True) -> dict:
    """Return the merged config; `_path` and `_root` locate the project when one was found. A guest (`[share] host`)
    takes the host's budget gate settings, and `_host` names the host project."""
    path = path or find_config()
    if path is None:
        return merge(DEFAULTS, {"_path": None, "_root": None})
    with open(path, "rb") as handle:
        data = tomllib.load(handle)
    cfg = merge(DEFAULTS, data) | {"_path": str(path), "_root": str(Path(path).parent)}
    approve(cfg, path)
    board_kind(cfg, path)
    dispatch_hold(cfg, path)
    host = (cfg.get("share") or {}).get("host")
    if cfg.get("share") and os.environ.get(HOST_ENV):
        host = cfg["share"]["host"] = os.environ[HOST_ENV]
    if host and follow_host:
        host_path = Path(host) if str(host).endswith(".toml") else Path(host) / "room.toml"
        # A heartbeat started for the guest's own folder makes it its own host: then it has no host.
        if host_path.is_file() and not _same_file(host_path, Path(path)):
            host_cfg = load(host_path, follow_host=False)
            # Its own settings are kept: a project in the pie's registry is nobody's guest (commonroom#241).
            cfg["_own"] = {key: copy.deepcopy(cfg[key]) for key in GATE_KEYS}
            cfg["_own_budget"] = copy.deepcopy(data.get("budget") or {})   # only what its own file sets
            for key in GATE_KEYS:
                cfg[key] = copy.deepcopy(host_cfg[key])
            cfg["_host"] = host_cfg["project"].get("name")
    return cfg


def load_text(text: str) -> dict:
    """The merged config of a `room.toml` given as text (a file read from a commit), with no host followed.
    Raises tomllib.TOMLDecodeError or ConfigError when it doesn't parse or has a value the room doesn't accept."""
    cfg = merge(DEFAULTS, tomllib.loads(text))
    approve(cfg)
    board_kind(cfg)
    dispatch_hold(cfg)
    return cfg


def _same_file(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def approve(cfg: dict, path: Path | str | None = None) -> str:
    """`[goal] approve`: "never", "item" or "plan" (commonroom#413, #430). Any other value is a ConfigError naming the key."""
    value = (cfg.get("goal") or {}).get("approve", "never")
    if value not in APPROVE:
        where = f"{path}: " if path else ""
        raise ConfigError(f"{where}[goal] approve = {value!r} is not one of {', '.join(repr(a) for a in APPROVE)}")
    return value


LOCAL_AUTHOR = "room"   # localboard.AUTHOR; not imported so config stays free of other room modules
LOCAL_OWNER = "owner"   # the author `LocalBoard.owner_comment` writes: `room comment` on a local board
BOARDS = ("github", "local")


def board_kind(cfg: dict, path: Path | str | None = None) -> str:
    """`[project] board`: "github" or "local" (commonroom#455). Any other value is a ConfigError naming the key."""
    value = (cfg.get("project") or {}).get("board", "github")
    if value not in BOARDS:
        where = f"{path}: " if path else ""
        raise ConfigError(f"{where}[project] board = {value!r} is not one of {', '.join(repr(b) for b in BOARDS)}")
    return value


def dispatch_hold(cfg: dict, path: Path | str | None = None) -> None:
    """`[dispatch] hold_while` (a list of relative paths with no `..`) and `hold_while_max_hours` (a positive number)
    (commonroom#738). Anything else is a ConfigError naming the key."""
    where = f"{path}: " if path else ""
    settings = cfg.get("dispatch") or {}
    paths = settings.get("hold_while", [])
    if not isinstance(paths, list):
        raise ConfigError(f"{where}[dispatch] hold_while = {paths!r} must be a list of paths relative to the project root")
    for item in paths:
        if not isinstance(item, str) or not item:
            raise ConfigError(f"{where}[dispatch] hold_while has {item!r}: each entry must be a non-empty path string")
        for kind in (PurePosixPath, PureWindowsPath):
            parts = kind(item)
            if parts.anchor or parts.drive or ".." in parts.parts:
                raise ConfigError(f"{where}[dispatch] hold_while has {item!r}: paths must be relative to the project root, with no '..'")
    hours = settings.get("hold_while_max_hours", 6)
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not hours > 0:
        raise ConfigError(f"{where}[dispatch] hold_while_max_hours = {hours!r} must be a positive number")


def owner(cfg: dict) -> str:
    """The owner's GitHub login: `[project] owner`, else the repo's owner."""
    project = cfg.get("project") or {}
    return project.get("owner") or str(project.get("repo") or "").split("/", 1)[0]


def trusted(cfg: dict) -> set[str]:
    """The GitHub logins whose issues, comments and PRs the room acts on, lower-cased (commonroom#176): the owner, whose
    account the agents post as, plus `[project] trusted` (a list, e.g. a co-editor's login). Nobody else."""
    extra = (cfg.get("project") or {}).get("trusted") or []
    logins = {str(login).lower() for login in [owner(cfg), *([extra] if isinstance(extra, str) else extra)] if login}
    if board_kind(cfg) == "local":
        logins |= {LOCAL_AUTHOR, LOCAL_OWNER}   # everything on a local board is written by the room's own files (commonroom#455); the owner's comments reach the prompt (commonroom#651)
    return logins


def has_ci(cfg: dict) -> bool:
    """False only when the project declares `[checks] ci = false`."""
    return bool((cfg.get("checks") or {}).get("ci", True))


def budget(config: dict, provider: str) -> dict:
    return config["budget"].get(provider) or DEFAULTS["budget"]["claude"]
