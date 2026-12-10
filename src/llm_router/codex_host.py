"""Pure helpers for wiring llm-router into Codex CLI.

Everything Codex-specific that can be computed without touching the
filesystem lives here, so the installer and doctor share one definition and
the tests can pin it.

Two facts about Codex (0.153, verified 2026-09-04 against a real run) drive
this module:

1. Codex reads MCP servers from ``~/.codex/config.toml`` under
   ``[mcp_servers.<name>]``. Not ``config.yaml``, not ``config.json``.
2. Codex **silently skips** a hook from ``hooks.json`` unless
   ``config.toml`` carries a matching trust record::

       [hooks.state."<abs hooks.json>:<event_label>:<group>:<handler>"]
       trusted_hash = "sha256:<hex>"

   The hash is over a normalized identity of the hook, not the file text
   (codex-rs/hooks/src/engine/discovery.rs ``hook_hash`` +
   codex-rs/config/src/fingerprint.rs ``version_for_toml``): the handler
   config with defaults filled in, wrapped with the event label, serialized
   as canonical JSON (keys sorted recursively, no whitespace), SHA-256.
   An installer that writes the hook without the record installs nothing.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

DEFAULT_HOOK_TIMEOUT_SEC = 600
SESSION_END_DEFAULT_TIMEOUT_SEC = 30  # clamped separately by Codex; we never install one

MCP_SERVER_NAME = "llm_router"
MCP_TABLE = f"mcp_servers.{MCP_SERVER_NAME}"

# Routing doors that `codex exec` (approval policy "never") must be able to
# call without a prompt. Admin and agent-session tools are deliberately absent.
APPROVED_TOOLS = ("llm", "llm_act", "llm_edit", "llm_image", "llm_audio", "llm_route",
                  "llm_router_status", "llm_router_session")

AGENTS_BLOCK_START = "<!-- llm-router:start -->"
AGENTS_BLOCK_END = "<!-- llm-router:end -->"

# Codex event name -> label used in state keys and the hashed identity.
EVENT_LABELS = {
    "PreToolUse": "pre_tool_use",
    "PermissionRequest": "permission_request",
    "PostToolUse": "post_tool_use",
    "PreCompact": "pre_compact",
    "PostCompact": "post_compact",
    "SessionStart": "session_start",
    "SessionEnd": "session_end",
    "UserPromptSubmit": "user_prompt_submit",
    "SubagentStart": "subagent_start",
    "SubagentStop": "subagent_stop",
    "Stop": "stop",
}

# The events this router registers hooks for; trust records of any other event label are
# never the router's and are never pruned (PARITY review finding 1).
ROUTER_EVENTS = ("UserPromptSubmit", "PostToolUse", "Stop", "PreToolUse")

# Events whose matcher survives normalization. For the others Codex drops it
# before hashing (codex-rs/hooks/src/events/common.rs matcher_pattern_for_event).
EVENTS_WITH_MATCHER = frozenset({
    "PreToolUse", "PermissionRequest", "PostToolUse", "SessionStart", "SessionEnd",
    "SubagentStart", "SubagentStop", "PreCompact", "PostCompact",
})


def _canonical(value):
    if isinstance(value, dict):
        return {k: _canonical(value[k]) for k in sorted(value)}
    if isinstance(value, list):
        return [_canonical(v) for v in value]
    return value


def hook_trust_hash(event: str, handler: dict, matcher: str | None = None) -> str:
    """The ``trusted_hash`` Codex expects for one command hook.

    ``handler`` is the JSON object from hooks.json (``type``, ``command``,
    optional ``timeout``, ``async``, ``statusMessage``,
    ``additionalContextLimit``). Only ``type: command`` is supported here.
    """
    if event not in EVENT_LABELS:
        raise ValueError(f"unknown Codex hook event {event!r}")
    if handler.get("type", "command") != "command":
        raise ValueError("only command hooks are supported")
    normalized: dict = {
        "type": "command",
        "command": handler["command"],
        "timeout": int(handler.get("timeout") or DEFAULT_HOOK_TIMEOUT_SEC),
        "async": bool(handler.get("async", False)),
    }
    if handler.get("statusMessage"):
        normalized["statusMessage"] = handler["statusMessage"]
    limit = handler.get("additionalContextLimit")
    if limit is not None and limit != 2500:
        normalized["additionalContextLimit"] = limit
    identity: dict = {"event_name": EVENT_LABELS[event], "hooks": [normalized]}
    if event in EVENTS_WITH_MATCHER and matcher is not None:
        identity["matcher"] = matcher
    payload = json.dumps(_canonical(identity), separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def hook_state_key(hooks_json: Path | str, event: str, group_index: int, handler_index: int) -> str:
    return f"{hooks_json}:{EVENT_LABELS[event]}:{group_index}:{handler_index}"


def hook_state_table(key: str) -> str:
    """The TOML table header for one trust record (the key is always quoted)."""
    return f'hooks.state."{key}"'


def trust_records(hooks_json: Path | str, hooks_doc: dict, *, only_commands: set[str] | None = None) -> dict[str, str]:
    """``{state_key: trusted_hash}`` for every command hook in a hooks.json document.

    ``only_commands`` restricts the result to handlers whose command is in the
    set -- the installer trusts what it wrote and nothing else.
    """
    out: dict[str, str] = {}
    for event, groups in (hooks_doc.get("hooks") or {}).items():
        if event not in EVENT_LABELS or not isinstance(groups, list):
            continue
        for gi, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            matcher = group.get("matcher")
            for hi, handler in enumerate(group.get("hooks") or []):
                if not isinstance(handler, dict) or handler.get("type", "command") != "command":
                    continue
                if only_commands is not None and handler.get("command") not in only_commands:
                    continue
                out[hook_state_key(hooks_json, event, gi, hi)] = hook_trust_hash(event, handler, matcher)
    return out


# ── install hygiene ─────────────────────────────────────────────────────────
# A hook command that names an interpreter inside a git worktree or a research
# venv dies silently the day that directory is removed, and a moved interpreter
# changes the trust hash. Evidence: the live ~/.codex/hooks.json ran its hooks
# under ~/.rsi/.../wt-p20-run/.venv (PARITY.md gap 9, 2026-12-09).

# A research directory (PARITY.md gap 9: ~/.rsi/research/primary-plan/v16/coord/wt-p20-run/.venv)
# is volatile by name: ``.rsi`` is the owner's research tree and is deleted wholesale. Any other
# directory is volatile only when it is below a linked git worktree (a ``.git`` that is a FILE),
# which is exact. A bare word such as "worktrees" or "wt-" in a path is NOT enough: a uv tool
# env under ~/dev/worktrees-archive/ is stable (PARITY review finding 5).
_RESEARCH_DIRS = (".rsi",)


def is_volatile_python(command: str) -> bool:
    """True when the interpreter in a hook command lives somewhere that gets deleted: below
    a ``.rsi`` research directory, or below any directory holding a ``.git`` file (a linked
    git worktree). Only an absolute path is judged; a bare ``python3`` or
    ``<binary> run-hook`` is never volatile."""
    first = (command or "").strip().split(" ")[0]
    if not first.startswith("/"):
        return False
    path = Path(first)
    if any(part in _RESEARCH_DIRS for part in path.parts):
        return True
    return any((parent / ".git").is_file() for parent in path.parents)


def python_from_console_script(script: str | None) -> str | None:
    """The interpreter a console script (``llm-router``) was installed with, from its
    shebang -- for a ``uv tool`` / pipx install that is the tool environment's python."""
    if not script:
        return None
    try:
        with open(script, "rb") as fh:
            head = fh.readline(512).decode("utf-8", "replace").strip()
    except OSError:
        return None
    if not head.startswith("#!"):
        return None
    interp = head[2:].strip().split(" ")[0]
    if interp.startswith("/") and "env" not in Path(interp).name and Path(interp).exists():
        return interp
    return None


def _script_name(command: object) -> str | None:
    """The file name of the command's script argument, if the command is ``<exe> <abs path>``."""
    if not isinstance(command, str):
        return None
    parts = command.split()
    if len(parts) < 2:
        return None
    script = Path(parts[1])
    return script.name if script.is_absolute() else None


def router_hook_command_names() -> set:
    """The hook script file names the router copies into ``~/.llm-router/hooks`` on Codex
    install (this package's ``hooks/codex-*.py``). A trust record the router wrote has a
    command there; the pruner uses this so it removes only records the router itself
    created, never a user hook that happens to sit on an index the router used."""
    return {f"{p.name}" for p in (Path(__file__).parent / "hooks").glob("codex-*.py")}


def stale_trust_keys(config_toml_text: str, hooks_json: Path | str, hooks_doc: dict | None) -> list[str]:
    """Trust-record keys for ``hooks_json`` that are stale records of the ROUTER.

    A record is pruned only when every proof holds: numeric event/group/handler indices;
    an event label Codex defines and this router registers a hook for (``ROUTER_EVENTS``);
    a hooks document that parsed (``None`` -> keep everything); and the handler the
    document now has at that index being a hook script the router ships
    (``router_hook_command_names``).
    A record whose handler is now a user hook, or whose group was replaced by the router,
    is kept too. Records for an event label this router does not use or does not know
    (Codex documents PreModelRequest, PostModelRequest and Interrupt, and adds more), a
    malformed key, and everything when ``hooks_doc`` is None, are kept. Records for any
    other hooks file are never listed."""
    {v: k for k, v in EVENT_LABELS.items()}
    owned = {v: k for k, v in EVENT_LABELS.items() if k in ROUTER_EVENTS}
    prefix = f"{hooks_json}:"
    stale: list[str] = []
    for key in read_trust_records(config_toml_text):
        if not key.startswith(prefix):
            continue
        parts = key[len(prefix):].split(":")
        if hooks_doc is None or len(parts) != 3 or parts[0] not in owned \
                or not (parts[1].isdigit() and parts[2].isdigit()):
            continue  # not a router event label, or no proof either way: keep
        event = owned[parts[0]]
        groups = (hooks_doc.get("hooks") or {}).get(event)
        gi, hi = int(parts[1]), int(parts[2])
        names = router_hook_command_names()
        group = groups[gi] if isinstance(groups, list) and gi < len(groups) else None
        if not isinstance(group, dict):
            stale.append(key)  # router event, router hook index, no such group: out of range
            continue
        handlers = group.get("hooks")
        handler = (handlers[hi] if isinstance(handlers, list) and hi < len(handlers) else None)
        command = handler.get("command") if isinstance(handler, dict) else None
        if _script_name(command) in names:
            continue  # still the router's own hook at that position: trusted, keep
        if isinstance(handler, dict) and isinstance(command, str) and command.strip():
            continue  # a user hook now sits at that index: keep it
        stale.append(key)  # no handler left at that index, or an empty command
    return stale


# ── config.toml text surgery ────────────────────────────────────────────────
# Codex users hand-edit config.toml; never rewrite the file, only insert or
# replace the one table we own. tomllib reads, regex writes.

_TABLE_RE_TEMPLATE = r'^\[{header}\]\n(?:(?!\[).*\n?)*'


def _table_pattern(header_literal: str) -> re.Pattern:
    return re.compile(_TABLE_RE_TEMPLATE.format(header=re.escape(header_literal)), re.MULTILINE)


def upsert_toml_table(text: str, header_literal: str, body: str) -> str:
    """Replace the table ``[header_literal]`` (header text exactly as it
    appears between the brackets) or append it. Body lines are written as
    given; the caller quotes values."""
    block = f"[{header_literal}]\n{body.rstrip()}\n"
    pat = _table_pattern(header_literal)
    if pat.search(text):
        return pat.sub(lambda _m: block + "\n", text, count=1).rstrip("\n") + "\n"
    if not text.strip():
        return block
    sep = "" if text.endswith("\n") else "\n"
    return f"{text}{sep}\n{block}"


def replace_toml_keys(text: str, header_literal: str, values: dict[str, str]) -> tuple[str, bool]:
    """Update only the listed keys of the table ``[header_literal]``; keep every other
    line of it byte for byte (comments, a hand-added ``env`` subtable, ``tools.*``
    approvals), and append the missing keys at the end of the table.

    A key whose value spans more than one line is not rewritten: only its first line would
    be replaced, and that would corrupt the file. It is left exactly as it is, and the
    second element of the result says so, so the caller can report it instead.
    ``values`` are already TOML-encoded strings."""
    pat = _table_pattern(header_literal)
    match = pat.search(text)
    if match is None:
        return upsert_toml_table(text, header_literal, "\n".join(f"{k} = {v}" for k, v in values.items())), False
    block = match.group(0)
    lines = block.splitlines(keepends=True)
    done: dict[str, str] = {}
    skipped = False
    for li, line in enumerate(lines):
        kv = _KEY_VALUE_LINE.match(line)
        if kv is None:
            continue
        key = (_key_path(kv.group(1)) or [""])[0]
        if key not in values:
            continue
        if _whole_key_value(line):
            lines[li] = f"{key} = {values[key]}\n"
            done[key] = values[key]
        else:
            skipped = True
    missing = [k for k in values if k not in done]
    if missing and skipped:
        return text, True  # a missing key next to a multi-line one could duplicate it: leave the table as is
    last = len(lines)
    while last and not lines[last - 1].strip():
        last -= 1  # new keys go before the table's trailing blank lines
    if last and not lines[last - 1].endswith("\n"):
        lines[last - 1] += "\n"
    for offset, key in enumerate(missing):
        lines.insert(last + offset, f"{key} = {values[key]}\n")
    return text[:match.start()] + "".join(lines) + text[match.end():], skipped


def remove_toml_table(text: str, header_literal: str) -> str:
    pat = _table_pattern(header_literal)
    return pat.sub("", text, count=1)


_KEY_SEGMENT = re.compile(r'\s*(?:"((?:[^"\\\n]|\\.)*)"|\'([^\'\n]*)\'|([A-Za-z0-9_-]+))\s*')
# Leading whitespace is allowed: TOML permits an indented header, and a user's
# indented [keep] after our table must end it, not be swallowed with it (CODEX-2).
_HEADER_LINE = re.compile(r'^[ \t]*\[\[?([^\[\]\n]*)\]\]?\s*(?:#.*)?$')
_KEY_VALUE_LINE = re.compile(r'^\s*([^=#\n]+?)\s*=')


def _key_path(raw: str) -> list[str] | None:
    """The segments of a TOML dotted key (``a."b" . 'c'`` -> a, b, c), or None."""
    parts: list[str] = []
    pos = 0
    while True:
        m = _KEY_SEGMENT.match(raw, pos)
        if not m or m.end() == pos:
            return None
        basic, literal, bare = m.groups()
        if basic is not None:
            try:
                basic = json.loads(f'"{basic}"')
            except ValueError:
                return None
        parts.append(next(g for g in (basic, literal, bare) if g is not None))
        pos = m.end()
        if pos == len(raw):
            return parts
        if raw[pos] != ".":
            return None
        pos += 1


def _whole_key_value(line: str) -> bool:
    """True when ``line`` is a complete ``key = value`` on its own (a value that
    spans lines is not: removing its first line would corrupt the file)."""
    import tomllib
    try:
        tomllib.loads(line)
    except tomllib.TOMLDecodeError:
        return False
    return True


def remove_toml_subtree(text: str, header_literal: str) -> str:
    """Remove ``[header_literal]``, every ``[header_literal.<...>]`` table, and
    dotted keys that land inside it (``llm_router.tools.x.approval_mode = ...``
    under ``[mcp_servers]``, or at the root), in any quoting or spacing.

    Codex itself writes ``[mcp_servers.llm_router.tools.<tool>]`` when a user
    picks "always allow" on a tool we did not pre-approve. Removing only the
    tables we recorded leaves that one behind, and a server table with no
    ``command`` or ``url`` makes Codex refuse to start ("invalid transport").

    Comment lines at the end of a removed table, directly before a table that
    stays, belong to that table and are kept. A dotted key whose value spans
    lines is left alone; the caller re-checks and reports what remains.
    """
    target = _key_path(header_literal) or [header_literal]
    out: list[str] = []
    table: list[str] = []
    dropping = False
    trailing: list[str] = []  # comment/blank lines at the end of a dropped table
    for line in text.splitlines(keepends=True):
        header = _HEADER_LINE.match(line)
        # A '[' line we cannot parse still ends the table above it (as the old
        # regex did), so its body is never swallowed.
        path = (_key_path(header.group(1)) or ["\0"]) if header else None
        if path is not None:
            inside = path[:len(target)] == target
            if dropping and not inside:
                while trailing and not trailing[0].strip():
                    trailing.pop(0)
                out.extend(trailing)
            trailing = []
            table, dropping = path, inside
            if not dropping:
                out.append(line)
            continue
        if dropping:
            bare = line.strip()
            trailing = trailing + [line] if not bare or bare.startswith("#") else []
            continue
        kv = _KEY_VALUE_LINE.match(line)
        key = _key_path(kv.group(1)) if kv else None
        if key is not None and (table + key)[:len(target)] == target and _whole_key_value(line):
            continue
        out.append(line)
    return "".join(out)


def has_orphan_mcp_tables(config_toml_text: str) -> bool:
    """True when ``[mcp_servers.llm_router...]`` exists without a transport --
    the state Codex rejects with "invalid transport"."""
    entry = read_mcp_server(config_toml_text)
    return entry is not None and not entry.get("command") and not entry.get("url")


def toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)  # JSON string escaping is valid TOML basic-string escaping


def mcp_table_body(command: str, args: list[str]) -> str:
    return f"command = {toml_string(command)}\nargs = [{', '.join(toml_string(a) for a in args)}]"


def tool_table(tool: str) -> str:
    return f"{MCP_TABLE}.tools.{tool}"


def approved_tools() -> tuple[str, ...]:
    """APPROVED_TOOLS filtered to what the active tool surface registers."""
    try:
        from llm_router.tool_surface import registered_tools
        reg = registered_tools()
    except Exception:  # noqa: BLE001
        reg = None
    if reg is None:
        return APPROVED_TOOLS
    return tuple(t for t in APPROVED_TOOLS if t in reg)


def read_mcp_server(config_toml_text: str) -> dict | None:
    """The ``[mcp_servers.llm_router]`` table as a dict, or None."""
    import tomllib
    try:
        data = tomllib.loads(config_toml_text)
    except tomllib.TOMLDecodeError:
        return None
    entry = (data.get("mcp_servers") or {}).get(MCP_SERVER_NAME)
    return dict(entry) if isinstance(entry, dict) else None


def read_trust_records(config_toml_text: str) -> dict[str, str]:
    import tomllib
    try:
        data = tomllib.loads(config_toml_text)
    except tomllib.TOMLDecodeError:
        return {}
    state = ((data.get("hooks") or {}).get("state") or {})
    return {k: v.get("trusted_hash") for k, v in state.items() if isinstance(v, dict) and v.get("trusted_hash")}


# ── AGENTS.md marked block ──────────────────────────────────────────────────

def upsert_marked_block(text: str, body: str) -> str:
    """Insert or replace the llm-router block in an AGENTS.md. Everything
    outside the markers is preserved byte for byte."""
    block = f"{AGENTS_BLOCK_START}\n{body.strip()}\n{AGENTS_BLOCK_END}\n"
    pat = re.compile(re.escape(AGENTS_BLOCK_START) + r".*?" + re.escape(AGENTS_BLOCK_END) + r"\n?", re.DOTALL)
    if pat.search(text):
        return pat.sub(lambda _m: block, text, count=1)
    if not text.strip():
        return block
    sep = "" if text.endswith("\n") else "\n"
    return f"{text}{sep}\n{block}"


def remove_marked_block(text: str) -> str:
    pat = re.compile(r"\n*" + re.escape(AGENTS_BLOCK_START) + r".*?" + re.escape(AGENTS_BLOCK_END) + r"\n?", re.DOTALL)
    out = pat.sub("\n", text, count=1)
    out = re.sub(r"\n{3,}", "\n\n", out).strip("\n")
    return out + "\n" if out else ""
