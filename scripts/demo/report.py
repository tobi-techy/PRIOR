"""Count what the demo store holds per agent per arm, and the eval delta it can support."""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from prior.core.models import EvalSummary, Outcome
from prior.core.time import as_utc, format_utc
from prior.services.evals import BASELINE, TREATMENT, walk_forward
from prior.services.policy import excess
from prior.store import Store

from scripts.demo.audit import LeakAudit, ReplayAudit
from scripts.demo.recorded import ARMS, DemoAgent, Recorded

DELTA_METRIC = "mean_excess_when_proceed"
ATTRIBUTION = "Data by Coingecko API"
DELTA_NULL_REASON = (
    "no case in this set has a settled outcome, so neither arm has an excess to average"
)
CI_REASON = "the eval priced no case on both arms, so it has no paired interval to bootstrap"
PAIRED_KEY = f"{TREATMENT} - {BASELINE}"


@dataclass(frozen=True, slots=True)
class ArmCounts:
    agent_id: str
    arm: str
    cases: int
    settled: int
    recalled_rules: int


@dataclass(frozen=True, slots=True)
class AgentDelta:
    agent_id: str
    metric: str
    prior: float | None
    no_memory: float | None
    delta: float | None
    ci: tuple[float, float] | None
    reason: str


@dataclass(frozen=True, slots=True)
class PoolCounts:
    """The set a mean is taken over: how much of the pool carries an outcome, and where the rest went."""

    agent_id: str
    cases: int
    attributed: int
    known: int
    skipped: tuple[tuple[str, int], ...]

    @property
    def dropped(self) -> int:
        return self.cases - self.attributed


@dataclass(frozen=True, slots=True)
class Numbers:
    rows: tuple[ArmCounts, ...]
    deltas: tuple[AgentDelta, ...]
    pools: tuple[PoolCounts, ...]
    absent: tuple[DemoAgent, ...]
    as_of: datetime


def collect(path: str | Path, recorded: Recorded, *, now: datetime) -> Numbers:
    """Read counts from a copy of the store, so the eval write stays out of the demo file."""
    clock = as_utc(now)
    with tempfile.TemporaryDirectory(prefix="prior-demo-eval-") as tmp:
        copy = Path(tmp) / "eval.db"
        shutil.copyfile(path, copy)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.exists():
                shutil.copyfile(sidecar, Path(f"{copy}{suffix}"))
        store = Store(copy)
        try:
            held = store.cases(clock)
            rows: list[ArmCounts] = []
            deltas: list[AgentDelta] = []
            pools: list[PoolCounts] = []
            for agent in recorded.agents:
                if not agent.present:
                    continue
                mine = tuple(case for case in held if case.agent_id == agent.id)
                for arm in ARMS:
                    in_arm = tuple(case for case in mine if recorded.arms.get(case.id) == arm)
                    rows.append(
                        ArmCounts(
                            agent_id=agent.id,
                            arm=arm,
                            cases=len(in_arm),
                            settled=sum(1 for case in in_arm if _settled(case)),
                            recalled_rules=sum(_recalled_rules(case) for case in in_arm),
                        )
                    )
                summary = walk_forward(store, now=clock, agent_id=agent.id)
                deltas.append(_delta(agent.id, summary))
                pools.append(_pool(agent.id, mine, summary, clock))
        finally:
            store.close()
    return Numbers(
        rows=tuple(rows),
        deltas=tuple(deltas),
        pools=tuple(pools),
        absent=recorded.absent_agents,
        as_of=clock,
    )


def render(
    numbers: Numbers,
    audit: ReplayAudit,
    leak: LeakAudit,
    dataset: str,
    attribution: str = ATTRIBUTION,
) -> str:
    """One tab-separated report: counts, the audit gate, the leak reads, the delta, attribution."""
    lines = [
        f"dataset\t{dataset}",
        f"as_of\t{format_utc(numbers.as_of)}",
        "agent\tarm\tcases\tsettled\trecalled_rules",
    ]
    for row in numbers.rows:
        lines.append(
            f"{row.agent_id}\t{row.arm}\t{row.cases}\t{row.settled}\t{row.recalled_rules}"
        )
    lines.append(
        f"audit\tcases\t{len(audit.cases_audited)}\tviolations\t{len(audit.violations)}"
        f"\tpassed\t{_flag(audit.passed)}"
        f"\taudited_this_tick\t{audit.audited_this_run}"
        f"\tlast_full_pass\t{_stamp(audit)}"
    )
    lines.extend(f"violation\t{item}" for item in audit.violations)
    lines.append(
        f"leak\tpassed\t{_flag(leak.passed)}\tcutoffs_checked\t{leak.cutoffs_checked}"
        f"\tviolations\t{len(leak.violations)}"
    )
    lines.extend(f"leak_violation\t{item}" for item in leak.violations)
    for delta in numbers.deltas:
        lines.append(
            f"delta\t{delta.agent_id}\t{delta.metric}\tprior\t{_number(delta.prior)}"
            f"\tno_memory\t{_number(delta.no_memory)}\tdelta\t{_number(delta.delta)}"
            f"\tci\t{_interval(delta.ci)}"
        )
        lines.append(f"reason\t{delta.agent_id}\t{delta.reason}")
    for pool in numbers.pools:
        lines.append(
            f"pool\t{pool.agent_id}\tattributed\t{pool.attributed}\tof\t{pool.cases}"
            f"\tknown_token_outcomes\t{pool.known}\tdropped_no_outcome\t{pool.dropped}"
            + "".join(f"\tskips_{arm}\t{count}" for arm, count in pool.skipped)
        )
    for agent in numbers.absent:
        lines.append(f"absent\t{agent.id}\t{agent.reason}")
    lines.append(f"attribution\t{attribution}")
    return "\n".join(lines)


def as_dict(numbers: Numbers, audit: ReplayAudit, leak: LeakAudit, dataset: str) -> dict[str, Any]:
    """The same reads as render, as data for --json."""
    return {
        "dataset": dataset,
        "as_of": format_utc(numbers.as_of),
        "counts": [
            {
                "agent_id": row.agent_id,
                "arm": row.arm,
                "cases": row.cases,
                "settled": row.settled,
                "recalled_rules": row.recalled_rules,
            }
            for row in numbers.rows
        ],
        "audit": {
            "cases_audited": list(audit.cases_audited),
            "violations": list(audit.violations),
            "passed": audit.passed,
            "audited_this_run": audit.audited_this_run,
            "last_full_pass": audit.last_full_pass,
        },
        "leak": {
            "passed": leak.passed,
            "cutoffs_checked": leak.cutoffs_checked,
            "violations": list(leak.violations),
        },
        "deltas": [
            {
                "agent_id": delta.agent_id,
                "metric": delta.metric,
                "prior": delta.prior,
                "no_memory": delta.no_memory,
                "delta": delta.delta,
                "ci": list(delta.ci) if delta.ci is not None else None,
                "reason": delta.reason,
            }
            for delta in numbers.deltas
        ],
        "pools": [
            {
                "agent_id": pool.agent_id,
                "cases": pool.cases,
                "attributed": pool.attributed,
                "known_token_outcomes": pool.known,
                "dropped_no_outcome": pool.dropped,
                "skips": {arm: count for arm, count in pool.skipped},
            }
            for pool in numbers.pools
        ],
        "absent": [{"id": agent.id, "reason": agent.reason} for agent in numbers.absent],
    }


def _settled(case: Any) -> bool:
    outcome = case.outcome
    return isinstance(outcome, Outcome) and outcome.status != "pending"


def _recalled_rules(case: Any) -> int:
    if case.recalled is None:
        return 0
    return sum(1 for item in case.recalled.retrieved if item.type == "rule")


def _delta(agent_id: str, report: EvalSummary) -> AgentDelta:
    values = {arm.name: arm.metrics.get(DELTA_METRIC) for arm in report.arms}
    prior = values.get(TREATMENT)
    no_memory = values.get(BASELINE)
    delta = None if prior is None or no_memory is None else float(prior) - float(no_memory)
    paired = report.deltas.get(PAIRED_KEY) or {}
    low, high = paired.get("ci_low"), paired.get("ci_high")
    ci = None if low is None or high is None else (float(low), float(high))
    return AgentDelta(
        agent_id=agent_id,
        metric=DELTA_METRIC,
        prior=None if prior is None else float(prior),
        no_memory=None if no_memory is None else float(no_memory),
        delta=delta,
        ci=ci,
        reason=(
            DELTA_NULL_REASON
            if delta is None
            else CI_REASON
            if ci is None
            else _paired_reason(paired, report)
        ),
    )


def _paired_reason(paired: dict[str, Any], report: EvalSummary) -> str:
    """Say what the interval was taken over, so a degenerate interval reads as a measurement."""
    return (
        f"the eval's paired read is {_number(paired.get('mean_excess_pct'))}"
        f" with a bootstrapped interval over decision days;"
        f" {len(report.disagreements)} decision(s) differ between the arms"
    )


def _pool(agent_id: str, pool: tuple[Any, ...], summary: EvalSummary, clock: datetime) -> PoolCounts:
    """A mean can only average cases that carry an excess; say how many the pool has and what it skipped."""
    held = tuple(case for case in pool if as_utc(case.decided_at) <= clock)
    attributed = sum(1 for case in held if excess(case) is not None)
    known = sum(1 for case in held if _known_return(case))
    skipped = tuple(
        (arm.name, int(arm.metrics.get("skip_count") or 0))
        for arm in summary.arms
        if arm.name in (BASELINE, TREATMENT)
    )
    return PoolCounts(
        agent_id=agent_id,
        cases=len(held),
        attributed=attributed,
        known=known,
        skipped=skipped,
    )


def _known_return(case: Any) -> bool:
    """A stored outcome whose decision return came from the case's own prices, not a superseded read."""
    attribution = getattr(getattr(case, "outcome", None), "attribution", None)
    return attribution is not None and attribution.decision_return_pct is not None


def _number(value: float | None) -> str:
    return "-" if value is None else format(value, ".6g")


def _interval(ci: tuple[float, float] | None) -> str:
    return "null" if ci is None else f"[{_number(ci[0])}, {_number(ci[1])}]"


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _stamp(audit: ReplayAudit) -> str:
    """When a full pass last covered this set, naming the run itself if it was one."""
    for candidate in (audit.last_full_pass, audit.finished_at):
        if candidate:
            return format_utc(as_utc(datetime.fromisoformat(candidate)))
    return "never"
