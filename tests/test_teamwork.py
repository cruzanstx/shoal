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
