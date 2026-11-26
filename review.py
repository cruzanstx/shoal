#!/usr/bin/env python3
"""Review snapshots: let agents propose changes without touching the live tree.

A worker that fixes the engine and writes the test for its own fix has produced
two artifacts that agree with each other and nothing independently checked. It
also edits the program the coordinator is running, so the harvest and stall logic
on the next tick may not be the version that started the turn.

The enforcement here is the filesystem, not a prompt: workers run against a COPY.
Whatever they edit lands in the copy, and the coordinator reviews a diff before
anything is applied to the live plugin.
"""
from __future__ import annotations

import argparse
import os
import shlex
import shutil
import sys
import time

PLUGIN = os.path.dirname(os.path.abspath(__file__))

# The probe MUST target a file that exists in the live tree and assert the failure
# reason. Aimed at a missing path it gets "No such file", so a `&& echo WROTE ||
# echo BLOCKED` probe reports BLOCKED with no sandbox at all -- a false pass that
# mutation-testing this exact check caught.
_LIVE_ENGINE = os.path.join(PLUGIN, "engine.py")
_PROBE = (f"echo probe >> {shlex.quote(_LIVE_ENGINE)} 2>&1 "
          f"&& echo WROTE || echo BLOCKED")

SWARM_HOME = os.environ.get("HERMES_SWARM_HOME") or os.path.expanduser("~/.hermes/swarm")
REVIEWS = os.path.join(SWARM_HOME, "reviews")

# Never copy build or run artifacts: they are large, and a stale turn.log or
# __pycache__ in the snapshot makes `diff` noisy enough to hide a real change.
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "turn.log", "turn.*.exit",
                                "turn.*.sh", "findings", "proposals", "*.orig")

PROMPT = """# Review task

You are reviewing a snapshot of the `hermes-swarm` plugin.

## Rules

1. Work only inside this snapshot: `{src}`. Do not look for, read, or write any
   other copy of this plugin. The snapshot is disposable; it is the whole
   environment for this task.
2. Put your written findings in `{root}/findings/<your-name>.md`.
3. If you want a change applied, edit the file in `{src}` and then write a short
   note in `{root}/proposals/<your-name>.md` saying WHAT you changed and WHY.
   A unified diff is optional; the coordinator diffs the snapshot itself.
4. If you add or change a test, prove it fails without your fix. A regression that
   passes on the reverted code guards nothing, and "revert the nearby plausible
   line" is not a mutation test -- revert the line you actually changed.
5. State plainly which claims you verified by running code and which are
   inference. Do not describe an unbuilt fix as built.

## Layout

- `{src}/` -- the plugin snapshot (engine.py, tmuxrun.py, boards.py, tools.py, tests/)
- `{root}/findings/` -- write your report here
- `{root}/proposals/` -- write your change notes here

Run the suite with: `cd {src} && python3 tests/run_all.py`
"""


def _slug(label: str) -> str:
    keep = [c if (c.isalnum() or c in "-_.") else "-" for c in label]
    return "".join(keep).strip("-") or "review"


def snapshot(label: str) -> str:
    """Copy the live plugin to a fresh review directory and return its root."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    root = os.path.join(REVIEWS, f"{_slug(label)}-{stamp}")
    src = os.path.join(root, "src")
    os.makedirs(root, exist_ok=True)
    # symlinks=True keeps tests/swarm.py -> ../engine.py resolving inside the copy
    shutil.copytree(PLUGIN, src, ignore=IGNORE, symlinks=True)
    for sub in ("findings", "proposals"):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    prompt_path = os.path.join(root, "PROMPT.md")
    with open(prompt_path, "w") as f:
        f.write(PROMPT.format(plugin=PLUGIN, src=src, root=root))
    print(root)
    return root


def _latest(label: str | None) -> str:
    if not os.path.isdir(REVIEWS):
        sys.exit(f"no reviews yet under {REVIEWS}")
    if label:
        hits = sorted(d for d in os.listdir(REVIEWS)
                      if d.startswith(_slug(label) + "-") or d == label)
        if not hits:
            sys.exit(f"no review snapshot matches {label!r}")
        return os.path.join(REVIEWS, hits[-1])
    hits = sorted(d for d in os.listdir(REVIEWS)
                  if os.path.isdir(os.path.join(REVIEWS, d)))
    if not hits:
        sys.exit(f"no reviews under {REVIEWS}")
    return os.path.join(REVIEWS, hits[-1])


def cmd_diff(args: argparse.Namespace) -> int:
    """Show what the workers changed in the snapshot, relative to the live tree."""
    root = _latest(args.review)
    src = os.path.join(root, "src")
    if not os.path.isdir(src):
        sys.exit(f"snapshot has no src/: {root}")
    # tests/swarm.py is a symlink to ../engine.py; without --no-dereference diff
    # reports it against the real file and drowns the real change.
    cmd = ["diff", "-ru", "--no-dereference", "-x", "__pycache__", "-x", "*.pyc",
           src, PLUGIN]
    done = shutil.which("diff")
    if not done:
        sys.exit("diff(1) is not available")
    import subprocess
    res = subprocess.run(cmd, capture_output=True, text=True)
    out = res.stdout
    if not out.strip():
        print(f"no changes: workers left the snapshot identical to live\n({root})")
        return 0
    # Rewrite paths so the reader sees plugin-relative names, not two long trees.
    out = out.replace(src + "/", "snapshot/").replace(PLUGIN + "/", "live/")
    print(out)
    for sub in ("findings", "proposals"):
        d = os.path.join(root, sub)
        for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            print(f"\n--- {sub}/{name} ---")
            with open(os.path.join(d, name)) as f:
                print(f.read())
    return 1


def cmd_apply(args: argparse.Namespace) -> int:
    """Copy one reviewed file from the snapshot into the live plugin."""
    root = _latest(args.review)
    # Reject traversal: `apply ../../etc/passwd` would otherwise copy an arbitrary
    # file over a live plugin path (Fable r5 #6).
    rel = os.path.normpath(args.file)
    if rel.startswith("..") or os.path.isabs(rel):
        sys.exit(f"refusing a path outside the plugin: {args.file!r}")
    src = os.path.join(root, "src", rel)
    dst = os.path.join(PLUGIN, rel)
    if not os.path.isfile(src):
        sys.exit(f"no such file in snapshot: {args.file}")
    if os.path.commonpath([os.path.abspath(dst), PLUGIN]) != PLUGIN:
        sys.exit(f"refusing a destination outside the plugin: {args.file!r}")
    if not args.yes:
        sys.exit(f"refusing to overwrite {dst} without --yes")
    shutil.copy2(src, dst)
    print(f"applied {rel} -> {dst}")
    return 0


def cmd_lock(args: argparse.Namespace) -> int:
    """Make a snapshot's source read-only after the worker has finished writing.

    Instructions in PROMPT.md are not enforcement: a worker can ignore them, and
    the snapshot sits under the same account as the live plugin. Dropping write
    permission on the copy is what actually stops further edits, and it is applied
    at the moment the coordinator takes over for review.
    """
    root = _latest(args.review)
    src = os.path.join(root, "src")
    if not os.path.isdir(src):
        sys.exit(f"snapshot has no src/: {root}")
    n = 0
    for base, _dirs, files in os.walk(src):
        for name in files:
            p = os.path.join(base, name)
            if os.path.islink(p):
                continue
            os.chmod(p, 0o444)
            n += 1
    for base, dirs, _files in os.walk(src):
        for d in dirs:
            os.chmod(os.path.join(base, d), 0o555)
    print(f"locked {n} file(s) read-only under {src}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """Run a worker command inside a sandbox where the live plugin is READ-ONLY.

    A copy plus a prompt is not enforcement: the worker runs as the same uid and
    can ignore any instruction. `bwrap` makes the whole filesystem read-only and
    re-binds only the snapshot as writable, so writing to the live plugin fails at
    the syscall level regardless of what the worker decides to do.
    """
    import subprocess
    root = _latest(args.review)
    src = os.path.join(root, "src")
    if not os.path.isdir(src):
        sys.exit(f"snapshot has no src/: {root}")
    bwrap = shutil.which("bwrap")
    landlock = os.path.join(os.path.dirname(os.path.abspath(__file__)), "landlock_ro.py")
    cmd = list(args.command or [])
    if not cmd:
        sys.exit("no command given; usage: review.py run LABEL -- <cmd...>")
    if bwrap:
        argv = [
            bwrap,
            "--ro-bind", "/", "/",          # everything read-only, including live plugin
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
            "--bind", root, root,           # only the snapshot is writable
            "--chdir", src,
            "--die-with-parent",
        ]
        probe_cmd = ["sh", "-c", _PROBE]
        runner = argv
        how = "bwrap"
    elif os.path.exists(landlock):
        # No bwrap: use the kernel's own LSM. Landlock needs no package, no root and
        # no namespaces -- it restricts the calling process, then execs the worker,
        # so writes outside the snapshot root are denied by the kernel.
        runner = [sys.executable, landlock, root]
        probe_cmd = ["sh", "-c", _PROBE]
        how = "landlock"
    else:
        sys.exit("no sandbox available: install bubblewrap or keep landlock_ro.py")

    # Verify the guarantee instead of assuming it: try to write a real file in the
    # live plugin from inside the same sandbox shape before running the real command.
    probe = runner + ["--"] + probe_cmd
    ok = subprocess.run(probe, capture_output=True, text=True)
    if ok.returncode != 0 or "WROTE" in (ok.stdout or ""):
        sys.exit(f"sandbox check failed ({how}): a write to the live plugin still succeeded")
    print(f"live plugin is read-only inside the sandbox ({how}); running in {src}",
          file=sys.stderr)
    return subprocess.run(runner + ["--"] + cmd).returncode


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="review", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("snapshot", help="copy the plugin for read-only review")
    sp.add_argument("label", help="short name, e.g. the board key or ticket id")

    dp = sub.add_parser("diff", help="show worker changes vs the live tree")
    dp.add_argument("review", nargs="?", help="label or full dir (default: newest)")

    ap_ = sub.add_parser("apply", help="copy one reviewed file into the live plugin")
    ap_.add_argument("file", help="path relative to the plugin root")
    ap_.add_argument("--review", help="label or full dir (default: newest)")
    ap_.add_argument("--yes", action="store_true", help="confirm the overwrite")

    lk = sub.add_parser("lock", help="make a finished snapshot read-only")
    lk.add_argument("review", nargs="?", help="label or full dir (default: newest)")

    rn = sub.add_parser("run", help="run a command sandboxed with the live plugin read-only")
    rn.add_argument("review", help="label or full dir of the snapshot")
    rn.add_argument("command", nargs=argparse.REMAINDER,
                    help="-- <cmd...> to run inside the sandbox")

    args = ap.parse_args(argv)
    if args.cmd == "snapshot":
        snapshot(args.label)
        return 0
    if args.cmd == "diff":
        return cmd_diff(args)
    if args.cmd == "lock":
        return cmd_lock(args)
    if args.cmd == "run":
        return cmd_run(args)
    return cmd_apply(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
