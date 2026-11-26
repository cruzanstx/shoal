#!/usr/bin/env python3
"""Workspace tests — two authors on the SAME file, the case inherit cannot do.

Uses real git worktrees and real merges. No model inference.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SWARM = os.path.join(HERE, "swarm.py")
STUB = os.path.join(HERE, "stub_worker.sh")
sys.path.insert(0, HERE)
from swarm import Board  # noqa: E402

FAILS = []


def check(label, got, want):
    if got != want:
        FAILS.append(label)
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)


def make_repo(path):
    os.makedirs(path, exist_ok=True)
    git(path, "init", "-q")
    with open(os.path.join(path, "shared.txt"), "w") as f:
        f.write("line1\nline2\nline3\n")
    with open(os.path.join(path, "other.txt"), "w") as f:
        f.write("untouched\n")
    git(path, "add", "-A")
    git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
    return path


def swarm(*args):
    return subprocess.run([sys.executable, SWARM, *args], capture_output=True, text=True)


print("share workspace — two authors, same file, both land")
tmp = tempfile.mkdtemp(prefix="swarmws-")
try:
    repo = make_repo(os.path.join(tmp, "repo"))
    root = os.path.join(tmp, "sw")
    swarm("init", "--root", root, "--title", "same-file contention")

    # two authors on the same file, in their own worktrees
    for n in ("a", "b"):
        r = swarm("add", "--root", root, "--name", n, "--brief", f"edit shared.txt",
                  "--workspace", "share", "--repo", repo)
        if r.returncode != 0:
            print(r.stdout, r.stderr)
            raise SystemExit(1)

    roster = Board(root).load()
    check("workspace mode recorded", {n: m["workspace"]["mode"] for n, m in roster["members"].items()},
          {"a": "share", "b": "share"})
    pa = roster["members"]["a"]["workspace"]["path"]
    pb = roster["members"]["b"]["workspace"]["path"]
    check("distinct worktrees", pa != pb, True)
    check("worktree a exists", os.path.isfile(os.path.join(pa, "shared.txt")), True)

    # each author edits a DIFFERENT line of the SAME file
    with open(os.path.join(pa, "shared.txt")) as f:
        lines = f.readlines()
    lines[0] = "line1-by-a\n"
    with open(os.path.join(pa, "shared.txt"), "w") as f:
        f.writelines(lines)
    with open(os.path.join(pb, "shared.txt")) as f:
        lines = f.readlines()
    lines[2] = "line3-by-b\n"
    with open(os.path.join(pb, "shared.txt"), "w") as f:
        f.writelines(lines)

    for p, n in ((pa, "a"), (pb, "b")):
        git(p, "add", "-A")
        git(p, "-c", "user.email=w@swarm", "-c", "user.name=" + n, "commit", "-qm", f"{n} edited shared.txt")

    # the coordinator's own tree is untouched while they work
    with open(os.path.join(repo, "shared.txt")) as f:
        check("coordinator tree untouched mid-flight", f.read(), "line1\nline2\nline3\n")

    r = swarm("land", "--root", root, "--name", "a")
    check("land a ok", json.loads(r.stdout)["landed"], True)
    r = swarm("land", "--root", root, "--name", "b")
    out = json.loads(r.stdout)
    check("land b ok", out["landed"], True)

    with open(os.path.join(repo, "shared.txt")) as f:
        merged = f.read()
    check("both edits present after merge", merged, "line1-by-a\nline2\nline3-by-b\n")
    check("untouched file still intact",
          open(os.path.join(repo, "other.txt")).read(), "untouched\n")

    print("kill — refuses to discard unlanded commits")
    r = swarm("add", "--root", root, "--name", "c", "--brief", "edit and do not land",
              "--workspace", "share", "--repo", repo)
    pc = Board(root).load()["members"]["c"]["workspace"]["path"]
    with open(os.path.join(pc, "other.txt"), "w") as f:
        f.write("c-was-here\n")
    git(pc, "add", "-A")
    git(pc, "-c", "user.email=w@swarm", "-c", "user.name=c", "commit", "-qm", "c edit")
    r = swarm("kill", "--root", root, "--name", "c")
    check("kill refuses unlanded", r.returncode != 0, True)
    check("message names the branch", "unlanded commit" in (r.stdout + r.stderr), True)
    r = swarm("kill", "--root", root, "--name", "c", "--force")
    check("kill --force succeeds", r.returncode, 0)

    print("branch workspace — full clone, isolated")
    r = swarm("add", "--root", root, "--name", "d", "--brief", "isolated",
              "--workspace", "branch", "--repo", repo)
    pd = Board(root).load()["members"]["d"]["workspace"]["path"]
    check("clone has its own .git dir", os.path.isdir(os.path.join(pd, ".git")), True)
    check("clone is not a worktree link",
          os.path.isdir(os.path.join(pd, ".git")), True)
    with open(os.path.join(pd, "shared.txt"), "w") as f:
        f.write("d-rewrote-everything\n")
    git(pd, "add", "-A")
    git(pd, "-c", "user.email=w@swarm", "-c", "user.name=d", "commit", "-qm", "d rewrote")
    # d's rewrite must not have touched the coordinator tree
    check("coordinator tree unaffected by clone",
          open(os.path.join(repo, "shared.txt")).read(), "line1-by-a\nline2\nline3-by-b\n")
    r = swarm("land", "--root", root, "--name", "d")
    check("land clone ok", json.loads(r.stdout)["landed"], True)
    check("coordinator tree takes d's version",
          open(os.path.join(repo, "shared.txt")).read(), "d-rewrote-everything\n")

    print("inherit — no workspace, no land needed")
    r = swarm("add", "--root", root, "--name", "e", "--brief", "reader")
    check("inherit has no path",
          "path" not in Board(root).load()["members"]["e"]["workspace"], True)
    r = swarm("land", "--root", root, "--name", "e")
    check("land on inherit is a no-op", json.loads(r.stdout)["landed"], False)

    print("workspaces are removed on kill")
    swarm("kill", "--root", root, "--name", "a")
    check("worktree a gone", os.path.exists(pa), False)
    check("worktree b still there", os.path.exists(pb), True)
    wt = git(repo, "worktree", "list", "--porcelain").stdout
    check("worktree a deregistered", pa in wt, False)

    print("same-hunk conflict — do not silently land or discard either author")
    conflict_repo = make_repo(os.path.join(tmp, "conflict-repo"))
    conflict_root = os.path.join(tmp, "conflict-sw")
    swarm("init", "--root", conflict_root, "--title", "same-hunk conflict")
    for n in ("left", "right"):
        r = swarm("add", "--root", conflict_root, "--name", n,
                  "--brief", "edit line2", "--workspace", "share", "--repo", conflict_repo)
        check(f"{n} workspace created", r.returncode, 0)
    members = Board(conflict_root).load()["members"]
    for n in ("left", "right"):
        path = members[n]["workspace"]["path"]
        with open(os.path.join(path, "shared.txt"), "w") as f:
            f.write(f"line1\nline2-by-{n}\nline3\n")
        git(path, "add", "shared.txt")
        r = git(path, "-c", "user.email=w@swarm", "-c", "user.name=" + n,
                "commit", "-qm", f"{n} edited line2")
        check(f"{n} edit committed", r.returncode, 0)
    first = swarm("land", "--root", conflict_root, "--name", "left")
    check("first conflicting author landed", json.loads(first.stdout)["landed"], True)
    second = swarm("land", "--root", conflict_root, "--name", "right")
    check("second conflicting author refused", json.loads(second.stdout)["landed"], False)
    check("conflict reported by git", "CONFLICT" in second.stdout, True)
    check("coordinator has unresolved conflict", "UU shared.txt" in git(conflict_repo, "status", "--short").stdout, True)
    with open(os.path.join(conflict_repo, "shared.txt")) as f:
        conflicted = f.read()
    check("both versions visible for manual resolution",
          all(x in conflicted for x in ("line2-by-left", "line2-by-right")), True)
    check("second author not marked landed",
          bool(Board(conflict_root).workspace_of("right").get("landed")), False)
    check("second worktree preserved",
          os.path.exists(members["right"]["workspace"]["path"]), True)
    refused = swarm("kill", "--root", conflict_root, "--name", "right")
    check("kill still refuses unlanded author", refused.returncode != 0, True)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print()
if FAILS:
    print(f"{len(FAILS)} FAILURES: {FAILS}")
    sys.exit(1)
print("all workspace checks passed")
