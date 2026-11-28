#!/usr/bin/env python3
"""Zero-inference test suite for scoping.py (/grill-me -> TeamworkBoard)."""
from __future__ import annotations

import os
import shutil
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


FAILS: list[str] = []


def check(label: str, got, want) -> None:
    if got != want:
        FAILS.append(label)
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="shoal-scope-")
    try:
        b = ShimBoard(tmp)
        sc = scoping.ScopingSession(b)

        print("scoping — interactive /grill-me interview -> Teamwork lock")
        s0 = sc.start(initial_goal="Add /teamwork and /boost to shoal")
        check("initial goal pre-filled", s0["answered"], ["goal"])
        check("next question is constraints", s0["next_question"]["key"], "constraints")

        sc.answer("constraints", "Do not break existing /swarm CLI or tests")
        sc.answer("required_commands", "python3 tests/run_all.py, hermes plugins doctor . --ci")
        sc.answer("forbidden_shortcuts", "bypass_landlock")
        s_end = sc.answer(
            "milestones",
            "1. Engine primitives | Board.add supports model + readonly\n"
            "2. Teamwork gates | SHA-locked critic/challenger/auditor pass",
        )
        check("interview reaches ready_to_lock", s_end["status"], "ready_to_lock")
        check("no remaining questions", s_end["next_question"], None)

        contract = sc.compile_contract()
        check("compiled 2 milestones", len(contract["milestones"]), 2)
        check("required commands parsed", len(contract["integrity"]["required_commands"]), 2)
        check("custom forbidden shortcut included", "bypass_landlock" in contract["integrity"]["forbidden_shortcuts"], True)

        tw = teamwork.TeamworkBoard(b)
        locked = sc.lock_into_teamwork(tw)
        check("locked directly into TeamworkBoard", locked["locked"], True)
        check("spec.md generated on disk", os.path.isfile(tw.spec_path), True)
        check("integrity.json generated on disk", os.path.isfile(tw.integrity_path), True)
        check("sentinel spawned", "sentinel" in b.load()["members"], True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILS:
        print(f"{len(FAILS)} FAILURES: {FAILS}")
        return 1
    print("all scoping checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
