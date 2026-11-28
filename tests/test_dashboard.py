#!/usr/bin/env python3
"""Tests for dashboard.py live HTTP + SSE visualizer backend.

Zero inference, isolated HERMES_SWARM_HOME, ephemeral ports:
  - In-process DashboardServer on port 0 for all GET/POST/SSE/security checks
  - Real detached subprocess lifecycle via start_server / server_status / stop_server
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
if REPO not in sys.path:
    sys.path.insert(0, REPO)

# Isolate HERMES_SWARM_HOME before importing shoal modules
TMP = tempfile.mkdtemp(prefix="shoal-dashboard-test-")
SWARM_HOME = os.path.join(TMP, "swarm_home")
os.makedirs(SWARM_HOME, exist_ok=True)
os.environ["HERMES_SWARM_HOME"] = SWARM_HOME

import boost  # noqa: E402
import dashboard  # noqa: E402
import engine  # noqa: E402
import scoping  # noqa: E402
import teamwork  # noqa: E402

FAILS: list[str] = []


def check(label: str, got, want) -> None:
    if got != want:
        FAILS.append(f"{label}: got {got!r} want {want!r}")
        print(f"  FAIL {label}: got {got!r} want {want!r}")
    else:
        print(f"  ok   {label}")


def http_req(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict, bytes]:
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return int(resp.status), dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), dict(exc.headers.items()), exc.read()


def http_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    code, _, raw = http_req(base_url, path, method=method, body=body, headers=headers)
    return code, json.loads(raw.decode("utf-8"))


try:
    # =========================================================================
    # Fixture setup: Board A (Teamwork + Boost + Scoping + Fork + Logs) & Board B (pinned)
    # =========================================================================
    board_a_root = os.path.join(SWARM_HOME, "boards", "alpha-tw")
    board_b_root = os.path.join(TMP, "pinned-board")

    ba = engine.Board(board_a_root)
    ba.init("Alpha Teamwork Board")

    # Scoping session
    sc = scoping.ScopingSession(ba)
    sc.start("Ship dashboard v1")
    sc.answer("required_commands", "python3 tests/test_dashboard.py")
    sc.answer("milestones", "Backend | All routes pass; Frontend | UI renders cleanly")

    # Teamwork with 2 milestones: m1 completed (with summary.md), m2 active
    tw = teamwork.TeamworkBoard(ba)
    tw.init_teamwork(
        goal="Ship dashboard v1",
        spec="# Spec\nBuild zero-dependency dashboard.\n",
        milestones=[
            {"id": "m1", "title": "Backend", "acceptance": "All routes pass"},
            {"id": "m2", "title": "Frontend", "acceptance": "UI renders cleanly"},
        ],
        integrity={"required_commands": ["python3 tests/test_dashboard.py"]},
    )
    tw.start_milestone("m1")
    tw.spawn_milestone_team("m1", [{"name": "coder", "brief": "Implement HTTP routes"}])
    tw.record_gate_verdict("m1", "critic", "pass", "abc1234", summary="clean architecture")
    tw.record_gate_verdict("m1", "challenger", "pass", "abc1234", summary="edge cases ok")
    tw.record_gate_verdict(
        "m1", "auditor", "pass", "abc1234", summary="real tests verified", evidence_log="turn.log"
    )
    m1_done = tw.complete_milestone("m1", "Backend HTTP + SSE landed cleanly.", current_sha="abc1234")
    check("fixture m1 completed", m1_done["completed"], True)

    tw.start_milestone("m2")
    tw.spawn_milestone_team("m2", [{"name": "ui", "brief": "Build dashboard_ui.html"}])

    # Boost run: round 1 broken -> round 2 unbroken
    br = boost.BoostRunner(ba)
    br.start("race-fix", "Eliminate SSE shutdown race", test_cmd="pytest -q", max_rounds=3)
    br.submit_attempt("race-fix", "111aaaa", "First attempt")
    br.record_break_result("race-fix", "broken", "111aaaa", report="Hangs on client disconnect")
    br.submit_attempt("race-fix", "222bbbb", "Added stop_event")
    br.record_break_result("race-fix", "unbroken", "222bbbb", report="All stress probes passed")

    # Extra members: forked member, working member, paused member, logged member
    ba.add("forked-dev", "Continue from sentinel", parent="sentinel", fork="sentinel")
    ba.add("worker-busy", "Currently running turn", parent="orch-m2", model="gpt-5", runner="openai")
    ba.add("worker-paused", "Paused after failures", parent="orch-m2", model="claude-sonnet", runner="anthropic")
    ba.patch_member("worker-busy", state="working", turn_nonce="nonce-123")
    ba.patch_member("worker-paused", state="paused", fail_streak=3, last_fail_kind="quota")

    # Write turn.log for worker-busy
    busy_log = os.path.join(ba.member_dir("worker-busy"), "turn.log")
    with open(busy_log, "w", encoding="utf-8") as f:
        for i in range(1, 16):
            f.write(f"log-line-{i}\n")

    # Symlink escape test fixture inside members/ (malicious member pointing outside board)
    secret_file = os.path.join(TMP, "outside_secret.txt")
    with open(secret_file, "w", encoding="utf-8") as f:
        f.write("TOP_SECRET_DATA\n")

    # Board B: plain /swarm board pinned via extra_roots
    bb = engine.Board(board_b_root)
    bb.init("Pinned Swarm Board")
    bb.add("solo", "Handle standalone task")
    bb.post("coordinator", "@solo start now")

    # =========================================================================
    # Start in-process DashboardServer on ephemeral port 0
    # =========================================================================
    srv = dashboard.create_server(host="127.0.0.1", port=0, extra_roots=[board_b_root])
    srv_port = srv.server_address[1]
    base_url = f"http://127.0.0.1:{srv_port}"
    srv_thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    srv_thread.start()

    try:
        # 1. GET /
        print("GET / — HTML page")
        code, hdrs, raw = http_req(base_url, "/")
        check("GET / returns 200", code, 200)
        check("GET / is text/html", "text/html" in hdrs.get("Content-Type", ""), True)
        check("GET / non-empty html", len(raw) > 20, True)

        # 2. GET /api/boards
        print("GET /api/boards — discovery, pinned root & enrichments")
        code, data = http_json(base_url, "/api/boards")
        check("GET /api/boards 200", code, 200)
        check("default_root prefers pinned extra_root", data["default_root"], bb.root)
        by_root = {b["root"]: b for b in data["boards"]}
        check("both boards listed", sorted(by_root.keys()), sorted([ba.root, bb.root]))

        entry_a = by_root[ba.root]
        check("Board A teamwork_status == active", entry_a["teamwork_status"], "active")
        check("Board A boost_count == 1", entry_a["boost_count"], 1)
        check("Board A working_count == 1", entry_a["working_count"], 1)

        entry_b = by_root[bb.root]
        check("Board B teamwork_status == ''", entry_b["teamwork_status"], "")
        check("Board B boost_count == 0", entry_b["boost_count"], 0)
        check("Board B working_count == 0", entry_b["working_count"], 0)

        # 3. GET /api/board?root=<Board A>
        print("GET /api/board — full snapshot (meta, members, messages, teamwork, boost)")
        qa = urllib.parse.urlencode({"root": ba.root})
        code, snap = http_json(base_url, f"/api/board?{qa}")
        check("GET /api/board A 200", code, 200)
        check("snapshot top-level keys", sorted(snap.keys()), ["boost", "members", "messages", "meta", "teamwork"])

        meta = snap["meta"]
        check("meta.root", meta["root"], ba.root)
        check("meta.key", meta["key"], "alpha-tw")
        check("meta.head > 0", meta["head"] > 0, True)
        ch_map = {c["name"]: c for c in meta["channels"]}
        check("meta.channels includes main, teamwork, m1, m2, boost",
              all(c in ch_map for c in ("main", "teamwork", "m1", "m2", "boost")), True)
        check("meta.idle is dict", isinstance(meta["idle"], dict), True)

        members_map = {m["name"]: m for m in snap["members"]}
        check("worker-busy has_turn_log True", members_map["worker-busy"]["has_turn_log"], True)
        check("worker-busy brief non-empty", "Currently running turn" in members_map["worker-busy"]["brief"], True)
        check("worker-paused has_turn_log False", members_map["worker-paused"]["has_turn_log"], False)
        check("forked-dev has fork_context", len(members_map["forked-dev"]["fork_context"]) > 0, True)
        check("forked-dev forked_from == sentinel", members_map["forked-dev"]["forked_from"], "sentinel")
        check("member has session & attach strings",
              isinstance(members_map["sentinel"]["session"], str)
              and isinstance(members_map["sentinel"]["attach"], str), True)

        check("messages non-empty with required keys",
              len(snap["messages"]) > 0
              and sorted(snap["messages"][0].keys()) == ["agent", "channel", "seq", "text", "ts"], True)

        tw_snap = snap["teamwork"]
        check("teamwork.initialized True", tw_snap["initialized"], True)
        check("teamwork.goal", tw_snap["goal"], "Ship dashboard v1")
        check("teamwork.status", tw_snap["status"], "active")
        check("teamwork.spec loaded", "zero-dependency dashboard" in tw_snap["spec"], True)
        check("teamwork.integrity has required_commands",
              tw_snap["integrity"]["required_commands"], ["python3 tests/test_dashboard.py"])
        check("teamwork.scoping loaded", isinstance(tw_snap["scoping"], dict), True)
        ms_map = {m["id"]: m for m in tw_snap["milestones"]}
        check("m1 status passed", ms_map["m1"]["status"], "passed")
        check("m1 landed_sha", ms_map["m1"]["landed_sha"], "abc1234")
        check("m1 summary_md populated", "Backend HTTP + SSE landed cleanly." in ms_map["m1"]["summary_md"], True)
        check("m1 gate_eval passed", ms_map["m1"]["gate_eval"]["passed"], True)
        check("m2 status active", ms_map["m2"]["status"], "active")

        boost_snap = snap["boost"]
        check("boost has 1 run", len(boost_snap), 1)
        check("boost run_id", boost_snap[0]["run_id"], "race-fix")
        check("boost status ready_to_land", boost_snap[0]["status"], "ready_to_land")
        check("boost 2 rounds", len(boost_snap[0]["rounds"]), 2)
        check("boost round verdicts",
              [r["breaker_verdict"] for r in boost_snap[0]["rounds"]], ["broken", "unbroken"])

        # Board B snapshot (non-teamwork, non-boost)
        qb = urllib.parse.urlencode({"root": bb.root})
        code, snap_b = http_json(base_url, f"/api/board?{qb}")
        check("GET /api/board B 200", code, 200)
        check("Board B teamwork.initialized False", snap_b["teamwork"]["initialized"], False)
        check("Board B boost empty", snap_b["boost"], [])

        # Missing board 404
        q_miss = urllib.parse.urlencode({"root": os.path.join(TMP, "does-not-exist")})
        code, err = http_json(base_url, f"/api/board?{q_miss}")
        check("GET /api/board missing -> 404", code, 404)
        check("GET /api/board missing has error", "error" in err, True)

        # 4. GET /api/member-log + path traversal blocking
        print("GET /api/member-log — tailing & path traversal protection")
        q_log = urllib.parse.urlencode({"root": ba.root, "name": "worker-busy", "lines": "5"})
        code, log_res = http_json(base_url, f"/api/member-log?{q_log}")
        check("member-log valid 200", code, 200)
        check("member-log exists True", log_res["exists"], True)
        check("member-log last 5 lines",
              log_res["content"].strip().splitlines(),
              ["log-line-11", "log-line-12", "log-line-13", "log-line-14", "log-line-15"])

        q_nolog = urllib.parse.urlencode({"root": ba.root, "name": "worker-paused"})
        code, nolog_res = http_json(base_url, f"/api/member-log?{q_nolog}")
        check("member-log missing file -> 200 exists=False", (code, nolog_res["exists"]), (200, False))

        q_unk = urllib.parse.urlencode({"root": ba.root, "name": "ghost-member"})
        code, _ = http_json(base_url, f"/api/member-log?{q_unk}")
        check("member-log unknown member -> 404", code, 404)

        for bad_name in ("../members.json", "../../etc/passwd", "worker-busy/../../x", "..\\secret", ".."):
            q_bad = urllib.parse.urlencode({"root": ba.root, "name": bad_name})
            code, _ = http_json(base_url, f"/api/member-log?{q_bad}")
            check(f"member-log blocks traversal {bad_name!r} -> 403", code, 403)

        # Symlink containment check: even if a roster entry's member dir is a symlink outside board
        ba.add("sym-escape", "test symlink containment")
        sym_dir = ba.member_dir("sym-escape")
        shutil.rmtree(sym_dir)
        os.symlink(TMP, sym_dir)
        q_sym = urllib.parse.urlencode({"root": ba.root, "name": "sym-escape"})
        code, _ = http_json(base_url, f"/api/member-log?{q_sym}")
        check("member-log blocks symlink escape -> 403", code, 403)

        # 5. GET /api/events (SSE initial event + change event)
        print("GET /api/events — SSE stream initial + change update")
        sse_events: list[dict] = []
        sse_ct = [""]
        sse_ready = threading.Event()
        sse_done = threading.Event()

        def _read_sse() -> None:
            req = urllib.request.Request(f"{base_url}/api/events?{qa}", method="GET")
            try:
                with urllib.request.urlopen(req, timeout=8.0) as resp:
                    sse_ct[0] = resp.headers.get("Content-Type", "")
                    cur_event = ""
                    for raw_line in resp:
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if line.startswith("event:"):
                            cur_event = line.split(":", 1)[1].strip()
                        elif line.startswith("data:"):
                            payload = json.loads(line.split(":", 1)[1].strip())
                            sse_events.append({"event": cur_event, "data": payload})
                            if len(sse_events) == 1:
                                sse_ready.set()
                            if len(sse_events) >= 2:
                                sse_done.set()
                                break
            except Exception as exc:
                sse_events.append({"error": str(exc)})
                sse_ready.set()
                sse_done.set()

        t_sse = threading.Thread(target=_read_sse, daemon=True)
        t_sse.start()
        check("SSE initial event received", sse_ready.wait(timeout=3.0), True)
        check("SSE Content-Type is text/event-stream", "text/event-stream" in sse_ct[0], True)
        check("SSE first event is update with fingerprint",
              len(sse_events) >= 1
              and sse_events[0].get("event") == "update"
              and bool(sse_events[0].get("data", {}).get("fingerprint")), True)

        # Trigger board change and confirm second SSE event arrives with a new fingerprint
        ba.post("coordinator", "trigger SSE update")
        check("SSE change event received", sse_done.wait(timeout=4.0), True)
        check("SSE fingerprint changed on board write",
              len(sse_events) >= 2
              and sse_events[1]["data"]["fingerprint"] != sse_events[0]["data"]["fingerprint"], True)
        t_sse.join(timeout=2.0)

        # 6. POST /api/post, /api/model, /api/reconcile + Origin CSRF 403 checks
        print("POST endpoints — mutations & localhost Origin enforcement")
        head_before = ba.head()
        code, res = http_json(
            base_url, "/api/post", method="POST",
            body={"root": ba.root, "text": "hello from dashboard", "channel": "main", "as_agent": "coordinator"},
            headers={"Origin": f"http://127.0.0.1:{srv_port}"},
        )
        check("POST /api/post 200", code, 200)
        check("POST /api/post incremented head", res["seq"], head_before + 1)
        check("POST /api/post persisted", ba.head(), head_before + 1)

        code, _ = http_json(
            base_url, "/api/post", method="POST",
            body={"root": ba.root, "text": "   ", "channel": "main"},
        )
        check("POST /api/post empty text -> 400", code, 400)

        # Non-loopback Origin must be rejected with 403
        head_guard = ba.head()
        for bad_origin in ("https://evil.example", "http://192.168.1.9:8765", "null"):
            code, err = http_json(
                base_url, "/api/post", method="POST",
                body={"root": ba.root, "text": "csrf attempt"},
                headers={"Origin": bad_origin},
            )
            check(f"POST /api/post rejects Origin {bad_origin!r} -> 403", code, 403)
        check("CSRF rejected posts did not mutate board", ba.head(), head_guard)

        # Localhost Origin accepted
        code, _ = http_json(
            base_url, "/api/post", method="POST",
            body={"root": ba.root, "text": "localhost ok", "channel": "teamwork"},
            headers={"Origin": f"http://localhost:{srv_port}"},
        )
        check("POST /api/post allows localhost Origin -> 200", code, 200)

        # POST /api/model
        code, _ = http_json(
            base_url, "/api/model", method="POST",
            body={"root": ba.root, "name": "worker-busy", "model": "claude-opus"},
            headers={"Origin": "https://attacker.tld"},
        )
        check("POST /api/model rejects evil Origin -> 403", code, 403)

        code, err = http_json(
            base_url, "/api/model", method="POST",
            body={"root": ba.root, "name": "worker-busy", "model": "claude-opus"},
        )
        check("POST /api/model refuses working member -> 400", code, 400)

        code, mod_res = http_json(
            base_url, "/api/model", method="POST",
            body={"root": ba.root, "name": "forked-dev", "model": "claude-opus-4", "runner": "anthropic"},
        )
        check("POST /api/model parked member -> 200", code, 200)
        check("POST /api/model updated model/runner",
              (mod_res["model"], mod_res["runner"]), ("claude-opus-4", "anthropic"))
        check("POST /api/model persisted",
              ba.load()["members"]["forked-dev"]["model"], "claude-opus-4")

        code, _ = http_json(
            base_url, "/api/model", method="POST",
            body={"root": ba.root, "name": "nonexistent", "model": "x"},
        )
        check("POST /api/model unknown member -> 404", code, 404)

        # POST /api/reconcile
        code, _ = http_json(
            base_url, "/api/reconcile", method="POST",
            body={"root": ba.root, "name": "worker-paused"},
            headers={"Origin": "http://evil.local"},
        )
        check("POST /api/reconcile rejects evil Origin -> 403", code, 403)

        code, rec_p = http_json(
            base_url, "/api/reconcile", method="POST",
            body={"root": ba.root, "name": "worker-paused"},
        )
        check("POST /api/reconcile paused -> 200", code, 200)
        check("POST /api/reconcile paused reconciled", (rec_p["reconciled"], rec_p["was"]), (True, "paused"))
        check("worker-paused now waiting", ba.load()["members"]["worker-paused"]["state"], "waiting")

        code, rec_w = http_json(
            base_url, "/api/reconcile", method="POST",
            body={"root": ba.root, "name": "worker-busy", "advance": True, "force": True},
        )
        check("POST /api/reconcile working -> 200", code, 200)
        check("POST /api/reconcile working reconciled & advanced",
              (rec_w["reconciled"], rec_w["advanced_to"]), (True, ba.head()))
        check("worker-busy now waiting", ba.load()["members"]["worker-busy"]["state"], "waiting")

        code, rec_idle = http_json(
            base_url, "/api/reconcile", method="POST",
            body={"root": ba.root, "name": "worker-busy"},
        )
        check("POST /api/reconcile waiting -> reconciled=False", (code, rec_idle["reconciled"]), (200, False))

        code, _ = http_json(
            base_url, "/api/reconcile", method="POST",
            body={"root": ba.root, "name": "no-such-worker"},
        )
        check("POST /api/reconcile unknown member -> 404", code, 404)

    finally:
        srv.shutdown()
        srv.server_close()
        srv_thread.join(timeout=3.0)

    # =========================================================================
    # 7. Real subprocess lifecycle: start_server / server_status / stop_server
    # =========================================================================
    print("Lifecycle helpers — real detached subprocess on ephemeral port")
    st0 = dashboard.server_status()
    check("initial server_status running=False", st0["running"], False)

    started = dashboard.start_server(host="127.0.0.1", port=0, extra_roots=[board_b_root])
    try:
        check("start_server running=True", started["running"], True)
        check("start_server reused=False", started["reused"], False)
        check("start_server pid > 0", isinstance(started["pid"], int) and started["pid"] > 0, True)
        check("start_server url starts with http://127.0.0.1:",
              started["url"].startswith("http://127.0.0.1:"), True)

        st1 = dashboard.server_status()
        check("server_status running=True", st1["running"], True)
        check("server_status matches pid & url",
              (st1["pid"], st1["url"]), (started["pid"], started["url"]))

        # Verify live subprocess serves /api/boards with pinned board
        code, sub_boards = http_json(started["url"], "/api/boards")
        check("subprocess GET /api/boards 200", code, 200)
        check("subprocess default_root is pinned board", sub_boards["default_root"], bb.root)

        # Calling start_server again on same port reuses live instance
        reused = dashboard.start_server(host="127.0.0.1", port=st1["port"])
        check("second start_server reused=True", reused["reused"], True)
        check("second start_server same pid", reused["pid"], started["pid"])
    finally:
        stopped = dashboard.stop_server()

    check("stop_server stopped=True", stopped["stopped"], True)
    check("stop_server returned pid", stopped["pid"], started["pid"])
    check("dashboard.json cleaned up", os.path.exists(os.path.join(SWARM_HOME, "dashboard.json")), False)
    check("server_status after stop running=False", dashboard.server_status()["running"], False)

    stopped_again = dashboard.stop_server()
    check("second stop_server idempotent stopped=False", stopped_again["stopped"], False)

finally:
    try:
        dashboard.stop_server()
    except Exception:
        pass
    shutil.rmtree(TMP, ignore_errors=True)

if FAILS:
    print(f"\nFAIL ({len(FAILS)} failure(s)):")
    for f in FAILS:
        print(f"  - {f}")
    raise SystemExit(1)

print("\nALL DASHBOARD TESTS PASSED")
