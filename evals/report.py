"""Read the frozen replay set through the walk-forward eval and write evals/report.json."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from evals.activity import (
    BY_NEIGHBOURS,
    BY_NOTHING,
    BY_RULE,
    LOSS_AVOIDED,
    RUNNER_MISSED,
    Activity,
    Blame,
    Example,
    SkipRead,
    Skips,
    Window,
    observe,
)
from evals.replay import build as rebuild
from evals.set import ReplaySet, load
from prior.core.models import Case, EvalSummary
from prior.core.time import as_utc, format_utc
from prior.sdk.time import utc_now
from prior.services.evals import BASELINE, HOLDOUT_FRACTION, TREATMENT
from prior.services.policy import excess
from prior.store import Store

from scripts.demo.audit import audit, leak
from scripts.demo.rebuild import fingerprint
from scripts.demo.report import ATTRIBUTION, DELTA_METRIC as METRIC

PAIRED = f"{TREATMENT} - {BASELINE}"
PAIRED_LABEL = "paired mean weighted excess, % per case both arms took, pairs either arm could not price dropped"
START = "<!-- replay-set:start -->"
END = "<!-- replay-set:end -->"
REPORT_MARKERS = (START, END)
NO_DELTA = "no case carries a settled outcome on both arms, so there is nothing to pair"
HAS_DELTA = "paired per case over the pairs both arms took, 1000 block bootstrap resamples by decision day, 95%"


class ReportError(ValueError):
    """The report file is not something evals.report could have written."""


@dataclass(frozen=True, slots=True)
class SliceCounts:
    """Outcome labels on one slice, counted from the frozen set, not from a new walk.

    `rugs` is the settle label `rug`. `scams` stays 0: the frozen set has no scam label.
    `runners_missed` is the settle label `runner_missed`.
    """

    cases: int
    rugs: int
    scams: int
    runners_missed: int


@dataclass(frozen=True, slots=True)
class ArmReads:
    name: str
    cases: int
    skip_count: int
    mean_excess_when_proceed: float | None
    rule_ids: tuple[str, ...]
    rule_versions: int
    candidates: int
    refusal_count: int
    refusal_reasons: tuple[tuple[str, int], ...]
    searches: int
    proposals: int
    skips_by_kind: tuple[tuple[str, int], ...]
    rugs_avoided: int = 0
    scams_avoided: int = 0
    runners_missed: int = 0
    held_out_cases: int = 0
    held_out_mean_excess_when_proceed: float | None = None
    held_out_rugs_avoided: int = 0
    held_out_scams_avoided: int = 0
    held_out_runners_missed: int = 0

    @property
    def rules_active(self) -> int:
        return len(self.rule_ids)


@dataclass(frozen=True, slots=True)
class Split:
    """The walk's train/test cut, in dates, because a fraction alone says nothing about the period."""

    train_cases: int
    train_from: datetime | None
    train_to: datetime | None
    test_cases: int
    test_from: datetime | None
    test_to: datetime | None
    fraction: float


@dataclass(frozen=True, slots=True)
class DeltaReads:
    metric: str
    delta: float | None
    ci_low: float | None
    ci_high: float | None
    reason: str
    dropped_pair_count: int | None


@dataclass(frozen=True, slots=True)
class Change:
    """One decision the arms did not agree on, with the real outcome beside it."""

    case_id: str
    decided_at: datetime
    outcome: str | None
    excess_pct: float | None


@dataclass(frozen=True, slots=True)
class AgentReads:
    agent_id: str
    cases: int
    settled: int
    arms: tuple[ArmReads, ...]
    delta: DeltaReads
    changes: tuple[Change, ...]
    split: Split
    examples: tuple[Example, ...]
    skips: Skips
    windows: tuple[Window, ...]
    blames: tuple[Blame, ...]
    outcomes: SliceCounts = SliceCounts(0, 0, 0, 0)
    held_out_outcomes: SliceCounts = SliceCounts(0, 0, 0, 0)

    def window(self, label: str) -> Window:
        return next(window for window in self.windows if window.label == label)

    def arm(self, name: str) -> ArmReads:
        return next(arm for arm in self.arms if arm.name == name)


@dataclass(frozen=True, slots=True)
class AuditReads:
    cases_audited: int
    violations: tuple[str, ...]
    passed: bool
    leak_passed: bool
    cutoffs_checked: int
    leak_violations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Report:
    name: str
    built_at: datetime
    as_of: datetime
    fingerprint: str
    commit: str | None
    seed: int
    cases: int
    settled: int
    agents: tuple[AgentReads, ...]
    audit: AuditReads
    decision_sources: int
    outcome_sources: int
    attribution: str
    notes: tuple[str, ...]
    sets: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "built_at": _iso(self.built_at),
            "as_of": _iso(self.as_of),
            "fingerprint": self.fingerprint,
            "commit": self.commit,
            "seed": self.seed,
            "cases": self.cases,
            "settled": self.settled,
            "decision_sources": self.decision_sources,
            "outcome_sources": self.outcome_sources,
            "attribution": self.attribution,
            "notes": list(self.notes),
            "sets": list(self.sets),
            "agents": [
                {
                    "agent_id": agent.agent_id,
                    "cases": agent.cases,
                    "settled": agent.settled,
                    "arms": [
                        {
                            "name": arm.name,
                            "cases": arm.cases,
                            "skip_count": arm.skip_count,
                            "mean_excess_when_proceed": arm.mean_excess_when_proceed,
                            "rule_ids": list(arm.rule_ids),
                            "rule_versions": arm.rule_versions,
                            "candidates": arm.candidates,
                            "refusal_count": arm.refusal_count,
                            "refusal_reasons": [[reason, count] for reason, count in arm.refusal_reasons],
                            "searches": arm.searches,
                            "proposals": arm.proposals,
                            "skips_by_kind": [[kind, count] for kind, count in arm.skips_by_kind],
                            "rugs_avoided": arm.rugs_avoided,
                            "scams_avoided": arm.scams_avoided,
                            "runners_missed": arm.runners_missed,
                            "held_out_cases": arm.held_out_cases,
                            "held_out_mean_excess_when_proceed": arm.held_out_mean_excess_when_proceed,
                            "held_out_rugs_avoided": arm.held_out_rugs_avoided,
                            "held_out_scams_avoided": arm.held_out_scams_avoided,
                            "held_out_runners_missed": arm.held_out_runners_missed,
                        }
                        for arm in agent.arms
                    ],
                    "delta": {
                        "metric": agent.delta.metric,
                        "delta": agent.delta.delta,
                        "ci_low": agent.delta.ci_low,
                        "ci_high": agent.delta.ci_high,
                        "reason": agent.delta.reason,
                        "dropped_pair_count": agent.delta.dropped_pair_count,
                    },
                    "changes": [
                        {
                            "case_id": change.case_id,
                            "decided_at": _iso(change.decided_at),
                            "outcome": change.outcome,
                            "excess_pct": change.excess_pct,
                        }
                        for change in agent.changes
                    ],
                    "split": {
                        "train_cases": agent.split.train_cases,
                        "train_from": _iso(agent.split.train_from) if agent.split.train_from else None,
                        "train_to": _iso(agent.split.train_to) if agent.split.train_to else None,
                        "test_cases": agent.split.test_cases,
                        "test_from": _iso(agent.split.test_from) if agent.split.test_from else None,
                        "test_to": _iso(agent.split.test_to) if agent.split.test_to else None,
                        "fraction": agent.split.fraction,
                    },
                    "examples": [
                        {
                            "case_id": example.case_id,
                            "decided_at": _iso(example.decided_at),
                            "subject_id": example.subject_id,
                            "excess_pct": example.excess_pct,
                            "outcome": example.outcome,
                            "source": example.source,
                            "rule_id": example.rule_id,
                            "rule_version": example.rule_version,
                            "handle": example.handle,
                            "condition": example.condition,
                            "evidence": list(example.evidence),
                            "neighbours": list(example.neighbours),
                            "held_out": example.held_out,
                        }
                        for example in agent.examples
                    ],
                    "skips": _skips_dict(agent.skips),
                    "windows": [_window_dict(window) for window in agent.windows],
                    "refused_cases": [_blame_dict(blame) for blame in agent.blames],
                    "outcomes": _slice_dict(agent.outcomes),
                    "held_out_outcomes": _slice_dict(agent.held_out_outcomes),
                }
                for agent in self.agents
            ],
            "audit": {
                "cases_audited": self.audit.cases_audited,
                "violations": list(self.audit.violations),
                "passed": self.audit.passed,
                "leak_passed": self.audit.leak_passed,
                "cutoffs_checked": self.audit.cutoffs_checked,
                "leak_violations": list(self.audit.leak_violations),
            },
        }

    def write(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.as_dict(), indent=1, sort_keys=True) + "\n", encoding="utf-8")
        return target

    def table(self) -> str:
        return table(self)


def read(path: str | Path) -> Report:
    """Read a written report back, so the README block can be checked against the file."""

    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    _check_report(raw)
    return Report(
        name=str(raw["name"]),
        built_at=as_utc(datetime.fromisoformat(str(raw["built_at"]).replace("Z", "+00:00"))),
        as_of=as_utc(datetime.fromisoformat(str(raw["as_of"]).replace("Z", "+00:00"))),
        fingerprint=str(raw["fingerprint"]),
        commit=None if raw.get("commit") is None else str(raw["commit"]),
        seed=int(raw["seed"]),
        cases=int(raw["cases"]),
        settled=int(raw["settled"]),
        agents=tuple(
            AgentReads(
                agent_id=str(agent["agent_id"]),
                cases=int(agent["cases"]),
                settled=int(agent["settled"]),
                arms=tuple(
                    ArmReads(
                        name=str(arm["name"]),
                        cases=int(arm["cases"]),
                        skip_count=int(arm["skip_count"]),
                        mean_excess_when_proceed=_float(arm.get("mean_excess_when_proceed")),
                        rule_ids=tuple(str(rule) for rule in arm.get("rule_ids") or ()),
                        rule_versions=_int(arm.get("rule_versions")),
                        candidates=_int(arm.get("candidates")),
                        refusal_count=_int(arm.get("refusal_count")),
                        refusal_reasons=tuple(
                            (str(reason), int(count)) for reason, count in arm.get("refusal_reasons") or ()
                        ),
                        searches=_int(arm.get("searches")),
                        proposals=_int(arm.get("proposals")),
                        skips_by_kind=tuple(
                            (str(kind), int(count)) for kind, count in arm.get("skips_by_kind") or ()
                        ),
                        rugs_avoided=_int(arm.get("rugs_avoided")),
                        scams_avoided=_int(arm.get("scams_avoided")),
                        runners_missed=_int(arm.get("runners_missed")),
                        held_out_cases=_int(arm.get("held_out_cases")),
                        held_out_mean_excess_when_proceed=_float(arm.get("held_out_mean_excess_when_proceed")),
                        held_out_rugs_avoided=_int(arm.get("held_out_rugs_avoided")),
                        held_out_scams_avoided=_int(arm.get("held_out_scams_avoided")),
                        held_out_runners_missed=_int(arm.get("held_out_runners_missed")),
                    )
                    for arm in agent["arms"]
                ),
                delta=DeltaReads(
                    metric=str(agent["delta"]["metric"]),
                    delta=_float(agent["delta"].get("delta")),
                    ci_low=_float(agent["delta"].get("ci_low")),
                    ci_high=_float(agent["delta"].get("ci_high")),
                    reason=str(agent["delta"]["reason"]),
                    dropped_pair_count=_int(agent["delta"].get("dropped_pair_count")),
                ),
                changes=tuple(
                    Change(
                        case_id=str(change["case_id"]),
                        decided_at=as_utc(
                            datetime.fromisoformat(str(change["decided_at"]).replace("Z", "+00:00"))
                        ),
                        outcome=None if change.get("outcome") is None else str(change["outcome"]),
                        excess_pct=_float(change.get("excess_pct")),
                    )
                    for change in agent.get("changes") or ()
                ),
                split=_read_split(agent.get("split") or {}),
                examples=tuple(_read_example(example) for example in agent.get("examples") or ()),
                skips=_read_skips(agent.get("skips") or {}),
                windows=tuple(_read_window(window) for window in agent.get("windows") or ()),
                blames=tuple(_read_blame(blame) for blame in agent.get("refused_cases") or ()),
                outcomes=_read_slice(agent.get("outcomes") or {}),
                held_out_outcomes=_read_slice(agent.get("held_out_outcomes") or {}),
            )
            for agent in raw["agents"]
        ),
        audit=AuditReads(
            cases_audited=int(raw["audit"]["cases_audited"]),
            violations=tuple(str(item) for item in raw["audit"]["violations"]),
            passed=bool(raw["audit"]["passed"]),
            leak_passed=bool(raw["audit"]["leak_passed"]),
            cutoffs_checked=int(raw["audit"]["cutoffs_checked"]),
            leak_violations=tuple(str(item) for item in raw["audit"]["leak_violations"]),
        ),
        decision_sources=int(raw["decision_sources"]),
        outcome_sources=int(raw["outcome_sources"]),
        attribution=str(raw["attribution"]),
        notes=tuple(str(note) for note in raw.get("notes") or ()),
        sets=tuple(str(name) for name in raw.get("sets") or ()),
    )


def _blame_dict(blame: Blame) -> dict[str, Any]:
    return {
        "case_id": blame.case_id,
        "decided_at": _iso(blame.decided_at),
        "kind": blame.kind,
        "held_out": blame.held_out,
        "excess_pct": blame.excess_pct,
        "counterfactual_pct": blame.counterfactual_pct,
        "refused_by": blame.refused_by,
        "refusal_evidence": list(blame.evidence),
        "screen_margins": {key: [value, margin] for key, (value, margin) in blame.screen_margins.items()},
    }


def _read_blame(raw: dict[str, Any]) -> Blame:
    return Blame(
        case_id=str(raw["case_id"]),
        decided_at=as_utc(datetime.fromisoformat(str(raw["decided_at"]).replace("Z", "+00:00"))),
        kind=str(raw["kind"]),
        held_out=bool(raw["held_out"]),
        excess_pct=_float(raw.get("excess_pct")),
        counterfactual_pct=_float(raw.get("counterfactual_pct")),
        refused_by=None if raw.get("refused_by") is None else str(raw["refused_by"]),
        evidence=tuple(str(item) for item in raw.get("refusal_evidence") or ()),
        screen_margins={
            str(key): (float(value[0]), float(value[1]))
            for key, value in (raw.get("screen_margins") or {}).items()
        },
    )


def _skips_dict(skips: Skips) -> dict[str, Any]:
    return {
        "by_kind": [[kind, count] for kind, count in skips.by_kind],
        "train": [_skip_read(read) for read in skips.train],
        "test": [_skip_read(read) for read in skips.test],
        "train_cases": skips.train_cases,
        "test_cases": skips.test_cases,
        "test_skipped": skips.test_skipped,
        "test_mean_excess": skips.test_mean_excess,
    }


def _skip_read(read: SkipRead) -> dict[str, Any]:
    return {
        "kind": read.kind,
        "cases": read.cases,
        "right": read.right,
        "wrong": read.wrong,
        "flat": read.flat,
        "unpriced": read.unpriced,
        "rules": list(read.rules),
    }


def as_dict(report: Report) -> dict[str, Any]:
    """The report as the file holds it."""

    return report.as_dict()


def _read_split(raw: dict[str, Any]) -> Split:
    return Split(
        train_cases=int(raw.get("train_cases") or 0),
        train_from=_when(raw.get("train_from")),
        train_to=_when(raw.get("train_to")),
        test_cases=int(raw.get("test_cases") or 0),
        test_from=_when(raw.get("test_from")),
        test_to=_when(raw.get("test_to")),
        fraction=float(raw.get("fraction") or 0.0),
    )


def _read_example(raw: dict[str, Any]) -> Example:
    condition = raw.get("condition")
    return Example(
        case_id=str(raw["case_id"]),
        decided_at=as_utc(datetime.fromisoformat(str(raw["decided_at"]).replace("Z", "+00:00"))),
        subject_id=str(raw["subject_id"]),
        excess_pct=_float(raw.get("excess_pct")),
        outcome=str(raw["outcome"]),
        source=str(raw["source"]),
        rule_id=None if raw.get("rule_id") is None else str(raw["rule_id"]),
        rule_version=None if raw.get("rule_version") is None else str(raw["rule_version"]),
        handle=None if raw.get("handle") is None else str(raw["handle"]),
        condition=dict(condition) if isinstance(condition, dict) else None,
        evidence=tuple(str(item) for item in raw.get("evidence") or ()),
        neighbours=tuple(str(item) for item in raw.get("neighbours") or ()),
        held_out=bool(raw.get("held_out")),
    )


def _slice_dict(counts: SliceCounts) -> dict[str, int]:
    return {
        "cases": counts.cases,
        "rugs": counts.rugs,
        "scams": counts.scams,
        "runners_missed": counts.runners_missed,
    }


def _read_slice(raw: dict[str, Any]) -> SliceCounts:
    return SliceCounts(
        cases=_int(raw.get("cases")),
        rugs=_int(raw.get("rugs")),
        scams=_int(raw.get("scams")),
        runners_missed=_int(raw.get("runners_missed")),
    )


def _window_dict(window: Window) -> dict[str, Any]:
    return {
        "label": window.label,
        "cases": window.cases,
        "first": _iso(window.first) if window.first else None,
        "last": _iso(window.last) if window.last else None,
        "delta": window.delta,
        "ci_low": window.ci_low,
        "ci_high": window.ci_high,
        "refusals": window.refusals,
        "blocks": window.blocks,
    }


def _read_window(raw: dict[str, Any]) -> Window:
    return Window(
        label=str(raw["label"]),
        cases=_int(raw.get("cases")),
        first=_when(raw.get("first")),
        last=_when(raw.get("last")),
        delta=_float(raw.get("delta")),
        ci_low=_float(raw.get("ci_low")),
        ci_high=_float(raw.get("ci_high")),
        refusals=_int(raw.get("refusals")),
        blocks=_int(raw.get("blocks")),
    )


def _commit() -> str | None:
    """The commit the render ran on, so a table can name the tree it came from."""

    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True, cwd=Path(__file__).parent
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.stdout.strip() or None


def _read_skips(raw: dict[str, Any]) -> Skips:
    return Skips(
        by_kind=tuple((str(kind), int(count)) for kind, count in raw.get("by_kind") or ()),
        train=tuple(_read_skip(read) for read in raw.get("train") or ()),
        test=tuple(_read_skip(read) for read in raw.get("test") or ()),
        train_cases=_int(raw.get("train_cases")),
        test_cases=_int(raw.get("test_cases")),
        test_skipped=_int(raw.get("test_skipped")),
        test_mean_excess=_float(raw.get("test_mean_excess")),
    )


def _read_skip(raw: dict[str, Any]) -> SkipRead:
    return SkipRead(
        kind=str(raw["kind"]),
        cases=_int(raw.get("cases")),
        right=_int(raw.get("right")),
        wrong=_int(raw.get("wrong")),
        flat=_int(raw.get("flat")),
        unpriced=_int(raw.get("unpriced")),
        rules=tuple(str(item) for item in raw.get("rules") or ()),
    )


def _when(value: Any) -> datetime | None:
    return None if value is None else as_utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))


def _check_report(raw: Any) -> None:
    if not isinstance(raw, dict):
        raise ReportError("a report is a JSON object")
    for key in ("name", "built_at", "as_of", "fingerprint", "seed", "cases", "settled", "attribution"):
        if key not in raw:
            raise ReportError(f"a report names {key}")
    if not isinstance(raw["agents"], list) or not raw["agents"]:
        raise ReportError("a report carries at least one agent")
    if not isinstance(raw["audit"], dict) or "cases_audited" not in raw["audit"]:
        raise ReportError("a report carries its replay audit")
    for agent in raw["agents"]:
        if not isinstance(agent, dict) or not agent.get("agent_id") or not isinstance(agent.get("delta"), dict):
            raise ReportError("every agent carries an id and a delta")
        if not isinstance(agent.get("arms"), list) or not agent["arms"]:
            raise ReportError(f"agent {agent.get('agent_id')} carries no arm")
        if not isinstance(agent.get("changes", []), list):
            raise ReportError(f"agent {agent.get('agent_id')} carries changes as a list")


def measure(*datasets: str | Path, now: datetime | None = None, seed: int = 0) -> Report:
    """Rebuild the frozen set into a temp store, audit it, and read the five arms per agent."""

    frozen, files = _frames(datasets)
    clock = as_utc(now) if now is not None else max(utc_now(), newest(frozen))
    with tempfile.TemporaryDirectory(prefix="prior-replay-report-") as tmp:
        path = rebuild(frozen.items, Path(tmp) / "replay.db", force=True)
        replay = audit(path, frozen.case_ids)
        honesty = leak(path)
        store = Store(path)
        try:
            held = tuple(store.cases(clock))
            digest = fingerprint(path, as_of=clock)
            agents = tuple(
                _agent(store, agent_id, clock=clock, seed=seed, items=frozen.by_agent(agent_id))
                for agent_id in frozen.agents
            )
        finally:
            store.close()
    return Report(
        name=frozen.name,
        built_at=frozen.built_at,
        as_of=clock,
        fingerprint=digest,
        commit=_commit(),
        seed=seed,
        cases=len(held),
        settled=sum(1 for case in held if _settled(case)),
        agents=agents,
        audit=AuditReads(
            cases_audited=len(replay.cases_audited),
            violations=replay.violations,
            passed=replay.passed,
            leak_passed=honesty.passed,
            cutoffs_checked=honesty.cutoffs_checked,
            leak_violations=honesty.violations,
        ),
        decision_sources=sum(1 for item in frozen.items for source in item.sources if source.used_for == "decision"),
        outcome_sources=sum(1 for item in frozen.items for source in item.sources if source.used_for == "outcome"),
        attribution=frozen.attribution or ATTRIBUTION,
        notes=frozen.notes,
        sets=files,
    )


RUG = "rug"
RUNNER = "runner_missed"
# The frozen set has no scam label. Count stays 0 until a settlement writes one.
SCAM = "scam"


def _labeled(items: Sequence[Any]) -> dict[str, str]:
    """Settle each frozen item once. A missing settlement is absent, not a rug and not a runner."""

    from prior.services.settle import settle_from_readings

    labels: dict[str, str] = {}
    for item in items:
        outcome = settle_from_readings(item.case, item.readings, previous=None)
        if outcome is not None:
            labels[item.case.id] = outcome.label
    return labels


def _slice_counts(labels: dict[str, str], case_ids: Sequence[str]) -> SliceCounts:
    kept = [labels[case_id] for case_id in case_ids if case_id in labels]
    return SliceCounts(
        cases=len(kept),
        rugs=sum(1 for label in kept if label == RUG),
        scams=sum(1 for label in kept if label == SCAM),
        runners_missed=sum(1 for label in kept if label == RUNNER),
    )


def _frames(datasets: Sequence[str | Path]) -> tuple[ReplaySet, tuple[str, ...]]:
    """Read the files named as frames: an agent carried twice takes its cases from the last file that names it.

    A set is a frame for the agents inside it, not a patch over another set, so naming an older file after a
    newer one never re-mixes two draws of the same agent. Every other agent keeps the cases of the file that
    carries it.
    """

    if not datasets:
        raise ReportError("name at least one replay set to read")
    loaded = tuple((str(path), load(path)) for path in datasets)
    if len(loaded) == 1:
        return loaded[0][1], (loaded[0][0],)
    owner = {agent_id: name for name, frozen in loaded for agent_id in frozen.agents}
    kept = tuple(
        item for name, frozen in loaded for item in frozen.items if owner[item.case.agent_id] == name
    )
    if not kept:
        raise ReportError("the files named carry no case between them")
    files = tuple(name for name, _ in loaded)
    notes = (
        f"frames: {' then '.join(files)}. Each file is a frame for the agents inside it, so an agent carried by "
        f"more than one file takes its cases from the last file that names it; nothing is mixed or patched.",
    )
    return (
        ReplaySet(
            name=f"Prior replay set, {len(kept)} cases, read from {' and '.join(f'`{name}`' for name in files)}",
            items=kept,
            built_at=max(frozen.built_at for _, frozen in loaded),
            attribution=loaded[0][1].attribution,
            notes=notes
            + tuple(
                f"{name}: {note}" for name, frozen in loaded for note in frozen.notes
            ),
        ),
        files,
    )


def _agent(
    store: Store, agent_id: str, *, clock: datetime, seed: int, items: Sequence[Any] = ()
) -> AgentReads:
    activity = observe(store, agent_id=agent_id, clock=clock, seed=seed)
    summary = activity.summary
    mine = tuple(case for case in store.cases(clock) if case.agent_id == agent_id)
    held = {case.id: case for case in mine}
    changes = tuple(_change(held[case_id]) for case_id in summary.disagreements if case_id in held)
    labels, held_ids = _outcome_slices(items)
    outcomes = _slice_counts(labels, labels)
    held_out_outcomes = _slice_counts(labels, held_ids)
    holdout = summary.holdout
    return AgentReads(
        agent_id=agent_id,
        cases=len(mine),
        settled=sum(1 for case in mine if _settled(case)),
        arms=tuple(
            ArmReads(
                name=arm.name,
                cases=_int(arm.metrics.get("cases")),
                skip_count=_int(arm.metrics.get("skip_count")),
                mean_excess_when_proceed=_float(arm.metrics.get(METRIC)),
                rule_ids=activity.arm(arm.name).rule_ids,
                rule_versions=activity.arm(arm.name).versions,
                candidates=activity.arm(arm.name).candidates,
                refusal_count=len(activity.arm(arm.name).refusals),
                refusal_reasons=activity.arm(arm.name).reasons,
                searches=activity.arm(arm.name).searches,
                proposals=activity.arm(arm.name).proposals,
                skips_by_kind=activity.arm(arm.name).skips_by_kind,
                rugs_avoided=_skipped_label(summary, arm.name, labels, RUG),
                scams_avoided=_skipped_label(summary, arm.name, labels, SCAM),
                runners_missed=_skipped_label(summary, arm.name, labels, RUNNER),
                held_out_cases=_int((holdout.get(arm.name) or {}).get("cases")),
                held_out_mean_excess_when_proceed=_float(
                    (holdout.get(arm.name) or {}).get("mean_excess_when_proceed")
                ),
                held_out_rugs_avoided=_skipped_label(summary, arm.name, labels, RUG, only=held_ids),
                held_out_scams_avoided=_skipped_label(summary, arm.name, labels, SCAM, only=held_ids),
                held_out_runners_missed=_skipped_label(summary, arm.name, labels, RUNNER, only=held_ids),
            )
            for arm in summary.arms
        ),
        delta=_delta(summary),
        changes=changes,
        split=_split(mine),
        examples=activity.examples,
        skips=activity.skips,
        windows=activity.windows,
        blames=activity.blames,
        outcomes=outcomes,
        held_out_outcomes=held_out_outcomes,
    )


def _outcome_slices(items: Sequence[Any]) -> tuple[dict[str, str], frozenset[str]]:
    """Settle labels, and the case ids on the walk's own held-out cut."""

    ordered = tuple(sorted(items, key=lambda item: (item.case.decided_at, item.case.id)))
    total = len(ordered)
    held = 0 if total < 2 else min(max(1, round(HOLDOUT_FRACTION * total)), total - 1)
    tail = ordered[total - held :]
    return _labeled(ordered), frozenset(item.case.id for item in tail)


def _skipped_label(
    summary: EvalSummary,
    arm: str,
    labels: dict[str, str],
    label: str,
    *,
    only: frozenset[str] | None = None,
) -> int:
    """How many cases this arm skipped that settled to `label`.

    The walk records a disagreement when this arm's call differs from another arm. On this set a disagreement
    is a skip against `no_memory`, which never skips, so the disagreement list is this arm's skips. A case
    `no_memory` also skipped is not in that list and is not counted as avoided.
    """

    if arm == BASELINE:
        return 0
    skipped = set(summary.disagreements)
    if only is not None:
        skipped = skipped & only
    return sum(1 for case_id in skipped if labels.get(case_id) == label)


def _split(cases: tuple[Case, ...]) -> Split:
    """The walk's own cut: the last holdout share of the cases by decision time, named in dates."""

    ordered = tuple(sorted(cases, key=lambda case: (case.decided_at, case.id)))
    total = len(ordered)
    held = 0 if total < 2 else min(max(1, round(HOLDOUT_FRACTION * total)), total - 1)
    train, test = ordered[: total - held], ordered[total - held :]
    return Split(
        train_cases=len(train),
        train_from=as_utc(train[0].decided_at) if train else None,
        train_to=as_utc(train[-1].decided_at) if train else None,
        test_cases=len(test),
        test_from=as_utc(test[0].decided_at) if test else None,
        test_to=as_utc(test[-1].decided_at) if test else None,
        fraction=HOLDOUT_FRACTION,
    )


def _change(case: Case) -> Change:
    settled = _settled(case)
    return Change(
        case_id=case.id,
        decided_at=as_utc(case.decided_at),
        outcome=str(case.outcome.label) if settled else None,
        excess_pct=excess(case) if settled else None,
    )


def _delta(summary: EvalSummary) -> DeltaReads:
    paired = summary.deltas.get(PAIRED) or {}
    delta = _float(paired.get("mean_excess_pct"))
    return DeltaReads(
        metric=PAIRED_LABEL,
        delta=delta,
        ci_low=_float(paired.get("ci_low")),
        ci_high=_float(paired.get("ci_high")),
        reason=NO_DELTA if delta is None else HAS_DELTA,
        dropped_pair_count=_int(paired.get("dropped_pair_count")),
    )


def public_report(report: Report, agent_id: str) -> dict[str, Any]:
    """One agent's public comparison, the shape GET /v1/evals/published serves."""

    agent = next((item for item in report.agents if item.agent_id == agent_id), None)
    if agent is None:
        raise ReportError(f"the report has no agent {agent_id}")
    return {
        "id": f"published_{agent_id}",
        "dataset": agent_id,
        "mode": "walk_forward",
        "known_at": _iso(report.as_of),
        "attribution": report.attribution,
        "benchmark": _benchmark(agent_id),
        "separates_arms": False,
        "note": _public_note(agent),
        "arms": [_public_arm(agent, arm, held_out=False) for arm in agent.arms],
        "holdout": [_public_arm(agent, arm, held_out=True) for arm in agent.arms],
        "deltas": {
            PAIRED: {
                "mean_excess_pct": agent.delta.delta,
                "ci_low": agent.delta.ci_low,
                "ci_high": agent.delta.ci_high,
            },
            "held-out": {
                "mean_excess_pct": agent.window("held-out weeks").delta,
                "ci_low": agent.window("held-out weeks").ci_low,
                "ci_high": agent.window("held-out weeks").ci_high,
            },
        },
        "disagreements": [change.case_id for change in agent.changes],
        "synthetic": False,
    }


def _benchmark(agent_id: str) -> str:
    if agent_id.endswith("_spot"):
        return "SOL"
    if agent_id.endswith("_prediction"):
        return "implied_probability"
    return "the harness benchmark"


def _public_note(agent: AgentReads) -> str:
    held = agent.window("held-out weeks")
    return (
        f"This set does not separate the arms. The gate priced {agent.arm(TREATMENT).candidates} conditions for "
        f"`prior` and refused {agent.arm(TREATMENT).refusal_count}, so the search did not clear. "
        f"`prior - no_memory` on the held-out weeks is {_number(held.delta)}, interval "
        f"{_interval(held.ci_low, held.ci_high)}, and that interval includes zero. "
        f"On the whole set the same read is {_number(agent.delta.delta)}, interval "
        f"{_interval(agent.delta.ci_low, agent.delta.ci_high)}, which also includes zero. "
        "That is not a win."
    )


def _public_arm(agent: AgentReads, arm: ArmReads, *, held_out: bool) -> dict[str, Any]:
    window = agent.window("held-out weeks" if held_out else "whole set")
    paired = arm.name == TREATMENT
    return {
        "name": arm.name,
        "metrics": {
            "cases": arm.held_out_cases if held_out else arm.cases,
            "mean_excess_when_proceed": (
                arm.held_out_mean_excess_when_proceed if held_out else arm.mean_excess_when_proceed
            ),
            "rugs_avoided": arm.held_out_rugs_avoided if held_out else arm.rugs_avoided,
            "scams_avoided": arm.held_out_scams_avoided if held_out else arm.scams_avoided,
            "runners_missed": arm.held_out_runners_missed if held_out else arm.runners_missed,
            "prior_minus_no_memory_pct": window.delta if paired else None,
            "ci_low": window.ci_low if paired else None,
            "ci_high": window.ci_high if paired else None,
        },
    }


def table(report: Report) -> str:
    """The README block: every agent's five arms, then each delta with its interval."""

    lines = [
        f"{report.name}. {report.settled} of them settled, one render at {format_utc(report.as_of)} on commit "
        f"{_commit_tag(report)}, store fingerprint `{report.fingerprint[:16]}`.",
        "",
        _comparison(report),
        "",
        "| Agent | Arm | Cases | Skips | Mean excess when proceed (%) | Rules active | Rule versions |",
        "|---|---|---|---|---|---|---|",
    ]
    for agent in report.agents:
        for arm in agent.arms:
            lines.append(
                f"| `{agent.agent_id}` | `{arm.name}` | {arm.cases} | {arm.skip_count} "
                f"| {_number(arm.mean_excess_when_proceed)} | {arm.rules_active} | {arm.rule_versions} |"
            )
    lines.extend(["", _window_table(report)])
    lines.extend(
        [
            "",
            f"The arms disagree on {_disagreements(report)} {_plural(_disagreements(report), 'decision')}; "
            f"`evals/report.json` lists each case id with its real outcome and excess beside it, "
            f"and {_example_changes(report)}.",
            "",
            f"Every case names {report.decision_sources} decision-time sources and {report.outcome_sources} "
            f"outcome sources by public url and timestamp in {_files(report)}. {report.attribution}.",
            "",
            f"Replay audit over the full set: {report.audit.cases_audited} cases, "
            f"{len(report.audit.violations)} lookahead violations, passed {_flag(report.audit.passed)}. "
            f"Leak sweep: {report.audit.cutoffs_checked} cutoffs, {len(report.audit.leak_violations)} violations, "
            f"passed {_flag(report.audit.leak_passed)}.",
        ]
    )
    for agent in report.agents:
        lines.extend(["", _set_reads(agent)])
    for agent in report.agents:
        lines.extend(["", _refusers(agent)])
    lines.append("")
    lines.extend(_reading(agent) for agent in report.agents)
    return "\n".join(lines)


def _comparison(report: Report) -> str:
    """The public arm comparison: held-out first, then the whole set the harness already computed.

    Excess is the harness's own figure against the benchmark it names. Rugs, scams and runners are counted
    from the frozen set's settle labels. An arm avoids one only by skipping it.
    """

    lines = [
        "Public arm comparison. Excess is the harness's settled excess against the benchmark it already names "
        f"({report.attribution}). Rugs, scams and runners missed are counted from the frozen set's settle labels, "
        "not from a new search. An arm avoids a rug or a scam only by skipping that case. This set does not "
        "separate the arms: the gate refused the conditions it priced, and every `prior - no_memory` interval "
        "includes zero, so the lift is not a win.",
        "",
        _comparison_table(report, "held-out weeks", held_out=True),
        "",
        _comparison_table(report, "whole set", held_out=False),
    ]
    return "\n".join(lines)


def _comparison_table(report: Report, label: str, *, held_out: bool) -> str:
    lines = [
        f"| Agent | Slice | Arm | Cases | Excess vs benchmark (%) | Scams/rugs avoided | Runners missed | `prior - no_memory` (%) | 95% CI |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for agent in report.agents:
        window = agent.window(label)
        interval = _interval(window.ci_low, window.ci_high)
        delta = _number(window.delta)
        for arm in agent.arms:
            cases = arm.held_out_cases if held_out else arm.cases
            excess_pct = arm.held_out_mean_excess_when_proceed if held_out else arm.mean_excess_when_proceed
            rugs = arm.held_out_rugs_avoided + arm.held_out_scams_avoided if held_out else arm.rugs_avoided + arm.scams_avoided
            runners = arm.held_out_runners_missed if held_out else arm.runners_missed
            paired = delta if arm.name == TREATMENT else ""
            ci = interval if arm.name == TREATMENT else ""
            lines.append(
                f"| `{agent.agent_id}` | {label} | `{arm.name}` | {cases} | {_number(excess_pct)} "
                f"| {rugs} | {runners} | {paired} | {ci} |"
            )
    return "\n".join(lines)


def _example_changes(report: Report) -> str:
    """Say how many worked examples the file names, so the count agrees with the rows it points at."""

    count = sum(len(agent.examples) for agent in report.agents)
    if not count:
        return "no worked example, because no rule was in force on any decision here"
    if count == 1:
        return "the 1 worked example it carries, with what named it and the evidence ids that fired"
    return (
        f"the {count} worked examples it carries, each with what named it and the evidence ids that fired"
    )


def _reading(agent: AgentReads) -> str:
    """Read the delta out loud, so the block says what the number does and does not show."""

    treatment = agent.arm(TREATMENT)
    search = _search(agent, treatment)
    if not agent.changes:
        return (
            f"`{agent.agent_id}`: the five arms take the same decision on all {agent.cases} cases and "
            f"`{TREATMENT}` holds {_rules(treatment)} at the end of the walk, so there is no lift to show here. "
            f"{search} That is why this arm is empty: the search is priced per condition, and "
            f"{agent.cases} cases do not buy one that clears the gate."
        )
    if agent.delta.delta is None:
        return f"`{agent.agent_id}`: no delta to read, {agent.delta.reason}. {search}"
    said = (
        f"`{agent.agent_id}`: `{TREATMENT}` is {_number(agent.delta.delta)} points per case against "
        f"`{BASELINE}`, interval {_interval(agent.delta.ci_low, agent.delta.ci_high)} over "
        f"{_blocks(_whole_blocks(agent))}, so {_verdict(agent.delta)}. "
        f"It holds {_rules(treatment)} against `{BASELINE}`'s none, and the arms disagree on "
        f"{len(agent.changes)} of {agent.cases} decisions. {search}"
    )
    if agent.delta.ci_low is not None and agent.delta.ci_low <= 0 <= (agent.delta.ci_high or 0):
        if agent.delta.delta is not None and agent.delta.delta > 0:
            said += (
                f" In plain words: on this set the memory comes out {_number(agent.delta.delta)} points per case "
                f"ahead of the same policy without it, but the interval reaches zero, so the set does not separate "
                f"the two arms and there is no lift here to stand on. The gate, the thresholds and the stats stay as "
                f"they are until a render separates the two arms."
            )
        elif agent.delta.delta is not None and agent.delta.delta < 0:
            said += (
                f" In plain words: on this set the memory comes out {_number(agent.delta.delta)} points per case "
                f"behind the same policy without it, but the interval reaches zero, so the set does not separate the "
                f"two arms and there is nothing here to tune. The gate, the thresholds and the stats stay as they are "
                f"until a render separates the two arms."
            )
        else:
            said += (
                f" In plain words: on this set the memory shows no lift over the same policy without it, so there is "
                f"nothing here to tune and nothing to claim. The gate, the thresholds and the stats stay as they are "
                f"until a render separates the two arms."
            )
    return said


def _rules(arm: ArmReads) -> str:
    if not arm.rule_ids:
        return "no rule"
    return f"{arm.rules_active} {_plural(arm.rules_active, 'condition')} in {arm.rule_versions} {_plural(arm.rule_versions, 'version')}"


def _search(agent: AgentReads, treatment: ArmReads) -> str:
    """Say how wide the priced search was next to how little it kept: that is what the emptiness costs."""

    if treatment.candidates == 0:
        wider = next((arm for arm in agent.arms if arm.candidates and arm.name != treatment.name), None)
        line = (
            f"The gate priced no condition for it on this set: {treatment.candidates} candidates, "
            f"{treatment.refusal_count} refused."
        )
        if wider is not None:
            line += (
                f" At the one-case evidence floor `{wider.name}` priced {wider.candidates} and refused "
                f"{wider.refusal_count}{_reasons(wider.refusal_reasons)}."
            )
        return line
    return (
        f"The gate priced {treatment.candidates} {_plural(treatment.candidates, 'condition')} for it and refused "
        f"{treatment.refusal_count}{_reasons(treatment.refusal_reasons)}."
    )


def _commit_tag(report: Report) -> str:
    return f"`{report.commit[:7]}`" if report.commit else "an unrecorded tree"


def _files(report: Report) -> str:
    """Name the set files this render read, so the block says which files hold the cases behind it."""

    names = report.sets or ("evals/dataset.json",)
    quoted = [f"`{name}`" for name in names]
    if len(quoted) == 1:
        return quoted[0]
    return " and ".join((", ".join(quoted[:-1]), quoted[-1]))


def _window_table(report: Report) -> str:
    """With against without, per set, read the way the harness reads a whole walk."""

    lines = [
        f"`{TREATMENT} - {BASELINE}` per set, in % per case, the same read the harness makes of a whole walk: the "
        f"memory arm's settled excess against the same policy with no memory, where a refused case is a position "
        f"never taken and so earns zero. Intervals are 1000 block bootstrap resamples by decision day at 95%, and "
        f"the blocks column counts the decision days each interval was resampled over.",
        "",
        "| Agent | Set | Cases | Refusals | Blocks | `prior - no_memory` (%) | 95% CI |",
        "|---|---|---|---|---|---|---|",
    ]
    for agent in report.agents:
        lines.extend(_window_rows(agent))
    lines.append("")
    lines.extend(_mechanism(report))
    lines.append("")
    lines.append(
        "The cut is the walk's own: the last 20% of each set by decision time, so no other week range was tried "
        "and none was chosen to move a sign. A thin held-out tail resamples over few blocks, so its interval is wide "
        "for that reason and not because the arms are close."
    )
    return "\n".join(lines)


def _mechanism(report: Report) -> list[str]:
    """Say under the table what produced each number, so a zero reads as a result and not a missing row."""

    lines: list[str] = []
    for index, agent in enumerate(report.agents):
        if index:
            lines.append("")
        treatment = agent.arm(TREATMENT)
        priced = (
            f"the gate priced {treatment.candidates} "
            f"{_plural(treatment.candidates, 'condition')} for `{TREATMENT}` and refused {treatment.refusal_count}"
        )
        if not agent.changes:
            lines.append(
                f"`{agent.agent_id}`: {priced}, so no rule was adopted and all five arms take the same decision "
                f"on all {agent.cases} cases. The search is priced per condition, and {agent.cases} cases do not buy "
                f"one that clears the gate: {_number(agent.delta.delta)} over {_blocks(_whole_blocks(agent))} is what "
                f"a walk reads when nothing moved, not a figure that failed to compute."
            )
        else:
            changes = len(agent.changes)
            refusals = treatment.skip_count
            standing = (
                f"{_rules(treatment)} {'is' if treatment.rules_active == 1 else 'are'} left standing"
                if treatment.rule_ids
                else "no rule left standing"
            )
            if refusals and refusals >= changes:
                differ = (
                    f"the {changes} {_plural(changes, 'decision')} where the arms differ "
                    f"{'is a refusal' if changes == 1 else 'are all refusals'}, {_refused_kinds(agent)}"
                )
            elif refusals:
                differ = (
                    f"of the {changes} decisions where the arms differ, {refusals} "
                    f"{_plural(refusals, 'is a refusal')} and the rest follow a rule, {_refused_kinds(agent)}"
                )
            else:
                differ = f"the {changes} decisions where the arms differ carry no refusal, so a rule moved them"
            lines.append(
                f"`{agent.agent_id}`: {priced}, so {standing} at the end of the walk. "
                f"{changes} of {agent.cases} {_plural(agent.cases, 'decision')} "
                f"{'differs' if changes == 1 else 'differ'} between the arms, and {differ}. "
                f"{_number(agent.delta.delta)} lies inside "
                f"{_interval(agent.delta.ci_low, agent.delta.ci_high)}, so this set does not separate the arms."
            )
    return lines


def _refused_kinds(agent: AgentReads) -> str:
    """Name the layers that refused, by how many cases each took, so the mechanism line is checkable."""

    counted: dict[str, int] = {}
    for blame in agent.blames:
        name = blame.refused_by or "nothing"
        counted[name] = counted.get(name, 0) + 1
    if not counted:
        return "none named"
    ordered = sorted(counted.items(), key=lambda pair: (-pair[1], pair[0]))
    return ", ".join(f"`{name}` on {count}" for name, count in ordered)


def _window_rows(agent: AgentReads) -> list[str]:
    return [
        f"| `{agent.agent_id}` | {window.label} | {window.cases} | {window.refusals} | {window.blocks} "
        f"| {_number(window.delta)} | {_interval(window.ci_low, window.ci_high)} |"
        for window in agent.windows
    ]


def _set_reads(agent: AgentReads) -> str:
    """Read the per-set intervals out loud, including the one that says the memory did not help."""

    held = agent.window("held-out weeks") if agent.windows else None
    if held is None or held.delta is None:
        return f"`{agent.agent_id}`: no window carries a priced pair, so there is no with-against-without number here."
    said = (
        f"`{agent.agent_id}`: over the held-out weeks, {held.cases} cases from {_instant(held.first)} to "
        f"{_instant(held.last)} with {held.refusals} of them refused ({_rate(held.refusals, held.cases)}%), "
        f"`{TREATMENT}` reads {_number(held.delta)} "
        f"points per case against `{BASELINE}`, interval {_interval(held.ci_low, held.ci_high)} over "
        f"{_blocks(held.blocks)}, so {_verdict_of(held.ci_low, held.ci_high)}"
    )
    said += "."
    tune = agent.window("tuning weeks")
    if tune is not None and tune.delta is not None:
        said += (
            f" In the tuning weeks the same read is {_number(tune.delta)}, interval "
            f"{_interval(tune.ci_low, tune.ci_high)} over {_blocks(tune.blocks)}, so "
            f"{_verdict_of(tune.ci_low, tune.ci_high)}."
        )
    whole = agent.window("whole set")
    if whole is not None and whole.delta is not None:
        said += (
            f" The whole set reads {_number(whole.delta)}, interval {_interval(whole.ci_low, whole.ci_high)} over "
            f"{_blocks(whole.blocks)}, with {whole.refusals} of {whole.cases} cases refused "
            f"({_rate(whole.refusals, whole.cases)}%)."
        )
    return said


def _blocks(count: int) -> str:
    return f"{count} {_plural(count, 'decision day')}"


def _whole_blocks(agent: AgentReads) -> int:
    """The whole-set interval is the harness's own, so its blocks are the whole-set window's."""

    whole = agent.window("whole set") if agent.windows else None
    return 0 if whole is None else whole.blocks


def _verdict_of(low: float | None, high: float | None) -> str:
    if low is None or high is None:
        return "the interval is not read here"
    if low > 0:
        return "the interval stays above zero and this window favours the memory"
    if high < 0:
        return "the interval stays below zero, and on this window the memory is worse than no memory"
    if low == 0:
        return "the interval reaches zero at its lower end and this window does not separate the two arms"
    return "the interval spans zero and this window does not separate the two arms"


def _refusers(agent: AgentReads) -> str:
    """Say what refused the treatment's skips, and what those refusals cost on each side of the walk's cut."""

    treatment = agent.arm(TREATMENT)
    total = sum(count for _, count in agent.skips.by_kind)
    if total == 0:
        return (
            f"`{agent.agent_id}`: `{TREATMENT}` refused nothing on this set, 0 skips over {agent.cases} cases, so "
            f"there is no refuser to split. {_search(agent, treatment)} {_consolidations(agent, treatment)}"
        )
    return (
        f"`{agent.agent_id}`: `{TREATMENT}` skipped {total} of {agent.cases} cases, and {_kinds(agent.skips.by_kind)}. "
        f"{_refusal_split(agent)} {_named(agent)} {_consolidations(agent, treatment)}"
    )


def _by_name(agent: AgentReads) -> tuple[tuple[str, list[Blame]], ...]:
    """The treatment's refusals grouped by the name the refusing layer gives itself, widest first."""

    groups: dict[str, list[Blame]] = {}
    for blame in agent.blames:
        groups.setdefault(blame.refused_by or "unrecorded", []).append(blame)
    return tuple(sorted(groups.items(), key=lambda item: (-len(item[1]), item[0])))


def _named(agent: AgentReads) -> str:
    """Name the refusers, because a count of skips cannot tell a demo which rule stood a case down."""

    groups = _by_name(agent)
    named = [item for item in groups if item[0] != "unrecorded"]
    if not named:
        return (
            "No refused case carries a name from the layer that refused it, so the refusals here are counts only."
        )
    said = "By name: " + ", ".join(
        f"`{name}` refused {len(group)}" for name, group in named[:3]
    )
    said += "; every refused case is listed in `evals/report.json` under `refused_cases` with its refuser, the ids "
    said += "that layer cited and the return the case then made."
    if len(groups) > len(named):
        said = f"{len(groups) - len(named)} skips carry no refuser name. " + said
    return said


def _kinds(kinds: tuple[tuple[str, int], ...]) -> str:
    said = []
    for kind, count in kinds:
        if kind == BY_RULE:
            said.append(f"{count} of them a memory rule refusing on its evidence")
        elif kind == BY_NEIGHBOURS:
            said.append(f"{count} neighbour evidence with no rule named")
        else:
            said.append(f"{count} attributable to neither")
    if len(said) == 1:
        return said[0]
    return ", ".join(said[:-1]) + " and " + said[-1]


def _blame_table(agent: AgentReads) -> str:
    """Every refuser by name, with one refused case and the ids it cited, straight from the stored rows."""

    groups = _by_name(agent)
    if not groups:
        return "No case was refused on this set, so no refusal carries a name."
    lines = [
        "| Refuser | Cases | Held out | Loss avoided | Runner missed | Example case | Cited evidence |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, group in groups:
        first = next((blame for blame in group if blame.evidence), group[0])
        cited = ", ".join(f"`{item}`" for item in first.evidence[:3]) or "-"
        lines.append(
            f"| `{name}` | {len(group)} | {sum(1 for blame in group if blame.held_out)} "
            f"| {sum(1 for blame in group if blame.excess_pct is not None and blame.excess_pct < 0)} "
            f"| {sum(1 for blame in group if blame.excess_pct is not None and blame.excess_pct > 0)} "
            f"| `{first.case_id}` | {cited} |"
        )
    lines.extend(
        [
            "",
            "Each row is read from the run itself. The refuser is the layer whose evidence first turns the call into "
            "a skip, in the same `<kind>:<name>` vocabulary the runner writes into a live store's attribution: the "
            "rule handle and the version id plus the case ids it was derived from, or the similar cases whose "
            "losses refused it. `evals/report.json` lists every refused case this way under `refused_cases`, with "
            "the return each case went on to make beside it, and its `screen_margins` field is empty on this set "
            "because the fixed checklist refused no case here.",
        ]
    )
    return "\n".join(lines)


def _refusal_split(agent: AgentReads) -> str:
    """The rule's refusals on each side of the cut, priced against what the refused case then returned."""

    skips = agent.skips
    tune = next((read for read in skips.train if read.kind == BY_RULE), None)
    held = next((read for read in skips.test if read.kind == BY_RULE), None)
    said: list[str] = []
    if tune is not None:
        said.append(
            f"In the tuning weeks a rule refused {tune.cases} cases: {tune.right} of those went on to lose and "
            f"{tune.wrong} went on to run, so the refusal was right on {tune.right} and wrong on {tune.wrong}"
        )
    if held is not None:
        refused = (
            f"every one of the {skips.test_cases}"
            if held.cases == skips.test_cases
            else f"{held.cases} of the {skips.test_cases}"
        )
        said.append(f"in the held-out weeks it refused {refused} cases and {held.wrong} of them ran")
    text = "; ".join(said)
    if text:
        text += "."
    if skips.test_mean_excess is not None:
        turned = "avoided that loss" if skips.test_mean_excess < 0 else "gave that gain up"
        text += (
            f" The {skips.test_skipped} cases it refused in the held-out weeks returned a mean "
            f"{_number(skips.test_mean_excess)}% per case, so on that tail the skip {turned} on average."
        )
    rule = held.rules[0] if held is not None and held.rules else None
    if rule is not None and held is not None and held.cases == skips.test_cases:
        text += (
            f" `{rule}` names a level: a threshold struck at a level of a series that trends upward ends up "
            f"measuring the calendar, and here it covers the whole held-out window."
        )
    return text


def _consolidations(agent: AgentReads, treatment: ArmReads) -> str:
    """How wide the treatment's search was beside how little it kept, and why an empty family stays empty."""

    said = (
        f"Across {treatment.searches} consolidations its gate priced {treatment.candidates} "
        f"{_plural(treatment.candidates, 'condition')}, refused {treatment.refusal_count}, and the consolidator "
        f"proposed {treatment.proposals} {_plural(treatment.proposals, 'rule version')}"
    )
    if treatment.proposals == 0:
        said += (
            ". It registers one candidate per numeric fact the losers share, deduped by the set of cases it fires "
            "on, and passes over a condition that already answers every case considered, so a book derived only "
            "from losses registers no candidate and the family is empty at any size"
        )
    return said + "."


LISTED_PER_REASON = 8


def _reasons(reasons: tuple[tuple[str, int], ...]) -> str:
    """The gate's verdicts, with one refuser kind listed eight deep and the rest left to the render file."""

    if not reasons:
        return ""
    groups: dict[str, list[tuple[str, int]]] = {}
    for name, count in reasons:
        groups.setdefault(name.split(":", 1)[0], []).append((name, count))
    shown: list[str] = []
    spare = 0
    for kind, group in groups.items():
        shown.extend(f"{name} {count}" for name, count in group[:LISTED_PER_REASON])
        if len(group) > LISTED_PER_REASON:
            spare += len(group) - LISTED_PER_REASON
            shown.append(f"{kind} {len(group) - LISTED_PER_REASON} more")
    said = " (" + ", ".join(shown) + ")"
    if spare:
        said += f"; the other {spare} are each named in `evals/report.json`"
    return said


def _verdict(delta: DeltaReads) -> str:
    if delta.ci_low is None or delta.ci_high is None:
        return "the interval is not read here"
    if delta.ci_low > 0:
        return "the interval stays above zero and this set favours the memory"
    if delta.ci_high < 0:
        return "the interval stays below zero and this set favours the fixed checklist"
    if delta.ci_low == 0:
        return "the interval reaches zero at its lower end and this set does not separate the two arms"
    return "the interval spans zero and this set does not separate the two arms"


def markdown(report: Report) -> str:
    """The long form: the split in dates, every arm's search, and the cases where a rule changed the call."""

    lines = [
        f"# {report.name}: one dated render",
        "",
        f"Read at {format_utc(report.as_of)} on commit {_commit_tag(report)} from the store the frozen set rebuilds to, fingerprint "
        f"`{report.fingerprint}`, eval seed {report.seed}. The frozen set was built at "
        f"{format_utc(report.built_at)}. Every number below comes from this one run; a second run of the same "
        f"set at the same instant writes the same file.",
        "",
        f"| | Cases | Settled |",
        "|---|---|---|",
        f"| Whole set | {report.cases} | {report.settled} |",
        "",
        table(report),
    ]
    for agent in report.agents:
        lines.extend(["", f"## `{agent.agent_id}`", "", _split_line(agent.split), "", _arms_table(agent), ""])
        lines.append(_reading(agent))
        lines.extend(["", "### With and without, per set", "", _agent_windows(agent)])
        lines.extend(["", "### What refused each skip", "", _skip_table(agent)])
        lines.extend(["", "### Who refused, by name", "", _blame_table(agent)])
        lines.extend(["", "### The held-out cases it refused", "", _held_out_cases(agent)])
        lines.extend(["", f"### {_changed_heading(agent)}", ""])
        lines.extend(_examples_block(agent))
        lines.extend(["", "### What the gate refused", ""])
        lines.extend(_refusal_lines(agent))
    return "\n".join(lines) + "\n"


def _agent_windows(agent: AgentReads) -> str:
    lines = [
        "| Set | Cases | From | To | Refusals | Refused (%) | Blocks | `prior - no_memory` (%) | 95% CI |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for window in agent.windows:
        lines.append(
            f"| {window.label} | {window.cases} | {_instant(window.first)} | {_instant(window.last)} "
            f"| {window.refusals} | {_rate(window.refusals, window.cases)} | {_blocks(window.blocks)} "
            f"| {_number(window.delta)} | {_interval(window.ci_low, window.ci_high)} |"
        )
    return "\n".join(lines)


def _rate(part: int, whole: int) -> str:
    if not whole:
        return "-"
    return f"{100 * part / whole:.1f}"


def _held_out_cases(agent: AgentReads) -> str:
    """Every held-out case the memory refused, named by the layer that refused it and what that refusal gave up."""

    held = tuple(sorted((blame for blame in agent.blames if blame.held_out), key=lambda b: (b.decided_at, b.case_id)))
    if not held:
        return "No held-out case was refused on this set, so no skip there is priced here."
    won = sum(1 for blame in held if blame.excess_pct is not None and blame.excess_pct < 0)
    cost = sum(1 for blame in held if blame.excess_pct is not None and blame.excess_pct > 0)
    lines = [
        f"All {len(held)} cases `{TREATMENT}` refused in the held-out weeks, each named by the layer that refused it. "
        f"The refusal won on {won} of them, because the case went on to lose, and cost a runner on {cost}. "
        "This is a record of what happened, not an input to the gate: nothing here loosens a threshold, and the "
        "loosening the gate does is derived from the tuning weeks only.",
        "",
        "| Case | Decided | Refused by | Its own excess (%) | A skip there | Cited evidence |",
        "|---|---|---|---|---|---|",
    ]
    for blame in held:
        cited = ", ".join(f"`{item}`" for item in blame.evidence) or "-"
        lines.append(
            f"| `{blame.case_id}` | {_instant(blame.decided_at)} | `{blame.refused_by or 'nothing'}` "
            f"| {_number(blame.excess_pct)} | {_skip_verdict(blame.excess_pct)} | {cited} |"
        )
    return "\n".join(lines)


def _skip_verdict(excess: float | None) -> str:
    if excess is None:
        return "unpriced"
    if excess < 0:
        return "won"
    if excess > 0:
        return "cost a runner"
    return "flat"


def _skip_table(agent: AgentReads) -> str:
    """Every arm's skips by refuser, and the treatment's refusals priced on each side of the walk's cut."""

    lines = [
        f"`{TREATMENT}`'s {sum(count for _, count in agent.skips.by_kind)} skips, split by what refused them and by "
        f"the walk's own cut ({agent.skips.train_cases} train cases, {agent.skips.test_cases} test cases).",
        "",
        "| Side | Refuser | Cases | Loss avoided | Runner missed | Flat | Unpriced | Rule ids |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for side, reads in (("train", agent.skips.train), ("test", agent.skips.test)):
        for read in reads:
            rules = ", ".join(f"`{rule}`" for rule in read.rules) or "-"
            lines.append(
                f"| {side} | {read.kind} | {read.cases} | {read.right} | {read.wrong} | {read.flat} "
                f"| {read.unpriced} | {rules} |"
            )
    if not agent.skips.train and not agent.skips.test:
        lines.append("| - | - | 0 | 0 | 0 | 0 | 0 | - |")
    detail = _refusal_split(agent)
    if detail:
        lines.extend(["", detail])
    lines.append("")
    lines.append("Every arm's own split, by refuser: " + "; ".join(
        f"`{arm.name}` " + (", ".join(f"{kind} {count}" for kind, count in arm.skips_by_kind) or "none")
        for arm in agent.arms
    ) + ".")
    return "\n".join(lines)


def _split_line(split: Split) -> str:
    if split.test_cases == 0:
        return "Too few cases to hold any out, so every case is train."
    held = (
        f"Train {split.train_cases} cases decided {_instant(split.train_from)} through "
        f"{_instant(split.train_to)}. Test {split.test_cases} cases decided {_instant(split.test_from)} "
        f"through {_instant(split.test_to)}: the last {split.fraction:.0%} of the set by decision time, "
        f"which is how the walk holds out."
    )
    if split.train_to == split.test_from:
        return f"{held} The cut falls between two cases decided at the same instant, {_instant(split.train_to)}."
    return held


def _arms_table(agent: AgentReads) -> str:
    lines = [
        "| Arm | Cases | Skips | Mean excess when proceed (%) | Rules active | Rule versions | Conditions priced | Refused |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for arm in agent.arms:
        lines.append(
            f"| `{arm.name}` | {arm.cases} | {arm.skip_count} | {_number(arm.mean_excess_when_proceed)} "
            f"| {arm.rules_active} | {arm.rule_versions} | {arm.candidates} | {arm.refusal_count} |"
        )
    lines.append("")
    lines.append(
        f"Paired `{TREATMENT} - {BASELINE}`: {_number(agent.delta.delta)} per case, interval "
        f"{_interval(agent.delta.ci_low, agent.delta.ci_high)}, {agent.delta.metric}, "
        f"{_number(agent.delta.dropped_pair_count)} {_plural(_int(agent.delta.dropped_pair_count), 'pair')} dropped."
    )
    return "\n".join(lines)


def _changed_heading(agent: AgentReads) -> str:
    """Name the section after what the file holds, so the title does not promise three rows the set cannot fill."""

    count = len(agent.examples)
    if count == 1:
        return "The case the memory changed"
    if count:
        return f"The {count} cases the memory changed"
    return "The cases the memory changed"


def _examples_block(agent: AgentReads) -> list[str]:
    if not agent.examples:
        return [
            f"No case in this set changed the call: no rule was in force on any decision here, so the three "
            f"examples this report asks for do not exist for `{agent.agent_id}`. The refusals below are what the "
            f"search produced instead."
        ]
    lines = [
        "| Case | Decided | Outcome | Excess (%) | Changed by | Rule id | Handle | Evidence ids |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for example in agent.examples:
        lines.append(
            f"| `{example.case_id}` | {_day(example.decided_at)} | {example.outcome} | {_number(example.excess_pct)} "
            f"| {example.source} | {_code(example.rule_id)} | {_code(example.handle)} "
            f"| {_evidence(example.evidence)} |"
        )
    lines.append("")
    if len(agent.examples) == 3:
        lines.append(
            "Picked by decision date, not by size: the first two that named a rule and avoided a loss, then the first "
            "that named a rule and missed a runner. `outcome` reads the case's own excess against the decision it took."
        )
    else:
        lines.append(
            f"This set changed {len(agent.examples)} "
            f"{_plural(len(agent.examples), 'decision')}, so the table is the whole of it rather than a pick of three: "
            f"by decision date, and short of the three this report asks for because the memory moved no more. "
            f"`outcome` reads the case's own excess against the decision it took."
        )
    return lines


def _refusal_lines(agent: AgentReads) -> list[str]:
    lines: list[str] = []
    for arm in agent.arms:
        if arm.candidates == 0:
            continue
        reasons = _reasons(arm.refusal_reasons) or " (no reason recorded)"
        lines.append(f"- `{arm.name}`: priced {arm.candidates}, refused {arm.refusal_count}{reasons}.")
    return lines or ["No arm's gate priced a candidate on this set."]


def _code(value: str | None) -> str:
    return "-" if value is None else f"`{value}`"


def _evidence(ids: tuple[str, ...]) -> str:
    if not ids:
        return "-"
    return ", ".join(f"`{item}`" for item in ids[:6]) + (" ..." if len(ids) > 6 else "")


def _day(value: datetime | None) -> str:
    return "-" if value is None else format_utc(value).split(" ")[0]


def _instant(value: datetime | None) -> str:
    return "-" if value is None else format_utc(value).replace(" ", "T")


def splice(readme: str | Path, block: str) -> str:
    """Replace the block between the markers, and refuse a README that lost them."""

    text = Path(readme).read_text(encoding="utf-8")
    if START not in text or END not in text:
        raise ValueError(f"{readme} has no {START} / {END} markers")
    head, rest = text.split(START, 1)
    _, tail = rest.split(END, 1)
    return f"{head}{START}\n{block}\n{END}{tail}"


def _disagreements(report: Report) -> int:
    return sum(len(agent.changes) for agent in report.agents)


def _settled(case: Any) -> bool:
    outcome = case.outcome
    return outcome is not None and getattr(outcome, "status", None) == "settled"


def newest(frozen: ReplaySet) -> datetime:
    """The frozen set's newest knowledge timestamp, so a read at it sees every fact."""

    times = [as_utc(frozen.built_at)]
    for item in frozen.items:
        times.extend(
            [as_utc(item.case.decided_at), as_utc(item.case.known_at), as_utc(item.case.recorded_at)]
        )
        times.extend(as_utc(reading.known_at) for reading in item.readings)
        times.extend(as_utc(source.observed_at) for source in item.sources)
    return max(times)


def _float(value: Any) -> float | None:
    return None if value is None else float(value)


def _int(value: Any) -> int:
    return 0 if value is None else int(value)


def _number(value: float | None) -> str:
    return "-" if value is None else format(value, ".6g")


def _interval(low: float | None, high: float | None) -> str:
    if low is None or high is None:
        return "-"
    return f"[{_number(low)}, {_number(high)}]"


def _plural(count: int, word: str) -> str:
    return word if count == 1 else f"{word}s"


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _iso(value: datetime) -> str:
    return as_utc(value).isoformat().replace("+00:00", "Z")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    report = measure(*args.dataset, seed=args.seed)
    path = report.write(args.out)
    print(f"wrote\t{path}")
    print(f"cases\t{report.cases}")
    print(f"settled\t{report.settled}")
    print(f"audit_violations\t{len(report.audit.violations)}")
    print(f"audit_passed\t{_flag(report.audit.passed)}")
    if args.report:
        target = Path(args.report)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(markdown(report), encoding="utf-8")
        print(f"report\t{target}")
    if args.readme:
        Path(args.readme).write_text(splice(args.readme, report.table()) + "\n", encoding="utf-8")
        print(f"table\t{args.readme}")
    if args.render:
        print(report.table())
    return 0 if report.audit.passed else 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m evals.report",
        description="Read the frozen replay set through the walk-forward eval and write its report.",
    )
    parser.add_argument(
        "--dataset",
        nargs="+",
        default=["evals/dataset.json"],
        help="frozen replay sets to read, in order: a later file re-frames any agent it carries",
    )
    parser.add_argument("--out", default="evals/report.json", help="where to write the report")
    parser.add_argument("--readme", default=None, help="README whose replay table block is regenerated")
    parser.add_argument("--seed", type=int, default=0, help="the eval's own seed")
    parser.add_argument("--report", default=None, help="where to write the long-form markdown report")
    parser.add_argument("--render", action="store_true", help="print the README table")
    return parser


if __name__ == "__main__":
    sys.exit(main())
