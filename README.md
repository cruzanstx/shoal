# hermes-swarm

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
hermes swarm add  --name api --brief "own services/api, then @coordinator [done]"
hermes swarm add  --name qa  --brief "verify services/api, then @coordinator [done]"
hermes swarm status
hermes swarm tick --backend tmux --max 3 --cmd "hermes --profile agy-swarm-re chat -Q --query-file {prompt}"
hermes swarm watch                 # or open the board pane via the swarm_board_pane tool
```

Or in a chat: `/swarm status`, `/swarm boards`, `/swarm post --text "@api take ticket 4"`,
`/swarm tick --max 2 --backend tmux --cmd "..."`.

## Tools

| tool | what it does |
|---|---|
| `swarm_status` | every member: state, cursor, pending count, channels, tmux session, and which board |
| `swarm_read` | posts as a member sees them (its channels at each post's seq) |
| `swarm_post` | the only way to give a worker more work |
| `swarm_tick` | one bounded tick, `backend=tmux\|process`, explicit `--max` |
| `swarm_capture` | tail of a member's last turn log |
| `swarm_board_pane` | open/reuse a live board pane, return the attach command |
| `swarm_boards` | list every board, mark the current one |
| `swarm_init` | create/confirm this conversation's board |
| `swarm_use` | bind this conversation to another board |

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

- **Per-member context continuity.** Every wake is cold — brief plus the posts
  that address the member. A worker does not accumulate understanding across its
  own turns.
- **Per-member model or runner, as a stored field.** `--cmd` is a template with
  `{name}` substituted before the command runs, so a `case {name}` dispatcher
  already routes per member — verified with one tick running a member on
  `claude-opus-5-5`/`claude-subscription-directsdk-experimental` and another on
  `syn:large:text`/`synthetic`. What is missing is *inspectable* routing:
  `swarm_add` takes no model or runner, `swarm_status` cannot show which one a
  member uses, and a parked member cannot be switched the way upstream's
  `swarm{action:"model"}` does.
- **Monitor stall detection.** `role: "monitor"` is accepted but only affects
  channel visibility. Instead, `plan_tick` classifies why a board is idle and
  `swarm stall --root R` exits non-zero for the two conditions that are certainly
  broken (`orphaned`, `dead_letter`) and zero otherwise — cheap enough for cron.
  A post-based monitor was rejected: its own post moves the board head, which
  wakes its addressees and re-arms the detector forever.
- **`read_board{status: true}`**, the per-member status query a scripted monitor
  would need.
- **`fork`** — starting a worker from another member's context.
- **Management as agent tools.** `kill`, `land`, `channel`, `title` and `join`
  exist on the CLI only, so a coordinator agent cannot manage the swarm it runs.
- **Group spawn** (`add` with `tasks`/`n`) and group kill by prefix.
- **`added_by` enforcement** — recorded, not enforced, so helper channel
  inheritance and kill scoping do not hold.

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

