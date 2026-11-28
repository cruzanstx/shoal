#!/usr/bin/env python3
"""Phase 1 scoping interview (/grill-me) for shoal /teamwork.

Guides a user (in Discord or CLI) through a short, structured Q&A that
produces validated `spec.md`, `integrity.json`, and `milestones` payloads
ready to pass straight into `TeamworkBoard.init_teamwork(...)`.

State persists under <board_root>/teamwork/scoping.json so the interview
can span multiple chat turns without losing answers.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

SCOPING_FILE = os.path.join("teamwork", "scoping.json")

QUESTIONS: list[dict[str, Any]] = [
    {
        "key": "goal",
        "prompt": "What is the concrete end goal of this project (1-2 sentences)?",
        "required": True,
    },
    {
        "key": "constraints",
        "prompt": "What hard constraints, non-goals, or off-limits files/systems apply?",
        "required": False,
    },
    {
        "key": "required_commands",
        "prompt": "Which real verification commands must pass (comma-separated, e.g. `pytest -q, ruff check .`)?",
        "required": True,
    },
    {
        "key": "forbidden_shortcuts",
        "prompt": "Any extra shortcuts to forbid in Integrity Mode (beyond mocked test passes & skipped checks)?",
        "required": False,
    },
    {
        "key": "milestones",
        "prompt": (
            "List ordered milestones as `Title | Acceptance criteria` (one per line, "
            "or semicolon-separated)."
        ),
        "required": True,
    },
]


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _write_json_atomic(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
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


def parse_milestones_text(raw: str) -> list[dict[str, str]]:
    """Parse newline- or semicolon-delimited `Title | Acceptance` entries."""
    chunks: list[str] = []
    for line in raw.replace(";", "\n").splitlines():
        s = line.strip().lstrip("-*0123456789.) ").strip()
        if s:
            chunks.append(s)
    out: list[dict[str, str]] = []
    for idx, item in enumerate(chunks, start=1):
        if "|" in item:
            title, acc = item.split("|", 1)
        else:
            title, acc = item, ""
        title = title.strip()
        if not title:
            continue
        out.append({"id": f"m{idx}", "title": title, "acceptance": acc.strip()})
    return out


class ScopingSession:
    """Stateful /grill-me interview persisted inside a board directory."""

    def __init__(self, board: Any):
        self.board = board
        self.path = os.path.join(board.root, SCOPING_FILE)

    def _load(self) -> dict[str, Any]:
        return _read_json(self.path) or {
            "status": "new",
            "answers": {},
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
        }

    def _save(self, st: dict[str, Any]) -> None:
        st["updated_at"] = _utc_now()
        _write_json_atomic(self.path, st)

    def next_question(self) -> dict[str, Any] | None:
        st = self._load()
        ans = st.get("answers") or {}
        for q in QUESTIONS:
            if q["key"] not in ans:
                return q
        return None

    def start(self, initial_goal: str = "") -> dict[str, Any]:
        st = {
            "status": "interviewing",
            "answers": {},
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
        }
        if initial_goal.strip():
            st["answers"]["goal"] = initial_goal.strip()
        self._save(st)
        nxt = self.next_question()
        return {
            "status": st["status"],
            "answered": sorted(st["answers"].keys()),
            "next_question": nxt,
        }

    def answer(self, key: str, value: str) -> dict[str, Any]:
        valid_keys = {q["key"] for q in QUESTIONS}
        if key not in valid_keys:
            raise ValueError(f"unknown scoping key {key!r}; expected one of {sorted(valid_keys)}")
        st = self._load()
        st["status"] = "interviewing"
        st["answers"][key] = value.strip()
        self._save(st)
        nxt = self.next_question()
        if nxt is None:
            st["status"] = "ready_to_lock"
            self._save(st)
        return {
            "status": st["status"],
            "recorded": key,
            "next_question": nxt,
        }

    def compile_contract(self) -> dict[str, Any]:
        """Validate answers and build the spec.md, integrity.json, and milestones payload."""
        st = self._load()
        ans = st.get("answers") or {}
        missing = [q["key"] for q in QUESTIONS if q["required"] and not ans.get(q["key"], "").strip()]
        if missing:
            raise ValueError(f"cannot compile contract; missing required answers: {missing}")

        goal = ans["goal"].strip()
        constraints = ans.get("constraints", "").strip() or "None specified."
        req_cmds = [c.strip() for c in ans["required_commands"].split(",") if c.strip()]
        if not req_cmds:
            raise ValueError("at least one required verification command is needed")

        extra_forbidden = [
            s.strip() for s in ans.get("forbidden_shortcuts", "").split(",") if s.strip()
        ]
        forbidden = [
            "mocked_test_pass",
            "skipped_required_checks",
            "uncommitted_changes",
            *extra_forbidden,
        ]
        # Deduplicate while preserving order
        seen: set[str] = set()
        forbidden_dedup = [x for x in forbidden if not (x in seen or seen.add(x))]

        milestones = parse_milestones_text(ans["milestones"])
        if not milestones:
            raise ValueError("could not parse any milestones from answer")

        spec_lines = [
            f"# Teamwork Specification: {goal}",
            "",
            "## Goal",
            goal,
            "",
            "## Constraints & Non-Goals",
            constraints,
            "",
            "## Required Verification Commands",
            *[f"- `{c}`" for c in req_cmds],
            "",
            "## Milestones",
            *[
                f"- **{m['id']} — {m['title']}**: {m['acceptance'] or 'Meets spec & all gates pass'}"
                for m in milestones
            ],
            "",
        ]
        integrity = {
            "forbidden_shortcuts": forbidden_dedup,
            "required_commands": req_cmds,
            "require_sha_match": True,
            "require_auditor_log_check": True,
        }
        return {
            "goal": goal,
            "spec": "\n".join(spec_lines),
            "integrity": integrity,
            "milestones": milestones,
        }

    def lock_into_teamwork(
        self,
        tw_board: Any,
        *,
        repo: str = "",
        sentinel_model: str = "",
    ) -> dict[str, Any]:
        """Compile the scoping interview and lock it directly into TeamworkBoard."""
        contract = self.compile_contract()
        res = tw_board.init_teamwork(
            goal=contract["goal"],
            spec=contract["spec"],
            milestones=contract["milestones"],
            integrity=contract["integrity"],
            repo=repo,
            sentinel_model=sentinel_model,
        )
        st = self._load()
        st["status"] = "locked"
        st["locked_at"] = _utc_now()
        self._save(st)
        return {"locked": True, **res}
