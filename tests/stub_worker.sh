#!/bin/bash
# Stub "model": proves the park/wake loop with zero inference.
# It behaves like a worker: reads its prompt, does a tiny piece of work,
# posts one result addressed to a peer, and exits (= parks).
set -euo pipefail
NAME=""; PROMPT=""; ROOT=""; MODE="chain"
while [ $# -gt 0 ]; do
  case "$1" in
    --name) NAME="$2"; shift 2;;
    --prompt) PROMPT="$2"; shift 2;;
    --root) ROOT="$2"; shift 2;;
    --mode) MODE="$2"; shift 2;;
    *) shift;;
  esac
done

SWARM="$(cd "$(dirname "$0")" && pwd)/swarm.py"
WORKDIR="$ROOT/work"; mkdir -p "$WORKDIR"

# the piece of work this stub owns: write a file named after the worker
echo "handled by $NAME" > "$WORKDIR/$NAME.txt"

case "$MODE" in
star)
  # Every worker reports to the coordinator only. No peer mentions: this is the
  # topology that provably terminates (see RESULTS.md Addendum 1).
  python3 "$SWARM" post --root "$ROOT" --as "$NAME" \
    --text "@coordinator [done] handled work/$NAME.txt" >/dev/null
  ;;
chain)
  # producer -> consumer -> coordinator, with a [blocked] bounce if the consumer
  # races ahead of the producer. That bounce is a mutual-mention livelock: the
  # consumer's [blocked] wakes the producer, which re-posts [done], which wakes
  # the consumer again. Retained because the flake it produces IS the finding.
  case "$NAME" in
    producer)
      python3 "$SWARM" post --root "$ROOT" --as producer \
        --text "@consumer [done] wrote work/producer.txt — 1 file, 0 tests. Verify it." >/dev/null
      ;;
    consumer)
      if grep -q "handled by producer" "$WORKDIR/producer.txt" 2>/dev/null; then
        python3 "$SWARM" post --root "$ROOT" --as consumer \
          --text "@coordinator [done] verified work/producer.txt content. Job complete." >/dev/null
      else
        python3 "$SWARM" post --root "$ROOT" --as consumer \
          --text "@producer [blocked] work/producer.txt is missing or wrong. Re-post." >/dev/null
      fi
      ;;
  esac
  ;;
esac
echo "stub $NAME ran"
