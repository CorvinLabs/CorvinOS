#!/bin/bash
RESULTS=/tmp/corvinos-realbenchmark.xTdMKB/benchmark/coding-benchmark/results/raw-2026-12-25_000344.jsonl
LOG=/tmp/corvinos-realbenchmark.xTdMKB/run_log.txt
prev=0
while true; do
  cur=$(wc -l < "$RESULTS" 2>/dev/null || echo 0)
  if [ "$cur" != "$prev" ]; then
    tail -n 1 "$RESULTS"
    prev=$cur
  fi
  if grep -qE "DONE n_done|Traceback" "$LOG" 2>/dev/null; then
    echo "RUN FINISHED OR CRASHED"
    break
  fi
  sleep 15
done
