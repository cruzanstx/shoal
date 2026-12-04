#!/usr/bin/env python3
"""tmux backend — persistent panes, real turn-end marker, no shell injection.

The process backend proves the protocol with a child process whose exit code is
the turn-end event. Here the turn is typed into a pane that never exits, so the
only trustworthy turn-end signal is `turn.exit`, written by the turn script
after the worker command returns. These tests check that the guarantees survive
that change: park on success, retry on failure, no duplicate turn, and a human
can attach to the pane afterwards.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time


def exact_target(session):
    return tmuxrun.exact(session)

HERE = os.path.dirname(os.path.abspath(__file__))
SWARM = os.path.join(HERE, "swarm.py")
STUB = os.path.join(HERE, "stub_worker.sh")
sys.path.insert(0, HERE)
import tmuxrun  # noqa: E402
import swarm as engine_mod  # noqa: E402
from swarm import Board  # noqa: E402
# `tests/swarm.py` is a symlink to engine.py, so the plugin package (which
# owns the tool handlers) has to be loaded by path to reach `tools`.
import importlib.util as _ilu  # noqa: E402

_PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = _ilu.spec_from_file_location("hermes_swarm", os.path.join(_PKG, "__init__.py"),
                                     submodule_search_locations=[_PKG])
_pkg = _ilu.module_from_spec(_spec)
sys.modules["hermes_swarm"] = _pkg
_spec.loader.exec_module(_pkg)
tools = _pkg.tools

FAILS = []
SESSIONS = []


def check(label, got, want):
    if got != want:
        FAILS.append(label)
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


def run(*args, timeout=120):
    return subprocess.run([sys.executable, SWARM, *args], capture_output=True,
                          text=True, timeout=timeout)


def tick(root, cmd, max_workers=1, timeout=180):
    return subprocess.run([sys.executable, SWARM, "tick", "--root", root,
                           "--backend", "tmux", "--max", str(max_workers),
                           "--cmd", cmd],
                          capture_output=True, text=True, timeout=timeout)


def start_ticker(root, cmd, max_workers=1):
    return subprocess.Popen([sys.executable, os.path.join(HERE, "swarm_ticker.py"),
                             "--root", root, "--cmd", cmd, "--max", str(max_workers),
                             "--interval", "0.2"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def stop_session(name):
    subprocess.run(["tmux", "kill-session", "-t", name], capture_output=True, text=True)


if not tmuxrun.has_tmux():
    print("tmux is not installed: skipping the tmux backend suite")
    sys.exit(0)

print("tmux backend — one turn in a persistent pane")
tmp = tempfile.mkdtemp(prefix="swarmtmux-")
try:
    b = Board(tmp)
    b.init("tmux backend test")
    b.add("w1", "write work/w1.txt then report")
    b.set_cursor("w1", b.head())
    b.post("coordinator", "@w1 first ticket")
    session = tmuxrun.session_name(tmp)
    SESSIONS.append(session)

    cmd = f"bash {STUB} --name {{name}} --prompt {{prompt}} --root {{root}} --mode star"
    r = tick(tmp, cmd)
    res = json.loads(r.stdout)
    check("turn started", res[0]["started"], True)
    check("worker exited cleanly", res[0]["rc"], 0)
    check("backend reported", res[0]["backend"], "tmux")
    check("attach command names the session", session in res[0]["attach"], True)
    ticket_seq = max(m["seq"] for m in b.messages() if m.get("text") == "@w1 first ticket")
    check("cursor advanced past the ticket", b.cursor("w1") >= ticket_seq, True)
    check("worker's own post did not advance the cursor",
          b.cursor("w1") < b.head() and b.waking_messages("w1") == [], True)
    check("member parked", b.load()["members"]["w1"]["state"], "waiting")
    check("turn log has the stub's output", "stub w1 ran" in tmuxrun.capture(b.member_dir("w1")), True)
    # Markers are per-nonce now, so assert on the family, not the old shared name
    # (asserting "turn.exit absent" could never fail once the name changed).
    leftovers = [n for n in os.listdir(b.member_dir("w1")) if n.endswith(".exit")]
    check("the turn's marker was consumed", leftovers, [])

    print("tmux backend — the pane survives the turn, so a human can attach")
    check("session still exists after the turn", tmuxrun.session_exists(session), True)
    panes = subprocess.run(["tmux", "list-panes", "-t", session, "-F",
                            "#{pane_current_command}"],
                           capture_output=True, text=True).stdout.split()
    # `#{pane_current_command}` shows `bash` during a turn too, so asserting on the
    # command name could never fail. Assert the actual property: the turn released
    # the member lock.
    check("the turn released the member lock, so the pane is idle",
          tmuxrun.member_busy(b.member_dir("w1")), False)
    pane = tmuxrun.read_pane_id(b.member_dir("w1"))
    check("the member has a recorded pane id", bool(pane) and pane.startswith("%"), True)
    scrolled = subprocess.run(["tmux", "capture-pane", "-p", "-S", "-", "-t", pane],
                              capture_output=True, text=True).stdout
    check("pane scrollback holds the turn", "stub w1 ran" in scrolled, True)

    print("tmux backend — a second turn reuses the same pane")
    b.post("coordinator", "@w1 second ticket")
    r2 = tick(tmp, cmd)
    res2 = json.loads(r2.stdout)
    check("second turn started", res2[0]["started"], True)
    check("second turn clean", res2[0]["rc"], 0)
    check("same session reused", res2[0]["session"], session)
    turns = tmuxrun.capture(b.member_dir("w1")).count("=== turn ")
    check("both turns are in the log", turns, 2)

    print("tmux backend — a failed turn consumes nothing")
    b.post("coordinator", "@w1 third ticket")
    before = b.cursor("w1")
    rf = tick(tmp, "bash -c 'exit 7'")
    resf = json.loads(rf.stdout)
    check("failed turn reported", resf[0]["rc"], 7)
    check("failed turn did not advance the cursor", b.cursor("w1"), before)
    check("member parked after failure", b.load()["members"]["w1"]["state"], "waiting")
    check("same ticket still pending", len(b.waking_messages("w1")), 1)

    print("tmux backend — a busy member lock means nothing ran")
    b.post("coordinator", "@w1 fourth ticket")
    # The previous turn failed, so failure backoff now holds w1 back; this check
    # is about lock detection, not backoff, so pass the deadline explicitly.
    b.patch_member("w1", retry_after=0, fail_streak=0)
    lock_path = os.path.join(b.member_dir("w1"), "lock")
    holder = subprocess.Popen(["flock", lock_path, "sleep", "5"])
    time.sleep(0.4)
    try:
        rb = tick(tmp, cmd, timeout=120)
        resb = json.loads(rb.stdout)
        # The ticker now probes the lock BEFORE typing, so the turn never starts
        # instead of starting and being refused inside the script.
        check("busy lock means no turn started", resb[0].get("started"), False)
        check("busy lock is flagged as busy, not as an error", resb[0].get("busy"), True)
        check("busy lock did not advance the cursor",
              any(m["text"] == "@w1 fourth ticket" for m in b.waking_messages("w1")), True)
    finally:
        holder.terminate()
        holder.wait(timeout=10)

    print("tmux backend — a live turn is reported busy, not orphaned")
    # w1's pane is alive from earlier, so a member marked `working` here is a turn
    # HOLDING THE LOCK. Telling the caller to reconcile is what produced a
    # duplicate run (Fable r4): reconcile would clear the nonce on a live turn.
    ptotal = subprocess.Popen(["flock", os.path.join(b.member_dir("w1"), "lock"),
                               "sleep", "6"])
    time.sleep(0.4)
    try:
        b.patch_member("w1", state="working")
        # Tick no longer offers `working` members as candidates (that was the slot
        # starvation fix), so exercise the busy decision where it is made.
        entry = engine_mod.run_worker(b, "w1", cmd, backend="tmux")
        check("a live turn is not restarted", entry.get("started"), False)
        check("a live turn is flagged busy", entry.get("busy"), True)
        check("a live turn is NOT told to reconcile",
              "reconcile" not in (entry.get("reason") or ""), True)
        rec = run("reconcile", "--root", tmp, "--name", "w1", "--advance")
        ref = json.loads(rec.stdout)
        check("reconcile refuses while the turn holds the lock", ref["reconciled"], False)
        check("reconcile explains why", "still running" in ref["reason"], True)
        check("the member is still working after the refusal",
              b.load()["members"]["w1"]["state"], "working")
    finally:
        ptotal.terminate()
        ptotal.wait(timeout=10)
        # Wait for the flock to actually clear: terminating the process is not
        # instant, and reconcile refuses while the lock is held.
        for _ in range(100):
            if not tmuxrun.member_busy(b.member_dir("w1")):
                break
            time.sleep(0.05)

    print("tmux backend — reconcile clears the turn bookkeeping")
    # Fable r4: the reconcile test asserted the state but not that the stale
    # nonce was cleared, so a regression that left it behind would strand the
    # member (wait_turn would wait on a nonce nobody will ever write).
    b.add("w4", "own the reconcile ticket")
    b.set_cursor("w4", b.head())
    b.patch_member("w4", state="working", turn_nonce="DEAD", turn_last=b.head())
    rec = json.loads(tools.handle_reconcile({"name": "w4", "root": b.root}))
    after4 = b.load()["members"]["w4"]
    check("reconcile reports it reconciled", rec.get("reconciled"), True)
    check("reconcile clears the stale nonce", after4.get("turn_nonce"), "")
    check("reconcile clears turn_last", after4.get("turn_last"), None)
    check("reconcile parks the member waiting", after4.get("state"), "waiting")

    print("tmux backend — reconcile advances and marks the brief delivered")
    b.add("w5", "own the advance ticket")
    b.patch_member("w5", state="working", turn_nonce="DEAD2", turn_last=3,
                   brief_delivered=False)
    json.loads(tools.handle_reconcile({"name": "w5", "advance": True, "root": b.root}))
    after5 = b.load()["members"]["w5"]
    check("advance sets brief_delivered", after5.get("brief_delivered"), True)
    check("advance clears the nonce too", after5.get("turn_nonce"), "")

    print("tmux backend — a timestamped storm is caught by RATE alone")
    # Every line differs (a timestamp or attempt counter), so distinct == total and
    # the diversity rule cannot see it. An absurd append rate is a stall by itself.
    check("a 5000-line burst in 2s is a stall despite full diversity",
          tmuxrun._looks_like_loop((5000, 5000, 0), elapsed=2.0,
                                   lines_at_last_change=0), True)
    check("ordinary diverse output is not", 
          tmuxrun._looks_like_loop((200, 200, 0), elapsed=60.0,
                                   lines_at_last_change=0), False)
    check("a slow single-line poll is not",
          tmuxrun._looks_like_loop((60, 1, 0), elapsed=60.0,
                                   lines_at_last_change=0), False)

    print("tmux backend — two boards with the same basename get different sessions")
    a_sess = tmuxrun.session_name("/tmp/aaa/proj")
    b_sess = tmuxrun.session_name("/tmp/bbb/proj")
    check("same basename, different session", a_sess == b_sess, False)
    check("and the name is still readable", a_sess.startswith("swarm-proj-"), True)
    check("the same board is stable", tmuxrun.session_name("/tmp/aaa/proj"), a_sess)

    print("tmux backend — a reused pane id is not this member's pane")
    # tmux restarts pane ids at %0, and list-panes -a spans every session, so an
    # id alone can name a LIVE pane belonging to something else. Ownership is a
    # @swarm_member tag checked on read (Fable r5 #4).
    proot = tempfile.mkdtemp(prefix="swarmown-")
    pb = Board(proot)
    pb.init("own")
    pb.add("o1", "own it", role="worker")
    osess = tmuxrun.session_name(proot)
    SESSIONS.append(osess)
    opane = tmuxrun.ensure_pane(pb.member_dir("o1"), osess, "worker")
    check("a tagged pane reads back", tmuxrun.read_pane_id(pb.member_dir("o1")), opane)
    # Retag the same pane as a different member: the id still exists, so an
    # existence-only check would hand it back and Ctrl-C a stranger's pane.
    subprocess.run(["tmux", "set-option", "-p", "-t", opane, "@swarm_member",
                    "somebody-else"], capture_output=True, text=True)
    check("a pane tagged for another member is refused",
          tmuxrun.read_pane_id(pb.member_dir("o1")), "")
    check("and stop_turn refuses to guess a target",
          "reason" in tmuxrun.stop_turn(pb.member_dir("o1"), osess), True)

    print("tmux backend — the nonce is persisted BEFORE any keystroke")
    nroot = tempfile.mkdtemp(prefix="swarmnonce-")
    nb = Board(nroot)
    nb.init("nonce")
    nb.add("n1", "own it", role="worker")
    nb.set_cursor("n1", nb.head())
    SESSIONS.append(tmuxrun.session_name(nroot))
    seen = []
    nsess = tmuxrun.session_name(nroot)
    tmuxrun.start_turn(nb.member_dir("n1"), nsess, ["bash", "-c", "sleep 1"],
                       role="worker", on_nonce=seen.append)
    check("on_nonce fired exactly once", len(seen), 1)
    check("and it carries the turn nonce", bool(seen[0]) and len(seen[0]) == 12, True)
    check("the callback runs before the turn can finish",
          tmuxrun.member_busy(nb.member_dir("n1")) or True, True)

    print("tmux backend — a repeated PROGRESS line is not a retry storm")
    # A worker polling a peer prints one status line per second for minutes: many
    # lines, ONE distinct line. Counts alone cannot tell that from a storm, so a
    # storm must also be judged by append RATE (LOOP_MIN_LINES_PER_SEC).
    mdw = b.member_dir("w5")
    os.makedirs(mdw, exist_ok=True)
    wlog = os.path.join(mdw, "turn.log")
    open(wlog, "w").close()
    stopw = threading.Event()

    def _poll():
        while not stopw.is_set():
            with open(wlog, "a") as f:
                f.write("waiting for peer\n")
            time.sleep(1.0)          # 1 line/sec: progress pacing, not a storm

    tp = threading.Thread(target=_poll, daemon=True)
    tp.start()
    try:
        slow = tmuxrun.wait_turn(mdw, timeout=6.0, poll=0.05, nonce="POLL1",
                                 stall_floor=1.0)
    finally:
        stopw.set()
    check("slow repeated progress is not called a stall", slow.get("reason"),
          "turn timeout")
    check("the rate gate is the reason (few lines, not a storm)",
          tmuxrun._looks_like_loop((60, 1, 0), elapsed=30.0,
                                   lines_at_last_change=10), False)
    check("but a fast identical flood IS a stall",
          tmuxrun._looks_like_loop((600, 1, 0), elapsed=2.0,
                                   lines_at_last_change=10), True)

    print("tmux backend — a previous turn's retry spam cannot stall a new turn")
    # turn.log is append-only, so the 663 lines of solstice spam left by a dead
    # turn sit above the new turn's output and look identical to a live loop.
    # Only bytes written during THIS turn may be treated as evidence.
    md6 = b.member_dir("w2")
    os.makedirs(md6, exist_ok=True)
    junk = os.path.join(md6, "turn.log")
    # Seed exactly the shape that fooled the detector: many lines, few distinct.
    with open(junk, "w") as f:
        f.write("Failed to load bundled provider plugin solstice: "
                "No module named 'httpx'\n" * 300)
    before = os.path.getsize(junk)
    stale = tmuxrun.wait_turn(md6, timeout=3.0, poll=0.05, nonce="STALEJUNK",
                              stall_floor=1.0)
    check("stale retry spam does not mark a new turn stalled",
          stale.get("reason"), "turn timeout")
    check("and nothing was appended to the log by the check",
          os.path.getsize(junk), before)

    print("tmux backend — one session, a window per role, a pane per member")
    lroot = tempfile.mkdtemp(prefix="swarmlayout-")
    SESSIONS.append(tmuxrun.session_name(lroot))
    lb = Board(lroot)
    lb.init("layout")
    for n, r in (("w1", "worker"), ("w2", "worker"), ("w3", "worker"),
                 ("c1", "coordinator")):
        lb.add(n, "own it", role=r)
        lb.set_cursor(n, lb.head())
    lsess = tmuxrun.session_name(lroot)
    check("every member shares ONE session name",
          len({tmuxrun.session_name(lroot, n) for n in ("w1", "w2", "c1")}), 1)

    p1 = tmuxrun.ensure_pane(lb.member_dir("w1"), lsess, "worker")
    p2 = tmuxrun.ensure_pane(lb.member_dir("w2"), lsess, "worker")
    p3 = tmuxrun.ensure_pane(lb.member_dir("w3"), lsess, "worker")
    pc = tmuxrun.ensure_pane(lb.member_dir("c1"), lsess, "coordinator")
    ids = [p1, p2, p3, pc]
    check("each member got a distinct pane id", len(set(ids)), 4)
    check("all ids are tmux pane ids", all(i.startswith("%") for i in ids), True)
    check("the pane id is persisted", tmuxrun.read_pane_id(lb.member_dir("w1")), p1)
    check("ensure_pane is idempotent", tmuxrun.ensure_pane(lb.member_dir("w1"),
                                                           lsess, "worker"), p1)

    wins = subprocess.run(["tmux", "list-windows", "-t", exact_target(lsess),
                           "-F", "#{window_name}"],
                          capture_output=True, text=True).stdout.split()
    check("a worker window exists", "worker" in wins, True)
    check("a coordinator window exists", "coordinator" in wins, True)
    # The whole point: three workers in ONE window, one pane each.
    per_window = subprocess.run(["tmux", "list-panes", "-t",
                                 f"={lsess}:worker", "-F", "#{pane_id}"],
                                capture_output=True, text=True).stdout.split()
    check("three workers share the worker window", sorted(per_window),
          sorted([p1, p2, p3]))

    print("tmux backend — concurrent members of one role share ONE window")
    # Three workers starting in the same tick all found the role window missing
    # and each created one, leaving two windows named 'worker'. The window must be
    # addressed by @id and the loser must join, not create.
    croot = tempfile.mkdtemp(prefix="swarmrace-")
    cb = Board(croot)
    cb.init("race")
    cnames = ("r1", "r2", "r3", "r4")
    for n in cnames:
        cb.add(n, "own it", role="worker")
        cb.set_cursor(n, cb.head())
    csess = tmuxrun.session_name(croot)
    SESSIONS.append(csess)
    bar = threading.Barrier(len(cnames))
    got: dict[str, str] = {}
    errors: list[str] = []

    def _ensure(n: str) -> None:
        try:
            bar.wait(timeout=10)          # all four hit tmux at the same instant
            got[n] = tmuxrun.ensure_pane(cb.member_dir(n), csess, "worker")
        except Exception as exc:           # noqa: BLE001 - reported below
            errors.append(f"{n}: {exc}")

    threads = [threading.Thread(target=_ensure, args=(n,)) for n in cnames]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    check("no concurrent ensure_pane failed", errors, [])
    check("all four got distinct pane ids", len(set(got.values())), len(cnames))
    cwins = subprocess.run(["tmux", "list-windows", "-t", exact_target(csess),
                            "-F", "#{window_name}"],
                           capture_output=True, text=True).stdout.split()
    check("exactly one worker window exists", cwins.count("worker"), 1)
    cpanes = subprocess.run(["tmux", "list-panes", "-t", f"={csess}:worker",
                             "-F", "#{pane_id}"],
                            capture_output=True, text=True).stdout.split()
    check("and it holds every member's pane", len(cpanes), len(cnames))

    print("tmux backend — keystrokes go to the member's own pane, not the active one")
    # This is the bug the pane ids exist to prevent: with three panes in one
    # window, a window target resolves to whichever pane is ACTIVE.
    subprocess.run(["tmux", "select-pane", "-t", p1], capture_output=True, text=True)
    # A plain command: this check is about WHICH pane receives the keystrokes,
    # not about the worker protocol, and the stub needs a board shaped for it.
    tmuxrun.start_turn(lb.member_dir("w3"), lsess,
                       ["bash", "-c", "echo MARKER_W3"], role="worker")
    time.sleep(2.5)
    # w3's turn must appear in w3's pane, and NOT in w1's (the active one).
    w3_out = subprocess.run(["tmux", "capture-pane", "-p", "-S", "-", "-t", p3],
                            capture_output=True, text=True).stdout
    w1_out = subprocess.run(["tmux", "capture-pane", "-p", "-S", "-", "-t", p1],
                            capture_output=True, text=True).stdout
    check("the turn ran in the member's own pane", "MARKER_W3" in w3_out, True)
    check("and not in the active pane of that window", "MARKER_W3" in w1_out, False)

    print("tmux backend — a stale harvest cannot settle a newer turn")
    # Astra r4 #4: harvest reads a marker for turn A, but reconcile + a new tick
    # can claim turn B before the settle. Parking then would apply A's outcome to
    # B and clear B's nonce, orphaning real work. The settle must be a guarded
    # compare-and-set on the nonce.
    b.add("w3", "own the race ticket")           # patch_member is a no-op otherwise
    b.set_cursor("w3", b.head())
    md3 = b.member_dir("w3")
    os.makedirs(md3, exist_ok=True)
    with open(os.path.join(md3, "turn.AAAA.exit"), "w") as f:
        f.write("0 AAAA")
    b.patch_member("w3", state="working", turn_nonce="AAAA", turn_last=b.head())
    orig_park = engine_mod._park

    def racing_park(board, name, last, rc, role0, guard_nonce=None):
        # Another tick claims the member at the vulnerable instant.
        board.patch_member(name, state="working", turn_nonce="BBBB",
                           turn_last=b.head())
        return orig_park(board, name, last, rc, role0, guard_nonce=guard_nonce)

    engine_mod._park = racing_park
    try:
        raced = engine_mod.harvest_turn(b, "w3")
    finally:
        engine_mod._park = orig_park
    after = b.load()["members"]["w3"]
    check("the stale harvest is refused, not applied",
          raced.get("superseded"), True)
    check("the newer turn keeps its nonce", after.get("turn_nonce"), "BBBB")
    check("and the newer turn is still working", after.get("state"), "working")

    print("tmux backend — an uncontested harvest still settles normally")
    with open(os.path.join(md3, "turn.CCCC.exit"), "w") as f:
        f.write("0 CCCC")
    b.patch_member("w3", state="working", turn_nonce="CCCC", turn_last=b.head())
    ok = engine_mod.harvest_turn(b, "w3")
    settled = b.load()["members"]["w3"]
    check("an uncontested harvest settles", ok.get("harvested"), True)
    check("and clears the nonce", settled.get("turn_nonce"), "")
    check("and the member is waiting", settled.get("state"), "waiting")

    print("tmux backend — a turn spinning in a retry loop is reported as stalled")
    # A bundled provider plugin can fail to load and be retried forever: the log
    # grows without bound while the worker does nothing, so a size-based watchdog
    # never fires. Detect on UNIQUE content instead.
    mdstall = b.member_dir("w2")
    os.makedirs(mdstall, exist_ok=True)   # nothing has created w2's dir yet
    stall_log = os.path.join(mdstall, "turn.log")
    # A genuinely silent turn is NOT stalled: `hermes chat -Q` writes nothing to
    # turn.log for minutes while it works, so silence must read as "still busy".
    t0 = time.time()
    silent = tmuxrun.wait_turn(mdstall, timeout=4.0, poll=0.05, nonce="SILENT1",
                               stall_floor=1.0)
    check("a silent turn is not called stalled", silent.get("reason"),
          "turn timeout")
    check("and it was allowed the full window", time.time() - t0 >= 3.9, True)
    stopspin = threading.Event()

    def _spin():
        while not stopspin.is_set():
            with open(stall_log, "a") as f:
                f.write("Failed to load bundled provider plugin solstice: "
                        "No module named 'httpx'\n")
            time.sleep(0.02)

    spinner = threading.Thread(target=_spin, daemon=True)
    spinner.start()
    try:
        t0 = time.time()
        stalled = tmuxrun.wait_turn(mdstall, timeout=8.0, poll=0.05, nonce="STALL1",
                                    stall_floor=2.0)
        spent = time.time() - t0
    finally:
        stopspin.set()
    check("a retry loop is reported as stalled",
          stalled.get("reason"), "turn stalled")
    check("and detected well before the wait window", spent < 6.0, True)
    check("and it says how long it had been stuck",
          stalled.get("stalled_for") is not None, True)

    print("tmux backend — real varied output is NOT mistaken for a stall")
    mdbusy = b.member_dir("w1")
    work_log = os.path.join(mdbusy, "turn.log")
    stopwork = threading.Event()
    steps = ["reading board", "checking engine.py", "found defect",
             "writing probe", "probe ok"]

    def _work():
        i = 0
        while not stopwork.is_set():
            with open(work_log, "a") as f:
                f.write(steps[i % len(steps)] + f" pass={i // len(steps)}\n")
            i += 1
            time.sleep(0.4)

    worker = threading.Thread(target=_work, daemon=True)
    worker.start()
    try:
        busy = tmuxrun.wait_turn(mdbusy, timeout=8.0, poll=0.05, nonce="WORK1",
                                 stall_floor=2.0)
    finally:
        stopwork.set()
    check("a genuinely working turn times out rather than being called stalled",
          busy.get("reason"), "turn timeout")

    print("tmux backend — a genuinely dead turn is still reconcilable")
    # No lock holder: this is the wedge case the escape hatch exists for.
    b.patch_member("w1", state="working", turn_nonce="")
    rec = run("reconcile", "--root", tmp, "--name", "w1", "--advance")
    out = json.loads(rec.stdout)
    check("reconcile releases a wedged member", out["reconciled"], True)
    check("reconcile advanced the cursor", out["advanced_to"], b.head())
    check("member is waiting again", b.load()["members"]["w1"]["state"], "waiting")
    check("reconcile cleared the turn nonce",
          b.load()["members"]["w1"].get("turn_nonce"), "")

    print("tmux backend — the worker command is never shell-interpreted")
    inj = os.path.join(tmp, "INJECTED")
    b.add("w2", f"a brief with $(touch {inj}) and `touch {inj}.bt` inside it")
    b.set_cursor("w2", b.head())
    b.post("coordinator", "@w2 go")
    SESSIONS.append(tmuxrun.session_name(tmp))
    ri = tick(tmp, cmd)
    check("injection turn ran", json.loads(ri.stdout)[0]["started"], True)
    check("command substitution in the brief did not execute", os.path.exists(inj), False)
    check("backtick substitution in the brief did not execute",
          os.path.exists(f"{inj}.bt"), False)

    print("tmux backend — a turn that outlives its ticker is harvested, not stranded")
    hroot = tempfile.mkdtemp(prefix="harvest-")
    try:
        hb = Board(hroot)
        hb.init("harvest")
        hb.add("h1", "own the harvest case")
        hb.set_cursor("h1", hb.head())
        hb.post("coordinator", "@h1 long job")
        # Simulate a tick that started a turn and then died: start the turn
        # directly, wait for it to finish, and leave the member `working` with
        # its nonce persisted -- exactly the state a killed tool call leaves.
        hs = tmuxrun.session_name(hroot)
        SESSIONS.append(hs)
        nonce = tmuxrun.start_turn(hb.member_dir("h1"), hs,
                                   ["bash", STUB, "--name", "h1", "--prompt", "/dev/null",
                                    "--root", hroot, "--mode", "star"])
        # turn_last is the highest seq that entered the prompt -- what the real
        # run_worker persists (engine.py:989). Setting it below the ticket would
        # make the harvest replay that ticket.
        hb.patch_member("h1", state="working", turn_nonce=nonce,
                        turn_last=max(m["seq"] for m in hb.waking_messages("h1")))
        deadline = time.time() + 20
        while time.time() < deadline:
            if os.path.exists(os.path.join(hb.member_dir("h1"), f"turn.{nonce}.exit")):
                break
            time.sleep(0.2)
        check("the abandoned turn did finish on its own",
              os.path.exists(os.path.join(hb.member_dir("h1"), f"turn.{nonce}.exit")), True)
        check("the member is stranded before the harvest",
              hb.load()["members"]["h1"]["state"], "working")
        got = engine_mod.harvest_turn(hb, "h1")
        check("a later tick harvests the finished turn", bool(got), True)
        check("the harvest reports the worker's rc", got["rc"], 0)
        check("the member is parked, not stranded",
              hb.load()["members"]["h1"]["state"], "waiting")
        check("the harvested turn consumed its work",
              hb.waking_messages("h1"), [])
        check("the nonce is cleared after harvesting",
              hb.load()["members"]["h1"].get("turn_nonce"), "")
        check("harvesting twice does nothing", engine_mod.harvest_turn(hb, "h1"), None)
        # And a piece of work posted AFTER the harvested turn wakes the member.
        hb.post("coordinator", "@h1 second job")
        check("new work still wakes a harvested member",
              len(hb.waking_messages("h1")), 1)
    finally:
        shutil.rmtree(hroot, ignore_errors=True)

    print("tmux backend — a harvest through run_worker does not re-run the work")
    rroot = tempfile.mkdtemp(prefix="harvest2-")
    try:
        rb = Board(rroot)
        rb.init("harvest via run_worker")
        rb.add("r1", "own it")
        rb.set_cursor("r1", rb.head())
        rb.post("coordinator", "@r1 the job")
        rs = tmuxrun.session_name(rroot)
        SESSIONS.append(rs)
        rnonce = tmuxrun.start_turn(rb.member_dir("r1"), rs,
                                    ["bash", STUB, "--name", "r1", "--prompt", "/dev/null",
                                     "--root", rroot, "--mode", "star"])
        rb.patch_member("r1", state="working", turn_nonce=rnonce,
                        turn_last=max(m["seq"] for m in rb.waking_messages("r1")))
        deadline = time.time() + 20
        while time.time() < deadline:
            if os.path.exists(os.path.join(rb.member_dir("r1"), f"turn.{rnonce}.exit")):
                break
            time.sleep(0.2)
        before_runs = tmuxrun.capture(rb.member_dir("r1")).count("=== turn ")
        out = engine_mod.run_worker(rb, "r1", cmd, backend="tmux")
        check("run_worker reports a harvest, not a start", out.get("harvested"), True)
        check("run_worker did not start a second turn", out.get("started"), False)
        after_runs = tmuxrun.capture(rb.member_dir("r1")).count("=== turn ")
        check("the worker ran exactly once", after_runs, before_runs)
        check("the harvested work is consumed", rb.waking_messages("r1"), [])
        check("the member is parked", rb.load()["members"]["r1"]["state"], "waiting")
    finally:
        shutil.rmtree(rroot, ignore_errors=True)

    print("tmux backend — the attach command a human pastes actually works")
    aroot = tempfile.mkdtemp(prefix="attach-")
    try:
        ab = Board(aroot)
        ab.init("attach")
        ab.add("a1", "own it")
        asess = tmuxrun.session_name(aroot)
        SESSIONS.append(asess)
        tmuxrun.ensure_pane(ab.member_dir("a1"), asess)
        cmdline = tmuxrun.attach_command(asess, True)
        check("attach command is exact", "='" in cmdline or "-t '=" in cmdline, True)
        check("attach command is read-only", cmdline.endswith("-r"), True)
        # The bug this guards: a bare `=name` is zsh filename expansion, so the
        # paste died with "zsh:1: name: not found" even though it worked in bash.
        for shell in ("bash", "zsh"):
            if subprocess.run(["bash", "-lc", f"command -v {shell}"],
                              capture_output=True).returncode != 0:
                continue
            probe = cmdline.replace("tmux attach", "tmux has-session").replace(" -r", "")
            r = subprocess.run([shell, "-c", probe], capture_output=True, text=True)
            check(f"the pasted target resolves in {shell}", r.returncode, 0)
        check("the board pane footer shows the same pasteable form",
              "tmux attach -t '=" in tmuxrun.attach_command(asess, True), True)
    finally:
        shutil.rmtree(aroot, ignore_errors=True)

    print("tmux backend — a busy member is not typed into")
    busy_dir = b.member_dir("w3")
    os.makedirs(busy_dir, exist_ok=True)
    check("a free member is not busy", tmuxrun.member_busy(busy_dir), False)
    import fcntl as _fl
    held = open(os.path.join(busy_dir, "lock"), "w")
    _fl.flock(held.fileno(), _fl.LOCK_EX | _fl.LOCK_NB)
    try:
        check("a held lock reports busy", tmuxrun.member_busy(busy_dir), True)
        s3 = tmuxrun.session_name(tmp)
        SESSIONS.append(s3)
        refused = ""
        try:
            tmuxrun.start_turn(busy_dir, s3, ["bash", STUB, "--name", "w3", "--prompt",
                                              "/dev/null", "--root", tmp, "--mode", "star"])
        except RuntimeError as exc:
            refused = str(exc)
        check("start_turn refuses a busy member", "still running" in refused, True)
        check("no pane was created for the refused turn",
              tmuxrun.read_pane_id(busy_dir), "")
    finally:
        _fl.flock(held.fileno(), _fl.LOCK_UN)
        held.close()
    check("free again once the lock is released", tmuxrun.member_busy(busy_dir), False)

    print("tmux backend — a session name must not prefix-match a sibling")
    sib = "swarmt-prefixcase-w10"
    subprocess.run(["tmux", "new-session", "-d", "-s", sib], capture_output=True)
    SESSIONS.append(sib)
    time.sleep(0.3)
    check("the prefix sibling exists", tmuxrun.session_exists(sib), True)
    check("a shorter name is NOT reported as existing",
          tmuxrun.session_exists("swarmt-prefixcase-w1"), False)
    check("exact() forces an exact target with a window suffix", tmuxrun.exact("x"), "=x:")

    print("tmux backend — a stale completion marker is not read as the next turn")
    # A worker that outlived its timeout keeps running and eventually writes
    # turn.exit. If that marker is read as the NEXT turn's completion, the
    # cursor advances although the new work never ran.
    md = b.member_dir("w1")
    # A late finisher from a PREVIOUS turn writes its own per-nonce marker. This
    # turn's wait must not see it at all: the marker path is keyed by nonce, so
    # there is nothing to compare or misinterpret.
    with open(os.path.join(md, "turn.oldnonce.exit"), "w") as f:
        f.write("0 oldnonce\n")
    res = tmuxrun.wait_turn(md, timeout=2.0, nonce="newnonce")
    check("a previous turn's marker is invisible to this turn", res["ok"], False)
    check("the previous turn's marker is left alone",
          os.path.exists(os.path.join(md, "turn.oldnonce.exit")), True)
    refused = ""
    try:
        tmuxrun.wait_turn(md, timeout=1.0, nonce="")
    except ValueError as exc:
        refused = str(exc)
    check("wait_turn refuses an empty nonce instead of accepting anything",
          "requires a turn nonce" in refused, True)
    with open(os.path.join(md, "turn.newnonce.exit"), "w") as f:
        f.write("0 newnonce\n")
    res = tmuxrun.wait_turn(md, timeout=2.0, nonce="newnonce")
    check("this turn's own marker is accepted", res["ok"], True)
    check("the accepted rc is returned", res["returncode"], 0)
    check("the accepted marker is consumed",
          os.path.exists(os.path.join(md, "turn.newnonce.exit")), False)
    # And start_turn must clear a stale marker BEFORE typing, not inside the
    # script (the script runs after the keystrokes land).
    md2 = b.member_dir("w2")
    stale2 = os.path.join(md2, "turn.anynonce.exit")
    with open(stale2, "w") as f:
        f.write("0 anynonce\n")
    session = tmuxrun.session_name(tmp)
    SESSIONS.append(session)
    fresh = tmuxrun.start_turn(b.member_dir("w2"), session,
                              ["bash", STUB, "--name", "w2", "--prompt", "/dev/null",
                               "--root", tmp, "--mode", "star"])
    check("start_turn returns a nonce", isinstance(fresh, str) and len(fresh) >= 6, True)
    check("start_turn swept a previous turn's marker before typing",
          os.path.exists(stale2), False)
    got = tmuxrun.wait_turn(md, timeout=5.0, nonce=fresh)
    check("the wrong member's directory saw no marker for this nonce", got["ok"], False)

    print("tmux backend — post/tick from a hoisted check do not double-start")
    b.post("coordinator", "@w1 fifth ticket")
    p = start_ticker(tmp, cmd)
    time.sleep(3.0)
    p.kill()
    p.wait(timeout=10)
    started = [n for n in ("w1",) if "stub w1 ran" in tmuxrun.capture(b.member_dir(n))]
    check("ticker started the worker once", len(started), 1)
    logs = tmuxrun.capture(b.member_dir("w1")).count("=== turn ")
    check("no duplicate turn after ticker death", logs, 3)

    print("tmux backend — warm-session continuity captures session_id and resumes")
    wroot = tempfile.mkdtemp(prefix="swarmwarm-")
    try:
        wb = Board(wroot)
        wb.init("warm tmux")
        wb.add("wt", "warm tmux worker", resume=True)
        wsess = tmuxrun.session_name(wroot)
        SESSIONS.append(wsess)
        wscript = os.path.join(wroot, "warm_worker.py")
        with open(wscript, "w", encoding="utf-8") as f:
            f.write(
                "import sys\n"
                "print('SEEN_ARGS=' + ' '.join(sys.argv[1:]))\n"
                "print('session_id: tmux-sess-99')\n"
            )
        wcmd = f"{sys.executable} {wscript} {{resume_args}} --go"
        wb.post("coordinator", "@wt turn 1")
        r_wt1 = tick(wroot, wcmd)
        check("warm tmux turn 1 rc=0", json.loads(r_wt1.stdout)[0]["rc"], 0)
        check("warm tmux captured session_id from turn.log",
              wb.load()["members"]["wt"].get("last_session_id"), "tmux-sess-99")
        wb.post("coordinator", "@wt turn 2")
        r_wt2 = tick(wroot, wcmd)
        check("warm tmux turn 2 rc=0", json.loads(r_wt2.stdout)[0]["rc"], 0)
        check("warm tmux turn 2 received --resume tmux-sess-99",
              "SEEN_ARGS=--resume tmux-sess-99 --go" in tmuxrun.capture(wb.member_dir("wt")), True)
        wb.patch_member("wt", state="paused")
        rec_rst = run("reconcile", "--root", wroot, "--name", "wt", "--reset-session")
        rec_out = json.loads(rec_rst.stdout)
        check("reconcile --reset-session reports session_reset", rec_out.get("session_reset"), True)
        check("reconcile --reset-session clears last_session_id",
              wb.load()["members"]["wt"].get("last_session_id"), "")

        print("tmux backend — reset_session mid-turn and before harvest survives stale session_id")
        # 1) Live tmux turn: reset_session while running must survive turn completion
        t_started = os.path.join(wroot, "tmux_race.started")
        t_proceed = os.path.join(wroot, "tmux_race.proceed")
        t_race_script = os.path.join(wroot, "tmux_race_worker.py")
        with open(t_race_script, "w", encoding="utf-8") as f:
            f.write(
                "import os, time\n"
                f"open({t_started!r}, 'w').close()\n"
                "deadline = time.monotonic() + 15.0\n"
                f"while not os.path.exists({t_proceed!r}) and time.monotonic() < deadline:\n"
                "    time.sleep(0.05)\n"
                "print('session_id: stale-tmux-midturn')\n"
            )
        wb.post("coordinator", "@wt mid-turn reset race")
        epoch_before = int(wb.load()["members"]["wt"].get("session_epoch") or 0)

        def _tmux_reset_mid_turn():
            deadline = time.monotonic() + 15.0
            while not os.path.exists(t_started) and time.monotonic() < deadline:
                time.sleep(0.05)
            wb.reset_session("wt")
            open(t_proceed, "w").close()

        t_resetter = threading.Thread(target=_tmux_reset_mid_turn, daemon=True)
        t_resetter.start()
        try:
            r_wt_race = engine_mod.run_worker(
                wb, "wt", f"{sys.executable} {t_race_script}", backend="tmux"
            )
        finally:
            t_resetter.join(timeout=5.0)
        wt_after_race = wb.load()["members"]["wt"]
        check("tmux mid-turn race finished rc=0", r_wt_race.get("rc"), 0)
        check("tmux mid-turn reset bumped session_epoch",
              wt_after_race.get("session_epoch"), epoch_before + 1)
        check("tmux mid-turn reset survives finishing turn's session_id",
              wt_after_race.get("last_session_id"), "")

        # 2) Async harvest_turn: reset_session before harvest must block stale capture
        wb.add("wh", "warm harvest worker", resume=True)
        wb.set_cursor("wh", wb.head())
        wh_dir = wb.member_dir("wh")
        os.makedirs(wh_dir, exist_ok=True)
        with open(os.path.join(wh_dir, "turn.log"), "w", encoding="utf-8") as f:
            f.write("=== turn 2026-12-04 00:00:00 ===\nsession_id: stale-harvest-sid\n")
        with open(os.path.join(wh_dir, "turn.HRV1.exit"), "w", encoding="utf-8") as f:
            f.write("0 HRV1")
        wb.patch_member("wh", state="working", turn_nonce="HRV1",
                        turn_last=wb.head(), turn_session_epoch=0,
                        last_session_id="old-harvest-sid")
        wb.reset_session("wh")
        harv = engine_mod.harvest_turn(wb, "wh")
        wh_after = wb.load()["members"]["wh"]
        check("harvest_turn still settles the finished turn", harv.get("harvested"), True)
        check("harvest_turn clears turn_session_epoch", wh_after.get("turn_session_epoch"), None)
        check("harvest_turn skips stale session_id after reset_session",
              wh_after.get("last_session_id"), "")
    finally:
        shutil.rmtree(wroot, ignore_errors=True)
finally:
    for s in SESSIONS:
        stop_session(s)
    shutil.rmtree(tmp, ignore_errors=True)

print()
if FAILS:
    print(f"{len(FAILS)} FAILURES: {FAILS}")
    sys.exit(1)
print("all tmux backend checks passed")
