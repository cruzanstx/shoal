#!/usr/bin/env python3
"""Protocol conformance tests — no model calls, no cost.

Ported cases from agy's board/mentions.go semantics and channels.mjs
`sees_cases.json` shapes, so the two implementations agree on addressing.
"""
import os
import shutil
import signal
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from swarm import (  # noqa: E402
    Board,
    _build_worker_argv,
    _build_worker_env,
    _capture_turn_session_id,
    addresses,
    channel_mentions,
    mentions,
    named,
    parse_session_id,
    parse_session_id_from_log,
    run_worker,
)

FAILS = []


def check(label, got, want):
    if got != want:
        FAILS.append(f"{label}: got {got!r} want {want!r}")
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


print("mentions — word boundaries")
check("plain", named("@parser take the lexer tests", "parser"), True)
check("midword @", named("email foo@parser.com", "parser"), False)
check("prefix rune", named("@parserx go", "parser"), False)
check("trailing hyphen is a name rune", named("@parser-2 go", "parser"), False)
check("case insensitive", named("@PARSER go", "parser"), True)
check("copy prefix reaches group", named("@qa go", "qa-1"), True)
check("copy prefix is exact", named("@qa-1 go", "qa-1"), True)
check("copy prefix no bleed", named("@qa-12 go", "qa-1"), False)
check("punct after name", named("@parser: go", "parser"), True)
check("newline after name", named("@parser\ngo", "parser"), True)
check("only @all", mentions("hello @all", "parser"), True)
check("@ALL", mentions("hello @ALL", "parser"), True)
check("allbar is not all", mentions("@allbar", "parser"), False)
check("nothing", mentions("just prose", "parser"), False)
check("superscript digit before mention is punctuation", named("²@parser", "parser"), True)
check("superscript digit after mention is punctuation", named("@parser²", "parser"), True)
check("decimal digit before mention is a name rune", named("١@parser", "parser"), False)

print("channel mentions")
check("basic", channel_mentions("@#parser is the AST stable?"), ["parser"])
check("main kept", channel_mentions("@#main hi"), ["main"])
check("reserved dropped", channel_mentions("@#all hi"), [])
check("lowercased first", channel_mentions("@#Parser hi"), ["parser"])  # agy lowercases before validating
check("too long dropped", channel_mentions("@#a" + "b" * 30), [])
check("leading digit dropped", channel_mentions("@#1parser"), [])
check("dedup order", channel_mentions("@#ui then @#parser then @#ui"), ["ui", "parser"])
check("midword @#", channel_mentions("x@#parser"), [])
check("superscript digit before channel call is punctuation", channel_mentions("²@#parser"), ["parser"])
check("superscript digit after channel call is punctuation", channel_mentions("@#parser²"), ["parser"])

print("addresses — wake decisions")
check("direct", addresses("@parser go", "parser", []), True)
check("channel member", addresses("@#parser go", "parser", ["parser"]), True)
check("channel outsider", addresses("@#parser go", "ui", ["ui"]), False)
check("channel @#main addresses nobody", addresses("@#main go", "parser", ["parser"]), False)

print("board — seq, cursors, park/wake")
tmp = tempfile.mkdtemp(prefix="swarmtest-")
try:
    b = Board(tmp)
    b.init("protocol test")
    b.add("parser", "You own src/parser.rs.", role="worker")
    b.add("verifier", "Check parser's work.", role="worker")
    b.add("monitor", "Stall monitor.", role="monitor")

    msgs = b.messages()
    check("briefs posted", [m["seq"] for m in msgs], [1, 2, 3])
    check("brief names worker", "--brief" not in msgs[0]["text"], True)

    # a new member starts AT the head, and a brief naming a peer must not wake
    # that peer: monitor was added at #3 and names nobody but must be parked
    check("added member parked at head", b.cursor("monitor"), 3)
    check("existing members stepped over briefs", b.cursor("parser"), 3)
    check("nobody wakes on a peer's brief",
          {n: b.waking_messages(n) for n in ("parser", "verifier", "monitor")},
          {"parser": [], "verifier": [], "monitor": []})

    # Regression: "step over the brief" must only advance members who were
    # CAUGHT UP. A member with pending work must keep it -- the old loop
    # advanced every member behind the brief seq, silently dropping their work.
    b2 = Board(os.path.join(tmp, "stepover"))
    b2.init("step-over test")
    b2.add("w1", "own api")
    b2.set_cursor("w1", b2.head())
    b2.post("coordinator", "@w1 ticket A")
    check("w1 has pending work before the add", [m["seq"] for m in b2.waking_messages("w1")], [2])
    b2.add("w2", "own qa")
    check("adding a member does not drop w1's pending work",
          [m["seq"] for m in b2.waking_messages("w1")], [2])

    # The guard must still FIRE in the case it was written for: a brief that
    # names a caught-up peer must not wake that peer. Asking waking_messages()
    # inside the guard always sees the brief itself, which silently disabled it.
    b3 = Board(os.path.join(tmp, "stepover-named"))
    b3.init("named brief test")
    b3.add("w1", "own api")
    b3.set_cursor("w1", b3.head())
    b3.add("w2", "coordinate with @w1 on the api")
    check("a brief naming a caught-up peer does not wake it",
          b3.waking_messages("w1"), [])
    check("but the peer's cursor did step over the brief", b3.cursor("w1"), b3.head())
    check("the new member is parked at head", b2.cursor("w2"), b2.head())
    check("the new member is not woken by its own brief", b2.waking_messages("w2"), [])

    b.post("parser", "@verifier [done] parser passes.", )
    check("verifier wakes", [m["seq"] for m in b.waking_messages("verifier")], [4])
    check("monitor not woken by peer post", b.waking_messages("monitor"), [])
    check("parser not woken by own post", b.waking_messages("parser"), [])

    b.set_cursor("verifier", b.head())  # verifier answered #4
    b.post("coordinator", "@all new interface in src/api.rs:40")
    got = {n: [m["seq"] for m in b.waking_messages(n)] for n in ("parser", "verifier", "monitor")}
    check("@all wakes everyone", got, {"parser": [5], "verifier": [5], "monitor": [5]})

    for n in ("parser", "verifier", "monitor"):
        b.set_cursor(n, b.head())
    b.kill("verifier")
    b.post("coordinator", "@verifier one more thing")
    check("killed member never wakes", b.waking_messages("verifier"), [])

    # channels: a post in #ui must not wake a parser-only member, but @name must
    b.load()["members"]["parser"]["channels"] = ["parser"]
    r = b.load(); r["members"]["parser"]["channels"] = ["parser"]; b.save(r)
    b.post("coordinator", "ui looks good", channel="ui")
    check("other channel invisible", b.waking_messages("parser"), [])
    b.post("coordinator", "@parser cross-area ask", channel="ui")
    check("@name crosses channels", [m["seq"] for m in b.waking_messages("parser")], [b.head()])

    check("seq is monotonic", [m["seq"] for m in b.messages()], list(range(1, b.head() + 1)))
    check("roster survives reload", Board(tmp).load()["title"], "protocol test")

    print("\nworker env — PYTHONDONTWRITEBYTECODE=1")
    prev_pybc = os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
    try:
        check("_build_worker_env sets PYTHONDONTWRITEBYTECODE=1",
              _build_worker_env().get("PYTHONDONTWRITEBYTECODE"), "1")
        b_env = Board(os.path.join(tmp, "worker-env"))
        b_env.init("worker env test")
        b_env.add("w1", "check bytecode env")
        b_env.post("coordinator", "@w1 run probe")
        mod_dir = os.path.join(tmp, "pymod")
        os.makedirs(mod_dir, exist_ok=True)
        with open(os.path.join(mod_dir, "dummy_mod.py"), "w", encoding="utf-8") as f:
            f.write("VALUE = 42\n")
        probe_script = os.path.join(mod_dir, "probe.py")
        with open(probe_script, "w", encoding="utf-8") as f:
            f.write(
                "import os, dummy_mod\n"
                "print(os.environ.get('PYTHONDONTWRITEBYTECODE'), dummy_mod.VALUE)\n"
            )
        res = run_worker(b_env, "w1", f"{sys.executable} {probe_script}", backend="process")
        check("worker process ran cleanly", res.get("rc"), 0)
        check("worker process sees PYTHONDONTWRITEBYTECODE=1", res.get("stdout"), "1 42")
        check("worker import did not create __pycache__",
              os.path.exists(os.path.join(mod_dir, "__pycache__")), False)
    finally:
        if prev_pybc is not None:
            os.environ["PYTHONDONTWRITEBYTECODE"] = prev_pybc

    print("\nsession_id parsing — present, absent, malformed/multiline")
    check("plain session_id",
          parse_session_id("done\nsession_id: 20261129_175400_abc123\n"),
          "20261129_175400_abc123")
    check("punctuation in session_id",
          parse_session_id("session_id: a.b:c-d_1\r\n"), "a.b:c-d_1")
    check("compact without space",
          parse_session_id("session_id:compact-1"), "compact-1")
    check("case insensitive",
          parse_session_id("  SESSION_ID:   Case-1  \n"), "Case-1")
    check("ansi escape stripped",
          parse_session_id("\x1b[2msession_id: ansi-sess-1\x1b[0m\n"),
          "ansi-sess-1")
    check("prefixed line",
          parse_session_id("hermes: session_id: pref-42\n"), "pref-42")
    check("multiple occurrences picks last",
          parse_session_id("session_id: first-1\nwork\nsession_id: second-2\n"),
          "second-2")
    check("absent returns empty",
          parse_session_id("ordinary output\nno session here\n"), "")
    check("empty value before newline does not capture next line",
          parse_session_id("session_id:\nnext_line_token\n"), "")
    check("spaces only before newline does not capture next line",
          parse_session_id("session_id:   \nnext_line_token\n"), "")
    check("path traversal rejected",
          parse_session_id("session_id: ../etc/passwd\n"), "")
    check("shell metachar rejected",
          parse_session_id("session_id: abc;rm\n"), "")
    check("multi-word value rejected",
          parse_session_id("session_id: two words\n"), "")
    check("leading hyphen rejected",
          parse_session_id("session_id: -flag\n"), "")
    check("dotdot rejected",
          parse_session_id("session_id: ..\n"), "")
    check("prefix rune rejected",
          parse_session_id("my_session_id: nope-1\n"), "")

    log_parse_path = os.path.join(tmp, "parse_turn.log")
    check("missing log file returns empty",
          parse_session_id_from_log(log_parse_path), "")
    with open(log_parse_path, "w", encoding="utf-8") as f:
        f.write("===== 2026-11-29 17:00:00 rc=0 1.0s waking=1\nsession_id: old-1\n")
        off1 = f.tell()
        f.write("===== 2026-11-29 17:01:00 rc=0 1.0s waking=2\nno id on turn 2\n")
    check("parse_session_id_from_log full reads old-1",
          parse_session_id_from_log(log_parse_path), "old-1")
    check("parse_session_id_from_log start_offset ignores prior turn",
          parse_session_id_from_log(log_parse_path, start_offset=off1), "")
    check("parse_session_id_from_log last_turn_only ignores prior turn",
          parse_session_id_from_log(log_parse_path, last_turn_only=True), "")

    print("\nwarm-session continuity — resume=False default vs resume=True opt-in")
    b_res = Board(os.path.join(tmp, "resume-test"))
    b_res.init("resume test")
    b_res.add("cold", "cold wake worker")
    b_res.add("warm", "warm session worker", resume=True)

    cold_meta = b_res.load()["members"]["cold"]
    warm_meta = b_res.load()["members"]["warm"]
    check("resume defaults to False", cold_meta.get("resume"), False)
    check("resume=True persisted", warm_meta.get("resume"), True)
    check("last_session_id initialized empty", cold_meta.get("last_session_id"), "")
    st_res = {m["name"]: m for m in b_res.member_status()["members"]}
    check("member_status surfaces resume=False", st_res["cold"]["resume"], False)
    check("member_status surfaces resume=True", st_res["warm"]["resume"], True)
    check("member_status surfaces last_session_id", st_res["warm"]["last_session_id"], "")

    # Helper worker script that echoes its argv and emits a turn-indexed session_id
    echo_script = os.path.join(tmp, "echo_session.py")
    with open(echo_script, "w", encoding="utf-8") as f:
        f.write(
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "emit = os.environ.get('TEST_EMIT_SID', '')\n"
            "print('ARGV=' + json.dumps(args))\n"
            "if emit:\n"
            "    print('session_id: ' + emit)\n"
        )

    # Cold worker: even after emitting session_id on turn 1, turn 2 NEVER injects resume args
    b_res.post("coordinator", "@cold turn 1")
    os.environ["TEST_EMIT_SID"] = "cold-sess-1"
    try:
        r_c1 = run_worker(b_res, "cold",
                          f"{sys.executable} {echo_script} {{resume_args}} --sid={{session_id}}",
                          backend="process")
    finally:
        os.environ.pop("TEST_EMIT_SID", None)
    check("cold turn 1 rc=0", r_c1.get("rc"), 0)
    check("cold turn 1 records last_session_id safely",
          b_res.load()["members"]["cold"].get("last_session_id"), "cold-sess-1")
    b_res.post("coordinator", "@cold turn 2")
    r_c2 = run_worker(b_res, "cold",
                      f"{sys.executable} {echo_script} {{resume_args}} --sid={{session_id}}",
                      backend="process")
    check("cold turn 2 never passes --resume or session_id",
          'ARGV=["--sid="]' in (r_c2.get("stdout") or ""), True)
    cold_meta2 = b_res.load()["members"]["cold"]
    check("cold _build_worker_argv never auto-injects --resume for hermes chat",
          _build_worker_argv(b_res, "cold", "hermes chat -Q --query-file /tmp/p.md", cold_meta2),
          ["hermes", "chat", "-Q", "--query-file", "/tmp/p.md"])
    b_res.post("coordinator", "@cold turn 3 dry")
    r_cdry = run_worker(b_res, "cold", "hermes chat -Q --query-file {prompt}",
                        dry_run=True, backend="process")
    check("cold dry_run never injects --resume",
          "--resume" not in r_cdry.get("would_run", ""), True)

    # Warm worker: turn 1 captures session_id, turn 2 injects --resume via {resume_args}
    b_res.post("coordinator", "@warm turn 1")
    os.environ["TEST_EMIT_SID"] = "warm-sess-1"
    try:
        r_w1 = run_worker(b_res, "warm",
                          f"{sys.executable} {echo_script} {{resume_args}} --tag=t1",
                          backend="process")
    finally:
        os.environ.pop("TEST_EMIT_SID", None)
    check("warm turn 1 rc=0", r_w1.get("rc"), 0)
    check("warm turn 1 has no --resume yet",
          'ARGV=["--tag=t1"]' in (r_w1.get("stdout") or ""), True)
    check("warm turn 1 captured session_id",
          b_res.load()["members"]["warm"].get("last_session_id"), "warm-sess-1")
    check("member_status reflects captured last_session_id",
          b_res.member_status("warm")["members"][0]["last_session_id"], "warm-sess-1")

    b_res.post("coordinator", "@warm turn 2")
    os.environ["TEST_EMIT_SID"] = "warm-sess-2"
    try:
        r_w2 = run_worker(b_res, "warm",
                          f"{sys.executable} {echo_script} {{resume_args}} --tag=t2",
                          backend="process")
    finally:
        os.environ.pop("TEST_EMIT_SID", None)
    check("warm turn 2 rc=0", r_w2.get("rc"), 0)
    check("warm turn 2 injected --resume warm-sess-1 via {resume_args}",
          'ARGV=["--resume", "warm-sess-1", "--tag=t2"]' in (r_w2.get("stdout") or ""), True)
    check("warm turn 2 updated last_session_id",
          b_res.load()["members"]["warm"].get("last_session_id"), "warm-sess-2")

    # {session_id} placeholder support
    b_res.post("coordinator", "@warm turn 3")
    r_w3 = run_worker(b_res, "warm",
                      f"{sys.executable} {echo_script} --sid={{session_id}}",
                      backend="process")
    check("warm turn 3 passes {session_id} placeholder",
          'ARGV=["--sid=warm-sess-2"]' in (r_w3.get("stdout") or ""), True)

    # Auto-injection for `hermes chat` when {resume_args} is omitted
    warm_meta2 = b_res.load()["members"]["warm"]
    check("auto-inject --resume for hermes chat",
          _build_worker_argv(b_res, "warm", "hermes chat -Q --query-file /tmp/p.md", warm_meta2),
          ["hermes", "chat", "--resume", "warm-sess-2", "-Q", "--query-file", "/tmp/p.md"])
    check("auto-inject --resume for hermes --profile rea chat",
          _build_worker_argv(b_res, "warm", "hermes --profile rea chat -Q --query-file /tmp/p.md", warm_meta2),
          ["hermes", "--profile", "rea", "chat", "--resume", "warm-sess-2", "-Q", "--query-file", "/tmp/p.md"])
    check("no auto-inject for non-chat hermes subcommand",
          _build_worker_argv(b_res, "warm", "hermes plugins doctor . --ci", warm_meta2),
          ["hermes", "plugins", "doctor", ".", "--ci"])
    check("no duplicate --resume when {resume_args} was in template",
          _build_worker_argv(b_res, "warm", "hermes chat -Q --query-file /tmp/p.md", warm_meta2,
                             cmd_template="hermes chat {resume_args} -Q --query-file {prompt}"),
          ["hermes", "chat", "-Q", "--query-file", "/tmp/p.md"])
    check("no duplicate --resume when --resume already present",
          _build_worker_argv(b_res, "warm", "hermes chat --resume manual-1 -Q --query-file /tmp/p.md", warm_meta2),
          ["hermes", "chat", "--resume", "manual-1", "-Q", "--query-file", "/tmp/p.md"])
    check("no duplicate --resume when -r already present",
          _build_worker_argv(b_res, "warm", "hermes chat -r manual-1 -Q --query-file /tmp/p.md", warm_meta2),
          ["hermes", "chat", "-r", "manual-1", "-Q", "--query-file", "/tmp/p.md"])
    b_res.post("coordinator", "@warm dry check")
    r_wdry = run_worker(b_res, "warm", "hermes chat -Q --query-file {prompt}",
                        dry_run=True, backend="process")
    check("warm dry_run previews auto-injected --resume",
          "--resume warm-sess-2" in r_wdry.get("would_run", ""), True)

    # reset_session clears last_session_id and prevents stale turn.log resurrection
    rst = b_res.reset_session("warm")
    check("reset_session returns previous_session_id", rst.get("previous_session_id"), "warm-sess-2")
    check("reset_session clears last_session_id",
          b_res.load()["members"]["warm"].get("last_session_id"), "")
    r_w4 = run_worker(b_res, "warm",
                      f"{sys.executable} {echo_script} {{resume_args}} --tag=t4",
                      backend="process")
    check("post-reset turn starts cold without --resume",
          'ARGV=["--tag=t4"]' in (r_w4.get("stdout") or ""), True)
    check("post-reset turn without session_id does not resurrect old id from turn.log",
          b_res.load()["members"]["warm"].get("last_session_id"), "")

    print("\nsession_epoch — backward compat, reset bump, and in-flight reset race")
    b_ep = Board(os.path.join(tmp, "epoch-test"))
    b_ep.init("epoch test")
    b_ep.add("legacy", "legacy member without session_epoch", resume=True)
    check("new member initializes session_epoch to 0",
          b_ep.load()["members"]["legacy"].get("session_epoch"), 0)

    # Remove session_epoch to simulate a pre-existing members.json without the field
    r_leg = b_ep.load()
    r_leg["members"]["legacy"].pop("session_epoch", None)
    r_leg["members"]["legacy"]["last_session_id"] = "legacy-sid-0"
    b_ep.save(r_leg)
    check("missing session_epoch absent in raw roster",
          "session_epoch" in b_ep.load()["members"]["legacy"], False)
    rst_leg1 = b_ep.reset_session("legacy")
    check("reset_session on missing session_epoch bumps 0 -> 1",
          (rst_leg1.get("session_epoch"), b_ep.load()["members"]["legacy"].get("session_epoch")),
          (1, 1))
    check("reset_session clears legacy last_session_id",
          b_ep.load()["members"]["legacy"].get("last_session_id"), "")
    rst_leg2 = b_ep.reset_session("legacy")
    check("second reset_session bumps 1 -> 2",
          (rst_leg2.get("session_epoch"), b_ep.load()["members"]["legacy"].get("session_epoch")),
          (2, 2))

    # Direct _capture_turn_session_id epoch guard checks
    ep_log = os.path.join(b_ep.member_dir("legacy"), "turn.log")
    with open(ep_log, "w", encoding="utf-8") as f:
        f.write("===== 2026-12-04 00:00:00 rc=0 0.1s waking=1\nsession_id: cap-epoch-test\n")
    check("_capture_turn_session_id skips write on stale expected_epoch",
          _capture_turn_session_id(b_ep, "legacy", expected_epoch=1), "")
    check("last_session_id remains empty after stale expected_epoch",
          b_ep.load()["members"]["legacy"].get("last_session_id"), "")
    check("_capture_turn_session_id writes when expected_epoch matches",
          _capture_turn_session_id(b_ep, "legacy", expected_epoch=2), "cap-epoch-test")
    check("last_session_id persisted on matching expected_epoch",
          b_ep.load()["members"]["legacy"].get("last_session_id"), "cap-epoch-test")

    # Concurrent race: reset_session called mid-turn survives finishing turn's session_id
    b_ep.add("racer", "race test worker", resume=True)
    b_ep.patch_member("racer", last_session_id="pre-race-sid")
    b_ep.post("coordinator", "@racer start racing turn")
    started_flag = os.path.join(tmp, "racer.started")
    proceed_flag = os.path.join(tmp, "racer.proceed")
    race_script = os.path.join(tmp, "race_worker.py")
    with open(race_script, "w", encoding="utf-8") as f:
        f.write(
            "import os, sys, time\n"
            f"open({started_flag!r}, 'w').close()\n"
            "deadline = time.monotonic() + 10.0\n"
            f"while not os.path.exists({proceed_flag!r}) and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
            "print('session_id: ' + os.environ.get('RACE_SID', 'stale-race-sid'))\n"
        )

    def _reset_mid_turn():
        deadline = time.monotonic() + 10.0
        while not os.path.exists(started_flag) and time.monotonic() < deadline:
            time.sleep(0.02)
        b_ep.reset_session("racer")
        open(proceed_flag, "w").close()

    resetter = threading.Thread(target=_reset_mid_turn, daemon=True)
    resetter.start()
    os.environ["RACE_SID"] = "stale-race-sid"
    try:
        r_race = run_worker(b_ep, "racer", f"{sys.executable} {race_script}", backend="process")
    finally:
        os.environ.pop("RACE_SID", None)
        resetter.join(timeout=5.0)

    racer_after = b_ep.load()["members"]["racer"]
    check("racing turn completed cleanly", r_race.get("rc"), 0)
    check("in-flight reset_session bumped session_epoch", racer_after.get("session_epoch"), 1)
    check("in-flight reset_session survives finishing turn's session_id",
          racer_after.get("last_session_id"), "")

    # Subsequent turn after reset captures its new session_id normally
    b_ep.post("coordinator", "@racer post-reset turn")
    os.environ["RACE_SID"] = "fresh-post-reset-sid"
    try:
        r_post = run_worker(b_ep, "racer", f"{sys.executable} {race_script}", backend="process")
    finally:
        os.environ.pop("RACE_SID", None)
    check("post-reset turn rc=0", r_post.get("rc"), 0)
    check("post-reset turn captures fresh session_id",
          b_ep.load()["members"]["racer"].get("last_session_id"), "fresh-post-reset-sid")

    print("\nprocess backend — KeyboardInterrupt cleans up worker process group")
    b_int = Board(os.path.join(tmp, "interrupt-cleanup"))
    b_int.init("interrupt cleanup test")
    b_int.add("sleeper", "sleep until interrupted")
    b_int.post("coordinator", "@sleeper start sleeping")
    pidfile = os.path.join(tmp, "sleeper.pid")
    sleep_script = os.path.join(tmp, "sleep_worker.sh")
    with open(sleep_script, "w", encoding="utf-8") as f:
        f.write(
            f"#!/usr/bin/env bash\n"
            f"printf '%s\\n' \"$$\" > {pidfile}.tmp\n"
            f"mv {pidfile}.tmp {pidfile}\n"
            f"exec sleep 30\n"
        )
    os.chmod(sleep_script, 0o755)

    captured_pid = []

    def _trigger_interrupt():
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if os.path.exists(pidfile):
                try:
                    raw = open(pidfile, encoding="utf-8").read().strip()
                    if raw:
                        captured_pid.append(int(raw))
                        break
                except (OSError, ValueError):
                    pass
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGALRM)

    def _raise_kbi(signum, frame):
        raise KeyboardInterrupt("simulated interrupt")

    old_alrm = signal.getsignal(signal.SIGALRM)
    signal.signal(signal.SIGALRM, _raise_kbi)
    interrupter = threading.Thread(target=_trigger_interrupt, daemon=True)
    interrupter.start()
    caught_kbi = False
    try:
        run_worker(b_int, "sleeper", f"bash {sleep_script}", backend="process")
    except KeyboardInterrupt:
        caught_kbi = True
    finally:
        signal.signal(signal.SIGALRM, old_alrm)
        interrupter.join(timeout=2.0)

    check("KeyboardInterrupt propagates from run_worker", caught_kbi, True)
    check("sleeping worker PID captured", len(captured_pid), 1)
    if captured_pid:
        worker_pid = captured_pid[0]
        try:
            pid_gone = False
            try:
                os.kill(worker_pid, 0)
            except ProcessLookupError:
                pid_gone = True
            pg_gone = False
            try:
                os.killpg(worker_pid, 0)
            except ProcessLookupError:
                pg_gone = True
            check("worker PID is gone on KeyboardInterrupt", pid_gone, True)
            check("worker process group is gone on KeyboardInterrupt", pg_gone, True)
        finally:
            try:
                os.killpg(worker_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    check("interrupted member is parked in waiting state",
          b_int.load()["members"]["sleeper"].get("state"), "waiting")
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print()
if FAILS:
    print(f"{len(FAILS)} FAILURES")
    sys.exit(1)
print("all protocol checks passed")
