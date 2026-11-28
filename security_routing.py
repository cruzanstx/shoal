#!/usr/bin/env python3
"""Security (added_by kill scoping) and inspectable per-member model/runner routing.

Closes two documented gaps from README.md:
  1. `added_by` enforcement: a non-coordinator caller (e.g. @orch-m1) may only
     kill members whose `parent` / `added_by` chain it owns, and can never kill
     @sentinel or another milestone's workers.
  2. Inspectable per-member `model` and `runner` fields, plus live switching on
     parked (`waiting` / `paused`) members — refusing switches while `working`.
"""
from __future__ import annotations

from typing import Any

PRIVILEGED_CALLERS = {"coordinator", "human", "sentinel"}


def is_descendant(members: dict[str, dict[str, Any]], actor: str, target: str) -> bool:
    """Return True if `actor` spawned `target` (directly or transitively)."""
    cur = target
    visited: set[str] = set()
    while cur and cur not in visited:
        visited.add(cur)
        m = members.get(cur)
        if not m:
            return False
        parent = (m.get("added_by") or m.get("parent") or "coordinator").strip()
        if parent == actor:
            return True
        if parent == "coordinator":
            return False
        cur = parent
    return False


def assert_can_kill(
    board: Any,
    target: str,
    *,
    by: str = "coordinator",
) -> None:
    """Enforce `added_by` kill scoping. Raises PermissionError on violation."""
    roster = board.load()["members"]
    if target not in roster:
        raise ValueError(f"no member {target!r}")
    actor = (by or "coordinator").strip()
    if actor in ("coordinator", "human"):
        return
    target_role = roster[target].get("role", "worker")
    if target_role == "sentinel" or target == "sentinel":
        raise PermissionError(f"{actor!r} cannot kill protected sentinel {target!r}")
    if actor == "sentinel":
        return
    if not is_descendant(roster, actor, target):
        owner = roster[target].get("added_by") or roster[target].get("parent") or "coordinator"
        raise PermissionError(
            f"{actor!r} cannot kill {target!r} (owned by {owner!r})"
        )


def kill_scoped(
    board: Any,
    target: str,
    *,
    by: str = "coordinator",
    force: bool = False,
) -> dict[str, Any]:
    """Kill `target` only if `by` is authorized by `added_by` scoping."""
    assert_can_kill(board, target, by=by)
    return board.kill(target, force=force)


def set_member_model(
    board: Any,
    name: str,
    *,
    model: str | None = None,
    runner: str | None = None,
) -> dict[str, Any]:
    """Switch `model` and/or `runner` on a parked member (refuses while working)."""
    roster = board.load()["members"]
    m = roster.get(name)
    if m is None:
        raise ValueError(f"no member {name!r}")
    if m.get("killed"):
        raise ValueError(f"member {name!r} is killed")
    if m.get("state") == "working":
        raise RuntimeError(
            f"cannot switch model/runner while {name!r} is working; wait for it to park"
        )
    fields: dict[str, Any] = {}
    if model is not None:
        fields["model"] = model.strip()
    if runner is not None:
        fields["runner"] = runner.strip()
    if not fields:
        raise ValueError("specify at least one of model or runner")
    board.patch_member(name, **fields)
    updated = board.load()["members"][name]
    return {
        "name": name,
        "model": updated.get("model", ""),
        "runner": updated.get("runner", ""),
        "state": updated.get("state", ""),
    }
