#!/usr/bin/env python3
"""Protocol conformance tests — no model calls, no cost.

Ported cases from agy's board/mentions.go semantics and channels.mjs
`sees_cases.json` shapes, so the two implementations agree on addressing.
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from swarm import Board, _build_worker_env, addresses, channel_mentions, mentions, named, run_worker  # noqa: E402

FAILS = []


def check(label, got, want):
    if got != want:
        FAILS.append(f"{label}: got {got!r} want {want!r}")
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


print("mentions — word boundaries")
check("plain", named("@parser take the lexer tests", "parser"), True)
check("midword @", named("email foo@parser.com", "parser"), False)
check("prefix rune", named("@parserx go", "parser"), False)
check("trailing hyphen is a name rune", named("@parser-2 go", "parser"), False)
check("case insensitive", named("@PARSER go", "parser"), True)
check("copy prefix reaches group", named("@qa go", "qa-1"), True)
check("copy prefix is exact", named("@qa-1 go", "qa-1"), True)
check("copy prefix no bleed", named("@qa-12 go", "qa-1"), False)
check("punct after name", named("@parser: go", "parser"), True)
check("newline after name", named("@parser\ngo", "parser"), True)
check("only @all", mentions("hello @all", "parser"), True)
check("@ALL", mentions("hello @ALL", "parser"), True)
check("allbar is not all", mentions("@allbar", "parser"), False)
check("nothing", mentions("just prose", "parser"), False)
check("superscript digit before mention is punctuation", named("²@parser", "parser"), True)
check("superscript digit after mention is punctuation", named("@parser²", "parser"), True)
check("decimal digit before mention is a name rune", named("١@parser", "parser"), False)

print("channel mentions")
check("basic", channel_mentions("@#parser is the AST stable?"), ["parser"])
check("main kept", channel_mentions("@#main hi"), ["main"])
check("reserved dropped", channel_mentions("@#all hi"), [])
check("lowercased first", channel_mentions("@#Parser hi"), ["parser"])  # agy lowercases before validating
check("too long dropped", channel_mentions("@#a" + "b" * 30), [])
check("leading digit dropped", channel_mentions("@#1parser"), [])
check("dedup order", channel_mentions("@#ui then @#parser then @#ui"), ["ui", "parser"])
check("midword @#", channel_mentions("x@#parser"), [])
check("superscript digit before channel call is punctuation", channel_mentions("²@#parser"), ["parser"])
check("superscript digit after channel call is punctuation", channel_mentions("@#parser²"), ["parser"])

print("addresses — wake decisions")
check("direct", addresses("@parser go", "parser", []), True)
check("channel member", addresses("@#parser go", "parser", ["parser"]), True)
check("channel outsider", addresses("@#parser go", "ui", ["ui"]), False)
check("channel @#main addresses nobody", addresses("@#main go", "parser", ["parser"]), False)

print("board — seq, cursors, park/wake")
tmp = tempfile.mkdtemp(prefix="swarmtest-")
try:
    b = Board(tmp)
    b.init("protocol test")
    b.add("parser", "You own src/parser.rs.", role="worker")
    b.add("verifier", "Check parser's work.", role="worker")
    b.add("monitor", "Stall monitor.", role="monitor")

    msgs = b.messages()
    check("briefs posted", [m["seq"] for m in msgs], [1, 2, 3])
    check("brief names worker", "--brief" not in msgs[0]["text"], True)

    # a new member starts AT the head, and a brief naming a peer must not wake
    # that peer: monitor was added at #3 and names nobody but must be parked
    check("added member parked at head", b.cursor("monitor"), 3)
    check("existing members stepped over briefs", b.cursor("parser"), 3)
    check("nobody wakes on a peer's brief",
          {n: b.waking_messages(n) for n in ("parser", "verifier", "monitor")},
          {"parser": [], "verifier": [], "monitor": []})

    # Regression: "step over the brief" must only advance members who were
    # CAUGHT UP. A member with pending work must keep it -- the old loop
    # advanced every member behind the brief seq, silently dropping their work.
    b2 = Board(os.path.join(tmp, "stepover"))
    b2.init("step-over test")
    b2.add("w1", "own api")
    b2.set_cursor("w1", b2.head())
    b2.post("coordinator", "@w1 ticket A")
    check("w1 has pending work before the add", [m["seq"] for m in b2.waking_messages("w1")], [2])
    b2.add("w2", "own qa")
    check("adding a member does not drop w1's pending work",
          [m["seq"] for m in b2.waking_messages("w1")], [2])

    # The guard must still FIRE in the case it was written for: a brief that
    # names a caught-up peer must not wake that peer. Asking waking_messages()
    # inside the guard always sees the brief itself, which silently disabled it.
    b3 = Board(os.path.join(tmp, "stepover-named"))
    b3.init("named brief test")
    b3.add("w1", "own api")
    b3.set_cursor("w1", b3.head())
    b3.add("w2", "coordinate with @w1 on the api")
    check("a brief naming a caught-up peer does not wake it",
          b3.waking_messages("w1"), [])
    check("but the peer's cursor did step over the brief", b3.cursor("w1"), b3.head())
    check("the new member is parked at head", b2.cursor("w2"), b2.head())
    check("the new member is not woken by its own brief", b2.waking_messages("w2"), [])

    b.post("parser", "@verifier [done] parser passes.", )
    check("verifier wakes", [m["seq"] for m in b.waking_messages("verifier")], [4])
    check("monitor not woken by peer post", b.waking_messages("monitor"), [])
    check("parser not woken by own post", b.waking_messages("parser"), [])

    b.set_cursor("verifier", b.head())  # verifier answered #4
    b.post("coordinator", "@all new interface in src/api.rs:40")
    got = {n: [m["seq"] for m in b.waking_messages(n)] for n in ("parser", "verifier", "monitor")}
    check("@all wakes everyone", got, {"parser": [5], "verifier": [5], "monitor": [5]})

    for n in ("parser", "verifier", "monitor"):
        b.set_cursor(n, b.head())
    b.kill("verifier")
    b.post("coordinator", "@verifier one more thing")
    check("killed member never wakes", b.waking_messages("verifier"), [])

    # channels: a post in #ui must not wake a parser-only member, but @name must
    b.load()["members"]["parser"]["channels"] = ["parser"]
    r = b.load(); r["members"]["parser"]["channels"] = ["parser"]; b.save(r)
    b.post("coordinator", "ui looks good", channel="ui")
    check("other channel invisible", b.waking_messages("parser"), [])
    b.post("coordinator", "@parser cross-area ask", channel="ui")
    check("@name crosses channels", [m["seq"] for m in b.waking_messages("parser")], [b.head()])

    check("seq is monotonic", [m["seq"] for m in b.messages()], list(range(1, b.head() + 1)))
    check("roster survives reload", Board(tmp).load()["title"], "protocol test")

    print("\nworker env — PYTHONDONTWRITEBYTECODE=1")
    prev_pybc = os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
    try:
        check("_build_worker_env sets PYTHONDONTWRITEBYTECODE=1",
              _build_worker_env().get("PYTHONDONTWRITEBYTECODE"), "1")
        b_env = Board(os.path.join(tmp, "worker-env"))
        b_env.init("worker env test")
        b_env.add("w1", "check bytecode env")
        b_env.post("coordinator", "@w1 run probe")
        mod_dir = os.path.join(tmp, "pymod")
        os.makedirs(mod_dir, exist_ok=True)
        with open(os.path.join(mod_dir, "dummy_mod.py"), "w", encoding="utf-8") as f:
            f.write("VALUE = 42\n")
        probe_script = os.path.join(mod_dir, "probe.py")
        with open(probe_script, "w", encoding="utf-8") as f:
            f.write(
                "import os, dummy_mod\n"
                "print(os.environ.get('PYTHONDONTWRITEBYTECODE'), dummy_mod.VALUE)\n"
            )
        res = run_worker(b_env, "w1", f"{sys.executable} {probe_script}", backend="process")
        check("worker process ran cleanly", res.get("rc"), 0)
        check("worker process sees PYTHONDONTWRITEBYTECODE=1", res.get("stdout"), "1 42")
        check("worker import did not create __pycache__",
              os.path.exists(os.path.join(mod_dir, "__pycache__")), False)
    finally:
        if prev_pybc is not None:
            os.environ["PYTHONDONTWRITEBYTECODE"] = prev_pybc
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print()
if FAILS:
    print(f"{len(FAILS)} FAILURES")
    sys.exit(1)
print("all protocol checks passed")
