#!/usr/bin/env python3
"""Boost mode (/boost) for hermes-swarm (shoal).

Designed for problems that are *hard* rather than broad (race conditions,
tricky bugs, algorithms, subtle refactors) with no upfront scoping interview:

  1. Attempt phase:   @boost-r<N>-coder works in an isolated git worktree
                      (`share`) or clone (`branch`) and commits a candidate fix.
  2. Break-it phase:  @boost-r<N>-breaker (Landlock read-only) tries to break
                      the candidate via stress tests, edge cases, and real test
                      execution, recording a structured verdict on the commit SHA.
  3. Spot-check:      If broken, round N+1 starts fresh with the breaker's
                      failure report (never inheriting full transcript rot).
                      If unbroken, the candidate SHA is ready to land.

State persists under <board_root>/boost/<run_id>.json so cron/ticks can drive
the loop unattended without duplicating turns.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any

BOOST_DIR = "boost"
BOOST_CHANNEL = "boost"
RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
BOOST_TERMINAL_STATES = frozenset({"ready_to_land", "landed", "exhausted", "failed"})


def _load_engine():
    try:
        from . import engine  # type: ignore[no-redef]
        return engine
    except ImportError:
        import engine  # type: ignore[no-redef]
        return engine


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


class BoostRunner:
    """Iterative attempt -> adversarial break-it -> spot-check loop over Board."""

    def __init__(self, board: Any):
        self.board = board
        self.boost_dir = os.path.join(board.root, BOOST_DIR)

    def _run_path(self, run_id: str) -> str:
        if not RUN_ID_RE.match(run_id):
            raise ValueError(f"invalid boost run_id {run_id!r}")
        return os.path.join(self.boost_dir, f"{run_id}.json")

    def _load(self, run_id: str) -> dict[str, Any]:
        st = _read_json(self._run_path(run_id))
        if not st:
            raise ValueError(f"unknown boost run {run_id!r}")
        return st

    def _save(self, run_id: str, state: dict[str, Any]) -> None:
        state["updated_at"] = _utc_now()
        _write_json_atomic(self._run_path(run_id), state)

    def _add_member(
        self,
        name: str,
        brief: str,
        *,
        role: str,
        parent: str,
        workspace: str,
        repo: str,
        base: str,
        channels: list[str],
        model: str,
        readonly: bool,
    ) -> dict[str, Any]:
        ws = workspace if (workspace == "inherit" or repo) else "inherit"
        kwargs: dict[str, Any] = dict(
            role=role,
            parent=parent,
            workspace=ws,
            repo=repo if ws != "inherit" else "",
            base=base,
            channels=channels,
            wake_mode="mentions",
        )
        try:
            return self.board.add(
                name,
                brief,
                model=model,
                readonly=readonly,
                **kwargs,
            )
        except TypeError:
            return self.board.add(name, brief, **kwargs)

    def start(
        self,
        run_id: str,
        problem: str,
        *,
        test_cmd: str = "",
        max_rounds: int = 3,
        repo: str = "",
        base: str = "HEAD",
        workspace: str = "share",
        coder_model: str = "",
        breaker_model: str = "",
    ) -> dict[str, Any]:
        """Start a /boost run immediately (no scoping interview) and spawn round 1."""
        if not problem.strip():
            raise ValueError("problem statement is required")
        if max_rounds < 1:
            raise ValueError("max_rounds must be >= 1")
        path = self._run_path(run_id)
        if os.path.exists(path):
            raise ValueError(f"boost run {run_id!r} already exists")

        self.board.init(f"boost: {run_id}")
        self.board.create_channel(BOOST_CHANNEL, topic=f"Boost: {problem.strip()[:80]}")

        state: dict[str, Any] = {
            "version": 1,
            "run_id": run_id,
            "problem": problem.strip(),
            "test_cmd": test_cmd.strip(),
            "max_rounds": int(max_rounds),
            "repo": os.path.abspath(repo) if repo else "",
            "base": base,
            "workspace": workspace,
            "coder_model": coder_model,
            "breaker_model": breaker_model,
            "status": "attempting",
            "current_round": 0,
            "winning_sha": "",
            "winning_worker": "",
            "rounds": [],
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
        }
        self._save(run_id, state)
        r1 = self._spawn_round(run_id, prior_failure="")
        return {
            "started": True,
            "run_id": run_id,
            "round": 1,
            "coder": r1["coder"],
            "channel": BOOST_CHANNEL,
        }

    def _spawn_round(self, run_id: str, *, prior_failure: str) -> dict[str, Any]:
        state = self._load(run_id)
        rnum = len(state["rounds"]) + 1
        if rnum > state["max_rounds"]:
            state["status"] = "exhausted"
            self._save(run_id, state)
            raise ValueError(f"boost run {run_id!r} exhausted max_rounds={state['max_rounds']}")

        coder = f"boost-{run_id}-r{rnum}-coder"
        brief_lines = [
            f"Boost run `{run_id}` — Round {rnum}/{state['max_rounds']} (DeepCoder)",
            f"Problem: {state['problem']}",
        ]
        if state["test_cmd"]:
            brief_lines.append(f"Required verification command: `{state['test_cmd']}`")
        if prior_failure:
            brief_lines.append(
                f"Previous attempt was BROKEN by the adversarial breaker:\n{prior_failure}\n"
                "Fix the root cause (do not patch around the symptom) and commit your fix."
            )
        brief_lines.append(
            "Commit your changes in your workspace, run real tests, and post your commit SHA."
        )

        self._add_member(
            coder,
            "\n".join(brief_lines),
            role="worker",
            parent="coordinator",
            workspace=state["workspace"],
            repo=state["repo"],
            base=state["base"],
            channels=[BOOST_CHANNEL],
            model=state["coder_model"],
            readonly=False,
        )
        round_rec = {
            "round": rnum,
            "coder": coder,
            "breaker": f"boost-{run_id}-r{rnum}-breaker",
            "candidate_sha": "",
            "attempt_summary": "",
            "breaker_verdict": "",
            "breaker_report": "",
            "evidence_log": "",
            "started_at": _utc_now(),
            "finished_at": "",
        }
        state["rounds"].append(round_rec)
        state["current_round"] = rnum
        state["status"] = "attempting"
        self._save(run_id, state)

        self.board.post(
            "coordinator",
            f"@{coder} round {rnum}: solve and commit candidate fix.",
            channel=BOOST_CHANNEL,
        )
        return round_rec

    def submit_attempt(
        self,
        run_id: str,
        sha: str,
        summary: str = "",
    ) -> dict[str, Any]:
        """Record the coder's candidate SHA and spawn the read-only breaker."""
        sha_clean = sha.strip()
        if not sha_clean:
            raise ValueError("candidate git SHA is required")
        state = self._load(run_id)
        if state["status"] != "attempting":
            raise ValueError(f"boost run {run_id!r} is {state['status']}, not attempting")
        rrec = state["rounds"][-1]
        rrec["candidate_sha"] = sha_clean
        rrec["attempt_summary"] = summary.strip()

        breaker = rrec["breaker"]
        coder_log = os.path.join(self.board.root, "members", rrec["coder"], "turn.log")
        breaker_brief = (
            f"Boost run `{run_id}` — Round {rrec['round']} Adversarial Breaker (READ-ONLY)\n"
            f"Problem: {state['problem']}\n"
            f"Candidate SHA: {sha_clean}\n"
            f"Coder summary: {summary.strip() or '(none)'}\n"
            f"Coder turn log: {coder_log}\n"
            "Try to BREAK this candidate: probe race conditions, edge cases, regressions, "
            "and verify real test output (no mocked passes). Report verdict: 'unbroken' or 'broken'."
        )
        self._add_member(
            breaker,
            breaker_brief,
            role="challenger",
            parent="coordinator",
            workspace="inherit",
            repo="",
            base=state["base"],
            channels=[BOOST_CHANNEL],
            model=state["breaker_model"],
            readonly=True,
        )
        state["status"] = "breaking"
        self._save(run_id, state)

        self.board.post(
            "coordinator",
            f"@{breaker} try to break candidate SHA {sha_clean} from `{rrec['coder']}`.",
            channel=BOOST_CHANNEL,
        )
        return {
            "run_id": run_id,
            "round": rrec["round"],
            "candidate_sha": sha_clean,
            "breaker": breaker,
        }

    def record_break_result(
        self,
        run_id: str,
        verdict: str,
        sha: str,
        *,
        report: str = "",
        evidence_log: str = "",
        auto_next: bool = True,
    ) -> dict[str, Any]:
        """Record breaker verdict ('unbroken' | 'broken'). Auto-spawns next round if broken."""
        vnorm = verdict.strip().lower()
        if vnorm not in ("unbroken", "broken"):
            raise ValueError(f"verdict must be 'unbroken' or 'broken', got {verdict!r}")
        state = self._load(run_id)
        if state["status"] != "breaking":
            raise ValueError(f"boost run {run_id!r} is {state['status']}, not breaking")
        rrec = state["rounds"][-1]
        if sha.strip() != rrec["candidate_sha"]:
            raise ValueError(
                f"breaker SHA {sha.strip()!r} does not match candidate SHA {rrec['candidate_sha']!r}"
            )

        rrec["breaker_verdict"] = vnorm
        rrec["breaker_report"] = report.strip()
        rrec["evidence_log"] = evidence_log.strip()
        rrec["finished_at"] = _utc_now()

        if vnorm == "unbroken":
            state["status"] = "ready_to_land"
            state["winning_sha"] = rrec["candidate_sha"]
            state["winning_worker"] = rrec["coder"]
            self._save(run_id, state)
            self.board.post(
                "coordinator",
                f"boost `{run_id}` round {rrec['round']} UNBROKEN at SHA {rrec['candidate_sha']}. "
                f"Ready to land `{rrec['coder']}`.",
                channel=BOOST_CHANNEL,
            )
            return {
                "run_id": run_id,
                "round": rrec["round"],
                "status": "ready_to_land",
                "winning_sha": rrec["candidate_sha"],
                "winning_worker": rrec["coder"],
            }

        # Broken: retire failed round's breaker (keep failed coder if unlanded unless forced)
        roster = self.board.load()["members"]
        if rrec["breaker"] in roster and not roster[rrec["breaker"]].get("killed"):
            self.board.kill(rrec["breaker"], force=True)

        if rrec["round"] >= state["max_rounds"]:
            state["status"] = "exhausted"
            self._save(run_id, state)
            return {
                "run_id": run_id,
                "round": rrec["round"],
                "status": "exhausted",
                "next_round": None,
            }

        state["status"] = "needs_next_round" if auto_next else "broken"
        self._save(run_id, state)
        next_coder = None
        if auto_next:
            try:
                nxt = self._spawn_round(run_id, prior_failure=report.strip() or "candidate failed break-it check")
                next_coder = nxt["coder"]
            except (PermissionError, SystemExit) as exc:
                # When called from inside a Landlock RO Breaker sandbox, creating
                # the next round's git worktree on the read-only target repo hits
                # EACCES. Keep status='needs_next_round' so the outer coordinator's
                # run_loop()/tick() spawns the next round cleanly.
                msg = str(exc)
                if isinstance(exc, SystemExit) and "Permission denied" not in msg and "Read-only" not in msg:
                    raise
                return {
                    "run_id": run_id,
                    "round": rrec["round"],
                    "status": "needs_next_round",
                    "next_round": rrec["round"] + 1,
                    "next_coder": None,
                    "deferred": True,
                }
        return {
            "run_id": run_id,
            "round": rrec["round"],
            "status": "attempting" if auto_next else "broken",
            "next_round": rrec["round"] + 1 if auto_next else None,
            "next_coder": next_coder,
        }

    def status(self, run_id: str) -> dict[str, Any]:
        st = self._load(run_id)
        return {
            "run_id": st["run_id"],
            "problem": st["problem"],
            "status": st["status"],
            "current_round": st["current_round"],
            "max_rounds": st["max_rounds"],
            "winning_sha": st["winning_sha"],
            "winning_worker": st["winning_worker"],
            "rounds": [
                {
                    "round": r["round"],
                    "coder": r["coder"],
                    "candidate_sha": r["candidate_sha"],
                    "breaker_verdict": r["breaker_verdict"] or "pending",
                }
                for r in st["rounds"]
            ],
        }

    def tick(
        self,
        cmd_template: str,
        *,
        max_n: int = 1,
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
        run_id: str,
        cmd_template: str,
        *,
        max_iterations: int = 20,
        max_per_tick: int = 1,
        poll_interval: float = 0.0,
        timeout_seconds: float = 0.0,
        backend: str = "process",
        stop_on_idle: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Drive bounded ticks for a boost run until terminal state, cap, timeout, or idle."""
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
        state = self.status(run_id)
        if state["status"] in BOOST_TERMINAL_STATES:
            return {
                "run_id": run_id,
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

            if not dry_run and state["status"] == "needs_next_round":
                full = self._load(run_id)
                prior = ""
                if full.get("rounds"):
                    prior = full["rounds"][-1].get("breaker_report") or ""
                self._spawn_round(run_id, prior_failure=prior or "candidate failed break-it check")
                state = self.status(run_id)

            before_status = state["status"]
            before_round = state["current_round"]
            before_head = self.board.head() if hasattr(self.board, "head") else None
            tick_res = self.tick(cmd_template, **tick_kwargs)
            ticks.append({"iteration": iteration, **tick_res})
            state = self.status(run_id)

            if state["status"] in BOOST_TERMINAL_STATES:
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
            state_changed = (
                (state["status"] != before_status)
                or (state["current_round"] != before_round)
                or (before_head is not None and after_head != before_head)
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
            "run_id": run_id,
            "status": state["status"],
            "iterations": len(ticks),
            "ticks": ticks,
            "stop_reason": stop_reason,
            "final_state": state,
        }


BoostBoard = BoostRunner
