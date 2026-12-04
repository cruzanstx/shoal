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

    # Extra members: forked member, working member, paused member, warm-session member, logged member
    ba.add("forked-dev", "Continue from sentinel", parent="sentinel", fork="sentinel")
    ba.add("worker-busy", "Currently running turn", parent="orch-m2", model="gpt-5", runner="openai", resume=True)
    ba.add("worker-paused", "Paused after failures", parent="orch-m2", model="claude-sonnet", runner="anthropic", resume=True)
    ba.add("worker-warm", "Warm session worker", parent="orch-m2", resume=True)
    ba.patch_member("worker-busy", state="working", turn_nonce="nonce-123", last_session_id="sess-busy-001")
    ba.patch_member("worker-paused", state="paused", fail_streak=3, last_fail_kind="quota", last_session_id="sess-paused-002")
    ba.patch_member("worker-warm", last_session_id="sess-warm-003")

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
        check("forked-dev resume=False & last_session_id=''",
              (members_map["forked-dev"]["resume"], members_map["forked-dev"]["last_session_id"]),
              (False, ""))
        check("worker-warm resume=True & last_session_id populated",
              (members_map["worker-warm"]["resume"], members_map["worker-warm"]["last_session_id"]),
              (True, "sess-warm-003"))
        check("worker-busy resume=True & last_session_id populated",
              (members_map["worker-busy"]["resume"], members_map["worker-busy"]["last_session_id"]),
              (True, "sess-busy-001"))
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
            body={"root": ba.root, "name": "worker-paused", "reset_session": True},
        )
        check("POST /api/reconcile paused -> 200", code, 200)
        check("POST /api/reconcile paused reconciled", (rec_p["reconciled"], rec_p["was"]), (True, "paused"))
        check("POST /api/reconcile paused reset_session",
              (rec_p.get("session_reset"), rec_p.get("previous_session_id")),
              (True, "sess-paused-002"))
        check("worker-paused now waiting & session cleared",
              (ba.load()["members"]["worker-paused"]["state"], ba.load()["members"]["worker-paused"]["last_session_id"]),
              ("waiting", ""))

        code, rec_w = http_json(
            base_url, "/api/reconcile", method="POST",
            body={"root": ba.root, "name": "worker-busy", "advance": True, "force": True, "reset_session": True},
        )
        check("POST /api/reconcile working -> 200", code, 200)
        check("POST /api/reconcile working reconciled & advanced",
              (rec_w["reconciled"], rec_w["advanced_to"]), (True, ba.head()))
        check("POST /api/reconcile working reset_session",
              (rec_w.get("session_reset"), rec_w.get("previous_session_id")),
              (True, "sess-busy-001"))
        check("worker-busy now waiting & session cleared",
              (ba.load()["members"]["worker-busy"]["state"], ba.load()["members"]["worker-busy"]["last_session_id"]),
              ("waiting", ""))

        code, rec_idle = http_json(
            base_url, "/api/reconcile", method="POST",
            body={"root": ba.root, "name": "worker-busy"},
        )
        check("POST /api/reconcile waiting -> reconciled=False", (code, rec_idle["reconciled"]), (200, False))

        # POST /api/reconcile with reset_session=True on a parked (waiting) warm-session member
        code, rec_warm_csrf = http_json(
            base_url, "/api/reconcile", method="POST",
            body={"root": ba.root, "name": "worker-warm", "reset_session": True},
            headers={"Origin": "https://evil.example"},
        )
        check("POST /api/reconcile reset_session rejects evil Origin -> 403", code, 403)
        check("CSRF rejected reset_session preserved last_session_id",
              ba.load()["members"]["worker-warm"]["last_session_id"], "sess-warm-003")

        code, rec_warm = http_json(
            base_url, "/api/reconcile", method="POST",
            body={"root": ba.root, "name": "worker-warm", "reset_session": True},
        )
        check("POST /api/reconcile waiting+reset_session -> 200", code, 200)
        check("POST /api/reconcile waiting+reset_session payload",
              (rec_warm["reconciled"], rec_warm["session_reset"], rec_warm["previous_session_id"]),
              (False, True, "sess-warm-003"))
        check("worker-warm last_session_id cleared",
              ba.load()["members"]["worker-warm"]["last_session_id"], "")

        code, _ = http_json(
            base_url, "/api/reconcile", method="POST",
            body={"root": ba.root, "name": "no-such-worker"},
        )
        check("POST /api/reconcile unknown member -> 404", code, 404)

        # POST /api/reset-session (dedicated warm-session reset without reconciling)
        ba.patch_member(
            "worker-paused",
            state="paused",
            fail_streak=3,
            fail_at=1700000000,
            fail_seq=42,
            retry_after=1700000600,
            last_fail_kind="quota",
            last_session_id="sess-paused",
        )
        paused_cursor_before = ba.cursor("worker-paused")

        code, _ = http_json(
            base_url, "/api/reset-session", method="POST",
            body={"root": ba.root, "name": "worker-paused"},
            headers={"Origin": "https://evil.example"},
        )
        check("POST /api/reset-session rejects evil Origin -> 403", code, 403)
        check("CSRF rejected /api/reset-session preserved last_session_id",
              ba.load()["members"]["worker-paused"]["last_session_id"], "sess-paused")

        code, rs_paused = http_json(
            base_url, "/api/reset-session", method="POST",
            body={"root": ba.root, "name": "worker-paused"},
        )
        check("POST /api/reset-session quota-paused -> 200", code, 200)
        check("POST /api/reset-session quota-paused payload",
              (rs_paused.get("ok"), rs_paused.get("name"), rs_paused.get("state"),
               rs_paused.get("session_reset"), rs_paused.get("previous_session_id")),
              (True, "worker-paused", "paused", True, "sess-paused"))
        m_paused_after = ba.load()["members"]["worker-paused"]
        check("POST /api/reset-session cleared last_session_id", m_paused_after["last_session_id"], "")
        check("POST /api/reset-session preserved paused state & quota metadata",
              (m_paused_after["state"], m_paused_after["fail_streak"],
               m_paused_after["fail_at"], m_paused_after["fail_seq"],
               m_paused_after["retry_after"], m_paused_after["last_fail_kind"],
               ba.cursor("worker-paused")),
              ("paused", 3, 1700000000, 42, 1700000600, "quota", paused_cursor_before))

        ba.patch_member("worker-busy", state="working", last_session_id="sess-working-99")
        code, rs_busy_err = http_json(
            base_url, "/api/reset-session", method="POST",
            body={"root": ba.root, "name": "worker-busy"},
        )
        check("POST /api/reset-session refuses working without force -> 409", code, 409)
        check("POST /api/reset-session working error has error key", "error" in rs_busy_err, True)
        check("POST /api/reset-session working without force preserved session & state",
              (ba.load()["members"]["worker-busy"]["state"],
               ba.load()["members"]["worker-busy"]["last_session_id"]),
              ("working", "sess-working-99"))

        code, rs_busy_force = http_json(
            base_url, "/api/reset-session", method="POST",
            body={"root": ba.root, "name": "worker-busy", "force": True},
        )
        check("POST /api/reset-session working with force=True -> 200", code, 200)
        check("POST /api/reset-session working force payload",
              (rs_busy_force.get("ok"), rs_busy_force.get("state"),
               rs_busy_force.get("session_reset"), rs_busy_force.get("previous_session_id")),
              (True, "working", True, "sess-working-99"))
        check("POST /api/reset-session working force kept state=working & cleared session",
              (ba.load()["members"]["worker-busy"]["state"],
               ba.load()["members"]["worker-busy"]["last_session_id"]),
              ("working", ""))

        code, _ = http_json(
            base_url, "/api/reset-session", method="POST",
            body={"root": ba.root, "name": "no-such-worker"},
        )
        check("POST /api/reset-session unknown member -> 404", code, 404)

        code, _ = http_json(
            base_url, "/api/reset-session", method="POST",
            body={"root": ba.root, "name": ""},
        )
        check("POST /api/reset-session missing name -> 400", code, 400)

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

    # =========================================================================
    # 8. Hermes named profile config resolution
    # =========================================================================
    print("Hermes profile detection — --profile, HERMES_PROFILE, fallback & validation")
    fake_hermes = os.path.join(TMP, "fake_hermes")
    os.makedirs(os.path.join(fake_hermes, "profiles", "rea"), exist_ok=True)
    os.makedirs(os.path.join(fake_hermes, "profiles", "empty"), exist_ok=True)
    with open(os.path.join(fake_hermes, "config.yaml"), "w", encoding="utf-8") as f:
        f.write("model:\n  default: base-model-v1\n  provider: base-provider\n")
    with open(os.path.join(fake_hermes, "profiles", "rea", "config.yaml"), "w", encoding="utf-8") as f:
        f.write("model:\n  default: qwen/rea-profile-model\n  provider: lmstudio\n")
    with open(os.path.join(fake_hermes, "profiles", "empty", "config.yaml"), "w", encoding="utf-8") as f:
        f.write("# no model configured here\n")

    old_hermes_home = os.environ.get("HERMES_HOME")
    old_hermes_profile = os.environ.get("HERMES_PROFILE")
    old_dash_token = os.environ.get("SHOAL_DASHBOARD_TOKEN")
    try:
        os.environ["HERMES_HOME"] = fake_hermes
        os.environ.pop("HERMES_PROFILE", None)
        os.environ.pop("SHOAL_DASHBOARD_TOKEN", None)

        check("default config without profile",
              dashboard._read_hermes_default_model(), ("base-model-v1", "base-provider"))
        check("explicit profile=rea reads profile config",
              dashboard._read_hermes_default_model(profile="rea"), ("qwen/rea-profile-model", "lmstudio"))
        check("missing profile falls back to base config",
              dashboard._read_hermes_default_model(profile="nonexistent"), ("base-model-v1", "base-provider"))
        check("empty profile config falls back to base config",
              dashboard._read_hermes_default_model(profile="empty"), ("base-model-v1", "base-provider"))

        os.environ["HERMES_PROFILE"] = "rea"
        check("HERMES_PROFILE env var resolves profile config",
              dashboard._read_hermes_default_model(), ("qwen/rea-profile-model", "lmstudio"))
        os.environ.pop("HERMES_PROFILE", None)

        # Invalid profile name rejected
        bad_prof_err = False
        try:
            dashboard.create_server(host="127.0.0.1", port=0, profile="../escape")
        except ValueError:
            bad_prof_err = True
        check("invalid profile name rejected with ValueError", bad_prof_err, True)

        # Profile surfaced in /api/boards and /api/board
        srv_prof = dashboard.create_server(host="127.0.0.1", port=0, extra_roots=[bb.root], profile="rea")
        prof_url = f"http://127.0.0.1:{srv_prof.server_address[1]}"
        t_prof = threading.Thread(target=srv_prof.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t_prof.start()
        try:
            code, bdata = http_json(prof_url, "/api/boards")
            check("profile server /api/boards 200", code, 200)
            check("profile server /api/boards surfaces hermes_profile", bdata.get("hermes_profile"), "rea")
            qb_prof = urllib.parse.urlencode({"root": bb.root})
            code, psnap = http_json(prof_url, f"/api/board?{qb_prof}")
            check("profile server /api/board 200", code, 200)
            check("profile server meta.hermes_profile", psnap["meta"]["hermes_profile"], "rea")
            check("profile server meta.default_model", psnap["meta"]["default_model"], "qwen/rea-profile-model")
            check("profile server meta.default_provider", psnap["meta"]["default_provider"], "lmstudio")
            solo_m = {m["name"]: m for m in psnap["members"]}["solo"]
            check("profile server member inherits profile model", solo_m["effective_model"], "qwen/rea-profile-model")
        finally:
            srv_prof.shutdown()
            srv_prof.server_close()
            t_prof.join(timeout=3.0)

        # =====================================================================
        # 9. Non-loopback bind guard
        # =====================================================================
        print("Non-loopback bind guard — refuses unprotected LAN/0.0.0.0 binds")
        check("_is_loopback_host(127.0.0.1)", dashboard._is_loopback_host("127.0.0.1"), True)
        check("_is_loopback_host(localhost)", dashboard._is_loopback_host("localhost"), True)
        check("_is_loopback_host(::1)", dashboard._is_loopback_host("::1"), True)
        check("_is_loopback_host(0.0.0.0)", dashboard._is_loopback_host("0.0.0.0"), False)
        check("_is_loopback_host(192.168.1.207)", dashboard._is_loopback_host("192.168.1.207"), False)
        check("_is_loopback_host('')", dashboard._is_loopback_host(""), False)

        for bad_host in ("0.0.0.0", "192.168.1.207", ""):
            raised = ""
            try:
                dashboard.create_server(host=bad_host, port=0)
            except ValueError as exc:
                raised = str(exc)
            check(f"create_server refuses unprotected {bad_host!r}",
                  "--readonly" in raised and "--auth-token" in raised, True)

        start_refused = False
        try:
            dashboard.start_server(host="0.0.0.0", port=0)
        except ValueError:
            start_refused = True
        check("start_server refuses unprotected 0.0.0.0", start_refused, True)
        check("main() returns 2 on unprotected 0.0.0.0",
              dashboard.main(["--host", "0.0.0.0", "--port", "0"]), 2)

        # Non-loopback + readonly WITHOUT token must STILL be refused
        ro_lan_err = ""
        try:
            dashboard.create_server(host="0.0.0.0", port=0, readonly=True)
        except ValueError as exc:
            ro_lan_err = str(exc)
        check("create_server refuses 0.0.0.0 + readonly without token",
              "--auth-token" in ro_lan_err and "--readonly" in ro_lan_err, True)

        ro_start_refused = False
        try:
            dashboard.start_server(host="0.0.0.0", port=0, readonly=True)
        except ValueError:
            ro_start_refused = True
        check("start_server refuses 0.0.0.0 + readonly without token", ro_start_refused, True)
        check("main() returns 2 on 0.0.0.0 + --readonly without token",
              dashboard.main(["--host", "0.0.0.0", "--port", "0", "--readonly"]), 2)

        # =====================================================================
        # 10. --readonly mode (loopback open reads; non-loopback requires token)
        # =====================================================================
        print("--readonly mode — loopback reads open, non-loopback requires token, POST /api/* -> 403")
        srv_ro = dashboard.create_server(host="127.0.0.1", port=0, extra_roots=[ba.root], readonly=True)
        ro_port = srv_ro.server_address[1]
        ro_url = f"http://127.0.0.1:{ro_port}"
        t_ro = threading.Thread(target=srv_ro.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t_ro.start()
        try:
            code, _, html_raw = http_req(ro_url, "/")
            html_str = html_raw.decode("utf-8", errors="replace")
            check("readonly GET / 200", code, 200)
            check("dashboard_ui.html has readonly & profile indicators",
                  all(tok in html_str for tok in ("readonlyPill", "profilePill", "postReadonlyBar", "inspectorReadonlyNotice")),
                  True)
            check("dashboard_ui.html has warm-session inspector & reset controls",
                  all(tok in html_str for tok in ("Warm Session", "inspWarmSession", "sessionRow", "resetSessionBtn", "Reset Session", "/api/reset-session")),
                  True)
            rs_fn_idx = html_str.find("function handleResetSession()")
            rs_fn_end = html_str.find("function handleReconcile()", rs_fn_idx) if rs_fn_idx != -1 else -1
            rs_fn_src = html_str[rs_fn_idx:rs_fn_end] if rs_fn_idx != -1 and rs_fn_end != -1 else ""
            check("dashboard_ui.html handleResetSession posts to /api/reset-session",
                  'apiPost("/api/reset-session"' in rs_fn_src and "/api/reconcile" not in rs_fn_src,
                  True)

            code, bdata = http_json(ro_url, "/api/boards")
            check("readonly loopback GET /api/boards 200", code, 200)
            check("readonly loopback /api/boards flags readonly=True", bdata.get("readonly"), True)

            qa_ro = urllib.parse.urlencode({"root": ba.root})
            code, rsnap = http_json(ro_url, f"/api/board?{qa_ro}")
            check("readonly loopback GET /api/board 200", code, 200)
            check("readonly loopback /api/board meta.readonly=True", rsnap["meta"]["readonly"], True)

            ba.patch_member("worker-warm", last_session_id="sess-ro-keep")
            head_ro = ba.head()
            for ep, payload in (
                ("/api/post", {"root": ba.root, "text": "blocked post"}),
                ("/api/model", {"root": ba.root, "name": "forked-dev", "model": "evil-model"}),
                ("/api/reconcile", {"root": ba.root, "name": "forked-dev"}),
                ("/api/reconcile", {"root": ba.root, "name": "worker-warm", "reset_session": True}),
                ("/api/reset-session", {"root": ba.root, "name": "worker-warm"}),
            ):
                code, err = http_json(ro_url, ep, method="POST", body=payload)
                check(f"readonly POST {ep} -> 403", code, 403)
                check(f"readonly POST {ep} error mentions read-only", "read-only" in err.get("error", ""), True)
            check("readonly POSTs did not mutate board", ba.head(), head_ro)
            check("readonly POST /api/reconcile & /api/reset-session preserved last_session_id",
                  ba.load()["members"]["worker-warm"]["last_session_id"], "sess-ro-keep")
        finally:
            srv_ro.shutdown()
            srv_ro.server_close()
            t_ro.join(timeout=3.0)

        # Non-loopback + readonly + token: reads require token, mutations still 403
        RO_LAN_TOKEN = "shoal-ro-lan-token-42"
        srv_ro_lan = dashboard.create_server(
            host="0.0.0.0", port=0, extra_roots=[ba.root], readonly=True, auth_token=RO_LAN_TOKEN
        )
        ro_lan_url = f"http://127.0.0.1:{srv_ro_lan.server_address[1]}"
        t_ro_lan = threading.Thread(target=srv_ro_lan.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t_ro_lan.start()
        try:
            code, _ = http_json(ro_lan_url, "/api/boards")
            check("readonly 0.0.0.0+token GET /api/boards without token -> 401", code, 401)
            qa_ro_lan = urllib.parse.urlencode({"root": ba.root})
            code, _, _ = http_req(ro_lan_url, f"/api/events?{qa_ro_lan}")
            check("readonly 0.0.0.0+token GET /api/events without token -> 401", code, 401)

            code, bdata_lan = http_json(
                ro_lan_url, "/api/boards", headers={"Authorization": f"Bearer {RO_LAN_TOKEN}"}
            )
            check("readonly 0.0.0.0+token GET /api/boards with token -> 200", code, 200)
            check("readonly 0.0.0.0+token flags readonly & auth_required",
                  (bdata_lan.get("readonly"), bdata_lan.get("auth_required")), (True, True))

            req_sse_lan = urllib.request.Request(
                f"{ro_lan_url}/api/events?{qa_ro_lan}",
                headers={"X-Shoal-Token": RO_LAN_TOKEN},
                method="GET",
            )
            with urllib.request.urlopen(req_sse_lan, timeout=5.0) as resp:
                check("readonly 0.0.0.0+token GET /api/events with token -> 200", int(resp.status), 200)
                check("readonly 0.0.0.0+token /api/events Content-Type",
                      "text/event-stream" in resp.headers.get("Content-Type", ""), True)

            code, err = http_json(
                ro_lan_url, "/api/post", method="POST",
                body={"root": ba.root, "text": "still readonly"},
                headers={"X-Shoal-Token": RO_LAN_TOKEN},
            )
            check("readonly 0.0.0.0+token POST /api/post -> 403", code, 403)
        finally:
            srv_ro_lan.shutdown()
            srv_ro_lan.server_close()
            t_ro_lan.join(timeout=3.0)

        # =====================================================================
        # 11. --auth-token & SHOAL_DASHBOARD_TOKEN enforcement
        # =====================================================================
        print("--auth-token — loopback CSRF preserved + Bearer/X-Shoal-Token enforcement")
        TOKEN = "shoal-test-secret-token-99"

        # 11a. Loopback + auth_token: GET open, POST requires BOTH loopback Origin AND token
        srv_lt = dashboard.create_server(host="127.0.0.1", port=0, extra_roots=[bb.root], auth_token=TOKEN)
        lt_port = srv_lt.server_address[1]
        lt_url = f"http://127.0.0.1:{lt_port}"
        t_lt = threading.Thread(target=srv_lt.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t_lt.start()
        try:
            code, lb_data = http_json(lt_url, "/api/boards")
            check("loopback+token GET /api/boards 200", code, 200)
            check("loopback+token auth_required=True", lb_data.get("auth_required"), True)

            bb_head = bb.head()
            code, _ = http_json(lt_url, "/api/post", method="POST", body={"root": bb.root, "text": "no token"})
            check("loopback+token POST without token -> 401", code, 401)

            code, _ = http_json(
                lt_url, "/api/post", method="POST",
                body={"root": bb.root, "text": "wrong token"},
                headers={"Authorization": "Bearer wrong-token"},
            )
            check("loopback+token POST wrong Bearer -> 401", code, 401)
            check("loopback+token rejected POSTs did not mutate board", bb.head(), bb_head)

            # Valid token + evil Origin must STILL be blocked by loopback CSRF guard
            code, _ = http_json(
                lt_url, "/api/post", method="POST",
                body={"root": bb.root, "text": "csrf with token"},
                headers={"Authorization": f"Bearer {TOKEN}", "Origin": "https://evil.example"},
            )
            check("loopback+token preserves Origin CSRF 403", code, 403)

            # Valid Bearer token on loopback succeeds
            code, _ = http_json(
                lt_url, "/api/post", method="POST",
                body={"root": bb.root, "text": "bearer ok"},
                headers={"Authorization": f"Bearer {TOKEN}", "Origin": f"http://127.0.0.1:{lt_port}"},
            )
            check("loopback+token POST valid Bearer -> 200", code, 200)

            # Valid X-Shoal-Token on loopback succeeds
            code, _ = http_json(
                lt_url, "/api/post", method="POST",
                body={"root": bb.root, "text": "x-shoal-token ok"},
                headers={"X-Shoal-Token": TOKEN},
            )
            check("loopback+token POST valid X-Shoal-Token -> 200", code, 200)

            # POST /api/reconcile reset_session enforces auth token
            bb.patch_member("solo", resume=True, last_session_id="sess-solo-auth")
            code, _ = http_json(
                lt_url, "/api/reconcile", method="POST",
                body={"root": bb.root, "name": "solo", "reset_session": True},
            )
            check("loopback+token POST /api/reconcile reset_session without token -> 401", code, 401)
            check("unauthorized reset_session preserved last_session_id",
                  bb.load()["members"]["solo"]["last_session_id"], "sess-solo-auth")
            code, auth_res = http_json(
                lt_url, "/api/reconcile", method="POST",
                body={"root": bb.root, "name": "solo", "reset_session": True},
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
            check("loopback+token POST /api/reconcile reset_session with token -> 200",
                  (code, auth_res.get("session_reset"), auth_res.get("previous_session_id")),
                  (200, True, "sess-solo-auth"))
            check("authorized reset_session cleared last_session_id",
                  bb.load()["members"]["solo"]["last_session_id"], "")

            # POST /api/reset-session enforces auth token (no header -> 401, cookie-only -> 401, evil Origin -> 403, header -> 200)
            bb.patch_member("solo", resume=True, last_session_id="sess-solo-rs")
            code, _ = http_json(
                lt_url, "/api/reset-session", method="POST",
                body={"root": bb.root, "name": "solo"},
            )
            check("loopback+token POST /api/reset-session without token -> 401", code, 401)
            code, _ = http_json(
                lt_url, "/api/reset-session", method="POST",
                body={"root": bb.root, "name": "solo"},
                headers={"Cookie": f"shoal_token={TOKEN}"},
            )
            check("loopback+token POST /api/reset-session cookie-only -> 401", code, 401)
            code, _ = http_json(
                lt_url, "/api/reset-session", method="POST",
                body={"root": bb.root, "name": "solo"},
                headers={"Authorization": f"Bearer {TOKEN}", "Origin": "https://evil.example"},
            )
            check("loopback+token POST /api/reset-session evil Origin -> 403", code, 403)
            check("rejected /api/reset-session preserved last_session_id",
                  bb.load()["members"]["solo"]["last_session_id"], "sess-solo-rs")
            code, rs_auth = http_json(
                lt_url, "/api/reset-session", method="POST",
                body={"root": bb.root, "name": "solo"},
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
            check("loopback+token POST /api/reset-session with header -> 200",
                  (code, rs_auth.get("session_reset"), rs_auth.get("previous_session_id")),
                  (200, True, "sess-solo-rs"))
            check("authorized /api/reset-session cleared last_session_id",
                  bb.load()["members"]["solo"]["last_session_id"], "")
        finally:
            srv_lt.shutdown()
            srv_lt.server_close()
            t_lt.join(timeout=3.0)

        # 11b. Non-loopback (0.0.0.0) + SHOAL_DASHBOARD_TOKEN env var: ALL /api/* require token
        os.environ["SHOAL_DASHBOARD_TOKEN"] = TOKEN
        srv_nt = dashboard.create_server(host="0.0.0.0", port=0, extra_roots=[bb.root])
        nt_port = srv_nt.server_address[1]
        nt_url = f"http://127.0.0.1:{nt_port}"
        t_nt = threading.Thread(target=srv_nt.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t_nt.start()
        try:
            code, _, _ = http_req(nt_url, "/")
            check("non-loopback+token GET / static HTML -> 200", code, 200)

            qb_nt = urllib.parse.urlencode({"root": bb.root})
            for get_ep in ("/api/boards", f"/api/board?{qb_nt}", f"/api/member-log?{qb_nt}&name=solo", f"/api/events?{qb_nt}"):
                code, hdrs, _ = http_req(nt_url, get_ep)
                check(f"non-loopback+token GET {get_ep.split('?')[0]} without token -> 401", code, 401)

            code, _ = http_json(nt_url, "/api/boards", headers={"X-Shoal-Token": "nope"})
            check("non-loopback+token GET /api/boards wrong token -> 401", code, 401)

            code, _ = http_json(nt_url, "/api/boards", headers={"Authorization": f"Bearer {TOKEN}"})
            check("non-loopback+token GET /api/boards Bearer -> 200", code, 200)

            code, _ = http_json(nt_url, f"/api/board?{qb_nt}", headers={"X-Shoal-Token": TOKEN})
            check("non-loopback+token GET /api/board X-Shoal-Token -> 200", code, 200)

            req_nt_sse = urllib.request.Request(
                f"{nt_url}/api/events?{qb_nt}",
                headers={"Authorization": f"Bearer {TOKEN}"},
                method="GET",
            )
            with urllib.request.urlopen(req_nt_sse, timeout=5.0) as resp:
                check("non-loopback+token GET /api/events Bearer -> 200", int(resp.status), 200)
                check("non-loopback+token GET /api/events Content-Type",
                      "text/event-stream" in resp.headers.get("Content-Type", ""), True)

            code, _ = http_json(nt_url, "/api/post", method="POST", body={"root": bb.root, "text": "no auth"})
            check("non-loopback+token POST /api/post without token -> 401", code, 401)

            # Non-loopback POST with valid token and LAN Origin/Host succeeds
            code, _ = http_json(
                nt_url, "/api/post", method="POST",
                body={"root": bb.root, "text": "lan post ok"},
                headers={
                    "X-Shoal-Token": TOKEN,
                    "Origin": f"http://192.168.1.207:{nt_port}",
                },
            )
            check("non-loopback+token POST /api/post valid token -> 200", code, 200)

            # POST /api/auth sets HttpOnly SameSite=Strict cookie for EventSource SSE
            code, _ = http_json(nt_url, "/api/auth", method="POST", body={})
            check("non-loopback+token POST /api/auth without token -> 401", code, 401)

            req_auth = urllib.request.Request(
                f"{nt_url}/api/auth",
                data=b"{}",
                headers={"Content-Type": "application/json", "X-Shoal-Token": TOKEN},
                method="POST",
            )
            with urllib.request.urlopen(req_auth, timeout=5.0) as resp:
                check("non-loopback+token POST /api/auth valid token -> 200", int(resp.status), 200)
                set_cookie = resp.headers.get("Set-Cookie", "")
                check("POST /api/auth sets HttpOnly SameSite=Strict shoal_token cookie",
                      f"shoal_token={TOKEN}" in set_cookie and "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie,
                      True)

            # Cookie authenticates GET /api/boards and GET /api/events (browser EventSource)
            code, _ = http_json(nt_url, "/api/boards", headers={"Cookie": f"shoal_token={TOKEN}"})
            check("non-loopback+token GET /api/boards with cookie -> 200", code, 200)

            code, _ = http_json(nt_url, "/api/models")
            check("non-loopback+token GET /api/models without token -> 401", code, 401)
            code, mcat = http_json(nt_url, "/api/models", headers={"Cookie": f"shoal_token={TOKEN}"})
            check("non-loopback+token GET /api/models with cookie -> 200", code, 200)
            check("GET /api/models returns models and runners lists",
                  isinstance(mcat.get("models"), list) and isinstance(mcat.get("runners"), list), True)
            ui_src = open(os.path.join(dashboard._HERE, "dashboard_ui.html"), encoding="utf-8").read()
            check("dashboard_ui.html has modelSelect & runnerSelect dropdowns",
                  'id="modelSelect"' in ui_src and 'id="runnerSelect"' in ui_src, True)

            req_cookie_sse = urllib.request.Request(
                f"{nt_url}/api/events?{qb_nt}",
                headers={"Cookie": f"shoal_token={TOKEN}"},
                method="GET",
            )
            with urllib.request.urlopen(req_cookie_sse, timeout=5.0) as resp:
                check("non-loopback+token GET /api/events with cookie -> 200", int(resp.status), 200)

            # Cookie alone must NOT authorize POST mutations (CSRF protection)
            code, _ = http_json(
                nt_url, "/api/post", method="POST",
                body={"root": bb.root, "text": "cookie csrf attempt"},
                headers={"Cookie": f"shoal_token={TOKEN}"},
            )
            check("non-loopback+token POST /api/post with cookie only -> 401", code, 401)

            bb.patch_member("solo", resume=True, last_session_id="sess-solo-lan")
            code, _ = http_json(
                nt_url, "/api/reset-session", method="POST",
                body={"root": bb.root, "name": "solo"},
            )
            check("non-loopback+token POST /api/reset-session without header -> 401", code, 401)
            code, _ = http_json(
                nt_url, "/api/reset-session", method="POST",
                body={"root": bb.root, "name": "solo"},
                headers={"Cookie": f"shoal_token={TOKEN}"},
            )
            check("non-loopback+token POST /api/reset-session cookie-only -> 401", code, 401)
            check("non-loopback rejected /api/reset-session preserved last_session_id",
                  bb.load()["members"]["solo"]["last_session_id"], "sess-solo-lan")
            code, rs_lan = http_json(
                nt_url, "/api/reset-session", method="POST",
                body={"root": bb.root, "name": "solo"},
                headers={"X-Shoal-Token": TOKEN},
            )
            check("non-loopback+token POST /api/reset-session with header -> 200",
                  (code, rs_lan.get("session_reset"), rs_lan.get("previous_session_id")),
                  (200, True, "sess-solo-lan"))
            check("non-loopback authorized /api/reset-session cleared last_session_id",
                  bb.load()["members"]["solo"]["last_session_id"], "")
        finally:
            srv_nt.shutdown()
            srv_nt.server_close()
            t_nt.join(timeout=3.0)

        # Verify detached start_server with auth_token does NOT leak token into dashboard.json
        started_sec = dashboard.start_server(host="0.0.0.0", port=0, auth_token=TOKEN, profile="rea")
        try:
            check("detached 0.0.0.0+token start_server running=True", started_sec["running"], True)
            raw_state = open(os.path.join(SWARM_HOME, "dashboard.json"), encoding="utf-8").read()
            check("dashboard.json does not store raw auth_token", TOKEN not in raw_state, True)
            st_sec = dashboard.server_status()
            check("server_status reports auth_required & hermes_profile",
                  (st_sec.get("running"), st_sec.get("auth_required"), st_sec.get("hermes_profile")),
                  (True, True, "rea"))
        finally:
            dashboard.stop_server()

        # =====================================================================
        # 12. SSE concurrency cap (503) & max connection lifetime
        # =====================================================================
        print("SSE limits — concurrency cap (503), slot release on disconnect, max lifetime")
        orig_sse_max = dashboard.SSE_MAX_CLIENTS
        orig_sse_life = dashboard.SSE_MAX_LIFETIME_SECONDS
        orig_sse_poll = dashboard.SSE_POLL_SECONDS
        os.environ.pop("SHOAL_DASHBOARD_TOKEN", None)
        srv_sse = dashboard.create_server(host="127.0.0.1", port=0, extra_roots=[bb.root])
        sse_url = f"http://127.0.0.1:{srv_sse.server_address[1]}"
        t_srv_sse = threading.Thread(target=srv_sse.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t_srv_sse.start()
        try:
            dashboard.SSE_MAX_CLIENTS = 2
            dashboard.SSE_POLL_SECONDS = 0.05
            qb_sse = urllib.parse.urlencode({"root": bb.root})

            # Open 2 concurrent SSE streams and wait until each receives its initial event
            resp1 = urllib.request.urlopen(f"{sse_url}/api/events?{qb_sse}", timeout=5.0)
            resp2 = urllib.request.urlopen(f"{sse_url}/api/events?{qb_sse}", timeout=5.0)
            try:
                line1 = resp1.readline().decode("utf-8", errors="replace")
                line2 = resp2.readline().decode("utf-8", errors="replace")
                check("SSE client 1 connected & streaming", line1.startswith("event: update"), True)
                check("SSE client 2 connected & streaming", line2.startswith("event: update"), True)

                # 3rd client must be rejected with HTTP 503 JSON
                code3, err3 = http_json(sse_url, f"/api/events?{qb_sse}")
                check("SSE 3rd concurrent client -> 503", code3, 503)
                check("SSE 503 error mentions max clients", "SSE" in err3.get("error", ""), True)

                # Close client 1 and verify slot is released so a new client succeeds
                resp1.close()
                reopened = False
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    try:
                        with urllib.request.urlopen(f"{sse_url}/api/events?{qb_sse}", timeout=2.0) as resp3:
                            if int(resp3.status) == 200 and resp3.readline().startswith(b"event: update"):
                                reopened = True
                                break
                    except urllib.error.HTTPError as exc:
                        if int(exc.code) != 503:
                            raise
                        time.sleep(0.05)
                check("SSE slot released after disconnect -> new client 200", reopened, True)
            finally:
                try:
                    resp1.close()
                except Exception:
                    pass
                try:
                    resp2.close()
                except Exception:
                    pass

            # Wait briefly for all SSE slots to drain to 0
            drain_deadline = time.monotonic() + 3.0
            while srv_sse._sse_clients > 0 and time.monotonic() < drain_deadline:
                time.sleep(0.05)
            check("SSE slots drained to 0 after disconnects", srv_sse._sse_clients, 0)

            # Verify max connection lifetime closes SSE cleanly and releases slot
            dashboard.SSE_MAX_LIFETIME_SECONDS = 0.2
            t0 = time.monotonic()
            with urllib.request.urlopen(f"{sse_url}/api/events?{qb_sse}", timeout=3.0) as resp_life:
                body_life = resp_life.read().decode("utf-8", errors="replace")
            elapsed = time.monotonic() - t0
            check("SSE max lifetime streamed initial event", "event: update" in body_life, True)
            check("SSE max lifetime closed promptly (< 2s)", elapsed < 2.0, True)
            drain_deadline = time.monotonic() + 2.0
            while srv_sse._sse_clients > 0 and time.monotonic() < drain_deadline:
                time.sleep(0.05)
            check("SSE max lifetime released slot", srv_sse._sse_clients, 0)
        finally:
            dashboard.SSE_MAX_CLIENTS = orig_sse_max
            dashboard.SSE_MAX_LIFETIME_SECONDS = orig_sse_life
            dashboard.SSE_POLL_SECONDS = orig_sse_poll
            srv_sse.shutdown()
            srv_sse.server_close()
            t_srv_sse.join(timeout=3.0)
    finally:
        if old_hermes_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = old_hermes_home
        if old_hermes_profile is None:
            os.environ.pop("HERMES_PROFILE", None)
        else:
            os.environ["HERMES_PROFILE"] = old_hermes_profile
        if old_dash_token is None:
            os.environ.pop("SHOAL_DASHBOARD_TOKEN", None)
        else:
            os.environ["SHOAL_DASHBOARD_TOKEN"] = old_dash_token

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
