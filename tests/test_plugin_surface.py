#!/usr/bin/env python3
"""Plugin surface — the tools, /swarm, and the human board view.

Registration is exercised through a stand-in ctx (the same objects Plugin Doctor
checks), and the handlers through real boards on disk. No inference: every
"worker" here is the stub.
"""
import json
import os
import shutil
import subprocess
import sys
import time
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
sys.path.insert(0, PKG)
sys.path.insert(0, os.path.dirname(PKG))

# This suite must never touch the board of the conversation running it: the
# gateway exports HERMES_SESSION_* into child shells, so an unisolated run
# writes its fake posts into a real thread's board. Point the swarm home at a
# scratch dir BEFORE importing the plugin, and hide the session identity.
_SWARM_HOME = tempfile.mkdtemp(prefix="swarm-surface-home-")
os.environ["HERMES_SWARM_HOME"] = _SWARM_HOME
os.environ.pop("HERMES_SWARM_ROOT", None)
for _var in ("HERMES_SESSION_PLATFORM", "HERMES_SESSION_THREAD_ID", "HERMES_SESSION_CHAT_ID",
             "HERMES_SESSION_ID", "HERMES_SESSION_CHAT_NAME"):
    os.environ.pop(_var, None)

import importlib.util  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "hermes_swarm", os.path.join(PKG, "__init__.py"),
    submodule_search_locations=[PKG])
plugin = importlib.util.module_from_spec(spec)
sys.modules["hermes_swarm"] = plugin
spec.loader.exec_module(plugin)

tools = plugin.tools
engine = plugin.engine

FAILS = []


def check(label, got, want):
    if got != want:
        FAILS.append(label)
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


class FakeCtx:
    """The registration surface Plugin Doctor also uses."""

    def __init__(self):
        self.tools = []
        self.commands = []
        self.cli = []
        self.config = {}

    def register_tool(self, **kw):
        self.tools.append(kw)

    def register_command(self, name, handler, description="", args_hint=""):
        self.commands.append({"name": name, "handler": handler,
                              "description": description, "args_hint": args_hint})

    def register_cli_command(self, name, help, setup_fn, handler_fn):
        self.cli.append({"name": name, "help": help,
                         "setup_fn": setup_fn, "handler_fn": handler_fn})

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def set_config(self, key, value):
        self.config[key] = value


print("plugin surface — registration")
ctx = FakeCtx()
plugin.register(ctx)
check("all swarm tools registered", sorted(t["name"] for t in ctx.tools),
      ["boost_run", "scope_interview", "swarm_add", "swarm_board_pane",
       "swarm_boards", "swarm_capture", "swarm_channel", "swarm_init",
       "swarm_join", "swarm_kill", "swarm_land", "swarm_model", "swarm_post",
       "swarm_read", "swarm_reconcile", "swarm_review", "swarm_status",
       "swarm_tick", "swarm_title", "swarm_ui", "swarm_use", "teamwork_gate",
       "teamwork_init", "teamwork_milestone", "teamwork_run",
       "teamwork_status"])
check("exactly 26 tools registered", len(ctx.tools), 26)
check("one toolset", {t["toolset"] for t in ctx.tools}, {"swarm"})
check("/shoal, /teamwork, /boost registered",
      [c["name"] for c in ctx.commands], ["shoal", "teamwork", "boost"])
_swarm_skill_md = os.path.join(PKG, "skills", "swarm", "SKILL.md")
check("skills/swarm/SKILL.md exists for /swarm <goal> prompt expansion",
      os.path.isfile(_swarm_skill_md) and "name: swarm" in open(_swarm_skill_md).read(), True)
check("hermes swarm, teamwork, boost registered",
      [c["name"] for c in ctx.cli], ["swarm", "teamwork", "boost"])

# Verify plugin.yaml lists match register(ctx) 100%
_yaml_lists = {}
_cur_key = None
with open(os.path.join(PKG, "plugin.yaml")) as _yf:
    for _line in _yf:
        _s = _line.rstrip("\n")
        if _s.startswith(("provides_tools:", "provides_commands:", "provides_cli_commands:")):
            _cur_key = _s.split(":", 1)[0]
            _yaml_lists[_cur_key] = []
        elif _cur_key and _s.startswith("  - "):
            _yaml_lists[_cur_key].append(_s[4:].strip())
        elif _s and not _s.startswith(" "):
            _cur_key = None
check("plugin.yaml provides_tools matches register(ctx)",
      sorted(_yaml_lists.get("provides_tools", [])),
      sorted(t["name"] for t in ctx.tools))
check("plugin.yaml provides_commands matches register(ctx)",
      sorted(_yaml_lists.get("provides_commands", [])),
      sorted(c["name"] for c in ctx.commands))
check("plugin.yaml provides_cli_commands matches register(ctx)",
      sorted(_yaml_lists.get("provides_cli_commands", [])),
      sorted(c["name"] for c in ctx.cli))
check("every tool has a schema name matching its registration",
      all(t["schema"]["name"] == t["name"] for t in ctx.tools), True)
check("every tool handler is callable", all(callable(t["handler"]) for t in ctx.tools), True)
check("tick requires a bounded max in its schema",
      "max" in tools.SWARM_TICK["parameters"]["properties"], True)
check("post requires text", tools.SWARM_POST["parameters"]["required"], ["text"])

print("plugin surface — status is the human board view")
tmp = tempfile.mkdtemp(prefix="swarmplug-")
try:
    b = engine.Board(tmp)
    b.init("plugin test")
    b.create_channel("alpha", "area")
    b.add("w1", "do the thing", channels=["alpha"])
    b.add("verifier", "check the thing")
    b.set_cursor("w1", b.head())
    b.set_cursor("verifier", b.head())
    b.post("coordinator", "@w1 start on ticket A", channel="alpha")

    st = json.loads(tools.handle_status({"root": tmp}))
    check("status names the board", st["title"], "plugin test")
    check("status lists channels", st["channels"], ["alpha"])
    by_name = {m["name"]: m for m in st["members"]}
    check("status reports both members", sorted(by_name), ["verifier", "w1"])
    check("status shows pending work for w1", by_name["w1"]["wake_pending"], 1)
    check("status shows verifier parked", by_name["verifier"]["wake_pending"], 0)
    check("status shows channels per member", by_name["w1"]["channels"], ["alpha"])
    check("status reports no session before a pane exists", by_name["w1"]["session"], "")

    print("plugin surface — reconcile is reachable from a tool")
    rec_home = tempfile.mkdtemp(prefix="swarm-rec-")
    old_home = os.environ.get("HERMES_SWARM_HOME")
    os.environ["HERMES_SWARM_HOME"] = rec_home
    os.environ["HERMES_SESSION_PLATFORM"] = "discord"
    os.environ["HERMES_SESSION_THREAD_ID"] = "rec-thread"
    try:
        rb = tools._board("", create=True)
        tools.handle_add({"name": "w9", "brief": "own the thing"})
        rb.patch_member("w9", state="working")     # simulate an interrupted tick
        notyet = json.loads(tools.handle_reconcile({"name": "w9"}))
        check("reconcile releases a working member", notyet["reconciled"], True)
        check("reconcile leaves the member waiting",
              rb.load()["members"]["w9"]["state"], "waiting")
        check("reconcile without advance does not move the cursor",
              notyet["advanced_to"], None)
        rb.patch_member("w9", state="working")
        adv = json.loads(tools.handle_reconcile({"name": "w9", "advance": True}))
        check("reconcile --advance moves the cursor to head",
              adv["advanced_to"], rb.head())
        again = json.loads(tools.handle_reconcile({"name": "w9"}))
        check("reconcile on a parked member is a no-op", again["reconciled"], False)
        check("reconcile of an unknown member errors",
              "error" in json.loads(tools.handle_reconcile({"name": "nobody"})), True)
    finally:
        if old_home is None:
            os.environ.pop("HERMES_SWARM_HOME", None)
        else:
            os.environ["HERMES_SWARM_HOME"] = old_home
        for var in ("HERMES_SESSION_PLATFORM", "HERMES_SESSION_THREAD_ID"):
            os.environ.pop(var, None)
        shutil.rmtree(rec_home, ignore_errors=True)

    print("plugin surface — a post that wakes nobody says so")
    fresh_home = tempfile.mkdtemp(prefix="swarm-warn-")
    old_home = os.environ.get("HERMES_SWARM_HOME")
    os.environ["HERMES_SWARM_HOME"] = fresh_home
    os.environ["HERMES_SESSION_PLATFORM"] = "discord"
    os.environ["HERMES_SESSION_THREAD_ID"] = "warn-thread"
    try:
        fresh = tools._board("", create=True)
        warn = json.loads(tools.handle_post({"text": "@ghost do the thing"}))
        check("post to a nonexistent member still records", isinstance(warn["seq"], int), True)
        check("post to a nonexistent member carries a warning",
              "no member named ghost" in warn.get("warning", ""), True)
        check("post reports who it actually woke", warn["woken"], [])
        added = json.loads(tools.handle_add({"name": "w1", "brief": "own the parser"}))
        check("swarm_add creates the member", added["members"], ["w1"])
        fresh.set_cursor("w1", fresh.head())
        real = json.loads(tools.handle_post({"text": "@w1 real ticket"}))
        check("post to a real member reports it woke it", real["woken"], ["w1"])
        check("no warning when the post wakes someone", "warning" not in real, True)
        dup = json.loads(tools.handle_add({"name": "w1", "brief": "again"}))
        check("adding a duplicate member is refused", "error" in dup, True)
        check("an invalid member name is refused",
              "error" in json.loads(tools.handle_add({"name": "Bad Name", "brief": "x"})), True)

        print("plugin surface — use binds and unbinds")
        bound = json.loads(tools.handle_use({"key": os.path.basename(fresh.root)}))
        check("use binds by key", bound["bound"], True)
        check("use reports the root", bound["root"], fresh.root)
        unb = json.loads(tools.handle_use({"key": ""}))
        check("an empty key unbinds", unb["bound"], False)
        check("after unbinding we are back on our own board",
              tools._root(""), fresh.root)
    finally:
        if old_home is None:
            os.environ.pop("HERMES_SWARM_HOME", None)
        else:
            os.environ["HERMES_SWARM_HOME"] = old_home
        for var in ("HERMES_SESSION_PLATFORM", "HERMES_SESSION_THREAD_ID"):
            os.environ.pop(var, None)
        shutil.rmtree(fresh_home, ignore_errors=True)

    print("plugin surface — read respects a member's view")
    coordinator_view = json.loads(tools.handle_read({"root": tmp}))
    verifier_view = json.loads(tools.handle_read({"root": tmp, "as_agent": "verifier"}))
    check("coordinator sees channel traffic",
          any(p["channel"] == "alpha" for p in coordinator_view), True)
    check("verifier does not see alpha chatter",
          all(p["channel"] != "alpha" or p["text"].startswith("@verifier")
              for p in verifier_view), True)
    limited = json.loads(tools.handle_read({"root": tmp, "limit": 1}))
    check("limit returns the tail", len(limited), 1)

    print("plugin surface — post wakes the named member")
    before = json.loads(tools.handle_post({"root": tmp, "text": "@verifier check A"}))
    check("post returns its seq", isinstance(before["seq"], int), True)
    check("post wakes the verifier", len(b.waking_messages("verifier")), 1)
    check("empty post refused", "error" in json.loads(tools.handle_post({"root": tmp, "text": "  "})), True)
    refusal = json.loads(tools.handle_post({"root": tmp, "text": "@#main hello"}))
    check("@#main refused at post time", "error" in refusal, True)
    check("refusal tells the user to use @all", "@all" in refusal["error"], True)

    print("plugin surface — tick is bounded and reports what started")
    cmd = f"bash {os.path.join(HERE, 'stub_worker.sh')} --name {{name}} --prompt {{prompt}} --root {{root}} --mode star"
    dry = json.loads(tools.handle_tick({"root": tmp, "max": 1, "cmd": cmd, "dry_run": True}))
    check("dry run starts nothing", dry["dry_run"], True)
    check("dry run lists candidates", set(dry["would_start"]) <= {"w1", "verifier"}, True)
    check("dry run changed no state",
          all(m["state"] == "waiting" for m in b.load()["members"].values()), True)
    ran = json.loads(tools.handle_tick({"root": tmp, "max": 1, "cmd": cmd}))
    check("tick started exactly one worker", len(ran), 1)
    check("tick reports a return code", ran[0].get("rc"), 0)
    check("tick leaves the rest parked",
          sum(len(b.waking_messages(n)) for n in ("w1", "verifier")), 1)
    none_left = json.loads(tools.handle_tick({"root": tmp, "max": 1, "cmd": cmd,
                                              "dry_run": True}))["ready"]
    check("dry run after the tick still lists the remaining worker",
          set(none_left) <= {"w1", "verifier"}, True)
    bad = json.loads(tools.handle_tick({"root": tmp, "max": 1, "cmd": ""}))
    check("tick refuses an empty command", "error" in bad, True)

    print("plugin surface — capture shows a real turn")
    cap = tools.handle_capture({"root": tmp, "name": "w1"})
    check("capture names the member's run", "stub w1 ran" in cap, True)
    check("capture of an unknown member errors",
          "error" in tools.handle_capture({"root": tmp, "name": "nobody"}), True)
    # `name` is interpolated into a filesystem path, so it must be validated
    # against the roster. The escape must be demonstrated against a file that
    # ACTUALLY EXISTS outside members/, or the check passes merely because the
    # path is missing and proves nothing.
    escape_dir = os.path.join(tmp, "outside")
    os.makedirs(escape_dir, exist_ok=True)
    with open(os.path.join(escape_dir, "turn.log"), "w") as f:
        f.write("PRIVATE-NOT-A-MEMBER\n")
    out = tools.handle_capture({"root": tmp, "name": "../outside"})
    check("capture refuses a traversal that would read a real file",
          "error" in out, True)
    check("and never returns that file's content", "PRIVATE-NOT-A-MEMBER" in out, False)
    for bad in ("../outside", "../outside/turn", "../../etc/passwd", "w1/../../w1"):
        out = tools.handle_capture({"root": tmp, "name": bad})
        check(f"capture refuses the traversal name {bad!r}", "error" in out, True)

    print("plugin surface — swarm_review sandboxes the live plugin read-only")
    import shutil as _sh
    import subprocess as _sp
    # Either backend is acceptable: bwrap (a mount namespace) or landlock (the
    # kernel LSM, zero installs). Require SOME backend, and require that whichever
    # backend is chosen actually blocks the write.
    _ll = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "landlock_ro.py")
    check("a sandbox backend exists (bwrap or landlock)",
          bool(_sh.which("bwrap")) or os.path.exists(_ll), True)
    if _sh.which("bwrap") or os.path.exists(_ll):
        snap = json.loads(tools.handle_review({"action": "snapshot", "label": "sandbox-t",
                                               "root": tmp}))
        check("review snapshot succeeds", snap["rc"], 0)
        # Inside the sandbox the LIVE plugin must be unwritable. This is the whole
        # point: a prompt rule is not isolation, the mount is.
        # Target a file that EXISTS in the copy and assert the reason: pointing at a
        # missing path yields "No such file", so `echo BLOCKED` would pass even with
        # no sandbox at all (caught by mutation-testing this very check).
        live_engine = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "engine.py"))
        probe = json.loads(tools.handle_review({
            "action": "run", "label": "sandbox-t", "root": tmp,
            "command": f"echo tampered >> {live_engine} && echo WROTE || echo BLOCKED"}))
        check("the live plugin cannot be written from the sandbox",
              "WROTE" in probe["output"], False)
        # The refusal must come from the kernel, not from a missing file. bwrap
        # reports "Read-only file system"; landlock reports "Permission denied".
        # Both are refusals; "No such file or directory" is NOT.
        #
        # Probe a path that is guaranteed to exist INSIDE the sandbox regardless
        # of where the plugin lives. bwrap replaces `/tmp` with a tmpfs, so a
        # plugin checked out under /tmp is invisible in there and the probe would
        # report "No such file" -- which would also pass if no sandbox existed at
        # all. /etc/hostname exists everywhere, is outside the snapshot, and is
        # still denied by both backends.
        blob = probe["output"] + probe["stderr"]
        # When the plugin itself lives under /tmp, bwrap's tmpfs makes it
        # invisible inside the sandbox: the probe reports "Directory nonexistent"
        # before any permission check happens. That proves nothing either way, so
        # the authoritative refusal check below uses a path that exists in every
        # namespace. (Real deployments keep the plugin under $HOME.)
        live_visible = ("No such file" not in blob) and ("Directory nonexistent" not in blob)
        if live_visible:
            check("and the kernel refuses it, not a missing path",
                  ("Read-only file system" in blob) or ("Permission denied" in blob), True)
        else:
            print("  --   live plugin is under a path the sandbox hides; using the /etc probe")
        # Location-independent: /etc/hostname exists inside the sandbox, is not the
        # snapshot, and both backends deny the write with a kernel error. Unlike a
        # missing path, "Read-only file system"/"Permission denied" here cannot be
        # produced without an actual sandbox.
        inv2 = json.loads(tools.handle_review({
            "action": "run", "label": "sandbox-t", "root": tmp,
            "command": "echo tampered >> /etc/hostname && echo WROTE || echo BLOCKED"}))
        blob2 = inv2["output"] + inv2["stderr"]
        check("a path outside the snapshot is refused by the kernel",
              ("Read-only file system" in blob2) or ("Permission denied" in blob2), True)
        check("and that probe wrote nothing", "WROTE" in inv2["output"], False)
    else:
        print("  --   bwrap not installed: sandbox checks skipped")

    print("plugin surface — missing board is an error, not a crash")
    gone = os.path.join(tmp, "no-board")
    check("status on a missing board errors",
          "error" in json.loads(tools.handle_status({"root": gone})), True)
    check("read on a missing board errors",
          "error" in json.loads(tools.handle_read({"root": gone})), True)

    print("plugin surface — the human board pane")
    import tmuxrun as _tm
    if _tm.has_tmux():
        info = json.loads(tools.handle_board_pane({"root": tmp}))
        board_session = info["session"]
        try:
            check("board pane names itself after the board", board_session.startswith("swarm-"), True)
            check("board pane is attachable", board_session in info["attach"], True)
            check("read-only attach offered", "-r" in info["attach_read_only"], True)
            check("board pane exists", _tm.session_exists(board_session), True)
            frame = ""
            for _ in range(40):          # the pane draws on its first iteration
                frame = subprocess.run(["tmux", "capture-pane", "-p", "-t", board_session],
                                       capture_output=True, text=True).stdout
                if "plugin test" in frame:
                    break
                time.sleep(0.25)
            check("board pane renders the title", "plugin test" in frame, True)
            check("board pane lists members", "w1" in frame and "verifier" in frame, True)
            again = json.loads(tools.handle_board_pane({"root": tmp}))
            check("board pane is reused, not duplicated", again["session"], board_session)
            subprocess.run(["tmux", "kill-session", "-t", board_session], capture_output=True)
        finally:
            _tm.subprocess.run(["tmux", "kill-session", "-t", board_session],
                               capture_output=True)
    else:
        print("  skip tmux board pane (tmux not installed)")

    print("plugin surface — /swarm dispatch")
    check("/swarm help lists commands", "status" in plugin._slash("help"), True)
    check("/swarm status works", "plugin test" in plugin._slash(f"status {tmp}"), True)
    check("/swarm unknown command explains itself",
          "unknown" in plugin._slash("nope"), True)
    attached = plugin._slash("attach w1")
    check("/swarm attach explains the missing pane", "no pane" in attached, True)
    posted = plugin._slash(f"post --text @w1 hello again")
    check("/swarm post writes to the default board or errors clearly",
          ("seq" in posted) or ("no swarm board" in posted), True)

    print("plugin surface — title, join, fork, and read_board{status: true}")
    import argparse as _ap
    import contextlib as _cl
    import io as _io

    # swarm_title
    titled = json.loads(tools.handle_title({"root": tmp, "title": "renamed board"}))
    check("swarm_title updates title", titled["title"], "renamed board")
    check("swarm_title returns root", titled["root"], b.root)
    check("swarm_status sees updated title",
          json.loads(tools.handle_status({"root": tmp}))["title"], "renamed board")
    check("swarm_title rejects whitespace title",
          "error" in json.loads(tools.handle_title({"root": tmp, "title": "   "})), True)

    # swarm_join
    joined_existing = json.loads(tools.handle_join({"root": tmp, "name": "verifier", "channel": "alpha"}))
    check("swarm_join subscribes to existing channel", joined_existing["created"], False)
    check("swarm_join returns updated channels", "alpha" in joined_existing["channels"], True)
    joined_new = json.loads(tools.handle_join({
        "root": tmp, "name": "verifier", "channel": "beta", "create": True, "topic": "Beta area",
    }))
    check("swarm_join creates new channel when create=True", joined_new["created"], True)
    check("swarm_join adds newly created channel", "beta" in joined_new["channels"], True)
    check("swarm_join refuses missing channel without create",
          "error" in json.loads(tools.handle_join({"root": tmp, "name": "verifier", "channel": "nope"})), True)
    check("swarm_join refuses unknown member",
          "error" in json.loads(tools.handle_join({"root": tmp, "name": "ghost", "channel": "beta"})), True)

    # swarm_add(fork=...)
    forked = json.loads(tools.handle_add({
        "root": tmp, "name": "w1-fork", "brief": "continue w1 work", "fork": "w1",
    }))
    check("swarm_add(fork=w1) creates forked member", "w1-fork" in forked["members"], True)
    st_after_fork = json.loads(tools.handle_status({"root": tmp}))
    st_by_name = {m["name"]: m for m in st_after_fork["members"]}
    check("swarm_status surfaces forked_from on forked member", st_by_name["w1-fork"]["forked_from"], "w1")
    check("swarm_status surfaces empty forked_from on unforked member", st_by_name["w1"]["forked_from"], "")
    check("swarm_add(fork=w1) inherits source channels", "alpha" in st_by_name["w1-fork"]["channels"], True)
    check("swarm_add(fork=w1) writes fork_context.md",
          os.path.exists(os.path.join(b.member_dir("w1-fork"), "fork_context.md")), True)
    cfork = json.loads(tools.handle_add({
        "root": tmp, "name": "coord-fork", "brief": "branch from coordinator", "fork": "coordinator",
    }))
    check("swarm_add(fork=coordinator) succeeds", "coord-fork" in cfork["members"], True)
    check("swarm_add(fork=unknown) errors",
          "error" in json.loads(tools.handle_add({"root": tmp, "name": "bad-f", "brief": "x", "fork": "nobody"})),
          True)

    # swarm_read(status=True)
    rs_all = json.loads(tools.handle_read({"root": tmp, "status": True}))
    check("swarm_read(status=True) returns title", rs_all["title"], "renamed board")
    check("swarm_read(status=True) includes idle summary", isinstance(rs_all.get("idle"), dict), True)
    check("swarm_read(status=True) lists all members",
          sorted(m["name"] for m in rs_all["members"]),
          ["coord-fork", "verifier", "w1", "w1-fork"])
    rs_one = json.loads(tools.handle_read({"root": tmp, "status": True, "as_agent": "w1-fork"}))
    check("swarm_read(status=True, as_agent) filters to one member",
          [m["name"] for m in rs_one["members"]], ["w1-fork"])
    check("swarm_read(status=True) includes forked_from", rs_one["members"][0]["forked_from"], "w1")
    check("swarm_read(status=True) errors on unknown as_agent",
          "error" in json.loads(tools.handle_read({"root": tmp, "status": True, "as_agent": "nobody"})), True)

    # /swarm title, /swarm join, /swarm read --status, /swarm add --fork
    sl_title = json.loads(plugin._slash(f"title {tmp} --title slash board title"))
    check("/swarm title updates board title", sl_title["title"], "slash board title")
    sl_join = json.loads(plugin._slash(f"join {tmp} --name w1 --channel gamma --create --topic Gamma stream"))
    check("/swarm join creates and joins channel", (sl_join["channel"], sl_join["created"]), ("gamma", True))
    sl_read = json.loads(plugin._slash(f"read {tmp} --status --as w1"))
    check("/swarm read --status returns filtered status",
          [m["name"] for m in sl_read["members"]], ["w1"])
    check("/swarm read --status reflects joined channel", "gamma" in sl_read["members"][0]["channels"], True)
    sl_add = plugin._slash(f"add {tmp} --name w1-sf --brief forked via slash --fork w1")
    check("/swarm add --fork succeeds", "added w1-sf" in sl_add, True)
    check("/swarm add --fork records forked_from",
          b.load()["members"]["w1-sf"].get("forked_from"), "w1")

    # CLI _cli_setup / _cli for title, join, read --status, add --fork
    def _run_cli(argv):
        p = _ap.ArgumentParser()
        plugin._cli_setup(p)
        ns = p.parse_args(argv)
        buf = _io.StringIO()
        with _cl.redirect_stdout(buf):
            rc = plugin._cli(ns)
        return rc, json.loads(buf.getvalue())

    rc, cli_title = _run_cli(["--root", tmp, "title", "--title", "cli board title"])
    check("cli title succeeds", (rc, cli_title["title"]), (0, "cli board title"))
    rc, cli_join = _run_cli(["--root", tmp, "join", "--name", "w1", "--channel", "delta", "--create", "--topic", "Delta"])
    check("cli join creates and joins", (rc, cli_join["channel"], cli_join["created"]), (0, "delta", True))
    rc, cli_rstat = _run_cli(["--root", tmp, "read", "--status", "--as", "w1"])
    check("cli read --status filters member", (rc, [m["name"] for m in cli_rstat["members"]]), (0, ["w1"]))
    rc, cli_add = _run_cli(["--root", tmp, "add", "--name", "w1-cf", "--brief", "cli fork", "--fork", "w1"])
    check("cli add --fork succeeds", (rc, cli_add["added"]), (0, "w1-cf"))
    check("cli add --fork records forked_from", b.load()["members"]["w1-cf"].get("forked_from"), "w1")

    print("plugin surface — resume & reset_session across tool, /swarm, and CLI")
    # Schema checks
    check("SWARM_ADD schema has resume boolean default False",
          (tools.SWARM_ADD["parameters"]["properties"].get("resume", {}).get("type"),
           tools.SWARM_ADD["parameters"]["properties"].get("resume", {}).get("default")),
          ("boolean", False))
    check("SWARM_RECONCILE schema has reset_session boolean default False",
          (tools.SWARM_RECONCILE["parameters"]["properties"].get("reset_session", {}).get("type"),
           tools.SWARM_RECONCILE["parameters"]["properties"].get("reset_session", {}).get("default")),
          ("boolean", False))

    # Tool: swarm_add resume default False vs resume=True
    tools.handle_add({"root": tmp, "name": "cold-t", "brief": "cold tool worker"})
    check("swarm_add defaults resume to False",
          b.load()["members"]["cold-t"].get("resume"), False)
    tools.handle_add({"root": tmp, "name": "warm-t", "brief": "warm tool worker", "resume": True})
    check("swarm_add{resume: true} persists resume=True",
          b.load()["members"]["warm-t"].get("resume"), True)

    # Tool: swarm_reconcile{reset_session: true} clears last_session_id across states
    b.patch_member("warm-t", state="working", last_session_id="sess-tool-1")
    rec_keep = json.loads(tools.handle_reconcile({"root": tmp, "name": "warm-t"}))
    check("swarm_reconcile without reset_session preserves last_session_id",
          (rec_keep["reconciled"], rec_keep.get("session_reset"), b.load()["members"]["warm-t"].get("last_session_id")),
          (True, False, "sess-tool-1"))

    b.patch_member("warm-t", state="working", last_session_id="sess-tool-2")
    rec_work = json.loads(tools.handle_reconcile({"root": tmp, "name": "warm-t", "reset_session": True}))
    check("swarm_reconcile{reset_session: true} on working releases and clears last_session_id",
          (rec_work["reconciled"], rec_work.get("session_reset"),
           b.load()["members"]["warm-t"]["state"], b.load()["members"]["warm-t"].get("last_session_id")),
          (True, True, "waiting", ""))

    b.patch_member("warm-t", state="paused", last_session_id="sess-tool-3")
    rec_paused = json.loads(tools.handle_reconcile({"root": tmp, "name": "warm-t", "reset_session": True}))
    check("swarm_reconcile{reset_session: true} on paused releases and clears last_session_id",
          (rec_paused["reconciled"], rec_paused.get("session_reset"),
           b.load()["members"]["warm-t"]["state"], b.load()["members"]["warm-t"].get("last_session_id")),
          (True, True, "waiting", ""))

    b.patch_member("warm-t", state="waiting", last_session_id="sess-tool-4")
    rec_wait = json.loads(tools.handle_reconcile({"root": tmp, "name": "warm-t", "reset_session": True}))
    check("swarm_reconcile{reset_session: true} on waiting clears last_session_id",
          (rec_wait["reconciled"], rec_wait.get("session_reset"),
           b.load()["members"]["warm-t"].get("last_session_id")),
          (False, True, ""))

    # Slash: /swarm add --resume and /swarm reconcile --reset-session
    check("/swarm help lists --resume and reconcile --reset-session",
          ("--resume" in plugin._slash("help")) and ("--reset-session" in plugin._slash("help")), True)
    sl_cold = plugin._slash(f"add {tmp} --name cold-sl --brief cold slash worker")
    check("/swarm add without --resume persists resume=False",
          ("added cold-sl" in sl_cold, b.load()["members"]["cold-sl"].get("resume")), (True, False))
    sl_warm = plugin._slash(f"add {tmp} --name warm-sl --brief warm slash worker --resume")
    check("/swarm add --resume persists resume=True",
          ("added warm-sl" in sl_warm, b.load()["members"]["warm-sl"].get("resume")), (True, True))
    b.patch_member("warm-sl", state="working", last_session_id="sess-slash-1")
    sl_rec = json.loads(plugin._slash(f"reconcile {tmp} --name warm-sl --reset-session"))
    check("/swarm reconcile --reset-session releases and clears last_session_id",
          (sl_rec["reconciled"], sl_rec.get("session_reset"),
           b.load()["members"]["warm-sl"]["state"], b.load()["members"]["warm-sl"].get("last_session_id")),
          (True, True, "waiting", ""))
    b.patch_member("warm-sl", state="waiting", last_session_id="sess-slash-2")
    sl_rec_pos = json.loads(plugin._slash(f"reconcile {tmp} warm-sl --reset-session"))
    check("/swarm reconcile positional name --reset-session clears last_session_id",
          (sl_rec_pos.get("session_reset"), b.load()["members"]["warm-sl"].get("last_session_id")),
          (True, ""))

    # CLI: hermes swarm add --resume and hermes swarm reconcile --reset-session
    rc, cli_cold = _run_cli(["--root", tmp, "add", "--name", "cold-cli", "--brief", "cold cli worker"])
    check("cli add without --resume persists resume=False",
          (rc, cli_cold["resume"], b.load()["members"]["cold-cli"].get("resume")), (0, False, False))
    rc, cli_warm = _run_cli(["--root", tmp, "add", "--name", "warm-cli", "--brief", "warm cli worker", "--resume"])
    check("cli add --resume persists resume=True",
          (rc, cli_warm["resume"], b.load()["members"]["warm-cli"].get("resume")), (0, True, True))
    b.patch_member("warm-cli", state="working", last_session_id="sess-cli-1")
    rc, cli_rec = _run_cli(["--root", tmp, "reconcile", "--name", "warm-cli", "--reset-session"])
    check("cli reconcile --reset-session releases and clears last_session_id",
          (rc, cli_rec["reconciled"], cli_rec.get("session_reset"),
           b.load()["members"]["warm-cli"]["state"], b.load()["members"]["warm-cli"].get("last_session_id")),
          (0, True, True, "waiting", ""))

    # session_only (--session-only) across tool, /shoal, and CLI, plus CLI error exit code
    check("SWARM_RECONCILE schema has session_only boolean default False",
          (tools.SWARM_RECONCILE["parameters"]["properties"].get("session_only", {}).get("type"),
           tools.SWARM_RECONCILE["parameters"]["properties"].get("session_only", {}).get("default")),
          ("boolean", False))
    check("/shoal help lists reconcile --session-only",
          "--session-only" in plugin._slash("help"), True)

    # Tool: session_only refuses working member without force, succeeds with force without touching state
    b.patch_member("warm-t", state="working", last_session_id="sess-busy")
    rec_busy = json.loads(tools.handle_reconcile({"root": tmp, "name": "warm-t", "session_only": True}))
    check("swarm_reconcile{session_only: true} refuses working member without force",
          (rec_busy.get("reconciled"), rec_busy.get("session_reset"), rec_busy.get("busy"),
           b.load()["members"]["warm-t"]["state"], b.load()["members"]["warm-t"].get("last_session_id")),
          (False, False, True, "working", "sess-busy"))
    rec_force = json.loads(tools.handle_reconcile({"root": tmp, "name": "warm-t", "session_only": True, "force": True}))
    check("swarm_reconcile{session_only: true, force: true} clears session only",
          (rec_force.get("reconciled"), rec_force.get("session_reset"), rec_force.get("state"),
           b.load()["members"]["warm-t"]["state"], b.load()["members"]["warm-t"].get("last_session_id")),
          (False, True, "working", "working", ""))

    # Quota-paused member stays paused with fail_streak/retry metadata/cursor intact across tool, /shoal, CLI
    cursor_before = b.cursor("warm-t")
    b.patch_member("warm-t", state="paused", fail_streak=3, fail_at=1000, fail_seq=7,
                   retry_after=2000, last_fail_kind="quota", last_session_id="sess-q")
    rec_so_tool = json.loads(tools.handle_reconcile({"root": tmp, "name": "warm-t", "session_only": True}))
    m_after_tool = b.load()["members"]["warm-t"]
    check("swarm_reconcile{session_only: true} keeps quota-paused member paused and resets session",
          (rec_so_tool, m_after_tool["state"], m_after_tool["fail_streak"], m_after_tool["fail_at"],
           m_after_tool["fail_seq"], m_after_tool["retry_after"], m_after_tool["last_fail_kind"],
           m_after_tool.get("last_session_id"), b.cursor("warm-t")),
          ({"name": "warm-t", "state": "paused", "reconciled": False, "session_reset": True},
           "paused", 3, 1000, 7, 2000, "quota", "", cursor_before))

    b.patch_member("warm-t", state="paused", fail_streak=3, fail_at=1000, fail_seq=7,
                   retry_after=2000, last_fail_kind="quota", last_session_id="sess-q")
    rec_so_slash = json.loads(plugin._slash(f"reconcile {tmp} --name warm-t --session-only"))
    m_after_slash = b.load()["members"]["warm-t"]
    check("/shoal reconcile --session-only keeps quota-paused member paused and resets session",
          (rec_so_slash, m_after_slash["state"], m_after_slash["fail_streak"],
           m_after_slash["last_fail_kind"], m_after_slash.get("last_session_id"), b.cursor("warm-t")),
          ({"name": "warm-t", "state": "paused", "reconciled": False, "session_reset": True},
           "paused", 3, "quota", "", cursor_before))

    b.patch_member("warm-t", state="paused", fail_streak=3, fail_at=1000, fail_seq=7,
                   retry_after=2000, last_fail_kind="quota", last_session_id="sess-q")
    rc, rec_so_cli = _run_cli(["--root", tmp, "reconcile", "--name", "warm-t", "--session-only"])
    m_after_cli = b.load()["members"]["warm-t"]
    check("cli reconcile --session-only keeps quota-paused member paused and resets session",
          (rc, rec_so_cli, m_after_cli["state"], m_after_cli["fail_streak"],
           m_after_cli["last_fail_kind"], m_after_cli.get("last_session_id"), b.cursor("warm-t")),
          (0, {"name": "warm-t", "state": "paused", "reconciled": False, "session_reset": True},
           "paused", 3, "quota", "", cursor_before))

    # reconcile --reset-session (without --session-only) still un-pauses + resets
    b.patch_member("warm-t", state="paused", fail_streak=3, fail_at=1000, fail_seq=7,
                   retry_after=2000, last_fail_kind="quota", last_session_id="sess-q")
    rc, rec_unpause_cli = _run_cli(["--root", tmp, "reconcile", "--name", "warm-t", "--reset-session"])
    m_after_unpause = b.load()["members"]["warm-t"]
    check("cli reconcile --reset-session without --session-only still un-pauses and resets",
          (rc, rec_unpause_cli["reconciled"], rec_unpause_cli["session_reset"],
           m_after_unpause["state"], m_after_unpause["fail_streak"], m_after_unpause.get("last_session_id")),
          (0, True, True, "waiting", 0, ""))

    # CLI reconcile error returns exit code 1
    rc_err, cli_rec_err = _run_cli(["--root", tmp, "reconcile", "--name", "nosuch"])
    check("cli reconcile --name nosuch exits with code 1 and prints error",
          (rc_err, "error" in cli_rec_err), (1, True))

    print("plugin surface — swarm_ui, /swarm ui, and cli ui status")
    ui_st = json.loads(tools.handle_ui({"action": "status"}))
    check("swarm_ui status reports running bool", isinstance(ui_st.get("running"), bool), True)
    check("swarm_ui status reports not running in fresh home", ui_st.get("running"), False)
    ui_bad = json.loads(tools.handle_ui({"action": "bogus"}))
    check("swarm_ui rejects unknown action", "error" in ui_bad, True)
    sl_ui = json.loads(plugin._slash("ui status"))
    check("/swarm ui status returns running=False in fresh home", sl_ui.get("running"), False)
    sl_ui_flag = json.loads(plugin._slash("ui --status"))
    check("/swarm ui --status works too", sl_ui_flag.get("running"), False)
    check("/swarm help lists ui", "ui [start|stop|status]" in plugin._slash("help"), True)
    rc, cli_ui = _run_cli(["ui", "--status"])
    check("cli ui --status succeeds", (rc, cli_ui.get("running")), (0, False))

    print("plugin surface — teamwork, boost, scoping, security & Landlock RO worker")
    tw_tmp = tempfile.mkdtemp(prefix="swarm-tw-surf-")
    try:
        sc0 = json.loads(tools.handle_scope_interview({"root": tw_tmp, "action": "start", "goal": "Ship v2"}))
        check("scope_interview starts", sc0["status"], "interviewing")
        tools.handle_scope_interview({"root": tw_tmp, "action": "answer", "key": "constraints", "value": "No regressions"})
        tools.handle_scope_interview({"root": tw_tmp, "action": "answer", "key": "required_commands", "value": "pytest -q"})
        tools.handle_scope_interview({"root": tw_tmp, "action": "answer", "key": "forbidden_shortcuts", "value": ""})
        tools.handle_scope_interview({"root": tw_tmp, "action": "answer", "key": "milestones", "value": "M1 | Tests pass"})
        locked = json.loads(tools.handle_scope_interview({"root": tw_tmp, "action": "lock"}))
        check("scope_interview locks into teamwork", locked["locked"], True)

        tw_st = json.loads(tools.handle_teamwork_status({"root": tw_tmp}))
        check("teamwork_status sees goal", tw_st["goal"], "Ship v2")
        check("/teamwork help lists commands", "status" in plugin._slash_teamwork("help"), True)
        check("/teamwork help lists run", "run --cmd" in plugin._slash_teamwork("help"), True)
        check("/boost help lists commands", "start" in plugin._slash_boost("help"), True)
        check("/boost help lists run", "run RUN_ID --cmd" in plugin._slash_boost("help"), True)

        m1_start = json.loads(tools.handle_teamwork_milestone({"root": tw_tmp, "action": "start", "milestone_id": "m1"}))
        check("teamwork_milestone starts m1", m1_start["orchestrator"], "orch-m1")

        # Verify /teamwork run and hermes teamwork run CLI parsing + bounded execution
        def _run_tw_cli(argv):
            p = _ap.ArgumentParser()
            plugin._cli_teamwork_setup(p)
            ns = p.parse_args(argv)
            buf = _io.StringIO()
            with _cl.redirect_stdout(buf):
                rc = plugin._cli_teamwork(ns)
            return rc, json.loads(buf.getvalue())

        def _run_boost_cli(argv):
            p = _ap.ArgumentParser()
            plugin._cli_boost_setup(p)
            ns = p.parse_args(argv)
            buf = _io.StringIO()
            with _cl.redirect_stdout(buf):
                rc = plugin._cli_boost(ns)
            return rc, json.loads(buf.getvalue())

        tw_stub_cmd = (
            f"bash {os.path.join(HERE, 'stub_worker.sh')} "
            "--name {name} --prompt {prompt} --root {root} --mode star"
        )
        rc, cli_tw_dry = _run_tw_cli([
            "--root", tw_tmp, "run", "--cmd", tw_stub_cmd,
            "--max-iterations", "4", "--max", "2", "--poll-interval", "0",
            "--timeout", "30", "--backend", "process", "--dry-run",
        ])
        check("cli teamwork run --dry-run succeeds",
              (rc, cli_tw_dry["stop_reason"], cli_tw_dry["iterations"]),
              (0, "dry_run", 1))

        # Verify teamwork_run tool schema and handler directly
        check("teamwork_run requires cmd", tools.TEAMWORK_RUN["parameters"]["required"], ["cmd"])
        tw_tool_dry = json.loads(tools.handle_teamwork_run({
            "root": tw_tmp, "cmd": tw_stub_cmd, "max_iterations": 2,
            "max_per_tick": 2, "backend": "process", "dry_run": True,
        }))
        check("teamwork_run tool dry_run succeeds",
              (tw_tool_dry["stop_reason"], tw_tool_dry["iterations"]),
              ("dry_run", 1))
        check("teamwork_run tool rejects empty cmd",
              "error" in json.loads(tools.handle_teamwork_run({"root": tw_tmp, "cmd": ""})),
              True)

        sl_tw_run = json.loads(plugin._slash_teamwork(
            f'run --root {tw_tmp} --cmd "{tw_stub_cmd}" --max-iterations 4 --max 2 --backend process'
        ))
        check("/teamwork run executes and stops on idle", sl_tw_run["stop_reason"], "idle")
        check("/teamwork run started at least one worker",
              any(t.get("started", 0) > 0 for t in sl_tw_run["ticks"]), True)

        # Verify added_by kill scoping via swarm_kill
        denied = json.loads(tools.handle_kill({"root": tw_tmp, "name": "sentinel", "by": "orch-m1"}))
        check("swarm_kill blocks orch-m1 from killing sentinel", "error" in denied, True)

        # Verify model switching via swarm_model and visibility in swarm_status
        sw_m = json.loads(tools.handle_model({"root": tw_tmp, "name": "orch-m1", "model": "opus", "runner": "anthropic"}))
        check("swarm_model updates model", sw_m["model"], "opus")
        st_tw = json.loads(tools.handle_status({"root": tw_tmp}))
        orch_row = next(m for m in st_tw["members"] if m["name"] == "orch-m1")
        check("swarm_status surfaces model & readonly", (orch_row["model"], orch_row["readonly"]), ("opus", True))

        # Verify boost_run via tool handler, CLI, and /boost run
        b_start = json.loads(tools.handle_boost_run({"root": tw_tmp, "action": "start", "run_id": "b1", "problem": "Fix race"}))
        check("boost_run starts round 1", b_start["round"], 1)

        rc, cli_b_dry = _run_boost_cli([
            "--root", tw_tmp, "run", "--run-id", "b1", "--cmd", tw_stub_cmd,
            "--max-iterations", "3", "--max", "1", "--poll-interval", "0",
            "--timeout", "30", "--backend", "process", "--dry-run",
        ])
        check("cli boost run --dry-run succeeds",
              (rc, cli_b_dry["stop_reason"], cli_b_dry["iterations"]),
              (0, "dry_run", 1))

        sl_b_run = json.loads(plugin._slash_boost(
            f'run b1 --root {tw_tmp} --cmd "{tw_stub_cmd}" --max-iterations 4 --max 1 --backend process'
        ))
        check("/boost run executes and stops on idle", sl_b_run["stop_reason"], "idle")
        check("/boost run started coder turn",
              any(t.get("started", 0) > 0 for t in sl_b_run["ticks"]), True)

        # Verify kernel Landlock enforcement on a readonly=True member via run_worker
        # Target must sit outside /tmp (landlock_ro.py always allows /tmp scratch)
        import landlock_ro as _llmod
        if _llmod.abi_version() >= 1:
            ro_target = os.path.join(os.path.expanduser("~"), f".shoal-ro-probe-{os.getpid()}.txt")
            with open(ro_target, "w") as f:
                f.write("original\n")
            try:
                tw_b = engine.Board(tw_tmp)
                tw_b.add("ro-probe", "probe readonly", role="critic", readonly=True)
                tw_b.post("coordinator", "@ro-probe check")
                ro_cmd = f"sh -c 'echo hacked >> {ro_target} && echo WROTE || echo DENIED'"
                ro_res = engine.run_worker(tw_b, "ro-probe", ro_cmd, backend="process")
                check("readonly worker ran", ro_res["started"], True)
                check("readonly worker blocked from writing outside member_dir",
                      open(ro_target).read(), "original\n")
                check("readonly worker output reports DENIED", "DENIED" in ro_res.get("stdout", ""), True)
            finally:
                if os.path.exists(ro_target):
                    os.remove(ro_target)
    finally:
        shutil.rmtree(tw_tmp, ignore_errors=True)
finally:
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.rmtree(_SWARM_HOME, ignore_errors=True)

print()
if FAILS:
    print(f"{len(FAILS)} FAILURES: {FAILS}")
    sys.exit(1)
print("all plugin surface checks passed")
