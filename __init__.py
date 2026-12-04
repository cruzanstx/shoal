"""hermes-swarm — the Antigravity /swarm coordination protocol as a Hermes plugin.

What it adds:

  tools      swarm_status, swarm_read, swarm_post, swarm_tick, swarm_capture,
             swarm_review, swarm_board_pane, swarm_reconcile, swarm_add,
             swarm_boards, swarm_init, swarm_use, swarm_kill, swarm_land,
             swarm_channel, swarm_model, swarm_title, swarm_join, swarm_ui,
             teamwork_init, teamwork_status, teamwork_milestone, teamwork_gate,
             teamwork_run, boost_run, scope_interview
  slash      /swarm <status|read|post|tick|attach|capture|reconcile|boards|use|init|title|add|join|watch|ui>
             /teamwork <status|init|start|gate|complete|scope|run>
             /boost <start|submit|break|status|run>
  cli        hermes swarm|teamwork|boost ...  (same subcommands, argparse)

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
import shlex

from . import boards, boost, dashboard, engine, scoping, security_routing, teamwork, tools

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


def _flag_text(rest: list[str], flag: str, default: str = "") -> str:
    if flag not in rest:
        return default
    i = rest.index(flag) + 1
    parts = []
    while i < len(rest) and not rest[i].startswith("--"):
        parts.append(rest[i])
        i += 1
    return " ".join(parts).strip()


def _slash(raw_args: str) -> str:
    """`/shoal ...` — direct board control (one line of text back to chat)."""
    try:
        from gateway.session_context import get_session_env
        sid = get_session_env("HERMES_SESSION_ID") or ""
    except Exception:
        sid = ""
    argv = (raw_args or "").split()
    if not argv or argv[0] in ("help", "-h", "--help"):
        return ("/shoal <command>   (tip: use /swarm <goal> to start a coordinator swarm)\n"
                "  status                  this conversation's board\n"
                "  boards                  every board, and which one we're on\n"
                "  use KEY|PATH            bind this conversation to another board\n"
                "  init [--title T]        create this conversation's board\n"
                "  title [--title T | T]   set or update the board title\n"
                "  add --name N --brief TEXT [--channels a,b] [--fork SRC] [--resume]\n"
                "  join --name N --channel CH [--create] [--topic TEXT]\n"
                "  post --text TEXT [--channel CH] [--as NAME]\n"
                "  read [--as NAME] [--limit N] [--status]\n"
                "  tick [--max N] [--backend tmux|process] --cmd TEMPLATE\n"
                "  capture NAME            tail of a member's last turn\n"
                "  reconcile NAME [--advance] [--force] [--reset-session] [--session-only]\n"
                "  attach NAME             tmux command to watch a member\n"
                "  watch                   render the board once\n"
                "  ui [start|stop|status] [--port N] [--host H] [--root R] [--profile P] [--readonly] [--auth-token T]")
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
            title = _flag_text(rest, "--title", "")
            payload = json.loads(tools.handle_init({"title": title} if title else {}, session_id=sid))
            if "error" in payload:
                return f"swarm init failed: {payload['error']}"
            return (f"board {'ready' if payload['created'] else 'already existed'}: "
                    f"{payload['key']} → {payload['root']}")
        if cmd == "title":
            if _has(rest, "--title"):
                t_root = _arg(rest, "--root", "") or ("" if rest[0].startswith("--") else rest[0])
                title = _flag_text(rest, "--title", "")
            elif _has(rest, "--root"):
                t_root = _arg(rest, "--root", "")
                idx = rest.index("--root")
                rem = rest[:idx] + rest[idx + 2:]
                title = " ".join(rem).strip()
            elif rest:
                if boards.has_board(rest[0]) and len(rest) > 1:
                    t_root = rest[0]
                    title = " ".join(rest[1:]).strip()
                else:
                    t_root = ""
                    title = " ".join(rest).strip()
            else:
                t_root, title = "", ""
            return tools.handle_title({"root": t_root, "title": title}, session_id=sid)
        if cmd == "join":
            j_root = _arg(rest, "--root", "")
            name = _arg(rest, "--name", "")
            channel = _arg(rest, "--channel", "")
            if not j_root and rest and not rest[0].startswith("--"):
                if name or channel or boards.has_board(rest[0]):
                    j_root = rest[0]
                    pos = [t for t in rest[1:] if not t.startswith("--")]
                else:
                    pos = [t for t in rest if not t.startswith("--")]
                if not name and len(pos) >= 1:
                    name = pos[0]
                if not channel and len(pos) >= 2:
                    channel = pos[1]
            return tools.handle_join({
                "root": j_root,
                "name": name,
                "channel": channel,
                "create": _has(rest, "--create"),
                "topic": _flag_text(rest, "--topic", "") if _has(rest, "--topic") else "",
            }, session_id=sid)
        if cmd == "read":
            args = {"root": _arg(rest, "--root", "") or root}
            if _has(rest, "--as"):
                args["as_agent"] = _arg(rest, "--as")
            if _has(rest, "--limit"):
                args["limit"] = int(_arg(rest, "--limit", "0"))
            if _has(rest, "--status"):
                args["status"] = True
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
        if cmd == "reconcile":
            r_root = _arg(rest, "--root", "")
            name = _arg(rest, "--name", "")
            pos = []
            i = 0
            while i < len(rest):
                tok = rest[i]
                if tok in ("--root", "--name"):
                    i += 2
                    continue
                if tok.startswith("--"):
                    i += 1
                    continue
                pos.append(tok)
                i += 1
            if not r_root and pos and (name or boards.has_board(pos[0])):
                r_root = pos.pop(0)
            if not name and pos:
                name = pos[0]
            return tools.handle_reconcile({
                "root": r_root,
                "name": name,
                "advance": _has(rest, "--advance"),
                "force": _has(rest, "--force"),
                "reset_session": _has(rest, "--reset-session"),
                "session_only": _has(rest, "--session-only"),
            }, session_id=sid)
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
            target = tools._root(_arg(rest, "--root", "") or root, sid)
            b = engine.Board(target)
            b.init(boards.default_title(sid))
            channels = _arg(rest, "--channels", "")
            fork = _arg(rest, "--fork", "")
            brief = _flag_text(rest, "--brief", "")
            b.add(_arg(rest, "--name"), brief,
                  channels=[c.strip() for c in channels.split(",") if c.strip()] or None,
                  fork=fork,
                  resume=_has(rest, "--resume"))
            return f"added {_arg(rest, '--name')} to {target}"
        if cmd == "ui":
            if _has(rest, "--stop"):
                action = "stop"
            elif _has(rest, "--status"):
                action = "status"
            elif rest and not rest[0].startswith("--"):
                action = rest[0]
            else:
                action = "start"
            ui_args = {"action": action}
            if _has(rest, "--port"):
                ui_args["port"] = int(_arg(rest, "--port", str(dashboard.DEFAULT_PORT)))
            if _has(rest, "--host"):
                ui_args["host"] = _arg(rest, "--host", dashboard.DEFAULT_HOST)
            if _has(rest, "--root"):
                ui_args["root"] = _arg(rest, "--root", "")
            if _has(rest, "--profile"):
                ui_args["profile"] = _arg(rest, "--profile", "")
            if _has(rest, "--readonly"):
                ui_args["readonly"] = True
            if _has(rest, "--auth-token"):
                ui_args["auth_token"] = _arg(rest, "--auth-token", "")
            return tools.handle_ui(ui_args, session_id=sid)
        return f"unknown /shoal command {cmd!r}; try /shoal help (or use /swarm <goal> to start a swarm)"
    except (IndexError, ValueError, SystemExit) as exc:
        return f"/shoal {cmd} failed: {exc}"


def _cli_setup(p) -> None:
    p.add_argument("--root", default="",
                   help="board path (default: this session's board, see `hermes swarm boards`)")
    p.add_argument("sub", nargs="?", default="status",
                   choices=["status", "read", "post", "tick", "capture", "attach",
                            "init", "add", "watch", "reconcile", "boards", "use",
                            "title", "join", "ui"])
    p.add_argument("--name")
    p.add_argument("--text")
    p.add_argument("--as", dest="as_agent", default="coordinator")
    p.add_argument("--channel", default="")
    p.add_argument("--brief")
    p.add_argument("--channels")
    p.add_argument("--fork", default="")
    p.add_argument("--title", default="")
    p.add_argument("--topic", default="")
    p.add_argument("--create", action="store_true")
    p.add_argument("--status", action="store_true")
    p.add_argument("--cmd", default="")
    p.add_argument("--max", type=int, default=1)
    p.add_argument("--backend", default="tmux", choices=["tmux", "process"])
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--lines", type=int, default=60)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--advance", action="store_true")
    p.add_argument("--force", action="store_true",
                   help="release even if the member lock is held (`reconcile`)")
    p.add_argument("--resume", action="store_true",
                   help="opt-in warm-session continuity across turns (`add`)")
    p.add_argument("--reset-session", action="store_true",
                   help="clear persisted last_session_id so next turn starts cold (`reconcile`)")
    p.add_argument("--session-only", action="store_true",
                   help="only clear last_session_id without changing state, fail_streak, or cursor (`reconcile`)")
    p.add_argument("--once", action="store_true")
    p.add_argument("--interval", type=float, default=3.0)
    p.add_argument("--key", default="", help="board key or path for `use`")
    p.add_argument("--port", type=int, default=dashboard.DEFAULT_PORT,
                   help="dashboard HTTP port for `ui`")
    p.add_argument("--host", default=dashboard.DEFAULT_HOST,
                   help="dashboard bind host for `ui`")
    p.add_argument("--stop", action="store_true", help="stop the background dashboard (`ui`)")
    p.add_argument("--foreground", action="store_true", help="run dashboard in foreground (`ui`)")
    p.add_argument("--profile", default=None, help="named Hermes profile for default model lookup (`ui`)")
    p.add_argument("--readonly", action="store_true", help="disable POST mutations on dashboard (`ui`)")
    p.add_argument("--auth-token", default=None, help="require auth token on dashboard (`ui`)")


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
                                "limit": args.limit, "status": args.status})); return 0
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
        out = tools.handle_reconcile({
            "root": root,
            "name": args.name or "",
            "advance": args.advance,
            "force": args.force,
            "reset_session": args.reset_session,
            "session_only": args.session_only,
        })
        print(out)
        try:
            payload = json.loads(out)
            if isinstance(payload, dict) and "error" in payload:
                return 1
        except ValueError:
            return 1
        return 0
    if sub == "attach":
        from . import tmuxrun
        print(tmuxrun.attach_command(tmuxrun.session_name(tools._root(root), args.name or "")))
        return 0
    if sub == "init":
        print(tools.handle_init({"root": root, "title": args.title})); return 0
    if sub == "title":
        print(tools.handle_title({"root": root, "title": args.title})); return 0
    if sub == "join":
        print(tools.handle_join({"root": root, "name": args.name or "",
                                 "channel": args.channel or "",
                                 "create": args.create, "topic": args.topic or ""}))
        return 0
    if sub == "add":
        target = tools._root(root)
        b = engine.Board(target); b.init(args.title or "")
        b.add(args.name, args.brief or "",
              channels=(args.channels or "").split(",") if args.channels else None,
              fork=args.fork or "",
              resume=args.resume)
        print(json.dumps({"added": args.name, "root": b.root, "resume": bool(args.resume)})); return 0
    if sub == "ui":
        if args.stop:
            print(tools.handle_ui({"action": "stop"})); return 0
        if args.status:
            print(tools.handle_ui({"action": "status"})); return 0
        if args.foreground:
            extra = [root] if root else None
            try:
                dashboard.serve_forever(
                    host=args.host,
                    port=args.port,
                    extra_roots=extra,
                    readonly=args.readonly,
                    auth_token=args.auth_token,
                    profile=args.profile,
                )
            except ValueError as exc:
                print(json.dumps({"error": str(exc)}), flush=True)
                return 2
            return 0
        ui_req = {
            "action": "start",
            "host": args.host,
            "port": args.port,
            "root": root,
            "readonly": args.readonly,
        }
        if args.profile is not None:
            ui_req["profile"] = args.profile
        if args.auth_token is not None:
            ui_req["auth_token"] = args.auth_token
        print(tools.handle_ui(ui_req))
        return 0
    print(f"unknown subcommand {sub!r}", flush=True)
    return 2


def _split_slash_args(raw_args: str) -> list[str]:
    text = raw_args or ""
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _slash_teamwork(raw_args: str) -> str:
    """`/teamwork ...` — milestone-gated Teamwork orchestration."""
    try:
        from gateway.session_context import get_session_env
        sid = get_session_env("HERMES_SESSION_ID") or ""
    except Exception:
        sid = ""
    argv = _split_slash_args(raw_args)
    if not argv or argv[0] in ("help", "-h", "--help"):
        return ("/teamwork <command>\n"
                "  status [ROOT]                           show milestones & gate verdicts\n"
                "  init --goal G --spec S --milestones M   initialize Teamwork contract\n"
                "  start MID [ROOT]                        start milestone with fresh @orch-mN\n"
                "  gate MID [ROOT]                         evaluate adversarial gates\n"
                "  complete MID --sha SHA --summary TXT    complete milestone & retire team\n"
                "  scope start|answer|compile|lock         run Phase 1 /grill-me interview\n"
                "  run --cmd CMD [--max-iterations N] [--max N] [--poll-interval S] [--timeout S] [--backend B]")
    cmd, rest = argv[0], argv[1:]
    root = _arg(rest, "--root", "")
    try:
        if cmd == "status":
            if not root and rest and not rest[0].startswith("--"):
                root = rest[0]
            return tools.handle_teamwork_status({"root": root}, session_id=sid)
        if cmd == "init":
            goal = _arg(rest, "--goal", "")
            spec = _arg(rest, "--spec", "") or goal
            raw_ms = _arg(rest, "--milestones", "Milestone 1 | Meets spec")
            milestones = scoping.parse_milestones_text(raw_ms)
            return tools.handle_teamwork_init(
                {"root": root, "goal": goal, "spec": spec, "milestones": milestones,
                 "repo": _arg(rest, "--repo", "")},
                session_id=sid,
            )
        if cmd == "start":
            mid = rest[0] if rest and not rest[0].startswith("--") else _arg(rest, "--milestone", "")
            if not root and len(rest) > 1 and not rest[1].startswith("--"):
                root = rest[1]
            return tools.handle_teamwork_milestone(
                {"root": root, "action": "start", "milestone_id": mid},
                session_id=sid,
            )
        if cmd == "gate":
            mid = rest[0] if rest and not rest[0].startswith("--") else _arg(rest, "--milestone", "")
            if not root and len(rest) > 1 and not rest[1].startswith("--"):
                root = rest[1]
            return tools.handle_teamwork_gate(
                {"root": root, "action": "evaluate", "milestone_id": mid,
                 "sha": _arg(rest, "--sha", "")},
                session_id=sid,
            )
        if cmd == "complete":
            mid = rest[0] if rest and not rest[0].startswith("--") else _arg(rest, "--milestone", "")
            return tools.handle_teamwork_milestone(
                {"root": root, "action": "complete", "milestone_id": mid,
                 "current_sha": _arg(rest, "--sha", ""),
                 "summary": _arg(rest, "--summary", "Completed milestone.")},
                session_id=sid,
            )
        if cmd == "scope":
            action = rest[0] if rest else "start"
            return tools.handle_scope_interview(
                {"root": root, "action": action,
                 "goal": _arg(rest, "--goal", ""),
                 "key": _arg(rest, "--key", ""),
                 "value": _arg(rest, "--value", ""),
                 "repo": _arg(rest, "--repo", "")},
                session_id=sid,
            )
        if cmd == "run":
            if not root and rest and not rest[0].startswith("--"):
                root = rest[0]
            return tools.handle_teamwork_run(
                {
                    "root": root,
                    "cmd": _flag_text(rest, "--cmd", ""),
                    "max_iterations": int(_arg(rest, "--max-iterations", "20")),
                    "max_per_tick": int(_arg(rest, "--max", "3")),
                    "poll_interval": float(_arg(rest, "--poll-interval", "0.0")),
                    "timeout_seconds": float(_arg(rest, "--timeout", "0.0")),
                    "backend": _arg(rest, "--backend", "process"),
                    "stop_on_idle": not _has(rest, "--no-stop-on-idle"),
                    "dry_run": _has(rest, "--dry-run"),
                },
                session_id=sid,
            )
        return f"unknown /teamwork command {cmd!r}; try /teamwork help"
    except (IndexError, ValueError, SystemExit) as exc:
        return f"/teamwork {cmd} failed: {exc}"


def _cli_teamwork_setup(p) -> None:
    p.add_argument("--root", default="")
    p.add_argument("sub", nargs="?", default="status",
                   choices=["status", "init", "start", "gate", "complete", "scope", "run"])
    p.add_argument("--goal", default="")
    p.add_argument("--spec", default="")
    p.add_argument("--milestones", default="")
    p.add_argument("--milestone", default="")
    p.add_argument("--repo", default="")
    p.add_argument("--sha", default="")
    p.add_argument("--summary", default="")
    p.add_argument("--action", default="start")
    p.add_argument("--key", default="")
    p.add_argument("--value", default="")
    p.add_argument("--force-kill", action="store_true")
    p.add_argument("--cmd", default="")
    p.add_argument("--max-iterations", type=int, default=20)
    p.add_argument("--max", type=int, default=3)
    p.add_argument("--poll-interval", type=float, default=0.0)
    p.add_argument("--timeout", type=float, default=0.0)
    p.add_argument("--backend", default="process", choices=["process", "tmux"])
    p.add_argument("--no-stop-on-idle", action="store_true")
    p.add_argument("--dry-run", action="store_true")


def _cli_teamwork(args) -> int:
    sub = args.sub
    if sub == "status":
        print(tools.handle_teamwork_status({"root": args.root})); return 0
    if sub == "init":
        ms = scoping.parse_milestones_text(args.milestones or "Milestone 1 | Meets spec")
        print(tools.handle_teamwork_init(
            {"root": args.root, "goal": args.goal, "spec": args.spec or args.goal,
             "milestones": ms, "repo": args.repo}))
        return 0
    if sub == "start":
        print(tools.handle_teamwork_milestone(
            {"root": args.root, "action": "start", "milestone_id": args.milestone}))
        return 0
    if sub == "gate":
        print(tools.handle_teamwork_gate(
            {"root": args.root, "action": "evaluate", "milestone_id": args.milestone,
             "sha": args.sha}))
        return 0
    if sub == "complete":
        print(tools.handle_teamwork_milestone(
            {"root": args.root, "action": "complete", "milestone_id": args.milestone,
             "current_sha": args.sha, "summary": args.summary, "force_kill": args.force_kill}))
        return 0
    if sub == "scope":
        print(tools.handle_scope_interview(
            {"root": args.root, "action": args.action, "goal": args.goal,
             "key": args.key, "value": args.value, "repo": args.repo}))
        return 0
    if sub == "run":
        print(tools.handle_teamwork_run({
            "root": args.root,
            "cmd": args.cmd,
            "max_iterations": args.max_iterations,
            "max_per_tick": args.max,
            "poll_interval": args.poll_interval,
            "timeout_seconds": args.timeout,
            "backend": args.backend,
            "stop_on_idle": not args.no_stop_on_idle,
            "dry_run": args.dry_run,
        }))
        return 0
    return 2


def _slash_boost(raw_args: str) -> str:
    """`/boost ...` — iterative DeepCoder -> Breaker pipeline."""
    try:
        from gateway.session_context import get_session_env
        sid = get_session_env("HERMES_SESSION_ID") or ""
    except Exception:
        sid = ""
    argv = _split_slash_args(raw_args)
    if not argv or argv[0] in ("help", "-h", "--help"):
        return ("/boost <command>\n"
                "  start RUN_ID --problem TEXT [--max-rounds N]\n"
                "  submit RUN_ID --sha SHA [--summary TEXT]\n"
                "  break RUN_ID --verdict unbroken|broken --sha SHA [--report TEXT]\n"
                "  status RUN_ID\n"
                "  run RUN_ID --cmd CMD [--max-iterations N] [--max N] [--poll-interval S] [--timeout S] [--backend B]")
    cmd, rest = argv[0], argv[1:]
    run_id = rest[0] if rest and not rest[0].startswith("--") else _arg(rest, "--run-id", "")
    root = _arg(rest, "--root", "")
    try:
        if cmd in ("start", "submit", "break", "status"):
            return tools.handle_boost_run(
                {"root": root, "action": cmd, "run_id": run_id,
                 "problem": _arg(rest, "--problem", ""),
                 "test_cmd": _arg(rest, "--test-cmd", ""),
                 "max_rounds": int(_arg(rest, "--max-rounds", "3")),
                 "repo": _arg(rest, "--repo", ""),
                 "sha": _arg(rest, "--sha", ""),
                 "verdict": _arg(rest, "--verdict", ""),
                 "summary": _arg(rest, "--summary", ""),
                 "report": _arg(rest, "--report", "")},
                session_id=sid,
            )
        if cmd == "run":
            return tools.handle_boost_run(
                {
                    "root": root,
                    "action": "run",
                    "run_id": run_id,
                    "cmd": _flag_text(rest, "--cmd", ""),
                    "max_iterations": int(_arg(rest, "--max-iterations", "20")),
                    "max_per_tick": int(_arg(rest, "--max", "1")),
                    "poll_interval": float(_arg(rest, "--poll-interval", "0.0")),
                    "timeout_seconds": float(_arg(rest, "--timeout", "0.0")),
                    "backend": _arg(rest, "--backend", "process"),
                    "stop_on_idle": not _has(rest, "--no-stop-on-idle"),
                    "dry_run": _has(rest, "--dry-run"),
                },
                session_id=sid,
            )
        return f"unknown /boost command {cmd!r}; try /boost help"
    except (IndexError, ValueError, SystemExit) as exc:
        return f"/boost {cmd} failed: {exc}"


def _cli_boost_setup(p) -> None:
    p.add_argument("--root", default="")
    p.add_argument("sub", nargs="?", default="status",
                   choices=["start", "submit", "break", "status", "run"])
    p.add_argument("--run-id", required=True)
    p.add_argument("--problem", default="")
    p.add_argument("--test-cmd", default="")
    p.add_argument("--max-rounds", type=int, default=3)
    p.add_argument("--repo", default="")
    p.add_argument("--sha", default="")
    p.add_argument("--verdict", default="")
    p.add_argument("--summary", default="")
    p.add_argument("--report", default="")
    p.add_argument("--cmd", default="")
    p.add_argument("--max-iterations", type=int, default=20)
    p.add_argument("--max", type=int, default=1)
    p.add_argument("--poll-interval", type=float, default=0.0)
    p.add_argument("--timeout", type=float, default=0.0)
    p.add_argument("--backend", default="process", choices=["process", "tmux"])
    p.add_argument("--no-stop-on-idle", action="store_true")
    p.add_argument("--dry-run", action="store_true")


def _cli_boost(args) -> int:
    req = {
        "root": args.root, "action": args.sub, "run_id": args.run_id,
        "problem": args.problem, "test_cmd": args.test_cmd,
        "max_rounds": args.max_rounds, "repo": args.repo,
        "sha": args.sha, "verdict": args.verdict,
        "summary": args.summary, "report": args.report,
    }
    if args.sub == "run":
        req.update({
            "cmd": args.cmd,
            "max_iterations": args.max_iterations,
            "max_per_tick": args.max,
            "poll_interval": args.poll_interval,
            "timeout_seconds": args.timeout,
            "backend": args.backend,
            "stop_on_idle": not args.no_stop_on_idle,
            "dry_run": args.dry_run,
        })
    print(tools.handle_boost_run(req))
    return 0


def register(ctx) -> None:
    tools.register_tools(ctx)
    ctx.register_command("shoal", _slash,
                         description="Shoal board control: status, boards, post, tick, reconcile, attach, title, join, ui",
                         args_hint="status|boards|use|init|title|add|join|read|post|tick|capture|reconcile|attach|ui")
    ctx.register_command("teamwork", _slash_teamwork,
                         description="Milestone-gated Teamwork orchestration",
                         args_hint="status|init|start|gate|complete|scope|run")
    ctx.register_command("boost", _slash_boost,
                         description="Iterative DeepCoder -> Breaker boost pipeline",
                         args_hint="start|submit|break|status|run")
    ctx.register_cli_command(name="swarm", help="Hermes swarm board control",
                             setup_fn=_cli_setup, handler_fn=_cli)
    ctx.register_cli_command(name="teamwork", help="Hermes Teamwork milestone orchestration",
                             setup_fn=_cli_teamwork_setup, handler_fn=_cli_teamwork)
    ctx.register_cli_command(name="boost", help="Hermes Boost iterative solver",
                             setup_fn=_cli_boost_setup, handler_fn=_cli_boost)
    # Note: Hermes v0.21.6 PluginContext does not expose `register_idle_task`.
    # Unattended execution is driven explicitly via `hermes teamwork run` /
    # `hermes boost run` (and `/teamwork run` / `/boost run`).
    logger.info("%s: registered %d tools, /shoal, /teamwork, /boost",
                PLUGIN_NAME, len(tools.TOOLS))
