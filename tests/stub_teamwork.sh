#!/bin/bash
# Zero-inference Teamwork simulation stub.
# Uses real git commits when git is available, or deterministic sha256 repo
# snapshots in minimal CI containers without git.
set -euo pipefail

ROLE=""
NAME=""
REPO=""
LOG=""
MODE="pass"

while [ $# -gt 0 ]; do
  case "$1" in
    --role) ROLE="$2"; shift 2;;
    --name) NAME="$2"; shift 2;;
    --repo) REPO="$2"; shift 2;;
    --log)  LOG="$2"; shift 2;;
    --mode) MODE="$2"; shift 2;;
    *) shift;;
  esac
done

mkdir -p "$(dirname "${LOG:-/tmp/stub_tw.log}")"

repo_sha() {
  if command -v git >/dev/null 2>&1 && [ -d "$REPO/.git" ]; then
    git -C "$REPO" rev-parse --short HEAD
  else
    (cd "$REPO" && ls -1 | LC_ALL=C sort | xargs -r cat | sha256sum | cut -c1-8)
  fi
}

case "$ROLE" in
  worker)
    echo "=== turn $(date -u +%Y-%m-%dT%H:%M:%SZ) worker=$NAME ===" >> "$LOG"
    echo "feature implemented by $NAME" >> "$REPO/${NAME}.txt"
    if command -v git >/dev/null 2>&1 && [ -d "$REPO/.git" ]; then
      git -C "$REPO" add -A
      git -C "$REPO" -c user.email=worker@shoal -c user.name="$NAME" commit -qm "feat: $NAME"
    fi
    SHA="$(repo_sha)"
    echo "pytest: 12 passed in 0.14s (rc=0) sha=$SHA" >> "$LOG"
    echo "$SHA"
    ;;
  critic|challenger|auditor|success-auditor)
    echo "=== turn $(date -u +%Y-%m-%dT%H:%M:%SZ) gate=$ROLE ===" >> "$LOG"
    if [ "$MODE" = "sha_mismatch" ]; then
      echo "verdict=pass sha=000dead log=$LOG" >> "$LOG"
      echo "000dead"
    else
      SHA="$(repo_sha)"
      echo "verdict=pass sha=$SHA log=$LOG" >> "$LOG"
      echo "$SHA"
    fi
    ;;
  *)
    echo "unknown role: $ROLE" >&2
    exit 2
    ;;
esac
