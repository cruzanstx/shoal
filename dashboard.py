#!/usr/bin/env python3
"""Zero-dependency live HTTP + SSE dashboard backend for hermes-swarm (shoal).

Visualizes all shoal boards (/swarm, /teamwork, /boost, /grill-me) using only
the Python standard library:
  - GET  /                   serves dashboard_ui.html
  - GET  /api/boards         lists known boards + Teamwork/Boost/working stats
  - GET  /api/board?root=... full board snapshot (meta, members, messages,
                             teamwork, boost)
  - GET  /api/member-log     strictly validated member turn.log tail
  - GET  /api/events         Server-Sent Events watching board file fingerprints
  - POST /api/post           post a message to the board (localhost-only)
  - POST /api/reconcile      reconcile a working/paused member (localhost-only)
  - POST /api/model          switch model/runner on a parked member (localhost-only)

Also provides background lifecycle helpers (`start_server`, `stop_server`,
`server_status`, `serve_forever`) for `swarm_ui`, `/swarm ui`, and
`hermes swarm ui`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_HERE = os.path.dirname(os.path.abspath(__file__))

try:
    from . import boards, boost, engine, scoping, security_routing, teamwork
except ImportError:
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    import boards  # type: ignore[no-redef]
    import boost  # type: ignore[no-redef]
    import engine  # type: ignore[no-redef]
    import scoping  # type: ignore[no-redef]
    import security_routing  # type: ignore[no-redef]
    import teamwork  # type: ignore[no-redef]

try:
    from . import tmuxrun  # type: ignore[no-redef]
except ImportError:
    try:
        import tmuxrun  # type: ignore[no-redef]
    except ImportError:
        tmuxrun = None  # type: ignore[assignment]

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_MESSAGES = 500
MAX_LOG_LINES = 5000
DEFAULT_LOG_LINES = 200
MAX_POST_BYTES = 1024 * 1024
MAX_BRIEF_BYTES = 128 * 1024
SSE_POLL_SECONDS = 0.5
SSE_KEEPALIVE_SECONDS = 15.0
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


# ------------------------------------------------------------------ path helpers

def _swarm_home() -> str:
    env = os.environ.get("HERMES_SWARM_HOME")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.abspath(boards.SWARM_HOME)


def _boards_dir() -> str:
    return os.path.join(_swarm_home(), "boards")


def _default_board_root() -> str:
    return os.path.join(_swarm_home(), "board")


def _state_file() -> str:
    return os.path.join(_swarm_home(), "dashboard.json")


def _log_file() -> str:
    return os.path.join(_swarm_home(), "dashboard.log")


def _norm_root(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path.strip()))


def _read_text(path: str, limit: int = MAX_BRIEF_BYTES) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = f.read(limit + 1)
        if len(data) > limit:
            return data[:limit] + "\n... (truncated)"
        return data
    except OSError:
        return ""


def _read_json(path: str, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json_atomic(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ------------------------------------------------------------------ data builders

def _list_boost_runs(board_root: str) -> list[dict[str, Any]]:
    boost_dir = os.path.join(board_root, boost.BOOST_DIR)
    if not os.path.isdir(boost_dir):
        return []
    runs: list[dict[str, Any]] = []
    try:
        names = sorted(os.listdir(boost_dir))
    except OSError:
        return []
    for fname in names:
        if not fname.endswith(".json"):
            continue
        parsed = _read_json(os.path.join(boost_dir, fname))
        if isinstance(parsed, dict):
            runs.append(parsed)
    runs.sort(
        key=lambda r: (str(r.get("updated_at") or ""), str(r.get("run_id") or "")),
        reverse=True,
    )
    return runs


def _board_list_entry(root: str, key: str = "") -> dict[str, Any] | None:
    if not boards.has_board(root):
        return None
    try:
        b = engine.Board(root)
        roster = b.load()
        members_dict = roster.get("members") or {}
        working_count = sum(
            1
            for m in members_dict.values()
            if not m.get("killed") and m.get("state") == "working"
        )
        tw_state = _read_json(
            os.path.join(b.root, teamwork.TEAMWORK_DIR, teamwork.MILESTONES_FILE)
        )
        tw_status = (
            str(tw_state.get("status") or "")
            if isinstance(tw_state, dict)
            else ""
        )
        boost_runs = _list_boost_runs(b.root)
        mtime = int(os.path.getmtime(os.path.join(b.root, "board.jsonl")))
        return {
            "key": key or os.path.basename(b.root),
            "root": b.root,
            "title": roster.get("title", ""),
            "head": b.head(),
            "members": sorted(members_dict),
            "channels": sorted(b.channels()),
            "mtime": mtime,
            "teamwork_status": tw_status,
            "boost_count": len(boost_runs),
            "working_count": working_count,
        }
    except (OSError, ValueError):
        return None


def list_all_boards(extra_roots: list[str] | None = None) -> dict[str, Any]:
    """Combine discovered boards + extra pinned roots with Teamwork/Boost/working counts."""
    entries_by_root: dict[str, dict[str, Any]] = {}
    pinned_valid: list[str] = []

    bdir = _boards_dir()
    if os.path.abspath(bdir) == os.path.abspath(boards.BOARDS_DIR):
        base_entries = boards.list_boards(engine.Board)
        for item in base_entries:
            enriched = _board_list_entry(item["root"], key=item.get("key", ""))
            if enriched:
                entries_by_root[enriched["root"]] = enriched
    elif os.path.isdir(bdir):
        for name in sorted(os.listdir(bdir)):
            root = os.path.join(bdir, name)
            enriched = _board_list_entry(root, key=name)
            if enriched:
                entries_by_root[enriched["root"]] = enriched

    # Also include default board root and HERMES_SWARM_ROOT if they exist on disk.
    for candidate in (_default_board_root(), os.environ.get("HERMES_SWARM_ROOT", "")):
        if not candidate:
            continue
        norm = _norm_root(candidate)
        if norm not in entries_by_root:
            enriched = _board_list_entry(norm)
            if enriched:
                entries_by_root[enriched["root"]] = enriched

    for raw in extra_roots or []:
        if not raw or not str(raw).strip():
            continue
        norm = _norm_root(str(raw))
        enriched = _board_list_entry(norm)
        if enriched:
            entries_by_root[enriched["root"]] = enriched
            pinned_valid.append(enriched["root"])

    result = sorted(
        entries_by_root.values(),
        key=lambda x: (x["mtime"], x["root"]),
        reverse=True,
    )
    if pinned_valid:
        default_root = pinned_valid[0]
    elif result:
        default_root = result[0]["root"]
    else:
        default_root = ""
    return {"boards": result, "default_root": default_root}


def _read_hermes_default_model() -> tuple[str, str]:
    """Read default (model, provider) from ${HERMES_HOME:-~/.hermes}/config.yaml (stdlib only)."""
    hermes_home = os.path.abspath(
        os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes")
    )
    cfg_path = os.path.join(hermes_home, "config.yaml")
    if not os.path.isfile(cfg_path):
        return "", ""
    default_model = ""
    default_provider = ""
    in_model = False
    try:
        with open(cfg_path, encoding="utf-8", errors="replace") as f:
            for raw in f:
                stripped = raw.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if not raw[0].isspace():
                    in_model = stripped.startswith("model:")
                    continue
                if not in_model:
                    continue
                # Strip inline comment outside quotes
                line = stripped
                if ":" not in line:
                    continue
                key, val = line.split(":", 1)
                key = key.strip()
                val = val.strip()
                if val.startswith(('"', "'")):
                    q = val[0]
                    end = val.find(q, 1)
                    val = val[1:end] if end > 0 else val.strip(q)
                else:
                    val = val.split("#", 1)[0].strip()
                if key in ("default", "model") and val and not default_model:
                    default_model = val
                elif key == "provider" and val and not default_provider:
                    default_provider = val
    except OSError:
        return "", ""
    return default_model, default_provider


def _tmux_hints(root: str, name: str, role: str, has_tmux_bin: bool) -> tuple[str, str]:
    if not has_tmux_bin or tmuxrun is None:
        return "", ""
    try:
        session = tmuxrun.session_name(root, name)
        if not tmuxrun.session_exists(session):
            return "", ""
        target = f"={session}:{tmuxrun.window_name(role)}" if role else f"={session}:"
        return session, f"tmux attach -t '{target}' -r"
    except Exception:
        return "", ""


def _build_teamwork_snapshot(b: engine.Board) -> dict[str, Any]:
    tw = teamwork.TeamworkBoard(b)
    scoping_data = _read_json(os.path.join(b.root, scoping.SCOPING_FILE))
    if not isinstance(scoping_data, dict):
        scoping_data = None

    if not tw.is_initialized():
        return {
            "initialized": False,
            "goal": "",
            "status": "",
            "spec": "",
            "integrity": {},
            "milestones": [],
            "final_audit": {},
            "scoping": scoping_data,
        }

    state = _read_json(tw.milestones_path) or {}
    spec = _read_text(tw.spec_path)
    integrity = _read_json(tw.integrity_path, dict(teamwork.DEFAULT_INTEGRITY)) or {}

    milestones_out: list[dict[str, Any]] = []
    for raw_m in state.get("milestones") or []:
        m = dict(raw_m)
        summary_path = str(m.get("summary_path") or "")
        summary_md = ""
        if summary_path and os.path.isfile(summary_path):
            summary_md = _read_text(summary_path)
        m["summary_md"] = summary_md
        try:
            m["gate_eval"] = tw.evaluate_gates(m["id"])
        except Exception:
            m["gate_eval"] = {
                "milestone": m.get("id", ""),
                "passed": False,
                "reasons": [],
                "shas": [],
                "verdicts": {
                    g: (m.get("gate_verdicts") or {}).get(g, {}).get("verdict", "missing")
                    for g in teamwork.REQUIRED_GATES
                },
            }
        milestones_out.append(m)

    return {
        "initialized": True,
        "goal": str(state.get("goal") or ""),
        "status": str(state.get("status") or ""),
        "spec": spec,
        "integrity": integrity,
        "milestones": milestones_out,
        "final_audit": state.get("final_audit") or {},
        "scoping": scoping_data,
    }


def build_board_snapshot(root: str) -> dict[str, Any]:
    """Build the full JSON snapshot for `GET /api/board`."""
    norm = _norm_root(root)
    if not boards.has_board(norm):
        raise FileNotFoundError(f"no swarm board at {norm}")

    b = engine.Board(norm)
    status = b.member_status()
    raw_channels = b.channels()

    # Build channel metadata with subscribers
    all_live = [m["name"] for m in status["members"] if not m["killed"]]
    channels_out: list[dict[str, Any]] = []
    if "main" not in raw_channels:
        channels_out.append({
            "name": "main",
            "topic": "Default board channel",
            "archived": False,
            "subscribers": all_live,
        })
    for ch_name in sorted(raw_channels):
        meta = raw_channels.get(ch_name) or {}
        if ch_name == "main":
            subs = all_live
        else:
            subs = [
                m["name"]
                for m in status["members"]
                if not m["killed"] and ch_name in (m.get("channels") or [])
            ]
        channels_out.append({
            "name": ch_name,
            "topic": str(meta.get("topic") or ""),
            "archived": bool(meta.get("archived")),
            "subscribers": subs,
        })

    # Enrich members with brief, fork_context, turn log presence, tmux hints, effective model
    default_model, default_provider = _read_hermes_default_model()
    has_tmux_bin = bool(tmuxrun is not None and tmuxrun.has_tmux())
    members_out: list[dict[str, Any]] = []
    for m in status["members"]:
        entry = dict(m)
        md = b.member_dir(m["name"])
        brief_path = os.path.join(md, "brief.md")
        fork_path = os.path.join(md, "fork_context.md")
        log_path = os.path.join(md, "turn.log")
        session, attach = _tmux_hints(b.root, m["name"], m.get("role", ""), has_tmux_bin)
        explicit_model = str(entry.get("model") or "").strip()
        explicit_runner = str(entry.get("runner") or "").strip()
        entry["effective_model"] = explicit_model or default_model
        entry["effective_runner"] = explicit_runner or default_provider
        entry["model_source"] = "member" if explicit_model else ("default" if default_model else "unset")
        entry["brief"] = _read_text(brief_path) if os.path.isfile(brief_path) else ""
        entry["fork_context"] = _read_text(fork_path) if os.path.isfile(fork_path) else ""
        entry["has_turn_log"] = os.path.isfile(log_path)
        entry["session"] = session
        entry["attach"] = attach
        members_out.append(entry)

    # Last 500 user posts
    raw_msgs = b.messages()[-MAX_MESSAGES:]
    messages_out = [
        {
            "seq": int(r.get("seq") or 0),
            "agent": str(r.get("agent") or ""),
            "channel": str(r.get("channel") or "main"),
            "text": str(r.get("text") or ""),
            "ts": str(r.get("ts") or r.get("time") or ""),
        }
        for r in raw_msgs
    ]

    return {
        "meta": {
            "root": b.root,
            "key": os.path.basename(b.root),
            "title": status.get("title", ""),
            "head": int(status.get("head") or 0),
            "channels": channels_out,
            "idle": status.get("idle") or {},
            "default_model": default_model,
            "default_provider": default_provider,
        },
        "members": members_out,
        "messages": messages_out,
        "teamwork": _build_teamwork_snapshot(b),
        "boost": _list_boost_runs(b.root),
    }


def read_member_log(root: str, name: str, lines: int = DEFAULT_LOG_LINES) -> tuple[int, dict[str, Any]]:
    """Strictly validate member name & path containment and return turn.log tail."""
    norm = _norm_root(root)
    if not boards.has_board(norm):
        return HTTPStatus.NOT_FOUND, {"error": f"no swarm board at {norm}"}

    clean_name = (name or "").strip()
    if not clean_name:
        return HTTPStatus.BAD_REQUEST, {"error": "missing member name"}
    if "/" in clean_name or "\\" in clean_name or ".." in clean_name or "\x00" in clean_name:
        return HTTPStatus.FORBIDDEN, {"error": f"invalid member name: {clean_name!r}"}

    b = engine.Board(norm)
    roster = b.load().get("members") or {}
    if clean_name not in roster:
        return HTTPStatus.NOT_FOUND, {"error": f"no such member: {clean_name!r}"}

    members_root = os.path.realpath(os.path.join(b.root, "members"))
    md = b.member_dir(clean_name)
    md_real = os.path.realpath(md)
    if os.path.dirname(md_real) != members_root:
        return HTTPStatus.FORBIDDEN, {
            "error": f"refusing member directory outside board: {clean_name!r}"
        }

    clamped = max(1, min(int(lines), MAX_LOG_LINES))
    log_path = os.path.join(md_real, "turn.log")
    if not os.path.isfile(log_path):
        return HTTPStatus.OK, {
            "name": clean_name,
            "lines": clamped,
            "exists": False,
            "content": "",
        }
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            tail = "".join(f.readlines()[-clamped:])
    except OSError as exc:
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"could not read log: {exc}"}
    return HTTPStatus.OK, {
        "name": clean_name,
        "lines": clamped,
        "exists": True,
        "content": tail,
    }


def compute_board_fingerprint(root: str) -> str:
    """Compute a fast stat-based fingerprint of all live board files."""
    h = hashlib.sha256()
    if not root or not os.path.isdir(root):
        h.update(b"missing")
        return h.hexdigest()[:16]

    def _stat_file(path: str, label: str) -> None:
        try:
            st = os.stat(path)
            h.update(f"{label}:{st.st_mtime_ns}:{st.st_size}\n".encode("utf-8"))
        except OSError:
            pass

    _stat_file(os.path.join(root, "board.jsonl"), "board.jsonl")
    _stat_file(os.path.join(root, "members.json"), "members.json")
    _stat_file(os.path.join(root, "meta.json"), "meta.json")

    tw_dir = os.path.join(root, teamwork.TEAMWORK_DIR)
    if os.path.isdir(tw_dir):
        try:
            for fname in sorted(os.listdir(tw_dir)):
                if fname.endswith(".json") or fname == teamwork.SPEC_FILE:
                    _stat_file(os.path.join(tw_dir, fname), f"tw/{fname}")
        except OSError:
            pass
        art_dir = os.path.join(tw_dir, teamwork.ARTIFACTS_DIR)
        if os.path.isdir(art_dir):
            try:
                for sub in sorted(os.listdir(art_dir)):
                    _stat_file(os.path.join(art_dir, sub, "summary.md"), f"tw/art/{sub}")
            except OSError:
                pass

    boost_dir = os.path.join(root, boost.BOOST_DIR)
    if os.path.isdir(boost_dir):
        try:
            for fname in sorted(os.listdir(boost_dir)):
                if fname.endswith(".json"):
                    _stat_file(os.path.join(boost_dir, fname), f"boost/{fname}")
        except OSError:
            pass

    members_dir = os.path.join(root, "members")
    if os.path.isdir(members_dir):
        try:
            for mname in sorted(os.listdir(members_dir)):
                mdir = os.path.join(members_dir, mname)
                if not os.path.isdir(mdir):
                    continue
                _stat_file(os.path.join(mdir, "turn.log"), f"m/{mname}/turn.log")
                _stat_file(os.path.join(mdir, "cursor"), f"m/{mname}/cursor")
                _stat_file(os.path.join(mdir, "brief.md"), f"m/{mname}/brief.md")
        except OSError:
            pass

    return h.hexdigest()[:16]


# ------------------------------------------------------------------ mutations

def _check_local_origin(headers: Any) -> tuple[bool, str]:
    """Enforce localhost-only Host/Origin/Referer checks for state-mutating POSTs."""
    origin = (headers.get("Origin") or "").strip()
    if origin:
        parsed = urllib.parse.urlparse(origin)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or host not in LOOPBACK_HOSTS:
            return False, f"forbidden Origin header {origin!r}; localhost only"

    referer = (headers.get("Referer") or "").strip()
    if not origin and referer:
        parsed = urllib.parse.urlparse(referer)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or host not in LOOPBACK_HOSTS:
            return False, f"forbidden Referer header {referer!r}; localhost only"

    host_hdr = (headers.get("Host") or "").strip()
    if host_hdr:
        parsed_host = urllib.parse.urlparse(f"http://{host_hdr}")
        hostname = (parsed_host.hostname or "").lower()
        if hostname not in LOOPBACK_HOSTS:
            return False, f"forbidden Host header {host_hdr!r}; localhost only"

    return True, ""


def _handle_post_message(payload: dict[str, Any], default_root: str) -> tuple[int, dict[str, Any]]:
    raw_root = str(payload.get("root") or default_root or "").strip()
    if not raw_root:
        return HTTPStatus.BAD_REQUEST, {"error": "missing board root"}
    norm = _norm_root(raw_root)
    if not boards.has_board(norm):
        return HTTPStatus.NOT_FOUND, {"error": f"no swarm board at {norm}"}

    text = str(payload.get("text") or "")
    if not text.strip():
        return HTTPStatus.BAD_REQUEST, {"error": "empty post text"}
    channel = str(payload.get("channel") or "").strip()
    if channel == "main":
        channel = ""
    as_agent = str(payload.get("as_agent") or "coordinator").strip() or "coordinator"

    try:
        b = engine.Board(norm)
        rec = b.post(as_agent, text, channel=channel)
    except (ValueError, SystemExit) as exc:
        return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

    return HTTPStatus.OK, {
        "ok": True,
        "seq": int(rec["seq"]),
        "agent": str(rec.get("agent") or as_agent),
        "channel": str(rec.get("channel") or "main"),
        "text": str(rec.get("text") or text),
        "ts": str(rec.get("ts") or rec.get("time") or ""),
    }


def _handle_reconcile(payload: dict[str, Any], default_root: str) -> tuple[int, dict[str, Any]]:
    raw_root = str(payload.get("root") or default_root or "").strip()
    if not raw_root:
        return HTTPStatus.BAD_REQUEST, {"error": "missing board root"}
    norm = _norm_root(raw_root)
    if not boards.has_board(norm):
        return HTTPStatus.NOT_FOUND, {"error": f"no swarm board at {norm}"}

    name = str(payload.get("name") or "").strip()
    if not name:
        return HTTPStatus.BAD_REQUEST, {"error": "missing member name"}
    advance = bool(payload.get("advance"))
    force = bool(payload.get("force"))

    b = engine.Board(norm)
    m = (b.load().get("members") or {}).get(name)
    if m is None:
        return HTTPStatus.NOT_FOUND, {"error": f"no member {name!r}"}

    state = m.get("state")
    if state not in ("working", "paused"):
        return HTTPStatus.OK, {
            "ok": True,
            "name": name,
            "state": state,
            "reconciled": False,
            "reason": "not in a working or paused state",
        }

    if state == "paused":
        b.patch_member(
            name,
            state="waiting",
            fail_streak=0,
            fail_at=0,
            fail_seq=0,
            retry_after=0,
            last_fail_kind="",
        )
        return HTTPStatus.OK, {
            "ok": True,
            "name": name,
            "reconciled": True,
            "was": "paused",
        }

    if tmuxrun is not None:
        try:
            if tmuxrun.member_busy(b.member_dir(name)) and not force:
                return HTTPStatus.OK, {
                    "ok": True,
                    "name": name,
                    "reconciled": False,
                    "busy": True,
                    "reason": (
                        "the turn is still running; wait for it, or pass "
                        "force=true if you know it is wedged"
                    ),
                }
        except Exception:
            pass

    if advance:
        b.set_cursor(name, b.head())
    fields: dict[str, Any] = {"state": "waiting", "turn_nonce": "", "turn_last": None}
    if advance:
        fields["brief_delivered"] = True
    b.patch_member(name, **fields)
    return HTTPStatus.OK, {
        "ok": True,
        "name": name,
        "reconciled": True,
        "was": "working",
        "advanced_to": b.cursor(name) if advance else None,
    }


def _handle_model(payload: dict[str, Any], default_root: str) -> tuple[int, dict[str, Any]]:
    raw_root = str(payload.get("root") or default_root or "").strip()
    if not raw_root:
        return HTTPStatus.BAD_REQUEST, {"error": "missing board root"}
    norm = _norm_root(raw_root)
    if not boards.has_board(norm):
        return HTTPStatus.NOT_FOUND, {"error": f"no swarm board at {norm}"}

    name = str(payload.get("name") or "").strip()
    if not name:
        return HTTPStatus.BAD_REQUEST, {"error": "missing member name"}

    b = engine.Board(norm)
    if name not in (b.load().get("members") or {}):
        return HTTPStatus.NOT_FOUND, {"error": f"no member {name!r}"}

    model = payload["model"] if "model" in payload and payload["model"] is not None else None
    runner = payload["runner"] if "runner" in payload and payload["runner"] is not None else None
    if model is not None:
        model = str(model)
    if runner is not None:
        runner = str(runner)

    try:
        res = security_routing.set_member_model(b, name, model=model, runner=runner)
    except (ValueError, RuntimeError) as exc:
        return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

    return HTTPStatus.OK, {"ok": True, **res}


# ------------------------------------------------------------------ HTTP server

class DashboardServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        extra_roots: list[str] | None = None,
    ):
        self.extra_roots: list[str] = list(extra_roots or [])
        self.stop_event = threading.Event()
        super().__init__(server_address, DashboardHandler)

    def shutdown(self) -> None:
        self.stop_event.set()
        super().shutdown()


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer

    def log_message(self, format: str, *args: Any) -> None:
        # Quiet by default unless explicitly debugging
        if os.environ.get("HERMES_SWARM_DASHBOARD_DEBUG"):
            super().log_message(format, *args)

    def _send_json(self, status: int, data: Any) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, content: bytes) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def _resolve_query_root(self, query: dict[str, list[str]]) -> str:
        raw = (query.get("root") or [""])[0].strip()
        if raw:
            return _norm_root(raw)
        return list_all_boards(self.server.extra_roots).get("default_root", "")

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        if path in ("/", "/index.html"):
            ui_path = os.path.join(_HERE, "dashboard_ui.html")
            if os.path.isfile(ui_path):
                with open(ui_path, "rb") as f:
                    self._send_html(HTTPStatus.OK, f.read())
            else:
                fallback = (
                    "<!doctype html><html><head><meta charset='utf-8'>"
                    "<title>Shoal Dashboard</title></head><body>"
                    "<h1>Shoal Dashboard Backend Running</h1>"
                    "<p><code>dashboard_ui.html</code> is not installed yet. "
                    "Inspect JSON at <a href='/api/boards'>/api/boards</a>.</p>"
                    "</body></html>"
                ).encode("utf-8")
                self._send_html(HTTPStatus.OK, fallback)
            return

        if path == "/api/boards":
            self._send_json(HTTPStatus.OK, list_all_boards(self.server.extra_roots))
            return

        if path == "/api/board":
            root = self._resolve_query_root(query)
            if not root:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "no swarm boards found"})
                return
            try:
                snap = build_board_snapshot(root)
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return
            except (OSError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, snap)
            return

        if path == "/api/member-log":
            root = self._resolve_query_root(query)
            if not root:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "no swarm boards found"})
                return
            name = (query.get("name") or [""])[0]
            raw_lines = (query.get("lines") or [str(DEFAULT_LOG_LINES)])[0]
            try:
                lines = int(raw_lines)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid lines: {raw_lines!r}"})
                return
            code, payload = read_member_log(root, name, lines=lines)
            self._send_json(code, payload)
            return

        if path == "/api/events":
            explicit_root = (query.get("root") or [""])[0].strip()
            if explicit_root:
                root = _norm_root(explicit_root)
                if not boards.has_board(root):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"no swarm board at {root}"})
                    return
            else:
                root = self._resolve_query_root(query)
            self._serve_sse(root)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown route: {path}"})

    def _serve_sse(self, root: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def _emit_update(fp: str) -> None:
            data = json.dumps({"fingerprint": fp, "ts": int(time.time())})
            msg = f"event: update\ndata: {data}\n\n".encode("utf-8")
            self.wfile.write(msg)
            self.wfile.flush()

        try:
            last_fp = compute_board_fingerprint(root)
            _emit_update(last_fp)
            last_send = time.monotonic()

            while not self.server.stop_event.wait(SSE_POLL_SECONDS):
                cur_fp = compute_board_fingerprint(root)
                now = time.monotonic()
                if cur_fp != last_fp:
                    last_fp = cur_fp
                    _emit_update(cur_fp)
                    last_send = now
                elif now - last_send >= SSE_KEEPALIVE_SECONDS:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_send = now
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def do_POST(self) -> None:
        ok, err_msg = _check_local_origin(self.headers)
        if not ok:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": err_msg})
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path not in ("/api/post", "/api/reconcile", "/api/model"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown route: {path}"})
            return

        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
            return
        if length < 0 or length > MAX_POST_BYTES:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "request body too large"})
            return

        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid JSON body"})
            return
        if not isinstance(payload, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON body must be an object"})
            return

        default_root = list_all_boards(self.server.extra_roots).get("default_root", "")

        if path == "/api/post":
            code, res = _handle_post_message(payload, default_root)
        elif path == "/api/reconcile":
            code, res = _handle_reconcile(payload, default_root)
        else:
            code, res = _handle_model(payload, default_root)

        self._send_json(code, res)


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    extra_roots: list[str] | None = None,
) -> DashboardServer:
    """Create a configured `DashboardServer` (handy for in-process tests on port 0)."""
    return DashboardServer((host, int(port)), extra_roots=extra_roots)


# ------------------------------------------------------------------ lifecycle helpers

def _pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # Ignore zombie processes on Linux
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as f:
            stat = f.read()
        idx = stat.rfind(")")
        if idx != -1 and idx + 2 < len(stat) and stat[idx + 2] == "Z":
            return False
    except OSError:
        pass
    return True


def _http_healthy(url: str, timeout: float = 1.5) -> bool:
    try:
        req = urllib.request.Request(f"{url.rstrip('/')}/api/boards", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status) == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _remove_state_if_pid(expected_pid: int | None = None) -> None:
    sf = _state_file()
    if expected_pid is not None:
        st = _read_json(sf)
        if isinstance(st, dict) and st.get("pid") != expected_pid:
            return
    try:
        os.remove(sf)
    except FileNotFoundError:
        pass


def server_status() -> dict[str, Any]:
    """Check PID liveness + HTTP health from `<swarm_home>/dashboard.json`."""
    st = _read_json(_state_file())
    if not isinstance(st, dict):
        return {"running": False, "url": "", "pid": None}
    pid = st.get("pid")
    url = str(st.get("url") or "")
    if not isinstance(pid, int) or not _pid_alive(pid):
        _remove_state_if_pid(pid if isinstance(pid, int) else None)
        return {"running": False, "url": "", "pid": None}
    if url and _http_healthy(url):
        return {
            "running": True,
            "url": url,
            "pid": pid,
            "host": str(st.get("host") or DEFAULT_HOST),
            "port": int(st.get("port") or DEFAULT_PORT),
        }
    return {"running": False, "url": url, "pid": pid}


def start_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    extra_roots: list[str] | None = None,
) -> dict[str, Any]:
    """Start detached `dashboard.py --serve` or reuse an already-running instance."""
    norm_roots = [_norm_root(r) for r in (extra_roots or []) if r and str(r).strip()]
    existing = server_status()
    if existing.get("running"):
        same_bind = (
            existing.get("host") == host
            and (int(port) == 0 or existing.get("port") == int(port))
        )
        if same_bind and not norm_roots:
            return {
                "running": True,
                "url": existing["url"],
                "pid": existing["pid"],
                "reused": True,
            }
        # Also reuse if same bind and all requested extra_roots are already pinned
        st = _read_json(_state_file()) or {}
        cur_roots = set(st.get("extra_roots") or [])
        if same_bind and set(norm_roots).issubset(cur_roots):
            return {
                "running": True,
                "url": existing["url"],
                "pid": existing["pid"],
                "reused": True,
            }

    cmd = [
        sys.executable,
        os.path.abspath(__file__),
        "--serve",
        "--host",
        host,
        "--port",
        str(int(port)),
    ]
    for r in norm_roots:
        cmd.extend(["--root", r])

    os.makedirs(_swarm_home(), exist_ok=True)
    log_fh = open(_log_file(), "a", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            env=os.environ.copy(),
            start_new_session=True,
            close_fds=True,
        )
    finally:
        log_fh.close()

    deadline = time.monotonic() + 6.0
    bound_url = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"dashboard server exited early with code {proc.returncode} "
                f"(check {_log_file()})"
            )
        st = _read_json(_state_file())
        if isinstance(st, dict) and st.get("pid") == proc.pid and st.get("url"):
            bound_url = str(st["url"])
            if _http_healthy(bound_url, timeout=0.8):
                return {
                    "running": True,
                    "url": bound_url,
                    "pid": proc.pid,
                    "reused": False,
                }
        elif int(port) != 0:
            candidate = f"http://{host}:{int(port)}"
            if _http_healthy(candidate, timeout=0.5):
                return {
                    "running": True,
                    "url": candidate,
                    "pid": proc.pid,
                    "reused": False,
                }
        time.sleep(0.1)

    raise RuntimeError(
        f"dashboard server (pid {proc.pid}) did not become healthy within 6s"
    )


def stop_server() -> dict[str, Any]:
    """Terminate the dashboard server recorded in `<swarm_home>/dashboard.json`."""
    st = _read_json(_state_file())
    if not isinstance(st, dict):
        return {"stopped": False, "pid": None}
    pid = st.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        _remove_state_if_pid()
        return {"stopped": False, "pid": None}

    was_alive = _pid_alive(pid)
    if was_alive:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
            if not _pid_alive(pid):
                break
            time.sleep(0.05)
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            time.sleep(0.05)
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass

    _remove_state_if_pid(pid)
    return {"stopped": was_alive, "pid": pid}


def serve_forever(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    extra_roots: list[str] | None = None,
    *,
    write_state: bool = True,
) -> None:
    """Run the HTTP + SSE server in the foreground until interrupted."""
    norm_roots = [_norm_root(r) for r in (extra_roots or []) if r and str(r).strip()]
    srv = create_server(host=host, port=port, extra_roots=norm_roots)
    actual_host, actual_port = srv.server_address[0], srv.server_address[1]
    url = f"http://{actual_host}:{actual_port}"

    if write_state:
        _write_json_atomic(
            _state_file(),
            {
                "pid": os.getpid(),
                "host": actual_host,
                "port": actual_port,
                "url": url,
                "extra_roots": norm_roots,
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )

    def _handle_sig(_signum: int, _frame: Any) -> None:
        srv.stop_event.set()
        threading.Thread(target=srv.shutdown, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)

    try:
        srv.serve_forever(poll_interval=0.25)
    finally:
        srv.stop_event.set()
        srv.server_close()
        if write_state:
            _remove_state_if_pid(os.getpid())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dashboard.py",
        description="Live HTTP + SSE visualizer backend for hermes-swarm (shoal).",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Bind host (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Bind port (default: {DEFAULT_PORT})")
    parser.add_argument(
        "--root",
        action="append",
        default=[],
        help="Extra board root directory to pin in the dashboard (repeatable)",
    )
    parser.add_argument("--serve", action="store_true", help="Run HTTP server in the foreground")
    parser.add_argument("--stop", action="store_true", help="Stop background dashboard server")
    parser.add_argument("--status", action="store_true", help="Print background dashboard server status")
    args = parser.parse_args(argv)

    if args.stop:
        print(json.dumps(stop_server(), indent=2))
        return 0
    if args.status:
        print(json.dumps(server_status(), indent=2))
        return 0

    serve_forever(host=args.host, port=args.port, extra_roots=args.root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
