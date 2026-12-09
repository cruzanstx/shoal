#!/usr/bin/env python3
"""Teamwork orchestration layer for hermes-swarm (shoal).

Layers long-horizon, milestone-gated multi-agent execution on top of the
append-only swarm board without replacing /swarm:

- Phase 1 contract on disk (<board_root>/teamwork/):
    spec.md          locked scope & acceptance criteria
    integrity.json   forbidden shortcuts & required verification commands
    milestones.json  ordered milestones, channels, and SHA-locked gate verdicts
    artifacts/       per-milestone summary.md files for fresh-context handoffs
- Sentinel + fresh-context Project Orchestrators (@orch-m1, @orch-m2, ...)
- Kernel-enforced read-only roles via landlock_ro.py (explorer, critic,
  challenger, auditor, success-auditor)
- Deterministic adversarial gates: a milestone cannot advance until critic,
  challenger, and auditor all record a PASS verdict for the same git SHA.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import sys
import time
from typing import Any

TEAMWORK_DIR = "teamwork"
SPEC_FILE = "spec.md"
INTEGRITY_FILE = "integrity.json"
MILESTONES_FILE = "milestones.json"
ARTIFACTS_DIR = "artifacts"
TEAMWORK_CHANNEL = "teamwork"

REQUIRED_GATES = ("critic", "challenger", "auditor")
ALL_GATE_ROLES = ("critic", "challenger", "auditor", "success-auditor")
TEAMWORK_TERMINAL_STATES = frozenset({"complete", "completed", "failed", "aborted"})


def _load_engine():
    try:
        from . import engine  # type: ignore[no-redef]
        return engine
    except ImportError:
        import engine  # type: ignore[no-redef]
        return engine

ROLE_PRESETS: dict[str, dict[str, Any]] = {
    "sentinel": {
        "readonly": True,
        "workspace": "inherit",
        "wake_mode": "mentions",
        "directive": (
            "You are the long-lived Sentinel. Track overall progress against "
            "teamwork/spec.md, post concise status updates on #teamwork, "
            "trigger milestone transitions, and run final sign-off only after "
            "`success-auditor` passes."
        ),
    },
    "orchestrator": {
        "readonly": True,
        "workspace": "inherit",
        "wake_mode": "mentions",
        "directive": (
            "You are a scoped Milestone Orchestrator. Decompose ONLY your "
            "assigned milestone, coordinate workers on your milestone channel, "
            "trigger critic/challenger/auditor gates on the landed commit SHA, "
            "and write a concise handoff summary before retiring."
        ),
    },
    "explorer": {
        "readonly": True,
        "workspace": "inherit",
        "wake_mode": "mentions",
        "directive": (
            "You are a read-only Explorer. Trace call chains, inspect files, "
            "and report exact file paths and line references. You cannot edit "
            "the repository."
        ),
    },
    "worker": {
        "readonly": False,
        "workspace": "share",
        "wake_mode": "mentions",
        "directive": (
            "You are an implementation Worker. Work strictly inside your "
            "assigned workspace, run real tests (never mock or fake passes), "
            "commit your changes, and report the commit SHA when done."
        ),
    },
    "critic": {
        "readonly": True,
        "workspace": "inherit",
        "wake_mode": "mentions",
        "directive": (
            "You are the adversarial Critic. Review architecture, interfaces, "
            "edge cases, and adherence to teamwork/spec.md. Record a verdict "
            "(pass or fail) tied to the exact git SHA."
        ),
    },
    "challenger": {
        "readonly": True,
        "workspace": "inherit",
        "wake_mode": "mentions",
        "directive": (
            "You are the adversarial Challenger. Probe failure modes, race "
            "conditions, and boundary inputs against the milestone target. "
            "Record a verdict (pass or fail) tied to the exact git SHA."
        ),
    },
    "auditor": {
        "readonly": True,
        "workspace": "inherit",
        "wake_mode": "mentions",
        "directive": (
            "You are the Integrity Auditor. Inspect worker turn.log output and "
            "command exit codes against teamwork/integrity.json. Reject mocked "
            "test passes, skipped checks, or unverified claims. Record a verdict "
            "tied to the exact git SHA with log evidence."
        ),
    },
    "success-auditor": {
        "readonly": True,
        "workspace": "inherit",
        "wake_mode": "mentions",
        "directive": (
            "You are the final Success Auditor. Perform one end-to-end "
            "verification of all milestones against teamwork/spec.md and "
            "teamwork/integrity.json before final delivery."
        ),
    },
}

DEFAULT_INTEGRITY: dict[str, Any] = {
    "forbidden_shortcuts": [
        "mocked_test_pass",
        "skipped_required_checks",
        "uncommitted_changes",
    ],
    "required_commands": [],
    "require_sha_match": True,
    "require_auditor_log_check": True,
}

MILESTONE_ID_RE = re.compile(r"^m[1-9][0-9]*$")


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _write_json_atomic(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _read_json(path: str, default: Any = None) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def landlock_script_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "landlock_ro.py")


def wrap_landlock(
    argv: list[str],
    writable_roots: list[str],
    *,
    python: str | None = None,
    script_path: str | None = None,
) -> list[str]:
    """Wrap a worker argv in landlock_ro.py so only writable_roots are writable.

    Always returns a flat argv list (no shell interpolation).
    """
    if not argv:
        raise ValueError("cannot wrap empty command")
    roots = [os.path.abspath(p) for p in writable_roots if p]
    if not roots:
        raise ValueError("landlock requires at least one writable root")
    ll = script_path or landlock_script_path()
    py = python or sys.executable
    return [py, ll, *roots, "--", *argv]


def format_role_prompt(board: Any, name: str, role: str, base_prompt: str) -> str:
    """Append Teamwork contract pointers & role directive to a worker prompt."""
    preset = ROLE_PRESETS.get(role)
    if not preset:
        return base_prompt
    tw_dir = os.path.join(board.root, TEAMWORK_DIR)
    if not os.path.isdir(tw_dir):
        return base_prompt
    lines = [
        base_prompt.rstrip(),
        "",
        f"## Teamwork Role: {role}",
        preset["directive"],
        "",
        "## Teamwork Contract Files",
        f"- Spec: {os.path.join(tw_dir, SPEC_FILE)}",
        f"- Integrity rules: {os.path.join(tw_dir, INTEGRITY_FILE)}",
        f"- Milestones state: {os.path.join(tw_dir, MILESTONES_FILE)}",
        f"- Handoff artifacts: {os.path.join(tw_dir, ARTIFACTS_DIR)}",
    ]
    if preset["readonly"]:
        lines.append(
            "- Filesystem mode: READ-ONLY outside your member directory "
            "(enforced by Landlock)."
        )
    if role == "auditor":
        lines.append(
            f"- Worker logs live under: {os.path.join(board.root, 'members', '<worker>', 'turn.log')}"
        )
    return "\n".join(lines) + "\n"


class TeamworkBoard:
    """Milestone-driven Teamwork state layered on top of engine.Board."""

    def __init__(self, board: Any):
        self.board = board
        self.tw_dir = os.path.join(board.root, TEAMWORK_DIR)
        self.spec_path = os.path.join(self.tw_dir, SPEC_FILE)
        self.integrity_path = os.path.join(self.tw_dir, INTEGRITY_FILE)
        self.milestones_path = os.path.join(self.tw_dir, MILESTONES_FILE)
        self.artifacts_dir = os.path.join(self.tw_dir, ARTIFACTS_DIR)

    def is_initialized(self) -> bool:
        return os.path.isfile(self.milestones_path)

    def _load_state(self) -> dict[str, Any]:
        st = _read_json(self.milestones_path)
        if not st:
            raise ValueError(f"teamwork not initialized on board {self.board.root}")
        return st

    def _save_state(self, state: dict[str, Any]) -> None:
        state["updated_at"] = _utc_now()
        _write_json_atomic(self.milestones_path, state)

    @contextlib.contextmanager
    def _state_lock(self):
        """Serialize read-modify-write updates to milestones.json across parallel workers."""
        os.makedirs(self.tw_dir, exist_ok=True)
        lock_path = os.path.join(self.tw_dir, ".milestones.lock")
        with open(lock_path, "a+") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def _add_member(
        self,
        name: str,
        brief: str,
        role: str,
        *,
        parent: str = "coordinator",
        workspace: str | None = None,
        repo: str = "",
        base: str = "HEAD",
        channels: list[str] | None = None,
        model: str = "",
    ) -> dict[str, Any]:
        preset = ROLE_PRESETS.get(role, ROLE_PRESETS["worker"])
        ws = workspace or preset["workspace"]
        if ws != "inherit" and not repo:
            ws = "inherit"
        kwargs: dict[str, Any] = dict(
            role=role,
            parent=parent,
            workspace=ws,
            repo=repo if ws != "inherit" else "",
            base=base,
            channels=channels,
            wake_mode=preset["wake_mode"],
        )
        # Support both patched Board.add (with model/readonly) and unpatched Board.add
        try:
            return self.board.add(
                name,
                brief,
                model=model,
                readonly=preset["readonly"],
                **kwargs,
            )
        except TypeError:
            return self.board.add(name, brief, **kwargs)

    def init_teamwork(
        self,
        goal: str,
        spec: str,
        milestones: list[dict[str, str]],
        *,
        integrity: dict[str, Any] | None = None,
        repo: str = "",
        sentinel_model: str = "",
    ) -> dict[str, Any]:
        """Initialize Phase 1 contract artifacts, #teamwork channel, and @sentinel."""
        if not goal.strip():
            raise ValueError("goal is required")
        if not milestones:
            raise ValueError("at least one milestone is required")

        self.board.init(goal.strip())
        os.makedirs(self.artifacts_dir, exist_ok=True)

        with open(self.spec_path, "w", encoding="utf-8") as f:
            f.write(spec.rstrip() + "\n")

        merged_integrity = dict(DEFAULT_INTEGRITY)
        if integrity:
            merged_integrity.update(integrity)
        _write_json_atomic(self.integrity_path, merged_integrity)

        normalized: list[dict[str, Any]] = []
        for idx, m in enumerate(milestones, start=1):
            mid = m.get("id") or f"m{idx}"
            if not MILESTONE_ID_RE.match(mid):
                raise ValueError(f"invalid milestone id {mid!r} (expected m1, m2, ...)")
            title = (m.get("title") or "").strip()
            if not title:
                raise ValueError(f"milestone {mid} requires a title")
            normalized.append(
                {
                    "id": mid,
                    "title": title,
                    "acceptance": (m.get("acceptance") or "").strip(),
                    "status": "pending",
                    "channel": mid,
                    "orchestrator": f"orch-{mid}",
                    "workers": [],
                    "gate_verdicts": {},
                    "landed_sha": "",
                    "summary_path": "",
                    "started_at": "",
                    "completed_at": "",
                }
            )

        state = {
            "version": 1,
            "goal": goal.strip(),
            "repo": os.path.abspath(repo) if repo else "",
            "status": "initialized",
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
            "milestones": normalized,
            "final_audit": {},
        }
        self._save_state(state)

        self.board.create_channel(TEAMWORK_CHANNEL, topic=f"Teamwork: {goal.strip()}")
        sentinel_brief = (
            f"Goal: {goal.strip()}\n"
            f"Spec: {self.spec_path}\n"
            f"Integrity: {self.integrity_path}\n"
            f"Milestones: {', '.join(m['id'] for m in normalized)}\n"
            "Coordinate milestone handoffs on #teamwork and trigger `success-auditor` "
            "once all milestones pass."
        )
        roster = self.board.load()["members"]
        if "sentinel" not in roster:
            self._add_member(
                "sentinel",
                sentinel_brief,
                role="sentinel",
                channels=[TEAMWORK_CHANNEL],
                model=sentinel_model,
            )

        return {
            "initialized": True,
            "root": self.board.root,
            "goal": state["goal"],
            "milestones": [m["id"] for m in normalized],
            "spec_path": self.spec_path,
            "integrity_path": self.integrity_path,
        }

    def _find_milestone(self, state: dict[str, Any], milestone_id: str) -> dict[str, Any]:
        for m in state["milestones"]:
            if m["id"] == milestone_id:
                return m
        raise ValueError(f"unknown milestone {milestone_id!r}")

    def start_milestone(
        self,
        milestone_id: str,
        *,
        orchestrator_model: str = "",
        base: str = "HEAD",
    ) -> dict[str, Any]:
        """Start a milestone with a fresh-context @orch-m<N> and dedicated #m<N> channel."""
        state = self._load_state()
        target = self._find_milestone(state, milestone_id)
        if target["status"] == "passed":
            raise ValueError(f"milestone {milestone_id!r} already passed")

        # Enforce sequential ordering: earlier milestones must have passed
        for m in state["milestones"]:
            if m["id"] == milestone_id:
                break
            if m["status"] != "passed":
                raise ValueError(
                    f"cannot start {milestone_id}: prior milestone {m['id']} is {m['status']}"
                )

        prior_summaries: list[str] = []
        for m in state["milestones"]:
            if m["id"] == milestone_id:
                break
            if m.get("summary_path") and os.path.isfile(m["summary_path"]):
                prior_summaries.append(f"- {m['id']} ({m['title']}): {m['summary_path']}")

        self.board.create_channel(target["channel"], topic=f"{milestone_id}: {target['title']}")

        orch_name = target["orchestrator"]
        brief_lines = [
            f"Milestone {milestone_id}: {target['title']}",
            f"Acceptance criteria: {target['acceptance'] or 'See spec.md'}",
            f"Spec: {self.spec_path}",
            f"Integrity rules: {self.integrity_path}",
            f"Base ref: {base}",
        ]
        if prior_summaries:
            brief_lines.append("Prior milestone summaries (read these, NOT old transcripts):")
            brief_lines.extend(prior_summaries)
        brief_lines.append(
            f"Spawn workers on #{target['channel']}, land verified work, then wake "
            f"`{milestone_id}-critic`, `{milestone_id}-challenger`, and `{milestone_id}-auditor`."
        )

        roster = self.board.load()["members"]
        if orch_name not in roster:
            self._add_member(
                orch_name,
                "\n".join(brief_lines),
                role="orchestrator",
                parent="sentinel",
                channels=[TEAMWORK_CHANNEL, target["channel"]],
                model=orchestrator_model,
            )

        target["status"] = "active"
        target["started_at"] = _utc_now()
        state["status"] = "active"
        self._save_state(state)

        rec = self.board.post(
            "sentinel",
            f"@{orch_name} start milestone {milestone_id}: {target['title']}",
            channel=target["channel"],
        )
        return {
            "milestone": milestone_id,
            "orchestrator": orch_name,
            "channel": target["channel"],
            "prior_summaries": len(prior_summaries),
            "kickoff_seq": rec["seq"],
        }

    def spawn_milestone_team(
        self,
        milestone_id: str,
        workers: list[dict[str, str]],
        *,
        base: str = "HEAD",
        models: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Group-spawn milestone workers (isolated worktrees) and read-only gate roles."""
        state = self._load_state()
        target = self._find_milestone(state, milestone_id)
        if target["status"] not in ("active", "gating"):
            raise ValueError(f"milestone {milestone_id!r} is {target['status']}, not active")

        models = models or {}
        repo = state.get("repo") or ""
        ch = target["channel"]
        orch = target["orchestrator"]
        spawned: list[str] = []

        for w in workers:
            slug = (w.get("name") or "").strip()
            brief = (w.get("brief") or "").strip()
            if not slug or not brief:
                raise ValueError("each worker requires 'name' and 'brief'")
            full_name = slug if slug.startswith(f"{milestone_id}-") else f"{milestone_id}-{slug}"
            role = w.get("role") or "worker"
            self._add_member(
                full_name,
                brief,
                role=role,
                parent=orch,
                repo=repo,
                base=base,
                channels=[ch],
                model=models.get(role, ""),
            )
            spawned.append(full_name)
            if full_name not in target["workers"]:
                target["workers"].append(full_name)

        gate_briefs = {
            "critic": (
                f"Review architecture, interfaces, and spec adherence for {milestone_id} "
                f"({target['title']}). Record a pass/fail verdict with the exact git SHA."
            ),
            "challenger": (
                f"Write adversarial edge-case probes and stress checks for {milestone_id} "
                f"({target['title']}). Record a pass/fail verdict with the exact git SHA."
            ),
            "auditor": (
                f"Audit worker turn.log outputs and exit codes for {milestone_id} against "
                f"{self.integrity_path}. Reject mocked/faked test passes. Record a verdict "
                "with the exact git SHA and log evidence."
            ),
        }
        roster = self.board.load()["members"]
        for gate_role, gbrief in gate_briefs.items():
            gname = f"{milestone_id}-{gate_role}"
            if gname not in roster:
                self._add_member(
                    gname,
                    gbrief,
                    role=gate_role,
                    parent=orch,
                    channels=[ch],
                    model=models.get(gate_role, ""),
                )
                spawned.append(gname)

        self._save_state(state)
        return {"milestone": milestone_id, "spawned": spawned, "channel": ch}

    def record_gate_verdict(
        self,
        milestone_id: str,
        role: str,
        verdict: str,
        sha: str,
        *,
        summary: str = "",
        evidence_log: str = "",
        seq: int = 0,
    ) -> dict[str, Any]:
        """Record an adversarial gate verdict tied to a specific git SHA."""
        if role not in ALL_GATE_ROLES:
            raise ValueError(f"unknown gate role {role!r}; use {ALL_GATE_ROLES}")
        verdict_norm = verdict.strip().lower()
        if verdict_norm not in ("pass", "fail"):
            raise ValueError(f"verdict must be 'pass' or 'fail', got {verdict!r}")
        sha_clean = sha.strip()
        if not sha_clean:
            raise ValueError("git SHA is required for gate verdicts")

        with self._state_lock():
            state = self._load_state()
            entry = {
                "role": role,
                "verdict": verdict_norm,
                "sha": sha_clean,
                "summary": summary.strip(),
                "evidence_log": evidence_log.strip(),
                "seq": int(seq or 0),
                "recorded_at": _utc_now(),
            }

            if role == "success-auditor":
                state["final_audit"] = entry
                if verdict_norm == "pass":
                    state["status"] = "completed"
                self._save_state(state)
                return {"milestone": "final", **entry}

            target = self._find_milestone(state, milestone_id)
            target["gate_verdicts"][role] = entry
            if target["status"] == "active":
                target["status"] = "gating"
            self._save_state(state)
            return {"milestone": milestone_id, **entry}

    def evaluate_gates(
        self,
        milestone_id: str,
        *,
        current_sha: str = "",
    ) -> dict[str, Any]:
        """Deterministically evaluate whether a milestone's adversarial gates pass."""
        state = self._load_state()
        target = self._find_milestone(state, milestone_id)
        integrity = _read_json(self.integrity_path, DEFAULT_INTEGRITY)
        verdicts = target.get("gate_verdicts") or {}

        reasons: list[str] = []
        shas: set[str] = set()

        for gate in REQUIRED_GATES:
            v = verdicts.get(gate)
            if not v:
                reasons.append(f"missing {gate} verdict")
                continue
            if v.get("verdict") != "pass":
                reasons.append(f"{gate} verdict is {v.get('verdict')!r}")
            sha = (v.get("sha") or "").strip()
            if sha:
                shas.add(sha)
            if current_sha and sha != current_sha.strip():
                reasons.append(
                    f"{gate} verified SHA {sha!r}, expected {current_sha.strip()!r}"
                )
            if (
                gate == "auditor"
                and integrity.get("require_auditor_log_check", True)
                and not (v.get("evidence_log") or "").strip()
            ):
                reasons.append("auditor verdict missing turn.log evidence")

        if integrity.get("require_sha_match", True) and len(shas) > 1:
            reasons.append(f"gate SHA mismatch across reviewers: {sorted(shas)}")

        passed = len(reasons) == 0
        return {
            "milestone": milestone_id,
            "passed": passed,
            "reasons": reasons,
            "shas": sorted(shas),
            "verdicts": {g: (verdicts.get(g) or {}).get("verdict", "missing") for g in REQUIRED_GATES},
        }

    def _retire_prefix(self, prefix: str, force: bool = False) -> list[str]:
        """Kill all non-killed members matching a prefix (or exact orchestrator)."""
        roster = self.board.load()["members"]
        killed: list[str] = []
        for name, m in sorted(roster.items()):
            if m.get("killed"):
                continue
            if name.startswith(prefix):
                self.board.kill(name, force=force)
                killed.append(name)
        return killed

    def complete_milestone(
        self,
        milestone_id: str,
        summary: str,
        *,
        current_sha: str = "",
        force_kill: bool = False,
        success_auditor_model: str = "",
    ) -> dict[str, Any]:
        """Enforce gates, persist handoff summary, retire milestone team, advance state."""
        gate = self.evaluate_gates(milestone_id, current_sha=current_sha)
        if not gate["passed"]:
            return {
                "completed": False,
                "milestone": milestone_id,
                "reasons": gate["reasons"],
            }

        state = self._load_state()
        target = self._find_milestone(state, milestone_id)

        art_dir = os.path.join(self.artifacts_dir, milestone_id)
        os.makedirs(art_dir, exist_ok=True)
        summary_path = os.path.join(art_dir, "summary.md")
        final_sha = current_sha.strip() or (gate["shas"][0] if gate["shas"] else "")
        with open(summary_path, "w", encoding="utf-8") as f:
            f.write(f"# Milestone {milestone_id}: {target['title']}\n\n")
            f.write(f"- Verified SHA: `{final_sha}`\n")
            f.write(f"- Completed at: {_utc_now()}\n\n")
            f.write(summary.strip() + "\n")

        retired = self._retire_prefix(f"{milestone_id}-", force=force_kill)
        orch = target["orchestrator"]
        roster = self.board.load()["members"]
        if orch in roster and not roster[orch].get("killed"):
            self.board.kill(orch, force=force_kill)
            retired.append(orch)

        target["status"] = "passed"
        target["landed_sha"] = final_sha
        target["summary_path"] = summary_path
        target["completed_at"] = _utc_now()

        all_passed = all(m["status"] == "passed" for m in state["milestones"])
        next_milestone = next(
            (m["id"] for m in state["milestones"] if m["status"] == "pending"),
            None,
        )

        spawned_final = False
        if all_passed:
            state["status"] = "final_audit"
            if "success-auditor" not in self.board.load()["members"]:
                self._add_member(
                    "success-auditor",
                    (
                        f"Run final end-to-end audit for goal: {state['goal']}\n"
                        f"Spec: {self.spec_path}\n"
                        f"Integrity: {self.integrity_path}\n"
                        f"Milestone summaries: {self.artifacts_dir}"
                    ),
                    role="success-auditor",
                    parent="sentinel",
                    channels=[TEAMWORK_CHANNEL],
                    model=success_auditor_model,
                )
                spawned_final = True
            self.board.post(
                "sentinel",
                f"@success-auditor all milestones passed (latest SHA {final_sha}). Run final audit.",
                channel=TEAMWORK_CHANNEL,
            )
        else:
            self.board.post(
                "sentinel",
                f"milestone {milestone_id} passed (SHA {final_sha}). Ready for {next_milestone}.",
                channel=TEAMWORK_CHANNEL,
            )

        self._save_state(state)
        return {
            "completed": True,
            "milestone": milestone_id,
            "sha": final_sha,
            "summary_path": summary_path,
            "retired": retired,
            "next_milestone": next_milestone,
            "final_audit_triggered": spawned_final,
        }

    def status(self) -> dict[str, Any]:
        """Structured Teamwork status for tools, CLI, and /teamwork."""
        state = self._load_state()
        rows = []
        for m in state["milestones"]:
            g = {
                role: (m.get("gate_verdicts") or {}).get(role, {}).get("verdict", "-")
                for role in REQUIRED_GATES
            }
            rows.append(
                {
                    "id": m["id"],
                    "title": m["title"],
                    "status": m["status"],
                    "channel": m["channel"],
                    "orchestrator": m["orchestrator"],
                    "workers": m.get("workers") or [],
                    "gates": g,
                    "landed_sha": m.get("landed_sha") or "",
                }
            )
        return {
            "root": self.board.root,
            "goal": state["goal"],
            "status": state["status"],
            "milestones": rows,
            "final_audit": state.get("final_audit") or {},
        }

    def tick(
        self,
        cmd_template: str,
        *,
        max_n: int = 3,
        backend: str = "process",
        dry_run: bool = False,
        turn_timeout: float | None = None,
    ) -> dict[str, Any]:
        """Run one bounded scheduler tick against the underlying swarm board."""
        if not (cmd_template or "").strip():
            raise ValueError("cmd_template is required")
        if backend not in ("process", "tmux"):
            raise ValueError(f"unknown backend {backend!r}")
        if max_n < 1:
            raise ValueError("max_n must be >= 1")
        if turn_timeout is not None and turn_timeout < 0:
            raise ValueError("turn_timeout must be >= 0")
        eng = _load_engine()
        plan = eng.plan_tick(self.board, max_n=max_n, dry_run=dry_run)
        if dry_run:
            return {
                "dry_run": True,
                "batch": list(plan["batch"]),
                "candidates": list(plan["candidates"]),
                "results": [],
                "events": list(plan["events"]),
                "harvested": list(plan.get("harvested") or []),
                "idle": plan.get("idle"),
                "started": 0,
                "progressed": bool(plan["batch"]),
            }
        batch_kwargs: dict[str, Any] = {
            "backend": backend,
            "events": plan["events"],
        }
        if turn_timeout is not None:
            batch_kwargs["turn_timeout"] = turn_timeout
        results = eng.run_batch(
            self.board,
            plan["batch"],
            cmd_template,
            **batch_kwargs,
        )
        started = sum(1 for r in results if r.get("started"))
        harvested = list(plan.get("harvested") or [])
        return {
            "dry_run": False,
            "batch": list(plan["batch"]),
            "candidates": list(plan["candidates"]),
            "results": list(results),
            "events": list(plan["events"]),
            "harvested": harvested,
            "idle": plan.get("idle"),
            "started": started,
            "progressed": (started > 0) or bool(harvested),
        }

    def run_loop(
        self,
        cmd_template: str,
        *,
        max_iterations: int = 20,
        max_per_tick: int = 3,
        poll_interval: float = 0.0,
        timeout_seconds: float = 0.0,
        backend: str = "process",
        stop_on_idle: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Drive bounded ticks until terminal state, iteration cap, timeout, or idle."""
        if not (cmd_template or "").strip():
            raise ValueError("cmd_template is required")
        if max_iterations < 1:
            raise ValueError("max_iterations must be >= 1")
        if max_per_tick < 1:
            raise ValueError("max_per_tick must be >= 1")
        if poll_interval < 0:
            raise ValueError("poll_interval must be >= 0")
        if timeout_seconds < 0:
            raise ValueError("timeout_seconds must be >= 0")
        if backend not in ("process", "tmux"):
            raise ValueError(f"unknown backend {backend!r}")

        started_at = time.monotonic()
        ticks: list[dict[str, Any]] = []
        state = self.status()
        if state["status"] in TEAMWORK_TERMINAL_STATES:
            return {
                "status": state["status"],
                "iterations": 0,
                "ticks": ticks,
                "stop_reason": "terminal_state",
                "final_state": state,
            }

        stop_reason = "max_iterations"
        for iteration in range(1, max_iterations + 1):
            tick_kwargs: dict[str, Any] = {
                "max_n": max_per_tick,
                "backend": backend,
                "dry_run": dry_run,
            }
            if timeout_seconds > 0:
                remaining = timeout_seconds - (time.monotonic() - started_at)
                if remaining <= 0:
                    stop_reason = "timeout"
                    break
                tick_kwargs["turn_timeout"] = remaining

            before_status = state["status"]
            before_head = self.board.head() if hasattr(self.board, "head") else None
            tick_res = self.tick(cmd_template, **tick_kwargs)
            ticks.append({"iteration": iteration, **tick_res})
            state = self.status()

            if state["status"] in TEAMWORK_TERMINAL_STATES:
                stop_reason = "terminal_state"
                break

            if dry_run:
                stop_reason = "dry_run"
                break

            if timeout_seconds > 0 and (
                (time.monotonic() - started_at) >= timeout_seconds
                or any(r.get("deadline_exceeded") for r in (tick_res.get("results") or []))
            ):
                stop_reason = "timeout"
                break

            after_head = self.board.head() if hasattr(self.board, "head") else None
            if "progressed" in tick_res:
                tick_progressed = bool(tick_res["progressed"])
            else:
                tick_progressed = bool(
                    any(r.get("started") for r in (tick_res.get("results") or []))
                    or tick_res.get("harvested")
                    or tick_res.get("started")
                )
            state_changed = (state["status"] != before_status) or (
                before_head is not None and after_head != before_head
            )
            made_progress = tick_progressed or state_changed

            idle_kind = (tick_res.get("idle") or {}).get("kind")
            if stop_on_idle and not made_progress and idle_kind != "running":
                stop_reason = "idle"
                break

            if iteration >= max_iterations:
                stop_reason = "max_iterations"
                break

            if poll_interval > 0:
                if timeout_seconds > 0:
                    remaining = timeout_seconds - (time.monotonic() - started_at)
                    if remaining <= 0:
                        stop_reason = "timeout"
                        break
                    time.sleep(min(poll_interval, remaining))
                else:
                    time.sleep(poll_interval)

        return {
            "status": state["status"],
            "iterations": len(ticks),
            "ticks": ticks,
            "stop_reason": stop_reason,
            "final_state": state,
        }
