"""Evals: the report history, a run that reports progress, and the report each run leaves."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi.responses import JSONResponse, StreamingResponse

from prior.api.routes.common import Context, as_of, limit, named_sse, page
from prior.core.errors import PriorError
from prior.core.models import EvalSummary
from prior.core.time import as_utc, format_utc
from prior.sdk.models import new_id
from prior.services.evals import ARMS, BASELINE, TREATMENT, walk_forward
from prior.store.sqlite import Store

MODE = "walk_forward"


@dataclass
class _Run:
    """One eval in flight. Its progress is a snapshot whoever reads it last has advanced."""

    id: str
    agent_id: str
    total: int
    done: int = 0
    report: EvalSummary | None = None
    failure: tuple[str, str] | None = None
    changed: threading.Condition = field(default_factory=threading.Condition)

    @property
    def finished(self) -> bool:
        return self.report is not None or self.failure is not None


class _Runs:
    """One run at a time per agent, so two callers cannot walk the same store at once."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: dict[str, _Run] = {}

    def claim(self, run: _Run) -> None:
        with self._lock:
            if run.agent_id in self._live:
                raise PriorError("conflict", "an eval run is already in flight for this agent")
            self._live[run.agent_id] = run

    def release(self, run: _Run) -> None:
        with self._lock:
            if self._live.get(run.agent_id) is run:
                del self._live[run.agent_id]

    def live(self, agent_id: str) -> _Run | None:
        with self._lock:
            return self._live.get(agent_id)


RUNS = _Runs()


def eval_history(ctx: Context) -> JSONResponse:
    rows = [_row(report) for report in ctx.store.evals(as_of(ctx.query), ctx.agent_id)]
    return page(rows, limit(ctx.query), ctx.query.get("cursor"))


def published_eval(ctx: Context) -> JSONResponse:
    """The frozen public comparison for the calling agent. Another agent's report is not here.

    A stored row wins when one was published for this agent. Otherwise the frozen file is served
    only when the caller is the agent that file names, and only once `as_of` is at or after the
    render. A guest copy of those cases is not that agent, so it gets nothing from the file.
    """

    if not ctx.agent_id:
        raise PriorError("not_found", "no published eval is visible at as_of")
    clock = as_of(ctx.query)
    stored = ctx.store.published_eval(ctx.agent_id, clock)
    if stored is not None:
        return JSONResponse(stored)
    report = _frozen_public(ctx.agent_id, clock)
    if report is None:
        raise PriorError("not_found", "no published eval is visible at as_of")
    return JSONResponse(report)


def _frozen_public(agent_id: str, clock: datetime) -> dict[str, Any] | None:
    from evals.report import public_report, read

    path = next(
        (
            parent / "evals" / "report.json"
            for parent in Path(__file__).resolve().parents
            if (parent / "evals" / "report.json").is_file()
        ),
        None,
    )
    if path is None:
        return None
    report = read(path)
    if as_utc(report.as_of) > as_utc(clock):
        return None
    if agent_id not in {agent.agent_id for agent in report.agents}:
        return None
    return public_report(report, agent_id)


def latest_eval(ctx: Context) -> JSONResponse:
    report = ctx.store.latest_eval(as_of(ctx.query), ctx.agent_id)
    if report is None:
        raise PriorError("not_found", "no eval is visible at as_of")
    return JSONResponse(report.model_dump(mode="json"))


def show_eval(ctx: Context, eval_id: str) -> JSONResponse:
    report = ctx.store.eval_report(eval_id)
    if report is not None and report.dataset in {None, ctx.agent_id}:
        return JSONResponse(report.model_dump(mode="json"))
    live = RUNS.live(ctx.agent_id)
    if live is not None and live.id == eval_id:
        return JSONResponse({"id": eval_id, "status": "running"}, status_code=202)
    raise PriorError("not_found", "no eval report has this id")


def run_eval(ctx: Context) -> JSONResponse | StreamingResponse:
    mode = ctx.body.get("mode", MODE)
    if mode != MODE:
        raise PriorError("invalid_request", f"mode must be {MODE}", field="mode")
    now = as_of(ctx.query)
    pending = _pending(ctx, now)
    if pending == 0:
        raise PriorError(
            "conflict",
            f"agent {ctx.agent_id} has no decided cases to replay yet; record a case and settle it first",
            field="agent_id",
        )
    report_id = new_id("eval")
    run = _Run(id=report_id, agent_id=ctx.agent_id, total=pending)
    RUNS.claim(run)
    threading.Thread(target=_work, args=(ctx.store, run, now), daemon=True).start()
    if "text/event-stream" in ctx.headers.get("accept", "").lower():
        return named_sse(_stream(run))
    return JSONResponse({"id": report_id, "status": "running"}, status_code=202)


def _row(report: EvalSummary) -> dict[str, Any]:
    delta = report.deltas.get(f"{TREATMENT} - {BASELINE}") or {}
    return {
        "id": report.id,
        "dataset": report.dataset,
        "mode": report.mode,
        "known_at": format_utc(report.known_at),
        "cases": report.cases,
        "prior_minus_no_memory_pct": delta.get("mean_excess_pct"),
        "ci_low": delta.get("ci_low"),
        "ci_high": delta.get("ci_high"),
    }


def _pending(ctx: Context, clock: datetime) -> int:
    cases = [
        case
        for case in ctx.store.cases(clock)
        if case.agent_id == ctx.agent_id and as_utc(case.decided_at) <= clock
    ]
    return len(cases) * len(ARMS)


def _work(store: Store, run: _Run, now: datetime) -> None:
    worker = store if store.path == ":memory:" else Store(store.path)
    try:
        report = walk_forward(
            worker, now=now, agent_id=run.agent_id, report_id=run.id, progress=_progress(run)
        )
    except PriorError as exc:
        _settle(run, failure=(exc.type, str(exc)))
    except Exception as exc:  # a run that fails must say so to whoever is watching it
        _settle(run, failure=(type(exc).__name__, str(exc)))
    else:
        _settle(run, report=report)
    finally:
        if worker is not store:
            worker.close()
        RUNS.release(run)


def _progress(run: _Run):
    def tick(done: int, total: int) -> None:
        with run.changed:
            run.done = done
            run.total = total or run.total
            run.changed.notify_all()

    return tick


def _settle(run: _Run, *, report: EvalSummary | None = None, failure: tuple[str, str] | None = None) -> None:
    with run.changed:
        run.report = report
        run.failure = failure
        run.changed.notify_all()


def _stream(run: _Run) -> Iterator[tuple[str, dict[str, Any]]]:
    seen = -1
    while True:
        with run.changed:
            while run.done == seen and not run.finished:
                run.changed.wait()
            done, total, report, failure = run.done, run.total, run.report, run.failure
        if done != seen:
            seen = done
            yield "progress", {"done": done, "total": total}
        if report is not None:
            yield "done", {"id": report.id, "known_at": format_utc(report.known_at)}
            return
        if failure is not None:
            yield "error", {"type": failure[0], "message": failure[1]}
            return


ROUTES = [
    ("/evals", "GET", "read", eval_history),
    ("/evals/run", "POST", "admin", run_eval),
    ("/evals/published", "GET", "read", published_eval),
    ("/evals/latest", "GET", "read", latest_eval),
    ("/evals/{eval_id}", "GET", "read", show_eval),
]
