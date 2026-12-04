#!/usr/bin/env python3
"""Tests for README.md engine gaps: set_title, member_status, fork, join.

Zero inference, isolated tempdirs, exercises both Python API and engine.py CLI.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SWARM = os.path.join(HERE, "swarm.py")
sys.path.insert(0, HERE)
from swarm import Board, build_prompt  # noqa: E402

FAILS = []


def check(label, got, want):
    if got != want:
        FAILS.append(f"{label}: got {got!r} want {want!r}")
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


def run(*args):
    return subprocess.run([sys.executable, SWARM, *args], capture_output=True, text=True)


def expect_raises(label, exc_types, fn):
    try:
        fn()
        check(label, False, True)
    except exc_types:
        check(label, True, True)


tmp = tempfile.mkdtemp(prefix="swarm-gaps-")
try:
    # =========================================================================
    # 1. Board.set_title + CLI `title`
    # =========================================================================
    print("set_title — Python API and CLI")
    troot = os.path.join(tmp, "title")
    b = Board(troot)
    b.init("initial title")
    res = b.set_title("  Release 42  ")
    check("set_title returns stripped title and root", res, {"title": "Release 42", "root": b.root})
    check("set_title persists in members.json", b.load()["title"], "Release 42")

    expect_raises("set_title rejects empty string", ValueError, lambda: b.set_title(""))
    expect_raises("set_title rejects whitespace-only", ValueError, lambda: b.set_title("   \t\n "))
    check("failed set_title preserves existing title", b.load()["title"], "Release 42")

    r = run("title", "--root", troot, "--title", "CLI Title v2")
    check("CLI title exits 0", r.returncode, 0)
    check("CLI title outputs JSON", json.loads(r.stdout), {"title": "CLI Title v2", "root": b.root})
    check("CLI title persists", b.load()["title"], "CLI Title v2")

    r = run("title", "--root", troot, "--title", "   ")
    check("CLI title rejects blank", r.returncode != 0, True)
    check("CLI blank title leaves board unchanged", b.load()["title"], "CLI Title v2")

    # =========================================================================
    # 2. Board.member_status + CLI `read --status`
    # =========================================================================
    print("member_status — structured read-only status & filtering")
    sroot = os.path.join(tmp, "status")
    sb = Board(sroot)
    sb.init("status board")
    sb.create_channel("api", "API lane")
    sb.create_channel("qa", "QA lane")
    sb.add("alpha", "own api", channels=["api"], model="claude-opus", runner="anthropic",
           readonly=False, parent="coordinator")
    sb.add("beta", "verify api", role="auditor", channels=["qa"], model="gpt-5", runner="openai",
           readonly=True, parent="alpha")
    sb.add("gamma", "all-mode watcher", channels=["api"], wake_mode="all")

    # Set up pending work, failure fields, and all_wake_streak to verify reporting & purity
    sb.patch_member("alpha", brief_delivered=True, fail_streak=2,
                    last_fail_kind="quota", retry_after=int(time.time()) + 300)
    sb.patch_member("beta", brief_delivered=True, state="paused",
                    fail_streak=3, last_fail_kind="error", fail_seq=sb.head())
    sb.patch_member("gamma", brief_delivered=True, all_wake_streak=4)
    sb.set_cursor("alpha", sb.head())
    sb.set_cursor("gamma", sb.head())
    sb.post("coordinator", "@alpha please fix #1")

    st = sb.member_status()
    check("status top-level keys",
          sorted(st.keys()), ["channels", "head", "idle", "members", "title"])
    check("status title", st["title"], "status board")
    check("status head", st["head"], sb.head())
    check("status channels sorted", st["channels"], ["api", "qa"])
    check("status idle has kind", st["idle"]["kind"], "paused")
    check("status member order", [m["name"] for m in st["members"]], ["alpha", "beta", "gamma"])

    expected_fields = sorted([
        "name", "role", "state", "killed", "cursor", "wake_pending",
        "brief_delivered", "wake_mode", "channels", "model", "runner",
        "readonly", "added_by", "forked_from", "resume", "last_session_id",
        "fail_streak", "last_fail_kind", "retry_after", "workspace",
        # Derived, never stored: a parked member with nothing addressed to it
        # has finished its work. `waiting` alone cannot say that.
        "done",
    ])
    alpha_st = st["members"][0]
    check("member entry has all 21 required keys", sorted(alpha_st.keys()), expected_fields)
    check("alpha wake_pending == 1", alpha_st["wake_pending"], 1)
    check("alpha model & runner", (alpha_st["model"], alpha_st["runner"]), ("claude-opus", "anthropic"))
    check("alpha fail_streak & kind", (alpha_st["fail_streak"], alpha_st["last_fail_kind"]), (2, "quota"))
    check("alpha retry_after > 0", alpha_st["retry_after"] > 0, True)
    check("alpha workspace mode", alpha_st["workspace"], "inherit")
    check("alpha forked_from default empty", alpha_st["forked_from"], "")

    beta_st = st["members"][1]
    check("beta role/readonly/added_by/state",
          (beta_st["role"], beta_st["readonly"], beta_st["added_by"], beta_st["state"]),
          ("auditor", True, "alpha", "paused"))

    # Pure read guarantee: paused state and all_wake_streak were NOT mutated
    check("member_status does not unpause beta", sb.load()["members"]["beta"]["state"], "paused")
    check("member_status does not reset gamma all_wake_streak",
          sb.load()["members"]["gamma"].get("all_wake_streak"), 4)

    # Coordinator sees all members; named member filters to itself; unknown raises ValueError
    check("as_agent='coordinator' returns all",
          [m["name"] for m in sb.member_status("coordinator")["members"]],
          ["alpha", "beta", "gamma"])
    check("as_agent='beta' filters to beta",
          [m["name"] for m in sb.member_status("beta")["members"]], ["beta"])
    expect_raises("unknown as_agent raises ValueError", ValueError,
                  lambda: sb.member_status("ghost"))

    # CLI read --status
    r = run("read", "--root", sroot, "--status")
    check("CLI read --status exits 0", r.returncode, 0)
    cli_st = json.loads(r.stdout)
    check("CLI read --status matches Python API",
          [m["name"] for m in cli_st["members"]], ["alpha", "beta", "gamma"])

    r = run("read", "--root", sroot, "--status", "--as", "alpha")
    check("CLI read --status --as alpha exits 0", r.returncode, 0)
    check("CLI read --status --as alpha filtered",
          [m["name"] for m in json.loads(r.stdout)["members"]], ["alpha"])

    r = run("read", "--root", sroot, "--status", "--as", "ghost")
    check("CLI read --status --as unknown exits non-zero", r.returncode != 0, True)

    # =========================================================================
    # 3. fork support in Board.add + fork_context.md + build_prompt + CLI --fork
    # =========================================================================
    print("fork — member fork, channel inheritance, bounded turn.log, coordinator fork, CLI")
    froot = os.path.join(tmp, "fork")
    fb = Board(froot)
    fb.init("fork test")
    fb.create_channel("core", "core engine")
    fb.create_channel("legacy", "old lane")
    fb.create_channel("other", "other lane")
    fb.add("src", "Source brief: own parser and lexer.", channels=["core", "legacy"])
    fb.archive_channel("legacy")

    # Write a >6000 char turn.log for `src` to test 4000-char tail bound
    head_marker = "HEAD_SHOULD_BE_TRUNCATED_MARKER"
    tail_marker = "TAIL_MUST_SURVIVE_MARKER"
    big_log = head_marker + "\n" + ("x" * 5500) + "\n" + tail_marker + "\n"
    with open(os.path.join(fb.member_dir("src"), "turn.log"), "w", encoding="utf-8") as f:
        f.write(big_log)

    # Reject unknown fork source
    expect_raises("fork from unknown member rejected", (SystemExit, ValueError),
                  lambda: fb.add("bad", "nope", fork="nonexistent"))
    check("rejected fork did not add member", "bad" in fb.load()["members"], False)

    # Fork from member `src` without explicit channels -> inherit non-archived only
    fb.add("child1", "Take over parser optimization.", fork="src")
    c1_meta = fb.load()["members"]["child1"]
    check("forked_from recorded in members.json", c1_meta["forked_from"], "src")
    check("inherited non-archived channels only", c1_meta["channels"], ["core"])
    check("forked_from exposed in member_status",
          fb.member_status("child1")["members"][0]["forked_from"], "src")

    fc_path = os.path.join(fb.member_dir("child1"), "fork_context.md")
    check("fork_context.md created", os.path.exists(fc_path), True)
    fc_text = open(fc_path, encoding="utf-8").read()
    check("fork_context includes source brief", "Source brief: own parser and lexer." in fc_text, True)
    check("fork_context includes turn.log tail", tail_marker in fc_text, True)
    check("fork_context drops turn.log head beyond 4000 chars", head_marker in fc_text, False)
    # Tail section itself should be <= 4000 chars (plus small brief + headers)
    check("fork_context total size bounded", len(fc_text) < 4300, True)

    # build_prompt injects `## Forked context (from @src)`
    p_child = build_prompt(fb, "child1", [], fb.load())
    check("build_prompt injects forked context header",
          "## Forked context (from @src)" in p_child, True)
    check("build_prompt injects forked context body", tail_marker in p_child, True)
    p_src = build_prompt(fb, "src", [], fb.load())
    check("non-forked prompt has no forked context section",
          "## Forked context" in p_src, False)

    # Snapshot stability: later edits to src's turn.log do not change child1's fork_context.md
    with open(os.path.join(fb.member_dir("src"), "turn.log"), "a", encoding="utf-8") as f:
        f.write("\nLATER_AFTER_FORK_EVENT\n")
    check("fork_context is a point-in-time snapshot",
          "LATER_AFTER_FORK_EVENT" in open(fc_path, encoding="utf-8").read(), False)

    # Explicit channels override inheritance; explicit [] opts out
    fb.add("child2", "Explicit channel override.", fork="src", channels=["other"])
    check("explicit channels override fork inheritance",
          fb.load()["members"]["child2"]["channels"], ["other"])
    fb.add("child3", "Explicit empty channels.", fork="src", channels=[])
    check("explicit empty channels opt out of fork inheritance",
          fb.load()["members"]["child3"]["channels"], [])

    # Fork from "coordinator" captures last 10 board posts
    croot = os.path.join(tmp, "fork-coord")
    cb = Board(croot)
    cb.init("coord fork test")
    for i in range(1, 13):
        cb.post("coordinator", f"board-msg-{i:02d}")
    cb.add("cfork", "Continue coordinator's thread.", fork="coordinator")
    cf_meta = cb.load()["members"]["cfork"]
    check("coordinator fork records forked_from", cf_meta["forked_from"], "coordinator")
    check("coordinator fork has no inherited channels", cf_meta["channels"], [])
    cf_ctx = open(os.path.join(cb.member_dir("cfork"), "fork_context.md"), encoding="utf-8").read()
    check("coordinator fork includes msg 03..12 (last 10)",
          all(f"board-msg-{i:02d}" in cf_ctx for i in range(3, 13)), True)
    check("coordinator fork excludes oldest 2 posts",
          ("board-msg-01" not in cf_ctx) and ("board-msg-02" not in cf_ctx), True)
    p_cfork = build_prompt(cb, "cfork", [], cb.load())
    check("coordinator fork prompt header",
          "## Forked context (from @coordinator)" in p_cfork, True)

    # CLI add --fork
    r = run("add", "--root", froot, "--name", "clifork",
            "--brief", "CLI forked worker", "--fork", "src")
    check("CLI add --fork exits 0", r.returncode, 0)
    check("CLI add --fork records forked_from",
          fb.load()["members"]["clifork"]["forked_from"], "src")
    check("CLI add --fork inherits non-archived channels",
          fb.load()["members"]["clifork"]["channels"], ["core"])
    check("CLI add --fork writes fork_context.md",
          os.path.exists(os.path.join(fb.member_dir("clifork"), "fork_context.md")), True)

    r = run("add", "--root", froot, "--name", "badcli",
            "--brief", "x", "--fork", "nobody")
    check("CLI add --fork unknown exits non-zero", r.returncode != 0, True)

    # =========================================================================
    # 4. Board.join + CLI `join`
    # =========================================================================
    print("join — Python API and CLI")
    jroot = os.path.join(tmp, "join")
    jb = Board(jroot)
    jb.init("join test")
    jb.create_channel("existing", "already here")
    jb.create_channel("closed", "will archive")
    jb.archive_channel("closed")
    jb.add("w1", "worker one")

    # Join existing channel
    j1 = jb.join("w1", "existing")
    check("join existing channel result",
          j1, {"name": "w1", "channel": "existing", "channels": ["existing"], "created": False})
    check("join persisted on member", jb.load()["members"]["w1"]["channels"], ["existing"])

    # Idempotent re-join
    j1_again = jb.join("w1", "existing")
    check("join existing channel is idempotent",
          j1_again, {"name": "w1", "channel": "existing", "channels": ["existing"], "created": False})

    # Missing channel without create=True fails
    expect_raises("join missing channel without create fails", SystemExit,
                  lambda: jb.join("w1", "missing"))

    # Missing channel with create=True creates and subscribes
    j2 = jb.join("w1", "ops", create=True, topic="operations")
    check("join with create=True result",
          j2, {"name": "w1", "channel": "ops", "channels": ["existing", "ops"], "created": True})
    check("created channel has topic", jb.channels()["ops"]["topic"], "operations")

    # Join already-existing channel with create=True reports created=False
    jb.add("w2", "worker two")
    j3 = jb.join("w2", "ops", create=True, topic="ignored")
    check("join existing channel with create=True reports created=False",
          j3, {"name": "w2", "channel": "ops", "channels": ["ops"], "created": False})

    # Unknown member with create=True must NOT create an orphan channel
    expect_raises("join unknown member with create=True fails", SystemExit,
                  lambda: jb.join("ghost", "orphan-ch", create=True, topic="nope"))
    check("unknown member join did not create orphan channel",
          "orphan-ch" in jb.channels(), False)

    # Archived channel and invalid/reserved channel names rejected
    expect_raises("join archived channel rejected", SystemExit,
                  lambda: jb.join("w1", "closed", create=True))
    expect_raises("join reserved channel rejected", SystemExit,
                  lambda: jb.join("w1", "main", create=True))
    expect_raises("join invalid channel name rejected", SystemExit,
                  lambda: jb.join("w1", "Bad_Name", create=True))
    expect_raises("join empty name/channel raises ValueError", ValueError,
                  lambda: jb.join("", "ops"))

    # CLI join
    r = run("join", "--root", jroot, "--name", "w2", "--channel", "infra",
            "--create", "--topic", "infra work")
    check("CLI join --create exits 0", r.returncode, 0)
    check("CLI join --create output",
          json.loads(r.stdout),
          {"name": "w2", "channel": "infra", "channels": ["ops", "infra"], "created": True})
    check("CLI join --create topic stored", jb.channels()["infra"]["topic"], "infra work")

    r = run("join", "--root", jroot, "--name", "w2", "--channel", "nope")
    check("CLI join missing channel without --create exits non-zero", r.returncode != 0, True)

finally:
    shutil.rmtree(tmp, ignore_errors=True)

if FAILS:
    print(f"\n{len(FAILS)} FAILED")
    sys.exit(1)
print("\nall readme gap checks passed")
