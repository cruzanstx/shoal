#!/usr/bin/env python3
"""Swarm ticker — the cron-side wake engine.

agy has a park hook inside its own process, so its workers park and are woken
in-process. A Hermes worker is a separate `hermes chat -Q` subprocess that
simply exits, so the wake has to come from outside: this script diffs each
member's cursor against the board and starts the ones that were named.

Design constraints (each learned the hard way):

  * Silent when nothing is ready. Cron must not deliver a message every tick.
  * Bounded. `--max` caps how many workers start per tick.
  * One ticker per board. A lock file stops two cron jobs double-starting the
    same member.
  * Never resurrects a finished swarm. Terminal detection is explicit: every
    non-killed member is parked with an empty inbox.
"""
import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

SWARM_DIR = os.path.dirname(os.path.abspath(__file__))
SWARM = os.path.join(SWARM_DIR, "swarm.py")
sys.path.insert(0, SWARM_DIR)
from swarm import Board  # noqa: E402

DONE, WORKING, IDLE, QUIET = "done", "working", "idle", "quiet"


def state_path(root: str) -> str:
    return os.path.join(root, ".ticker.json")


def load_state(root: str) -> dict:
    try:
        with open(state_path(root)) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(root: str, st: dict) -> None:
    tmp = state_path(root) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, state_path(root))


def summarise(board: Board) -> dict:
    roster = board.load()
    head = board.head()
    members = {}
    for name, m in roster["members"].items():
        members[name] = {
            "killed": bool(m.get("killed")),
            "state": m.get("state"),
            "pending": len(board.waking_messages(name)),
            "ready": board.ready(name),
            "cursor": board.cursor(name),
        }
    live = {n: v for n, v in members.items() if not v["killed"]}
    all_parked = bool(live) and all(not v["ready"] for v in live.values())
    return {
        "head": head,
        "title": roster.get("title", ""),
        "members": members,
        "live": sorted(live),
        "all_parked": all_parked,
    }


def run_tick(root: str, cmd: str, max_workers: int) -> dict:
    """One tick. Delegates the policy to `engine.plan_tick`/`run_batch`.

    This used to carry its OWN copy of the candidate rules and its own unguarded
    `pool.map(... run_worker)` -- a third implementation of the same policy, which
    meant a fourth place to drift and a member whose exception aborted the tick.
    """
    import swarm as sw

    board = Board(root)
    plan = sw.plan_tick(board, max_n=max_workers)
    if not plan["batch"]:
        return {"started": [], "reason": "nothing ready", "events": plan["events"]}
    results = sw.run_batch(board, plan["batch"], cmd, events=plan["events"])
    return {"started": [r["name"] for r in results if r.get("started")],
            "results": results, "events": plan["events"]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="swarm root (the board)")
    ap.add_argument("--cmd", default="", help="worker command template")
    ap.add_argument("--max", type=int, default=3)
    ap.add_argument("--once", action="store_true", help="single tick (default: loop)")
    ap.add_argument("--interval", type=float, default=15.0)
    ap.add_argument("--quiet", action="store_true", help="emit nothing unless state changes")
    ap.add_argument("--remove-when-done", action="store_true",
                    help="exit 0 once every live member is parked (for cron self-removal)")
    a = ap.parse_args()

    root = os.path.abspath(a.root)
    lock = open(os.path.join(root, ".ticker.lock"), "a+")
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if not a.quiet:
            print(json.dumps({"error": "another ticker holds this board"}))
        return 0

    cmd = a.cmd
    if not cmd:
        prof = os.environ.get("SWARM_PROFILE", "agy-swarm-re")
        cmd = (f"hermes --profile {prof} chat -Q --model claude-opus-5-5 "
               f"--provider anthropic --query-file {{prompt}}")

    st = load_state(root)
    last_summary = st.get("last_summary")
    reported_orphans = set(st.get("reported_orphans") or [])
    ticks = st.get("ticks", 0)

    while True:
        before = summarise(Board(root))
        tick = run_tick(root, cmd, a.max)
        after = summarise(Board(root))
        ticks += 1

        summary = {
            "head": after["head"], "live": after["live"],
            "all_parked": after["all_parked"],
            "started": tick.get("started", []),
        }
        changed = json.dumps(summary, sort_keys=True) != last_summary
        orphans = {r["name"] for r in tick.get("results", [])
                   if r.get("reason", "").startswith("orphaned turn:")}
        new_orphans = sorted(orphans - reported_orphans)
        reported_orphans = orphans
        done_reported = bool(st.get("done_reported"))
        if after["all_parked"] and not tick.get("started"):
            done_reported = True
        save_state(root, {"ticks": ticks, "last_summary": json.dumps(summary, sort_keys=True),
                          "done_reported": done_reported, "reported_orphans": sorted(orphans),
                          "updated": int(time.time())})
        if new_orphans:
            print(json.dumps({"event": "orphaned_turn", "members": new_orphans,
                              "reason": "ticker died mid-turn; inspect worker outcome before retry"}))
            return 1

        # Report only transitions: started/finished/parked, never a steady state.
        if changed and (summary["started"] or after["all_parked"] or before["head"] != after["head"]):
            if summary["started"]:
                print(json.dumps({"event": "started", "workers": summary["started"],
                                  "head": summary["head"]}))
            if after["all_parked"] and not done_reported:
                print(json.dumps({"event": "all_parked", "head": summary["head"],
                                  "members": after["live"]}))
        elif not a.quiet and tick.get("started"):
            print(json.dumps({"event": "started", "workers": tick["started"]}))
        if after["all_parked"] and not tick.get("started"):
            done_reported = True
        last_summary = json.dumps(summary, sort_keys=True)

        # Terminal: every live member parked with nothing addressed to it.
        if after["all_parked"]:
            if a.remove_when_done:
                if not done_reported or tick.get("started"):
                    print(json.dumps({"event": "done", "head": after["head"],
                                      "members": after["live"], "ticks": ticks}))
                return 0
        if a.once:
            return 0
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
