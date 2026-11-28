#!/usr/bin/env python3
"""End-to-end 2-milestone Teamwork simulation using real git + stub_teamwork.sh."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import scoping  # noqa: E402
import teamwork  # noqa: E402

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


STUB = os.path.join(HERE, "stub_teamwork.sh")
FAILS: list[str] = []


def check(label: str, got, want) -> None:
    if got != want:
        FAILS.append(label)
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


def run_stub(role: str, name: str, repo: str, log: str, mode: str = "pass") -> str:
    r = subprocess.run(
        ["bash", STUB, "--role", role, "--name", name, "--repo", repo, "--log", log, "--mode", mode],
        capture_output=True,
        text=True,
        check=True,
    )
    return r.stdout.strip()


def make_git_repo(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "README.md"), "w") as f:
        f.write("# Demo repo\n")
    if shutil.which("git"):
        subprocess.run(["git", "-C", path, "init", "-q"], check=True)
        subprocess.run(["git", "-C", path, "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", path, "-c", "user.email=init@shoal", "-c", "user.name=init", "commit", "-qm", "init"],
            check=True,
        )
    return path


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="shoal-tw-e2e-")
    try:
        repo = make_git_repo(os.path.join(tmp, "repo"))
        board_root = os.path.join(tmp, "board")
        b = ShimBoard(board_root)

        print("e2e — Phase 1 scoping -> lock")
        sc = scoping.ScopingSession(b)
        sc.start("Ship two-milestone feature")
        sc.answer("constraints", "Keep git history clean")
        sc.answer("required_commands", "pytest -q")
        sc.answer("forbidden_shortcuts", "")
        sc.answer("milestones", "Core module | Unit tests pass\nCLI wiring | E2E passes")
        tw = teamwork.TeamworkBoard(b)
        sc.lock_into_teamwork(tw, repo=repo)

        print("e2e — Milestone 1: worker commit -> SHA mismatch rejection -> retry -> pass")
        tw.start_milestone("m1")
        tw.spawn_milestone_team("m1", [{"name": "core", "brief": "Implement core"}])
        w1_log = os.path.join(b.member_dir("m1-core"), "turn.log")
        sha1 = run_stub("worker", "m1-core", repo, w1_log)
        check("m1 worker produced real git SHA", len(sha1) >= 7, True)

        # Critic & Challenger pass on real SHA, Auditor accidentally checks stale SHA
        c_sha = run_stub("critic", "m1-critic", repo, os.path.join(b.member_dir("m1-critic"), "turn.log"))
        ch_sha = run_stub("challenger", "m1-challenger", repo, os.path.join(b.member_dir("m1-challenger"), "turn.log"))
        bad_a_sha = run_stub("auditor", "m1-auditor", repo, os.path.join(b.member_dir("m1-auditor"), "turn.log"), mode="sha_mismatch")

        tw.record_gate_verdict("m1", "critic", "pass", c_sha)
        tw.record_gate_verdict("m1", "challenger", "pass", ch_sha)
        tw.record_gate_verdict("m1", "auditor", "pass", bad_a_sha, evidence_log=f"{w1_log} rc=0")

        blocked = tw.complete_milestone("m1", "Core done", current_sha=sha1)
        check("SHA mismatch blocks m1 completion", blocked["completed"], False)

        # Auditor re-runs against real SHA
        good_a_sha = run_stub("auditor", "m1-auditor", repo, os.path.join(b.member_dir("m1-auditor"), "turn.log"))
        tw.record_gate_verdict("m1", "auditor", "pass", good_a_sha, evidence_log=f"{w1_log} rc=0")
        ok1 = tw.complete_milestone("m1", "Core done and verified.", current_sha=sha1)
        check("m1 completes after auditor retry", ok1["completed"], True)
        check("m1 team retired cleanly", len(ok1["retired"]), 5)

        print("e2e — Milestone 2: fresh handoff -> commit -> gates -> @success-auditor")
        m2 = tw.start_milestone("m2")
        check("m2 inherits m1 summary artifact", m2["prior_summaries"], 1)
        tw.spawn_milestone_team("m2", [{"name": "cli", "brief": "Wire CLI"}])
        w2_log = os.path.join(b.member_dir("m2-cli"), "turn.log")
        sha2 = run_stub("worker", "m2-cli", repo, w2_log)
        check("m2 worker produced new SHA", sha2 != sha1, True)

        for role in ("critic", "challenger", "auditor"):
            rsha = run_stub(role, f"m2-{role}", repo, os.path.join(b.member_dir(f"m2-{role}"), "turn.log"))
            tw.record_gate_verdict("m2", role, "pass", rsha, evidence_log=f"{w2_log} rc=0" if role == "auditor" else "")

        ok2 = tw.complete_milestone("m2", "CLI wired and verified.", current_sha=sha2)
        check("m2 completed", ok2["completed"], True)
        check("final @success-auditor triggered", ok2["final_audit_triggered"], True)

        final_sha = run_stub("success-auditor", "success-auditor", repo, os.path.join(b.member_dir("success-auditor"), "turn.log"))
        tw.record_gate_verdict("final", "success-auditor", "pass", final_sha, summary="All milestones verified")
        check("overall Teamwork status is completed", tw.status()["status"], "completed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILS:
        print(f"{len(FAILS)} FAILURES: {FAILS}")
        return 1
    print("all e2e teamwork checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
