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
  - POST /api/reset-session  clear a member's warm session without reconciling (localhost-only)
  - POST /api/model          switch model/runner on a parked member (localhost-only)

Also provides background lifecycle helpers (`start_server`, `stop_server`,
`server_status`, `serve_forever`) for `swarm_ui`, `/swarm ui`, and
`hermes swarm ui`.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import os
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.cookies import SimpleCookie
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
SSE_MAX_CLIENTS = 16
SSE_MAX_LIFETIME_SECONDS = 3600.0
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
AUTH_TOKEN_ENV = "SHOAL_DASHBOARD_TOKEN"
HERMES_PROFILE_ENV = "HERMES_PROFILE"


def _is_loopback_host(host: str) -> bool:
    """Return True only when *host* resolves to a loopback interface."""
    raw = (host or "").strip()
    if not raw:
        return False
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1].strip()
    low = raw.lower()
    if low in LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(raw).is_loopback
    except ValueError:
        return False


def _resolve_auth_token(auth_token: str | None = None) -> str:
    if auth_token is not None:
        return str(auth_token).strip()
    return (os.environ.get(AUTH_TOKEN_ENV) or "").strip()


def _validate_profile_name(profile: str) -> str:
    clean = (profile or "").strip()
    if not clean:
        return ""
    if "/" in clean or "\\" in clean or ".." in clean or "\x00" in clean:
        raise ValueError(f"invalid Hermes profile name: {clean!r}")
    return clean


def _resolve_hermes_profile(profile: str | None = None) -> str:
    if profile is not None:
        return _validate_profile_name(str(profile))
    return _validate_profile_name(os.environ.get(HERMES_PROFILE_ENV) or "")


def validate_bind_security(
    host: str,
    *,
    readonly: bool = False,
    auth_token: str = "",
) -> None:
    """Refuse non-loopback binds unless --auth-token (or SHOAL_DASHBOARD_TOKEN) is set."""
    if _is_loopback_host(host):
        return
    if (auth_token or "").strip():
        return
    raise ValueError(
        f"refusing to bind non-loopback host {host!r} without --auth-token "
        f"(or {AUTH_TOKEN_ENV} env var); an auth token is required even with --readonly"
    )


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


def _parse_hermes_config_yaml(cfg_path: str) -> tuple[str, str]:
    """Parse default (model, provider) from a Hermes config.yaml (stdlib only)."""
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


def _read_hermes_default_model(profile: str | None = None) -> tuple[str, str]:
    """Read default (model, provider) from a named Hermes profile or default config.yaml.

    Lookup order:
      1. If *profile* (or ``HERMES_PROFILE``) is set:
         ``${HERMES_HOME:-~/.hermes}/profiles/<profile>/config.yaml``
         (and sibling profile dir if ``HERMES_HOME`` already points into ``.../profiles/<other>``)
      2. Fallback: ``${HERMES_HOME:-~/.hermes}/config.yaml``
    """
    hermes_home = os.path.abspath(
        os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes")
    )
    try:
        active_profile = _resolve_hermes_profile(profile)
    except ValueError:
        active_profile = ""

    candidates: list[str] = []
    if active_profile:
        candidates.append(os.path.join(hermes_home, "profiles", active_profile, "config.yaml"))
        if os.path.basename(os.path.dirname(hermes_home)) == "profiles":
            candidates.append(os.path.join(os.path.dirname(hermes_home), active_profile, "config.yaml"))
    candidates.append(os.path.join(hermes_home, "config.yaml"))

    for cfg_path in candidates:
        if os.path.isfile(cfg_path):
            model, provider = _parse_hermes_config_yaml(cfg_path)
            if model or provider:
                return model, provider
    return "", ""


def _parse_hermes_catalog_file(cfg_path: str) -> tuple[str, str, list[dict[str, str]], list[str]]:
    """Extract (default_model, default_provider, models, runners) from a Hermes config.yaml.

    Uses PyYAML when installed, falling back to the stdlib parser so
    dashboard.py remains zero-dependency.
    """
    default_model, default_provider = _parse_hermes_config_yaml(cfg_path)
    models: list[dict[str, str]] = []
    runners: list[str] = []
    seen_models: set[tuple[str, str]] = set()
    seen_runners: set[str] = set()

    def _add_runner(r: str) -> None:
        r = str(r or "").strip()
        if r and r not in seen_runners:
            seen_runners.add(r)
            runners.append(r)

    def _add_model(m: str, r: str, source: str) -> None:
        m = str(m or "").strip()
        r = str(r or "").strip()
        if r:
            _add_runner(r)
        if not m:
            return
        key = (m, r)
        if key not in seen_models:
            seen_models.add(key)
            models.append({"model": m, "runner": r, "source": source})

    if default_model or default_provider:
        _add_model(default_model, default_provider, "default")

    parsed: dict[str, Any] | None = None
    try:
        import yaml  # type: ignore

        with open(cfg_path, "r", encoding="utf-8", errors="replace") as f:
            raw = yaml.safe_load(f)
        if isinstance(raw, dict):
            parsed = raw
    except Exception:
        parsed = None

    if parsed is not None:
        m_sec = parsed.get("model")
        if isinstance(m_sec, dict):
            dm = str(m_sec.get("default") or m_sec.get("model") or "").strip()
            dp = str(m_sec.get("provider") or "").strip()
            if dm or dp:
                default_model = default_model or dm
                default_provider = default_provider or dp
                _add_model(dm, dp, "default")

        cps = parsed.get("custom_providers")
        if isinstance(cps, list):
            for cp in cps:
                if not isinstance(cp, dict):
                    continue
                pname = str(cp.get("name") or "").strip()
                if pname:
                    _add_runner(pname)
                cp_models = cp.get("models")
                if isinstance(cp_models, dict):
                    for mid in cp_models.keys():
                        _add_model(str(mid), pname, pname or "custom_provider")
                elif isinstance(cp_models, list):
                    for item in cp_models:
                        if isinstance(item, str):
                            _add_model(item, pname, pname or "custom_provider")
                        elif isinstance(item, dict):
                            mid = str(item.get("id") or item.get("name") or item.get("model") or "").strip()
                            _add_model(mid, pname, pname or "custom_provider")

        fps = parsed.get("fallback_providers")
        if isinstance(fps, list):
            for fp in fps:
                if not isinstance(fp, dict):
                    continue
                _add_model(str(fp.get("model") or ""), str(fp.get("provider") or ""), "fallback")

        aux = parsed.get("auxiliary_models")
        if isinstance(aux, dict):
            for role_name, entry in aux.items():
                if isinstance(entry, dict):
                    _add_model(str(entry.get("model") or ""), str(entry.get("provider") or ""), f"aux:{role_name}")

        aliases = parsed.get("model_aliases")
        if isinstance(aliases, dict):
            for alias_name, entry in aliases.items():
                if isinstance(entry, dict):
                    _add_model(str(entry.get("model") or ""), str(entry.get("provider") or ""), f"alias:{alias_name}")

    return default_model, default_provider, models, runners


def read_hermes_model_catalog(profile: str | None = None) -> dict[str, Any]:
    """Build the available Hermes model & provider/runner catalog for dashboard dropdowns."""
    hermes_home = os.path.abspath(
        os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes")
    )
    try:
        active_profile = _resolve_hermes_profile(profile)
    except ValueError:
        active_profile = ""

    candidates: list[str] = []
    if active_profile:
        candidates.append(os.path.join(hermes_home, "profiles", active_profile, "config.yaml"))
        if os.path.basename(os.path.dirname(hermes_home)) == "profiles":
            candidates.append(os.path.join(os.path.dirname(hermes_home), active_profile, "config.yaml"))
    candidates.append(os.path.join(hermes_home, "config.yaml"))

    seen_paths: set[str] = set()
    default_model = ""
    default_runner = ""
    all_models: list[dict[str, str]] = []
    all_runners: list[str] = []
    seen_models: set[tuple[str, str]] = set()
    seen_runners: set[str] = set()

    for cfg_path in candidates:
        real = os.path.abspath(cfg_path)
        if real in seen_paths or not os.path.isfile(real):
            continue
        seen_paths.add(real)
        dm, dp, ms, rs = _parse_hermes_catalog_file(real)
        if not default_model and dm:
            default_model = dm
        if not default_runner and dp:
            default_runner = dp
        for r in rs:
            if r not in seen_runners:
                seen_runners.add(r)
                all_runners.append(r)
        for item in ms:
            key = (item["model"], item["runner"])
            if key not in seen_models:
                seen_models.add(key)
                all_models.append(item)

    return {
        "default_model": default_model,
        "default_runner": default_runner,
        "hermes_profile": active_profile,
        "models": all_models,
        "runners": all_runners,
    }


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


def build_board_snapshot(
    root: str,
    *,
    profile: str | None = None,
    readonly: bool = False,
    auth_required: bool = False,
) -> dict[str, Any]:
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
    try:
        active_profile = _resolve_hermes_profile(profile)
    except ValueError:
        active_profile = ""
    default_model, default_provider = _read_hermes_default_model(profile=active_profile)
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
        entry["resume"] = bool(entry.get("resume"))
        entry["last_session_id"] = str(entry.get("last_session_id") or "")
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
            "hermes_profile": active_profile,
            "readonly": bool(readonly),
            "auth_required": bool(auth_required),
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


def _check_auth_token(
    headers: Any,
    expected_token: str,
    *,
    allow_cookie: bool = False,
) -> tuple[bool, str]:
    """Validate Authorization: Bearer <token>, X-Shoal-Token: <token>, or (for reads/SSE) HttpOnly shoal_token cookie."""
    supplied = ""
    auth_hdr = (headers.get("Authorization") or "").strip()
    if auth_hdr:
        parts = auth_hdr.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            supplied = parts[1].strip()
    if not supplied:
        supplied = (headers.get("X-Shoal-Token") or "").strip()
    if not supplied and allow_cookie:
        cookie_hdr = (headers.get("Cookie") or "").strip()
        if cookie_hdr:
            try:
                jar = SimpleCookie()
                jar.load(cookie_hdr)
                if "shoal_token" in jar:
                    supplied = (jar["shoal_token"].value or "").strip()
            except Exception:
                supplied = ""
    if not supplied:
        return (
            False,
            "authentication required: provide Authorization: Bearer <token> or X-Shoal-Token header",
        )
    if not hmac.compare_digest(supplied, expected_token):
        return False, "invalid authentication token"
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
    reset_session = bool(payload.get("reset_session"))

    b = engine.Board(norm)
    m = (b.load().get("members") or {}).get(name)
    if m is None:
        return HTTPStatus.NOT_FOUND, {"error": f"no member {name!r}"}

    state = m.get("state")
    if state not in ("working", "paused"):
        if reset_session:
            res = b.reset_session(name)
            return HTTPStatus.OK, {
                "ok": True,
                "name": name,
                "state": state,
                "reconciled": False,
                "session_reset": True,
                "previous_session_id": res.get("previous_session_id", ""),
            }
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
        out: dict[str, Any] = {
            "ok": True,
            "name": name,
            "reconciled": True,
            "was": "paused",
            "session_reset": False,
        }
        if reset_session:
            res = b.reset_session(name)
            out["session_reset"] = True
            out["previous_session_id"] = res.get("previous_session_id", "")
        return HTTPStatus.OK, out

    if tmuxrun is not None:
        try:
            if tmuxrun.member_busy(b.member_dir(name)) and not force:
                return HTTPStatus.OK, {
                    "ok": True,
                    "name": name,
                    "reconciled": False,
                    "busy": True,
                    "session_reset": False,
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
    out = {
        "ok": True,
        "name": name,
        "reconciled": True,
        "was": "working",
        "advanced_to": b.cursor(name) if advance else None,
        "session_reset": False,
    }
    if reset_session:
        res = b.reset_session(name)
        out["session_reset"] = True
        out["previous_session_id"] = res.get("previous_session_id", "")
    return HTTPStatus.OK, out


def _handle_reset_session(payload: dict[str, Any], default_root: str) -> tuple[int, dict[str, Any]]:
    raw_root = str(payload.get("root") or default_root or "").strip()
    if not raw_root:
        return HTTPStatus.BAD_REQUEST, {"error": "missing board root"}
    norm = _norm_root(raw_root)
    if not boards.has_board(norm):
        return HTTPStatus.NOT_FOUND, {"error": f"no swarm board at {norm}"}

    name = str(payload.get("name") or "").strip()
    if not name:
        return HTTPStatus.BAD_REQUEST, {"error": "missing member name"}
    force = bool(payload.get("force"))

    b = engine.Board(norm)
    m = (b.load().get("members") or {}).get(name)
    if m is None:
        return HTTPStatus.NOT_FOUND, {"error": f"no member {name!r}"}

    state = m.get("state")
    is_busy = False
    if tmuxrun is not None:
        try:
            is_busy = bool(tmuxrun.member_busy(b.member_dir(name)))
        except Exception:
            is_busy = False
    if (state == "working" or is_busy) and not force:
        return HTTPStatus.CONFLICT, {
            "error": (
                f"member {name!r} is currently working; wait for it to park, "
                "or pass force=true to reset its session anyway"
            )
        }

    res = b.reset_session(name)
    return HTTPStatus.OK, {
        "ok": True,
        "name": name,
        "state": state,
        "session_reset": True,
        "previous_session_id": res.get("previous_session_id", ""),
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
        *,
        readonly: bool = False,
        auth_token: str | None = None,
        profile: str | None = None,
    ):
        self.extra_roots: list[str] = list(extra_roots or [])
        self.readonly: bool = bool(readonly)
        self.auth_token: str = _resolve_auth_token(auth_token)
        self.profile: str = _resolve_hermes_profile(profile)
        self.bind_host: str = str(server_address[0])
        self.is_loopback: bool = _is_loopback_host(self.bind_host)
        validate_bind_security(
            self.bind_host,
            readonly=self.readonly,
            auth_token=self.auth_token,
        )
        self.stop_event = threading.Event()
        self._sse_lock = threading.Lock()
        self._sse_clients = 0
        super().__init__(server_address, DashboardHandler)

    def acquire_sse_slot(self) -> bool:
        with self._sse_lock:
            if self._sse_clients >= SSE_MAX_CLIENTS:
                return False
            self._sse_clients += 1
            return True

    def release_sse_slot(self) -> None:
        with self._sse_lock:
            if self._sse_clients > 0:
                self._sse_clients -= 1

    def shutdown(self) -> None:
        self.stop_event.set()
        super().shutdown()


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer

    def log_message(self, format: str, *args: Any) -> None:
        # Quiet by default unless explicitly debugging
        if os.environ.get("HERMES_SWARM_DASHBOARD_DEBUG"):
            super().log_message(format, *args)

    def _send_json(
        self,
        status: int,
        data: Any,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, content: bytes) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def _require_auth_if_needed(self, *, is_mutation: bool) -> bool:
        if not self.server.is_loopback:
            if not self.server.auth_token:
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"error": "authentication required on non-loopback server"},
                    extra_headers={"WWW-Authenticate": 'Bearer realm="shoal-dashboard"'},
                )
                return False
            ok, err_msg = _check_auth_token(
                self.headers, self.server.auth_token, allow_cookie=not is_mutation
            )
            if not ok:
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"error": err_msg},
                    extra_headers={"WWW-Authenticate": 'Bearer realm="shoal-dashboard"'},
                )
                return False
            return True
        if not self.server.auth_token:
            return True
        if is_mutation:
            ok, err_msg = _check_auth_token(
                self.headers, self.server.auth_token, allow_cookie=not is_mutation
            )
            if not ok:
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"error": err_msg},
                    extra_headers={"WWW-Authenticate": 'Bearer realm="shoal-dashboard"'},
                )
                return False
        return True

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

        if path.startswith("/api/"):
            if not self._require_auth_if_needed(is_mutation=False):
                return

        if path == "/api/boards":
            payload = list_all_boards(self.server.extra_roots)
            payload["readonly"] = self.server.readonly
            payload["hermes_profile"] = self.server.profile
            payload["auth_required"] = bool(self.server.auth_token)
            self._send_json(HTTPStatus.OK, payload)
            return

        if path == "/api/models":
            self._send_json(HTTPStatus.OK, read_hermes_model_catalog(profile=self.server.profile))
            return

        if path == "/api/board":
            root = self._resolve_query_root(query)
            if not root:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "no swarm boards found"})
                return
            try:
                snap = build_board_snapshot(
                    root,
                    profile=self.server.profile,
                    readonly=self.server.readonly,
                    auth_required=bool(self.server.auth_token),
                )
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

    def _peer_closed(self) -> bool:
        conn = getattr(self, "connection", None)
        if conn is None:
            return False
        try:
            readable, _, _ = select.select([conn], [], [], 0)
            if not readable:
                return False
            return conn.recv(1, socket.MSG_PEEK) == b""
        except BlockingIOError:
            return False
        except (OSError, ValueError):
            return True

    def _serve_sse(self, root: str) -> None:
        if not self.server.acquire_sse_slot():
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": f"too many concurrent SSE clients (max {SSE_MAX_CLIENTS})"},
                extra_headers={"Retry-After": "5"},
            )
            return

        try:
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

            started_at = time.monotonic()
            last_fp = compute_board_fingerprint(root)
            _emit_update(last_fp)
            last_send = time.monotonic()

            while True:
                remaining = SSE_MAX_LIFETIME_SECONDS - (time.monotonic() - started_at)
                if remaining <= 0:
                    break
                if self.server.stop_event.wait(min(SSE_POLL_SECONDS, remaining)):
                    break
                if time.monotonic() - started_at >= SSE_MAX_LIFETIME_SECONDS:
                    break
                if self._peer_closed():
                    break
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
        finally:
            self.close_connection = True
            self.server.release_sse_slot()

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/auth":
            if self.server.is_loopback:
                ok, err_msg = _check_local_origin(self.headers)
                if not ok:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": err_msg})
                    return
            if not self.server.auth_token:
                self._send_json(HTTPStatus.OK, {"ok": True, "auth_required": False})
                return
            ok, err_msg = _check_auth_token(self.headers, self.server.auth_token, allow_cookie=False)
            if not ok:
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"error": err_msg},
                    extra_headers={
                        "WWW-Authenticate": 'Bearer realm="shoal-dashboard"',
                        "Set-Cookie": "shoal_token=; HttpOnly; SameSite=Strict; Path=/api; Max-Age=0",
                    },
                )
                return
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "auth_required": True},
                extra_headers={
                    "Set-Cookie": f"shoal_token={self.server.auth_token}; HttpOnly; SameSite=Strict; Path=/api",
                },
            )
            return

        if self.server.readonly:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "dashboard is running in read-only mode"},
            )
            return

        if self.server.is_loopback:
            ok, err_msg = _check_local_origin(self.headers)
            if not ok:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": err_msg})
                return

        if not self._require_auth_if_needed(is_mutation=True):
            return

        if path not in ("/api/post", "/api/reconcile", "/api/reset-session", "/api/model"):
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
        elif path == "/api/reset-session":
            code, res = _handle_reset_session(payload, default_root)
        else:
            code, res = _handle_model(payload, default_root)

        self._send_json(code, res)


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    extra_roots: list[str] | None = None,
    *,
    readonly: bool = False,
    auth_token: str | None = None,
    profile: str | None = None,
) -> DashboardServer:
    """Create a configured `DashboardServer` (handy for in-process tests on port 0)."""
    return DashboardServer(
        (host, int(port)),
        extra_roots=extra_roots,
        readonly=readonly,
        auth_token=auth_token,
        profile=profile,
    )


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


def _http_healthy(
    url: str,
    timeout: float = 1.5,
    *,
    auth_token: str = "",
    allow_auth_401: bool = False,
) -> bool:
    headers: dict[str, str] = {}
    if auth_token:
        headers["X-Shoal-Token"] = auth_token
    try:
        req = urllib.request.Request(
            f"{url.rstrip('/')}/api/boards",
            headers=headers,
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status) == 200
    except urllib.error.HTTPError as exc:
        return bool(allow_auth_401 and int(exc.code) == int(HTTPStatus.UNAUTHORIZED))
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
    auth_required = bool(st.get("auth_required"))
    if url and _http_healthy(
        url,
        auth_token=_resolve_auth_token(),
        allow_auth_401=auth_required,
    ):
        return {
            "running": True,
            "url": url,
            "pid": pid,
            "host": str(st.get("host") or DEFAULT_HOST),
            "port": int(st.get("port") or DEFAULT_PORT),
            "readonly": bool(st.get("readonly")),
            "auth_required": auth_required,
            "hermes_profile": str(st.get("hermes_profile") or ""),
        }
    return {"running": False, "url": url, "pid": pid}


def start_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    extra_roots: list[str] | None = None,
    *,
    readonly: bool = False,
    auth_token: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Start detached `dashboard.py --serve` or reuse an already-running instance."""
    resolved_token = _resolve_auth_token(auth_token)
    active_profile = _resolve_hermes_profile(profile)
    validate_bind_security(host, readonly=readonly, auth_token=resolved_token)

    norm_roots = [_norm_root(r) for r in (extra_roots or []) if r and str(r).strip()]
    existing = server_status()
    if existing.get("running"):
        st = _read_json(_state_file()) or {}
        same_bind = (
            existing.get("host") == host
            and (int(port) == 0 or existing.get("port") == int(port))
            and bool(st.get("readonly")) == bool(readonly)
            and bool(st.get("auth_required")) == bool(resolved_token)
            and str(st.get("hermes_profile") or "") == active_profile
        )
        if same_bind and not norm_roots:
            return {
                "running": True,
                "url": existing["url"],
                "pid": existing["pid"],
                "reused": True,
            }
        # Also reuse if same bind and all requested extra_roots are already pinned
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
    if readonly:
        cmd.append("--readonly")
    if active_profile:
        cmd.extend(["--profile", active_profile])
    for r in norm_roots:
        cmd.extend(["--root", r])

    env = os.environ.copy()
    if resolved_token:
        env[AUTH_TOKEN_ENV] = resolved_token
    elif auth_token is not None:
        env.pop(AUTH_TOKEN_ENV, None)

    os.makedirs(_swarm_home(), exist_ok=True)
    log_fh = open(_log_file(), "a", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            env=env,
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
            if _http_healthy(bound_url, timeout=0.8, auth_token=resolved_token):
                return {
                    "running": True,
                    "url": bound_url,
                    "pid": proc.pid,
                    "reused": False,
                }
        elif int(port) != 0:
            candidate = f"http://{host}:{int(port)}"
            if _http_healthy(candidate, timeout=0.5, auth_token=resolved_token):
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
    readonly: bool = False,
    auth_token: str | None = None,
    profile: str | None = None,
) -> None:
    """Run the HTTP + SSE server in the foreground until interrupted."""
    norm_roots = [_norm_root(r) for r in (extra_roots or []) if r and str(r).strip()]
    srv = create_server(
        host=host,
        port=port,
        extra_roots=norm_roots,
        readonly=readonly,
        auth_token=auth_token,
        profile=profile,
    )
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
                "readonly": srv.readonly,
                "auth_required": bool(srv.auth_token),
                "hermes_profile": srv.profile,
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
    parser.add_argument(
        "--profile",
        default=None,
        help=f"Named Hermes profile for default model lookup (or {HERMES_PROFILE_ENV} env var)",
    )
    parser.add_argument(
        "--readonly",
        action="store_true",
        help="Disable all POST /api/* mutations (returns HTTP 403)",
    )
    parser.add_argument(
        "--auth-token",
        default=None,
        help=f"Require Bearer / X-Shoal-Token auth (or {AUTH_TOKEN_ENV} env var; required for non-loopback binds)",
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

    try:
        serve_forever(
            host=args.host,
            port=args.port,
            extra_roots=args.root,
            readonly=args.readonly,
            auth_token=args.auth_token,
            profile=args.profile,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
