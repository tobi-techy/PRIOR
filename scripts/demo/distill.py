"""Run the consolidation gate over a store's settled cases, and write only what it accepts."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from prior.core.errors import PriorError
from prior.core.models import RuleVersion
from prior.core.time import as_utc, format_utc
from prior.services.consolidate import consolidate
from prior.services.gate_stats import Screen as GateScreen
from prior.store.sqlite import Store

ATTRIBUTION = "Data by Coingecko API"


@dataclass(frozen=True, slots=True)
class Screen:
    """One settled case the gate considered, as the store reads it."""

    case_id: str
    action: str
    label: str | None
    excess_return_pct: float | None
    retrieved: int | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "action": self.action,
            "label": self.label,
            "excess_return_pct": self.excess_return_pct,
            "retrieved": self.retrieved,
        }


@dataclass(frozen=True, slots=True)
class Proposal:
    version: RuleVersion
    written: bool
    detail: str


@dataclass(frozen=True, slots=True)
class Distillation:
    path: str
    agent_id: str
    cutoff: datetime
    mode: str
    screens: tuple[Screen, ...]
    candidates_tried: int
    family: int
    proposals: tuple[Proposal, ...]
    conflicts: tuple[str, ...]
    errors: tuple[str, ...]
    violations: tuple[str, ...]
    gates: tuple[GateScreen, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.violations and not self.errors

    @property
    def written(self) -> tuple[RuleVersion, ...]:
        return tuple(item.version for item in self.proposals if item.written)


def distill(
    path: str | Path,
    *,
    now: datetime,
    agent_id: str,
    write: bool = False,
) -> Distillation:
    """Screen the gate on a copy of the store, then write its accepted returns if asked."""
    clock = as_utc(now)
    source = Path(path)
    with tempfile.TemporaryDirectory(prefix="prior-demo-distill-") as tmp:
        try:
            store = Store(str(_copy(source, Path(tmp) / "screen.db")))
        except PriorError as exc:
            return _refused(source, agent_id, clock, write, exc)
        try:
            result = consolidate(store, now=clock, agent_id=agent_id)
        except PriorError as exc:
            return _refused(source, agent_id, clock, write, exc)
        finally:
            store.close()
        screens = tuple(_screen(case) for case in result.considered)
        screened = {case.id for case in result.considered}
        violations = [
            f"proposal {version.id} cites {case_id}, which the gate did not screen"
            for version in result.proposed
            for case_id in version.evidence
            if case_id not in screened
        ]
        proposals: list[Proposal] = []
        conflicts: list[str] = []
        if violations or not write:
            proposals = [
                Proposal(
                    version=version,
                    written=False,
                    detail="accepted, not written" if not violations else "refused, evidence outside the screen",
                )
                for version in result.proposed
            ]
        else:
            target = Store(str(source))
            try:
                for version in result.proposed:
                    if _already(target, version, clock):
                        # A standing version with this id+condition from a prior
                        # write is a conflict on rerun, not a silent skip: the
                        # caller distinguishes "already written once" (conflict)
                        # from a fresh acceptance. written stays False.
                        standing = next(
                            (h.id for h in target.rule_versions(clock) if h.rule_id == version.rule_id and h.condition == version.condition and h.agent_id == version.agent_id),
                            version.id,
                        )
                        conflicts.append(f"conflict: rule version {standing} exists")
                        proposals.append(
                            Proposal(version=version, written=False, detail="already in the store")
                        )
                        continue
                    target.record_rule(version)
                    proposals.append(Proposal(version=version, written=True, detail="written"))
            finally:
                target.close()
    return Distillation(
        path=str(source),
        agent_id=agent_id,
        cutoff=clock,
        mode="write" if write else "screen",
        screens=screens,
        candidates_tried=result.candidates_tried,
        family=result.family,
        proposals=tuple(proposals),
        gates=result.screened,
        conflicts=tuple(conflicts),
        errors=(),
        violations=tuple(violations),
    )


def render(distillation: Distillation, attribution: str = ATTRIBUTION) -> str:
    """One tab-separated screen: what the gate read, what it tried, what it wrote."""
    lines = [
        f"store\t{distillation.path}",
        f"agent\t{distillation.agent_id}",
        f"cutoff\t{format_utc(distillation.cutoff)}",
        f"mode\t{distillation.mode}",
    ]
    for screen in distillation.screens:
        lines.append(
            f"case\t{screen.case_id}\taction\t{screen.action}\tlabel\t{screen.label or 'missing'}"
            f"\texcess\t{_number(screen.excess_return_pct)}\tretrieved\t{_text(screen.retrieved)}"
        )
    lines.append(f"considered\t{len(distillation.screens)}")
    lines.append(f"candidates_tried\t{distillation.candidates_tried}")
    lines.append(f"family\t{distillation.family}")
    lines.append(f"proposed\t{len(distillation.proposals)}")
    lines.append(f"passed\t{_flag(distillation.passed)}")
    lines.extend(f"conflict\t{item}" for item in distillation.conflicts)
    lines.extend(f"error\t{item}" for item in distillation.errors)
    lines.extend(f"violation\t{item}" for item in distillation.violations)
    for gate in distillation.gates:
        rejected = ",".join(gate.rejected or gate.soft_rejected) or "none"
        lines.append(
            f"gate\t{gate.handle}\tp\t{_number(gate.p_value)}\tq\t{_number(gate.q_value)}"
            f"\taccepted\t{_flag(gate.accepted)}\trejected\t{rejected}"
            f"\tevidence\t{','.join(case.id for case in gate.evidence) or 'none'}"
        )
    for proposal in distillation.proposals:
        version = proposal.version
        lines.append(
            f"rule\t{version.id}\thandle\t{version.handle}\tstatus\t{version.status}"
            f"\teffect\t{version.effect.type}\twritten\t{_flag(proposal.written)}"
            f"\t{proposal.detail}\tevidence\t{','.join(version.evidence) or 'none'}"
        )
        lines.append(f"condition\t{version.id}\t{json.dumps(version.condition, sort_keys=True)}")
        lines.append(f"text\t{version.id}\t{version.text}")
    lines.append(f"attribution\t{attribution}")
    return "\n".join(lines)


def as_dict(distillation: Distillation, attribution: str = ATTRIBUTION) -> dict[str, Any]:
    return {
        "store": distillation.path,
        "agent": distillation.agent_id,
        "cutoff": format_utc(distillation.cutoff),
        "mode": distillation.mode,
        "screens": [screen.as_dict() for screen in distillation.screens],
        "considered": len(distillation.screens),
        "candidates_tried": distillation.candidates_tried,
        "family": distillation.family,
        "proposed": len(distillation.proposals),
        "passed": distillation.passed,
        "conflicts": list(distillation.conflicts),
        "errors": list(distillation.errors),
        "violations": list(distillation.violations),
        "gates": [
            {
                "handle": gate.handle,
                "p_value": gate.p_value,
                "q_value": gate.q_value,
                "accepted": gate.accepted,
                "rejected": list(gate.rejected),
                "soft_rejected": list(gate.soft_rejected),
                "tier": gate.tier,
                "evidence": [case.id for case in gate.evidence],
            }
            for gate in distillation.gates
        ],
        "rules": [
            {
                "id": proposal.version.id,
                "handle": proposal.version.handle,
                "status": proposal.version.status,
                "effect": proposal.version.effect.type,
                "condition": proposal.version.condition,
                "text": proposal.version.text,
                "evidence": list(proposal.version.evidence),
                "written": proposal.written,
                "detail": proposal.detail,
            }
            for proposal in distillation.proposals
        ],
        "attribution": attribution,
    }


def _refused(
    source: Path, agent_id: str, clock: datetime, write: bool, exc: PriorError
) -> Distillation:
    """A gate that raised leaves no screen: the run reports it and does not pass."""
    detail = f"{exc.type}: {exc}"
    duplicate = exc.type == "conflict"
    return Distillation(
        path=str(source),
        agent_id=agent_id,
        cutoff=clock,
        mode="write" if write else "screen",
        screens=(),
        candidates_tried=0,
        family=0,
        proposals=(),
        conflicts=(detail,) if duplicate else (),
        errors=() if duplicate else (detail,),
        violations=(),
    )


def _copy(source: Path, destination: Path) -> Path:
    """Snapshot the store under its own locking, WAL included, so a screen reads what a tick wrote."""
    if not source.is_file():
        raise PriorError("not_found", f"no store at {source}", field="path")
    reader = sqlite3.connect(f"{source.as_uri()}?mode=rw", uri=True)
    writer = sqlite3.connect(str(destination))
    try:
        reader.backup(writer)
    finally:
        writer.close()
        reader.close()
    return destination


def _screen(case: Any) -> Screen:
    outcome = case.outcome
    attribution = getattr(outcome, "attribution", None)
    return Screen(
        case_id=case.id,
        action=case.action,
        label=getattr(outcome, "label", None),
        excess_return_pct=None if attribution is None else attribution.excess_return_pct,
        retrieved=None if case.recalled is None else len(case.recalled.retrieved),
    )


def _already(store: Store, version: RuleVersion, clock: datetime) -> bool:
    """The gate appends a version per run, so a standing rule with the same condition is not rewritten."""
    return any(
        held.rule_id == version.rule_id and held.condition == version.condition
        for held in store.rule_versions(clock)
        if held.agent_id == version.agent_id
    )


def _number(value: float | None) -> str:
    return "-" if value is None else f"{value:.6g}"


def _text(value: int | None) -> str:
    return "missing" if value is None else str(value)


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.demo.distill",
        description="Run the consolidation gate over a store's settled cases, and write only what it accepts.",
    )
    parser.add_argument("--db", required=True, help="SQLite store to screen")
    parser.add_argument("--agent", required=True, help="agent whose settled cases the gate reads")
    parser.add_argument(
        "--cutoff",
        default=None,
        help="ISO-8601 instant the gate reads at (default: now)",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="write the gate's accepted rule versions into the store (default: screen only)",
    )
    parser.add_argument("--json", action="store_true", help="print the screen as JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    cutoff = datetime.now(timezone.utc) if args.cutoff is None else datetime.fromisoformat(args.cutoff)
    result = distill(args.db, now=cutoff, agent_id=args.agent, write=args.write)
    print(json.dumps(as_dict(result), sort_keys=True, indent=2) if args.json else render(result))
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
