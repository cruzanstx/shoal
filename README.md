<p align="center">
  <img src="assets/shoal-banner.png" alt="Shoal — Multi-Agent Swarm Board for Hermes" width="100%" />
</p>

# Shoal (`hermes-swarm`)

The Antigravity `/swarm` coordination protocol, as a Hermes plugin.

Protocol reverse-engineered from the Antigravity CLI (`agy`) `native_swarm`
package — the `/swarm` feature in Gemini Antigravity. This is an independent
reimplementation for Hermes: no Google code, no decompiled source, only observed
behaviour and strings from a stripped 265 MB ELF. Not affiliated with or endorsed
by Google.

Three ideas:

- **A worker is not a process you supervise; it is an agent you wake.** Workers
  park by exiting. A post that names one (`@w1`) starts it. Nothing else does.
- **A human must be able to look.** Each member can have a persistent tmux pane
  (visible, attachable, read-only by default), and the board itself has one pane
  that renders every member's cursor and pending work.
- **One board per conversation.** A Discord thread, a CLI session and a cron job
  are different conversations; they do not share a board, so several swarms can
  run at once.

## Architecture

<p align="center">
  <img src="assets/shoal-architecture.png" alt="Shoal Architecture Overview" width="100%" />
</p>

```mermaid
flowchart LR
    C["Coordinator (Discord / CLI)"] -->|"swarm_init / swarm_add / swarm_post"| B["Append-Only Board (board.jsonl + cursors)"]
    B -->|"@mention wake doorbell"| T["swarm_tick (bounded max)"]
    T -->|"workspace: share (git worktree)"| W["Workers (tmux / process, opt-in --resume)"]
    T -->|"readonly: true (Landlock RO)"| R["Reviewers & Auditors (kernel read-only)"]
    W -->|"post [done] + commit SHA"| B
    R -->|"post verdict + turn.log evidence"| B
    W -->|"swarm_land"| M["Target Repo (main)"]
    B -->|"SSE /api/events (token + CSRF guarded)"| D["Live Visualizer Dashboard (dashboard.py)"]
```

## Install

```bash
hermes plugins enable hermes-swarm      # already installed in this profile
```

## Which board am I on?

Every board lives under `~/.hermes/swarm/boards/<key>`. The key is derived from
the conversation itself: `discord-thread-<id>`, `discord-chat-<id>`,
`local-session-<id>`. Resolution order, most specific first:

1. an explicit `root` argument (`/swarm status /path`, `--root`)
2. a board this conversation bound with `/swarm use KEY` (sticky; survives `/new`)
3. `$HERMES_SWARM_ROOT` — one board for the whole profile
4. the conversation's own board (auto-created on the first post)
5. `~/.hermes/swarm/board` — headless callers with no session

```bash
hermes swarm boards        # every board, newest first, * marks this one
hermes swarm init          # create this conversation's board (idempotent)
hermes swarm use KEY       # bind this conversation to another board
```

A board derived from the session is created automatically; an explicit path or a
sticky binding that does not exist is an error, never a new empty board.

## Use

```bash
hermes swarm init --title "release 4"
hermes swarm title --title "release 4 (rc1)"
hermes swarm add  --name api --brief "own services/api, then @coordinator [done]" --resume
hermes swarm add  --name qa  --brief "verify services/api, then @coordinator [done]" --fork api
hermes swarm join --name qa  --channel api --create --topic "API changes"
hermes swarm status
hermes swarm read --status
hermes swarm tick --backend tmux --max 3 --cmd "hermes --profile agy-swarm-re chat -Q --query-file {prompt}"
hermes swarm watch                 # or open the board pane via the swarm_board_pane tool
```

Or in a chat: `/swarm status`, `/swarm boards`, `/swarm title --title "release 4"`,
`/swarm add --name api --brief "..." --resume`, `/swarm join --name qa --channel api --create`,
`/swarm read --status`, `/swarm post --text "@api take ticket 4"`,
`/swarm reconcile api --reset-session`, `/swarm tick --max 2 --backend tmux --cmd "..."`.

Pass `--resume` on `swarm add` (or `swarm_add{resume: true}`) to opt a worker into warm-session continuity across turns (capturing `session_id:` and resuming via `--resume <session_id>`); `/teamwork` remains cold-wake by default. Pass `--reset-session` on `swarm reconcile` (or `swarm_reconcile{reset_session: true}`) to clear a worker's persisted `last_session_id` so its next turn starts cold.

## Teamwork, `/boost`, and `/grill-me`

- **`/teamwork`** (`hermes teamwork <status|init|start|gate|complete|scope|run>`): milestone-gated orchestration built on the swarm board. Locks `spec.md` and `integrity.json`, spawns `@sentinel` plus a fresh read-only orchestrator (`@orch-mN`) per milestone, group-spawns milestone workers and adversarial reviewers (`critic`, `challenger`, `auditor`, `success-auditor`) with Landlock read-only enforcement on reviewer roles, and enforces SHA-locked gate verdicts before milestone completion.
- **`/grill-me` scoping** (`scope_interview` / `/teamwork scope <start|answer|compile|lock>`): Phase 1 structured scoping interview that collects constraints, required checks, forbidden shortcuts, and milestones, then compiles and locks them directly into a Teamwork board.
- **`/boost`** (`boost_run` / `/boost <start|submit|break|status|run>`): iterative DeepCoder → Breaker solver loop with SHA-bound attempt/break verdicts and bounded rounds.

```mermaid
flowchart LR
    S["/boost start (problem + test_cmd)"] --> DC["DeepCoder (isolated share worktree)"]
    DC -->|"submit git SHA"| BR["Breaker (Landlock RO adversarial probe)"]
    BR -->|"verdict: pass (exact SHA)"| RL["ready_to_land"]
    BR -->|"verdict: break + report"| CHK{"round < max_rounds?"}
    CHK -->|"yes (seed next round with report)"| DC
    CHK -->|"no"| EX["exhausted"]
```

### Bounded Autonomous Loop Driver

Hermes v0.21.6 does not expose `ctx.register_idle_task` on `PluginContext`, so unattended execution is driven explicitly via bounded `run` loops (or cron):

```bash
hermes teamwork run --cmd "hermes chat -Q --query-file {prompt}" \
  --max-iterations 20 --max 3 --poll-interval 2 --timeout 600 --backend process

hermes boost run --run-id race1 --cmd "hermes chat -Q --query-file {prompt}" \
  --max-iterations 20 --max 1 --poll-interval 2 --timeout 600 --backend process
```

Both stop automatically on terminal state (`completed`/`failed`/`aborted` for Teamwork; `ready_to_land`/`landed`/`exhausted`/`failed` for Boost), `max-iterations`, `timeout`, or idle (disable idle stop with `--no-stop-on-idle`). The same `run` subcommand is available in chat via `/teamwork run ...` and `/boost run ...`.

## Live Visualizer / Dashboard

Shoal includes a zero-dependency local HTTP + Server-Sent Events (SSE) dashboard (`http://127.0.0.1:8765` by default) to watch all `/swarm`, `/teamwork`, `/boost`, and `/grill-me` boards live in a browser. It surfaces board switching, member status/cursors/turn logs/briefs/fork context, Teamwork milestones & SHA-locked gate verdicts, `/boost` round timelines, and an inline board feed with quick actions (`post`, `reconcile`, `model`).

```bash
hermes swarm ui                             # start detached at http://127.0.0.1:8765
hermes swarm ui --port 9000 --host 127.0.0.1
hermes swarm ui --status                    # check running PID & URL
hermes swarm ui --stop                      # stop background dashboard
hermes swarm ui --foreground                # run attached in the current terminal
```

In chat or from an agent:

- Slash command: `/swarm ui [start|stop|status] [--port N] [--host H] [--root R] [--profile P] [--readonly] [--auth-token T]`
- Tool: `swarm_ui` (`action`: `start|stop|status`, optional `port`, `host`, `root`, `profile`, `readonly`, `auth_token`)

Security & SSE limits:

- Any non-loopback `--host` bind requires `--auth-token` (or `SHOAL_DASHBOARD_TOKEN`), even when `--readonly` is set (`--readonly` only disables `POST /api/*` mutations). On non-loopback servers, every `/api/*` route—including `/api/events` SSE—requires `Authorization: Bearer <token>` or `X-Shoal-Token: <token>`. Loopback binds keep local reads open and enforce loopback `Origin`/`Referer`/`Host` checks on mutations.
- `/api/events` caps concurrent SSE clients at 16 (`SSE_MAX_CLIENTS`, returning HTTP `503` JSON when full) and limits each SSE stream to 3600 seconds (`SSE_MAX_LIFETIME_SECONDS`), releasing its slot on disconnect or expiry.

## Tools

| tool | what it does |
|---|---|
| `swarm_status` | every member: state, cursor, pending count, channels, model/runner, readonly, `forked_from`, tmux session, and which board |
| `swarm_read` | posts as a member sees them (its channels at each post's seq); pass `status=true` for structured per-member status (`read_board{status: true}`) |
| `swarm_post` | the only way to give a worker more work |
| `swarm_tick` | one bounded tick, `backend=tmux\|process`, explicit `--max` |
| `swarm_capture` | tail of a member's last turn log |
| `swarm_review` | snapshot the plugin into a read-only-for-live review sandbox (`snapshot\|run\|diff\|lock`) |
| `swarm_board_pane` | open/reuse a live board pane, return the attach command |
| `swarm_reconcile` | release a member stuck in `working` or `paused`; pass `reset_session=true` to clear persisted `last_session_id` |
| `swarm_add` | add a worker (supports `role`, `workspace`, `model`, `runner`, `readonly`, `writable_roots`, `fork`, and opt-in `resume`) |
| `swarm_boards` | list every board, mark the current one |
| `swarm_init` | create/confirm this conversation's board |
| `swarm_use` | bind this conversation to another board |
| `swarm_kill` | kill a member or prefix group (enforces `added_by` scoping) |
| `swarm_land` | merge or cherry-pick a worker's isolated git workspace branch |
| `swarm_channel` | manage board channels (`create\|list\|archive\|subscribe\|unsubscribe`) |
| `swarm_model` | switch stored `model` and/or `runner` on a parked member |
| `swarm_title` | atomically set or update the board title |
| `swarm_join` | join an existing member to a channel (optionally creating it with a topic) |
| `swarm_ui` | `start`, `stop`, or check `status` of the live local HTTP + SSE dashboard |
| `teamwork_init` | initialize a Teamwork board with locked `spec.md`, `integrity.json`, milestones, and `@sentinel` |
| `teamwork_status` | show Teamwork milestones, active orchestrator, and adversarial gate verdicts |
| `teamwork_milestone` | `start` a milestone, group-`spawn` its workers + gates, or `complete` it after gates pass |
| `teamwork_gate` | `record` a SHA-locked adversarial gate verdict or `evaluate` milestone gates |
| `teamwork_run` | run a bounded autonomous Teamwork tick loop (`cmd`, `max_iterations`, `max_per_tick`, `timeout_seconds`, `backend`, `dry_run`) |
| `boost_run` | drive the `/boost` iterative DeepCoder → Breaker pipeline (`start\|submit\|break\|status\|run`) |
| `scope_interview` | run the Phase 1 `/grill-me` scoping interview (`start\|answer\|compile\|lock`) |

## The tmux backend

The protocol's guarantee is "the cursor advances only when the turn really
finished". A supervised child process gives that for free: `rc == 0`. A pane
never exits, so this backend generates `members/<name>/turn.sh`, which takes the
member lock itself (`flock -n`), runs the worker with output teed to
`turn.log`, and writes `turn.exit` with the worker's return code. The ticker
polls that marker, so the guarantee survives: a failed turn consumes nothing, a
busy lock starts nothing, and a ticker crash cannot duplicate a turn.

The command is passed as an argv, never through a shell: a brief containing
`$(...)` or backticks cannot execute.

## Recovering a crashed turn

If the ticker dies mid-turn the member stays `working` and further ticks refuse
to replay it (its outcome is unknown). After checking:

```bash
hermes swarm capture --name api          # what the last turn printed
hermes swarm reconcile --name api --advance   # release it; --advance also consumes up to head
hermes swarm reconcile --name api --reset-session  # clear persisted last_session_id so the next turn starts cold
```

## Tests

```bash
python3 tests/run_all.py     # all suites, zero inference
hermes plugins doctor . --ci
```

The suites isolate themselves: they set `HERMES_SWARM_HOME` to a scratch dir and
drop `HERMES_SESSION_*`, so running them from inside a Discord thread cannot
write test posts into that thread's real board.

## What this does not do

The board protocol is faithful; these upstream behaviours are not implemented.
They are listed because an omission that is not written down is indistinguishable
from a behaviour that works.

- **Per-member context continuity across turns (cold by default).** Every wake
  is cold by default — brief (plus any initial `fork` context snapshot) and the
  posts that address the member — and `/teamwork` roles remain cold-wake by
  default for clean milestone handoffs. Opt-in warm-session continuity is
  available per worker via `swarm add --resume` / `swarm_add{resume: true}` and
  can be cleared back to cold via `swarm reconcile --reset-session` /
  `swarm_reconcile{reset_session: true}`.
- **Monitor stall-post mode.** `role: "monitor"` is accepted (and
  `swarm_read{status: true}` provides the structured per-member status view),
  but a post-based monitor that posts stall alerts to the board is intentionally
  omitted: its own post moves the board head, which wakes its addressees and
  re-arms the detector forever. Instead, `plan_tick` classifies why a board is
  idle and `swarm stall --root R` exits non-zero for the two conditions that are
  certainly broken (`orphaned`, `dead_letter`) and zero otherwise — cheap enough
  for cron.

Deliberate differences, not gaps: a worker is a process per turn rather than a
conversation resumed in-process, and there is no Spanner remote board.

## Failure handling

A failed turn consumes nothing and is retried — but not immediately. A member
that fails records a streak, backs off (30 s doubling, capped at 15 min), and
sorts behind healthy members so a small `--max` cannot starve them. After three
consecutive failures it parks as `paused` and only a post newer than the one it
failed on revives it; `swarm_reconcile` clears it directly.

The failure kind is read from the turn's own output (`quota` vs `error`) because
`hermes chat -Q` exits 1 for every failure kind. That matches upstream, which
uses its quota regex only to label the failure — it has no member backoff at all.

## One planner, two entry points

`swarm_tick` (the tool) and `hermes swarm tick` (the CLI) both call
`engine.plan_tick` to decide who runs and `engine.run_batch` to run them. They
used to carry separate copies of those rules, and had already drifted: the tool
path had no narrator debounce, no narrator-last ordering, no all-wake breaker,
and ran members one at a time. A parity check now asserts both paths choose the
same batch for the same board.

A bad `--cmd` template is contained: a stray `{` reports
`bad --cmd template: '<key>'` on the affected members and the rest of the tick
still runs. It used to raise outside any handler and kill every member.

