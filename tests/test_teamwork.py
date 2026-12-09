#!/usr/bin/env python3
"""Zero-inference test suite for teamwork.py.

Follows hermes-swarm's exact test style (check/FAILS, isolated tempdir, no LLM calls).
Can run inside the shoal repo against engine.Board OR standalone with a minimal shim.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(HERE)
sys.path.insert(0, ROOT_DIR)

import teamwork  # noqa: E402

try:
    import engine  # type: ignore  # noqa: E402
    BoardCls = engine.Board
except ImportError:
    # Minimal in-process stand-in matching engine.Board's exact public contract
    class _ShimBoard:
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
            readonly: bool = False,
        ) -> dict:
            d = self.member_dir(name)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "brief.md"), "w", encoding="utf-8") as f:
                f.write(brief.rstrip() + "\n")
            self._roster["members"][name] = {
                "role": role,
                "parent": parent,
                "workspace": {"mode": workspace},
                "channels": channels or [],
                "wake_mode": wake_mode,
                "model": model,
                "readonly": readonly,
                "killed": False,
                "state": "waiting",
            }
            return self._roster["members"][name]

        def kill(self, name: str, force: bool = False) -> dict:
            self._roster["members"][name]["killed"] = True
            return {"name": name, "killed": True}

        def post(self, agent: str, text: str, channel: str = "") -> dict:
            rec = {"seq": len(self._posts) + 1, "agent": agent, "text": text, "channel": channel}
            self._posts.append(rec)
            return rec

    BoardCls = _ShimBoard

FAILS: list[str] = []


def check(label: str, got, want) -> None:
    if got != want:
        FAILS.append(label)
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="shoal-teamwork-")
    try:
        print("teamwork — Phase 1 contract initialization")
        b = BoardCls(tmp)
        tw = teamwork.TeamworkBoard(b)
        init_res = tw.init_teamwork(
            goal="Migrate auth service to JWT",
            spec="# Auth Migration Spec\nZero downtime cutover.",
            milestones=[
                {"id": "m1", "title": "Token issuer", "acceptance": "Unit tests pass"},
                {"id": "m2", "title": "Middleware cutover", "acceptance": "E2E tests pass"},
            ],
            integrity={"required_commands": ["pytest -q"]},
        )
        check("init reports initialized", init_res["initialized"], True)
        check("spec.md written", os.path.isfile(tw.spec_path), True)
        check("integrity.json written", os.path.isfile(tw.integrity_path), True)
        check("sentinel added to roster", "sentinel" in b.load()["members"], True)
        check("sentinel is read-only", teamwork.ROLE_PRESETS["sentinel"]["readonly"], True)

        print("teamwork — sequential ordering and fresh-context milestone start")
        blocked = False
        try:
            tw.start_milestone("m2")
        except ValueError:
            blocked = True
        check("cannot start m2 before m1 passes", blocked, True)

        m1 = tw.start_milestone("m1")
        check("m1 orchestrator spawned", m1["orchestrator"], "orch-m1")
        check("m1 has zero prior summaries", m1["prior_summaries"], 0)
        check("orch-m1 in roster", "orch-m1" in b.load()["members"], True)

        print("teamwork — group spawn (workers + read-only adversarial gates)")
        team = tw.spawn_milestone_team(
            "m1",
            [{"name": "issuer", "brief": "Implement JWT signing"}],
        )
        check(
            "spawned worker and all 3 gate roles",
            team["spawned"],
            ["m1-issuer", "m1-critic", "m1-challenger", "m1-auditor"],
        )

        print("teamwork — deterministic SHA-locked adversarial gates")
        g0 = tw.evaluate_gates("m1", current_sha="abc1234")
        check("missing gates fail evaluation", g0["passed"], False)
        check("3 missing gate reasons reported", len(g0["reasons"]), 3)

        tw.record_gate_verdict("m1", "critic", "pass", "abc1234", summary="clean API")
        tw.record_gate_verdict("m1", "challenger", "pass", "abc1234", summary="edge cases ok")
        # Auditor without turn.log evidence must fail integrity check
        tw.record_gate_verdict("m1", "auditor", "pass", "abc1234", summary="looks ok")
        g1 = tw.evaluate_gates("m1", current_sha="abc1234")
        check("auditor without log evidence blocked", g1["passed"], False)
        check(
            "reason names missing turn.log evidence",
            any("turn.log" in r for r in g1["reasons"]),
            True,
        )

        # SHA mismatch must fail
        tw.record_gate_verdict(
            "m1", "auditor", "pass", "def9999",
            summary="verified", evidence_log="members/m1-issuer/turn.log rc=0",
        )
        g2 = tw.evaluate_gates("m1", current_sha="abc1234")
        check("SHA mismatch blocks gate", g2["passed"], False)

        # Matching SHA + log evidence passes
        tw.record_gate_verdict(
            "m1", "auditor", "pass", "abc1234",
            summary="verified", evidence_log="members/m1-issuer/turn.log rc=0",
        )
        g3 = tw.evaluate_gates("m1", current_sha="abc1234")
        check("all 3 gates on matching SHA pass", g3["passed"], True)

        print("teamwork — milestone completion, prefix retirement, fresh m2 handoff")
        comp1 = tw.complete_milestone("m1", "Implemented JWT issuer and passed pytest.", current_sha="abc1234")
        check("m1 completed", comp1["completed"], True)
        check("m1 summary written", os.path.isfile(comp1["summary_path"]), True)
        check("m1 team retired", sorted(comp1["retired"]), ["m1-auditor", "m1-challenger", "m1-critic", "m1-issuer", "orch-m1"])
        check("next milestone is m2", comp1["next_milestone"], "m2")
        check("sentinel remains alive", b.load()["members"]["sentinel"]["killed"], False)

        m2 = tw.start_milestone("m2")
        check("m2 receives m1 summary pointer", m2["prior_summaries"], 1)
        m2_brief = open(os.path.join(b.member_dir("orch-m2"), "brief.md"), encoding="utf-8").read()
        check("m2 brief points to m1 summary.md", "artifacts/m1/summary.md" in m2_brief, True)

        print("teamwork — final milestone triggers @success-auditor")
        tw.record_gate_verdict("m2", "critic", "pass", "fff0001")
        tw.record_gate_verdict("m2", "challenger", "pass", "fff0001")
        tw.record_gate_verdict("m2", "auditor", "pass", "fff0001", evidence_log="turn.log rc=0")
        comp2 = tw.complete_milestone("m2", "Cutover complete.", current_sha="fff0001")
        check("m2 completed", comp2["completed"], True)
        check("final audit triggered", comp2["final_audit_triggered"], True)
        check("success-auditor added", "success-auditor" in b.load()["members"], True)

        tw.record_gate_verdict("final", "success-auditor", "pass", "fff0001", summary="all green")
        st = tw.status()
        check("overall status is completed", st["status"], "completed")

        print("teamwork — Landlock wrapper and role prompt injection")
        wrapped = teamwork.wrap_landlock(["hermes", "chat", "-Q"], [os.path.join(tmp, "members", "m1-critic")])
        check("landlock wrapper includes -- separator", "--" in wrapped, True)
        check("landlock wrapper preserves argv", wrapped[-3:], ["hermes", "chat", "-Q"])
        prompt = teamwork.format_role_prompt(b, "m1-auditor", "auditor", "Base prompt.")
        check("auditor prompt references integrity.json", "integrity.json" in prompt, True)
        check("auditor prompt notes Landlock read-only", "READ-ONLY" in prompt, True)

        print("teamwork — no accidental @name CCs in briefs or role directives")
        sentinel_brief = open(os.path.join(b.member_dir("sentinel"), "brief.md"), encoding="utf-8").read()
        check("sentinel brief avoids @success-auditor CC", "@success-auditor" not in sentinel_brief, True)
        check("sentinel brief uses backticked success-auditor", "`success-auditor`" in sentinel_brief, True)
        check("sentinel directive avoids @success-auditor CC",
              "@success-auditor" not in teamwork.ROLE_PRESETS["sentinel"]["directive"], True)
        check("m2 brief avoids @m2-critic CC", "@m2-critic" not in m2_brief, True)
        check("m2 brief avoids @m2-challenger CC", "@m2-challenger" not in m2_brief, True)
        check("m2 brief avoids @m2-auditor CC", "@m2-auditor" not in m2_brief, True)
        check("m2 brief uses backticked gate names",
              "`m2-critic`" in m2_brief and "`m2-challenger`" in m2_brief and "`m2-auditor`" in m2_brief, True)

        print("teamwork — bounded run_loop (completion, max_iterations, idle, dry_run, timeout)")
        # 1. Already terminal -> 0 iterations
        done_res = tw.run_loop("echo noop")
        check("already-completed teamwork stops immediately",
              (done_res["status"], done_res["iterations"], done_res["stop_reason"]),
              ("completed", 0, "terminal_state"))

        # 2. Fresh board: run_loop reaches completion across 3 ticks
        tw_loop_dir = tempfile.mkdtemp(prefix="shoal-tw-loop-")
        try:
            lb = BoardCls(tw_loop_dir)
            ltw = teamwork.TeamworkBoard(lb)
            ltw.init_teamwork(
                goal="Loop completion test",
                spec="# Loop Spec",
                milestones=[{"id": "m1", "title": "Core", "acceptance": "Tests pass"}],
            )
            ltw.start_milestone("m1")

            call_idx = {"n": 0}

            def _progress_to_complete(cmd_template, *, max_n=3, backend="process", dry_run=False):
                call_idx["n"] += 1
                if call_idx["n"] == 3:
                    ltw.record_gate_verdict("m1", "critic", "pass", "aaa1111")
                    ltw.record_gate_verdict("m1", "challenger", "pass", "aaa1111")
                    ltw.record_gate_verdict("m1", "auditor", "pass", "aaa1111", evidence_log="turn.log rc=0")
                    ltw.complete_milestone("m1", "Done", current_sha="aaa1111")
                    ltw.record_gate_verdict("final", "success-auditor", "pass", "aaa1111")
                return {
                    "dry_run": dry_run,
                    "batch": ["orch-m1"],
                    "candidates": ["orch-m1"],
                    "results": [{"name": "orch-m1", "started": True, "rc": 0}],
                    "events": [],
                    "harvested": [],
                    "idle": None,
                    "started": 1,
                    "progressed": True,
                }

            orig_tick = ltw.tick
            ltw.tick = _progress_to_complete  # type: ignore[method-assign]
            res_done = ltw.run_loop("echo {name}", max_iterations=10, max_per_tick=2)
            check("run_loop reaches completed state", res_done["status"], "completed")
            check("run_loop stops with terminal_state", res_done["stop_reason"], "terminal_state")
            check("run_loop ran exactly 3 iterations", res_done["iterations"], 3)
            check("run_loop recorded 3 ticks", len(res_done["ticks"]), 3)
            check("run_loop returns final_state", res_done["final_state"]["status"], "completed")
            ltw.tick = orig_tick  # type: ignore[method-assign]
        finally:
            shutil.rmtree(tw_loop_dir, ignore_errors=True)

        # 3. max_iterations bound + idle stop + stop_on_idle=False + dry_run + timeout
        tw_bound_dir = tempfile.mkdtemp(prefix="shoal-tw-bound-")
        try:
            bb = BoardCls(tw_bound_dir)
            btw = teamwork.TeamworkBoard(bb)
            btw.init_teamwork(
                goal="Loop bounds test",
                spec="# Bounds Spec",
                milestones=[{"id": "m1", "title": "Work", "acceptance": "OK"}],
            )
            btw.start_milestone("m1")

            # Always makes progress but never completes -> hits max_iterations
            btw.tick = lambda cmd, **kw: {  # type: ignore[method-assign]
                "dry_run": kw.get("dry_run", False),
                "batch": ["orch-m1"],
                "results": [{"name": "orch-m1", "started": True, "rc": 0}],
                "progressed": True,
                "idle": None,
            }
            res_cap = btw.run_loop("echo {name}", max_iterations=3, max_per_tick=2)
            check("run_loop hits max_iterations",
                  (res_cap["stop_reason"], res_cap["iterations"], res_cap["status"]),
                  ("max_iterations", 3, "active"))

            # dry_run stops after 1 preview tick
            res_dry = btw.run_loop("echo {name}", max_iterations=5, dry_run=True)
            check("run_loop dry_run stops after 1 tick",
                  (res_dry["stop_reason"], res_dry["iterations"]),
                  ("dry_run", 1))

            # Idle tick -> stops immediately when stop_on_idle=True
            btw.tick = lambda cmd, **kw: {  # type: ignore[method-assign]
                "dry_run": False,
                "batch": [],
                "results": [],
                "progressed": False,
                "idle": {"kind": "quiescent"},
            }
            res_idle = btw.run_loop("echo {name}", max_iterations=5, stop_on_idle=True)
            check("run_loop stops on idle",
                  (res_idle["stop_reason"], res_idle["iterations"]),
                  ("idle", 1))

            # Idle tick with stop_on_idle=False -> runs until max_iterations
            res_noidle = btw.run_loop("echo {name}", max_iterations=3, stop_on_idle=False)
            check("run_loop ignores idle when stop_on_idle=False",
                  (res_noidle["stop_reason"], res_noidle["iterations"]),
                  ("max_iterations", 3))

            # Timeout bound
            def _slow_tick(cmd, **kw):
                import time as _t
                _t.sleep(0.02)
                return {"dry_run": False, "batch": ["orch-m1"], "results": [{"started": True}], "progressed": True}

            btw.tick = _slow_tick  # type: ignore[method-assign]
            res_to = btw.run_loop("echo {name}", max_iterations=50, timeout_seconds=0.03)
            check("run_loop stops on timeout", res_to["stop_reason"], "timeout")
            check("run_loop timeout ran fewer than max_iterations", res_to["iterations"] < 50, True)

            # Real engine.Board tick + run_loop with stub_worker.sh
            if hasattr(bb, "waking_messages"):
                real_tw = teamwork.TeamworkBoard(bb)
                stub_cmd = (
                    f"bash {os.path.join(HERE, 'stub_worker.sh')} "
                    "--name {name} --prompt {prompt} --root {root} --mode star"
                )
                real_res = real_tw.run_loop(stub_cmd, max_iterations=5, max_per_tick=2, stop_on_idle=True)
                check("real engine run_loop drains pending work then stops on idle",
                      real_res["stop_reason"], "idle")
                check("real engine run_loop executed at least one worker turn",
                      any(t.get("started", 0) > 0 for t in real_res["ticks"]), True)

                # Wall-clock timeout_seconds caps an in-flight hanging worker
                print("teamwork — wall-clock timeout_seconds kills hanging worker")
                tw_hang_dir = tempfile.mkdtemp(prefix="shoal-tw-hang-")
                try:
                    import time as _t
                    hb = BoardCls(tw_hang_dir)
                    htw = teamwork.TeamworkBoard(hb)
                    htw.init_teamwork(
                        goal="Wall-clock timeout test",
                        spec="# Timeout Spec",
                        milestones=[{"id": "m1", "title": "Hang", "acceptance": "Timeout"}],
                    )
                    htw.start_milestone("m1")
                    t0 = _t.monotonic()
                    hang_res = htw.run_loop(
                        'bash -c "sleep 30; echo done"',
                        max_iterations=5,
                        max_per_tick=1,
                        timeout_seconds=1.0,
                    )
                    elapsed = _t.monotonic() - t0
                    check("teamwork hanging worker stops with timeout",
                          hang_res["stop_reason"], "timeout")
                    check("teamwork hanging worker returns in < 5s wall clock",
                          elapsed < 5.0, True)
                    first_results = hang_res["ticks"][0]["results"] if hang_res["ticks"] else []
                    check("teamwork hanging worker timed out with rc=124",
                          bool(first_results) and first_results[0].get("rc") == 124, True)
                    m_state = hb.load()["members"]["orch-m1"]
                    check("teamwork timed-out member parked in waiting state",
                          m_state.get("state"), "waiting")
                    check("teamwork timed-out member cleared turn_nonce",
                          m_state.get("turn_nonce") or "", "")
                    check("teamwork timed-out member kept brief undelivered for recovery",
                          bool(m_state.get("brief_delivered")), False)
                finally:
                    shutil.rmtree(tw_hang_dir, ignore_errors=True)

                # Concurrent parallel gate verdict recording (fcntl.flock serialization)
                import concurrent.futures as _cf
                tw_conc_dir = tempfile.mkdtemp(prefix="shoal-tw-conc-")
                try:
                    cb = engine.Board(tw_conc_dir)
                    cb.init("Concurrent Gates Test")
                    ctw = teamwork.TeamworkBoard(cb)
                    ctw.init_teamwork(
                        goal="Concurrent gate locking",
                        spec="# Spec",
                        milestones=[{"id": "m1", "title": "M1", "acceptance": "All 3 gates"}],
                    )
                    ctw.start_milestone("m1")
                    sha_c = "deadbeef" * 5
                    def _rec(role):
                        ev = "members/m1-w/turn.log" if role == "auditor" else ""
                        return teamwork.TeamworkBoard(engine.Board(tw_conc_dir)).record_gate_verdict(
                            "m1", role, "pass", sha=sha_c, summary=f"{role} ok", evidence_log=ev
                        )
                    with _cf.ThreadPoolExecutor(max_workers=3) as pool:
                        futs = [pool.submit(_rec, r) for r in ("critic", "challenger", "auditor")]
                        for fut in futs:
                            fut.result()
                    ev_c = ctw.evaluate_gates("m1", current_sha=sha_c)
                    check("concurrent 3-gate record_gate_verdict preserves all 3 verdicts",
                          sorted(ev_c["verdicts"].keys()), ["auditor", "challenger", "critic"])
                    check("concurrent 3-gate evaluation passes with zero lost updates",
                          ev_c["passed"], True)
                finally:
                    shutil.rmtree(tw_conc_dir, ignore_errors=True)
        finally:
            shutil.rmtree(tw_bound_dir, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILS:
        print(f"{len(FAILS)} FAILURES: {FAILS}")
        return 1
    print("all teamwork checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
