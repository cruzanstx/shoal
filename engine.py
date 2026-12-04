#!/usr/bin/env python3
"""Hermes swarm — a clone of Antigravity `native_swarm`'s coordination protocol.

The protocol, not the process. Four pieces:

  1. board.jsonl     append-only log, one JSON post per line, monotonic `seq`
  2. members.json    roster: cursor per member, wake mode, killed flag
  3. park/wake       a member is a process that EXITS with a saved cursor.
                     A tick that finds a post mentioning it starts it again.
  4. mentions        `@name` / `@prefix` (for `name-N`) / `@all` / `@#channel`

Deliberately mirrors agy's semantics so behaviour transfers:
  - briefs are the whole context: a worker starts cold, its brief is its
    first message, and what it posts is the only state it leaves behind
  - a post is addressed by sequence number (`#4`), never paraphrased
  - `@name` is a doorbell that costs a turn, never a CC

Layout:
  <root>/board.jsonl
  <root>/members.json
  <root>/swarm.json
  <root>/members/<name>/brief.md      delivered on first wake
  <root>/members/<name>/cursor        last_read_seq
  <root>/members/<name>/lock          held while the worker runs

Usage:
  swarm.py init   --root R --title T
  swarm.py add    --root R --name N --brief "..." [--role worker|monitor|narrator]
  swarm.py kill   --root R --name N
  swarm.py post   --root R --as NAME --text "..."  [--channel C]
  swarm.py read   --root R [--as NAME] [--since N] [--limit N]
  swarm.py status --root R
  swarm.py pending --root R --name N          # what would wake N right now
  swarm.py tick   --root R --cmd "<template>" [--dry-run] [--max 1]
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor

try:                      # inside the plugin package
    from . import tmuxrun
except ImportError:       # run as a standalone script (proto/ layout)
    import tmuxrun

MAIN = "main"
# Consecutive unaddressed all-mode wakes before a member is demoted to
# mentions-only. See the circuit breaker in waking_messages.
ALL_WAKE_LIMIT = 6
# A tmux turn has no process handle to wait on, so the wait is a marker poll.
# Keep it under the process backend's 900 s so a wedged pane fails visibly.
TMUX_TURN_TIMEOUT = 900.0
PROCESS_TURN_TIMEOUT = 900.0
ALL = "*"
RESERVED = {"main", "all", "here"}
CHANNEL_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
COPY_SUFFIX_RE = re.compile(r"^(.+)-\d+$")

# \p{L} | \p{Nd} | _ | -  — same class as board/mentions.go and channels.mjs
def _is_name_rune(ch: str) -> bool:
    return ch.isalpha() or unicodedata.category(ch) == "Nd" or ch in "_-"


def _named_token(text: str, name: str) -> bool:
    """`@name` at a word start, followed by a non-name rune or end of text."""
    if not name:
        return False
    n = len(name)
    i = text.find("@" + name)
    while i >= 0:
        start = i + 1
        ok_before = i == 0 or not _is_name_rune(text[i - 1])
        end = start + n
        ok_after = end >= len(text) or not _is_name_rune(text[end])
        if ok_before and ok_after:
            return True
        i = text.find("@" + name, i + 1)
    return False


def named(text: str, name: str) -> bool:
    """Direct mention, or a copy prefix for `name-N` members."""
    t, n = (text or "").lower(), (name or "").lower()
    if _named_token(t, n):
        return True
    m = COPY_SUFFIX_RE.match(n)
    return bool(m) and _named_token(t, m.group(1))


def mentions(text: str, name: str) -> bool:
    return named(text, name) or named(text, "all")


def named_in(text: str, names) -> set[str]:
    """Which of `names` this post addresses directly (never `@all`)."""
    return {n for n in names if named(text, n)}


def channel_mentions(text: str) -> list[str]:
    """`@#name` addresses, lowercased, in order of first appearance."""
    t = (text or "").lower()
    out: list[str] = []
    i = t.find("@#")
    while i >= 0:
        ok_before = i == 0 or not _is_name_rune(t[i - 1])
        if ok_before:
            j = i + 2
            while j < len(t) and _is_name_rune(t[j]):
                j += 1
            ch = t[i + 2:j]
            if (ch == MAIN or (CHANNEL_RE.match(ch) and ch not in RESERVED)) and ch not in out:
                out.append(ch)
        i = t.find("@#", i + 2)
    return out


def addresses(text: str, name: str, channels: list[str] | None = None,
              archived: set[str] | None = None, channel: str = "") -> bool:
    """Would this post wake `name`?

    `@name` is a deliberate call on one member, so it crosses channels wherever
    it is written: naming a peer is never accidental.  `@all` is not that. It
    addresses whoever can READ the post, so it is scoped to the channel the post
    was made in (a post in main reaches everyone).  A broadcast that reached
    members outside the channel would hand them work they cannot even see.
    """
    if named(text, name):
        return True
    where = (channel or "").strip().lower() or MAIN
    # normal members only see main + their own channels, so @#other is not theirs
    seen = set(channels or [])
    if (where == MAIN or where in seen) and not (archived and where in archived):
        if named(text, "all"):
            return True
    for ch in channel_mentions(text):
        if archived and ch in archived:
            continue   # an archived channel calls nobody
        if ch == MAIN:
            continue   # @#main never reaches here: post() refuses it
        if channel_messages_are_visible(ch, channels) and ch in seen:
            return True
    return False


def channel_messages_are_visible(_ch: str, _channels: list[str] | None) -> bool:
    return True  # visibility is applied by the caller; here we only gate on membership


# --------------------------------------------------------------------------- io

class Board:
    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self.board = os.path.join(self.root, "board.jsonl")
        self.roster = os.path.join(self.root, "members.json")
        self.meta = os.path.join(self.root, "swarm.json")
        self.lock = os.path.join(self.root, ".board.lock")

    def init(self, title: str) -> None:
        os.makedirs(self.root, exist_ok=True)
        for p in (self.board,):
            if not os.path.exists(p):
                open(p, "a").close()
        if not os.path.exists(self.roster):
            self._write_json(self.roster, {"title": title, "members": {}})
        if not os.path.exists(self.meta):
            self._write_json(self.meta, {
                "version": 1, "backend": "file",
                "swarm_id": os.path.basename(self.root),
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            })

    def set_title(self, title: str) -> dict:
        """Atomically update the board title in members.json."""
        clean = (title or "").strip()
        if not clean:
            raise ValueError("title must not be empty")
        lock = self._locked()
        try:
            cur = self.load()
            cur["title"] = clean
            self._write_json(self.roster, cur)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()
        return {"title": clean, "root": self.root}

    @staticmethod
    def _write_json(path: str, obj) -> None:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(obj, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def _locked(self):
        f = open(self.lock, "a+")
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        return f

    # -- messages

    def records(self) -> list[dict]:
        if not os.path.exists(self.board):
            return []
        out = []
        with open(self.board) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out

    def messages(self) -> list[dict]:
        """User posts; control records remain in the sequenced board log."""
        return [r for r in self.records() if not r.get("control")]

    def head(self) -> int:
        records = self.records()
        return records[-1]["seq"] if records else 0

    def _append_locked(self, agent: str, *, text: str = "", control: dict | None = None,
                       channel: str = "", reply_to: str | None = None) -> dict:
        """Append one sequenced record while holding the board flock."""
        rec = {"seq": self.head() + 1, "agent": agent,
               "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())}
        if control is not None:
            rec["control"] = control
            rec["kind"] = "control"
        else:
            rec.update(text=text, kind="post",
                       request_id=reply_to or str(uuid.uuid4()))
            if channel and channel != MAIN:
                rec["channel"] = channel
        with open(self.board, "a") as f:
            f.write(json.dumps(rec) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return rec

    def post(self, agent: str, text: str, channel: str = "", reply_to: str | None = None) -> dict:
        # The narrator's output is its view file, never the board. Enforced here
        # as well as in its prompt because one narrator post is a self-sustaining
        # loop: it wakes the narrator itself and every all-mode worker.
        _roster = self.load()
        if (_roster["members"].get(agent) or {}).get("role") == "narrator":
            raise SystemExit(f"{agent!r} is the narrator and never posts to the board")
        # An archived channel is closed: upstream says "no more posts, history
        # stays readable". Checked inside the lock so an archive cannot race it.
        if MAIN in channel_mentions(text):
            raise SystemExit("@#main is not a channel call: everyone is already in #main. "
                             "Use @all to wake the whole swarm.")
        if not channel:
            # A worker posts into its own first channel unless told otherwise.
            # Relying on the prompt alone is not enough: a stale prompt, a helper
            # worker or a direct CLI call would all land in main and defeat the
            # whole point of channels.
            mine = (_roster["members"].get(agent) or {}).get("channels") or []
            if mine:
                channel = mine[0]
        lock = self._locked()
        try:
            if channel and channel != MAIN and (self.channels().get(channel) or {}).get("archived"):
                raise SystemExit(f"channel {channel!r} is archived; post to main instead")
            return self._append_locked(agent, text=text, channel=channel, reply_to=reply_to)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    # -- roster

    def load(self) -> dict:
        if not os.path.exists(self.roster):
            return {"title": "", "members": {}}
        with open(self.roster) as f:
            return json.load(f)

    def save(self, roster: dict) -> None:
        lock = self._locked()
        try:
            self._write_json(self.roster, roster)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    def patch_member_if_nonce(self, name: str, nonce: str, **fields) -> bool:
        """Settle a member only if it STILL owns `nonce`, atomically.

        Check-then-write is not enough: a reconciliation can release the turn and
        another tick can start a new one between the read and the write, and the
        settle would then park the NEW turn with the OLD turn's outcome and clear
        its nonce (Astra r4 #4). The compare and the update share one board lock.
        """
        lock = self._locked()
        try:
            cur = self.load()
            m = cur["members"].get(name)
            if m is None or (m.get("turn_nonce") or "") != nonce:
                return False
            m.update(fields)
            self._write_json(self.roster, cur)
            return True
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def settle_if_nonce(self, name: str, nonce: str, cursor: int, **fields) -> bool:
        """Settle AND advance the cursor together, only if `nonce` still owns it.

        The cursor lives in a separate file, so the guarded roster write alone is
        not enough: writing the cursor before the nonce check let a SUPERSEDED
        harvest advance it, and writing it after a failed guarded write would
        advance it while the roster still shows the old turn. Both happen under
        the same board lock, with the nonce checked first.
        """
        lock = self._locked()
        try:
            cur = self.load()
            m = cur["members"].get(name)
            if m is None or (m.get("turn_nonce") or "") != nonce:
                return False
            m.update(fields)
            self._write_json(self.roster, cur)
            self.set_cursor(name, cursor)
            return True
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    def patch_member_if_session_epoch(self, name: str, expected_epoch: int, **fields) -> bool:
        """Update a member only if its `session_epoch` still equals `expected_epoch`, atomically."""
        lock = self._locked()
        try:
            cur = self.load()
            m = cur["members"].get(name)
            if m is None or int(m.get("session_epoch") or 0) != int(expected_epoch):
                return False
            m.update(fields)
            self._write_json(self.roster, cur)
            return True
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    def patch_member(self, name: str, **fields) -> None:
        """Update one member under the board lock.

        `save(load())` is racy: two workers finishing at once each rewrite the
        whole roster from their own stale copy, so one's `state` flips back to
        `working` forever. Read-modify-write must happen inside the lock.
        """
        lock = self._locked()
        try:
            cur = self.load()
            m = cur["members"].get(name)
            if m is None:
                return
            m.update(fields)
            self._write_json(self.roster, cur)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    def member_dir(self, name: str) -> str:
        return os.path.join(self.root, "members", name)

    # -- channels (agy: create / list / subscribe / unsubscribe / archive)

    def channels(self) -> dict:
        return self.meta_obj().get("channels") or {}

    def meta_obj(self) -> dict:
        try:
            with open(self.meta) as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _patch_meta(self, **fields) -> dict:
        lock = self._locked()
        try:
            cur = self.meta_obj()
            cur.update(fields)
            self._write_json(self.meta, cur)
            return cur
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    def create_channel(self, channel: str, topic: str = "", created_by: str = "coordinator") -> dict:
        """Channels are declared before they are used: a post to an undeclared
        channel would be invisible to everyone, so creating one is explicit."""
        if not CHANNEL_RE.match(channel or ""):
            raise SystemExit(f"bad channel {channel!r}: lowercase, starts with a letter, "
                             f"letters/digits/- , max 24")
        if channel in RESERVED:
            raise SystemExit(f"{channel!r} is reserved")
        lock = self._locked()
        try:
            meta = self.meta_obj()
            chans = meta.setdefault("channels", {})
            if channel in chans:
                return {"channel": channel, "created": False, **chans[channel]}
            entry = {
                "topic": topic, "created_by": created_by,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "archived": False,
            }
            self._append_locked(created_by, control={"op": "create", "channel": channel,
                                                    "topic": topic})
            chans[channel] = entry
            self._write_json(self.meta, meta)
            return {"channel": channel, "created": True, **entry}
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    def archive_channel(self, channel: str) -> dict:
        lock = self._locked()
        try:
            meta = self.meta_obj()
            chans = meta.setdefault("channels", {})
            if channel not in chans:
                raise SystemExit(f"no channel {channel!r}")
            if not chans[channel].get("archived"):
                self._append_locked("coordinator", control={"op": "archive", "channel": channel})
                chans[channel]["archived"] = True
                self._write_json(self.meta, meta)
            return {"channel": channel, "archived": True}
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    def set_channels(self, name: str, channels: list[str], op: str = "subscribe") -> dict:
        """Subscribe/unsubscribe a member. A member sees main plus its own
        channels; @name always crosses channels, @#chan only within them."""
        if op not in ("subscribe", "unsubscribe"):
            raise SystemExit(f"invalid channel operation {op!r}")
        lock = self._locked()
        try:
            roster = self.load()
            m = roster["members"].get(name)
            if m is None:
                raise SystemExit(f"no member {name!r}")
            known = self.channels()
            prev = list(m.get("channels") or [])
            cur = prev.copy()
            for ch in channels:
                if ch not in known and op == "subscribe":
                    raise SystemExit(f"no channel {ch!r}: create it first")
                if known.get(ch, {}).get("archived") and op == "subscribe":
                    raise SystemExit(f"channel {ch!r} is archived")
                if op == "subscribe" and ch not in cur:
                    cur.append(ch)
                elif op == "unsubscribe" and ch in cur:
                    cur.remove(ch)
            if cur != prev:
                self._append_locked("coordinator", control={"op": op, "members": [name],
                                                             "prev": {name: prev},
                                                             "next": {name: cur}})
                m["channels"] = cur
                self._write_json(self.roster, roster)
            return {"name": name, "channels": cur, "op": op}
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()

    def join(self, name: str, channel: str, *, create: bool = False, topic: str = "") -> dict:
        """Join an existing member to a channel, optionally creating the channel first."""
        name = (name or "").strip()
        channel = (channel or "").strip()
        if not name or not channel:
            raise ValueError("name and channel are required")
        roster = self.load()
        if name not in roster["members"]:
            raise SystemExit(f"no member {name!r}")
        created = False
        if create and channel not in self.channels():
            c_res = self.create_channel(channel, topic=topic)
            created = bool(c_res.get("created"))
        s_res = self.set_channels(name, [channel], op="subscribe")
        return {
            "name": name,
            "channel": channel,
            "channels": s_res["channels"],
            "created": created,
        }

    # -- workspaces (agy: inherit | share | branch)

    def workspace_path(self, name: str) -> str:
        return os.path.join(self.root, "workspaces", name)

    def workspace_of(self, name: str) -> dict:
        return self.load()["members"].get(name, {}).get("workspace") or {"mode": "inherit"}

    def make_workspace(self, name: str, mode: str, repo: str, base: str = "HEAD") -> dict:
        """Create a private working copy for a member that will edit files.

        Modes mirror agy's `swarm add` workspace option:
          inherit -- work directly in the coordinator's tree (default; readers
                     and verifiers should stay here)
          share   -- `git worktree`: own working copy and branch, shared object
                     database. Cheap, and a normal commit + merge lands it.
          branch  -- full `git clone`: isolated objects and refs. For anything
                     that rewrites history, rebases, or builds destructively.

        A workspace is what makes two authors editing the SAME file safe: each
        commits to its own branch, and the coordinator merges.
        """
        if mode == "inherit":
            return {"mode": "inherit"}
        if mode not in ("share", "branch"):
            raise SystemExit(f"workspace {mode!r}: use inherit, share or branch")
        repo = os.path.abspath(repo)
        if not os.path.isdir(os.path.join(repo, ".git")):
            raise SystemExit(f"not a git repo: {repo}")
        path = self.workspace_path(name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path):
            raise SystemExit(f"workspace already exists: {path}")
        branch = f"swarm/{os.path.basename(self.root)}/{name}"
        if mode == "share":
            cmd = ["git", "-C", repo, "worktree", "add", "-b", branch, path, base]
        else:
            cmd = ["git", "clone", "--quiet", repo, path]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"workspace create failed: {r.stderr.strip()}")
        if mode == "branch":
            # a clone checks out base by default; move it onto its own branch
            subprocess.run(["git", "-C", path, "checkout", "-q", "-b", branch, base],
                           capture_output=True, text=True, check=True)
        # Record the base commit: a `branch` clone's branch exists only inside
        # the clone, so "is anything unlanded?" cannot be answered by looking at
        # refs in the parent repo. Comparing against a pinned SHA works for both
        # modes.
        sha = subprocess.run(["git", "-C", repo, "rev-parse", base],
                             capture_output=True, text=True)
        return {"mode": mode, "path": path, "branch": branch, "repo": repo,
                "base": base, "base_sha": sha.stdout.strip()}

    def drop_workspace(self, name: str) -> None:
        info = self.workspace_of(name)
        mode = info.get("mode", "inherit")
        path = info.get("path")
        if mode == "inherit" or not path:
            return
        if mode == "share":
            subprocess.run(["git", "-C", info["repo"], "worktree", "remove", "--force", path],
                           capture_output=True, text=True)
        elif os.path.exists(path):
            import shutil as _sh
            _sh.rmtree(path, ignore_errors=True)

    def unlanded_count(self, name: str) -> int:
        """Commits in a member's workspace that the coordinator tree lacks.

        Counting `base_sha..HEAD` is wrong: once the branch is merged its
        commits are still ahead of base, so a landed workspace would look
        unlanded forever and `kill` would refuse to clean up. The question is
        reachability from the coordinator's HEAD, not distance from base.
        """
        info = self.workspace_of(name)
        if info.get("mode", "inherit") == "inherit" or not info.get("path"):
            return 0
        if info.get("landed"):
            return 0
        branch, repo = info.get("branch"), info["repo"]
        if info["mode"] == "branch":
            # keep the parent repo's view of the branch current; a clone's refs
            # are invisible to it until fetched
            subprocess.run(["git", "-C", repo, "fetch", "--quiet", info["path"],
                            f"{branch}:{branch}"], capture_output=True, text=True)
        r = subprocess.run(["git", "-C", repo, "rev-list", "--count",
                            f"HEAD..{branch}"], capture_output=True, text=True)
        return int(r.stdout.strip() or 0)

    @staticmethod
    def _git_identity_args(repo: str) -> list[str]:
        """Fallback `-c user.*` flags when git has no configured identity.

        Respects local/global/system git config and GIT_AUTHOR_*/GIT_COMMITTER_*
        environment variables; only injects defaults when unset so `land_workspace`
        succeeds out of the box on fresh systems without global git config.
        """
        args: list[str] = []
        has_name_env = bool(os.environ.get("GIT_COMMITTER_NAME") and os.environ.get("GIT_AUTHOR_NAME"))
        has_email_env = bool(
            (os.environ.get("GIT_COMMITTER_EMAIL") and os.environ.get("GIT_AUTHOR_EMAIL"))
            or os.environ.get("EMAIL")
        )
        if not has_name_env:
            r = subprocess.run(["git", "-C", repo, "config", "--get", "user.name"],
                               capture_output=True, text=True)
            if r.returncode != 0 or not r.stdout.strip():
                args.extend(["-c", "user.name=shoal"])
        if not has_email_env:
            r = subprocess.run(["git", "-C", repo, "config", "--get", "user.email"],
                               capture_output=True, text=True)
            if r.returncode != 0 or not r.stdout.strip():
                args.extend(["-c", "user.email=shoal@local"])
        return args

    def land_workspace(self, name: str, strategy: str = "merge") -> dict:
        """Bring a worker's branch back into the coordinator's tree.

        `kill` deletes the workspace, so the work must land first -- agy says
        the same ("have the author upload it for review, or merge or
        cherry-pick its branch into your working copy").
        """
        info = self.workspace_of(name)
        if info.get("mode", "inherit") == "inherit":
            return {"landed": False, "reason": "inherit: work is already in the tree"}
        repo, branch = info["repo"], info.get("branch")
        n = self.unlanded_count(name)
        if n == 0:
            return {"landed": False, "reason": "branch has no commits", "branch": branch}
        if info["mode"] == "branch":
            # The clone's branch is invisible to the parent repo. Fetch it in,
            # then merge the local copy of that ref.
            f = subprocess.run(["git", "-C", repo, "fetch", "--quiet", info["path"],
                                f"{branch}:{branch}"], capture_output=True, text=True)
            if f.returncode != 0:
                return {"landed": False, "branch": branch, "commits": n,
                        "stderr": f.stderr.strip()[:400]}
        ident = self._git_identity_args(repo)
        if strategy == "merge":
            cmd = ["git", "-C", repo, *ident, "merge", "--no-edit", "--no-ff", branch]
        else:
            cmd = ["git", "-C", repo, *ident, "cherry-pick", f"{info['base_sha']}..{branch}"]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            # Record it: the branch may still be ahead of base_sha, but its work
            # is in the coordinator tree now, so it must not block `kill`.
            self.patch_member(name, workspace={**info, "landed": True})
        return {"landed": r.returncode == 0, "branch": branch, "commits": n,
                "strategy": strategy,
                "stderr": r.stderr.strip()[:400], "stdout": r.stdout.strip()[:400]}

    def _build_fork_context(self, fork: str) -> str:
        """Build bounded context snapshot for a forked worker."""
        if fork == "coordinator":
            posts = self.messages()[-10:]
            parts = ["### Recent board posts (last 10)"]
            if posts:
                for msg in posts:
                    ch = msg.get("channel") or MAIN
                    parts.append(f"#{msg['seq']} [{ch}] {msg['agent']}: {msg['text']}")
            else:
                parts.append("(no board posts yet)")
            return "\n".join(parts) + "\n"
        src_dir = self.member_dir(fork)
        parts: list[str] = []
        brief_path = os.path.join(src_dir, "brief.md")
        if os.path.exists(brief_path):
            with open(brief_path, encoding="utf-8", errors="replace") as f:
                src_brief = f.read().strip()
            if src_brief:
                parts.append(f"### @{fork}'s brief\n{src_brief}")
        log_path = os.path.join(src_dir, "turn.log")
        if os.path.exists(log_path):
            with open(log_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 16384))
                raw = f.read().decode("utf-8", "replace")
            tail = raw[-4000:].strip()
            if tail:
                parts.append(f"### @{fork}'s recent turn log (tail)\n{tail}")
        if not parts:
            parts.append(f"(no prior brief or turn log found for @{fork})")
        return "\n\n".join(parts) + "\n"

    def add(self, name: str, brief: str, role: str = "worker", parent: str = "coordinator",
            workspace: str = "inherit", repo: str = "", base: str = "HEAD",
            channels: list[str] | None = None, wake_mode: str = "mentions",
            model: str = "", runner: str = "", readonly: bool = False,
            writable_roots: list[str] | None = None, fork: str = "",
            resume: bool = False) -> dict:
        roster = self.load()
        if name in roster["members"]:
            raise SystemExit(f"member {name!r} already exists")
        if not re.match(r"^[a-z0-9][a-z0-9_-]{0,31}$", name):
            raise SystemExit(f"bad name {name!r}: lowercase letters, digits, - or _")
        if name in ("all", "coordinator"):
            raise SystemExit(f"{name!r} is reserved")
        fork = (fork or "").strip()
        if fork and fork != "coordinator" and fork not in roster["members"]:
            raise SystemExit(f"cannot fork from unknown member {fork!r}")
        if name == "narrator":
            role = "narrator"   # there is exactly one, and it never does work
        known = self.channels()
        if fork and fork != "coordinator" and channels is None:
            src_chs = roster["members"][fork].get("channels") or []
            channels = [ch for ch in src_chs if ch in known and not known[ch].get("archived")]
        else:
            channels = [c for c in (channels or []) if c]
        for ch in channels:
            if ch not in known:
                raise SystemExit(f"no channel {ch!r}: create it first")
            if known[ch].get("archived"):
                raise SystemExit(f"channel {ch!r} is archived")
        d = self.member_dir(name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "brief.md"), "w") as f:
            f.write(brief.rstrip() + "\n")
        if fork:
            fork_ctx = self._build_fork_context(fork)
            with open(os.path.join(d, "fork_context.md"), "w", encoding="utf-8") as f:
                f.write(fork_ctx)
        with open(os.path.join(d, "cursor"), "w") as f:
            f.write("0\n")
        ws = {"mode": "inherit"} if workspace == "inherit" else self.make_workspace(name, workspace, repo, base)
        roster["members"][name] = {
            "role": role, "state": "waiting", "wake_mode": wake_mode,
            "added_by": parent, "killed": False, "created_at": int(time.time()),
            "workspace": ws, "channels": channels,
            "model": model, "runner": runner, "readonly": bool(readonly),
            "writable_roots": list(writable_roots or []),
            "forked_from": fork,
            "resume": bool(resume),
            "last_session_id": "",
            "session_epoch": 0,
        }
        self.save(roster)
        # The brief goes on the board as an @mention: it is public by design,
        # and it is delivered to the worker out-of-band on its first wake.
        # A brief that names a peer must not wake that peer, so the brief line
        # is startup traffic: the new member starts AT the head, and every
        # existing member that was caught up steps over it (agy: "a new worker
        # starts at the current board head").
        rec = self.post(parent, f"@{name} {brief}",
                        channel=channels[0] if channels else "")
        self.set_cursor(name, rec["seq"])
        brief_seq = rec["seq"]
        for other, m in roster["members"].items():
            # A brief that names a peer must not wake that peer: any member that
            # was CAUGHT UP steps over the brief line. "Caught up" means no unread
            # work from BEFORE the brief -- asking waking_messages(other) here
            # would always be non-empty, because the brief itself is addressed to
            # whoever it names, which disabled the whole guard.
            if (other == name or m.get("killed") or self.cursor(other) >= brief_seq
                    or m.get("role") == "narrator"):
                # A narrator reads ambient posts (narrator_inbox, not mentions), so
                # "no waiting mentions" does not mean "caught up": stepping it over
                # would silently skip the posts it exists to summarise.
                continue
            if any(w["seq"] < brief_seq for w in self.waking_messages(other)):
                continue          # has real pending work: it keeps it
            self.set_cursor(other, brief_seq)
        return rec

    def kill(self, name: str, force: bool = False) -> dict:
        roster = self.load()
        if name not in roster["members"]:
            raise SystemExit(f"no member {name!r}")
        info = self.workspace_of(name)
        unlanded = self.unlanded_count(name)
        if unlanded:
            if not force:
                raise SystemExit(
                    f"{name} has {unlanded} unlanded commit(s) on {info['branch']}. "
                    f"Land them first (`swarm land --root ... --name {name}`) "
                    f"or pass --force to discard.")
        self.drop_workspace(name)
        self.patch_member(name, killed=True, state="killed")
        return {"killed": name, "unlanded_discarded": unlanded if force else 0}

    def kill_prefix(self, prefix: str, force: bool = False) -> list[dict]:
        """Kill all live members whose name starts with `prefix`."""
        roster = self.load()["members"]
        results = []
        for name, m in sorted(roster.items()):
            if not m.get("killed") and name.startswith(prefix):
                results.append(self.kill(name, force=force))
        return results

    def reset_session(self, name: str) -> dict:
        """Clear a member's persisted `last_session_id` so its next turn starts cold."""
        lock = self._locked()
        try:
            roster = self.load()
            m = roster["members"].get(name)
            if m is None:
                raise SystemExit(f"no member {name!r}")
            prev = m.get("last_session_id", "")
            new_epoch = int(m.get("session_epoch") or 0) + 1
            m["last_session_id"] = ""
            m["session_epoch"] = new_epoch
            self._write_json(self.roster, roster)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()
        return {
            "name": name,
            "reset": True,
            "previous_session_id": prev,
            "session_epoch": new_epoch,
        }

    # -- cursors

    def cursor(self, name: str) -> int:
        p = os.path.join(self.member_dir(name), "cursor")
        try:
            with open(p) as f:
                return int(f.read().strip() or 0)
        except FileNotFoundError:
            return 0

    def set_cursor(self, name: str, seq: int) -> None:
        d = self.member_dir(name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "cursor"), "w") as f:
            f.write(f"{seq}\n")

    # -- what the protocol actually needs

    def walk_posts(self, name: str) -> list[tuple[dict, list[str], set[str], bool]]:
        """Every post with the member's subscriptions AT THAT POST, plus visibility.

        Visibility and the view are computed in one pass on purpose: the marker
        a reader sees must be decided by the subscriptions the wake decision
        used. Recomputing subscriptions elsewhere (or only for visible posts)
        lets `read` and `pending` disagree whenever membership changed after
        the post.
        """
        m = self.load()["members"].get(name, {})
        # Controls live in the same sequence as posts. Reconstruct the member's
        # subscription at each post instead of applying its current set to old
        # work. This also makes historical reads agree with wake decisions.
        records = self.records()
        touches = [r for r in records if (c := r.get("control"))
                   and c.get("op") in ("subscribe", "unsubscribe")
                   and name in c.get("members", [])]
        me_channels = (touches[0]["control"].get("prev", {}).get(name)
                       if touches else m.get("channels")) or []
        registry = self.channels()
        created = {r["control"]["channel"]: r["seq"] for r in records
                   if r.get("control", {}).get("op") == "create"}
        archived_at = {r["control"]["channel"]: r["seq"] for r in records
                       if r.get("control", {}).get("op") == "archive"}
        out = []
        for msg in records:
            control = msg.get("control")
            if control:
                if control.get("op") in ("subscribe", "unsubscribe") and name in control.get("members", []):
                    me_channels = control.get("next", {}).get(name) or []
                continue
            seq = msg["seq"]
            inactive = {ch for ch, entry in registry.items()
                        if (ch in created and seq < created[ch])
                        or (entry.get("archived") and
                            (ch not in archived_at or seq >= archived_at[ch]))}
            inactive.update(set(channel_mentions(msg.get("text", ""))) - set(registry))
            if m.get("role") in ("narrator", "coordinator", "monitor"):
                effective = list(registry)
            else:
                effective = me_channels
            ch = msg.get("channel") or MAIN
            text = msg.get("text", "")
            visible = (ch == MAIN or msg.get("agent") == name or ch in effective
                       or addresses(text, name, effective, inactive, ch))
            out.append((msg, effective, inactive, visible))
        return out

    def visible_posts(self, name: str) -> list[tuple[dict, list[str], set[str]]]:
        """Posts visible to a member, with membership and activity at each seq."""
        return [(msg, eff, ina) for msg, eff, ina, vis in self.walk_posts(name) if vis]

    def post_views(self, name: str) -> dict[int, tuple[list[str], set[str]]]:
        """seq -> (subscriptions, inactive) at that post, for EVERY post.

        `read --channel '*'` shows posts a member cannot see, but those posts
        must still be marked from the subscriptions at the time: marking them
        from current subscriptions invented a marker for a `@#chan` call made
        before the member joined (found by the qa worker, #14).
        """
        return {msg["seq"]: (eff, ina) for msg, eff, ina, _ in self.walk_posts(name)}

    def waking_messages(self, name: str, mutate: bool = True) -> list[dict]:
        """Unread posts that name this member. This is the whole scheduler.

        `mutate=False` suppresses the all_wake_streak reset, which is a write.
        A preview that reset a streak would erase the circuit breaker's evidence.
        """
        cur = self.cursor(name)
        roster = self.load()
        m = roster["members"].get(name, {})
        if m.get("killed"):
            return []
        out = []
        for msg, effective, inactive in self.visible_posts(name):
            if msg["seq"] <= cur or msg.get("agent") == name:
                continue
            ch = msg.get("channel") or MAIN
            text = msg.get("text", "")
            direct = addresses(text, name, effective, inactive, ch)
            # An all-mode wake fires on ambient posts in its own channels or
            # posts addressed to it, not posts addressed only to a peer.
            if m.get("wake_mode") == "all" and ch in ([MAIN] + effective):
                roster_names = [n for n, mm in roster["members"].items()
                                if not mm.get("killed") and n != "coordinator"]
                others = named_in(text, roster_names) - {name}
                if direct or not others:
                    out.append(msg)
                if direct and (m.get("all_wake_streak") or 0) and mutate:
                    self.patch_member(name, all_wake_streak=0)
            elif direct:
                out.append(msg)
        return out

    def narrator_inbox(self, name: str = "narrator") -> list[dict]:
        """The narrator waits with mentions_only:false -- it wakes for anything.

        It is the only member that must never miss a post, because its job is to
        keep the user's Overview current, and the board is the only source of
        truth it is allowed to read.
        """
        cur = self.cursor(name)
        return [m for m in self.messages() if m["seq"] > cur and m["agent"] != name]

    def ready(self, name: str, mutate: bool = True) -> bool:
        """Should this member be started now?

        A member with an undelivered brief starts even with an empty inbox:
        the brief is delivered as its first message, exactly as agy does, so
        'parked past the brief' does not mean 'never started'.

        Failure handling lives here rather than in the scheduler so every caller
        (tick, the tool path, dry-run) respects it identically:
          * `paused` (FAIL_SIT_OUT_AFTER consecutive failures) stays parked until
            a post NEWER than the one it failed on arrives -- that is real new
            work, not a blind retry.
          * otherwise `retry_after` gates the retry: before it, the member is
            skipped, so a failing member cannot occupy the slot every tick.

        `mutate=False` makes this a pure query. Clearing the sit-out is a WRITE,
        and a `--dry-run` that performed it silently un-paused members and zeroed
        their backoff -- a preview with lasting side effects. Every preview path
        must pass `mutate=False`.
        """
        roster = self.load()
        m = roster["members"].get(name, {})
        if not m or m.get("killed"):
            return False
        if m.get("state") == "paused":
            # Only genuinely new work clears the sit-out. An explicit
            # swarm_reconcile clears it directly in the roster.
            fail_seq = int(m.get("fail_seq") or 0)
            if self.head() <= fail_seq:
                return False
            if not mutate:
                # Same verdict, no write: this member WOULD be unpaused.
                m = dict(m, state="waiting", fail_streak=0, retry_after=0, fail_seq=0)
            else:
                self.patch_member(name, state="waiting", fail_streak=0,
                                  retry_after=0, fail_seq=0)
                m = self.load()["members"].get(name, {})
        after = int(m.get("retry_after") or 0)
        if after and time.time() < after:
            return False
        if not m.get("brief_delivered"):
            return True
        if m.get("role") == "narrator":
            return bool(self.narrator_inbox(name))
        return bool(self.waking_messages(name, mutate=mutate))

    def member_status(self, as_agent: str = "") -> dict:
        """Structured, read-only per-member status (backing read_board{status: true})."""
        agent = (as_agent or "").strip()
        roster = self.load()
        all_members = roster["members"]
        if agent and agent != "coordinator":
            if agent not in all_members:
                raise ValueError(f"no member {agent!r}")
            names = [agent]
        else:
            names = sorted(all_members)
        head = self.head()
        orphans = [n for n, m in all_members.items()
                   if m.get("state") == "working" and not m.get("turn_nonce")]
        idle = idle_breakdown(self, roster, orphans)
        members = []
        for name in names:
            m = all_members[name]
            role = m.get("role", "worker")
            pending = len(self.narrator_inbox(name) if role == "narrator"
                          else self.waking_messages(name, mutate=False))
            # `done` is DERIVED, never stored. `waiting` alone is ambiguous: it
            # covers both "parked with work I have not read yet" and "finished,
            # with nothing left addressed to me".
            #
            # The test is per-member, not board-wide. Gating on board quiescence
            # was wrong: one paused or backing-off peer made every idle member
            # read as unfinished, which is exactly the confusion this fixes. A
            # member is done when it is parked, has taken its brief, is not
            # backing off, and nothing is addressed to it. If a peer later posts
            # to it, `pending` becomes non-zero and it reverts to `waiting` on
            # the next read -- no stored state to go stale.
            done = bool(
                m.get("state") == "waiting"
                and m.get("brief_delivered")
                and not m.get("killed")
                and pending == 0
                and int(m.get("retry_after") or 0) <= time.time()
            )
            members.append({
                "name": name,
                "role": role,
                "state": m.get("state", ""),
                "done": done,
                "killed": bool(m.get("killed")),
                "cursor": self.cursor(name),
                "wake_pending": pending,
                "brief_delivered": bool(m.get("brief_delivered")),
                "wake_mode": m.get("wake_mode", "mentions"),
                "channels": list(m.get("channels") or []),
                "model": m.get("model", ""),
                "runner": m.get("runner", ""),
                "readonly": bool(m.get("readonly")),
                "added_by": m.get("added_by", "coordinator"),
                "forked_from": m.get("forked_from", ""),
                "resume": bool(m.get("resume")),
                "last_session_id": m.get("last_session_id", ""),
                "fail_streak": int(m.get("fail_streak") or 0),
                "last_fail_kind": m.get("last_fail_kind", ""),
                "retry_after": int(m.get("retry_after") or 0),
                "workspace": (m.get("workspace") or {}).get("mode", "inherit"),
            })
        return {
            "title": roster.get("title", ""),
            "head": head,
            "channels": sorted(self.channels()),
            "idle": idle,
            "members": members,
        }


# ---------------------------------------------------------------------- worker

# Failure handling. A turn that fails consumes nothing, so retrying is right --
# but retrying IMMEDIATELY is what wedges a board: the member goes back to
# `waiting`, so `ready()` is true again and roster-order candidate selection
# hands it the same slot on every tick. With --max 1 one permanently failing
# member starves every healthy member behind it (reproduced: 4 ticks, same
# member started 4 times, the other never). Backoff plus fair ordering fixes
# that without changing the retry semantics.
FAIL_BACKOFF_BASE = 30.0          # seconds before the first retry
FAIL_BACKOFF_MAX = 15 * 60.0      # cap: a rate limit is worth retrying after this
FAIL_SIT_OUT_AFTER = 3            # consecutive failures before the member parks

# Upstream classifies a failure as `quota` for DISPLAY only -- it does not gate
# retries on it, and 160 KB of sidecar JS contains no member-level backoff at
# all. Same regex as upstream's main.mjs:62, used the same way: to label.
QUOTA_RE = re.compile(
    r"RESOURCE_EXHAUSTED|quota|\b429\b|exhausted your capacity|rate.?limit",
    re.IGNORECASE)

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# Match `session_id: <id>` on a single line (horizontal whitespace only so a
# bare `session_id:\nnext_line` never captures the following line). Require an
# alphanumeric start so CLI flags like `-x` or relative paths like `..` are
# never accepted as session IDs.
SESSION_ID_RE = re.compile(
    r"(?:^|[ \t])session_id:[ \t]*([A-Za-z0-9][A-Za-z0-9_.:-]*)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_TURN_HEADER_RE = re.compile(r"^(?:=== turn |===== \d{4}-\d{2}-\d{2} )", re.MULTILINE)


def parse_session_id(text: str) -> str:
    """Return the last valid `session_id:` token in `text`, or '' if none."""
    if not text:
        return ""
    cleaned = _ANSI_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    matches = SESSION_ID_RE.findall(cleaned)
    return matches[-1] if matches else ""


def parse_session_id_from_log(log_path: str, start_offset: int | None = None,
                              *, last_turn_only: bool = False,
                              max_bytes: int = 65536) -> str:
    """Parse the last valid `session_id:` from a member's `turn.log`."""
    try:
        with open(log_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if start_offset is not None:
                if start_offset >= size:
                    return ""
                pos = max(start_offset, size - max_bytes)
            else:
                pos = max(0, size - max_bytes)
            f.seek(pos)
            raw = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    if last_turn_only and start_offset is None:
        headers = list(_TURN_HEADER_RE.finditer(raw))
        if headers:
            raw = raw[headers[-1].start():]
    return parse_session_id(raw)


def _log_size(board: Board, name: str) -> int:
    try:
        return os.path.getsize(os.path.join(board.member_dir(name), "turn.log"))
    except OSError:
        return 0


def _capture_turn_session_id(board: Board, name: str,
                             start_offset: int | None = None,
                             *, last_turn_only: bool = False,
                             expected_epoch: int | None = None) -> str:
    """Read `session_id:` emitted by the completed turn and persist it.

    When `expected_epoch` is provided, the write is skipped (returning `""`)
    if the member's `session_epoch` was bumped (e.g. by `reset_session()`)
    after the turn started.
    """
    log_path = os.path.join(board.member_dir(name), "turn.log")
    sid = parse_session_id_from_log(log_path, start_offset=start_offset,
                                    last_turn_only=last_turn_only)
    if not sid:
        return ""
    if expected_epoch is not None:
        if not board.patch_member_if_session_epoch(name, expected_epoch, last_session_id=sid):
            return ""
        return sid
    board.patch_member(name, last_session_id=sid)
    return sid


def _classify_failure(board: Board, name: str, text: str | None = None) -> str:
    """'quota' or 'error', from the tail of the failed turn's own output.

    The exit code carries no signal: `hermes chat -Q` exits 1 for every failure
    kind, so classification has to come from what the command printed -- which
    is exactly how upstream does it (main.mjs:564).

    Pass `text` with the turn's actual output. Reading `turn.log` here was WRONG
    for the process backend: `_park` runs in the `finally` block, and this
    function's caller appended the turn's output to `turn.log` only AFTER that --
    so it classified the PREVIOUS turn's tail and every failure inherited the
    last failure kind instead of its own.
    """
    if text is None:
        try:
            path = os.path.join(board.member_dir(name), "turn.log")
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 4096))
                tail = f.read().decode("utf-8", "replace")
        except OSError:
            return "error"
    else:
        tail = text[-4096:]
    return "quota" if QUOTA_RE.search(tail) else "error"


NARRATOR_RULES = """\
## You are the narrator -- you never do the work

You keep the user's Overview of this swarm current. The user has NOT read the
board; your file is how they know what is going on and where to look.

- NEVER post to the board. Never message, brief or answer a worker. Never edit
  code, run builds, or touch anything outside your view file.
- You have the same tools as every worker. Using them for anything but reading
  the board and writing your view file breaks the swarm.
- Every fact you write must come from a board post. If you cannot cite a
  `#seq` or a member for an item, leave the item out.
- Never infer "done" or "passed". Cite the post that says so.

## Your file

Write `{view_path}` (create it if missing). Write it atomically: write
`{view_path}.tmp` then `mv` it over `{view_path}`.

Schema (keep under 64 KB):

```json
{{
  "version": 1,
  "as_of_seq": <highest seq you actually processed>,
  "updated_at": "<UTC ISO timestamp>",
  "goal": {{"title": "<4-8 words>", "line": "<where it stands, <=12 words>"}},
  "running_summary": "<one short sentence>",
  "headline": "<one sentence: goal + current phase>",
  "phase": {{"label": "Build", "index": 2, "total": 4}},
  "attention": [
    {{"id": "att-lowercase-slug", "kind": "decision|failure|review|stuck|quota|error|fyi",
      "severity": "high|med|low",
      "title": "<what needs attention>",
      "short": {{"title": "<2-6 words>", "line": "<=10 words"}},
      "why": "<why it matters>",
      "refs": [{{"seq": 12}}, {{"member": "alpha"}}]}}
  ],
  "workstreams": [
    {{"id": "ws-slug", "title": "<area>", "owners": ["alpha"],
      "state": "queued|active|blocked|review|done|failed",
      "note": "<short>", "progress": {{"done": 2, "total": 5}},
      "refs": [{{"seq": 6}}]}}
  ],
  "threads": [
    {{"id": "t-slug", "title": "<1-4 words>", "goal": "<=10 words",
      "now": "<=8 words", "workstreams": ["ws-slug"], "attention": ["att-slug"]}}
  ],
  "milestones": [{{"id": "m-6", "text": "<short>", "refs": [{{"seq": 6}}]}}],
  "risks": [{{"id": "r-slug", "text": "<short>", "refs": [{{"seq": 6}}]}}],
  "now": {{"alpha": "<2-5 words on what it is doing>"}}
}}
```

Rules that matter most:

- `as_of_seq` is the highest seq you ACTUALLY read, never the board head.
- Group work by the outcome it serves, never by agent. Every workstream id goes
  in exactly one thread; every non-`fyi` attention id goes in exactly one
  thread.
- `attention` is ranked decision > failure > review > stuck > quota/error > fyi.
- ids match `^[a-z0-9-]{{1,40}}$` and must be stable across rewrites.
- Channels: posts carry a `channel` field (absent = main). If the swarm has more
  than one channel, group workstreams by channel and say which channel each
  lives in.
- Plain words a busy engineer reads in one glance. Sentence case. No em dash.
  No hype ("just", "simply", "actually"). No file paths unless the item is about
  that file.
- Do not rewrite the file when nothing user-relevant changed.

## Reading the board

`{read_cmd}`

Read everything you have not seen: post nothing, change nothing else, then stop.
"""


def view_path(board: Board, name: str = "narrator") -> str:
    return os.path.join(board.member_dir(name), "view.json")


def build_prompt(board: Board, name: str, inbox: list[dict], roster: dict) -> str:
    brief = open(os.path.join(board.member_dir(name), "brief.md")).read().strip()
    role = roster["members"].get(name, {}).get("role")
    if role == "narrator":
        read_cmd = (f"python3 {os.path.abspath(__file__)} read --root {board.root} "
                    f"--since <last seq you processed> --limit 200")
        head = NARRATOR_RULES.format(view_path=view_path(board, name), read_cmd=read_cmd)
        seen = ""
        if os.path.exists(view_path(board, name)):
            seen = (f"\n## Your current view.json (you wrote this last time)\n"
                    + open(view_path(board, name)).read()[:60000] + "\n")
        posts = []
        for msg in inbox:
            ch = msg.get("channel") or MAIN
            posts.append(f"#{msg['seq']} [{ch}] {msg['agent']}: {msg['text']}")
        return head + seen + "\n## Unseen board posts\n" + "\n".join(posts) + "\n"
    cur = board.cursor(name)
    lines = [
        f"You are @{name}, a worker in a swarm. Swarm title: {roster.get('title','')}.",
        "",
        "## Your brief (everything you were told when you were added)",
        brief,
        "",
    ]
    fork_ctx_path = os.path.join(board.member_dir(name), "fork_context.md")
    if os.path.exists(fork_ctx_path):
        with open(fork_ctx_path, encoding="utf-8", errors="replace") as f:
            fork_ctx = f.read().strip()
        if fork_ctx:
            fork_src = roster["members"].get(name, {}).get("forked_from") or "unknown"
            lines += [
                f"## Forked context (from @{fork_src})",
                fork_ctx,
                "",
            ]
    lines += [
        "## Swarm root",
        board.root,
        "Write any files you create under `<swarm root>/work/` and use absolute paths.",
        "",
        "## Your home directory",
        board.member_dir(name),
        "",
    ]
    ws = board.workspace_of(name)
    if ws.get("mode", "inherit") != "inherit":
        lines += [
            f"## Your workspace ({ws['mode']})",
            f"Working copy: {ws['path']}",
            f"Branch: {ws['branch']}",
            "Another worker may be editing the same files in its own workspace, so",
            "work ONLY inside your working copy and never in the coordinator's tree.",
            f"When your change is ready, commit it:",
            f"  git -C {ws['path']} add -A && git -C {ws['path']} -c user.email=worker@swarm -c user.name={name} commit -m \"<what you changed>\"",
            "The coordinator merges your branch. Do not push to any remote.",
            "",
        ]
    lines += [
        "## New board posts addressed to you",
    ]
    for msg in inbox:
        lines.append(f"#{msg['seq']} {msg['agent']}: {msg['text']}")
    my_chs = roster["members"].get(name, {}).get("channels") or []
    my_ch = my_chs[0] if my_chs else ""
    lines += [
        "",
        "## Protocol",
        f"- Post by running: python3 {os.path.abspath(__file__)} post --root {board.root} "
        f"--as {name} --text \"<your message>\""
        + (f" --channel {my_ch}" if my_ch else ""),
        "- Address a peer by name (`@peer ...`) — that is the only thing that wakes it.",
        "- Cite earlier posts by sequence number (`#4`), never paraphrase them.",
        "- When your piece is finished post `@coordinator [done] <one-line summary>`.",
        "- Then stop. Stopping is free: you will be started again when something names you.",
        f"- Your cursor is at #{cur}. Do not re-read the board unless you need history.",
    ]
    prompt = "\n".join(lines)
    try:
        from . import teamwork as _tw
    except ImportError:
        try:
            import teamwork as _tw
        except ImportError:
            _tw = None
    if _tw is not None:
        prompt = _tw.format_role_prompt(board, name, role or "worker", prompt)
    return prompt


def harvest_turn(board: Board, name: str) -> dict | None:
    """Settle a member whose turn finished while no ticker was waiting.

    `run_worker` persists the nonce before it waits, so a tick that dies (host
    tool timeout, gateway restart, SIGKILL) leaves enough behind for a later
    tick to read the marker and park the member correctly. Without this the
    member stays `working` forever and every later tick refuses it as an orphan.
    Returns None when there is nothing to harvest.
    """
    if tmuxrun is None:
        return None
    m = board.load()["members"].get(name) or {}
    nonce = m.get("turn_nonce") or ""
    if m.get("state") != "working" or not nonce:
        return None
    md = board.member_dir(name)
    try:
        res = tmuxrun.wait_turn(md, timeout=0.0, nonce=nonce, poll=0.0)  # peek only
    except ValueError:            # wait_turn rejects an empty nonce
        return None
    if not res.get("ok"):
        return None                       # still running, or marker not there yet
    # We consumed a marker for `nonce`, but the roster may have moved on while we
    # were peeking: reconcile could have released this turn and another tick
    # started a NEW turn with a different nonce. Settling now would park the new
    # turn with the old turn's rc and clear the new nonce, orphaning real work.
    # Re-read and refuse unless the member still owns the nonce we harvested
    # (Astra r4 #4).
    now = board.load()["members"].get(name) or {}
    if (now.get("state") != "working"
            or (now.get("turn_nonce") or "") != nonce):
        return {"name": name, "harvested": False, "superseded": True,
                "reason": "the turn changed while its marker was being read; "
                          "left for the tick that owns it"}
    last = int(m.get("turn_last") or board.cursor(name))
    turn_epoch = now.get("turn_session_epoch")
    if turn_epoch is None:
        turn_epoch = m.get("turn_session_epoch")
    expected_epoch = int(turn_epoch) if turn_epoch is not None else None
    rc = int(res["returncode"])
    # Settle atomically: the park AND the nonce clear happen only if the member
    # still owns the nonce we harvested. If another tick took it over, that tick
    # settles its own turn and this one must not touch the roster (Astra r4 #4).
    if not _park(board, name, last, rc, m.get("role", "worker"), guard_nonce=nonce):
        return {"name": name, "harvested": False, "superseded": True,
                "reason": "the turn changed while its marker was being read; "
                          "left for the tick that owns it"}
    _capture_turn_session_id(board, name, last_turn_only=True,
                             expected_epoch=expected_epoch)
    if m.get("role") == "narrator" and rc == 0:
        _stamp_view(board, name, last)
    return {"name": name, "harvested": True, "rc": rc, "waking": last}


def _park(board: Board, name: str, last: int, rc: int, role0: str,
          guard_nonce: str | None = None, output: str = "") -> bool:
    """Advance or hold a member's cursor after a turn.

    Park at the highest seq that actually went into the prompt, NOT at head.
    Anything posted while this turn was running must wake the worker next tick
    -- agy's rule: "pass the highest sequence number you have actually seen as
    `since` -- not the board's head -- so that a message posted while you were
    busy wakes you instead of being slept through." Its own posts are filtered
    by the agent==name check, so a self-post cannot cause a spurious wake.
    """
    if rc == 0:
        # Cursor and settlement must be ONE guarded step. Writing the cursor
        # before the nonce check (as this did) means a SUPERSEDED harvest -- one
        # where the member already started a newer turn -- still advanced the
        # cursor, silently consuming posts that new turn has not read. The cursor
        # is a FILE, not a roster field, so it is written inside a guarded update.
        fields = dict(state="waiting", brief_delivered=True,
                      last_turn_at=int(time.time()), turn_nonce="", turn_last=None,
                      turn_session_epoch=None,
                      # A success must CLEAR the failure record. Leaving
                      # fail_streak set meant the backoff accumulated across
                      # unrelated weeks of failures, so the next failure after a
                      # success resumed at the old streak and the cap was reached
                      # early -- observed as 30, 60, 120, then 30 again after the
                      # sit-out cleared, with FAIL_BACKOFF_MAX unreachable.
                      fail_streak=0, fail_at=0, fail_seq=0, retry_after=0,
                      last_fail_kind="")
        if guard_nonce is not None:
            return board.settle_if_nonce(name, guard_nonce, last, **fields)
        board.set_cursor(name, last)
        board.patch_member(name, **fields)
        return True
    else:
        # A failed turn consumed nothing: leave the cursor and the brief where
        # they were so the next tick retries the same work. Advancing here
        # would silently drop a mention or a brief forever.
        #
        # But retrying IMMEDIATELY wedges the board: `state` goes back to
        # `waiting`, so `ready()` is true again, and candidate selection keeps
        # roster order -- with --max 1 a member that fails every turn takes the
        # only slot forever and every healthy member behind it never runs
        # (reproduced: member "a" started 4 times, "b" never). So a failure
        # records a streak and a retry deadline, and the member is skipped until
        # that deadline. Healthy members are also sorted ahead of failing ones so
        # a small --max cannot starve them even before the deadline looks.
        roster = board.load()["members"].get(name, {})
        streak = int(roster.get("fail_streak") or 0) + 1
        delay = min(FAIL_BACKOFF_BASE * (2 ** (streak - 1)), FAIL_BACKOFF_MAX)
        # `fail_seq` must be the board HEAD at failure time, not `last + 1`.
        # `last` is the highest seq that went into the prompt, which can sit well
        # BELOW head -- posts that arrived while the turn ran, or that the member
        # simply had not read. Using `last + 1` left the sit-out INERT: `ready()`
        # releases a paused member whenever `head() > fail_seq`, and a post that
        # already existed before the failure satisfied that immediately, so the
        # member was unpaused by history rather than by new work (reproduced:
        # fail_seq=4 with head=5 released the pause at once).
        fields = dict(state="waiting", turn_nonce="", turn_last=None,
                      turn_session_epoch=None,
                      fail_streak=streak,
                      fail_at=int(time.time()),
                      fail_seq=board.head(),      # nothing at or below this is new
                      retry_after=int(time.time() + delay),
                      last_fail_kind=_classify_failure(board, name, output or None))
        if streak >= FAIL_SIT_OUT_AFTER:
            # Repeated failure: stop burning turns until something actually
            # changes. A new post past fail_seq, a command change, or an
            # explicit reconcile clears it (see ready()).
            fields["state"] = "paused"
    if guard_nonce is not None:
        return board.patch_member_if_nonce(name, guard_nonce, **fields)
    board.patch_member(name, **fields)
    return True


def _stamp_view(board: Board, name: str, last: int) -> None:
    if os.path.exists(view_path(board, name)):
        try:
            v = json.load(open(view_path(board, name)))
            if isinstance(v, dict):
                v["as_of_seq"] = last          # harness-stamped, never trusted
                v["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                Board._write_json(view_path(board, name), v)
        except (json.JSONDecodeError, OSError):
            pass


def _build_worker_env() -> dict[str, str]:
    """Environment for worker processes (suppress __pycache__/*.pyc in worktrees)."""
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _find_hermes_chat_index(argv: list[str]) -> int | None:
    """Return the index of the `chat` subcommand in a `hermes ... chat` argv, or None."""
    if not argv or os.path.basename(argv[0]) != "hermes":
        return None
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "chat":
            return i
        if tok in ("--profile", "-p"):
            i += 2
            continue
        if tok.startswith("--profile="):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return None
    return None


def _inject_resume_args(argv: list[str], m_meta: dict, cmd_template: str = "") -> list[str]:
    """Inject `--resume <session_id>` for opt-in warm `hermes chat` workers.

    Never injects when `resume` is False, `last_session_id` is empty,
    `{resume_args}` was already present in `cmd_template`, or `--resume`/`-r`
    is already present in `argv` after `chat`.
    """
    if not m_meta.get("resume"):
        return argv
    sid = (m_meta.get("last_session_id") or "").strip()
    if not sid:
        return argv
    if "{resume_args}" in (cmd_template or ""):
        return argv
    chat_idx = _find_hermes_chat_index(argv)
    if chat_idx is None:
        return argv
    tail = argv[chat_idx + 1:]
    for tok in tail:
        if tok in ("--resume", "-r") or tok.startswith("--resume="):
            return argv
    return argv[:chat_idx + 1] + ["--resume", sid] + tail


def _build_worker_argv(board: Board, name: str, cmd: str, m_meta: dict,
                       cmd_template: str = "") -> list[str]:
    argv = shlex.split(cmd)
    argv = _inject_resume_args(argv, m_meta, cmd_template)
    if m_meta.get("readonly"):
        try:
            from . import teamwork as _tw
        except ImportError:
            import teamwork as _tw
        roots = list(m_meta.get("writable_roots") or []) + [board.member_dir(name)]
        # A readonly reviewer still needs to post verdicts to its board, and when
        # invoked via Hermes it needs write access to HERMES_HOME (locks/state.db)
        # while the target code repository remains kernel read-only.
        if os.path.isdir(board.root) and board.root not in roots:
            roots.append(board.root)
        if argv and os.path.basename(argv[0]) == "hermes":
            hermes_home = os.path.abspath(
                os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
            )
            if os.path.isdir(hermes_home) and hermes_home not in roots:
                roots.append(hermes_home)
        argv = _tw.wrap_landlock(argv, roots)
    return argv


def run_worker(board: Board, name: str, cmd_template: str, dry_run: bool = False,
               backend: str = "process",
               turn_timeout: float | None = None) -> dict:
    if not board.ready(name):
        return {"name": name, "started": False, "reason": "nothing addressed to it"}
    roster0 = board.load()
    role0 = roster0["members"].get(name, {}).get("role")
    lock_path = os.path.join(board.member_dir(name), "lock")

    # A tmux turn owns the member lock itself (turn.sh takes it), so the ticker
    # must not hold it: it would refuse its own worker. A process turn is
    # supervised by this process, so the lock is held here and inherited by the
    # child across ticker death.
    lf = None
    if backend != "tmux":
        lf = open(lock_path, "a+")
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lf.close()
            return {"name": name, "started": False, "reason": "already running"}

    roster = board.load()
    if roster["members"][name].get("state") == "working":
        # The previous ticker died while this member's turn was in flight. If the
        # turn has since FINISHED, its marker settles the outcome exactly (same
        # nonce, same park rules) -- that is a harvest, not a replay. Only a turn
        # that is still running, or whose marker is gone, needs a human.
        done = harvest_turn(board, name)
        if done and done.get("harvested"):
            # Return: `inbox` was computed BEFORE the harvest, so falling through
            # would build a prompt from work the harvested turn already did and
            # run it a second time (Fable r3, reproduced).
            if lf:
                lf.close()
            return {"name": name, "started": False, "harvested": True,
                    "rc": done["rc"], "waking": done["waking"],
                    "reason": "previous turn finished while unattended; settled it, "
                              "nothing re-run. The next tick picks up any newer work."}
        if done and done.get("superseded"):
            # A superseded harvest is a truthy dict WITHOUT `rc`/`waking`; reading
            # them raised KeyError and killed the whole tick (Neon r5 #5). The
            # member belongs to another tick now, so this one stands down.
            if lf:
                lf.close()
            return {"name": name, "started": False, "harvested": False,
                    "superseded": True,
                    "reason": "the turn is owned by another tick; standing down"}
        if lf:
            lf.close()
        if tmuxrun is not None and tmuxrun.member_busy(board.member_dir(name)):
            # The turn is ALIVE and holds the member lock. Telling the caller to
            # reconcile here is what produces a duplicate run: a coordinator
            # obeys, reconcile clears the nonce on a running turn, the marker is
            # never read, and the next tick re-runs the ticket (Fable r4).
            return {"name": name, "started": False, "busy": True,
                    "reason": "turn still running; nothing to do until it exits"}
        return {"name": name, "started": False,
                "reason": "orphaned turn: reconcile worker outcome before retry"}
    # Read the inbox HERE, after the working/harvest decision: computing it first
    # meant a concurrent tick's harvest could leave us building a prompt from work
    # that had just been consumed (Neon r4).
    inbox = board.narrator_inbox(name) if role0 == "narrator" else board.waking_messages(name)
    if not inbox and board.load()["members"][name].get("brief_delivered"):
        if lf:
            lf.close()
        return {"name": name, "started": False, "reason": "nothing addressed to it"}
    prompt = build_prompt(board, name, inbox, roster)
    prompt_path = os.path.join(board.member_dir(name), "prompt.md")
    # A preview must not write the prompt: `--dry-run` is documented as changing
    # nothing, and overwriting prompt.md destroys the record of what a member was
    # actually asked on its last real turn.
    if not dry_run:
        with open(prompt_path, "w") as f:
            f.write(prompt + "\n")

    last = max((m["seq"] for m in inbox), default=board.cursor(name))
    m_meta = roster["members"].get(name, {})
    start_epoch = int(m_meta.get("session_epoch") or 0)
    resume_enabled = bool(m_meta.get("resume"))
    active_sid = (m_meta.get("last_session_id") or "").strip() if resume_enabled else ""
    resume_args = f"--resume {shlex.quote(active_sid)}" if active_sid else ""
    try:
        cmd = cmd_template.format(
            name=name,
            prompt=prompt_path,
            root=board.root,
            model=m_meta.get("model", ""),
            runner=m_meta.get("runner", ""),
            role=role0 or "worker",
            session_id=active_sid,
            resume_args=resume_args,
        )
    except Exception as exc:                     # noqa: BLE001
        # A stray brace in the template used to raise here, outside any handler,
        # and take down the entire tick -- every other member with it. One
        # member's bad command must not be able to stop the board. The catch is
        # deliberately broad: `{name.foo}` raises AttributeError and `{name[x]}`
        # TypeError, and the guard must not depend on enumerating format's
        # error types correctly.
        if lf:
            lf.close()
        # Record the failure like any other. Without this the member was retried
        # on EVERY tick with the same broken template, forever: a deterministic
        # configuration error was the one failure kind that never backed off.
        # A template is not per-turn, so a long sit-out is right -- only fixing
        # the template or an explicit reconcile should bring it back.
        if not dry_run:
            streak = int((board.load()["members"].get(name) or {}).get("fail_streak") or 0) + 1
            delay = min(FAIL_BACKOFF_BASE * (2 ** (streak - 1)), FAIL_BACKOFF_MAX)
            fields = dict(state="waiting", turn_nonce="", turn_last=None,
                          fail_streak=streak, fail_at=int(time.time()),
                          fail_seq=board.head(),
                          retry_after=int(time.time() + delay),
                          last_fail_kind="config")
            if streak >= FAIL_SIT_OUT_AFTER:
                fields["state"] = "paused"
            board.patch_member(name, **fields)
        return {"name": name, "started": False, "rc": 1,
                "reason": f"bad --cmd template: {exc}",
                "hint": "literal braces must be doubled: {{ and }}",
                "prompt": prompt_path, "waking": last}
    if dry_run:
        if lf:
            lf.close()
        would_run = cmd
        if resume_enabled and active_sid and "{resume_args}" not in cmd_template:
            try:
                raw_argv = shlex.split(cmd)
                inj_argv = _inject_resume_args(raw_argv, m_meta, cmd_template)
                if inj_argv != raw_argv:
                    would_run = shlex.join(inj_argv)
            except ValueError:
                pass
        return {"name": name, "started": False, "dry_run": True, "backend": backend,
                "would_run": would_run, "prompt": prompt_path, "waking": last}
    board.patch_member(name, state="working")

    started = time.time()
    log_offset = _log_size(board, name)
    if backend == "tmux":
        if tmuxrun is None:
            board.patch_member(name, state="waiting")
            return {"name": name, "started": False, "reason": "tmux backend unavailable"}
        session = tmuxrun.session_name(board.root, name)
        try:
            # Mark `working` BEFORE typing the command. `start_turn` generates the
            # nonce and sends keystrokes; persisting the nonce only afterwards left
            # a window where the process could die with the roster saying `working`
            # and NO nonce -- a member no later tick can harvest, permanently
            # stranded (Fable r5 #5). The nonce is written by start_turn itself
            # through this callback, so the two can never disagree.
            def _persist(n: str) -> None:
                board.patch_member(name, state="working", turn_nonce=n,
                                   turn_last=last, turn_session_epoch=start_epoch)

            argv = _build_worker_argv(board, name, cmd, m_meta, cmd_template=cmd_template)
            if argv:
                argv = ["env", "PYTHONDONTWRITEBYTECODE=1", *argv]
            nonce = tmuxrun.start_turn(board.member_dir(name), session, argv,
                                       role=role0, on_nonce=_persist)
        except (RuntimeError, ValueError, OSError, KeyError) as exc:
            # Not RuntimeError alone: `shlex.split` raises ValueError on an
            # unmatched quote and `start_turn` can raise OSError/KeyError. All of
            # them left the member `working` via the persist callback with no
            # turn actually started, and a stranded `working` blocks every later
            # tick as an orphan.
            board.patch_member(name, state="waiting", turn_nonce="",
                               turn_last=None, turn_session_epoch=None)
            # A busy member is a live turn, not a failure: the next tick picks it
            # up once its lock clears. Nothing was consumed.
            return {"name": name, "started": False,
                    "busy": "still running" in str(exc),
                    "reason": f"{type(exc).__name__}: {exc}"}
        # Persist again: harmless if the callback already did it, and it repairs
        # the case where the pane existed and no turn was typed.
        board.patch_member(name, state="working", turn_nonce=nonce,
                           turn_last=last, turn_session_epoch=start_epoch)
        wait_timeout = (TMUX_TURN_TIMEOUT if turn_timeout is None
                        else max(0.0, min(TMUX_TURN_TIMEOUT, float(turn_timeout))))
        wait_poll = 0.5 if turn_timeout is None else min(0.5, max(0.05, wait_timeout / 4.0))
        try:
            res = tmuxrun.wait_turn(board.member_dir(name), timeout=wait_timeout,
                                    poll=wait_poll, nonce=nonce)
        except Exception as exc:                 # noqa: BLE001 - must never strand a member
            # A turn that dies in the harness still has to park: leaving the
            # roster in `working` blocks every later tick as an orphan.
            _park(board, name, last, 124, role0)
            board.patch_member(name, turn_nonce="", turn_last=None,
                               turn_session_epoch=None)
            return {"name": name, "started": True, "rc": 124, "waking": last,
                    "backend": "tmux", "session": session,
                    "reason": f"tmux turn failed: {exc}"}
        rc = res["returncode"] if res["ok"] else 124
        out = tmuxrun.capture(board.member_dir(name), lines=40)
        err = "" if res["ok"] else res.get("reason", "")
        if rc == 3:
            # Exit 3 is the turn script's "member lock busy, nothing started"
            # marker. It is NOT a failure of the work: nothing ran, nothing was
            # consumed, and recording a streak here would back off a healthy
            # member because another turn momentarily held its own lock.
            board.patch_member(name, state="waiting", turn_nonce="",
                               turn_last=None, turn_session_epoch=None)
            return {"name": name, "started": False, "busy": True, "rc": 3,
                    "waking": last,
                    "reason": "member lock busy; another turn held it"}
        if not res["ok"] and res.get("reason") == "turn stalled":
            # A stalled turn is NOT a slow turn: it is looping and will never
            # write a marker, so leaving it `working` guarantees the ticket never
            # runs and every later tick reports "busy". Kill the turn, park it as
            # failed, and say what was seen so the caller can fix the cause
            # (a provider plugin failing to load and being retried, in practice).
            tmuxrun.stop_turn(board.member_dir(name), session)
            tail = tmuxrun.capture(board.member_dir(name), lines=6)
            _park(board, name, last, 124, role0)
            board.patch_member(name, turn_nonce="", turn_last=None,
                               turn_session_epoch=None)
            return {"name": name, "started": True, "rc": 124, "waking": last,
                    "backend": "tmux", "session": session,
                    "stalled_for": res.get("stalled_for"),
                    "seconds": round(time.time() - started, 1),
                    "tail": tail,
                    "reason": "turn stalled with no new output; killed and parked "
                              "so the ticket is not silently lost"}
        if not res["ok"]:
            if turn_timeout is not None and float(turn_timeout) <= TMUX_TURN_TIMEOUT:
                # Caller-imposed wall-clock deadline expired: stop the turn and
                # park the member in a recoverable state (matching the process
                # backend's 124 timeout path).
                tmuxrun.stop_turn(board.member_dir(name), session)
                _park(board, name, last, 124, role0, output="worker timeout")
                board.patch_member(name, turn_nonce="", turn_last=None,
                                   turn_session_epoch=None)
                return {"name": name, "started": True, "rc": 124, "waking": last,
                        "backend": "tmux", "session": session,
                        "attach": tmuxrun.attach_command(session),
                        "seconds": round(time.time() - started, 1),
                        "deadline_exceeded": True,
                        "reason": "worker timeout"}
            # Timeout, not failure: the worker is still running. Parking with a
            # cleared nonce loses its outcome -- when it exits 0 nothing reads the
            # marker, the cursor never advances, and the work is re-run. Leave it
            # `working` WITH the nonce so the next tick's harvest settles it
            # (Fable r3, 4b).
            return {"name": name, "started": True, "rc": 124, "waking": last,
                    "backend": "tmux", "session": session,
                    "attach": tmuxrun.attach_command(session),
                    "seconds": round(time.time() - started, 1),
                    "reason": "turn still running after the wait window; left working "
                              "so the next tick harvests its real outcome"}
        _park(board, name, last, rc, role0)
        board.patch_member(name, turn_nonce="", turn_last=None,
                           turn_session_epoch=None)
        _capture_turn_session_id(board, name, start_offset=log_offset,
                                 expected_epoch=start_epoch)
        if role0 == "narrator" and rc == 0:
            _stamp_view(board, name, last)
        return {"name": name, "started": True, "rc": rc, "waking": last,
                "backend": "tmux", "session": session,
                "attach": tmuxrun.attach_command(session),
                "seconds": round(time.time() - started, 1),
                "stdout": out.strip()[-400:]}

    proc_timeout = (PROCESS_TURN_TIMEOUT if turn_timeout is None
                    else max(0.001, min(PROCESS_TURN_TIMEOUT, float(turn_timeout))))
    deadline_exceeded = False
    rc, out, err = 130, "", "interrupted"
    try:
        argv = _build_worker_argv(board, name, cmd, m_meta, cmd_template=cmd_template)
        with subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            pass_fds=(lf.fileno(),),
            env=_build_worker_env(),
            start_new_session=True,
        ) as proc:
            try:
                out, err = proc.communicate(timeout=proc_timeout)
                rc = proc.returncode
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    proc.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
                rc, out, err = 124, "", "worker timeout"
                if turn_timeout is not None and float(turn_timeout) <= PROCESS_TURN_TIMEOUT:
                    deadline_exceeded = True
            except BaseException:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                raise
    except (ValueError, OSError, IndexError) as exc:
        # `shlex.split` raises ValueError on an unbalanced quote and subprocess
        # raises OSError/FileNotFoundError for a missing binary. Both used to
        # jump to `finally` with `rc` unbound, so the reported failure was
        # "cannot access local variable 'rc'" and the real cause was lost --
        # and `_park` never ran, leaving the member `working` with no backoff.
        rc, out, err = 2, "", f"cannot run template: {type(exc).__name__}: {exc}"
    finally:
        # `out`/`err` are set in every branch above, and turn.log is appended
        # AFTER this block, so pass them: reading the log here classified the
        # previous turn.
        _park(board, name, last, rc, role0, output=(out or "") + (err or ""))
        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        lf.close()

    if role0 == "narrator" and rc == 0:
        _stamp_view(board, name, last)

    with open(os.path.join(board.member_dir(name), "turn.log"), "a") as f:
        f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} rc={rc} "
                f"{time.time()-started:.1f}s waking={last}\n{out}\n{err}\n")
    _capture_turn_session_id(board, name, start_offset=log_offset,
                             expected_epoch=start_epoch)
    return {"name": name, "started": True, "rc": rc, "waking": last,
            "seconds": round(time.time() - started, 1),
            # A run failure that happens BEFORE the command starts (bad template,
            # unmatched quote, missing binary) has empty stdout but a real reason
            # in `err`. Reporting only stdout made those look like a clean run
            # with no output.
            "stdout": out.strip()[:400],
            **({"stderr": err.strip()[:400]} if rc != 0 and err.strip() else {}),
            **({"deadline_exceeded": True} if deadline_exceeded else {})}


# --------------------------------------------------------------------- widestuff

def fmt_board(msgs: list[dict], as_name: str | None = None,
              subs: list[str] | None = None,
              views: dict[int, tuple[list[str], set[str]]] | None = None) -> str:
    """Render the board, marking posts that would wake `as_name`.

    `subs` is that member's channel subscriptions: a `@#channel` call only
    reaches a subscriber, so without them the marker and `waking_messages`
    disagree.

    `views` maps seq -> (subscriptions, inactive channels) as they stood AT
    that post, which is what `visible_posts` and `waking_messages` decide on.
    A member that unsubscribes must still see the marker on a call made while
    it was subscribed, so callers that can reconstruct history should pass it;
    without it we fall back to the member's current subscriptions.
    """
    out = []
    for m in msgs:
        ch = m.get("channel")
        tag = f"#{m['seq']:>3} {m['agent']:<12}"
        if ch:
            tag += f" [{ch}]"
        # Pass the member's CHANNELS, not the post's channel: the `seen` set comes
        # from subscription, and a channel call only reaches a subscriber. Calling
        # this with `channel=` left `seen` empty, so a `@#build` call made the
        # worker wake (waking_messages) but rendered unmarked -- read and wake
        # disagreed (found by the qa worker, #11).
        if views is not None and m["seq"] in views:
            v_subs, v_inactive = views[m["seq"]]
        else:
            v_subs, v_inactive = subs, set()
        mark = ">" if as_name and addresses(m.get("text", ""), as_name,
                                            v_subs, v_inactive, ch or "") else " "
        out.append(f"{mark}{tag} {m['text']}")
    return "\n".join(out)


def cmd_init(a):
    Board(a.root).init(a.title)
    print(f"initialised {a.root}")


def cmd_title(a):
    try:
        res = Board(a.root).set_title(a.title)
    except ValueError as exc:
        raise SystemExit(str(exc))
    print(json.dumps(res, indent=2))


def cmd_join(a):
    try:
        res = Board(a.root).join(a.name, a.channel, create=a.create, topic=a.topic)
    except ValueError as exc:
        raise SystemExit(str(exc))
    print(json.dumps(res, indent=2))


def cmd_add(a):
    b = Board(a.root)
    chs = ([c.strip() for c in a.channels.split(",") if c.strip()]
           if a.channels else None)
    rec = b.add(a.name, a.brief, role=a.role, parent=a.parent,
                workspace=a.workspace, repo=a.repo, base=a.base,
                channels=chs,
                wake_mode=a.wake_mode, model=a.model, runner=a.runner,
                readonly=a.readonly, fork=getattr(a, "fork", ""),
                resume=getattr(a, "resume", False))
    print(json.dumps(rec, indent=2))


def cmd_kill(a):
    print(json.dumps(Board(a.root).kill(a.name, force=a.force), indent=2))


def cmd_channel(a):
    b = Board(a.root)
    if a.op == "create":
        print(json.dumps(b.create_channel(a.channel, a.topic, a.by), indent=2))
    elif a.op == "list":
        chans = b.channels()
        roster = b.load()["members"]
        if not chans:
            print("no channels (everyone is in main only)")
            return
        for name, c in sorted(chans.items()):
            subs = [n for n, m in roster.items() if name in (m.get("channels") or [])]
            state = "archived" if c.get("archived") else "open"
            print(f"  #{name:<14} {state:<9} subs={len(subs):<3} "
                  f"{c.get('topic','')}  [{', '.join(sorted(subs))}]")
    elif a.op == "archive":
        print(json.dumps(b.archive_channel(a.channel), indent=2))
    else:
        if not a.name or not a.channel:
            raise SystemExit(f"{a.op} needs --name and --channel")
        print(json.dumps(b.set_channels(a.name, [a.channel],
                                        op="subscribe" if a.op == "subscribe" else "unsubscribe"),
                         indent=2))


def cmd_narrator(a):
    b = Board(a.root)
    if a.add:
        rec = b.add("narrator", a.brief or "Narrate this swarm for the user.",
                    role="narrator", parent="coordinator")
        print(json.dumps(rec, indent=2))
        return
    vp = view_path(b)
    if not os.path.exists(vp):
        print(f"no view yet: {vp}")
        return
    if a.raw:
        print(open(vp).read())
        return
    v = json.load(open(vp))
    print(f"{v.get('goal',{}).get('title','')} -- {v.get('goal',{}).get('line','')}")
    print(f"as_of_seq=#{v.get('as_of_seq')}  updated={v.get('updated_at','')}")
    for t in v.get("threads") or []:
        print(f"  [{t.get('id')}] {t.get('title')}: {t.get('now')}")
    for att in v.get("attention") or []:
        print(f"  ! {att.get('severity')}/{(att.get('kind'))}: {att.get('title')}")


def cmd_land(a):
    print(json.dumps(Board(a.root).land_workspace(a.name, strategy=a.strategy), indent=2))


def cmd_post(a):
    b = Board(a.root)
    rec = b.post(a.agent, a.text, channel=a.channel or "")
    print(f"#{rec['seq']}")


def cmd_read(a):
    b = Board(a.root)
    if getattr(a, "status", False):
        try:
            print(json.dumps(b.member_status(a.agent or ""), indent=2))
        except ValueError as exc:
            raise SystemExit(str(exc))
        return
    msgs = b.messages()
    views = None
    roster = b.load()["members"]
    # Build the per-post view map for ANY named member, including the `--channel
    # '*'` page: that page shows every post, but markers must still be decided
    # with subscriptions as they stood AT each post. It must therefore cover
    # every post, not only the visible ones -- an invisible post has no entry in
    # `visible_posts` and fell back to current subscriptions, which invented a
    # marker for a `@#chan` call made before the member joined (qa, #14).
    if a.agent and a.agent != "coordinator" and a.agent in roster:
        views = b.post_views(a.agent)
    if a.channel != ALL:
        if a.agent == "coordinator":
            pass
        elif a.agent in roster:
            msgs = [post for post, _, _ in b.visible_posts(a.agent)]
        else:
            msgs = [m for m in msgs if (m.get("channel") or MAIN) == MAIN]
        if a.channel:
            msgs = [m for m in msgs if (m.get("channel") or MAIN) == a.channel]
    if a.since is not None:
        msgs = [m for m in msgs if m["seq"] > a.since]
    if a.limit:
        msgs = msgs[-a.limit:]
    subs = []
    if a.agent:
        members = Board(a.root).load()["members"]
        subs = (members.get(a.agent) or {}).get("channels") or []
    print(fmt_board(msgs, a.agent, subs, views))


def cmd_status(a):
    b = Board(a.root)
    roster = b.load()
    head = b.head()
    print(f"{roster.get('title','')}  head=#{head}")
    for name, m in sorted(roster["members"].items()):
        cur = b.cursor(name)
        # `mutate=False`: status is a report. It used to call ready()-adjacent
        # code that could clear a sit-out, so asking for status changed it.
        pending = len(b.narrator_inbox(name) if m.get("role") == "narrator"
                      else b.waking_messages(name, mutate=False))
        bd = "" if m.get("brief_delivered") else " brief=undelivered"
        wsm = (m.get("workspace") or {}).get("mode", "inherit")
        chs = m.get("channels") or []
        chtxt = f" ch={','.join(chs)}" if chs else ""
        # Say WHY a member with work will not run. Without this, a paused or
        # backing-off member reads as "work pending, nothing happening", which is
        # the exact ambiguity the operator needs resolved.
        note = ""
        if m.get("killed"):
            note = "  KILLED"
        elif m.get("state") == "paused":
            note = f"  PAUSED after {int(m.get('fail_streak') or 0)} failures"
        else:
            wait = int(m.get("retry_after") or 0) - int(time.time())
            if wait > 0:
                note = f"  retry in {wait}s ({m.get('last_fail_kind') or 'error'})"
        state = m.get("state", "")
        # Same per-member derivation as member_status. Kept in step by hand
        # because cmd_status must not build a full status dict per row; the
        # done-state test asserts both agree.
        if (state == "waiting" and m.get("brief_delivered")
                and not m.get("killed") and pending == 0
                and (int(m.get("retry_after") or 0) - int(time.time())) <= 0):
            state = "done"
        print(f"  {name:<12} {m.get('role','worker'):<9} {state:<8} "
              f"cursor=#{cur:<4} head=#{head:<4} wake_pending={pending:<3} "
              f"ws={wsm:<7}{chtxt}{bd}{note}")


def cmd_stall(a):
    """Report whether the board can make progress. Exit 1 when it cannot.

    A cron job needs one bit, not a member and not a model turn. `quiescent` is
    NOT an alarm: a finished swarm and a deadlocked one are mechanically
    identical, so this reports which and lets the caller decide. The conditions
    that ARE alarms need no threshold -- an orphan or a dead letter is a certain
    coordination failure, not a slow one.
    """
    import sys as _sys
    b = Board(a.root)
    plan = plan_tick(b, max_n=0, dry_run=True)   # read-only: never starts anyone
    idle = plan["idle"] or {}
    kind = idle.get("kind") or "quiescent"
    alarm = kind in ("orphaned", "dead_letter")
    if getattr(a, "json", False):
        print(json.dumps({"kind": kind, "alarm": alarm, "idle": idle}, indent=2))
    else:
        if kind == "quiescent":
            print(f"quiescent at head #{idle.get('head')}: nothing runnable, "
                  f"nothing addressed. Finished, or waiting on a post nobody will write.")
        elif kind == "running":
            print(f"running: {', '.join(idle.get('working') or [])}")
        elif kind == "orphaned":
            print(f"ALARM orphaned: {', '.join(idle.get('orphaned') or [])} "
                  f"were `working` with no live turn. Reconcile them.")
        elif kind == "dead_letter":
            for d in idle.get("dead_letters") or []:
                print(f"ALARM dead letter: #{d['seq']} from {d['from']} "
                      f"addresses killed member {d['member']}")
        elif kind == "paused":
            print(f"paused: {', '.join(idle.get('paused') or [])} "
                  f"(reconcile or post new work)")
        elif kind == "backoff":
            print(f"backoff: {', '.join(idle.get('backoff') or [])}")
    _sys.exit(1 if alarm else 0)


def cmd_reconcile(a):
    """Release a member whose turn outcome a human has now checked.

    The orphan guard exists so a dead ticker cannot silently replay duplicate
    work. That guard has to be escapable, or one crash wedges the board: the
    only alternatives would be hand-editing members.json or killing the member.
    """
    b = Board(a.root)
    m = b.load()["members"].get(a.name)
    if m is None:
        raise SystemExit(f"no member {a.name!r}")
    if m.get("state") not in ("working", "paused"):
        print(json.dumps({"name": a.name, "state": m.get("state"),
                          "reconciled": False,
                          "reason": "not in a working or paused state"}))
        return
    reset_session = bool(getattr(a, "reset_session", False))
    if m.get("state") == "paused":
        # `paused` is the documented remedy target: ready()'s own docstring and
        # the failure path both say "an explicit swarm_reconcile clears it
        # directly in the roster". Refusing a paused member made the remedy
        # unreachable except by hand-editing members.json.
        fields = dict(state="waiting", fail_streak=0, fail_at=0,
                      fail_seq=0, retry_after=0, last_fail_kind="")
        b.patch_member(a.name, **fields)
        if reset_session:
            b.reset_session(a.name)
        log = os.path.join(b.member_dir(a.name), "turn.log")
        tail = ""
        if os.path.exists(log):
            tail = "".join(open(log).readlines()[-20:])
        print(json.dumps({"name": a.name, "reconciled": True, "was": "paused",
                          "session_reset": reset_session,
                          "evidence": tail[-2000:]}, indent=2))
        return
    if tmuxrun is not None and tmuxrun.member_busy(b.member_dir(a.name)) and not getattr(a, "force", False):
        print(json.dumps({"name": a.name, "reconciled": False, "busy": True,
                          "reason": "the turn is still running; wait for it, or pass --force "
                                    "if you know it is wedged"}))
        return
    # Evidence, not a promise: show the human what the last turn actually did.
    log = os.path.join(b.member_dir(a.name), "turn.log")
    tail = ""
    if os.path.exists(log):
        tail = "".join(open(log).readlines()[-20:])
    if a.advance:
        # The human confirmed the turn's posts are on the board: consume up to
        # head so the same work is not replayed.
        b.set_cursor(a.name, b.head())
    # Clear the turn bookkeeping: a stale nonce would let a LATER harvest park a
    # different turn on this one's marker (Neon r3).
    fields = {"state": "waiting", "turn_nonce": "", "turn_last": None,
              "turn_session_epoch": None}
    if a.advance:
        fields["brief_delivered"] = True
    b.patch_member(a.name, **fields)
    if reset_session:
        b.reset_session(a.name)
    print(json.dumps({"name": a.name, "reconciled": True,
                      "advanced_to": b.cursor(a.name) if a.advance else None,
                      "session_reset": reset_session,
                      "last_turn_log_tail": tail[-1200:]}, indent=2))


def cmd_watch(a):
    """Render the board in a loop -- this is the pane a human watches.

    Deliberately dumb: no curses, no keys, no state of its own. It re-reads the
    board and redraws, so a human sees the same truth the scheduler sees, and a
    crashed watcher costs nothing.
    """
    b = Board(a.root)
    while True:
        roster = b.load()
        head = b.head()
        lines = [f"\033[1m{b.load().get('title') or b.root}\033[0m   head=#{head}   "
                 f"{time.strftime('%H:%M:%S')}"]
        chans = b.channels()
        if chans:
            lines.append("channels: " + "  ".join(
                f"#{c}{' (archived)' if v.get('archived') else ''}" for c, v in sorted(chans.items())))
        lines.append("")
        for name, m in sorted(roster["members"].items()):
            role = m.get("role", "worker")
            inbox = b.narrator_inbox(name) if role == "narrator" else b.waking_messages(name)
            state = m.get("state", "")
            pending = len(inbox)
            colour = "\033[33m" if pending else "\033[32m"
            mark = "\033[31mKILLED\033[0m" if m.get("killed") else ""
            chs = ",".join(m.get("channels") or []) or "main"
            lines.append(f"{colour}{name:<14}\033[0m {role:<10} {state:<8} "
                         f"cursor=#{b.cursor(name):<4} pending={pending:<2} "
                         f"ch={chs:<12} {mark}")
            for post in inbox[-a.tail:]:
                who = post.get("agent")
                text = posts_text(post)[:96]
                lines.append(f"    \033[36m#{post['seq']} {who}\033[0m {text}")
        lines.append("")
        # One session holds the board window and a window per role, so a single
        # attach shows everything. Listing one attach command per member made the
        # footer grow without bound and told the reader to open N terminals.
        panes = []
        if tmuxrun is not None:
            sess = tmuxrun.session_name(b.root)
            if _tmux_session_exists(sess):
                panes.append(f"tmux attach -t '={sess}:'")
        lines.append(f"posts on the board: {len(b.messages())}")
        lines.append("attach the swarm: " + (a.session_name_hint or "   ".join(panes)
                                             or "(no pane yet)"))
        body = "\n".join(lines)
        if a.once:
            print(body)
            return
        sys.stdout.write("\033[H\033[2J" + body + "\n")
        sys.stdout.flush()
        time.sleep(a.interval)


def _tmux_session_exists(session: str) -> bool:
    target = tmuxrun.exact(session) if tmuxrun is not None else f"={session}:"
    return subprocess.run(["tmux", "has-session", "-t", target],
                          capture_output=True, text=True).returncode == 0


def posts_text(post: dict) -> str:
    return post.get("text", "")


def cmd_pending(a):
    """What this member has not read, and whether it will actually run."""
    b = Board(a.root)
    m = b.load()["members"].get(a.name, {})
    role = m.get("role")
    inbox = (b.narrator_inbox(a.name) if role == "narrator"
             else b.waking_messages(a.name, mutate=False))
    # `pending` used to list work with no hint that the member cannot act on it.
    # A paused or backing-off member showed a full queue, which reads as "about
    # to run" when the truth is "will not run without intervention".
    ready = b.ready(a.name, mutate=False)
    note = None
    if not ready and inbox:
        if m.get("state") == "paused":
            note = f"paused after {int(m.get('fail_streak') or 0)} failures; reconcile to release"
        elif m.get("killed"):
            note = "member is killed; this work has no consumer"
        else:
            wait = int(m.get("retry_after") or 0) - int(time.time())
            if wait > 0:
                note = f"backing off; retry in {wait}s ({m.get('last_fail_kind') or 'error'})"
    out = {"member": a.name, "pending": len(inbox), "ready": ready,
           "messages": [{"seq": x["seq"], "from": x["agent"], "text": x["text"][:200]}
                        for x in inbox]}
    if note:
        out["blocked"] = note
    print(json.dumps(out, indent=2))


def plan_tick(board: Board, max_n: int = 1, dry_run: bool = False,
              narrator_debounce: int = 60, narrator_unread: int = 10) -> dict:
    """Decide who runs this tick. The ONLY place that decision is made.

    `swarm_tick` (the tool) and `cmd_tick` (the CLI) both call this. They used to
    each carry their own copy of the candidate rules, and they had already
    drifted: the tool path lacked the narrator debounce, the narrator-last
    ordering and the all-wake circuit breaker, and started members serially
    instead of concurrently. Two implementations of one policy will always
    disagree eventually; there is now one.

    Returns {"candidates": [...], "batch": [...], "events": [...], "skipped": {}}.
    """
    roster = board.load()

    # Harvest unattended turns FIRST: a member left `working` still satisfies
    # ready(), so it would claim a slot every tick and never start. A dry run
    # must not do this -- harvesting writes a cursor and appends posts, so a
    # preview that harvested would be indistinguishable from a real tick in the
    # board log, which is exactly what --dry-run exists to avoid.
    harvested = []
    if not dry_run:
        for n, m in roster["members"].items():
            if m.get("state") == "working" and m.get("turn_nonce"):
                try:
                    harvest_turn(board, n)
                    harvested.append(n)
                except Exception as exc:                 # noqa: BLE001
                    harvested.append(f"{n}: {exc}")
        if harvested:
            roster = board.load()

    # An orphan is `working` with no live turn and no marker: the ticker died
    # mid-turn. It is NOT merely invisible -- filtering it out silently made the
    # ticker's own orphan alarm unreachable, so a stranded member looked like a
    # quiet board forever (Fable r7 #11.2). They are reported as candidates that
    # `run_worker` refuses with an "orphaned turn" reason, which is what the
    # ticker's alarm scans for.
    orphans = []
    for n, m in roster["members"].items():
        if m.get("state") != "working":
            continue
        if harvested and any(h == n for h in harvested):
            continue                       # just settled, no longer orphaned
        # A live turn owns a nonce; without one nothing will ever finish it.
        if not m.get("turn_nonce"):
            orphans.append(n)

    healthy = [n for n, m in roster["members"].items()
               if not m.get("killed") and m.get("role") != "coordinator"
               and m.get("state") != "working"
               and board.ready(n, mutate=not dry_run)]
    candidates = orphans + healthy

    # Fair ordering: a member carrying recent failures goes behind members with
    # none, so a small --max cannot starve the healthy ones even inside its
    # retry_after window. Roster order alone let one broken member hold the only
    # slot forever (reproduced: same member started 4x, the healthy one never).
    #
    # Re-read the roster: `ready()` above may have just cleared a sit-out, which
    # zeroes `fail_streak` on disk. Sorting on the pre-`ready()` snapshot used the
    # stale streak, so two identical consecutive ticks picked different batches.
    roster = board.load()
    members_order = list(roster["members"])
    candidates.sort(key=lambda n: (
        int((roster["members"].get(n) or {}).get("fail_streak") or 0),
        members_order.index(n) if n in members_order else len(members_order)))

    # The narrator wakes on every post, so it must not compete for slots: it runs
    # after the batch, on a debounce. With --max 1 it would otherwise take the
    # only slot; with many workers it would burn a turn per post forever.
    #
    # This policy runs on BOTH paths. It used to be gated on `not dry_run`, so a
    # preview reported the narrator in roster order while the real tick ran a
    # worker and deferred it -- the same lenient-branch drift as elsewhere.
    narr = [n for n in candidates if roster["members"][n].get("role") == "narrator"]
    events = []
    if narr:
        others = [n for n in candidates if n not in narr]
        if others:
            candidates = others + narr
        else:
            n0 = narr[0]
            last_turn = roster["members"][n0].get("last_turn_at") or 0
            unread = len(board.narrator_inbox(n0))
            if unread < narrator_unread and (time.time() - last_turn) < narrator_debounce:
                candidates = []
                events.append({"event": "narrator_deferred", "member": n0,
                               "unread": unread})

    # Circuit breaker: a member in wake_mode:all that keeps being started without
    # ever being named is burning turns on ambient chatter. Count turns actually
    # started (not messages read) and demote after ALL_WAKE_LIMIT.
    #
    # Demotion is decided here but applied AFTER the batch runs: demoting before
    # execution made `run_worker`'s own `ready()` check refuse the member, so the
    # slot was spent on a member that then did not start. The streak also only
    # advances for members that really run, which is what the counter claims.
    batch = candidates[:max_n]
    if not dry_run:
        for n in batch:
            m = roster["members"][n]
            if m.get("wake_mode") != "all":
                continue
            inbox = board.waking_messages(n)
            if any(addresses(x.get("text", ""), n, m.get("channels") or [], set(),
                             x.get("channel") or "") for x in inbox):
                board.patch_member(n, all_wake_streak=0)
                continue
            streak = int(m.get("all_wake_streak") or 0) + 1
            if streak >= ALL_WAKE_LIMIT:
                # Record the intent now; `run_batch` applies it to members that
                # actually started, so a demotion cannot eat the slot.
                events.append({"event": "wake_demote_pending", "member": n,
                               "reason": f"{streak} ambient wakes without a mention"})
            else:
                board.patch_member(n, all_wake_streak=streak)

    return {"candidates": candidates, "batch": batch, "events": events,
            "harvested": harvested, "idle": idle_breakdown(board, roster, orphans)}


def idle_breakdown(board: Board, roster: dict, orphans: list[str]) -> dict | None:
    """Why is nothing running? Only meaningful when the batch is empty.

    "Nothing ready" flattens five distinct conditions into one line, and an
    operator cannot tell a finished swarm from a deadlocked one. This separates
    them using STATE, not elapsed time: `last_turn_at` is only written when a turn
    parks successfully, so a healthy long turn looks identical to a deadlock under
    any time threshold, and every completed board would trip one.

    Deliberately NOT a member and NOT a post. An alert post would move the board
    head, which wakes its addressees, refreshes `last_turn_at`, releases paused
    members via `head() > fail_seq`, and re-arms the detector -- a self-sustaining
    loop that also charges model turns. This is a pure read.
    """
    members = roster["members"]
    killed = {n for n, m in members.items() if m.get("killed")}
    all_working = [n for n, m in members.items()
                   if m.get("state") == "working" and n not in killed]
    paused = [n for n, m in members.items()
              if m.get("state") == "paused" and n not in killed]
    backing_off = [n for n, m in members.items()
                   if n not in killed and n not in paused and n not in all_working
                   and (int(m.get("retry_after") or 0) - int(time.time())) > 0]
    # `working` minus orphans: an orphan has no nonce, so nothing will ever
    # finish it. Counting it as "running" hid the failure behind a healthy state.
    working = [n for n in all_working if n not in orphans]

    # A dead letter is a mention of a member that can never act on it. That is a
    # certain coordination failure, unlike "everyone is quiet". Read the posts
    # directly: `waking_messages` returns [] for a killed member by design, so it
    # can never report this.
    dead_letters = []
    for n in killed:
        cur = board.cursor(n)
        for msg in board.messages():
            if msg["seq"] <= cur or msg.get("agent") == n:
                continue
            m = members[n]
            if addresses(msg.get("text", ""), n, m.get("channels") or [], set(),
                         msg.get("channel") or MAIN):
                dead_letters.append({"member": n, "seq": msg["seq"],
                                     "from": msg.get("agent")})

    if orphans:
        kind = "orphaned"          # certain failure, checked before "running"
    elif dead_letters:
        kind = "dead_letter"
    elif working:
        kind = "running"           # turns genuinely in flight, not idle
    elif paused:
        kind = "paused"
    elif backing_off:
        kind = "backoff"
    else:
        # Nothing working, nothing winnable, nothing addressed: either finished
        # or waiting on a post nobody will write. Reported, not judged.
        kind = "quiescent"
    return {"kind": kind, "working": working, "paused": paused,
            "backoff": backing_off, "orphaned": orphans,
            "dead_letters": dead_letters, "head": board.head()}


def run_batch(board: Board, batch: list[str], cmd_template: str,
              backend: str = "process", dry_run: bool = False,
              events: list[dict] | None = None,
              turn_timeout: float | None = None) -> list[dict]:
    """Run the planned batch. Concurrent: a swarm that runs one member at a time
    never exercises the contention path, which is the whole point of a swarm.

    One member's exception must not destroy the batch. `pool.map` re-raises in the
    caller, so a single `run_worker` that escapes its own handlers used to abort
    the tick and discard every other member's completed result -- including the
    members that had already run and posted. Each unit of work is wrapped and its
    failure becomes that member's result.
    """
    if not batch:
        return []

    def one(n: str) -> dict:
        try:
            if turn_timeout is not None:
                return run_worker(board, n, cmd_template, dry_run=dry_run,
                                  backend=backend, turn_timeout=turn_timeout)
            return run_worker(board, n, cmd_template, dry_run=dry_run,
                              backend=backend)
        except BaseException as exc:                 # noqa: BLE001
            # BaseException, not Exception: this engine raises SystemExit for
            # policy refusals, and `except Exception` let one member's SystemExit
            # propagate through pool.map and abort collection of the others.
            #
            # Reset ONLY the state this call could have set, and only through the
            # nonce guard: an unconditional patch_member would clear `working`
            # and the nonce of a LIVE turn owned by another tick (the duplicate-run
            # hazard), and would also discard `turn_last`.
            try:
                m = board.load()["members"].get(n, {})
                if not m.get("turn_nonce"):
                    board.patch_member(n, state="waiting")
            except BaseException:                    # noqa: BLE001
                pass
            return {"name": n, "started": False, "rc": 1,
                    "reason": f"worker raised: {type(exc).__name__}: {exc}"}

    if dry_run or len(batch) == 1:
        results = [one(n) for n in batch]
    else:
        with ThreadPoolExecutor(max_workers=len(batch)) as pool:
            results = list(pool.map(one, batch))

    # Apply demotions for members that ACTUALLY started. Demoting during planning
    # made run_worker's own ready() check refuse the member, burning the slot.
    demote = {e["member"] for e in (events or []) if e.get("event") == "wake_demote_pending"}
    started = {r.get("name") for r in results if r.get("started")}
    for n in demote & started:
        try:
            board.patch_member(n, wake_mode="mentions", all_wake_streak=0)
        except Exception:                            # noqa: BLE001
            pass
    return results


def cmd_tick(a):
    b = Board(a.root)
    plan = plan_tick(b, max_n=a.max, dry_run=a.dry_run,
                     narrator_debounce=a.narrator_debounce,
                     narrator_unread=a.narrator_unread)
    for ev in plan["events"]:
        print(json.dumps(ev))
    if a.dry_run:
        results = run_batch(b, plan["batch"], a.cmd, backend=a.backend,
                            dry_run=True, events=plan["events"])
        if not results:
            # Match the real-tick shape. Printing bare `[]` here meant a caller
            # parsing the reply saw a different type for "nothing to do" depending
            # on whether it previewed or ran.
            print(json.dumps([{"name": None, "started": False,
                               "dry_run": True, "reason": "nothing ready",
                               "idle": plan["idle"]}], indent=2))
            return
        print(json.dumps(results, indent=2))
        return
    if not plan["batch"]:
        # Keep the shape the caller parses: every entry names a member. The idle
        # breakdown rides alongside so "nothing ready" is no longer the only thing
        # an operator can see.
        print(json.dumps([{"name": None, "started": False, "reason": "nothing ready",
                           "idle": plan["idle"]}], indent=2))
        return
    print(json.dumps(run_batch(b, plan["batch"], a.cmd, backend=a.backend,
                               events=plan["events"]), indent=2))


def main():
    p = argparse.ArgumentParser(prog="swarm")
    sub = p.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("init"); q.add_argument("--root", required=True); q.add_argument("--title", default=""); q.set_defaults(fn=cmd_init)
    q = sub.add_parser("title"); q.add_argument("--root", required=True); q.add_argument("--title", required=True); q.set_defaults(fn=cmd_title)
    q = sub.add_parser("join"); q.add_argument("--root", required=True); q.add_argument("--name", required=True)
    q.add_argument("--channel", required=True); q.add_argument("--create", action="store_true", help="create channel if missing")
    q.add_argument("--topic", default="", help="topic when creating the channel"); q.set_defaults(fn=cmd_join)
    q = sub.add_parser("add"); q.add_argument("--root", required=True); q.add_argument("--name", required=True)
    q.add_argument("--brief", required=True); q.add_argument("--role", default="worker")
    q.add_argument("--parent", default="coordinator")
    q.add_argument("--workspace", default="inherit", choices=["inherit", "share", "branch"])
    q.add_argument("--repo", default="", help="git repo to copy (required for share/branch)")
    q.add_argument("--base", default="HEAD", help="commit/ref the workspace starts from")
    q.add_argument("--channels", default="", help="comma-separated channels for this worker")
    q.add_argument("--wake-mode", default="mentions", choices=["mentions", "all"],
                   help="mentions = only @name/@#chan/@all wakes it (default); "
                        "all = any post in its own channels wakes it")
    q.add_argument("--model", default="", help="model identifier for this worker")
    q.add_argument("--runner", default="", help="runner/provider identifier for this worker")
    q.add_argument("--readonly", action="store_true",
                   help="enforce Landlock read-only sandbox outside member_dir")
    q.add_argument("--fork", default="",
                   help="fork context from 'coordinator' or an existing member")
    q.add_argument("--resume", action="store_true",
                   help="opt-in warm session continuity via --resume <session_id>")
    q.set_defaults(fn=cmd_add)
    q = sub.add_parser("kill"); q.add_argument("--root", required=True); q.add_argument("--name", required=True)
    q.add_argument("--force", action="store_true", help="discard unlanded commits"); q.set_defaults(fn=cmd_kill)
    q = sub.add_parser("channel"); q.add_argument("--root", required=True)
    q.add_argument("op", choices=["create", "list", "archive", "subscribe", "unsubscribe"])
    q.add_argument("--channel"); q.add_argument("--topic", default="")
    q.add_argument("--name"); q.add_argument("--by", default="coordinator")
    q.set_defaults(fn=cmd_channel)
    q = sub.add_parser("narrator"); q.add_argument("--root", required=True)
    q.add_argument("--add", action="store_true"); q.add_argument("--brief", default="")
    q.add_argument("--raw", action="store_true"); q.set_defaults(fn=cmd_narrator)
    q = sub.add_parser("land"); q.add_argument("--root", required=True); q.add_argument("--name", required=True)
    q.add_argument("--strategy", default="merge", choices=["merge", "cherry-pick"]); q.set_defaults(fn=cmd_land)
    q = sub.add_parser("post"); q.add_argument("--root", required=True); q.add_argument("--as", dest="agent", required=True)
    q.add_argument("--text", required=True); q.add_argument("--channel"); q.set_defaults(fn=cmd_post)
    q = sub.add_parser("read"); q.add_argument("--root", required=True); q.add_argument("--as", dest="agent")
    q.add_argument("--since", type=int); q.add_argument("--limit", type=int)
    q.add_argument("--channel", default="", help="read one channel; '*' reads everything")
    q.add_argument("--status", action="store_true",
                   help="print structured JSON member status instead of board posts")
    q.set_defaults(fn=cmd_read)
    q = sub.add_parser("status"); q.add_argument("--root", required=True); q.set_defaults(fn=cmd_status)
    q = sub.add_parser("stall", help="exit non-zero if the board cannot make progress")
    q.add_argument("--root", required=True)
    q.add_argument("--json", action="store_true", help="machine-readable output")
    q.set_defaults(fn=cmd_stall)
    q = sub.add_parser("pending"); q.add_argument("--root", required=True); q.add_argument("--name", required=True); q.set_defaults(fn=cmd_pending)
    q = sub.add_parser("watch"); q.add_argument("--root", required=True)
    q.add_argument("--interval", type=float, default=3.0)
    q.add_argument("--tail", type=int, default=3, help="pending posts to show per member")
    q.add_argument("--once", action="store_true", help="render one frame and exit")
    q.add_argument("--session-name-hint", default="")
    q.set_defaults(fn=cmd_watch)
    q = sub.add_parser("reconcile"); q.add_argument("--root", required=True); q.add_argument("--name", required=True)
    q.add_argument("--advance", action="store_true",
                   help="consume up to head after confirming the turn's work landed")
    q.add_argument("--force", action="store_true",
                   help="release even though the turn still holds the member lock")
    q.add_argument("--reset-session", action="store_true",
                   help="clear persisted last_session_id so the next turn starts cold")
    q.set_defaults(fn=cmd_reconcile)
    q = sub.add_parser("tick"); q.add_argument("--root", required=True); q.add_argument("--cmd", required=True)
    q.add_argument("--max", type=int, default=1); q.add_argument("--dry-run", action="store_true")
    q.add_argument("--backend", default="process", choices=["process", "tmux"],
                   help="process = a supervised child that exits; tmux = a persistent "
                        "pane per member a human can attach to")
    q.add_argument("--narrator-debounce", type=int, default=60,
                   help="seconds before an idle narrator re-narrates (default 60)")
    q.add_argument("--narrator-unread", type=int, default=10,
                   help="unread posts that override the narrator debounce (default 10)")
    q.set_defaults(fn=cmd_tick)

    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
