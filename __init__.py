"""hermes-swarm — the Antigravity /swarm coordination protocol as a Hermes plugin.

What it adds:

  tools      swarm_status, swarm_read, swarm_post, swarm_tick, swarm_capture,
             swarm_board_pane, swarm_boards, swarm_init, swarm_use
  slash      /swarm <status|read|post|tick|attach|capture|boards|use|init|add|watch>
  cli        hermes swarm ...            (same subcommands, argparse)

The protocol is unchanged from the reverse-engineered clone: an append-only
board, per-member cursors, and "a worker is started only when a post addresses
it". The plugin adds:

  * a tmux backend (`--backend tmux`) where each member has a persistent pane a
    human can attach to, and a turn ends by writing `turn.exit` instead of by a
    process exiting;
  * a single place for a human to look: `swarm_status` reports every member's
    cursor, pending count, channels and attachable session;
  * one board per conversation (`boards.py`): a Discord thread, a CLI session
    and a cron job each get their own board, so several swarms can run at once.
"""
from __future__ import annotations

import json
import logging

from . import boards, engine, tools

logger = logging.getLogger(__name__)

PLUGIN_NAME = "hermes-swarm"


def _compact_status(root: str, session_id: str = "") -> str:
    """Chat-sized board view. JSON is for tools; a human in Discord wants lines."""
    try:
        st = json.loads(tools.handle_status({"root": root}, session_id=session_id))
    except (ValueError, json.JSONDecodeError) as exc:
        return f"swarm status failed: {exc}"
    if "error" in st:
        return f"swarm: {st['error']}"
    where = st["key"]
    if st.get("source") not in ("session", "sticky"):
        where += f" ({st['source']})"
    lines = [f"{st['title'] or where} — {where} · head #{st['head']}"
             + (f" · channels {', '.join('#' + c for c in st['channels'])}" if st["channels"] else "")]
    if not st["members"]:
        lines.append("no members")
    for m in st["members"]:
        flags = []
        if m["killed"]:
            flags.append("KILLED")
        if not m["brief_delivered"]:
            flags.append("brief pending")
        if m["session"]:
            flags.append(f"tmux {m['session']}")
        lines.append(f"{m['name']} · {m['role']} · {m['state']} · cursor {m['cursor']} "
                     f"· {m['wake_pending']} pending · "
                     f"{','.join(m['channels']) or 'main'}"
                     + (f" · {' , '.join(flags)}" if flags else ""))
    return "\n".join(lines)


def _compact_boards(session_id: str = "") -> str:
    try:
        payload = json.loads(tools.handle_boards({}, session_id=session_id))
    except (ValueError, json.JSONDecodeError) as exc:
        return f"swarm boards failed: {exc}"
    if "error" in payload:
        return f"swarm: {payload['error']}"
    if not payload["boards"]:
        return f"no boards yet — this conversation would get {payload['key'] or '(no session identity)'}"
    lines = [f"this conversation: {payload['key'] or '(no session identity)'}"
             f" → {payload['current_root']} ({payload['source']})"]
    for row in payload["boards"]:
        mark = "*" if row["current"] else " "
        lines.append(f"{mark} {row['key']} · head #{row['head']} · "
                     f"{len(row['members'])} members · {row['title'] or '(untitled)'}")
    return "\n".join(lines)


def _arg(rest: list[str], flag: str, default: str = "") -> str:
    if flag in rest:
        i = rest.index(flag) + 1
        if i < len(rest):
            return rest[i]
    return default


def _has(rest: list[str], flag: str) -> bool:
    return flag in rest


def _slash(raw_args: str) -> str:
    """`/swarm ...` — one line of text back to the chat."""
    try:
        from gateway.session_context import get_session_env
        sid = get_session_env("HERMES_SESSION_ID") or ""
    except Exception:
        sid = ""
    argv = (raw_args or "").split()
    if not argv or argv[0] in ("help", "-h", "--help"):
        return ("/swarm <command>\n"
                "  status                  this conversation's board\n"
                "  boards                  every board, and which one we're on\n"
                "  use KEY|PATH            bind this conversation to another board\n"
                "  init [--title T]        create this conversation's board\n"
                "  add --name N --brief TEXT [--channels a,b]\n"
                "  post --text TEXT [--channel CH] [--as NAME]\n"
                "  read [--as NAME] [--limit N]\n"
                "  tick [--max N] [--backend tmux|process] --cmd TEMPLATE\n"
                "  capture NAME            tail of a member's last turn\n"
                "  attach NAME             tmux command to watch a member\n"
                "  watch                   render the board once")
    cmd, rest = argv[0], argv[1:]
    root = "" if (rest and rest[0].startswith("--")) else (rest[0] if rest else "")
    try:
        if cmd == "status":
            return _compact_status(root, sid)
        if cmd == "boards":
            return _compact_boards(sid)
        if cmd == "use":
            return (json.dumps(json.loads(tools.handle_use({"key": rest[0]}, session_id=sid)))
                    if rest else "usage: /swarm use KEY|PATH")
        if cmd == "init":
            title = _arg(rest, "--title", "")
            payload = json.loads(tools.handle_init({"title": title} if title else {}, session_id=sid))
            if "error" in payload:
                return f"swarm init failed: {payload['error']}"
            return (f"board {'ready' if payload['created'] else 'already existed'}: "
                    f"{payload['key']} → {payload['root']}")
        if cmd == "read":
            args = {"root": root}
            if _has(rest, "--as"):
                args["as_agent"] = _arg(rest, "--as")
            if _has(rest, "--limit"):
                args["limit"] = int(_arg(rest, "--limit", "0"))
            return tools.handle_read(args, session_id=sid)
        if cmd == "post":
            args = {"root": root}
            if _has(rest, "--text"):
                args["text"] = " ".join(rest[rest.index("--text") + 1:]).split(" --")[0].strip()
            if _has(rest, "--channel"):
                args["channel"] = _arg(rest, "--channel")
            if _has(rest, "--as"):
                args["as_agent"] = _arg(rest, "--as")
            return tools.handle_post(args, session_id=sid)
        if cmd == "tick":
            args = {"root": root}
            if _has(rest, "--max"):
                args["max"] = int(_arg(rest, "--max", "1"))
            if _has(rest, "--backend"):
                args["backend"] = _arg(rest, "--backend")
            if _has(rest, "--cmd"):
                args["cmd"] = _arg(rest, "--cmd")
            if _has(rest, "--dry-run"):
                args["dry_run"] = True
            return tools.handle_tick(args, session_id=sid)
        if cmd == "capture":
            return tools.handle_capture({"root": root, "name": rest[0] if rest else ""},
                                        session_id=sid)
        if cmd == "attach":
            if not rest:
                return "usage: /swarm attach NAME"
            from . import tmuxrun
            session = tmuxrun.session_name(tools._root(root, sid), rest[0])
            if not tmuxrun.session_exists(session):
                return f"{rest[0]} has no pane yet (it starts on its first turn)"
            return f"tmux attach -t {session}   (read-only: add -r)"
        if cmd == "watch":
            import argparse as _ap
            engine.cmd_watch(_ap.Namespace(root=tools._root(root, sid), interval=3.0,
                                           tail=3, once=True, session_name_hint=""))
            return ""
        if cmd == "add":
            target = tools._root(root, sid)
            b = engine.Board(target)
            b.init(boards.default_title(sid))
            channels = _arg(rest, "--channels", "")
            b.add(_arg(rest, "--name"), _arg(rest, "--brief"),
                  channels=[c.strip() for c in channels.split(",") if c.strip()] or None)
            return f"added {_arg(rest, '--name')} to {target}"
        return f"unknown /swarm command {cmd!r}; try /swarm help"
    except (IndexError, ValueError, SystemExit) as exc:
        return f"/swarm {cmd} failed: {exc}"


def _cli_setup(p) -> None:
    p.add_argument("--root", default="",
                   help="board path (default: this session's board, see `hermes swarm boards`)")
    p.add_argument("sub", nargs="?", default="status",
                   choices=["status", "read", "post", "tick", "capture", "attach",
                            "init", "add", "watch", "reconcile", "boards", "use"])
    p.add_argument("--name")
    p.add_argument("--text")
    p.add_argument("--as", dest="as_agent", default="coordinator")
    p.add_argument("--channel", default="")
    p.add_argument("--brief")
    p.add_argument("--channels")
    p.add_argument("--title", default="")
    p.add_argument("--cmd", default="")
    p.add_argument("--max", type=int, default=1)
    p.add_argument("--backend", default="tmux", choices=["tmux", "process"])
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--lines", type=int, default=60)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--advance", action="store_true")
    p.add_argument("--once", action="store_true")
    p.add_argument("--interval", type=float, default=3.0)
    p.add_argument("--key", default="", help="board key or path for `use`")


def _cli(args) -> int:
    root, sub = args.root, args.sub
    if sub == "status":
        print(tools.handle_status({"root": root})); return 0
    if sub == "boards":
        print(tools.handle_boards({})); return 0
    if sub == "use":
        print(tools.handle_use({"key": args.key or args.name or ""})); return 0
    if sub == "read":
        print(tools.handle_read({"root": root, "as_agent": args.as_agent,
                                "limit": args.limit})); return 0
    if sub == "post":
        print(tools.handle_post({"root": root, "text": args.text or "",
                                 "as_agent": args.as_agent, "channel": args.channel}))
        return 0
    if sub == "tick":
        print(tools.handle_tick({"root": root, "max": args.max, "backend": args.backend,
                                 "cmd": args.cmd, "dry_run": args.dry_run}))
        return 0
    if sub == "capture":
        print(tools.handle_capture({"root": root, "name": args.name or "",
                                    "lines": args.lines})); return 0
    if sub == "watch":
        import argparse as _ap
        engine.cmd_watch(_ap.Namespace(root=tools._root(root), interval=args.interval, tail=3,
                                       once=args.once, session_name_hint="")); return 0
    if sub == "reconcile":
        import argparse as _ap
        engine.cmd_reconcile(_ap.Namespace(root=tools._root(root), name=args.name or "",
                                           advance=args.advance)); return 0
    if sub == "attach":
        from . import tmuxrun
        print(tmuxrun.attach_command(tmuxrun.session_name(tools._root(root), args.name or "")))
        return 0
    if sub == "init":
        print(tools.handle_init({"root": root, "title": args.title})); return 0
    if sub == "add":
        target = tools._root(root)
        b = engine.Board(target); b.init(args.title or "")
        b.add(args.name, args.brief or "",
              channels=(args.channels or "").split(",") if args.channels else None)
        print(json.dumps({"added": args.name, "root": b.root})); return 0
    print(f"unknown subcommand {sub!r}", flush=True)
    return 2


def register(ctx) -> None:
    tools.register_tools(ctx)
    ctx.register_command("swarm", _slash,
                         description="Swarm board: status, boards, post, tick, attach",
                         args_hint="status|boards|use|init|post|tick|capture|attach")
    ctx.register_cli_command(name="swarm", help="Hermes swarm board control",
                             setup_fn=_cli_setup, handler_fn=_cli)
    logger.info("%s: registered %d tools, /swarm, hermes swarm",
                PLUGIN_NAME, len(tools.TOOLS))
