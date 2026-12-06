# Shoal `/teamwork` Architecture Specification

## Overview

`/teamwork` layers long-horizon, milestone-gated multi-agent execution on top of `shoal`'s existing append-only board (`engine.py`), git workspaces, Landlock sandbox (`landlock_ro.py`), and per-role tmux panes (`tmuxrun.py`). Existing `/swarm` boards remain untouched.

## Milestone & Gate Pipeline

```mermaid
flowchart TD
    G["Phase 1: /grill-me scoping (scoping.json)"] --> L["Lock spec.md + integrity.json + milestones.json"]
    L --> SEN["@sentinel (Landlock RO on #teamwork)"]
    SEN -->|"cold-wake handoff (spec + prior summary.md)"| ORCH["@orch-mN (Landlock RO on #mN)"]
    ORCH --> W["Milestone Workers (share git worktrees)"]
    W -->|"land candidate SHA"| GATES["3x Parallel Landlock RO Gates"]
    GATES --> CR["@mN-critic (architecture & spec)"]
    GATES --> CH["@mN-challenger (edge cases & stress)"]
    GATES --> AU["@mN-auditor (turn.log vs integrity.json)"]
    CR --> EVAL{"All 3 pass on exact same SHA?"}
    CH --> EVAL
    AU --> EVAL
    EVAL -->|"no (route findings)"| W
    EVAL -->|"yes"| DONE["Write artifacts/mN/summary.md + kill_prefix mN-*"]
    DONE --> NEXT{"More milestones?"}
    NEXT -->|"yes"| ORCH
    NEXT -->|"no"| SA["@success-auditor (Landlock RO final sign-off)"]
```

## Design Principles

1. **Cold-wake fresh-context handoffs:** Each milestone spawns a new `@orch-m<N>` whose brief points only to `teamwork/spec.md`, `teamwork/integrity.json`, and prior `teamwork/artifacts/m<K>/summary.md` files—preventing context rot across long runs.
2. **Kernel-enforced read-only roles:** `sentinel`, `orchestrator`, `explorer`, `critic`, `challenger`, `auditor`, and `success-auditor` default to `readonly=True`, executed through `landlock_ro.py` so only their own member directory and `/tmp` are writable.
3. **Deterministic SHA-locked adversarial gates:** Milestone advancement is enforced in Python (`teamwork.py`), not by prompt convention. A milestone transitions to `passed` only when `@m<N>-critic`, `@m<N>-challenger`, and `@m<N>-auditor` all record `pass` verdicts for the exact same git SHA, and `@m<N>-auditor` cites worker `turn.log` evidence.
4. **Workspace isolation & clean teardown:** Workers run in `share` (git worktree) or `branch` (clone) workspaces. On milestone completion, `complete_milestone` retires all `m<N>-*` members and `@orch-m<N>` while keeping `@sentinel` alive.

## Disk Layout (Per Board)

```text
<board_root>/
├── board.jsonl
├── members.json
├── swarm.json
├── members/<name>/
│   ├── brief.md
│   ├── cursor
│   └── turn.log
└── teamwork/
    ├── spec.md              # Locked Phase 1 scoping spec
    ├── integrity.json       # Forbidden shortcuts & verification rules
    ├── milestones.json      # Ordered milestone + gate verdict state
    └── artifacts/
        └── m1/summary.md    # Distilled handoff artifact for @orch-m2
```

## Role Matrix

| Role | Sandbox | Workspace | Responsibility |
| :--- | :--- | :--- | :--- |
| `sentinel` | Landlock RO | `inherit` | Long-lived outer tracker on `#teamwork`; kicks off milestones and final audit |
| `orchestrator` | Landlock RO | `inherit` | Fresh per-milestone coordinator (`@orch-m<N>`) on `#m<N>`; retires after gate pass |
| `explorer` | Landlock RO | `inherit` | Read-only codebase tracing and dependency analysis |
| `worker` | Read-Write | `share` | Isolated git worktree implementation and real test execution |
| `critic` | Landlock RO | `inherit` | Architecture, interface, and spec-adherence review |
| `challenger` | Landlock RO | `inherit` | Adversarial edge-case and stress probing |
| `auditor` | Landlock RO | `inherit` | Inspects worker `turn.log` and exit codes against `integrity.json` |
| `success-auditor` | Landlock RO | `inherit` | One final end-to-end verification pass after all milestones pass |

## Phased Rollout

1. **Phase 1 (`engine.py` + `tools.py`):** Add `model`, `readonly`, `writable_roots` to `Board.add`, add `Board.kill_prefix`, wrap `readonly` turns in `landlock_ro.py`, and expose `swarm_kill`, `swarm_land`, and `swarm_channel` as agent tools.
2. **Phase 2 (`teamwork.py` + `tests/test_teamwork.py`):** Drop in the milestone state machine, SHA-locked gate evaluator, role presets, and zero-inference test suite.
3. **Phase 3 (`__init__.py` + `plugin.yaml`):** Register `teamwork_*` tools, `/teamwork` slash command, and `hermes teamwork` CLI command.
