#!/usr/bin/env python3
"""Run the whole hermes-swarm suite. No inference: every worker is the stub."""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SUITES = ["test_protocol.py", "test_channels.py", "test_workspace.py",
          "test_concurrency.py", "test_boards.py", "test_plugin_surface.py",
          "test_tmux_backend.py", "test_teamwork.py", "test_boost.py",
          "test_scoping.py", "test_security_and_routing.py",
          "test_teamwork_e2e.py", "test_readme_gaps.py", "test_dashboard.py",
          "test_done_state.py"]

total = 0
for name in SUITES:
    p = subprocess.run([sys.executable, os.path.join(HERE, name)],
                       capture_output=True, text=True, timeout=600)
    checks = sum(1 for line in p.stdout.splitlines() if line.startswith("  ok   "))
    total += checks
    last = (p.stdout.strip().splitlines() or [""])[-1]
    print(f"{name:<26} rc={p.returncode} checks={checks:<3} {last}")
    if p.returncode:
        print(p.stdout[-4000:])
        print(p.stderr[-2000:])
        sys.exit(p.returncode)
print(f"\ntotal reported checks: {total}")
