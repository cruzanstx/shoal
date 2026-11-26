#!/usr/bin/env python3
"""Per-session board resolution: identity, precedence, stickiness, isolation.

No inference, no tmux: the whole point of boards.py is that it is pure path and
file logic, so it can be tested exactly.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_checks = 0
_fails: list[str] = []


def check(name: str, got, want) -> None:
    global _checks
    _checks += 1
    if got == want:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name}: got {got!r} want {want!r}")
        _fails.append(name)


def load_pkg(home: str):
    os.environ["HERMES_SWARM_HOME"] = home
    for mod in [m for m in list(sys.modules) if m.startswith("hermes_swarm")]:
        del sys.modules[mod]
    spec = importlib.util.spec_from_file_location(
        "hermes_swarm", os.path.join(PKG, "__init__.py"),
        submodule_search_locations=[PKG])
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_swarm"] = mod
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="swarm-boards-")
    for var in ("HERMES_SWARM_ROOT", "HERMES_SESSION_THREAD_ID", "HERMES_SESSION_CHAT_ID",
                "HERMES_SESSION_ID", "HERMES_SESSION_PLATFORM", "HERMES_SESSION_CHAT_NAME"):
        os.environ.pop(var, None)
    try:
        pkg = load_pkg(tmp)
        boards = pkg.boards

        print("identity")
        # Synthetic snowflakes: a real thread/chat id in a shipped test file
        # leaks which Discord conversations the author ran this against.
        os.environ["HERMES_SESSION_PLATFORM"] = "discord"
        os.environ["HERMES_SESSION_THREAD_ID"] = "111111111111111111"
        check("thread key", boards.session_key(), "discord-thread-111111111111111111")
        os.environ.pop("HERMES_SESSION_THREAD_ID")
        os.environ["HERMES_SESSION_CHAT_ID"] = "222222222222222222"
        check("chat key when no thread", boards.session_key(), "discord-chat-222222222222222222")
        os.environ.pop("HERMES_SESSION_CHAT_ID")
        os.environ["HERMES_SESSION_ID"] = "20260101_000000_aaaaaaaa"
        check("session key when bare", boards.session_key(), "discord-session-20260101_000000_aaaaaaaa")
        for var in ("HERMES_SESSION_PLATFORM", "HERMES_SESSION_ID"):
            os.environ.pop(var, None)
        check("headless has no key", boards.session_key(), "")
        check("headless resolves to default root", boards.resolve_root()[1], "default")

        print("precedence")
        os.environ["HERMES_SESSION_PLATFORM"] = "discord"
        os.environ["HERMES_SESSION_THREAD_ID"] = "aaa"
        root, source = boards.resolve_root()
        check("session board when nothing else set", source, "session")
        check("session board path", root, os.path.join(tmp, "boards", "discord-thread-aaa"))
        os.environ["HERMES_SWARM_ROOT"] = "/tmp/pinned"
        check("env beats session", boards.resolve_root()[1], "env")
        check("env root is absolute", boards.resolve_root()[0], "/tmp/pinned")
        check("arg beats env", boards.resolve_root("/tmp/explicit")[0], "/tmp/explicit")
        boards.set_sticky("discord-thread-aaa", "/tmp/sticky-board")
        check("sticky beats env", boards.resolve_root()[1], "sticky")
        check("sticky root wins", boards.resolve_root()[0], "/tmp/sticky-board")
        check("arg still beats sticky", boards.resolve_root("/tmp/explicit")[1], "arg")
        os.environ.pop("HERMES_SWARM_ROOT")
        check("sticky survives without env", boards.resolve_root()[0], "/tmp/sticky-board")
        check("sticky cleared", boards.clear_sticky("discord-thread-aaa"), True)
        check("back to session after clear", boards.resolve_root()[1], "session")
        check("clearing twice is a no-op", boards.clear_sticky("discord-thread-aaa"), False)

        print("stickiness is per conversation")
        boards.set_sticky("discord-thread-aaa", "/tmp/board-a")
        check("aaa bound", boards.sticky_root("discord-thread-aaa"), "/tmp/board-a")
        check("bbb not bound", boards.sticky_root("discord-thread-bbb"), "")
        ok = False
        try:
            boards.set_sticky("", "/tmp/x")
        except ValueError:
            ok = True
        check("binding without identity is refused", ok, True)

        print("auto-create only for session boards")
        for key in ("discord-thread-aaa", "discord-thread-bbb"):
            boards.clear_sticky(key)
        err = ""
        try:
            pkg.tools._board("")
        except ValueError as exc:
            err = str(exc)
        check("read of a missing session board is an error", "no swarm board" in err, True)
        b = pkg.tools._board("", create=True)
        check("write auto-creates the session board", pkg.boards.has_board(b.root), True)
        check("auto-created board is the session's", b.root, os.path.join(tmp, "boards", "discord-thread-aaa"))
        err = ""
        try:
            pkg.tools._board("/tmp/typo-board", create=True)
        except ValueError as exc:
            err = str(exc)
        check("an explicit missing path is NOT created", "no swarm board" in err, True)
        check("explicit path still absent", os.path.exists("/tmp/typo-board"), False)

        print("two conversations, two boards")
        os.environ["HERMES_SESSION_THREAD_ID"] = "bbb"
        b_beta = pkg.tools._board("", create=True)
        b_beta.post("coordinator", "@w1 beta ticket")
        os.environ["HERMES_SESSION_THREAD_ID"] = "aaa"
        b_alpha = pkg.tools._board("")
        b_alpha.post("coordinator", "@w1 alpha ticket")
        check("boards are different paths", b_alpha.root != b_beta.root, True)
        check("alpha sees only its own post", [m["text"] for m in b_alpha.messages()], ["@w1 alpha ticket"])
        check("beta sees only its own post", [m["text"] for m in b_beta.messages()], ["@w1 beta ticket"])

        print("tools + slash report where they are")
        st = json.loads(pkg.tools.handle_status({}))
        check("status names its source", st["source"], "session")
        check("status names its key", st["key"], "discord-thread-aaa")
        listing = json.loads(pkg.tools.handle_boards({}))
        check("boards lists both", len(listing["boards"]), 2)
        check("boards marks the current one", [r["key"] for r in listing["boards"] if r["current"]],
              ["discord-thread-aaa"])
        rendered = pkg._compact_status("")
        check("slash status shows the key", "discord-thread-aaa" in rendered, True)
        check("slash status shows the post count", "head #1" in rendered, True)
        compact = pkg._compact_boards()
        check("slash boards marks current with *", "* discord-thread-aaa" in compact, True)

        print("use binds, and a bad key does not")
        payload = json.loads(pkg.tools.handle_use({"key": "discord-thread-bbb"}))
        check("use accepted", payload.get("bound"), True)
        check("use points at the other board", pkg.tools._root(""), b_beta.root)
        check("status now reports sticky", json.loads(pkg.tools.handle_status({}))["source"], "sticky")
        bad = json.loads(pkg.tools.handle_use({"key": "nope-not-a-board"}))
        check("unknown key refused", "error" in bad, True)
        check("refusal left the binding alone", pkg.tools._root(""), b_beta.root)

        print("init is idempotent and titled")
        os.environ["HERMES_SESSION_CHAT_NAME"] = "my thread"
        payload = json.loads(pkg.tools.handle_init({}, session_id=""))
        check("init on an existing board says so", payload["created"], False)
        os.environ["HERMES_SESSION_THREAD_ID"] = "ccc"
        payload = json.loads(pkg.tools.handle_init({}))
        check("init creates a new one", payload["created"], True)
        roster = json.load(open(os.path.join(payload["root"], "members.json")))
        check("init took the conversation name as title", roster["title"], "my thread")
        check("init twice is still one board", json.loads(pkg.tools.handle_init({}))["created"], False)
    finally:
        for var in ("HERMES_SWARM_ROOT", "HERMES_SWARM_HOME", "HERMES_SESSION_THREAD_ID",
                    "HERMES_SESSION_CHAT_ID", "HERMES_SESSION_ID", "HERMES_SESSION_PLATFORM",
                    "HERMES_SESSION_CHAT_NAME"):
            os.environ.pop(var, None)
        shutil.rmtree(tmp, ignore_errors=True)

    # The in-process path: when the gateway's session context is bound, the
    # contextvars are authoritative and a stale inherited env var must NOT answer
    # for the live turn. This is the bug a code review found and the suite missed,
    # because every other case here runs with no context bound at all.
    print("board resolution — a bound session context beats a stale env var")
    try:
        # The gateway package lives in the Hermes install root, which is not on
        # sys.path when the suite runs from the plugin directory.
        import sys as _sys
        # Derive from the live install rather than hardcoding one machine's home
        # directory; the plugin must be testable on another host.
        _cands = [c for c in (
            os.environ.get("HERMES_PACKAGE_ROOT"),
            os.path.join(os.environ.get("HERMES_HOME", ""), "hermes-agent")
            if os.environ.get("HERMES_HOME") else None,
            os.path.join(os.path.expanduser("~"), ".hermes", "hermes-agent"),
        ) if c]
        for cand in _cands:
            if cand not in _sys.path:
                _sys.path.insert(0, cand)
        from gateway.session_context import (
            clear_session_vars,
            session_context_engaged,
            set_session_vars,
        )
        have_ctx = True
    except Exception:
        have_ctx = False
    if not have_ctx:
        print("  skip — gateway.session_context not importable from here")
    else:
        os.environ["HERMES_SESSION_PLATFORM"] = "discord"
        os.environ["HERMES_SESSION_THREAD_ID"] = "STALE-PARENT-THREAD"
        # Force the latch on by binding a session, as the gateway does per turn.
        # A DIRECT MESSAGE: the live turn has NO thread_id, while the parent shell
        # exported a stale one. The buggy per-variable fallback (`cv or env`) would
        # let the stale thread id answer for this DM; the fix must not.
        set_session_vars(platform="discord", thread_id="", chat_id="dm-42",
                         scope_id="s1", session_id="sid1")
        try:
            check("the session context reports itself engaged",
                  session_context_engaged(), True)
            check("an empty contextvar is NOT backfilled from a stale env id",
                  pkg.boards.session_key(""), "discord-chat-dm-42")
            check("resolution follows the live DM, not the stale env thread",
                  os.path.basename(pkg.boards.resolve_root("", "")[0]),
                  "discord-chat-dm-42")
            check("and the source is the session, not the default",
                  pkg.boards.resolve_root("", "")[1], "session")
        finally:
            try:
                clear_session_vars()
            except Exception:
                pass
            for var in ("HERMES_SESSION_PLATFORM", "HERMES_SESSION_THREAD_ID"):
                os.environ.pop(var, None)

    print()
    if _fails:
        print(f"{len(_fails)} FAILED of {_checks}: {', '.join(_fails)}")
        return 1
    print(f"all {_checks} board-resolution checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
