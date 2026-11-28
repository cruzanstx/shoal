#!/usr/bin/env python3
"""Zero-inference test suite for boost.py (/boost)."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import boost  # noqa: E402

class ShimBoard:
    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self._roster = {"title": "", "members": {}}
        self._channels: dict[str, dict] = {}
        self._posts: list[dict] = []

    def init(self, title: str) -> None:
        os.makedirs(self.root, exist_ok=True)
        if not self._roster["title"]:
            self._roster["title"] = title

    def load(self) -> dict:
        return self._roster

    def member_dir(self, name: str) -> str:
        return os.path.join(self.root, "members", name)

    def create_channel(self, channel: str, topic: str = "", created_by: str = "coordinator") -> dict:
        created = channel not in self._channels
        self._channels.setdefault(channel, {"topic": topic, "archived": False})
        return {"channel": channel, "created": created}

    def add(
        self,
        name: str,
        brief: str,
        role: str = "worker",
        parent: str = "coordinator",
        workspace: str = "inherit",
        repo: str = "",
        base: str = "HEAD",
        channels: list[str] | None = None,
        wake_mode: str = "mentions",
        model: str = "",
        runner: str = "",
        readonly: bool = False,
    ) -> dict:
        d = self.member_dir(name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "brief.md"), "w", encoding="utf-8") as f:
            f.write(brief.rstrip() + "\n")
        self._roster["members"][name] = {
            "role": role,
            "parent": parent,
            "added_by": parent,
            "workspace": {"mode": workspace},
            "channels": channels or [],
            "wake_mode": wake_mode,
            "model": model,
            "runner": runner,
            "readonly": readonly,
            "killed": False,
            "state": "waiting",
        }
        return self._roster["members"][name]

    def patch_member(self, name: str, **fields) -> None:
        self._roster["members"][name].update(fields)

    def kill(self, name: str, force: bool = False) -> dict:
        self._roster["members"][name]["killed"] = True
        return {"name": name, "killed": True}

    def post(self, agent: str, text: str, channel: str = "") -> dict:
        rec = {"seq": len(self._posts) + 1, "agent": agent, "text": text, "channel": channel}
        self._posts.append(rec)
        return rec


FAILS: list[str] = []


def check(label: str, got, want) -> None:
    if got != want:
        FAILS.append(label)
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="shoal-boost-")
    try:
        b = ShimBoard(tmp)
        br = boost.BoostRunner(b)

        print("boost — round 1 attempt -> broken -> auto round 2 -> unbroken")
        s1 = br.start("race1", "Fix lock race in harvest_turn", test_cmd="python3 tests/test_concurrency.py", max_rounds=3)
        check("round 1 started", s1["round"], 1)
        check("round 1 coder added", "boost-race1-r1-coder" in b.load()["members"], True)

        sub1 = br.submit_attempt("race1", "111aaaa", summary="Added flock around nonce check")
        check("round 1 breaker spawned", sub1["breaker"], "boost-race1-r1-breaker")
        check("breaker is read-only", b.load()["members"]["boost-race1-r1-breaker"]["readonly"], True)

        # Wrong SHA rejected
        sha_err = False
        try:
            br.record_break_result("race1", "unbroken", "999zzzz")
        except ValueError:
            sha_err = True
        check("breaker SHA mismatch rejected", sha_err, True)

        # Round 1 broken -> auto-spawns round 2 with failure report
        res1 = br.record_break_result("race1", "broken", "111aaaa", report="Race still triggers under 8 threads")
        check("broken round advances to round 2", res1["next_round"], 2)
        check("round 1 breaker retired", b.load()["members"]["boost-race1-r1-breaker"]["killed"], True)
        r2_brief = open(os.path.join(b.member_dir("boost-race1-r2-coder"), "brief.md")).read()
        check("round 2 coder brief includes prior breaker report", "8 threads" in r2_brief, True)

        # Round 2 unbroken -> ready_to_land
        br.submit_attempt("race1", "222bbbb", summary="Atomic CAS on nonce under board lock")
        res2 = br.record_break_result("race1", "unbroken", "222bbbb", evidence_log="turn.log rc=0")
        check("round 2 unbroken reaches ready_to_land", res2["status"], "ready_to_land")
        check("winning SHA recorded", res2["winning_sha"], "222bbbb")
        check("winning worker recorded", res2["winning_worker"], "boost-race1-r2-coder")

        st = br.status("race1")
        check("status reflects 2 rounds", len(st["rounds"]), 2)
        check("status is ready_to_land", st["status"], "ready_to_land")

        print("boost — max_rounds exhaustion")
        br.start("hard1", "Impossible bug", max_rounds=1)
        br.submit_attempt("hard1", "aaa1111")
        ex = br.record_break_result("hard1", "broken", "aaa1111", report="still fails")
        check("exhausts cleanly at max_rounds", ex["status"], "exhausted")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILS:
        print(f"{len(FAILS)} FAILURES: {FAILS}")
        return 1
    print("all boost checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
