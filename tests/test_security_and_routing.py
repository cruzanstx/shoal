#!/usr/bin/env python3
"""Zero-inference test suite for added_by kill scoping & parked-member model switching."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import security_routing as sr  # noqa: E402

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
    tmp = tempfile.mkdtemp(prefix="shoal-sec-")
    try:
        b = ShimBoard(tmp)
        b.init("security")
        b.add("sentinel", "watch", role="sentinel", parent="coordinator")
        b.add("orch-m1", "m1", role="orchestrator", parent="sentinel")
        b.add("orch-m2", "m2", role="orchestrator", parent="sentinel")
        b.add("m1-api", "api", role="worker", parent="orch-m1", model="sonnet")
        b.add("m2-ui", "ui", role="worker", parent="orch-m2", model="sonnet")

        print("security — added_by kill scoping")
        # orch-m1 cannot kill sentinel
        denied_sentinel = False
        try:
            sr.kill_scoped(b, "sentinel", by="orch-m1")
        except PermissionError:
            denied_sentinel = True
        check("orchestrator cannot kill sentinel", denied_sentinel, True)

        # orch-m1 cannot kill m2-ui
        denied_sibling = False
        try:
            sr.kill_scoped(b, "m2-ui", by="orch-m1")
        except PermissionError:
            denied_sibling = True
        check("orch-m1 cannot kill m2-ui", denied_sibling, True)

        # orch-m1 CAN kill its own child m1-api
        ok = sr.kill_scoped(b, "m1-api", by="orch-m1")
        check("orch-m1 can kill its own m1-api", ok["killed"], True)

        # sentinel can kill any non-sentinel member
        ok2 = sr.kill_scoped(b, "orch-m2", by="sentinel")
        check("sentinel can kill orch-m2", ok2["killed"], True)

        print("routing — parked-member model & runner switching")
        sw = sr.set_member_model(b, "m2-ui", model="claude-opus-5-5", runner="anthropic")
        check("parked member model updated", sw["model"], "claude-opus-5-5")
        check("parked member runner updated", sw["runner"], "anthropic")

        # Working member rejects live switch
        b.patch_member("m2-ui", state="working")
        denied_working = False
        try:
            sr.set_member_model(b, "m2-ui", model="gemini-pro")
        except RuntimeError:
            denied_working = True
        check("working member refuses model switch", denied_working, True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILS:
        print(f"{len(FAILS)} FAILURES: {FAILS}")
        return 1
    print("all security & routing checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
