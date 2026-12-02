"""The owner's optional Claude Code deny rules (commonroom#582). No defaults are active."""
from pathlib import Path
import json
import os
import re
import shlex

FILENAME = "limits.txt"
TEMPLATE = Path(__file__).parent / "ways" / "templates" / FILENAME


def load(path: Path) -> list[str]:
    text = (path if path.exists() else TEMPLATE).read_text(encoding="utf-8")
    rules = []
    for n, line in enumerate(text.splitlines(), 1):
        rule = line.strip()
        if not rule or rule.startswith("#"):
            continue
        if not re.fullmatch(r"[^\s()]+(?:\(.+\))?", rule):
            raise ValueError(f"{path}:{n}: expected Tool or Tool(specifier)")
        if rule not in rules:
            rules.append(rule)
    return rules


def plan(data: dict, rules: list[str], owned: list[str]) -> tuple[list[str], list[str]]:
    """Merge rules, removing only previously installed ones absent from the list."""
    permissions = data.get("permissions", {})
    if not isinstance(permissions, dict):
        raise ValueError("permissions must be a JSON object")
    deny = permissions.get("deny", [])
    if not isinstance(deny, list) or any(not isinstance(x, str) for x in deny):
        raise ValueError("permissions.deny must be a list of strings")
    removed = [r for r in owned if r not in rules and r in deny]
    added = [r for r in rules if r not in deny]
    if added or removed:
        keep = list(deny)
        for rule in removed:
            keep.remove(rule)
        data.setdefault("permissions", {})["deny"] = keep + added
    return added, removed


def remove(data: dict, entry: dict) -> bool:
    _, removed = plan(data, [], entry.get("deny_added", []))
    changed = bool(removed)
    permissions = data.get("permissions", {})
    if entry.get("deny_created") and permissions.get("deny") == []:
        del permissions["deny"]
        changed = True
    if "permissions" in entry.get("created", []) and not permissions:
        data.pop("permissions", None)
        changed = True
    return changed


def home() -> Path:
    return Path(os.environ.get("COMMONROOM_HOME") or Path.home() / ".commonroom")


def numbered(path: Path) -> list[tuple[int, str]]:
    """The active (line number, rule) pairs of the owner's list. A missing file is an empty list."""
    if not path.exists():
        return []
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        rule = line.strip()
        if rule and not rule.startswith("#") and re.fullmatch(r"[^\s()]+(?:\(.+\))?", rule):
            out.append((n, rule))
    return out


def in_force(room_home: Path) -> dict:
    """Read-only page state: live hook lines plus Room's deny rules still installed after list edits."""
    path = room_home / FILENAME
    rows, error = {}, None
    try:
        for n, rule in numbered(path):
            rows.setdefault(rule, {"rule": rule, "line": n, "deny": False})
        manifest = room_home / "install.json"
        installed = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
        for filename, entry in installed.items():
            if not isinstance(entry, dict) or "deny_added" not in entry:
                continue
            settings = Path(filename)
            data = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
            deny = data.get("permissions", {}).get("deny", [])
            if not isinstance(deny, list) or any(not isinstance(r, str) for r in deny):
                raise ValueError(f"{settings}: permissions.deny must be a list of strings")
            for rule in dict.fromkeys([*rows, *entry["deny_added"]]):
                if rule in deny:
                    rows.setdefault(rule, {"rule": rule, "line": None, "deny": False})["deny"] = True
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        error = f"The limits in force can't be fully read: {exc}"
    return {"file": str(path), "rules": list(rows.values()), "error": error}


def _case_insensitive() -> bool:
    return os.name == "nt"


_POWERSHELLS = {"pwsh", "powershell"}
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"} | _POWERSHELLS
_COMMAND_FLAGS = {"-c", "-lc", "-ic", "-command", "-c:", "-commandwithargs"}
_PS_LOGICAL = re.compile(r"(?<![^\s()])-(?:and|or)(?=\s*\$?\()", re.I)


def _substitutions(command: str, powershell: bool) -> list[str]:
    """Bodies of $(...) and Bash backtick substitutions outside single quotes."""
    out, quote, i, n = [], None, 0, len(command)
    escape = "`" if powershell else "\\"
    while i < n:
        c = command[i]
        if c == escape and quote != "'":
            i += 2
            continue
        if quote == "'":
            quote = None if c == "'" else quote
        elif c == "'" and quote is None:
            quote = "'"
        elif c == '"':
            quote = None if quote == '"' else '"'
        elif c == "$" and command[i + 1:i + 2] == "(":
            depth, j = 1, i + 2
            while j < n and depth:
                depth += (command[j] == "(") - (command[j] == ")")
                j += 1
            out.append(command[i + 2:j - (1 if depth == 0 else 0)])
            i = j  # statements() recurses into the body, so nested ones are found there
            continue
        elif c == "`":
            j = i + 1
            while j < n and command[j] != "`":
                j += 2 if command[j] == "\\" else 1
            out.append(command[i + 1:j])
            i = j
        i += 1
    return out


_FIRST = re.compile(r"""\s*("[^"]*"|'[^']*'|\S+)(.*)""", re.S)
MAX_DEPTH = 256  # nested $(...), backtick and wrapper levels; deeper is refused (TooDeep), never run through
MAX_WORK = 200_000  # total characters examined across every level of one command


class TooDeep(Exception):
    """A command nests substitutions or shell wrappers past MAX_DEPTH: the matcher treats it as matching."""


def _wrapped(statement: str) -> tuple[str, bool] | None:
    """The command string a `bash -c` / `pwsh -Command` style wrapper runs, if this statement is one."""
    m = _FIRST.fullmatch(statement)
    if not m:
        return None
    # the program is read without shlex, which would drop the backslashes of a Windows path to bash.exe
    program = m.group(1).strip("\"'")
    shell = re.sub(r"\.exe$", "", re.split(r"[/\\]", program)[-1].lower())
    if shell not in _SHELLS:
        return None
    try:
        tokens = shlex.split(m.group(2))
    except ValueError:
        return None
    for k, token in enumerate(tokens):
        if token.lower() in _COMMAND_FLAGS and k + 1 < len(tokens):
            return " ".join(tokens[k + 1:]), shell in _POWERSHELLS
    return None


def statements(command: str, _depth: int = 0, _budget: list[int] | None = None, *, powershell: bool = False) -> list[str]:
    """Statements of a command, including those inside $(...), backticks and shell wrappers.
    Raises TooDeep past MAX_DEPTH levels, or once the characters examined across all levels pass
    MAX_WORK (a substitution inside a wrapper payload is reached twice per level, so depth alone
    does not bound the work)."""
    if _budget is None:
        _budget = [MAX_WORK]
    _budget[0] -= len(command) + 1
    if _depth > MAX_DEPTH or _budget[0] < 0:
        raise TooDeep
    parts = _split(command, powershell)
    if powershell:
        # Keep full statements matchable even when their arguments contain expression groups.
        parts = list(dict.fromkeys([*parts, *_split(command, powershell, expressions=True)]))
    out = parts.copy()
    for inner in _substitutions(command, powershell):
        out.extend(statements(inner, _depth + 1, _budget, powershell=powershell))
    for stmt in parts:
        wrapped = _wrapped(stmt)
        if wrapped:
            payload, inner_powershell = wrapped
            out.extend(statements(payload, _depth + 1, _budget, powershell=inner_powershell))
    return out


def _split(command: str, powershell: bool, *, expressions: bool = False) -> list[str]:
    """Split outside quotes, optionally looking inside PowerShell expressions."""
    out, cur, quote, i = [], [], None, 0
    separators = ";|&\n()" if expressions else ";|&\n"
    while i < len(command):
        c = command[i]
        if powershell and c == "`" and quote != "'" and i + 1 < len(command):
            cur.extend(command[i:i + 2])
            i += 2
            continue
        if quote:
            cur.append(c)
            if not powershell and c == "\\" and quote == '"' and i + 1 < len(command):
                i += 1
                cur.append(command[i])
            elif c == quote:
                quote = None
        elif c in "'\"":
            quote = c
            cur.append(c)
        elif c in separators:
            out.append("".join(cur))
            cur = []
        elif expressions and c == "-" and (logical := _PS_LOGICAL.match(command, i)):
            out.append("".join(cur))
            cur = []
            i = logical.end()
            continue
        else:
            cur.append(c)
        i += 1
    out.append("".join(cur))
    return [x.strip() for x in out if x.strip()]


def _glob(pattern: str, text: str, path: bool) -> bool:
    if path:
        pattern, text = os.path.expanduser(pattern).replace("\\", "/"), text.replace("\\", "/")
        regex = re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
    else:
        if pattern.endswith(":*") and text == pattern[:-2]:
            return True
        pattern = pattern[:-2] + " *" if pattern.endswith(":*") else pattern
        regex = re.escape(pattern).replace(r"\*", ".*")
    flags = re.S | (re.I if path and _case_insensitive() else 0)
    return re.fullmatch(regex, text, flags) is not None


def matches(rule: str, tool: str, tool_input: dict) -> bool:
    """Whether a Claude Code permission rule (Tool or Tool(specifier)) names this tool call."""
    name, _, rest = rule.partition("(")
    spec = rest[:-1] if rest else None
    if name != tool:
        return False
    if tool in ("Bash", "PowerShell"):
        command = tool_input.get("command")
        if not isinstance(command, str):
            return False
        if spec is None:
            return True
        try:
            parts = statements(command, powershell=tool == "PowerShell")
        except TooDeep:
            return True   # fail closed: too deeply nested to read
        return any(_glob(spec, c, False) for c in [command.strip(), *parts])
    if spec is None:
        return True
    target = tool_input.get("file_path") or tool_input.get("path") or tool_input.get("notebook_path")
    return isinstance(target, str) and _glob(spec, target, True)


def first_match(path: Path, tool: str, tool_input: dict) -> tuple[int, str] | None:
    return next(((n, r) for n, r in numbered(path) if matches(r, tool, tool_input)), None)
