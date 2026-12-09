#!/usr/bin/env python3
"""Zero-inference test suite for boost.py (/boost)."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import boost  # noqa: E402

try:
    import engine  # type: ignore  # noqa: E402
except ImportError:
    engine = None  # type: ignore[assignment]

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

        print("boost — BoostBoard alias and bounded run_loop")
        check("BoostBoard aliases BoostRunner", boost.BoostBoard is boost.BoostRunner, True)

        # Already terminal -> 0 iterations
        done_ex = br.run_loop("hard1", "echo {name}")
        check("already-exhausted run stops immediately",
              (done_ex["status"], done_ex["iterations"], done_ex["stop_reason"]),
              ("exhausted", 0, "terminal_state"))

        # 1. Reach ready_to_land via run_loop
        br.start("loop-ok", "Solve race condition", max_rounds=2)
        step = {"n": 0}

        def _tick_to_land(cmd, *, max_n=1, backend="process", dry_run=False):
            step["n"] += 1
            if step["n"] == 1:
                br.submit_attempt("loop-ok", "ccc3333", summary="fix v1")
            elif step["n"] == 2:
                br.record_break_result("loop-ok", "unbroken", "ccc3333", evidence_log="turn.log rc=0")
            return {
                "dry_run": dry_run,
                "batch": [f"step-{step['n']}"],
                "results": [{"name": f"step-{step['n']}", "started": True, "rc": 0}],
                "progressed": True,
                "idle": None,
            }

        orig_tick = br.tick
        br.tick = _tick_to_land  # type: ignore[method-assign]
        res_land = br.run_loop("loop-ok", "echo {name}", max_iterations=10, max_per_tick=1)
        check("boost run_loop reaches ready_to_land", res_land["status"], "ready_to_land")
        check("boost run_loop stop_reason is terminal_state", res_land["stop_reason"], "terminal_state")
        check("boost run_loop took 2 iterations", res_land["iterations"], 2)
        check("boost run_loop final_state carries winning_sha",
              res_land["final_state"]["winning_sha"], "ccc3333")

        # 2. Reach exhausted via run_loop
        br.start("loop-ex", "Hard bug", max_rounds=1)
        ex_step = {"n": 0}

        def _tick_to_exhaust(cmd, *, max_n=1, backend="process", dry_run=False):
            ex_step["n"] += 1
            if ex_step["n"] == 1:
                br.submit_attempt("loop-ex", "ddd4444", summary="try 1")
            elif ex_step["n"] == 2:
                br.record_break_result("loop-ex", "broken", "ddd4444", report="still broken")
            return {"dry_run": dry_run, "batch": ["w"], "results": [{"started": True}], "progressed": True}

        br.tick = _tick_to_exhaust  # type: ignore[method-assign]
        res_ex = br.run_loop("loop-ex", "echo {name}", max_iterations=10)
        check("boost run_loop reaches exhausted",
              (res_ex["status"], res_ex["stop_reason"], res_ex["iterations"]),
              ("exhausted", "terminal_state", 2))

        # 3. max_iterations bound, dry_run, idle stop, and stop_on_idle=False
        br.start("loop-bounds", "Stuck bug", max_rounds=3)
        br.tick = lambda cmd, **kw: {  # type: ignore[method-assign]
            "dry_run": kw.get("dry_run", False),
            "batch": ["boost-loop-bounds-r1-coder"],
            "results": [{"started": True}],
            "progressed": True,
        }
        res_cap = br.run_loop("loop-bounds", "echo {name}", max_iterations=3)
        check("boost run_loop hits max_iterations",
              (res_cap["stop_reason"], res_cap["iterations"], res_cap["status"]),
              ("max_iterations", 3, "attempting"))

        res_dry = br.run_loop("loop-bounds", "echo {name}", max_iterations=5, dry_run=True)
        check("boost run_loop dry_run stops after 1 tick",
              (res_dry["stop_reason"], res_dry["iterations"]),
              ("dry_run", 1))

        br.tick = lambda cmd, **kw: {  # type: ignore[method-assign]
            "dry_run": False,
            "batch": [],
            "results": [],
            "progressed": False,
            "idle": {"kind": "quiescent"},
        }
        res_idle = br.run_loop("loop-bounds", "echo {name}", max_iterations=5, stop_on_idle=True)
        check("boost run_loop stops on idle",
              (res_idle["stop_reason"], res_idle["iterations"]),
              ("idle", 1))

        res_noidle = br.run_loop("loop-bounds", "echo {name}", max_iterations=3, stop_on_idle=False)
        check("boost run_loop continues when stop_on_idle=False",
              (res_noidle["stop_reason"], res_noidle["iterations"]),
              ("max_iterations", 3))
        br.tick = orig_tick  # type: ignore[method-assign]

        if engine is not None:
            print("boost — wall-clock timeout_seconds kills hanging worker")
            boost_hang_dir = tempfile.mkdtemp(prefix="shoal-boost-hang-")
            try:
                hb = engine.Board(boost_hang_dir)
                hbr = boost.BoostRunner(hb)
                hbr.start("hang1", "Wall-clock timeout test", max_rounds=2)
                t0 = time.monotonic()
                hang_res = hbr.run_loop(
                    "hang1",
                    'bash -c "sleep 30; echo done"',
                    max_iterations=5,
                    max_per_tick=1,
                    timeout_seconds=1.0,
                )
                elapsed = time.monotonic() - t0
                check("boost hanging worker stops with timeout",
                      hang_res["stop_reason"], "timeout")
                check("boost hanging worker returns in < 5s wall clock",
                      elapsed < 5.0, True)
                first_results = hang_res["ticks"][0]["results"] if hang_res["ticks"] else []
                check("boost hanging worker timed out with rc=124",
                      bool(first_results) and first_results[0].get("rc") == 124, True)
                m_state = hb.load()["members"]["boost-hang1-r1-coder"]
                check("boost timed-out member parked in waiting state",
                      m_state.get("state"), "waiting")
                check("boost timed-out member cleared turn_nonce",
                      m_state.get("turn_nonce") or "", "")
                check("boost timed-out member kept brief undelivered for recovery",
                      bool(m_state.get("brief_delivered")), False)
            finally:
                shutil.rmtree(boost_hang_dir, ignore_errors=True)

            # Landlock RO Breaker EACCES deferral -> run_loop spawns next round from outer coordinator
            boost_ro_dir = tempfile.mkdtemp(prefix="shoal-boost-ro-")
            try:
                rb = engine.Board(boost_ro_dir)
                rb.init("Boost RO Defer Test")
                rbr = boost.BoostRunner(rb)
                rbr.start("ro1", problem="Defer round 2 on EACCES", test_cmd="true", max_rounds=3)
                rbr.submit_attempt("ro1", sha="1111111", summary="r1")
                orig_spawn = rbr._spawn_round
                def _deny_spawn(*a, **kw):
                    raise SystemExit("workspace create failed: Permission denied")
                rbr._spawn_round = _deny_spawn
                def_res = rbr.record_break_result("ro1", "broken", sha="1111111", report="edge case failed")
                check("boost RO breaker EACCES defers with status=needs_next_round",
                      def_res["status"], "needs_next_round")
                check("boost RO breaker EACCES sets deferred=True",
                      def_res.get("deferred"), True)
                check("boost persisted status is needs_next_round",
                      rbr.status("ro1")["status"], "needs_next_round")
                # Restore outer coordinator _spawn_round and verify run_loop advances to round 2
                rbr._spawn_round = orig_spawn
                orig_tick = rbr.tick
                rbr.tick = lambda *a, **kw: {"dry_run": False, "batch": [], "results": [], "started": 0, "progressed": False, "idle": {"kind": "quiescent"}}
                try:
                    lres = rbr.run_loop("ro1", "true", max_iterations=1, max_per_tick=1)
                finally:
                    rbr.tick = orig_tick
                st_after = rbr.status("ro1")
                check("boost run_loop spawns round 2 from needs_next_round",
                      st_after["current_round"], 2)
                check("boost run_loop transitions needs_next_round -> attempting",
                      st_after["status"], "attempting")
            finally:
                shutil.rmtree(boost_ro_dir, ignore_errors=True)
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
