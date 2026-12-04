#!/usr/bin/env python3
"""Derived `done` state: a finished run must not read as `waiting`.

`waiting` covers two different situations -- "parked with work I have not read
yet" and "finished, with nothing left addressed to me". The dashboard and
`status` showed both as `waiting`, so a completed swarm looked stuck.

`done` is DERIVED on every read, never stored. These tests pin the derivation:
the positive case, and every condition that must keep it False.

No inference, no tmux: stubs only.
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from swarm import Board  # noqa: E402

FAILS = []
CHECKS = 0


def check(label, got, want):
    global CHECKS
    CHECKS += 1
    if got != want:
        FAILS.append(f"{label}: got {got!r} want {want!r}")
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


def status_of(board, name):
    """The per-member dict the dashboard's stateInfo() consumes."""
    for m in board.member_status()["members"]:
        if m["name"] == name:
            return m
    raise AssertionError(f"no member {name!r}")


def states(board):
    return {m["name"]: m["state"] for m in board.member_status()["members"]}


def dones(board):
    return {m["name"]: m["done"] for m in board.member_status()["members"]}


tmp = tempfile.mkdtemp(prefix="swarm-done-")
try:
    # ---------------------------------------------------------------- baseline
    print("baseline — one fresh worker, brief undelivered")
    b = Board(tmp)
    b.init("done-state test")
    b.add("solo", brief="do the thing", role="worker")
    check("undelivered brief -> not done", dones(b)["solo"], False)
    check("undelivered brief -> still waiting", states(b)["solo"], "waiting")

    # --------------------------------------------------- brief delivered, quiet
    print("quiescent + brief delivered + nothing pending -> done")
    b.patch_member("solo", state="waiting", brief_delivered=True)
    st = status_of(b, "solo")
    check("brief delivered, quiet -> done", st["done"], True)
    check("done is not a stored state (roster still waiting)",
          b.load()["members"]["solo"]["state"], "waiting")
    check("wake_pending is zero", st["wake_pending"], 0)

    # ------------------------------------------- addressed post clears `done`
    print("a post that names the worker -> not done")
    b.post("coordinator", "@solo another thing please")
    st = status_of(b, "solo")
    check("addressed post -> done False", st["done"], False)
    check("addressed post -> wake_pending 1", st["wake_pending"], 1)
    check("addressed post -> not done, still waiting", st["state"], "waiting")

    # --------------------------------------- once consumed, done again
    print("after the post is read -> done again")
    b.set_cursor("solo", b.head())
    check("cursor advanced -> done True", status_of(b, "solo")["done"], True)

    # ------------------------------------------------ brief undelivered blocks
    print("undelivered brief with quiet board -> not done")
    b.patch_member("solo", brief_delivered=False)
    check("undelivered brief -> not done", status_of(b, "solo")["done"], False)
    b.patch_member("solo", brief_delivered=True)

    # ------------------------------------------------------ killed never `done`
    print("killed member -> not done")
    b.kill("solo")
    st = status_of(b, "solo")
    check("killed -> done False", st["done"], False)
    check("killed -> state killed", st["state"], "killed")

    # ---------------------------------------- working / paused are never `done`
    print("working and paused members are not done")
    b2p = os.path.join(tmp, "states")
    b2 = Board(b2p)
    b2.init("state discrimination")
    b2.add("busy", brief="x", role="worker")
    b2.add("parked", brief="y", role="worker")
    b2.add("idle", brief="z", role="worker")
    for n in ("busy", "parked", "idle"):
        b2.patch_member(n, brief_delivered=True)
    b2.patch_member("busy", state="working", turn_nonce="nonce-1")
    b2.patch_member("parked", state="paused", fail_streak=3)
    d = dones(b2)
    check("working -> done False", d["busy"], False)
    check("paused -> done False", d["parked"], False)

    # `done` is per-member on purpose. An idle member has nothing addressed to
    # it, so it is finished with what it was given even while a peer still
    # works; calling it `waiting` there is the same ambiguity being fixed. The
    # board-level "something is still running" signal is `idle.kind`, which this
    # asserts separately rather than folding into each member.
    print("per-member: an idle member is done even while a peer works")
    check("idle member is done while peer works",
          status_of(b2, "idle")["done"], True)
    from swarm import idle_breakdown
    board_idle = idle_breakdown(
        b2, b2.load(),
        [n for n, m in b2.load()["members"].items()
         if m.get("state") == "working" and not m.get("turn_nonce")])
    check("board-level kind still reports running", board_idle["kind"], "running")
    check("board-level kind names the working peer",
          board_idle["working"], ["busy"])

    # ------------------------------------ once the board settles, idle is done
    print("peer finishes and parks -> idle member becomes done")
    b2.patch_member("busy", state="waiting", turn_nonce="")
    check("no peer working -> idle done True", status_of(b2, "idle")["done"], True)

    # A paused member is a stopped board, not a quiet one; the visible state is
    # still `paused` and it must never be reported as finished.
    check("paused member still not done after settling",
          status_of(b2, "parked")["done"], False)

    # ------------------------------------------------ CLI agrees with the API
    print("cmd_status prints `done` for the same members")
    import io
    import contextlib
    import argparse
    from swarm import cmd_status

    b3p = os.path.join(tmp, "cli")
    b3 = Board(b3p)
    b3.init("cli agreement")
    b3.add("quiet", brief="q", role="worker")
    b3.patch_member("quiet", state="waiting", brief_delivered=True)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cmd_status(argparse.Namespace(root=b3p))
    printed = out.getvalue()
    check("CLI shows a settled worker as done",
          "quiet        worker    done" in printed, True)
    check("CLI does not show it as waiting",
          "quiet        worker    waiting" in printed, False)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED of {CHECKS} checks")
    for f in FAILS:
        print(f"  - {f}")
    sys.exit(1)
print(f"all {CHECKS} done-state checks passed")
