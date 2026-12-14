"""One command for the whole loop: a Case settles, the gate reads it, a Rule is promoted, recall changes.

Steps, printed as they run:

1. Seed the demo agent from the frozen replay set and the recorded memecoin fixture. Every price
   and reading comes from the files; nothing is fetched and nothing is typed in.
2. Record one synthetic skip on a real recorded price path and settle its 1h / 24h check-backs.
   The skip is marked synthetic. Its prices are the fixture's own CoinGecko readings, and the
   price source and read time are printed beside them.
3. Run consolidation over the agent's settled cases at the demo cutoff and print what the gate
   proposed. A proposal is printed as proposed, never promoted silently.
4. With `--promote`, promote the first proposal under the kill switch (an explicit human action,
   not an automatic one). Without it the run says how to promote.
5. Recall the same facts before and after the rule is known, and print the decision hint each
   time. A flip is the memory doing the work; time-honesty is the reason it can be shown.

Data by Coingecko API. A store is rebuilt in a temporary directory unless `--db` names one.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, Sequence

from evals.set import load as load_set
from prior.core.models import RuleChange, RuleVersion
from prior.core.time import as_utc
from prior.demo.seed import DEMO_AGENT, DEMO_DATASET, DEMO_FIXTURE, _write_replay_case, seed
from prior.recall import recall
from prior.sdk.time import parse_cutoff, utc_now
from prior.services.consolidate import consolidate
from prior.services.killswitch import pause_failing
from prior.store.sqlite import Store

DROP = -0.5
DOUBLE = 1.0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    dataset = Path(args.dataset)
    fixture = Path(args.fixture)
    clock = parse_cutoff(args.now) if args.now else utc_now()
    temporary = tempfile.TemporaryDirectory(prefix="prior-e2e-") if args.db is None else None
    path = Path(args.db) if args.db else Path(temporary.name) / "demo.db"  # type: ignore[union-attr]
    store = Store(path)
    try:
        return _run(store, args, clock=clock, dataset=dataset, fixture=fixture)
    finally:
        store.close()
        if temporary is not None:
            temporary.cleanup()


def _run(store: Store, args: argparse.Namespace, *, clock: datetime, dataset: Path, fixture: Path) -> int:
    out: dict[str, Any] = {"attribution": "Data by Coingecko API", "store": str(store.path), "steps": {}}

    template = "full" if args.full else "lite"
    report = seed(store, agent=DEMO_AGENT, now=clock, dataset=dataset, fixture=fixture, template=template)
    out["steps"]["seed"] = report.as_dict()
    _line("1 seed", f"{report.replay_cases} replayed cases, {report.recorded_cases} recorded, "
                    f"{report.outcomes} settled, {len(report.rules)} rules")

    skip = _settle_skip(store, dataset, clock=clock)
    out["steps"]["skip"] = skip
    if skip is None:
        _line("2 skip", "no recorded spot path moves far enough to settle a skip; nothing invented")
    else:
        _line(
            "2 skip",
            f"{skip['case_id']} settled {skip['label']} on the {skip['settled_on']} path "
            f"({skip['move_pct']}%)",
        )
        if skip["label"] == "flat":
            _line(
                "   note",
                "the frozen set's 24h paths are mild, so a skip on them settles flat; the label "
                "is not rewritten to dump_avoided. A live store settles its own real 24h path.",
            )

    result = consolidate(store, now=clock, agent_id=DEMO_AGENT)
    proposed = [
        {"id": version.id, "handle": version.handle, "text": version.text, "evidence": len(version.evidence)}
        for version in result.proposed
    ]
    out["steps"]["consolidate"] = {
        "considered": len(result.considered),
        "candidates_tried": result.candidates_tried,
        "proposed": proposed,
    }
    _line(
        "3 consolidate",
        f"considered {len(result.considered)} settled cases, tried {result.candidates_tried} candidates, "
        f"proposed {len(proposed)}",
    )

    promoted = None
    if proposed:
        if args.promote:
            promoted = _promote(store, result.proposed[0], at=clock + timedelta(seconds=1))
            out["steps"]["promote"] = {"id": promoted.id, "handle": promoted.handle, "status": promoted.status}
            _line("4 promote", f"{promoted.handle} approved under the kill switch")
        else:
            _line("4 promote", f"{proposed[0]['handle']} stays proposed; rerun with --promote to approve it")
    else:
        _line("4 promote", "the gate proposed no rule on this set, so there is nothing to promote")

    paused = pause_failing(store, now=clock + timedelta(seconds=2), agent_id=DEMO_AGENT)
    out["steps"]["kill_switch"] = {"paused": [change.id for change in paused]}
    _line("   kill switch", f"{len(paused)} rules paused on a negative rolling edge")

    flip = _recall_flip(store, clock=clock, promoted=promoted)
    out["steps"]["recall"] = flip
    _line("5 recall", f"hint before `{flip['before']['hint']}`, after `{flip['after']['hint']}`")
    if flip["before"]["hint"] == flip["after"]["hint"]:
        _line("   note", "the hint did not move on this snapshot; the recall counts are still the API's")

    if args.json:
        print(json.dumps(out, indent=2, sort_keys=True, default=str))
    return 0


def _demo_reading_id(case_id: str, horizon: str) -> str:
    """A reading id of this case's own, so a copy never collides with the case it came from."""
    return f"rd_{sha256(f'{case_id}:{horizon}:demo'.encode()).hexdigest()[:24]}"


def _settle_skip(store: Store, dataset: Path, *, clock: datetime) -> dict[str, Any] | None:
    """Record one synthetic skip on a recorded CoinGecko path that fell, and settle it."""

    frozen = load_set(dataset)
    chosen = None
    for item in frozen.items:
        if item.case.kind != "spot":
            continue
        entry = _number(item.case.snapshot.facts.get("price_usd"))
        path = {reading.horizon: reading for reading in item.readings if reading.status == "settled"}
        # The frozen set's 24h paths are mild. Its 7d paths include a 74% fall, and a skip
        # settles on its deepest recorded horizon; that is the real path this step uses.
        for horizon in ("7d", "24h"):
            final = _number(getattr(path.get(horizon), "price_usd", None))
            if entry is None or final is None or entry <= 0:
                continue
            move = final / entry - 1
            if move > DROP:
                continue
            chosen = (item, path, entry, final, move, horizon)
            break
        if chosen is not None:
            break
    if chosen is None:
        return None
    item, path, entry, final, move, horizon = chosen
    case = item.case.model_copy(
        update={
            "id": f"case_demo_skip_{item.case.id}",
            "agent_id": DEMO_AGENT,
            "action": "skip",
            "size": None,
            "check_backs": (),
            "outcome": None,
            "warnings": (),
            "synthetic": True,
            "arm": None,
            "recalled": None,
            "reasoning": (
                "Synthetic demo skip: the recorded CoinGecko facts and readings, recorded as a "
                "skip to show a refusal settled against the same price path."
            ),
            "execution": None,
        }
    )
    kept = tuple(
        reading.model_copy(update={"id": _demo_reading_id(case.id, name)})
        for name, reading in path.items()
        if name in {"1h", horizon}
    )
    _write_replay_case(store, case, kept, agent=DEMO_AGENT)
    settled = store.get_case(case.id, clock)
    assert settled is not None
    readings = [
        reading
        for checkback in store.case_checkbacks(case.id)
        for reading in store.checkback_readings(checkback.id)
    ]
    return {
        "case_id": case.id,
        "label": None if settled.outcome is None else settled.outcome.label,
        "entry_price_usd": entry,
        "exit_price_usd": final,
        "move_pct": round(move * 100, 2),
        "settled_on": horizon,
        "horizons": [
            {
                "horizon": reading.horizon,
                "price_usd": reading.price_usd,
                "source": reading.source,
                "known_at": reading.known_at.isoformat().replace("+00:00", "Z"),
            }
            for reading in sorted(readings, key=lambda row: row.known_at)
        ],
    }


def _promote(store: Store, version: RuleVersion, *, at: datetime) -> RuleVersion:
    """Promote one proposal the way an explicit approval does: a new current version, never a rewrite."""

    promoted = version.model_copy(
        update={
            "id": f"{version.id}_approved_{at.strftime('%Y%m%dT%H%M%S')}",
            "version": version.version + 1,
            "status": "current",
            "valid_from": at,
            "known_at": at,
            "synthetic": version.synthetic,
        }
    )
    store.record_rule(promoted)
    store.record_rule_change(
        RuleChange(
            id=f"rch_{promoted.id}",
            rule_version_id=version.id,
            change="replaced",
            at=at,
            known_at=at,
            synthetic=version.synthetic,
        )
    )
    return promoted


def _recall_flip(store: Store, *, clock: datetime, promoted: RuleVersion | None) -> dict[str, Any]:
    """The same facts at two cutoffs: before the rule is known, and after it."""

    at = as_utc(clock)
    facts: dict[str, Any] | None = None
    for case in store.cases(at):
        if case.agent_id != DEMO_AGENT:
            continue
        if case.snapshot.facts.get("volume_usd") is None:
            continue
        facts = dict(case.snapshot.facts)
        snapshot = case.snapshot
        break
    if facts is None:
        return {
            "before": {"hint": None, "rules": 0},
            "after": {"hint": None, "rules": 0},
            "note": "no seeded case carries the facts to recall",
        }

    def read(cutoff: datetime) -> dict[str, Any]:
        result = recall(
            store.visible_at(cutoff, decorated=False, agent_id=DEMO_AGENT),
            snapshot,
            cutoff,
            agent_id=DEMO_AGENT,
        )
        return {
            "cutoff": cutoff.isoformat().replace("+00:00", "Z"),
            "hint": result.decision_hint,
            "size_multiplier": result.size_multiplier,
            "rules": sum(1 for item in result.retrieved if item.type == "rule" and item.matched),
            "rules_considered": sum(1 for item in result.retrieved if item.type == "rule"),
        }

    return {"before": read(at - timedelta(seconds=2)), "after": read(at + timedelta(seconds=3))}


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _line(label: str, text: str) -> None:
    print(f"{label:<16}\t{text}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.demo.e2e",
        description="Seed, settle a skip, consolidate, optionally promote, and show the recall flip.",
    )
    parser.add_argument("--db", default=None, help="where to build the demo store (default: a temp file)")
    parser.add_argument("--dataset", default=str(DEMO_DATASET), help="the frozen replay set")
    parser.add_argument("--fixture", default=str(DEMO_FIXTURE), help="the recorded memecoin cases")
    parser.add_argument("--now", default=None, help="the cutoff the demo runs at (ISO-8601)")
    parser.add_argument(
        "--promote",
        action="store_true",
        help="approve the first proposal (an explicit human action; off by default)",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="seed the whole replay set instead of the 48-case lite book (slower)",
    )
    parser.add_argument("--json", action="store_true", help="print the run as JSON")
    return parser


if __name__ == "__main__":
    sys.exit(main())
