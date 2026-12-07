"""Time a record-then-read request against a store the size of the 8 Dec volume."""

import statistics
import sys
import tempfile
import time
from datetime import timedelta

sys.path.insert(0, ".")

from prior.store.sqlite import Store  # noqa: E402
from tests.prior_factory import case, utc  # noqa: E402

NOW = utc(2026, 12, 8, 12)
CORPUS = 7600

store = Store(tempfile.mktemp(suffix=".db"))
seeded = time.perf_counter()
with store.batch():
    for index in range(CORPUS):
        store.record_case(
            case(f"case_{index:05d}", NOW - timedelta(hours=30)), horizons=("24h", "72h")
        )
print(f"seed {time.perf_counter() - seeded:.1f}s cases={len(store.cases(NOW))}")

warm = time.perf_counter()
store.visible_at(NOW, decorated=False)
print(f"cold first read {time.perf_counter() - warm:.1f}s")

times = []
for index in range(12):
    started = time.perf_counter()
    store.visible_at(NOW, decorated=False)
    store.record_case(case(f"live_{index}", NOW - timedelta(minutes=1)), horizons=("24h",))
    times.append((time.perf_counter() - started) * 1000)

print(
    "per request ms: p50 %.0f p95 %.0f max %.0f"
    % (statistics.median(times), sorted(times)[-1], max(times))
)
print("decodes", store.decodes)
