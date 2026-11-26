#!/usr/bin/env python3
"""Channels + narrator semantics. No inference.

Covers the rules from upstream `native_swarm/SKILL.md` Channels/Addressing and
`swarm_narrator/SKILL.md`.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SWARM = os.path.join(HERE, "swarm.py")
sys.path.insert(0, HERE)
from swarm import Board, fmt_board  # noqa: E402

FAILS = []


def check(label, got, want):
    if got != want:
        FAILS.append(label)
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


def run(*args):
    return subprocess.run([sys.executable, SWARM, *args], capture_output=True, text=True)


print("channels — create, validate, assign")
tmp = tempfile.mkdtemp(prefix="swarmch-")
try:
    b = Board(tmp); b.init("channel test")
    check("bad channel rejected", run("channel", "--root", tmp, "create", "--channel", "Parser").returncode != 0, True)
    check("reserved channel rejected",
          run("channel", "--root", tmp, "create", "--channel", "main").returncode != 0, True)
    r = run("channel", "--root", tmp, "create", "--channel", "parser", "--topic", "lexer and parser")
    check("channel created", json.loads(r.stdout)["created"], True)
    check("channel is idempotent", json.loads(run("channel", "--root", tmp, "create",
                                                  "--channel", "parser").stdout)["created"], False)
    check("channel recorded", list(b.channels()), ["parser"])

    # assigning a worker to an undeclared channel must fail
    r = run("add", "--root", tmp, "--name", "p1", "--brief", "parse things", "--channels", "nope")
    check("unknown channel on add rejected", r.returncode != 0, True)

    b.create_channel("ui", "interface work")
    b.add("p1", "parse things", channels=["parser"])
    b.add("u1", "build ui", channels=["ui"])
    b.add("reader", "read everything")
    roster = b.load()["members"]
    check("channels recorded per member",
          {n: m["channels"] for n, m in roster.items()},
          {"p1": ["parser"], "u1": ["ui"], "reader": []})
    check("brief posted in first channel",
          [m.get("channel") for m in b.messages() if m["agent"] == "coordinator"][0], "parser")

    print("channels — visibility and addressing")
    # a post in #parser is invisible to a worker not subscribed to it
    b.post("coordinator", "area chatter about tokens", channel="parser")
    check("unsubscribed sees nothing", b.waking_messages("u1"), [])
    check("main is always visible", b.waking_messages("reader"), [])
    b.post("coordinator", "@all standup", channel="main")
    check("main @all wakes everyone regardless of channel",
          [len(b.waking_messages(n)) > 0 for n in ("p1", "u1", "reader")], [True, True, True])

    # @name crosses channels; @#chan only within them
    for n in ("p1", "u1", "reader"):
        b.set_cursor(n, b.head())
    seq0 = b.head()
    b.post("coordinator", "@u1 please look", channel="parser")
    check("@name crosses channels", [m["seq"] for m in b.waking_messages("u1")], [seq0 + 1])
    b.set_cursor("p1", b.head()); b.set_cursor("reader", b.head())
    seq1 = b.head()
    b.post("coordinator", "@#parser is the AST stable?", channel="main")
    check("@#parser wakes subscribers", [m["seq"] for m in b.waking_messages("p1")], [seq1 + 1])
    check("@#parser skips non-subscribers", b.waking_messages("reader"), [])

    print("channels — subscribe / unsubscribe / archive")
    b.set_channels("u1", ["parser"], op="subscribe")
    b.set_cursor("u1", b.head())
    b.patch_member("u1", wake_mode="all")
    seq2 = b.head()
    b.post("coordinator", "tokens look fine", channel="parser")
    check("after subscribe sees new channel posts (wake_mode:all)",
          [m["seq"] for m in b.waking_messages("u1")], [seq2 + 1])
    b.patch_member("u1", wake_mode="mentions")
    b.set_channels("u1", ["parser"], op="unsubscribe")
    b.set_cursor("u1", b.head())
    seq3 = b.head()
    b.post("coordinator", "later chatter", channel="parser")
    check("after unsubscribe blind again", b.waking_messages("u1"), [])
    check("history still readable", any(m["text"] == "later chatter"
                                        for m in b.messages() if m.get("channel") == "parser"), True)
    b.archive_channel("ui")
    r = run("add", "--root", tmp, "--name", "u2", "--brief", "x", "--channels", "ui")
    check("archived channel rejects new members", r.returncode != 0, True)
    for n in ("p1", "u1", "reader"):
        b.set_cursor(n, b.head())
    run("post", "--root", tmp, "--as", "coordinator", "--text", "@#ui anyone?", "--channel", "main")
    check("archived channel call reaches nobody",
          [b.waking_messages(n) for n in ("p1", "u1", "reader")], [[], [], []])

    print("channels — wake_mode:all must not wake on a peer's [done]")
    b.create_channel("shared", "shared area")
    b.add("w1", "work one", channels=["shared"], wake_mode="all")
    b.add("w2", "work two", channels=["shared"], wake_mode="all")
    for n in ("w1", "w2"):
        b.set_cursor(n, b.head())
    b.post("w1", "@w2 [done] my piece", channel="shared")
    check("addressed peer wakes only the peer",
          [[m["agent"] for m in b.waking_messages(n)] for n in ("w1", "w2")],
          [[], ["w1"]])
    # an unaddressed post wakes both -- that is the point of wake_mode:all
    b.set_cursor("w1", b.head()); b.set_cursor("w2", b.head())
    b.post("coordinator", "area standup", channel="shared")
    check("unaddressed post wakes every all-mode member",
          [bool(b.waking_messages(n)) for n in ("w1", "w2")], [True, True])
    # @all wakes all-mode members too
    b.set_cursor("w1", b.head()); b.set_cursor("w2", b.head())
    b.post("coordinator", "@all rule change", channel="shared")
    check("@all wakes all-mode members",
          [bool(b.waking_messages(n)) for n in ("w1", "w2")], [True, True])

    print("channels — @all is scoped to the channel the post was made in")
    # `@name` is a deliberate call, so it crosses channels. `@all` is not: it
    # addresses whoever can READ the post. A broadcast that woke members outside
    # the post's channel hands them work they cannot see.
    b.create_channel("north", "north work")
    b.create_channel("south", "south work")
    b.add("nor", "north brief", channels=["north"])
    b.add("sou", "south brief", channels=["south"])
    for n in ("nor", "sou"):
        b.set_cursor(n, b.head())
    in_north = b.post("coordinator", "@all north only", channel="north")
    check("@all in a channel does not reach another channel's member",
          [[m["seq"] for m in b.waking_messages(n)] for n in ("nor", "sou")],
          [[in_north["seq"]], []])
    for n in ("nor", "sou"):
        b.set_cursor(n, b.head())
    in_south = b.post("coordinator", "@all south only", channel="south")
    check("@all scoping holds in both directions",
          [[m["seq"] for m in b.waking_messages(n)] for n in ("nor", "sou")],
          [[], [in_south["seq"]]])
    for n in ("nor", "sou"):
        b.set_cursor(n, b.head())
    in_main = b.post("coordinator", "@all everyone", channel="main")
    check("@all in main still reaches everyone",
          [[m["seq"] for m in b.waking_messages(n)] for n in ("nor", "sou")],
          [[in_main["seq"]], [in_main["seq"]]])
    for n in ("nor", "sou"):
        b.set_cursor(n, b.head())
    from_south = b.post("coordinator", "@nor come here", channel="south")
    check("@name still crosses channels",
          [[m["seq"] for m in b.waking_messages(n)] for n in ("nor", "sou")],
          [[from_south["seq"]], []])

    print("channels — wake_mode:all for area workers")
    b.create_channel("area", "area work")
    b.add("areaworker", "watch the area", channels=["area"], wake_mode="all")
    b.set_cursor("areaworker", b.head())
    b.post("p1", "unaddressed area chatter", channel="area")
    check("wake_mode:all wakes on unaddressed area post",
          [m["text"] for m in b.waking_messages("areaworker")], ["unaddressed area chatter"])
    b.set_cursor("areaworker", b.head())
    b.post("p1", "unaddressed parser chatter", channel="parser")
    check("wake_mode:all is still scoped to its own channels",
          b.waking_messages("areaworker"), [])
    b.set_cursor("reader", b.head())
    b.post("p1", "unaddressed area chatter 2", channel="area")
    check("mentions mode ignores unaddressed area post",
          b.waking_messages("reader"), [])

    r = run("post", "--root", tmp, "--as", "coordinator", "--text", "@#main hello")
    check("@#main refused at post time", r.returncode != 0, True)
    check("@#main error says use @all", "@all" in (r.stdout + r.stderr), True)

    print("narrator — cannot post, even by accident")
    b.add("narrator", "keep the overview current", role="narrator")
    r = run("post", "--root", tmp, "--as", "narrator", "--text", "I should not be here")
    check("narrator post refused structurally", r.returncode != 0, True)
    before_len = len(b.messages())
    try:
        b.post("narrator", "direct call")
        check("narrator post refused in-process", False, True)
    except SystemExit:
        check("narrator post refused in-process", True, True)
    check("board unchanged by refused narrator posts", len(b.messages()), before_len)

    print("narrator — sees everything, never posts")
    nm = b.load()["members"]["narrator"]
    check("narrator role recorded", nm["role"], "narrator")
    curly = b.cursor("narrator")
    b.post("p1", "secret parser detail", channel="parser")
    b.post("u1", "secret shared detail", channel="shared")
    b.post("reader", "main note", channel="main")
    inbox = b.narrator_inbox()
    texts = [m["text"] for m in inbox]
    check("narrator sees every channel",
          ["secret parser detail" in texts, "secret shared detail" in texts, "main note" in texts],
          [True, True, True])
    check("narrator inbox is unread only", all(m["seq"] > curly for m in inbox), True)
    check("narrator ignores @addressing", b.ready("narrator"), True)

    # a worker's post must never wake a *different* channel's worker
    b.set_cursor("reader", b.head())
    seqx = b.head()
    b.post("p1", "@reader hidden cross-channel ask", channel="parser")
    check("@name still crosses into a quiet worker",
          [m["seq"] for m in b.waking_messages("reader")], [seqx + 1])

    print("narrator — prompt forbids posting and names the view file")
    import swarm as sw
    inbox2 = b.narrator_inbox()
    prompt = sw.build_prompt(b, "narrator", inbox2, b.load())
    check("prompt says never post", "NEVER post to the board" in prompt, True)
    check("prompt names view.json", sw.view_path(b) in prompt, True)
    check("prompt carries unseen posts", "secret parser detail" in prompt, True)
    check("prompt forbids doing work", "never do the work" in prompt, True)

    # ordinary workers must NOT get the narrator rules
    b.add("plain", "just work")
    wp = sw.build_prompt(b, "plain", b.waking_messages("plain"), b.load())
    check("worker prompt has no narrator rules", "NEVER post to the board" in wp, False)

    print("narrator — view rendering")
    vp = sw.view_path(b)
    os.makedirs(os.path.dirname(vp), exist_ok=True)
    with open(vp, "w") as f:
        json.dump({"version": 1, "as_of_seq": b.head(),
                   "updated_at": "2026-11-17T00:00:00Z",
                   "goal": {"title": "Test the swarm", "line": "Channels done"},
                   "threads": [{"id": "t-a", "title": "Channels", "now": "Verified"}],
                   "attention": [{"id": "att-a", "kind": "decision",
                                  "severity": "high", "title": "Pick a lane"}]}, f)
    r = run("narrator", "--root", tmp)
    check("narrator summary renders", "Test the swarm" in r.stdout, True)
    check("narrator lists threads", "Channels: Verified" in r.stdout, True)
    check("narrator lists attention", "Pick a lane" in r.stdout, True)
    check("--raw dumps json", '"as_of_seq"' in run("narrator", "--root", tmp, "--raw").stdout, True)

    print("channels — server-side default post channel")
    b.create_channel("only", "single area")
    b.add("solo1", "work", channels=["only"])
    seqd = b.post("solo1", "no --channel given").get("channel")
    check("worker post defaults to its first channel", seqd, "only")
    seqc = b.post("coordinator", "coordinator post").get("channel")
    check("coordinator post still defaults to main", seqc, None)
    b.post("reader", "reader has no channels")
    check("member with no channels posts to main",
          [m.get("channel") for m in b.messages() if m["agent"] == "reader"][-1], None)

    print("narrator — debounce and slot ordering")
    import swarm as sw
    r = run("tick", "--root", tmp, "--max", "99", "--dry-run", "--cmd", "noop")
    names = [x["name"] for x in json.loads(r.stdout)]
    check("dry-run never mutates member state",
          [b.load()["members"][n]["state"] for n in names if n in b.load()["members"]],
          ["waiting"] * len([n for n in names if n in b.load()["members"]]))

    print("wake_mode: all — circuit breaker")
    b2 = Board(os.path.join(tmp, "cb")); b2.init("breaker")
    b2.create_channel("room", "room")
    b2.add("amb", "work", channels=["room"], wake_mode="all")
    stub = os.path.join(HERE, "stub_worker.sh")
    cmd = f"bash {stub} --name {{name}} --prompt {{prompt}} --root {{root}} --mode star"
    demoted = False
    for i in range(sw.ALL_WAKE_LIMIT + 2):
        b2.post("coordinator", f"ambient chatter {i}", channel="room")
        b2.post("amb", f"ack {i}", channel="room")   # park again with a post
        run("tick", "--root", b2.root, "--max", "1", "--cmd", cmd)
        if b2.load()["members"]["amb"].get("wake_mode") == "mentions":
            demoted = True
            break
    check("ambient wakes demote a member to mentions", demoted, True)
    b2.set_cursor("amb", b2.head())
    b2.post("coordinator", "@amb real work", channel="room")
    check("demoted member still wakes on a direct mention", bool(b2.waking_messages("amb")), True)

    print("channels — pending calls across membership changes")
    subscribed = Board(os.path.join(tmp, "pending-subscribe"))
    subscribed.init("pending subscribe")
    subscribed.create_channel("alpha")
    subscribed.add("worker", "work")
    subscribed.set_cursor("worker", subscribed.head())
    direct = subscribed.post("coordinator", "@worker pending direct call")
    check("direct call pending before subscribe",
          [m["seq"] for m in subscribed.waking_messages("worker")], [direct["seq"]])
    subscribed.set_channels("worker", ["alpha"], op="subscribe")
    check("subscribe preserves pending direct call",
          [m["seq"] for m in subscribed.waking_messages("worker")], [direct["seq"]])

    archived = Board(os.path.join(tmp, "pending-archive"))
    archived.init("pending archive")
    archived.create_channel("alpha")
    archived.add("worker", "work", channels=["alpha"])
    archived.set_cursor("worker", archived.head())
    called = archived.post("coordinator", "@#alpha pending channel call")
    check("channel call pending before archive",
          [m["seq"] for m in archived.waking_messages("worker")], [called["seq"]])
    archived.archive_channel("alpha")
    check("archive preserves earlier pending channel call",
          [m["seq"] for m in archived.waking_messages("worker")], [called["seq"]])

    fresh = Board(os.path.join(tmp, "no-backfill"))
    fresh.init("no backfill")
    fresh.create_channel("alpha")
    fresh.add("worker", "work")
    fresh.set_cursor("worker", fresh.head())
    fresh.post("coordinator", "@#alpha old call", channel="alpha")
    fresh.set_channels("worker", ["alpha"], op="subscribe")
    check("subscribe does not backfill old channel calls",
          fresh.waking_messages("worker"), [])

    retained = Board(os.path.join(tmp, "pending-unsubscribe"))
    retained.init("pending unsubscribe")
    retained.create_channel("alpha")
    retained.add("worker", "work", channels=["alpha"])
    retained.set_cursor("worker", retained.head())
    prior = retained.post("coordinator", "@#alpha work before unsubscribe")
    retained.set_channels("worker", ["alpha"], op="unsubscribe")
    check("unsubscribe preserves earlier pending channel call",
          [m["seq"] for m in retained.waking_messages("worker")], [prior["seq"]])
    check("read keeps pre-unsubscribe channel history",
          "work before unsubscribe" in run("read", "--root", retained.root,
                                           "--as", "worker").stdout, True)
    check("read does not backfill pre-subscribe channel history",
          "old call" in run("read", "--root", fresh.root,
                            "--as", "worker").stdout, False)

    cross = Board(os.path.join(tmp, "cross-channel-call"))
    cross.init("cross-channel call")
    cross.create_channel("alpha")
    cross.create_channel("beta")
    cross.add("worker", "work", channels=["alpha"])
    cross.set_cursor("worker", cross.head())
    from_beta = cross.post("coordinator", "@#alpha work from beta", channel="beta")
    check("channel call crosses source channel",
          [m["seq"] for m in cross.waking_messages("worker")], [from_beta["seq"]])

    controls = Board(os.path.join(tmp, "silent-controls"))
    controls.init("silent controls")
    controls.create_channel("alpha")
    controls.add("worker", "work")
    controls.add("narrator", "observe", role="narrator")
    controls.set_cursor("worker", controls.head())
    controls.set_cursor("narrator", controls.head())
    before_control = controls.head()
    controls.set_channels("worker", ["alpha"], op="subscribe")
    check("subscribe appends sequenced control", controls.head(), before_control + 1)
    check("subscribe control does not wake worker", controls.waking_messages("worker"), [])
    check("subscribe control does not wake narrator", controls.narrator_inbox(), [])

    print("channels — list")
    out = run("channel", "--root", tmp, "list").stdout
    check("list shows parser subscribers", "parser" in out and "p1" in out, True)
    check("list shows archived", "archived" in out, True)

    print("channels — what wakes a member is what the board marks for it")
    # Found by a live worker (#11): waking_messages() returned a @#channel call
    # while fmt_board() rendered it unmarked, so `read --as` lied about what
    # would wake that member.
    mroot = tempfile.mkdtemp(prefix="marker-")
    try:
        mb = Board(mroot)
        mb.init("marker")
        mb.create_channel("build", "build chatter")
        mb.add("w", "own it", channels=["build"])
        mb.set_cursor("w", mb.head())
        mb.post("coordinator", "@#build channel call")
        waking = [m["seq"] for m in mb.waking_messages("w")]
        subs = mb.load()["members"]["w"]["channels"]
        rendered = fmt_board(mb.messages(), "w", subs)
        marked = [ln for ln in rendered.splitlines() if ln.lstrip().startswith(">")]
        check("the channel call wakes the subscriber", waking, [3])
        check("and the board marks that same post for it",
              any("#  3" in ln for ln in marked), True)
        # A non-subscriber must be neither woken nor marked.
        mb.add("other", "own nothing", channels=[])
        mb.set_cursor("other", mb.head())
        osubs = mb.load()["members"]["other"]["channels"]
        orendered = fmt_board(mb.messages(), "other", osubs)
        omarked = [ln for ln in orendered.splitlines() if ln.lstrip().startswith(">")]
        check("a non-subscriber is not woken by the channel call",
              mb.waking_messages("other"), [])
        check("and not marked either",
              any("#  3" in ln for ln in omarked), False)

        # The mirror case: a call made WHILE subscribed must stay marked after
        # the member leaves the channel, because it is still pending for it.
        # Marking from current subscriptions dropped that marker and made
        # `read --as` contradict `pending` (found by the api worker).
        mb.set_channels("w", ["build"], op="unsubscribe")
        still = [m["seq"] for m in mb.waking_messages("w")]
        check("a call made while subscribed is still pending after leaving",
              still, [3])
        rendered = run("read", "--root", mroot, "--as", "w")
        # The `--channel '*'` page shows every post, but its markers must still
        # be decided per-post. It used to skip the view map entirely and mark
        # from current subscriptions (found by the qa worker).
        star = run("read", "--root", mroot, "--as", "w", "--channel", "*")
        check("the star page still marks a call made while subscribed",
              any(ln.lstrip().startswith(">") and "#  3" in ln
                  for ln in star.stdout.splitlines()), True)
        check("and the star page shows it at all",
              any("#  3" in ln for ln in star.stdout.splitlines()), True)
        check("and read still marks it",
              any(ln.lstrip().startswith(">") and "#  3" in ln
                  for ln in rendered.stdout.splitlines()), True)

        # The phantom direction on the same page: a call made while the member is
        # UNSUBSCRIBED is invisible to it, so the star page has no view entry for
        # that post and fell back to current subscriptions, marking a call that
        # wakes nobody. Markers must come from the subscriptions at the post, for
        # every post the page shows (found by the qa worker, #14).
        mb.set_cursor("w", mb.head())          # consume the earlier pending call
        gap = mb.post("coordinator", "@#build call made while unsubscribed", channel="build")
        mb.set_channels("w", ["build"], op="subscribe")   # rejoin after the gap call
        check("a call made while unsubscribed does not wake on resubscribe",
              [m["seq"] for m in mb.waking_messages("w")], [])
        star = run("read", "--root", mroot, "--as", "w", "--channel", "*")
        check("the star page still shows the gap call",
              any(f"#{gap['seq']:>3}" in ln for ln in star.stdout.splitlines()), True)
        check("and does not mark it",
              any(ln.lstrip().startswith(">") and f"#{gap['seq']:>3}" in ln
                  for ln in star.stdout.splitlines()), False)
    finally:
        shutil.rmtree(mroot, ignore_errors=True)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print()
if FAILS:
    print(f"{len(FAILS)} FAILURES: {FAILS}")
    sys.exit(1)
print("all channel/narrator checks passed")
