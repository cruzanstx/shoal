"""Tool schemas and handlers for the hermes-swarm plugin.

Every handler returns a JSON string: a tool result is data for the model, not
prose. The board itself is the source of truth; these are thin, read-mostly
wrappers over `engine.Board`, plus the two write paths a human genuinely needs
(post a message, start a bounded tick).

Nothing here launches inference on its own: `swarm_tick` runs one bounded tick
with an explicit `--max`, and the worker command is the caller's.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time

from . import boards, boost, dashboard, engine, scoping, security_routing, teamwork

TOOLSET = "swarm"

DEFAULT_ROOT = boards.DEFAULT_ROOT


def _err(msg: str) -> str:
    return json.dumps({"error": str(msg)}, ensure_ascii=False)


def _root(arg: str = "", session_id: str = "") -> str:
    return boards.resolve_root(arg, session_id)[0]


def _board(arg: str = "", session_id: str = "", create: bool = False) -> engine.Board:
    """Resolve the board for this call.

    A board derived from the session identity is auto-created (one conversation,
    one board). An explicit path, a sticky path or $HERMES_SWARM_ROOT must
    already exist: silently creating a board at a typo'd path is worse than an
    error, because the real board then looks empty.
    """
    root, source = boards.resolve_root(arg, session_id)
    if not boards.has_board(root):
        if create and source == "session":
            b = engine.Board(root)
            b.init(boards.default_title(session_id))
            return b
        raise ValueError(f"no swarm board at {root} (source: {source}) — run `swarm init` first")
    return engine.Board(root)


def _summary(b: engine.Board, source: str = "") -> dict:
    """The roster view a human needs: who is parked, who is owed a turn."""
    roster = b.load()
    head = b.head()
    members = []
    for name, m in sorted(roster["members"].items()):
        role = m.get("role", "worker")
        inbox = b.narrator_inbox(name) if role == "narrator" else b.waking_messages(name)
        members.append({
            "name": name,
            "role": role,
            "state": m.get("state"),
            "killed": bool(m.get("killed")),
            "cursor": b.cursor(name),
            "wake_pending": len(inbox),
            "brief_delivered": bool(m.get("brief_delivered")),
            "wake_mode": m.get("wake_mode", "mentions"),
            "channels": m.get("channels") or [],
            "workspace": (m.get("workspace") or {}).get("mode", "inherit"),
            "model": m.get("model", ""),
            "runner": m.get("runner", ""),
            "readonly": bool(m.get("readonly")),
            "added_by": m.get("added_by", "coordinator"),
            "forked_from": m.get("forked_from", ""),
            "session": _session_hint(b.root, name),
            "attach": _attach_hint(b.root, name),
        })
    return {"root": b.root, "key": os.path.basename(b.root), "source": source,
            "title": roster.get("title", ""), "head": head,
            "channels": sorted(b.channels()), "members": members}


def _session_hint(root: str, name: str) -> str:
    """The tmux session a human would attach to, if this member has a pane."""
    try:
        from . import tmuxrun
    except ImportError:
        return ""
    s = tmuxrun.session_name(root, name)
    return s if tmuxrun.session_exists(s) else ""


def _attach_hint(root: str, name: str) -> str:
    """A command a human can paste: exact target, quoted for zsh, read-only.

    Points at the member's role WINDOW, not the bare session: the session opens
    on the board (window 0), so an unqualified attach would not show the member.
    """
    try:
        from . import tmuxrun
    except ImportError:
        return ""
    session = tmuxrun.session_name(root, name)
    if not tmuxrun.session_exists(session):
        return ""
    try:
        role = (engine.Board(root).load()["members"].get(name) or {}).get("role") or ""
    except (OSError, ValueError, KeyError):
        role = ""
    target = f"={session}:{tmuxrun.window_name(role)}" if role else f"={session}:"
    return f"tmux attach -t '{target}' -r"


# ----------------------------------------------------------------- tool schemas

SWARM_STATUS = {
    "name": "swarm_status",
    "description": (
        "Show the state of a Hermes swarm board: every member with its cursor, "
        "pending wake count, channels, and the tmux session a human can attach to. "
        "Use this before deciding whether to post work or run a tick."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "root": {"type": "string", "description": "Board root (default: the configured swarm board)"},
        },
    },
}

SWARM_READ = {
    "name": "swarm_read",
    "description": (
        "Read board posts as a member would see them (its channels at each post's "
        "sequence). Omit `as_agent` to read the whole board as the coordinator. "
        "Pass `status=true` for structured per-member status (`read_board{status: true}`)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "root": {"type": "string"},
            "as_agent": {"type": "string", "description": "Member name whose view to read"},
            "since": {"type": "integer", "description": "Only posts after this sequence number"},
            "limit": {"type": "integer", "description": "Keep only the last N posts"},
            "status": {"type": "boolean", "description": "Return structured per-member status instead of posts"},
        },
    },
}

SWARM_POST = {
    "name": "swarm_post",
    "description": (
        "Post a message to the swarm board. `@name` wakes that worker, `@all` wakes "
        "everyone, `@#channel` wakes that channel's subscribers. A post is the only "
        "way to give a worker more work."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "The post body"},
            "root": {"type": "string"},
            "as_agent": {"type": "string", "description": "Author (default: coordinator)"},
            "channel": {"type": "string", "description": "Channel to post in (default: main)"},
        },
        "required": ["text"],
    },
}

SWARM_TICK = {
    "name": "swarm_tick",
    "description": (
        "Run ONE bounded scheduler tick: start up to `max` members that have pending "
        "work, then return. Use backend=tmux for persistent panes a human can attach "
        "to; backend=process for supervised one-shot child processes."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "root": {"type": "string"},
            "max": {"type": "integer", "description": "Concurrency cap (default 1)"},
            "backend": {"type": "string", "enum": ["process", "tmux"]},
            "cmd": {"type": "string", "description": "Worker command template with {name} {prompt} {root}"},
            "dry_run": {"type": "boolean", "description": "Report what would start, change nothing"},
        },
    },
}

SWARM_BOARD_PANE = {
    "name": "swarm_board_pane",
    "description": (
        "Open (or reuse) a tmux pane that live-renders the swarm board, and return "
        "the attach command. This is the answer to 'how does a human watch this': "
        "one pane shows every member's cursor, pending work and the posts waiting "
        "for it, and refreshes every few seconds."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "root": {"type": "string"},
        },
    },
}

SWARM_CAPTURE = {
    "name": "swarm_capture",
    "description": (
        "Return the tail of a member's turn log, so you can see what its last turn "
        "actually printed. Use after a failed turn or when a worker looks stuck."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Member name"},
            "root": {"type": "string"},
            "lines": {"type": "integer", "description": "How many trailing lines (default 60)"},
        },
        "required": ["name"],
    },
}


SWARM_REVIEW = {
    "name": "swarm_review",
    "description": (
        "Snapshot the hermes-swarm plugin into a read-only-for-live review sandbox "
        "and optionally run a command inside it. Use this BEFORE asking a worker to "
        "audit or fix the engine: a worker editing the live engine mid-turn changes "
        "the program that is scheduling it. The live plugin is mounted read-only "
        "inside the sandbox, so edits land in the snapshot only and you apply them "
        "yourself with review.py apply. Actions: snapshot, run, diff, lock."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["snapshot", "run", "diff", "lock"],
                       "description": "What to do (default: snapshot)"},
            "label": {"type": "string", "description": "Snapshot label (default: the board key)"},
            "command": {"type": "string",
                        "description": "Shell command to run in the sandbox (action=run)"},
            "root": {"type": "string"},
        },
    },
}


SWARM_RECONCILE = {
    "name": "swarm_reconcile",
    "description": (
        "Release a member stuck in `working` after an interrupted turn (host "
        "timeout, gateway restart, a tick killed mid-wait). Without this the orphan "
        "guard refuses every later tick and the board is wedged. Shows the last "
        "turn's log as evidence; use advance=true only if you have confirmed that "
        "turn's posts are on the board, or the same work runs twice."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Member name"},
            "advance": {"type": "boolean",
                        "description": "Consume up to head (only if that turn's work really landed)"},
            "force": {"type": "boolean",
                      "description": "Release even though the turn still holds the member lock "
                                     "(only when you know it is wedged)"},
            "reset_session": {"type": "boolean", "default": False,
                              "description": "Clear persisted last_session_id so the next turn starts cold"},
            "session_only": {"type": "boolean", "default": False,
                             "description": "Only clear persisted last_session_id without modifying "
                                            "state, fail_streak, retry metadata, or cursor"},
            "root": {"type": "string"},
        },
        "required": ["name"],
    },
}

SWARM_ADD = {
    "name": "swarm_add",
    "description": (
        "Add a worker to this conversation's board. A worker is only started by a "
        "post that addresses it, so a brief sets what it is responsible for and it "
        "parks until someone posts `@name ...`. Without this, a post naming a member "
        "that does not exist reads as success while nothing can ever run it."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Member name: lowercase, digits, - or _ (max 32)"},
            "brief": {"type": "string", "description": "What this member owns; delivered on first wake"},
            "channels": {"type": "array", "items": {"type": "string"},
                         "description": "Channels it subscribes to (default: main only)"},
            "role": {"type": "string", "enum": [
                "worker", "monitor", "narrator", "sentinel", "orchestrator",
                "explorer", "critic", "challenger", "auditor", "success-auditor",
            ]},
            "parent": {"type": "string", "description": "Who added this member (default: coordinator)"},
            "workspace": {"type": "string", "enum": ["inherit", "share", "branch"]},
            "repo": {"type": "string", "description": "Git repo path (required for share/branch)"},
            "base": {"type": "string", "description": "Base git ref (default: HEAD)"},
            "model": {"type": "string", "description": "Model identifier for this member"},
            "runner": {"type": "string", "description": "Runner/provider identifier for this member"},
            "readonly": {"type": "boolean", "description": "Enforce Landlock read-only sandbox"},
            "writable_roots": {"type": "array", "items": {"type": "string"},
                               "description": "Additional writable paths under Landlock"},
            "fork": {"type": "string",
                     "description": "Fork initial context from an existing member name or 'coordinator'"},
            "resume": {"type": "boolean", "default": False,
                       "description": "Opt-in warm-session continuity across turns (default: false)"},
            "root": {"type": "string"},
        },
        "required": ["name", "brief"],
    },
}

SWARM_KILL = {
    "name": "swarm_kill",
    "description": "Kill a member (or all members matching a prefix). Enforces added_by scoping.",
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Exact member name"},
            "prefix": {"type": "string", "description": "Kill all live members with this prefix"},
            "by": {"type": "string", "description": "Caller name for added_by scoping (default: coordinator)"},
            "force": {"type": "boolean", "description": "Discard unlanded commits if true"},
            "root": {"type": "string"},
        },
    },
}

SWARM_LAND = {
    "name": "swarm_land",
    "description": "Merge or cherry-pick a worker's isolated git workspace branch into the main repo.",
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Worker name"},
            "strategy": {"type": "string", "enum": ["merge", "cherry-pick"]},
            "root": {"type": "string"},
        },
        "required": ["name"],
    },
}

SWARM_CHANNEL = {
    "name": "swarm_channel",
    "description": "Manage board channels: create, list, archive, subscribe, unsubscribe.",
    "parameters": {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": ["create", "list", "archive", "subscribe", "unsubscribe"]},
            "channel": {"type": "string"},
            "topic": {"type": "string"},
            "name": {"type": "string", "description": "Member name (for subscribe/unsubscribe)"},
            "root": {"type": "string"},
        },
        "required": ["op"],
    },
}

SWARM_MODEL = {
    "name": "swarm_model",
    "description": "Switch the stored model and/or runner on a parked member.",
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "model": {"type": "string"},
            "runner": {"type": "string"},
            "root": {"type": "string"},
        },
        "required": ["name"],
    },
}

SWARM_TITLE = {
    "name": "swarm_title",
    "description": "Set or update the title of the swarm board.",
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "New non-empty title for the board"},
            "root": {"type": "string"},
        },
        "required": ["title"],
    },
}

SWARM_JOIN = {
    "name": "swarm_join",
    "description": "Join an existing member to a channel, optionally creating the channel first.",
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Existing member name"},
            "channel": {"type": "string", "description": "Channel name to join"},
            "create": {"type": "boolean", "description": "Create the channel first if it does not exist"},
            "topic": {"type": "string", "description": "Channel topic when creating a new channel"},
            "root": {"type": "string"},
        },
        "required": ["name", "channel"],
    },
}

TEAMWORK_INIT = {
    "name": "teamwork_init",
    "description": "Initialize a Teamwork board with locked spec.md, integrity.json, milestones, and @sentinel.",
    "parameters": {
        "type": "object",
        "properties": {
            "goal": {"type": "string"},
            "spec": {"type": "string"},
            "milestones": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "title": {"type": "string"},
                        "acceptance": {"type": "string"},
                    },
                    "required": ["title"],
                },
            },
            "integrity": {"type": "object"},
            "repo": {"type": "string"},
            "sentinel_model": {"type": "string"},
            "root": {"type": "string"},
        },
        "required": ["goal", "spec", "milestones"],
    },
}

TEAMWORK_STATUS = {
    "name": "teamwork_status",
    "description": "Show Teamwork milestones, active orchestrator, and adversarial gate verdicts.",
    "parameters": {"type": "object", "properties": {"root": {"type": "string"}}},
}

TEAMWORK_MILESTONE = {
    "name": "teamwork_milestone",
    "description": "Start a milestone, group-spawn its workers + gates, or complete it after gates pass.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["start", "spawn", "complete"]},
            "milestone_id": {"type": "string"},
            "workers": {"type": "array", "items": {"type": "object"}},
            "summary": {"type": "string"},
            "current_sha": {"type": "string"},
            "base": {"type": "string"},
            "force_kill": {"type": "boolean"},
            "root": {"type": "string"},
        },
        "required": ["action", "milestone_id"],
    },
}

TEAMWORK_GATE = {
    "name": "teamwork_gate",
    "description": "Record a SHA-locked adversarial gate verdict or evaluate whether a milestone's gates pass.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["record", "evaluate"]},
            "milestone_id": {"type": "string"},
            "role": {"type": "string", "enum": ["critic", "challenger", "auditor", "success-auditor"]},
            "verdict": {"type": "string", "enum": ["pass", "fail"]},
            "sha": {"type": "string"},
            "summary": {"type": "string"},
            "evidence_log": {"type": "string"},
            "root": {"type": "string"},
        },
        "required": ["action", "milestone_id"],
    },
}

TEAMWORK_RUN = {
    "name": "teamwork_run",
    "description": (
        "Run a bounded autonomous Teamwork tick loop until terminal state, "
        "max_iterations, timeout_seconds, or idle."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "cmd": {"type": "string", "description": "Worker command template with {name} {prompt} {root}"},
            "max_iterations": {"type": "integer", "description": "Loop iteration cap (default 20)"},
            "max_per_tick": {"type": "integer", "description": "Workers per tick (default 3)"},
            "poll_interval": {"type": "number", "description": "Seconds between ticks (default 0.0)"},
            "timeout_seconds": {"type": "number", "description": "Wall-clock timeout in seconds (default 0.0)"},
            "backend": {"type": "string", "enum": ["process", "tmux"]},
            "stop_on_idle": {"type": "boolean", "description": "Stop when no workers are ready (default true)"},
            "dry_run": {"type": "boolean", "description": "Preview what would start without running workers"},
            "root": {"type": "string"},
        },
        "required": ["cmd"],
    },
}

BOOST_RUN = {
    "name": "boost_run",
    "description": "Run /boost iterative DeepCoder -> Breaker pipeline (start, submit, break, status, run).",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["start", "submit", "break", "status", "run"]},
            "run_id": {"type": "string"},
            "problem": {"type": "string"},
            "test_cmd": {"type": "string"},
            "max_rounds": {"type": "integer"},
            "repo": {"type": "string"},
            "sha": {"type": "string"},
            "verdict": {"type": "string", "enum": ["unbroken", "broken"]},
            "summary": {"type": "string"},
            "report": {"type": "string"},
            "evidence_log": {"type": "string"},
            "cmd": {"type": "string", "description": "Worker command template for action=run"},
            "max_iterations": {"type": "integer", "description": "Loop iteration cap for action=run (default 20)"},
            "max_per_tick": {"type": "integer", "description": "Workers per tick for action=run (default 1)"},
            "poll_interval": {"type": "number", "description": "Seconds between ticks for action=run"},
            "timeout_seconds": {"type": "number", "description": "Wall-clock timeout in seconds for action=run"},
            "backend": {"type": "string", "enum": ["process", "tmux"]},
            "stop_on_idle": {"type": "boolean"},
            "dry_run": {"type": "boolean"},
            "root": {"type": "string"},
        },
        "required": ["action", "run_id"],
    },
}

SCOPE_INTERVIEW = {
    "name": "scope_interview",
    "description": "Run Phase 1 /grill-me scoping interview (start, answer, compile, lock).",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["start", "answer", "compile", "lock"]},
            "goal": {"type": "string"},
            "key": {"type": "string"},
            "value": {"type": "string"},
            "repo": {"type": "string"},
            "root": {"type": "string"},
        },
        "required": ["action"],
    },
}

SWARM_BOARDS = {
    "name": "swarm_boards",
    "description": (
        "List every swarm board on this machine, newest activity first, and mark "
        "which one this conversation is currently bound to. Use it when the user "
        "asks about another thread's swarm or wants to switch."
    ),
    "parameters": {"type": "object", "properties": {}},
}

SWARM_INIT = {
    "name": "swarm_init",
    "description": (
        "Create (or confirm) the swarm board for THIS conversation. Every Discord "
        "thread, CLI session and cron job gets its own board; call this before "
        "adding members. Idempotent."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Board title (default: the conversation name)"},
            "root": {"type": "string", "description": "Explicit path instead of the session board"},
        },
    },
}

SWARM_USE = {
    "name": "swarm_use",
    "description": (
        "Bind this conversation to an existing board (by key from swarm_boards, or "
        "an absolute path). The binding is sticky: it survives /new and later "
        "turns until changed. Pass an empty key to unbind and go back to this "
        "conversation's own board."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "key": {"type": "string", "description": (
                "Board key (directory name) or absolute root path; empty string unbinds")},
        },
    },
}

SWARM_UI = {
    "name": "swarm_ui",
    "description": (
        "Start, stop, or inspect the live local HTTP + SSE dashboard for visualizing "
        "all swarm, teamwork, and boost boards (default http://127.0.0.1:8765)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["start", "stop", "status"],
                       "description": "Lifecycle action (default: start)"},
            "port": {"type": "integer", "description": "Port to bind (default: 8765)"},
            "host": {"type": "string", "description": "Host interface to bind (default: 127.0.0.1)"},
            "root": {"type": "string", "description": "Optional extra board root path to pin in the dashboard"},
            "profile": {"type": "string", "description": "Optional named Hermes profile for default model lookup"},
            "readonly": {"type": "boolean", "description": "Disable all POST /api/* mutations"},
            "auth_token": {"type": "string", "description": "Require Bearer / X-Shoal-Token auth on mutations and all non-loopback /api/* routes (required for non-loopback binds)"},
        },
    },
}


# -------------------------------------------------------------------- handlers

def handle_status(args: dict, **kw) -> str:
    root_arg = args.get("root", "")
    sid = kw.get("session_id", "") or ""
    try:
        b = _board(root_arg, sid)
    except ValueError as exc:
        return _err(exc)
    return json.dumps(_summary(b, boards.resolve_root(root_arg, sid)[1]), indent=2)


def handle_read(args: dict, **kw) -> str:
    as_agent = args.get("as_agent", "")
    since = int(args.get("since") or 0)
    limit = int(args.get("limit") or 0)
    try:
        b = _board(args.get("root", ""), kw.get("session_id", ""))
        if args.get("status"):
            return json.dumps(b.member_status(as_agent), indent=2)
        msgs = b.messages()
        if as_agent and as_agent != "coordinator":
            if as_agent not in b.load()["members"]:
                return _err(f"no member {as_agent!r}")
            msgs = [post for post, _, _ in b.visible_posts(as_agent)]
        if since:
            msgs = [m for m in msgs if m["seq"] > since]
        if limit:
            msgs = msgs[-limit:]
        return json.dumps([{"seq": m["seq"], "from": m.get("agent"),
                            "channel": m.get("channel") or "main",
                            "text": m.get("text", "")} for m in msgs], indent=2)
    except ValueError as exc:
        return _err(exc)


def handle_post(args: dict, **kw) -> str:
    text = args.get("text", "")
    as_agent = args.get("as_agent") or "coordinator"
    channel = args.get("channel", "")
    if not (text or "").strip():
        return _err("empty post")
    try:
        b = _board(args.get("root", ""), kw.get("session_id", ""), create=True)
        rec = b.post(as_agent, text, channel=channel or "")
        effective_channel = rec.get("channel") or ""
        members = b.load()["members"]
        woken = [n for n in members
                 if n != as_agent and not members[n].get("killed")
                 and engine.addresses(text, n, members[n].get("channels") or [],
                                      {c for c, m in b.channels().items() if m.get("archived")},
                                      effective_channel)]
        out = {"seq": rec["seq"], "channel": rec.get("channel") or "main",
               "author": as_agent, "woken": woken}
        mentioned = re.findall(r"(?<![\w@])@([A-Za-z0-9][A-Za-z0-9_-]{0,31})", text)
        # `coordinator` is who a worker reports back to; it is never a member and
        # mentioning it is the normal way to finish a ticket, not a mistake.
        reserved = {"all", "coordinator"}
        unknown = sorted({m for m in mentioned if m not in members and m not in reserved})
        if unknown:
            # The post is on the board, but nobody can ever run it. Saying so here
            # is the difference between a silent no-op and a usable tool.
            out["warning"] = (f"no member named {', '.join(unknown)}: this post wakes "
                             f"nobody. Add the member first (hermes swarm add --name ...)")
        elif not woken and mentioned:
            out["warning"] = "the post names members but wakes none of them (they may be killed or not subscribed)"
        return json.dumps(out)
    except SystemExit as exc:          # engine raises SystemExit for policy refusals
        return _err(exc)
    except ValueError as exc:
        return _err(exc)


def handle_tick(args: dict, **kw) -> str:
    """One bounded tick. Never a loop: a tool call must return."""
    max = int(args.get("max") or 1)
    backend = args.get("backend") or "process"
    cmd = args.get("cmd") or ""
    dry_run = bool(args.get("dry_run"))
    try:
        b = _board(args.get("root", ""), kw.get("session_id", ""))
    except ValueError as exc:
        return _err(exc)
    if not cmd:
        return _err("no worker command: pass cmd with {name} {prompt} {root} placeholders")
    if backend not in ("process", "tmux"):
        return _err(f"unknown backend {backend!r}")
    if dry_run:
        plan = engine.plan_tick(b, max_n=max, dry_run=True)
        # Validate the template even on a preview. A `--dry-run` that cannot
        # report a bad `--cmd` is not a preview of anything: the CLI runs
        # run_worker(dry_run=True) here and so reports it, and the two paths must
        # agree (Fable r7 #2). The probe does not write a prompt or take a lock.
        problems = []
        roster_members = b.load().get("members", {})
        for n in plan["batch"]:
            m_meta = roster_members.get(n, {})
            try:
                cmd.format(
                    name=n, prompt="/dev/null", root=b.root,
                    model=m_meta.get("model", ""),
                    runner=m_meta.get("runner", ""),
                    role=m_meta.get("role", "worker"),
                )
            except Exception as exc:                 # noqa: BLE001
                problems.append({"member": n,
                                 "error": f"bad --cmd template: {exc}",
                                 "hint": "literal braces must be doubled: {{ and }}"})
        return json.dumps({"dry_run": True, "would_start": plan["batch"],
                           "ready": plan["candidates"], "backend": backend,
                           "template_problems": problems}, indent=2)
    # One planner, shared with `hermes swarm tick`. This path used to carry its own
    # copy of the rules and had already drifted: no narrator debounce, no
    # narrator-last ordering, no all-wake circuit breaker, and serial execution.
    plan = engine.plan_tick(b, max_n=max)
    results = engine.run_batch(b, plan["batch"], cmd, backend=backend,
                               events=plan["events"])
    # Keep the shape this tool has always returned (a JSON list of per-member
    # results): callers parse it positionally. System events that changed member
    # state ride along as extra entries rather than reshaping the whole reply.
    out = list(results) + list(plan["events"])
    if not results:
        out.insert(0, {"name": None, "started": False, "reason": "nothing ready"})
    return json.dumps(out, indent=2)


def handle_board_pane(args: dict, **kw) -> str:
    try:
        b = _board(args.get("root", ""), kw.get("session_id", ""))
    except ValueError as exc:
        return _err(exc)
    try:
        from . import tmuxrun
    except ImportError:
        return _err("tmux support unavailable in this install")
    if not tmuxrun.has_tmux():
        return _err("tmux is not installed")
    engine_py = os.path.join(os.path.dirname(os.path.abspath(engine.__file__)), "engine.py")
    try:
        session = tmuxrun.ensure_board_pane(b.root, engine_py)
    except RuntimeError as exc:
        return _err(exc)
    return json.dumps({"session": session,
                       "attach": tmuxrun.attach_command(session),
                       "attach_read_only": tmuxrun.attach_command(session, True),
                       "detach": "Ctrl-b d"}, indent=2)


def handle_capture(args: dict, **kw) -> str:
    name = args.get("name", "")
    lines = int(args.get("lines") or 60)
    if not name:
        return _err("missing member name")
    try:
        b = _board(args.get("root", ""), kw.get("session_id", ""))
    except ValueError as exc:
        return _err(exc)
    # Validate against the roster BEFORE building a path. `name` is interpolated
    # into a filesystem path, so `../other-member` read another member's log (and
    # `../../anything` read outside the board entirely) -- Neon r5 #4.
    roster = b.load().get("members", {})
    if name not in roster:
        return _err(f"no such member: {name!r}")
    md = b.member_dir(name)
    if os.path.dirname(os.path.abspath(md)) != os.path.abspath(os.path.join(b.root, "members")):
        return _err(f"refusing a member directory outside the board: {name!r}")
    path = os.path.join(md, "turn.log")
    if not os.path.exists(path):
        return _err(f"no turn log for {name!r} at {path}")
    with open(path) as f:
        tail = "".join(f.readlines()[-max(1, lines):])
    return tail or "(empty turn log)"


def handle_review(args: dict, **kw) -> str:
    """Drive review.py: snapshot, run in the sandbox, diff, or lock."""
    action = (args.get("action") or "snapshot").strip()
    try:
        b = _board(args.get("root", ""), kw.get("session_id", ""))
    except ValueError as exc:
        return _err(exc)
    label = args.get("label") or os.path.basename(b.root)
    rv = os.path.join(os.path.dirname(os.path.abspath(__file__)), "review.py")
    if not os.path.exists(rv):
        return _err(f"review.py is missing at {rv}")
    cmd = [sys.executable, rv, action, label]
    if action == "run":
        shell_cmd = args.get("command") or ""
        if not shell_cmd:
            return _err("action=run needs a command")
        cmd += ["--", "sh", "-c", shell_cmd]
    elif action not in ("snapshot", "diff", "lock"):
        return _err(f"unknown action {action!r}; use snapshot, run, diff or lock")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except subprocess.SubprocessError as exc:
        return _err(f"review {action} failed: {exc}")
    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    return json.dumps({"action": action, "label": label, "rc": r.returncode,
                       "output": out, "stderr": err}, indent=2)


def handle_reconcile(args: dict, **kw) -> str:
    """Escape hatch for the orphan guard, reachable from a chat tool call."""
    name = (args.get("name") or "").strip()
    if not name:
        return _err("missing member name")
    try:
        b = _board(args.get("root", ""), kw.get("session_id", ""))
    except ValueError as exc:
        return _err(exc)
    m = b.load()["members"].get(name)
    if m is None:
        return _err(f"no member {name!r}")
    session_only = bool(args.get("session_only", False))
    reset_session = bool(args.get("reset_session", False))
    if session_only:
        is_busy = m.get("state") == "working"
        if not is_busy:
            try:
                from . import tmuxrun
                is_busy = bool(tmuxrun.member_busy(b.member_dir(name)))
            except ImportError:
                pass
        if is_busy and not bool(args.get("force")):
            return json.dumps({
                "name": name,
                "reconciled": False,
                "session_reset": False,
                "busy": True,
                "reason": "the member is currently working; wait for it, or pass "
                          "force=true to reset its session anyway",
            }, indent=2)
        b.reset_session(name)
        return json.dumps({
            "name": name,
            "state": m.get("state"),
            "reconciled": False,
            "session_reset": True,
        }, indent=2)
    if m.get("state") not in ("working", "paused"):
        out = {"name": name, "state": m.get("state"), "reconciled": False,
               "reason": "not in a working or paused state"}
        if reset_session:
            b.reset_session(name)
            out["session_reset"] = True
        return json.dumps(out, indent=2)
    if m.get("state") == "paused":
        # A paused member is the documented reason to call reconcile at all.
        b.patch_member(name, state="waiting", fail_streak=0, fail_at=0,
                       fail_seq=0, retry_after=0, last_fail_kind="")
        if reset_session:
            b.reset_session(name)
        return json.dumps({"name": name, "reconciled": True, "was": "paused",
                           "session_reset": reset_session},
                          indent=2)
    try:
        from . import tmuxrun
        if tmuxrun.member_busy(b.member_dir(name)) and not bool(args.get("force")):
            return json.dumps({"name": name, "reconciled": False, "busy": True,
                               "reason": "the turn is still running; wait for it, or pass "
                                         "force=true if you know it is wedged"}, indent=2)
    except ImportError:
        pass
    log = os.path.join(b.member_dir(name), "turn.log")
    tail = ""
    if os.path.exists(log):
        with open(log) as f:
            tail = "".join(f.readlines()[-20:])
    if bool(args.get("advance")):
        b.set_cursor(name, b.head())
    fields = {"state": "waiting", "turn_nonce": "", "turn_last": None}
    if bool(args.get("advance")):
        fields["brief_delivered"] = True
    b.patch_member(name, **fields)
    if reset_session:
        b.reset_session(name)
    return json.dumps({"name": name, "reconciled": True,
                       "advanced_to": b.cursor(name) if args.get("advance") else None,
                       "session_reset": reset_session,
                       "last_turn_log_tail": tail[-1200:]}, indent=2)


def handle_add(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    name = (args.get("name") or "").strip()
    brief = (args.get("brief") or "").strip()
    if not name or not brief:
        return _err("name and brief are both required")
    try:
        b = _board(args.get("root", ""), sid, create=True)
    except ValueError as exc:
        return _err(exc)
    channels = args.get("channels") or None
    if isinstance(channels, str):
        channels = [c.strip() for c in channels.split(",") if c.strip()]
    try:
        role = args.get("role") or "worker"
        preset = teamwork.ROLE_PRESETS.get(role) or {}
        readonly = bool(args["readonly"]) if "readonly" in args else bool(preset.get("readonly", False))
        b.add(
            name,
            brief,
            role=role,
            parent=(args.get("parent") or "coordinator"),
            workspace=(args.get("workspace") or "inherit"),
            repo=(args.get("repo") or ""),
            base=(args.get("base") or "HEAD"),
            channels=channels,
            model=(args.get("model") or ""),
            runner=(args.get("runner") or ""),
            readonly=readonly,
            writable_roots=args.get("writable_roots") or None,
            fork=(args.get("fork") or ""),
            resume=bool(args.get("resume", False)),
        )
    except SystemExit as exc:            # engine's policy refusals are SystemExit
        return _err(exc)
    except ValueError as exc:
        return _err(exc)
    return json.dumps({"added": name, "root": b.root,
                       "members": sorted(b.load()["members"])}, indent=2)


def _board_for_init(arg: str = "", session_id: str = "") -> engine.Board:
    root, source = boards.resolve_root(arg, session_id)
    if source == "default" and not boards.has_board(root):
        raise ValueError("no session identity in this context: pass root explicitly")
    return engine.Board(root)


def handle_kill(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    name = (args.get("name") or "").strip()
    prefix = (args.get("prefix") or "").strip()
    by = (args.get("by") or "coordinator").strip()
    force = bool(args.get("force"))
    if not name and not prefix:
        return _err("name or prefix is required")
    try:
        b = _board(args.get("root", ""), sid)
        if name:
            res = security_routing.kill_scoped(b, name, by=by, force=force)
            return json.dumps(res, indent=2)
        roster = b.load()["members"]
        targets = [n for n, m in sorted(roster.items()) if not m.get("killed") and n.startswith(prefix)]
        for t in targets:
            security_routing.assert_can_kill(b, t, by=by)
        results = [b.kill(t, force=force) for t in targets]
        return json.dumps({"prefix": prefix, "killed": results}, indent=2)
    except (ValueError, PermissionError, SystemExit) as exc:
        return _err(exc)


def handle_land(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    name = (args.get("name") or "").strip()
    strategy = (args.get("strategy") or "merge").strip()
    if not name:
        return _err("name is required")
    try:
        b = _board(args.get("root", ""), sid)
        return json.dumps(b.land_workspace(name, strategy=strategy), indent=2)
    except (ValueError, SystemExit) as exc:
        return _err(exc)


def handle_channel(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    op = (args.get("op") or "").strip()
    channel = (args.get("channel") or "").strip()
    topic = (args.get("topic") or "").strip()
    name = (args.get("name") or "").strip()
    try:
        b = _board(args.get("root", ""), sid, create=(op == "create"))
        if op == "create":
            if not channel:
                return _err("channel is required for create")
            return json.dumps(b.create_channel(channel, topic=topic), indent=2)
        if op == "list":
            chans = b.channels()
            roster = b.load()["members"]
            out = []
            for cname, meta in sorted(chans.items()):
                subs = sorted(n for n, m in roster.items() if cname in (m.get("channels") or []))
                out.append({"channel": cname, "topic": meta.get("topic", ""),
                            "archived": bool(meta.get("archived")), "subscribers": subs})
            return json.dumps({"channels": out}, indent=2)
        if op == "archive":
            if not channel:
                return _err("channel is required for archive")
            return json.dumps(b.archive_channel(channel), indent=2)
        if op in ("subscribe", "unsubscribe"):
            if not name or not channel:
                return _err(f"name and channel are required for {op}")
            return json.dumps(b.set_channels(name, [channel], op=op), indent=2)
        return _err(f"unknown channel op {op!r}")
    except (ValueError, SystemExit) as exc:
        return _err(exc)


def handle_model(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    name = (args.get("name") or "").strip()
    if not name:
        return _err("name is required")
    try:
        b = _board(args.get("root", ""), sid)
        res = security_routing.set_member_model(
            b,
            name,
            model=args.get("model"),
            runner=args.get("runner"),
        )
        return json.dumps(res, indent=2)
    except (ValueError, RuntimeError, SystemExit) as exc:
        return _err(exc)


def handle_title(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    title = args.get("title") or ""
    try:
        b = _board(args.get("root", ""), sid)
        return json.dumps(b.set_title(title), indent=2)
    except (ValueError, SystemExit) as exc:
        return _err(exc)


def handle_join(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    name = (args.get("name") or "").strip()
    channel = (args.get("channel") or "").strip()
    create = bool(args.get("create"))
    topic = (args.get("topic") or "").strip()
    try:
        b = _board(args.get("root", ""), sid)
        return json.dumps(b.join(name, channel, create=create, topic=topic), indent=2)
    except (ValueError, SystemExit) as exc:
        return _err(exc)


def handle_teamwork_init(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    try:
        b = _board_for_init(args.get("root", ""), sid)
        tw = teamwork.TeamworkBoard(b)
        res = tw.init_teamwork(
            goal=args.get("goal") or "",
            spec=args.get("spec") or "",
            milestones=args.get("milestones") or [],
            integrity=args.get("integrity"),
            repo=args.get("repo") or "",
            sentinel_model=args.get("sentinel_model") or "",
        )
        return json.dumps(res, indent=2)
    except (ValueError, SystemExit) as exc:
        return _err(exc)


def handle_teamwork_status(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    try:
        b = _board(args.get("root", ""), sid)
        return json.dumps(teamwork.TeamworkBoard(b).status(), indent=2)
    except (ValueError, SystemExit) as exc:
        return _err(exc)


def handle_teamwork_milestone(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    action = (args.get("action") or "").strip()
    mid = (args.get("milestone_id") or "").strip()
    try:
        b = _board(args.get("root", ""), sid)
        tw = teamwork.TeamworkBoard(b)
        if action == "start":
            res = tw.start_milestone(mid, base=(args.get("base") or "HEAD"))
        elif action == "spawn":
            res = tw.spawn_milestone_team(
                mid,
                args.get("workers") or [],
                base=(args.get("base") or "HEAD"),
            )
        elif action == "complete":
            res = tw.complete_milestone(
                mid,
                args.get("summary") or "",
                current_sha=(args.get("current_sha") or ""),
                force_kill=bool(args.get("force_kill")),
            )
        else:
            return _err(f"unknown teamwork_milestone action {action!r}")
        return json.dumps(res, indent=2)
    except (ValueError, SystemExit) as exc:
        return _err(exc)


def handle_teamwork_gate(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    action = (args.get("action") or "").strip()
    mid = (args.get("milestone_id") or "").strip()
    try:
        b = _board(args.get("root", ""), sid)
        tw = teamwork.TeamworkBoard(b)
        if action == "record":
            res = tw.record_gate_verdict(
                mid,
                role=(args.get("role") or ""),
                verdict=(args.get("verdict") or ""),
                sha=(args.get("sha") or ""),
                summary=(args.get("summary") or ""),
                evidence_log=(args.get("evidence_log") or ""),
            )
        elif action == "evaluate":
            res = tw.evaluate_gates(mid, current_sha=(args.get("sha") or ""))
        else:
            return _err(f"unknown teamwork_gate action {action!r}")
        return json.dumps(res, indent=2)
    except (ValueError, SystemExit) as exc:
        return _err(exc)


def handle_teamwork_run(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    try:
        b = _board(args.get("root", ""), sid)
        tw = teamwork.TeamworkBoard(b)
        res = tw.run_loop(
            args.get("cmd") or "",
            max_iterations=int(args.get("max_iterations") if args.get("max_iterations") is not None else 20),
            max_per_tick=int(
                args.get("max_per_tick")
                if args.get("max_per_tick") is not None
                else (args.get("max") if args.get("max") is not None else 3)
            ),
            poll_interval=float(args.get("poll_interval") or 0.0),
            timeout_seconds=float(
                args.get("timeout_seconds")
                if args.get("timeout_seconds") is not None
                else (args.get("timeout") or 0.0)
            ),
            backend=(args.get("backend") or "process"),
            stop_on_idle=bool(args.get("stop_on_idle", True)),
            dry_run=bool(args.get("dry_run", False)),
        )
        return json.dumps(res, indent=2)
    except (ValueError, SystemExit) as exc:
        return _err(exc)


def handle_boost_run(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    action = (args.get("action") or "").strip()
    run_id = (args.get("run_id") or "").strip()
    try:
        b = _board_for_init(args.get("root", ""), sid) if action == "start" else _board(args.get("root", ""), sid)
        br = boost.BoostRunner(b)
        if action == "start":
            res = br.start(
                run_id,
                args.get("problem") or "",
                test_cmd=(args.get("test_cmd") or ""),
                max_rounds=int(args.get("max_rounds") or 3),
                repo=(args.get("repo") or ""),
            )
        elif action == "submit":
            res = br.submit_attempt(run_id, args.get("sha") or "", summary=(args.get("summary") or ""))
        elif action == "break":
            res = br.record_break_result(
                run_id,
                args.get("verdict") or "",
                args.get("sha") or "",
                report=(args.get("report") or ""),
                evidence_log=(args.get("evidence_log") or ""),
            )
        elif action == "status":
            res = br.status(run_id)
        elif action == "run":
            res = br.run_loop(
                run_id,
                args.get("cmd") or "",
                max_iterations=int(args.get("max_iterations") if args.get("max_iterations") is not None else 20),
                max_per_tick=int(
                    args.get("max_per_tick")
                    if args.get("max_per_tick") is not None
                    else (args.get("max") if args.get("max") is not None else 1)
                ),
                poll_interval=float(args.get("poll_interval") or 0.0),
                timeout_seconds=float(
                    args.get("timeout_seconds")
                    if args.get("timeout_seconds") is not None
                    else (args.get("timeout") or 0.0)
                ),
                backend=(args.get("backend") or "process"),
                stop_on_idle=bool(args.get("stop_on_idle", True)),
                dry_run=bool(args.get("dry_run", False)),
            )
        else:
            return _err(f"unknown boost_run action {action!r}")
        return json.dumps(res, indent=2)
    except (ValueError, SystemExit) as exc:
        return _err(exc)


def handle_scope_interview(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    action = (args.get("action") or "").strip()
    try:
        b = _board_for_init(args.get("root", ""), sid)
        if action == "start":
            os.makedirs(b.root, exist_ok=True)
        sc = scoping.ScopingSession(b)
        if action == "start":
            res = sc.start(initial_goal=(args.get("goal") or ""))
        elif action == "answer":
            res = sc.answer(args.get("key") or "", args.get("value") or "")
        elif action == "compile":
            res = sc.compile_contract()
        elif action == "lock":
            res = sc.lock_into_teamwork(teamwork.TeamworkBoard(b), repo=(args.get("repo") or ""))
        else:
            return _err(f"unknown scope_interview action {action!r}")
        return json.dumps(res, indent=2)
    except (ValueError, SystemExit) as exc:
        return _err(exc)


def handle_boards(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    current, source = boards.resolve_root("", sid)
    rows = boards.list_boards(engine.Board)
    for row in rows:
        row["current"] = os.path.abspath(row["root"]) == current
    return json.dumps({"key": boards.session_key(sid), "current_root": current,
                       "source": source, "boards": rows}, indent=2)


def handle_init(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    root, source = boards.resolve_root(args.get("root", ""), sid)
    if source == "default":
        # No explicit root and no conversation identity: the shared default is
        # never the right answer for a CONVERSATION board, and silently making
        # one lets an unidentified caller write into another's board.
        return _err("no session identity in this context: pass root explicitly")
    b = engine.Board(root)
    existed = boards.has_board(root)
    b.init(args.get("title") or boards.default_title(sid))
    return json.dumps({"root": b.root, "key": os.path.basename(b.root),
                       "source": source, "created": not existed}, indent=2)


def handle_use(args: dict, **kw) -> str:
    sid = kw.get("session_id", "") or ""
    key = (args.get("key") or "").strip()
    if not key:
        # Unbind: go back to this conversation's own board. The schema promises
        # this ("use `root` empty to unbind") and there was no way to do it.
        if not boards.session_key(sid):
            return _err("no session identity: nothing to unbind")
        removed = boards.clear_sticky(boards.session_key(sid))
        return json.dumps({"bound": False, "unbound": removed,
                           "root": boards.resolve_root("", sid)[0]}, indent=2)
    if os.path.isabs(key) or key.startswith("~"):
        root = os.path.abspath(os.path.expanduser(key))
    else:
        root = boards.board_root_for(key)
    if not boards.has_board(root):
        return _err(f"no board at {root}: `swarm_boards` lists the ones that exist")
    try:
        boards.set_sticky(boards.session_key(sid), root)
    except ValueError as exc:
        return _err(exc)
    return json.dumps({"bound": True, "root": root, "key": os.path.basename(root)}, indent=2)


def handle_ui(args: dict, **kw) -> str:
    action = (args.get("action") or "start").strip().lower()
    host = (args.get("host") or dashboard.DEFAULT_HOST).strip() or dashboard.DEFAULT_HOST
    raw_port = args.get("port")
    root = (args.get("root") or "").strip()
    readonly = bool(args.get("readonly"))
    auth_token = args.get("auth_token") if "auth_token" in args else None
    profile = args.get("profile") if "profile" in args else None
    try:
        if action == "status":
            return json.dumps(dashboard.server_status(), indent=2)
        if action == "stop":
            return json.dumps(dashboard.stop_server(), indent=2)
        if action == "start":
            port = dashboard.DEFAULT_PORT if raw_port is None else int(raw_port)
            extra_roots = [root] if root else None
            return json.dumps(
                dashboard.start_server(
                    host=host,
                    port=port,
                    extra_roots=extra_roots,
                    readonly=readonly,
                    auth_token=auth_token,
                    profile=profile,
                ),
                indent=2,
            )
        return _err(f"unknown swarm_ui action {action!r}; use start, stop, or status")
    except (ValueError, RuntimeError, OSError, SystemExit) as exc:
        return _err(exc)


TOOLS = [
    (SWARM_STATUS, handle_status),
    (SWARM_READ, handle_read),
    (SWARM_POST, handle_post),
    (SWARM_TICK, handle_tick),
    (SWARM_CAPTURE, handle_capture),
    (SWARM_REVIEW, handle_review),
    (SWARM_BOARD_PANE, handle_board_pane),
    (SWARM_RECONCILE, handle_reconcile),
    (SWARM_ADD, handle_add),
    (SWARM_BOARDS, handle_boards),
    (SWARM_INIT, handle_init),
    (SWARM_USE, handle_use),
    (SWARM_KILL, handle_kill),
    (SWARM_LAND, handle_land),
    (SWARM_CHANNEL, handle_channel),
    (SWARM_MODEL, handle_model),
    (SWARM_TITLE, handle_title),
    (SWARM_JOIN, handle_join),
    (SWARM_UI, handle_ui),
    (TEAMWORK_INIT, handle_teamwork_init),
    (TEAMWORK_STATUS, handle_teamwork_status),
    (TEAMWORK_MILESTONE, handle_teamwork_milestone),
    (TEAMWORK_GATE, handle_teamwork_gate),
    (TEAMWORK_RUN, handle_teamwork_run),
    (BOOST_RUN, handle_boost_run),
    (SCOPE_INTERVIEW, handle_scope_interview),
]


def register_tools(ctx) -> None:
    for schema, handler in TOOLS:
        ctx.register_tool(name=schema["name"], toolset=TOOLSET, schema=schema,
                          handler=handler, emoji="🐝")
