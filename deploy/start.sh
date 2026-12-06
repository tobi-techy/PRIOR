#!/bin/sh
# One machine owns the SQLite volume, so the API and the worker run side by side
# here rather than as two Fly process groups (a volume attaches to one machine).
set -eu

DB="${PRIOR_DB:-/data/prior.db}"
PORT="${PORT:-8080}"

worker_flags="--interval ${PRIOR_WORKER_INTERVAL:-60} --distill-interval ${PRIOR_DISTILL_INTERVAL:-900}"
if [ "${PRIOR_WORKER_LIVE:-1}" = "1" ]; then
  worker_flags="$worker_flags --live"
fi

if [ "${PRIOR_WORKER:-1}" = "1" ]; then
  (
    # Restart the worker if it exits; the API keeps serving either way.
    while true; do
      # shellcheck disable=SC2086
      prior worker --db "$DB" $worker_flags &
      echo $! > /tmp/prior-worker.pid
      wait $! || echo "worker exited with $?, restarting in 10s" >&2
      sleep 10
    done
  ) &

  # Watchdog: a worker that is alive but stuck never exits, so the loop above never
  # restarts it. Every minute, ask /health; when the heartbeat has gone stale for
  # two checks in a row, kill the worker and let the loop start a fresh one.
  (
    sleep "${PRIOR_WATCHDOG_GRACE:-300}"
    misses=0
    while true; do
      sleep 60
      alive=$(python -c "import json,urllib.request;print(json.load(urllib.request.urlopen('http://127.0.0.1:${PORT}/health',timeout=20)).get('worker_alive'))" 2>/dev/null || echo error)
      if [ "$alive" = "False" ]; then
        misses=$((misses + 1))
      else
        misses=0
      fi
      if [ "$misses" -ge 2 ] && [ -f /tmp/prior-worker.pid ]; then
        pid=$(cat /tmp/prior-worker.pid)
        echo "watchdog: worker heartbeat stale, killing worker $pid" >&2
        kill "$pid" 2>/dev/null || true
        sleep 15
        kill -9 "$pid" 2>/dev/null || true
        misses=0
        sleep 240
      fi
    done
  ) &
fi

exec prior serve --db "$DB" --host 0.0.0.0 --port "$PORT"
