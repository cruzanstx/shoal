#!/usr/bin/env python3
"""tmux worker backend for hermes-swarm.

The protocol's guarantees rest on a worker being a process that *exits*: the
runner reads its return code, and only ``rc == 0`` advances the cursor. A pane
that runs a TUI never exits, so the runner needs a real turn-end event.

Here the pane holds an ordinary shell in the member's directory, and each turn
is a generated ``turn.sh`` typed into it. ``turn.sh``:

  * takes the member flock itself (``flock -n``), so the lock outlives this
    process and a ticker crash cannot duplicate a turn;
  * runs the worker command with stdout+stderr teed to ``turn.log``;
  * writes ``turn.exit`` atomically with the worker's own return code.

The ticker polls for ``turn.exit`` instead of waiting on a child process. The
pane survives the turn, so a human can attach at any time and see the last
turn's output and a live shell.
"""
from __future__ import annotations

import hashlib
import os
import shlex
import subprocess
import tempfile
import time
import uuid

SESSION_PREFIX = "swarm"

# A provider-plugin retry storm appends thousands of lines in seconds. A worker
# poll that repeats one status line appends about one per second. Anything at or
# above this rate, with a flat distinct-line count, is a loop and not progress.
LOOP_MIN_LINES_PER_SEC = 5.0

# No legitimate worker turn emits this many lines per second. A retry storm whose
# every line differs (timestamp, attempt counter) defeats any diversity rule, so
# an extreme absolute rate is treated as a stall by itself.
LOOP_ABSURD_LINES_PER_SEC = 500.0

# ONE session per board, because a human wants one place to look:
#
#   window 0 "board"          -- watch pane (the board)
#   window 1 "coordinator"    -- one pane per coordinator
#   window 2 "worker"         -- one pane per worker (split)
#   window N "<role>"         -- one pane per member of that role
#
# Panes are addressed by their tmux PANE ID (``%12``), never by name. A window
# target like ``=sess:worker`` names the window's ACTIVE pane, so with several
# workers in one window every send-keys would land in whichever pane happened to
# be current -- the same class of bug as the old ``=swarm-x-w1`` prefix match that
# typed into another member's live turn. The id is recorded per member and reused.


def session_name(root: str, member: str | None = None) -> str:
    """The board's single tmux session name.

    `member` is accepted and ignored: the old scheme gave each member its own
    session, which meant N attaches and no single view. Kept in the signature so
    older callers keep working while they migrate to pane ids.

    The basename alone is not unique: `/a/boards/proj` and `/b/other/proj` are
    different boards and would share one session, one board window and one role
    lock, so each board's workers typed into the other's panes (Neon r5 #7). A
    short hash of the absolute path disambiguates while keeping the name readable.
    """
    absroot = os.path.abspath(root)
    board = os.path.basename(absroot) or "board"
    safe = "".join(c if (c.isalnum() or c in "-_") else "-" for c in board)
    tag = hashlib.sha1(absroot.encode()).hexdigest()[:6]
    return f"{SESSION_PREFIX}-{safe}-{tag}"


def window_name(role: str) -> str:
    """A tmux window name for a role: no '.', ':' or spaces."""
    safe = "".join(c if (c.isalnum() or c in "-_") else "-" for c in (role or "worker"))
    return safe.strip("-") or "worker"


def window_target(session: str, window: str) -> str:
    """Exact window target. ``exact()`` alone ends in ':' which means 'current'."""
    return f"={session}:{window_name(window)}"


def pane_file(member_dir: str) -> str:
    return os.path.join(member_dir, "pane")


def read_pane_id(member_dir: str) -> str:
    """The recorded tmux pane id for this member, or '' if none/unusable.

    Existence is NOT enough. tmux pane ids restart at `%0` when the server
    restarts, and `list-panes -a` covers every session on the socket, so a stale
    `pane` file can name a LIVE pane belonging to something else entirely -- a
    different member, or the user's own unrelated tmux work. Sending Ctrl-C there
    interrupts their turn. So every pane is tagged with the member it serves and
    the tag is verified on read.
    """
    try:
        with open(pane_file(member_dir)) as f:
            pid = f.read().strip()
    except OSError:
        return ""
    if not pid.startswith("%"):
        return ""
    want = os.path.basename(os.path.abspath(member_dir))
    # Scope to this board's own session. `list-panes -a` returns every pane on
    # the server, so a pane in a DIFFERENT swarm with the same member basename
    # (`w1` is a common name) matched the tag and this returned another board's
    # pane id -- keystrokes would then be typed into the wrong swarm.
    sess = board_session_name(os.path.dirname(os.path.dirname(os.path.abspath(member_dir))))
    args = ["tmux", "list-panes", "-a", "-F", "#{pane_id} #{@swarm_member} #{session_name}"]
    r = subprocess.run(args, capture_output=True, text=True)
    if r.returncode != 0:
        return ""
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        got_id, tag, got_sess = parts[0], parts[1], parts[2]
        if got_id == pid:
            # An untagged pane is not this member's: another process owns it.
            return pid if (tag == want and got_sess == sess) else ""
    return ""


def _write_pane_id(member_dir: str, pane_id: str) -> None:
    tmp = pane_file(member_dir) + ".tmp"
    with open(tmp, "w") as f:
        f.write(pane_id + "\n")
    os.replace(tmp, pane_file(member_dir))


def _new_pane_id(session: str, window: str) -> str:
    """Deprecated: split-window/new-window now report their pane id directly.

    Asking tmux for the window's active pane returns the WRONG pane after a split
    -- the active pane is not necessarily the one just created, so three workers
    in one window all recorded the same id and every keystroke landed in one pane.
    """
    r = subprocess.run(["tmux", "display-message", "-p", "-t",
                        window_target(session, window), "#{pane_id}"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"tmux display-message failed: {r.stderr.strip()}")
    return r.stdout.strip()


def exact(session: str) -> str:
    """tmux target that cannot prefix-match a sibling.

    ``tmux has-session -t swarm-x-w1`` returns success when only ``swarm-x-w10``
    exists, because tmux resolves an unmatched target by prefix. That made
    `session_exists` report a pane that is not there, `ensure_pane` skip creation,
    and `start_turn` send keystrokes into another member's live turn.

    The form is ``=<name>:`` -- the ``=`` forces an exact name match and the
    trailing ``:`` names the session's current window. ``=name`` alone works for
    ``has-session`` but not for window/pane verbs, which report
    "no such window: =name". Both halves verified against tmux 3.3a.
    """
    return f"={session}:"


def has_tmux() -> bool:
    return subprocess.run(["bash", "-lc", "command -v tmux"],
                          capture_output=True, text=True).returncode == 0


def session_exists(session: str) -> bool:
    return subprocess.run(["tmux", "has-session", "-t", exact(session)],
                          capture_output=True, text=True).returncode == 0


def write_turn_script(member_dir: str, argv: list[str], nonce: str = "") -> str:
    """Generate the one-turn script. The command is a literal argv join.

    Nothing in the worker command is shell-interpreted: ``shlex.join`` quotes
    every argument, so a prompt path or a brief containing ``$(...)`` cannot
    execute.
    """
    # Per-turn marker file. A shared ``turn.exit`` meant two overlapping turns
    # could delete or overwrite each other's marker inside wait_turn's poll
    # window, discarding the completion that matched and hanging until timeout.
    exit_marker = os.path.join(member_dir, f"turn.{nonce or 'x'}.exit")
    log_path = os.path.join(member_dir, "turn.log")
    lock_path = os.path.join(member_dir, "lock")
    # A per-turn filename: the previous turn's bash may still be reading its
    # script, and rewriting ``turn.sh`` in place under it is undefined.
    script = os.path.join(member_dir, f"turn.{nonce or 'x'}.sh")
    body = f"""#!/bin/bash
# generated by hermes-swarm -- one worker turn
set -uo pipefail
EXIT={shlex.quote(exit_marker)}
LOG={shlex.quote(log_path)}
LOCK={shlex.quote(lock_path)}
# The marker carries this turn's nonce. A late finisher from an EARLIER turn
# writes its own nonce, which wait_turn rejects -- otherwise a worker that
# outlived its timeout publishes a completion the next turn mistakes for its own.
NONCE={shlex.quote(nonce or "-")}
exec 9>"$LOCK"
if ! flock -n 9; then
  echo "swarm: member lock busy, nothing started" | tee -a "$LOG"
  printf '3 %s\\n' "$NONCE" > "$EXIT.tmp"; mv "$EXIT.tmp" "$EXIT"
  exit 3
fi
{{
  echo "=== turn $(date -u +%Y-%m-%dT%H:%M:%SZ) ==="
  {shlex.join(argv)}
}} 2>&1 | tee -a "$LOG"
rc=${{PIPESTATUS[0]}}
printf '%s %s\\n' "$rc" "$NONCE" > "$EXIT.tmp"
mv "$EXIT.tmp" "$EXIT"
echo "swarm: turn finished rc=$rc"
"""
    with open(script, "w") as f:
        f.write(body)
    os.chmod(script, 0o755)
    return script


def ensure_session(session: str, root: str) -> None:
    """Create the board's session if it is not there yet.

    Tolerates losing a race: with `--max 3`, three workers reach this at once and
    the losers used to fail the whole turn with "duplicate session". A session
    that exists afterwards is success, whichever call created it.
    """
    if session_exists(session):
        return
    r = subprocess.run(["tmux", "new-session", "-d", "-s", session, "-c", root,
                        "-n", "board"],
                       capture_output=True, text=True)
    if r.returncode != 0 and not session_exists(session):
        raise RuntimeError(f"tmux new-session failed: {r.stderr.strip()}")


def _window_exists(session: str, window: str) -> bool:
    """True when a window of this name already exists in the session."""
    return _first_window_id(session, window) is not None


def _first_window_id(session: str, window: str) -> str | None:
    """The @id of the first window with this name, or None.

    Role windows must be addressed by @id, not by name: name lookup resolves to
    one of possibly-several windows of that name, and two workers racing to create
    the role window both succeed and leave TWO windows called 'worker'.
    """
    r = subprocess.run(["tmux", "list-windows", "-t", exact(session),
                        "-F", "#{window_id} #{window_name}"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return None
    want = window_name(window)
    for line in r.stdout.splitlines():
        wid, _, name = line.partition(" ")
        if name == want:
            return wid
    return None


def _role_lock(session: str, window: str, root: str = ""):
    """Serialise window creation per (session, role).

    Check-then-create cannot be made safe by retrying: N workers that all find the
    window missing each create their own, and the result is N windows with the same
    name. A file lock around the create/join decision is the only way to get
    exactly one, because tmux gives no atomic 'create-or-join'.

    The lock lives in the BOARD ROOT, not the temp dir: two processes with
    different `TMPDIR` values would take two different locks and get no mutual
    exclusion at all (Fable r5 #7, P5).
    """
    import fcntl
    key = "".join(c if c.isalnum() or c in "-_" else "-"
                  for c in f"{session}-{window_name(window)}")
    base = root if (root and os.path.isdir(root)) else tempfile.gettempdir()
    path = os.path.join(base, f".swarm-win-{key}.lock")
    f = open(path, "a")
    fcntl.flock(f.fileno(), fcntl.LOCK_EX)
    return f


def _release(lock) -> None:
    import fcntl
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    finally:
        lock.close()


def ensure_pane(member_dir: str, session: str, role: str = "worker") -> str:
    """Ensure this member's pane exists and return its tmux PANE ID.

    One window per role, one pane per member of that role. The pane id is the
    only safe way to address a member once a window holds several: a window
    target resolves to whichever pane is currently active.
    """
    have = read_pane_id(member_dir)
    if have:
        return have
    os.makedirs(member_dir, exist_ok=True)
    ensure_session(session, os.path.dirname(os.path.dirname(member_dir)))
    win = window_name(role)
    lock = _role_lock(session, win, os.path.dirname(os.path.dirname(member_dir)))
    try:
        return _ensure_pane_locked(member_dir, session, win)
    finally:
        _release(lock)


def _ensure_pane_locked(member_dir: str, session: str, win: str) -> str:
    """Create or join the role window. Caller holds the role lock."""
    # Re-check INSIDE the lock. Two ticks can both find no pane id before either
    # takes the lock; without this the second created a duplicate pane for the
    # same member and overwrote the recorded id, orphaning the first (Astra r5 #7).
    have = read_pane_id(member_dir)
    if have:
        return have
    wid = _first_window_id(session, win)
    if wid is not None:
        # Join the role window. -P -F prints the NEW pane's id; asking for the
        # window's active pane afterwards returns a different pane once several
        # exist, which recorded the same id for every member.
        r = subprocess.run(["tmux", "split-window", "-d", "-t", wid, "-c", member_dir,
                            "-P", "-F", "#{pane_id}"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"tmux split-window failed: {r.stderr.strip()}")
    else:
        r = subprocess.run(["tmux", "new-window", "-d", "-t", exact(session),
                            "-n", win, "-c", member_dir, "-P", "-F", "#{pane_id}"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"tmux new-window failed: {r.stderr.strip()}")
    pane_id = r.stdout.strip()
    if not pane_id.startswith("%"):
        raise RuntimeError(f"tmux did not report a pane id: {pane_id!r}")
    wid = _first_window_id(session, win)
    if wid:
        subprocess.run(["tmux", "select-layout", "-t", wid, "tiled"],
                       capture_output=True, text=True)
    # Keep the pane after the shell exits so a human still sees the output.
    subprocess.run(["tmux", "set-option", "-p", "-t", pane_id,
                    "remain-on-exit", "on"], capture_output=True, text=True)
    # Ownership tag: pane ids are reused across tmux server restarts, so the id
    # alone cannot prove this pane still belongs to this member. read_pane_id
    # verifies the tag before any keystroke is sent.
    subprocess.run(["tmux", "set-option", "-p", "-t", pane_id, "@swarm_member",
                    os.path.basename(os.path.abspath(member_dir))],
                   capture_output=True, text=True)
    subprocess.run(["tmux", "set-option", "-w", "-t", wid or exact(session),
                    "history-limit", "20000"], capture_output=True, text=True)
    _write_pane_id(member_dir, pane_id)
    return pane_id


def member_busy(member_dir: str) -> bool:
    """True while a turn holds the member lock.

    Probed BEFORE any send-keys: the turn script owns that lock for the whole
    turn, so a held lock means a worker is running. Typing into its pane would
    interrupt it with C-c and hand it `bash turn.N.sh` as stdin.
    """
    import fcntl
    lock_path = os.path.join(member_dir, "lock")
    try:
        with open(lock_path, "a") as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            return False
    except FileNotFoundError:
        return False


def start_turn(member_dir: str, session: str, argv: list[str],
               role: str = "worker", on_nonce=None) -> str:
    """Type one turn into the member's pane. Returns this turn's nonce.

    `on_nonce` is called with the nonce BEFORE any keystroke is sent. The caller
    persists `working` + nonce through it, so a crash mid-turn can never leave a
    member marked `working` with no nonce to harvest.

    The stale marker is removed HERE, before send-keys, not inside the script:
    the script runs asynchronously after the keystrokes land, so a previous
    turn's `turn.exit` could otherwise be read as this turn's completion.
    """
    if member_busy(member_dir):
        raise RuntimeError("previous turn still running (member lock held)")
    # The pane id, not the session: with several members sharing a role window a
    # session/window target resolves to the ACTIVE pane, so keystrokes would land
    # in whichever member the cursor happened to be on.
    pane_id = ensure_pane(member_dir, session, role)
    nonce = uuid.uuid4().hex[:12]
    # Sweep old markers (shared-path legacy + any finished turn of this member).
    # A marker is only ever read by the wait for its OWN nonce, so clearing the
    # rest cannot lose a completion this turn is waiting for.
    try:
        for name in os.listdir(member_dir):
            if name.endswith(".exit") or name.endswith(".exit.tmp"):
                os.unlink(os.path.join(member_dir, name))
    except FileNotFoundError:
        pass
    script = write_turn_script(member_dir, argv, nonce)
    if on_nonce is not None:
        on_nonce(nonce)
    # A stray keystroke from a previous attach leaves a partial line; clear it.
    subprocess.run(["tmux", "send-keys", "-t", pane_id, "C-c"], capture_output=True, text=True)
    subprocess.run(["tmux", "send-keys", "-t", pane_id, "C-u"], capture_output=True, text=True)
    r = subprocess.run(["tmux", "send-keys", "-t", pane_id, shlex.join(["bash", script]), "Enter"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"tmux send-keys failed: {r.stderr.strip()}")
    return nonce


def _log_signature(log_path: str, start: int = 0) -> tuple | None:
    """A cheap fingerprint of what the worker has actually SAID.

    Size alone cannot detect a retry loop: the loop keeps appending. Hashing the
    distinct lines means 500 repeats of one warning look identical to 1, which is
    exactly the signal that distinguishes "spinning" from "working".
    """
    try:
        with open(log_path, "rb") as f:
            if start:
                f.seek(start)
            data = f.read()
    except OSError:
        return None
    lines = data.splitlines()
    return (len(lines), len(set(lines)), hash(frozenset(lines)))


def _looks_like_loop(sig: tuple | None, elapsed: float = 0.0,
                     lines_at_last_change: int = 0) -> bool:
    """True when the log shows a RAPID retry storm, not merely repetition.

    `hermes chat -Q` writes nothing to turn.log for minutes while it works, so
    "no new lines" alone marks a healthy worker as stalled.

    Repetition alone is not enough either: a worker that polls a peer and prints
    one status line per second for two minutes has 120 lines and ONE distinct
    line, which is indistinguishable from a storm by counts alone -- and killing
    it loses real work. What separates the two is RATE. A provider-plugin retry
    loop appends thousands of lines in seconds; a progress poll appends about one
    per second. Require a fast append rate as well as a flat distinct count.
    """
    if not sig:
        return False
    total, distinct = sig[0], sig[1]
    # A storm whose every line differs (a timestamp or attempt counter on each)
    # has distinct == total, so the distinct-line rule below cannot see it at all.
    # No legitimate turn emits thousands of lines per second, so an extreme
    # append RATE is a stall on its own, whatever the diversity (Neon r5 #8).
    if elapsed > 0:
        added = max(0, total - lines_at_last_change)
        rate = added / elapsed
        if rate >= LOOP_ABSURD_LINES_PER_SEC:
            return True
        if total < 40 or distinct > max(8, total // 10):
            return False
        if rate < LOOP_MIN_LINES_PER_SEC:
            return False
        return True
    if total < 40 or distinct > max(8, total // 10):
        return False
    return True


def wait_turn(member_dir: str, timeout: float = 900.0, poll: float = 0.5,
              nonce: str = "", stall_floor: float = 120.0) -> dict:
    """Wait for THIS turn's exit marker. Never blocks on a process handle.

    The marker path is keyed by nonce (``turn.<nonce>.exit``), so a previous
    turn's late finisher is invisible rather than misinterpreted. The nonce is
    ALSO checked inside the file: if the two ever disagree the marker is
    corrupt and is discarded instead of being trusted.
    """
    if not nonce:
        # An empty nonce would silently turn this check off and re-open the
        # stale-marker race. Refuse rather than default to "accept anything".
        raise ValueError("wait_turn requires a turn nonce")
    marker = os.path.join(member_dir, f"turn.{nonce}.exit")
    log_path = os.path.join(member_dir, "turn.log")
    deadline = time.time() + timeout
    ignored = 0
    first = True
    # Stall detection: a bundled provider plugin can fail to load and be retried
    # in a tight loop, so the turn log GROWS while the worker does no work. A
    # watchdog keyed on log SIZE never fires for that, so also watch UNIQUE
    # content: if the log's distinct lines stop changing for `stall_after`
    # seconds, the turn is spinning and is reported as stalled instead of
    # burning the whole wait window.
    # turn.log is APPEND-ONLY across turns, so a previous turn's retry spam is
    # still sitting in the file and looks exactly like a live loop. Only bytes
    # written after this turn started may count as evidence.
    try:
        turn_start = os.path.getsize(log_path)
    except OSError:
        turn_start = 0
    last_sig = None
    last_change = time.time()
    # When this turn's log window began. The absolute-rate rule measures against
    # this rather than against the last content change, so a storm that keeps
    # changing content is still measured.
    turn_began_ts = last_change
    # Line count at the last content change; the first poll assigns it.
    lines_at_change = 0
    # `stall_floor` is a parameter only so tests can exercise the detector
    # without waiting two minutes; production callers use the default.
    stall_after = (max(stall_floor, min(stall_floor * 2.5, timeout / 4))
                   if timeout > 0 else 0.0)
    # timeout=0 is a single non-blocking peek, so the loop must run once even
    # though the deadline has already passed.
    while first or time.time() < deadline:
        first = False
        try:
            with open(marker) as f:
                raw = f.read().strip()
            os.unlink(marker)
        except FileNotFoundError:
            if timeout <= 0:
                return {"ok": False, "returncode": None, "reason": "turn not finished",
                        "stale_ignored": ignored}
            if stall_after:
                sig = _log_signature(log_path, turn_start)
                # Change detection keys on DISTINCT content only. Including the
                # raw line count would make every append look like progress --
                # which is exactly what a retry loop does, so the loop would
                # reset the timer forever and never be caught.
                progress = sig[1:] if sig else None
                # Check the ABSOLUTE rate BEFORE the change branch. A storm whose
                # every line carries a timestamp or attempt counter has
                # distinct == total, so `progress` differs on every poll, the
                # `elif` below never runs, and the rate rule was unreachable --
                # the round-5 fix for exactly this case was dead code (Neon r7
                # #11). Measure the rate independently of diversity.
                if sig and (time.time() - turn_began_ts) >= stall_after and \
                        _looks_like_loop(sig, time.time() - turn_began_ts, 0):
                    return {"ok": False, "returncode": None, "reason": "turn stalled",
                            "stalled_for": round(time.time() - turn_began_ts, 1),
                            "stale_ignored": ignored}
                if progress != last_sig:
                    last_sig = progress
                    # Remember the line count at the moment content last changed:
                    # the stall verdict needs the APPEND RATE since then, not the
                    # total, to tell a storm from a repeated progress line.
                    lines_at_change = sig[0] if sig else 0
                    last_change = time.time()
                elif (time.time() - last_change > stall_after
                      and _looks_like_loop(sig, time.time() - last_change,
                                           lines_at_change)):
                    return {"ok": False, "returncode": None, "reason": "turn stalled",
                            "stalled_for": round(time.time() - last_change, 1),
                            "stale_ignored": ignored}
            time.sleep(poll)
            continue
        parts = raw.split()
        rc_text = parts[0] if parts else ""
        got = parts[1] if len(parts) > 1 else "-"
        if got != nonce:
            # Corruption check only: the path is keyed by nonce and only this
            # turn's script writes it, so a mismatch means the file is damaged.
            ignored += 1
            continue
        try:
            return {"ok": True, "returncode": int(rc_text), "stale_ignored": ignored}
        except ValueError:
            ignored += 1
    return {"ok": False, "returncode": None, "reason": "turn timeout",
            "stale_ignored": ignored}


def stop_turn(member_dir: str, session: str, settle: float = 1.5) -> dict:
    """Interrupt a turn that will never finish, then confirm the lock is free.

    A stalled worker keeps the member lock for as long as it spins, so parking the
    member without killing it leaves the roster claiming `working` forever while
    nothing runs. Send Ctrl-C, then wait for the lock to release rather than
    assuming it did.
    """
    sent = False
    # Target ONLY the member's own pane id. The previous fallback to
    # `exact(session)` was a live cross-member bug: that target is the session's
    # ACTIVE pane, so a member whose pane file was missing would Ctrl-C whatever
    # the human was looking at -- possibly another member's live turn. Refusing to
    # interrupt is correct when the target is unknown; the lock probe below still
    # reports whether the turn released.
    target = read_pane_id(member_dir)
    if not target:
        return {"interrupted": False, "released": not member_busy(member_dir),
                "reason": "no recorded pane id; not guessing a target"}
    try:
        subprocess.run(["tmux", "send-keys", "-t", target, "C-c"],
                       capture_output=True, timeout=10)
        sent = True
    except (OSError, subprocess.SubprocessError):
        pass
    deadline = time.time() + settle
    while time.time() < deadline:
        if not member_busy(member_dir):
            return {"interrupted": sent, "released": True}
        time.sleep(0.1)
    return {"interrupted": sent, "released": not member_busy(member_dir)}


def capture(member_dir: str, lines: int = 80) -> str:
    """Last N lines of the pane's scrollback, for a human or a tool result."""
    log = os.path.join(member_dir, "turn.log")
    try:
        with open(log) as f:
            return "".join(f.readlines()[-lines:])
    except FileNotFoundError:
        return ""


def attach_command(session: str, readonly: bool = True) -> str:
    """A command a human can paste into THEIR shell.

    Exact target, because `-t swarm-x-w1` attaches to `w10` when that is the only
    live one, and without -r the human then types into another member's turn.
    Single-quoted, because a bare leading `=word` is filename expansion in zsh:
    `zsh:1: swarm-x-w1: not found` (verified).
    """
    # Single-quote UNCONDITIONALLY: shlex.quote leaves `=name:` bare because it
    # contains no shell-special characters, but a leading `=` is filename
    # expansion in zsh (`zsh:1: name: not found`), so the paste has to be quoted
    # whether or not shlex thinks it needs to be.
    return f"tmux attach -t '{exact(session)}'" + (" -r" if readonly else "")


def board_session_name(root: str) -> str:
    """The board and its members share ONE session (see session_name)."""
    return session_name(root)


def ensure_board_pane(root: str, engine_py: str, python: str = "python3") -> str:
    """Window 0 of the board's session: `swarm.py watch --root R`.

    Returns the session name. The watch pane is window 0 so attaching shows the
    board first; members live in their own role windows beside it. Creating this
    first means 'board' is always window 0 rather than 'whatever started first'.

    The board window is TAGGED when watch is actually running. `ensure_session`
    creates a window named `board` as a bare shell, so a plain "does the window
    exist" check returned early and left the human looking at a prompt with no
    board in it -- which is what a demo showed and I first misread as "watch was
    never called" (Fable r5 #7).
    """
    session = board_session_name(root)
    watch = [python, engine_py, "watch", "--root", root, "--interval", "3"]
    if session_exists(session):
        wid = _first_window_id(session, "board")
        if wid is not None:
            r = subprocess.run(["tmux", "list-panes", "-t", wid, "-F", "#{@swarm_board}"],
                               capture_output=True, text=True)
            if "1" in r.stdout.split():
                return session
            # The window exists but watch was never started: restart the pane
            # rather than leaving a bare shell where the board should be.
            subprocess.run(["tmux", "respawn-pane", "-k", "-t", f"{wid}.0",
                            "-c", root] + watch, capture_output=True, text=True)
        else:
            subprocess.run(["tmux", "new-window", "-d", "-t", exact(session), "-n", "board",
                            "-c", root] + watch, capture_output=True, text=True)
        _tag_board(session)
        return session
    r = subprocess.run(["tmux", "new-session", "-d", "-s", session, "-c", root,
                        "-n", "board"] + watch,
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"tmux new-session failed: {r.stderr.strip()}")
    _tag_board(session)
    return session


def _tag_board(session: str) -> None:
    """Mark the board window's pane as the live watch pane."""
    wid = _first_window_id(session, "board")
    if wid is None:
        return
    subprocess.run(["tmux", "set-option", "-p", "-t", f"{wid}.0", "@swarm_board", "1"],
                   capture_output=True, text=True)
    subprocess.run(["tmux", "set-option", "-p", "-t", f"{wid}.0", "remain-on-exit", "on"],
                   capture_output=True, text=True)
