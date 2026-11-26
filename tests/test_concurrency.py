#!/usr/bin/env python3
"""Concurrency tests — the contention path a serial tick never exercises.

Runs real subprocesses (the stub) in parallel and asserts the board stays
coherent: unique seqs, no lost roster updates, no double-wake.
"""
import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
SWARM = os.path.join(HERE, "swarm.py")
STUB = os.path.join(HERE, "stub_worker.sh")
sys.path.insert(0, HERE)
from swarm import Board  # noqa: E402

FAILS = []


def check(label, got, want):
    if got != want:
        FAILS.append(label)
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


def run(*args, **kw):
    return subprocess.run([sys.executable, SWARM, *args], capture_output=True, text=True, **kw)


def tick(root, n):
    return run("tick", "--root", root, "--max", str(n),
               "--cmd", f"bash {STUB} --name {{name}} --prompt {{prompt}} --root {{root}} --mode star")


print("parallel post — seq must stay unique and contiguous")
tmp = tempfile.mkdtemp(prefix="swarmconc-")
try:
    b = Board(tmp); b.init("concurrency")
    procs = [subprocess.Popen([sys.executable, SWARM, "post", "--root", tmp,
                               "--as", f"w{i}", "--text", f"msg {i}"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
             for i in range(24)]
    for p in procs:
        p.wait()
    seqs = sorted(m["seq"] for m in b.messages())
    check("24 posts landed", len(seqs), 24)
    check("seqs unique", len(set(seqs)), 24)
    check("seqs contiguous from 1", seqs, list(range(1, 25)))
    texts = {m["text"] for m in b.messages()}
    check("no lost writes", len(texts), 24)

    print("parallel roster writes — no lost update")
    for n in ("a", "b", "c", "d"):
        b.add(n, f"worker {n}", role="worker")
    # four workers flipping state simultaneously must all end up waiting
    procs = [subprocess.Popen([sys.executable, "-c",
                               f"import sys; sys.path.insert(0, {HERE!r});"
                               f"from swarm import Board; Board({tmp!r}).patch_member({n!r}, state='waiting', brief_delivered=True)"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
             for n in ("a", "b", "c", "d")]
    for p in procs:
        p.wait()
    roster = b.load()
    check("all four recorded", sorted(roster["members"]), ["a", "b", "c", "d"])
    check("all four waiting",
          {n: m["state"] for n, m in roster["members"].items()},
          {n: "waiting" for n in "abcd"})
    check("all four briefs delivered",
          {n: m.get("brief_delivered") for n, m in roster["members"].items()},
          {n: True for n in "abcd"})

    print("parallel tick — two members run at once, neither double-starts")
    tmp2 = tempfile.mkdtemp(prefix="swarmconc2-")
    try:
        r = run("init", "--root", tmp2, "--title", "two up")
        run("add", "--root", tmp2, "--name", "producer", "--brief", "own work/producer.txt then @consumer")
        run("add", "--root", tmp2, "--name", "consumer", "--brief", "verify work/producer.txt then @coordinator [done]")
        r = tick(tmp2, 2)   # both are undelivered -> both start together
        out = json.loads(r.stdout)
        check("both started concurrently", sorted(x["name"] for x in out if x.get("started")),
              ["consumer", "producer"])
        b2 = Board(tmp2)
        states = {n: m["state"] for n, m in b2.load()["members"].items()}
        # In star mode the stub never mentions a peer, so the pair cannot ring
        # each other awake. Using the chain stub here made this assertion flaky
        # (1 run in 5): consumer's [blocked] bounce wakes producer, whose [done]
        # wakes consumer again -- a mutual-mention livelock, not a protocol bug.
        check("both parked after", states, {"producer": "waiting", "consumer": "waiting"})
        r = tick(tmp2, 2)
        out = json.loads(r.stdout)
        started = [x["name"] for x in out if x.get("started")]
        check("star topology terminates", started, [])

        print("parallel tick — chain stub reproduces the livelock")
        tmp3 = tempfile.mkdtemp(prefix="swarmconc3-")
        try:
            run("init", "--root", tmp3, "--title", "chain ring")
            run("add", "--root", tmp3, "--name", "producer", "--brief", "own work/producer.txt then @consumer")
            run("add", "--root", tmp3, "--name", "consumer", "--brief", "verify work/producer.txt then @coordinator [done]")
            tick3 = [sys.executable, SWARM, "tick", "--root", tmp3, "--max", "2",
                     "--cmd", f"bash {STUB} --name {{name}} --prompt {{prompt}} --root {{root}} --mode chain"]
            run(*tick3[2:])
            b3 = Board(tmp3)
            b3.post("coordinator", "@producer @consumer [nudge] rerun everything")
            before = b3.head()
            for _ in range(4):
                subprocess.run(tick3, capture_output=True, text=True)
            b3 = Board(tmp3)
            check("peer mentions cause extra turns", b3.head() > before + 2, True)
        finally:
            shutil.rmtree(tmp3, ignore_errors=True)
    finally:
        shutil.rmtree(tmp2, ignore_errors=True)

    print("failed worker turn — brief and addressed post remain retryable")
    tmp4 = tempfile.mkdtemp(prefix="swarmfail-")
    try:
        b4 = Board(tmp4); b4.init("retry failed turn")
        b4.add("solo", "read your brief, then stop")
        crash_cmd = "python3 -c 'import os, signal; os.kill(os.getpid(), signal.SIGKILL)'"
        fail_cmd = "python3 -c 'import sys; sys.exit(23)'"
        ok_cmd = "python3 -c 'print(\"completed\")'"
        def retry_tick(cmd):
            r = run("tick", "--root", tmp4, "--max", "1", "--cmd", cmd)
            check("tick command returned", r.returncode, 0)
            return json.loads(r.stdout)

        first = retry_tick(crash_cmd)
        check("brief worker killed by signal", first[0]["rc"], -9)
        check("failed brief not marked delivered",
              bool(b4.load()["members"]["solo"].get("brief_delivered")), False)
        # A failure now sets a retry deadline, so the member is skipped until it
        # passes. Clear it the way the passage of time would, then the retry must
        # behave exactly as before -- backoff delays a retry, it never drops one.
        check("a failed member is held back by a retry deadline",
              b4.ready("solo"), False)
        b4.patch_member("solo", retry_after=0)
        check("and is retryable once the deadline passes", b4.ready("solo"), True)
        again = retry_tick(ok_cmd)
        check("brief retried successfully", again[0]["rc"], 0)
        check("successful brief now delivered",
              b4.load()["members"]["solo"].get("brief_delivered"), True)

        msg = b4.post("coordinator", "@solo inspect this item")
        cursor_before = b4.cursor("solo")
        failed_post = retry_tick(fail_cmd)
        check("addressed turn failed", failed_post[0]["rc"], 23)
        check("failed post did not advance cursor", b4.cursor("solo"), cursor_before)
        check("same post still wakes worker",
              [m["seq"] for m in b4.waking_messages("solo")], [msg["seq"]])
        # The second consecutive failure also sets a deadline. Passing it must
        # not lose the post -- the retry is delayed, never dropped.
        b4.patch_member("solo", retry_after=0)
        retried_post = retry_tick(ok_cmd)
        check("addressed post retried successfully", retried_post[0]["rc"], 0)
        check("successful retry consumed post", b4.cursor("solo"), msg["seq"])
        final = retry_tick(ok_cmd)
        check("no duplicate turn after successful retry", final[0]["started"], False)
    finally:
        shutil.rmtree(tmp4, ignore_errors=True)

    print("ticker crash — no duplicate while orphaned worker runs or after it exits")
    tmp5 = tempfile.mkdtemp(prefix="swarmrestart-")
    ticker = None
    try:
        b5 = Board(tmp5); b5.init("restart in flight")
        b5.add("solo", "stub worker")
        event_path = Path(tmp5) / "events"
        worker = ("import os,time;from pathlib import Path;"
                  f"p=Path({str(event_path)!r});"
                  "f=p.open('a');f.write('start\\n');f.close();"
                  "time.sleep(1);"
                  "f=p.open('a');f.write('finish\\n');f.close()")
        command = f"{sys.executable} -c {shlex.quote(worker)}"
        ticker_args = [sys.executable, os.path.join(HERE, "swarm_ticker.py"),
                       "--root", tmp5, "--once", "--quiet", "--max", "1",
                       "--cmd", command]
        ticker = subprocess.Popen(ticker_args, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, start_new_session=True)
        for _ in range(100):
            if event_path.exists() and "start" in event_path.read_text():
                break
            time.sleep(0.02)
        else:
            raise RuntimeError("worker did not start in 2 seconds")
        overlap = subprocess.run(ticker_args, capture_output=True, text=True, timeout=3)
        check("overlap tick stays quiet", (overlap.returncode, overlap.stdout), (0, ""))
        os.kill(ticker.pid, signal.SIGKILL)
        ticker.wait(timeout=3)
        restarted = subprocess.run(ticker_args, capture_output=True, text=True, timeout=3)
        check("restart cannot start another worker", (restarted.returncode, restarted.stdout),
              (0, ""))
        check("only one worker started", event_path.read_text().count("start"), 1)
        for _ in range(100):
            if "finish" in event_path.read_text():
                break
            time.sleep(0.02)
        else:
            raise RuntimeError("orphaned worker did not finish in 2 seconds")
        # The finish marker is written just before process exit. Wait for the
        # inherited lock to be released, or the next tick can still see it busy.
        with open(os.path.join(tmp5, "members", "solo", "lock")) as member_lock:
            for _ in range(100):
                try:
                    fcntl.flock(member_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(member_lock.fileno(), fcntl.LOCK_UN)
                    break
                except BlockingIOError:
                    time.sleep(0.02)
            else:
                raise RuntimeError("orphaned worker lock not released in 2 seconds")
        orphan = subprocess.run(ticker_args, capture_output=True, text=True, timeout=3)
        check("unknown outcome alarms once", orphan.returncode, 1)
        check("alarm identifies orphaned worker",
              json.loads(orphan.stdout)["members"], ["solo"])
        quiet = subprocess.run(ticker_args, capture_output=True, text=True, timeout=3)
        check("unchanged orphan does not spam", (quiet.returncode, quiet.stdout), (0, ""))
        check("no duplicate after worker exits", event_path.read_text().count("start"), 1)
    finally:
        if ticker is not None:
            try:
                os.killpg(ticker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            ticker.communicate(timeout=3)
        shutil.rmtree(tmp5, ignore_errors=True)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print()
print("a permanently failing member must not starve the rest of the board")
# The wedge: `_park` on failure returned the member to `waiting`, so ready() was
# true again and roster-order selection gave it the same slot every tick. With
# --max 1 one broken member held the only slot forever and no healthy member
# ever ran (reproduced live: member "a" started 4 times, "b" never).
tmp6 = tempfile.mkdtemp(prefix="swarm-starve-")
try:
    b = Board(tmp6)
    b.init("starvation")
    b.add("a", "fails every time")
    b.add("b", "would succeed")
    b.post("human", "@a go")
    b.post("human", "@b go")
    cmd = ("bash -c 'if [ {name} = a ]; then echo boom; exit 1; "
           "else echo fine_{name}; fi'")

    def tick():
        r = run("tick", "--root", tmp6, "--max", "1", "--cmd", cmd)
        return json.loads(r.stdout or "[]")

    started = []
    for _ in range(4):
        started += [x["name"] for x in tick() if x.get("started")]
    check("the failing member is not retried on every tick",
          started.count("a") <= 2, True)
    check("the healthy member gets a turn", "b" in started, True)
    m = Board(tmp6).load()["members"]["a"]
    check("the failure is recorded, not silently forgotten",
          m.get("fail_streak", 0) >= 1, True)
    check("a retry deadline is set", int(m.get("retry_after") or 0) > 0, True)

    # Fair ordering: a member carrying failures sorts behind a healthy one.
    # Both need live work for the comparison to mean anything -- `b` already
    # consumed its post above, so re-arm both.
    Board(tmp6).patch_member("a", retry_after=0, fail_streak=5, state="waiting")
    b.post("human", "@a more work")
    b.post("human", "@b more work")
    out = tick()
    check("with both ready, the healthy member goes first",
          [x["name"] for x in out if x.get("started")][:1], ["b"])

    # Sit-out: after FAIL_SIT_OUT_AFTER consecutive failures it parks, and only
    # a post NEWER than the one it failed on brings it back.
    for _ in range(3):
        Board(tmp6).patch_member("a", retry_after=0)
        tick()
    a_state = Board(tmp6).load()["members"]["a"]["state"]
    check("repeated failure parks the member", a_state, "paused")
    check("and a parked member is not started", Board(tmp6).ready("a"), False)
    b.post("human", "@a brand new work")
    check("a post newer than the failure wakes it", Board(tmp6).ready("a"), True)
finally:
    shutil.rmtree(tmp6, ignore_errors=True)

print()
print("the tool path and the CLI path must not disagree")
# They each carried their own copy of the candidate rules and had already
# drifted: the tool path had no narrator debounce, no narrator-last ordering, no
# all-wake breaker, and ran members serially. One planner now serves both.
tmp7 = tempfile.mkdtemp(prefix="swarm-parity-")
try:
    import swarm as _eng

    def seed(root):
        b = Board(root); b.init("parity")
        b.add("w1", "work")
        b.add("narrator", "narrate", role="narrator")
        b.add("amb", "ambient", wake_mode="all")
        b.post("human", "@w1 @narrator @amb go")
        return b

    b7 = seed(tmp7)
    plan = _eng.plan_tick(b7, max_n=3)
    # narrator must be ordered last so workers get the slots first
    check("narrator is ordered behind workers", plan["batch"][-1], "narrator")
    check("the planner is the only implementation",
          _eng.plan_tick.__doc__.count("ONLY place"), 1)

    # The CLI and the tool must produce the same batch for the same board state.
    tmp8 = tempfile.mkdtemp(prefix="swarm-parity2-")
    try:
        seed(tmp8)
        cli = run("tick", "--root", tmp8, "--max", "2", "--dry-run",
                  "--cmd", "true")
        cli_names = [x["name"] for x in json.loads(cli.stdout or "[]")]
        b8 = Board(tmp8)
        tool_plan = _eng.plan_tick(b8, max_n=2, dry_run=True)
        check("CLI dry-run and the tool plan agree", cli_names, tool_plan["batch"])
    finally:
        shutil.rmtree(tmp8, ignore_errors=True)

    # A dry run must be a PREVIEW, not a quiet tick. Both defects here were
    # introduced by the shared-planner extraction itself: it skipped ready() in
    # the preview (over-reporting idle members) and harvested before checking
    # dry_run (writing cursor + posts during a "dry" run).
    tmp8b = tempfile.mkdtemp(prefix="swarm-parity3-")
    try:
        b8b = Board(tmp8b); b8b.init("parity3")
        b8b.add("busy", "has work")
        b8b.add("idle", "nothing to do")
        b8b.patch_member("idle", brief_delivered=True, state="waiting")
        b8b.post("human", "@busy only busy")
        check("setup: the idle member has no work", b8b.ready("idle"), False)
        dry_plan = _eng.plan_tick(b8b, max_n=5, dry_run=True)
        check("a dry run does not over-report idle members",
              dry_plan["batch"], ["busy"])
        head_before = b8b.head()
        _eng.plan_tick(b8b, max_n=5, dry_run=True)
        check("a dry run appends nothing to the board",
              Board(tmp8b).head(), head_before)
    finally:
        shutil.rmtree(tmp8b, ignore_errors=True)
finally:
    shutil.rmtree(tmp7, ignore_errors=True)

print()
print("a bad --cmd template must not kill the tick")
tmp9 = tempfile.mkdtemp(prefix="swarm-tpl-")
try:
    b9 = Board(tmp9); b9.init("tpl")
    b9.add("w1", "work"); b9.add("w2", "work")
    b9.post("human", "@w1 @w2 go")
    # A stray single brace used to raise KeyError at the .format() call, outside
    # any handler, taking down every member in the tick with it.
    bad = "bash -c 'echo {name} {prompt} {root} {oops}'"
    r = run("tick", "--root", tmp9, "--max", "2", "--cmd", bad)
    check("the tick itself survives a bad template", r.returncode, 0)
    out = json.loads(r.stdout or "[]")
    check("both members are reported, neither vanishes", len(out), 2)
    check("the failure names the template problem",
          all("bad --cmd template" in (x.get("reason") or "") for x in out), True)
    check("and tells you how to fix it",
          all("doubled" in (x.get("hint") or "") for x in out), True)

    # A good template after a bad one must still work: no stuck state.
    b9.patch_member("w1", state="waiting", retry_after=0)
    b9.patch_member("w2", state="waiting", retry_after=0)
    ok = run("tick", "--root", tmp9, "--max", "1", "--cmd", "bash -c 'echo fine_{name}'")
    good = json.loads(ok.stdout or "[]")
    check("a valid template still runs afterwards",
          any(x.get("started") for x in good), True)
finally:
    shutil.rmtree(tmp9, ignore_errors=True)

print()
print("one member's exception must not destroy the batch")
# `pool.map` re-raises in the caller. A run_worker that escaped its own handlers
# therefore aborted the tick AND discarded results for members that had already
# run and posted. Found while verifying premise P4 for a review prompt -- the
# premise ("run_worker catches its own exceptions") was false.
tmp10 = tempfile.mkdtemp(prefix="swarm-batch-")
try:
    b10 = Board(tmp10); b10.init("batch")
    b10.add("boom", "explodes")
    b10.add("fine", "works")
    b10.post("human", "@boom @fine go")
    real = _eng.run_worker

    def explosive(board, name, cmd_template, dry_run=False, backend="process"):
        if name == "boom":
            raise RuntimeError("simulated explosion")
        return real(board, name, cmd_template, dry_run=dry_run, backend=backend)

    _eng.run_worker = explosive
    try:
        out = _eng.run_batch(b10, ["boom", "fine"], "bash -c 'echo ok_{name}'")
    finally:
        _eng.run_worker = real
    by = {r["name"]: r for r in out}
    check("the healthy member still runs", by["fine"].get("started"), True)
    check("and its result is not discarded", by["fine"].get("rc"), 0)
    check("the failing member is reported, not raised", by["boom"].get("started"), False)
    check("the failure names the exception",
          "simulated explosion" in (by["boom"].get("reason") or ""), True)
    check("the failed member stays startable",
          Board(tmp10).load()["members"]["boom"].get("state"), "waiting")
finally:
    shutil.rmtree(tmp10, ignore_errors=True)

print()
print("a dry run must not mutate, and failures must not mask their cause")
# Every claim below was found by independent review (Fable/Sol/Neon round 7) and
# reproduced here before being fixed. `ready()` clearing a sit-out and
# `waking_messages()` resetting a streak are both WRITES, so a preview that ran
# them un-paused members and erased the circuit breaker's evidence.
tmp11 = tempfile.mkdtemp(prefix="swarm-preview-")
try:
    b11 = Board(tmp11); b11.init("preview"); b11.add("w1", "work")
    for i in range(3):
        b11.post("human", f"note {i}")
    b11.patch_member("w1", state="paused", fail_streak=3, fail_seq=2)
    before = json.dumps(Board(tmp11).load()["members"]["w1"], sort_keys=True)
    _eng.plan_tick(b11, max_n=1, dry_run=True)
    after = json.dumps(Board(tmp11).load()["members"]["w1"], sort_keys=True)
    check("a dry run leaves a paused member paused", after, before)

    pp = os.path.join(tmp11, "members", "w1", "prompt.md")
    had = os.path.exists(pp)
    b11.patch_member("w1", state="waiting", fail_streak=0, fail_seq=0)
    _eng.run_worker(b11, "w1", "echo {name}", dry_run=True)
    check("a dry run writes no prompt file", (had, os.path.exists(pp)), (had, had))
finally:
    shutil.rmtree(tmp11, ignore_errors=True)

tmp12 = tempfile.mkdtemp(prefix="swarm-clear-")
try:
    b12 = Board(tmp12); b12.init("clear"); b12.add("w1", "work")
    b12.patch_member("w1", fail_streak=5, retry_after=2 ** 40)
    _eng._park(b12, "w1", b12.head(), 0, "worker")
    m = Board(tmp12).load()["members"]["w1"]
    # Without the reset the streak accumulates across unrelated failures and the
    # backoff cap is reached early; observed 30, 60, 120, then 30 again.
    check("a success clears the failure streak", m.get("fail_streak"), 0)
    check("a success clears the retry deadline", m.get("retry_after"), 0)
finally:
    shutil.rmtree(tmp12, ignore_errors=True)

tmp13 = tempfile.mkdtemp(prefix="swarm-diag-")
try:
    b13 = Board(tmp13); b13.init("diag"); b13.add("w1", "work")
    b13.post("human", "@w1 go")
    # An unmatched quote raised ValueError from shlex.split, then the `finally`
    # raised UnboundLocalError for `rc`, losing the real cause AND skipping _park.
    bad = _eng.run_worker(b13, "w1", "bash -c 'unclosed", backend="process")
    check("an unrunnable template reports its real cause",
          "cannot run template" in (bad.get("stderr") or ""), True)
    check("and the member is parked with a failure recorded",
          Board(tmp13).load()["members"]["w1"].get("fail_streak"), 1)
    # {name.foo} raises AttributeError, which the old KeyError/IndexError/ValueError
    # tuple did not catch.
    b13.patch_member("w1", state="waiting", fail_streak=0, retry_after=0)
    attr = _eng.run_worker(b13, "w1", "echo {name.foo}", backend="process")
    check("an attribute-access template is caught too",
          "bad --cmd template" in (attr.get("reason") or ""), True)
finally:
    shutil.rmtree(tmp13, ignore_errors=True)

tmp14 = tempfile.mkdtemp(prefix="swarm-systemexit-")
try:
    b14 = Board(tmp14); b14.init("sysexit")
    b14.add("quitter", "x"); b14.add("fine", "y")
    b14.post("human", "@quitter @fine go")
    real14 = _eng.run_worker

    def exitish(board, name, cmd_template, dry_run=False, backend="process"):
        if name == "quitter":
            raise SystemExit("policy refusal")
        return real14(board, name, cmd_template, dry_run=dry_run, backend=backend)

    _eng.run_worker = exitish
    try:
        out14 = _eng.run_batch(b14, ["quitter", "fine"], "bash -c 'echo ok_{name}'")
    finally:
        _eng.run_worker = real14
    by14 = {r["name"]: r for r in out14}
    # SystemExit is not an Exception, so it escaped pool.map and lost `fine`.
    check("a SystemExit does not abort collection", len(out14), 2)
    check("the sibling still completes", by14["fine"].get("rc"), 0)
finally:
    shutil.rmtree(tmp14, ignore_errors=True)

tmp15 = tempfile.mkdtemp(prefix="swarm-sitout-")
try:
    b15 = Board(tmp15); b15.init("sitout"); b15.add("w1", "work")
    for i in range(5):
        b15.post("human", f"note {i}")
    _eng.run_worker(b15, "w1", "bash -c 'exit 1'", backend="process")
    m15 = Board(tmp15).load()["members"]["w1"]
    # `fail_seq` used to be `last + 1`, where `last` is the highest seq that went
    # into the prompt -- often well below head. Since `ready()` releases a paused
    # member when `head() > fail_seq`, a post that already existed BEFORE the
    # failure released the sit-out immediately: the guard was inert.
    check("fail_seq records the head at failure, not last+1",
          m15.get("fail_seq"), b15.head())
    for _ in range(3):
        Board(tmp15).patch_member("w1", retry_after=0)
        _eng.run_worker(Board(tmp15), "w1", "bash -c 'exit 1'", backend="process")
    check("repeated failure parks the member",
          Board(tmp15).load()["members"]["w1"].get("state"), "paused")
    check("and existing history does not release the sit-out",
          Board(tmp15).ready("w1", mutate=False), False)
    b15.post("human", "@w1 genuinely new work")
    check("but a genuinely newer post does",
          Board(tmp15).ready("w1", mutate=False), True)
finally:
    shutil.rmtree(tmp15, ignore_errors=True)

tmp16 = tempfile.mkdtemp(prefix="swarm-stablesort-")
try:
    b16 = Board(tmp16); b16.init("stable")
    b16.add("broken", "fails"); b16.add("ok1", "fine")
    b16.post("human", "@broken @ok1 go")
    # A paused member whose sit-out is about to clear: `ready()` zeroes its
    # fail_streak on disk, so sorting on the pre-ready snapshot used a stale
    # streak and the next tick could reorder.
    b16.patch_member("broken", state="paused", fail_streak=9, fail_seq=0)
    first = _eng.plan_tick(b16, max_n=2, dry_run=True)["batch"]
    second = _eng.plan_tick(b16, max_n=2, dry_run=True)["batch"]
    check("two identical dry runs pick the same batch", second, first)
finally:
    shutil.rmtree(tmp16, ignore_errors=True)

tmp17 = tempfile.mkdtemp(prefix="swarm-stall-")
try:
    b17 = Board(tmp17); b17.init("stall"); b17.add("w1", "work")
    b17.post("human", "@w1 go")

    def stall_kind():
        return _eng.plan_tick(Board(tmp17), max_n=0, dry_run=True)["idle"]["kind"]

    # `quiescent` must NOT alarm: a finished swarm and a deadlocked one are
    # mechanically identical, so it reports which rather than deciding.
    b17.set_cursor("w1", b17.head())
    b17.patch_member("w1", brief_delivered=True, state="waiting")
    check("a finished board is quiescent", stall_kind(), "quiescent")
    # An orphan is `working` with no nonce: nothing will ever finish it. It must
    # be checked BEFORE "running", or the failure hides behind a healthy state.
    b17.patch_member("w1", state="working", turn_nonce="")
    check("working with no nonce reads as orphaned", stall_kind(), "orphaned")
    # A live nonce is genuine work, not a stall.
    b17.patch_member("w1", turn_nonce="abc123")
    check("a live turn reads as running", stall_kind(), "running")
    b17.patch_member("w1", turn_nonce="")
    # Dead letter: a mention of a killed member can never be acted on. Rewind the
    # cursor first -- the earlier assertions consumed the mention, and a member
    # that has already read a message has no dead letter pending for it.
    b17.set_cursor("w1", 1)
    b17.patch_member("w1", state="waiting", killed=True)
    broken = _eng.plan_tick(Board(tmp17), max_n=0, dry_run=True)["idle"]
    check("a mention of a killed member is a dead letter",
          broken["kind"], "dead_letter")
    check("and it names the message", broken["dead_letters"][0]["seq"], 2)
finally:
    shutil.rmtree(tmp17, ignore_errors=True)

tmp18 = tempfile.mkdtemp(prefix="swarm-stallexit-")
try:
    b18 = Board(tmp18); b18.init("exit"); b18.add("w1", "work")
    b18.post("human", "@w1 go")

    def stall_rc():
        r = subprocess.run([sys.executable, SWARM, "stall", "--root", tmp18],
                           capture_output=True, text=True, timeout=30)
        return r.returncode

    b18.set_cursor("w1", b18.head())
    b18.patch_member("w1", brief_delivered=True)
    check("a quiescent board exits 0", stall_rc(), 0)
    b18.patch_member("w1", state="working", turn_nonce="")
    check("an alarm exits non-zero for cron", stall_rc(), 1)
finally:
    shutil.rmtree(tmp18, ignore_errors=True)

print()
print("a timestamped storm must be caught by the LIVE poll loop, not just the predicate")
# The round-5 fix for this was dead code: `_looks_like_loop` was only reached in
# the `elif` branch where content had STOPPED changing, so a storm whose every
# line carries a timestamp reset `last_change` on every poll and was never caught.
# Testing the predicate alone passed; testing through wait_turn is what exposes it.
tmp19 = tempfile.mkdtemp(prefix="swarm-storm-")
try:
    import tmuxrun as _tmuxrun
    log19 = os.path.join(tmp19, "turn.log")
    open(log19, "w").close()
    stop19 = [False]

    def storm19():
        i = 0
        while not stop19[0] and i < 200000:
            with open(log19, "a") as f:
                f.write(f"{time.time():.6f} retry {i} rate limited\n")
            i += 1

    import threading
    th19 = threading.Thread(target=storm19, daemon=True)
    th19.start()
    t0 = time.time()
    res19 = _tmuxrun.wait_turn(tmp19, timeout=20, poll=0.2, nonce="n",
                               stall_floor=1.5)
    stop19[0] = True
    check("a timestamped storm is caught", res19.get("reason"), "turn stalled")
    check("and caught promptly, not at the timeout",
          round(time.time() - t0) < 15, True)
finally:
    shutil.rmtree(tmp19, ignore_errors=True)

tmp20 = tempfile.mkdtemp(prefix="swarm-slow-")
try:
    log20 = os.path.join(tmp20, "turn.log")
    open(log20, "w").close()
    stop20 = [False]

    def slow20():
        i = 0
        while not stop20[0] and i < 200:
            with open(log20, "a") as f:
                f.write(f"progress line {i}\n")
            i += 1
            time.sleep(0.2)

    import threading
    th20 = threading.Thread(target=slow20, daemon=True)
    th20.start()
    res20 = _tmuxrun.wait_turn(tmp20, timeout=8, poll=0.2, nonce="n",
                               stall_floor=1.5)
    stop20[0] = True
    # Diverse slow progress is a WORKING turn. Killing it loses real work, so it
    # must reach its own timeout instead of a "stalled" verdict.
    check("slow diverse progress is not called a stall",
          res20.get("reason"), "turn timeout")
finally:
    shutil.rmtree(tmp20, ignore_errors=True)

tmp21 = tempfile.mkdtemp(prefix="swarm-ownout-")
try:
    b21 = Board(tmp21); b21.init("ownout"); b21.add("w1", "work")
    b21.post("human", "@w1 go")
    _eng.run_worker(b21, "w1", "bash -c 'echo RESOURCE_EXHAUSTED quota >&2; exit 1'",
                    backend="process")
    k1 = Board(tmp21).load()["members"]["w1"].get("last_fail_kind")
    Board(tmp21).patch_member("w1", retry_after=0)
    b21.post("human", "@w1 again")
    _eng.run_worker(Board(tmp21), "w1", "bash -c 'echo ordinary failure >&2; exit 1'",
                    backend="process")
    k2 = Board(tmp21).load()["members"]["w1"].get("last_fail_kind")
    # `_park` runs in `finally`, but turn.log is appended AFTER it, so reading
    # the log there classified the PREVIOUS turn. The first failure's "quota"
    # leaked into the second, unrelated one.
    check("a failure classifies its own output, not the last turn's", k1, "quota")
    check("and a later plain error does not inherit it", k2, "error")
finally:
    shutil.rmtree(tmp21, ignore_errors=True)

tmp22 = tempfile.mkdtemp(prefix="swarm-reconcile-")
try:
    b22 = Board(tmp22); b22.init("rec"); b22.add("w1", "work")
    b22.post("human", "@w1 go")
    b22.patch_member("w1", state="paused", fail_streak=3, fail_seq=2,
                     retry_after=2 ** 40, last_fail_kind="quota")
    # `ready()`'s docstring and the failure path both promise that an explicit
    # reconcile clears the sit-out. Refusing a paused member made the documented
    # remedy unreachable except by hand-editing the roster.
    r22 = subprocess.run([sys.executable, SWARM, "reconcile", "--root", tmp22,
                          "--name", "w1"], capture_output=True, text=True, timeout=30)
    out22 = json.loads(r22.stdout or "{}")
    check("reconcile accepts a paused member", out22.get("reconciled"), True)
    m22 = Board(tmp22).load()["members"]["w1"]
    check("and clears the failure record", (m22.get("fail_streak"), m22.get("retry_after")),
          (0, 0))
    check("leaving it runnable again", m22.get("state"), "waiting")
finally:
    shutil.rmtree(tmp22, ignore_errors=True)

tmp23 = tempfile.mkdtemp(prefix="swarm-busy-")
try:
    b23 = Board(tmp23); b23.init("busy"); b23.add("w1", "work")
    b23.post("human", "@w1 go")
    # rc=3 is the turn script's "member lock busy, nothing started" marker. It is
    # not a failure of the work: nothing ran and nothing was consumed, so
    # recording a streak would back off a healthy member for a transient lock.
    real23 = _eng.run_worker

    def busyish(board, name, cmd_template, dry_run=False, backend="process"):
        board.patch_member(name, state="working", turn_nonce="n1")
        return {"name": name, "started": False, "busy": True, "rc": 3,
                "reason": "member lock busy; another turn held it"}
    _eng.run_worker = busyish
    try:
        _eng.run_batch(b23, ["w1"], "true", backend="tmux")
    finally:
        _eng.run_worker = real23
    m23 = Board(tmp23).load()["members"]["w1"]
    check("a busy lock leaves no failure streak", int(m23.get("fail_streak") or 0), 0)
    check("and sets no retry deadline", int(m23.get("retry_after") or 0), 0)
finally:
    shutil.rmtree(tmp23, ignore_errors=True)

tmp24 = tempfile.mkdtemp(prefix="swarm-tplbackoff-")
try:
    b24 = Board(tmp24); b24.init("tplbo"); b24.add("w1", "work")
    b24.post("human", "@w1 go")
    # A bad template is DETERMINISTIC: retrying it every tick burns a slot on a
    # failure that cannot change. It was the one failure kind that never backed
    # off, so a typo in --cmd retried forever.
    _eng.run_worker(b24, "w1", "echo {oops}", backend="process")
    m24 = Board(tmp24).load()["members"]["w1"]
    check("a bad template records a failure", m24.get("fail_streak"), 1)
    check("and is classified as config, not a transient error",
          m24.get("last_fail_kind"), "config")
    check("and sets a retry deadline", int(m24.get("retry_after") or 0) > 0, True)
    for _ in range(3):
        Board(tmp24).patch_member("w1", retry_after=0)
        _eng.run_worker(Board(tmp24), "w1", "echo {oops}", backend="process")
    check("repeated bad-template failures park the member",
          Board(tmp24).load()["members"]["w1"].get("state"), "paused")
finally:
    shutil.rmtree(tmp24, ignore_errors=True)

tmp25 = tempfile.mkdtemp(prefix="swarm-pending-")
try:
    b25 = Board(tmp25); b25.init("pend"); b25.add("w1", "work")
    b25.post("human", "@w1 go")
    # `fail_seq` must equal head, or `ready()` legitimately releases the sit-out
    # because it treats anything newer as fresh work.
    b25.patch_member("w1", state="paused", fail_streak=3, fail_seq=b25.head())
    r25 = subprocess.run([sys.executable, SWARM, "pending", "--root", tmp25,
                          "--name", "w1"], capture_output=True, text=True, timeout=30)
    out25 = json.loads(r25.stdout or "{}")
    # A paused member with a full queue reads as "about to run" unless the
    # command says otherwise.
    check("pending reports the member as not ready", out25.get("ready"), False)
    check("and says why it is blocked", "paused" in (out25.get("blocked") or ""), True)
finally:
    shutil.rmtree(tmp25, ignore_errors=True)

tmp26 = tempfile.mkdtemp(prefix="swarm-shape-")
try:
    b26 = Board(tmp26); b26.init("shape"); b26.add("w1", "work")
    b26.set_cursor("w1", b26.head())
    b26.patch_member("w1", brief_delivered=True)
    r26 = subprocess.run([sys.executable, SWARM, "tick", "--root", tmp26,
                          "--max", "1", "--dry-run", "--cmd", "true"],
                         capture_output=True, text=True, timeout=30)
    out26 = json.loads(r26.stdout or "[]")
    # A preview used to print bare `[]` while a real tick printed one
    # "nothing ready" entry, so a caller saw a different JSON type for the same
    # situation depending on which mode it used.
    check("an empty preview is not a bare empty list", len(out26), 1)
    check("and names the situation", out26[0].get("reason"), "nothing ready")
finally:
    shutil.rmtree(tmp26, ignore_errors=True)

if FAILS:
    print(f"{len(FAILS)} FAILURES: {FAILS}")
    sys.exit(1)
print("all concurrency checks passed")
