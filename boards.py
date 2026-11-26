"""Per-session swarm boards.

A Discord thread, a CLI session and a cron job are different conversations and
should not share one board. Root resolution, most specific first:

  1. an explicit ``root`` argument on the tool call or command
  2. a sticky root this session chose with ``/swarm use PATH`` (survives /new)
  3. ``HERMES_SWARM_ROOT`` -- one board for a whole profile
  4. a board derived from the session's own identity: ``~/.hermes/swarm/boards/<key>``
  5. ``~/.hermes/swarm/board`` -- headless callers that have no session at all

Only source 4 is auto-created on first write. A typo'd explicit path must fail
loudly instead of silently becoming a new board.

Session identity comes from the gateway's session contextvars (bound for both
the agent-turn path and plugin slash dispatch) with ``os.environ`` as the
fallback for shells and cron, which export the same names without contextvars.
"""
from __future__ import annotations

import json
import os
import re

SWARM_HOME = os.path.expanduser(os.environ.get("HERMES_SWARM_HOME") or "~/.hermes/swarm")
BOARDS_DIR = os.path.join(SWARM_HOME, "boards")
SESSIONS_DIR = os.path.join(SWARM_HOME, "sessions")
DEFAULT_ROOT = os.path.join(SWARM_HOME, "board")

_IDENT_VARS = (
    "HERMES_SESSION_PLATFORM",
    "HERMES_SESSION_THREAD_ID",
    "HERMES_SESSION_CHAT_ID",
    "HERMES_SESSION_CHAT_NAME",
    "HERMES_SESSION_ID",
)

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _env(name: str) -> str:
    """ContextVar first (the gateway binds these per turn), else os.environ.

    The env fallback exists for shells and cron, which export the same names
    without contextvars. It must NOT participate once a session context is
    bound: `clear_session_vars` sets the vars to "" rather than restoring them,
    so a per-variable `or os.environ.get(...)` would let a stale inherited
    thread id answer for the conversation actually running (Neon, 2026-11-24).
    """
    try:
        from gateway.session_context import get_session_env, session_context_engaged
    except Exception:
        return os.environ.get(name, "") or ""
    if session_context_engaged():
        try:
            return get_session_env(name) or ""
        except Exception:
            return ""
    return get_session_env(name) or os.environ.get(name, "") or ""


def identity(session_id: str = "") -> dict:
    ident = {name.replace("HERMES_SESSION_", "").lower(): _env(name) for name in _IDENT_VARS}
    if session_id and not ident.get("id"):
        ident["id"] = session_id
    return ident


def sanitize(text: str, limit: int = 80) -> str:
    out = _SAFE.sub("-", (text or "").strip()).strip("-.")
    return out[:limit] or "default"


def session_key(session_id: str = "") -> str:
    """A stable, human-readable board key for the current conversation.

    Threads win over sessions: a Discord thread keeps its board across ``/new``,
    while a bare CLI session (no thread) is keyed by its own id.
    """
    ident = identity(session_id)
    platform = sanitize(ident.get("platform") or "local", 24)
    if ident.get("thread_id"):
        return f"{platform}-thread-{sanitize(ident['thread_id'], 48)}"
    if ident.get("chat_id"):
        return f"{platform}-chat-{sanitize(ident['chat_id'], 48)}"
    if ident.get("id"):
        return f"{platform}-session-{sanitize(ident['id'], 48)}"
    return ""


def board_root_for(key: str) -> str:
    return os.path.join(BOARDS_DIR, sanitize(key))


def default_title(session_id: str = "") -> str:
    ident = identity(session_id)
    name = (ident.get("chat_name") or "").strip()
    if name:
        return name
    key = session_key(session_id)
    return f"swarm {key}" if key else "swarm"


def _sticky_path(key: str) -> str:
    return os.path.join(SESSIONS_DIR, sanitize(key) + ".json")


def sticky_root(key: str) -> str:
    if not key:
        return ""
    path = _sticky_path(key)
    if not os.path.exists(path):
        return ""
    try:
        with open(path) as f:
            return (json.load(f) or {}).get("root", "") or ""
    except (OSError, ValueError):
        return ""


def set_sticky(key: str, root: str) -> None:
    if not key:
        raise ValueError("no session identity: cannot bind a board to this conversation")
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    tmp = _sticky_path(key) + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"root": os.path.abspath(os.path.expanduser(root))}, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, _sticky_path(key))


def clear_sticky(key: str) -> bool:
    path = _sticky_path(key)
    if os.path.exists(path):
        os.remove(path)
        return True
    return False


def resolve_root(arg: str = "", session_id: str = "") -> tuple[str, str]:
    """(root, source). Source is one of arg|sticky|env|session|default."""
    if arg:
        return os.path.abspath(os.path.expanduser(arg)), "arg"
    key = session_key(session_id)
    sticky = sticky_root(key)
    if sticky:
        return sticky, "sticky"
    env = os.environ.get("HERMES_SWARM_ROOT", "")
    if env:
        return os.path.abspath(os.path.expanduser(env)), "env"
    if key:
        return board_root_for(key), "session"
    return DEFAULT_ROOT, "default"


def has_board(root: str) -> bool:
    return os.path.exists(os.path.join(root, "board.jsonl"))


def list_boards(board_cls) -> list[dict]:
    """Every board on disk, newest activity first. ``board_cls`` is engine.Board."""
    out: list[dict] = []
    if not os.path.isdir(BOARDS_DIR):
        return out
    for name in sorted(os.listdir(BOARDS_DIR)):
        root = os.path.join(BOARDS_DIR, name)
        if not has_board(root):
            continue
        try:
            b = board_cls(root)
            roster = b.load()
            out.append({
                "key": name,
                "root": b.root,
                "title": roster.get("title", ""),
                "head": b.head(),
                "members": sorted(roster["members"]),
                "channels": sorted(b.channels()),
                "mtime": os.path.getmtime(os.path.join(root, "board.jsonl")),
            })
        except (OSError, ValueError):
            continue
    out.sort(key=lambda x: x["mtime"], reverse=True)
    for entry in out:
        entry["mtime"] = int(entry["mtime"])
    return out
