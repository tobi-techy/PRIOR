"""Append-only SQLite. Public reads are slices of `visible_at`."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from prior.core.errors import PriorError
from prior.core.regime import with_regime
from prior.core.secrets import reject_secrets
from prior.core.models import (
    Account,
    Agent,
    ApiKey,
    Case,
    CaseWarning,
    CheckBack,
    CheckBackReading,
    EvalSummary,
    Execution,
    ExecutionQuality,
    Heartbeat,
    KeyCreator,
    Outcome,
    OutcomePending,
    RuleChange,
    RuleVersion,
    Subject,
    warning_id,
)
from prior.core.time import VisibleAt, as_utc, format_utc, visible_at
from prior.services.checkback import MAX_ATTEMPTS, schedule_checkbacks

SETTLE_NO_ATTRIBUTION = "outcome settled without attribution"

# The tables a decoded view is built from. All of them are append-only (the triggers below refuse
# an update or a delete), which is what lets a commit be folded in rowid by rowid.
_DECODED_TABLES = (
    "cases",
    "outcomes",
    "rule_versions",
    "rule_changes",
    "subjects",
    "executions",
    "checkbacks",
    "checkback_readings",
    "case_warnings",
)


def _high_water(rows: Sequence[sqlite3.Row], after: int) -> int:
    return after if not rows else int(rows[-1]["_rid"])


def _closed_rules(
    rules: Sequence[RuleVersion],
    rule_changes: Sequence[RuleChange],
    cutoff: datetime,
) -> tuple[RuleVersion, ...]:
    """Rule versions as they stood at the cutoff: a proper lifecycle state machine.

    Walk each version's changes in `(at, id)` order. `replaced`/`revoked`/`rejected` are
    terminal — once one lands, no later change (including a stale `resumed`)
    resurrects the version. `rejected` maps to `revoked` so the API's reject path
    closes the proposal exactly as a revocation does (approve then refuses it). `paused` closes it at that change's `at`; a later
    `resumed` reopens ONLY a paused closure, clearing `valid_to` and restoring
    `current` — which also reopens a payload written with `status="paused"`
    (the API pause path), not just payloads stored as `current`. A second
    `paused` after a resume closes at the LATEST pause, so `valid_to` never
    regresses to an earlier pause the rule recovered from.
    """
    changes: dict[str, list[RuleChange]] = {}
    for change in rule_changes:
        if change.known_at <= cutoff:
            changes.setdefault(change.rule_version_id, []).append(change)
    closed: list[RuleVersion] = []
    for rule in rules:
        applicable = sorted(changes.get(rule.id, []), key=lambda item: (item.at, item.id))
        if not applicable:
            closed.append(rule)
            continue
        status = rule.status
        valid_to = rule.valid_to
        for change in applicable:
            if change.change in ("replaced", "revoked", "rejected"):
                status = "replaced" if change.change == "replaced" else "revoked"
                valid_to = change.at
                break  # terminal: later changes never resurrect this version
            if change.change == "paused":
                if status != "paused":
                    status = "paused"
                    valid_to = change.at
                continue
            if change.change == "resumed" and status == "paused":
                status = "current"
                valid_to = None
        if (status, valid_to) == (rule.status, rule.valid_to):
            closed.append(rule)
        else:
            closed.append(rule.model_copy(update={"valid_to": valid_to, "status": status}))
    return tuple(closed)

_TOKEN_PREFIX = {"session": "pr_ses_", "service": "pr_svc_"}
_ACCEPTED_PREFIXES = ("pr_live_", "pr_test_", "pr_ses_", "pr_svc_")

LOCK_WAIT_SECONDS = 15

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    known_at TEXT NOT NULL,
    agent_id TEXT
);
CREATE TABLE IF NOT EXISTS outcomes (
    case_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    payload TEXT NOT NULL,
    settled_at TEXT NOT NULL,
    known_at TEXT NOT NULL,
    PRIMARY KEY (case_id, version)
);
CREATE TABLE IF NOT EXISTS rule_versions (
    id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    known_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subjects (
    id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    known_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checkbacks (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    horizon TEXT NOT NULL,
    due_at TEXT NOT NULL,
    known_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checkback_readings (
    id TEXT PRIMARY KEY,
    checkback_id TEXT NOT NULL,
    known_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS executions (
    case_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    known_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (case_id, version)
);
CREATE TABLE IF NOT EXISTS execution_quality (
    case_id TEXT NOT NULL,
    execution_version INTEGER NOT NULL,
    version INTEGER NOT NULL,
    known_at TEXT NOT NULL,
    status TEXT NOT NULL,
    slippage_bps REAL,
    slippage_usd REAL,
    fees_usd REAL,
    total_cost_usd REAL,
    payload TEXT NOT NULL,
    PRIMARY KEY (case_id, execution_version, version)
);
CREATE TABLE IF NOT EXISTS rule_changes (
    id TEXT PRIMARY KEY,
    rule_version_id TEXT NOT NULL,
    known_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    known_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    owner_name TEXT,
    owner_email TEXT,
    created_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    account_id TEXT
);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    external_id TEXT NOT NULL UNIQUE,
    email TEXT,
    name TEXT,
    created_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_key_revocations (
    key_id TEXT PRIMARY KEY,
    known_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS eval_reports (
    id TEXT PRIMARY KEY,
    known_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS published_evals (
    agent_id TEXT PRIMARY KEY,
    known_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
    key_id TEXT NOT NULL,
    idem_key TEXT NOT NULL,
    body_hash TEXT NOT NULL,
    status INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    known_at TEXT NOT NULL,
    PRIMARY KEY (key_id, idem_key)
);
CREATE TABLE IF NOT EXISTS case_warnings (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    known_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_calls (
    id TEXT PRIMARY KEY,
    key_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    status INTEGER NOT NULL,
    known_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS worker_heartbeat (
    id TEXT PRIMARY KEY,
    known_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS store_counts (
    id TEXT PRIMARY KEY,
    recorded INTEGER NOT NULL,
    settled INTEGER NOT NULL,
    known_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS replay_audits (
    case_id TEXT PRIMARY KEY,
    passed INTEGER NOT NULL,
    replay_match INTEGER NOT NULL,
    violations INTEGER NOT NULL,
    known_at TEXT NOT NULL,
    store_version INTEGER NOT NULL,
    payload TEXT
);
CREATE TABLE IF NOT EXISTS recall_traces (
    trace_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    known_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cases_seen (id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outcomes_seen (
    case_id TEXT NOT NULL,
    version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rule_versions_seen (id TEXT NOT NULL);
"""

_INDEXES = """
CREATE INDEX IF NOT EXISTS cases_decided ON cases(decided_at, id);
CREATE INDEX IF NOT EXISTS cases_known_at ON cases(known_at);
CREATE INDEX IF NOT EXISTS cases_agent_decided ON cases(agent_id, decided_at);
CREATE INDEX IF NOT EXISTS outcomes_case_version ON outcomes(case_id, version);
CREATE INDEX IF NOT EXISTS outcomes_known_at ON outcomes(known_at);
CREATE INDEX IF NOT EXISTS checkbacks_case ON checkbacks(case_id);
CREATE INDEX IF NOT EXISTS checkbacks_due ON checkbacks(due_at);
CREATE INDEX IF NOT EXISTS readings_checkback ON checkback_readings(checkback_id, known_at);
CREATE INDEX IF NOT EXISTS warnings_case ON case_warnings(case_id);
CREATE INDEX IF NOT EXISTS quality_case ON execution_quality(case_id, execution_version, version);
CREATE INDEX IF NOT EXISTS rules_known_at ON rule_versions(known_at);
CREATE INDEX IF NOT EXISTS calls_agent ON api_calls(agent_id, known_at);
CREATE INDEX IF NOT EXISTS calls_key ON api_calls(key_id, known_at);
CREATE INDEX IF NOT EXISTS rule_changes_version ON rule_changes(rule_version_id);
CREATE INDEX IF NOT EXISTS recall_traces_case ON recall_traces(case_id, known_at);
CREATE INDEX IF NOT EXISTS agents_account ON agents(account_id);
"""

_APPEND_ONLY = (
    ("cases_no_update", "cases", "UPDATE"),
    ("cases_no_delete", "cases", "DELETE"),
    ("outcomes_no_update", "outcomes", "UPDATE"),
    ("outcomes_no_delete", "outcomes", "DELETE"),
    ("rule_versions_no_update", "rule_versions", "UPDATE"),
    ("rule_versions_no_delete", "rule_versions", "DELETE"),
    ("checkbacks_no_update", "checkbacks", "UPDATE"),
    ("checkbacks_no_delete", "checkbacks", "DELETE"),
    ("readings_no_update", "checkback_readings", "UPDATE"),
    ("readings_no_delete", "checkback_readings", "DELETE"),
    ("executions_no_update", "executions", "UPDATE"),
    ("executions_no_delete", "executions", "DELETE"),
    ("quality_no_update", "execution_quality", "UPDATE"),
    ("quality_no_delete", "execution_quality", "DELETE"),
    ("warnings_no_update", "case_warnings", "UPDATE"),
    ("warnings_no_delete", "case_warnings", "DELETE"),
    ("rule_changes_no_update", "rule_changes", "UPDATE"),
    ("rule_changes_no_delete", "rule_changes", "DELETE"),
    ("api_keys_no_update", "api_keys", "UPDATE"),
    ("api_keys_no_delete", "api_keys", "DELETE"),
    ("revocations_no_update", "api_key_revocations", "UPDATE"),
    ("revocations_no_delete", "api_key_revocations", "DELETE"),
    ("evals_no_update", "eval_reports", "UPDATE"),
    ("evals_no_delete", "eval_reports", "DELETE"),
    ("published_evals_no_update", "published_evals", "UPDATE"),
    ("published_evals_no_delete", "published_evals", "DELETE"),
    ("api_calls_no_update", "api_calls", "UPDATE"),
    ("api_calls_no_delete", "api_calls", "DELETE"),
    ("traces_no_update", "recall_traces", "UPDATE"),
    ("traces_no_delete", "recall_traces", "DELETE"),
)


@dataclass(frozen=True)
class ApiCall:
    id: str
    key_id: str
    agent_id: str
    method: str
    path: str
    status: int
    known_at: datetime


@dataclass(frozen=True)
class ReplayAudit:
    case_id: str
    passed: bool
    replay_match: bool
    violations: int
    known_at: datetime
    store_version: int
    body: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class StoreCounts:
    """The two green heartbeats of the store at one instant: what the worker last counted."""

    recorded: int
    settled: int
    known_at: datetime


@dataclass(frozen=True)
class _Decoded:
    """Every row in the store, decoded, at one store version.

    `marks` is the highest rowid read from each append-only table, so a later commit can be folded
    in by reading the rows above it instead of decoding the whole corpus again.
    """

    cases: tuple[Case, ...]
    outcomes: tuple[Outcome, ...]
    rules: tuple[RuleVersion, ...]
    rule_changes: tuple[RuleChange, ...]
    subjects: tuple[Subject, ...]
    executions: dict[str, list[tuple[datetime, Execution]]]
    checkbacks: dict[str, list[CheckBack]]
    readings: dict[str, list[CheckBackReading]]
    warnings: dict[str, list[CaseWarning]]
    marks: dict[str, int] = field(default_factory=dict)


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._writes = 0
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._content = 0
        self._decodes = 0
        self._decoded: tuple[tuple[int, int], _Decoded] | None = None
        self._view: tuple[tuple[datetime, tuple[int, int]], VisibleAt] | None = None
        self._deferred = 0
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=LOCK_WAIT_SECONDS)
        self._conn.row_factory = sqlite3.Row
        # The API and the worker are two processes on one file. Without a journal the worker's
        # write blocks every API read behind it, which is what took the deployed machine out of
        # fly-proxy rotation while a live tick ran. WAL lets readers read the last commit during a
        # write, and the timeout makes a writer wait its turn instead of failing the request.
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA busy_timeout = %d" % (LOCK_WAIT_SECONDS * 1000))
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA recursive_triggers = ON")
        self._conn.executescript(_SCHEMA)
        self._migrate()
        for name, table, action in _APPEND_ONLY:
            self._conn.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS {name}
                BEFORE {action} ON {table}
                BEGIN
                    SELECT RAISE(ABORT, 'append_only: {table}');
                END
                """
            )
        self._conn.executescript(
            """
            CREATE TRIGGER IF NOT EXISTS cases_seen_insert
            AFTER INSERT ON cases
            BEGIN
                INSERT INTO cases_seen (id) VALUES (NEW.id);
            END;
            CREATE TRIGGER IF NOT EXISTS cases_no_reinsert
            BEFORE INSERT ON cases
            WHEN EXISTS (SELECT 1 FROM cases_seen WHERE id = NEW.id)
            BEGIN
                SELECT RAISE(ABORT, 'append_only: cases');
            END;
            CREATE TRIGGER IF NOT EXISTS outcomes_seen_insert
            AFTER INSERT ON outcomes
            BEGIN
                INSERT INTO outcomes_seen (case_id, version) VALUES (NEW.case_id, NEW.version);
            END;
            CREATE TRIGGER IF NOT EXISTS outcomes_no_reinsert
            BEFORE INSERT ON outcomes
            WHEN EXISTS (
                SELECT 1 FROM outcomes_seen
                WHERE case_id = NEW.case_id AND version = NEW.version
            )
            BEGIN
                SELECT RAISE(ABORT, 'append_only: outcomes');
            END;
            CREATE TRIGGER IF NOT EXISTS rule_versions_seen_insert
            AFTER INSERT ON rule_versions
            BEGIN
                INSERT INTO rule_versions_seen (id) VALUES (NEW.id);
            END;
            CREATE TRIGGER IF NOT EXISTS rule_versions_no_reinsert
            BEFORE INSERT ON rule_versions
            WHEN EXISTS (SELECT 1 FROM rule_versions_seen WHERE id = NEW.id)
            BEGIN
                SELECT RAISE(ABORT, 'append_only: rule_versions');
            END;
            """
        )
        for table in ("cases_seen", "outcomes_seen", "rule_versions_seen"):
            for action in ("UPDATE", "DELETE"):
                self._conn.execute(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS {table}_no_{action.lower()}
                    BEFORE {action} ON {table}
                    BEGIN
                        SELECT RAISE(ABORT, 'append_only: {table}');
                    END
                    """
                )
        self._conn.executescript(_INDEXES)
        self._commit()

    def close(self) -> None:
        self._conn.close()

    @property
    def writes(self) -> int:
        return self._writes

    @property
    def decodes(self) -> int:
        """How often the store has decoded its rows, for tests that pin the decode cache."""
        return self._decodes

    def _commit(self, *, logged: bool = False) -> None:
        with self._lock:
            self._commit_locked(logged=logged)

    def _commit_locked(self, *, logged: bool = False) -> None:
        if self._deferred:
            return
        self._conn.commit()
        self._writes += 1
        if logged:
            return
        self._content += 1
        self._view = None

    def _version(self) -> tuple[int, int]:
        """What the cached rows were decoded from: this store's own writes and outside commits.

        `PRAGMA data_version` moves when another connection commits and stays put for this
        connection's own, so a record through this store moves the version through `_content`
        while the worker's writes through its own Store, over the same file, move it through the
        pragma. Either way the new rows are folded into the cache, never decoded over.
        """
        return (self._content, self._conn.execute("PRAGMA data_version").fetchone()[0])

    @contextmanager
    def batch(self) -> Iterator[None]:
        """One transaction for many writes: they commit once, on the way out, or not at all.

        A clone writes thousands of rows and every `_commit` inside the block folds into the
        single commit at the end, so a slow volume pays one flush instead of one per row.
        """
        self._deferred += 1
        try:
            yield
        except BaseException:
            self._deferred -= 1
            if not self._deferred:
                self._conn.rollback()
            raise
        self._deferred -= 1
        if not self._deferred:
            self._commit()

    def _migrate(self) -> None:
        """Give a store written before `cases.agent_id` the column, backfilled from the payload.

        The rows are append-only, so the update trigger is lifted for the backfill alone and
        reinstated by the trigger loop that follows. `agents.account_id` is a plain column
        add: agent rows are rewritten on upsert, so nothing is backfilled.
        """
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(cases)")}
        if "agent_id" not in columns:
            self._conn.execute("DROP TRIGGER IF EXISTS cases_no_update")
            self._conn.execute("ALTER TABLE cases ADD COLUMN agent_id TEXT")
            self._conn.execute("UPDATE cases SET agent_id = json_extract(payload, '$.agent_id')")
            self._conn.commit()
        agent_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(agents)")}
        if "account_id" not in agent_columns:
            self._conn.execute("ALTER TABLE agents ADD COLUMN account_id TEXT")
            self._conn.commit()
        audit_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(replay_audits)")}
        if "payload" not in audit_columns:
            # A count row written before the hero view has no body. The next replay fills it.
            self._conn.execute("ALTER TABLE replay_audits ADD COLUMN payload TEXT")
            self._conn.commit()

    def visible_at(
        self, t: datetime, *, decorated: bool = True, agent_id: str | None = None
    ) -> VisibleAt:
        """The store at one cutoff. Rows decode once per store version; the partition is per cutoff.

        `decorated=False` leaves each case as the payload says, without the check-backs, executions
        and warnings a replay does not read: those copies are most of what a cutoff costs on a large
        corpus, and a replay pays one per case it audits.
        """
        with self._lock:
            return self._visible_at(t, decorated=decorated, agent_id=agent_id)

    def _visible_at(self, t, *, decorated: bool = True, agent_id: str | None = None) -> VisibleAt:
        cutoff = as_utc(t)
        version = self._version()
        exact = (cutoff, version, agent_id)
        if decorated and self._view is not None and self._view[0] == exact:
            return self._view[1]
        decoded = self._decode(version)
        cases = decoded.cases
        outcomes = decoded.outcomes
        rules = _closed_rules(decoded.rules, decoded.rule_changes, cutoff)
        subjects = decoded.subjects
        if agent_id is not None:
            subjects = tuple(
                subject for subject in subjects
                if getattr(subject, "agent_id", None) in (None, agent_id)
            )
            cases = tuple(case for case in cases if case.agent_id == agent_id)
            owned = {case.id for case in cases}
            # Outcomes carry no agent. A future outcome on another tenant's case must not
            # show up in this view's excluded_as_future count.
            outcomes = tuple(outcome for outcome in outcomes if outcome.case_id in owned)
            rules = tuple(rule for rule in rules if rule.agent_id == agent_id)
        view = visible_at(
            {
                "cases": cases,
                "outcomes": outcomes,
                "rule_versions": rules,
                "subjects": subjects,
            },
            cutoff,
        )
        if not decorated:
            return view
        snapshot = VisibleAt(
            as_of=view.as_of,
            cases=tuple(
                self._decorate_case(
                    case,
                    cutoff,
                    executions=decoded.executions,
                    checkbacks=decoded.checkbacks,
                    readings=decoded.readings,
                    warnings=decoded.warnings,
                )
                for case in view.cases
            ),
            outcomes=view.outcomes,
            rule_versions=view.rule_versions,
            subjects=view.subjects,
            pending_outcome_case_ids=view.pending_outcome_case_ids,
            excluded_as_future=view.excluded_as_future,
            closed_rule_versions=view.closed_rule_versions,
        )
        self._view = (exact, snapshot)
        return snapshot

    def rule_rows(self) -> tuple[Any, ...]:
        """Every rule version in the store, including ones a cutoff has not reached yet."""
        return self._decode().rules

    def _decode(self, version: tuple[int, int] | None = None) -> _Decoded:
        if version is None:
            version = self._version()
        if self._decoded is None:
            self._decodes += 1
            self._decoded = (version, self._load_all())
        elif self._decoded[0] != version:
            self._decodes += 1
            self._decoded = (version, self._extend(self._decoded[1]))
        return self._decoded[1]

    def _load_all(self) -> _Decoded:
        return _Decoded(
            cases=self._load_cases(),
            outcomes=self._load_outcomes(),
            rules=self._load_rules(),
            rule_changes=self._load_rule_changes(),
            subjects=self._load_subjects(),
            executions=self._executions_by_case(),
            checkbacks=self._checkbacks_by_case(),
            readings=self._readings_by_checkback(),
            warnings=self._warnings_by_case(),
            marks=self._marks(),
        )

    def _marks(self) -> dict[str, int]:
        return {
            table: self._conn.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM {table}").fetchone()[0]
            for table in _DECODED_TABLES
        }

    def _extend(self, previous: _Decoded) -> _Decoded:
        """Fold in the rows committed since `previous` was decoded.

        Every table a view reads is append-only: the store's own triggers refuse an update or a
        delete on them, so a commit can only add rows. Reading the rows past the high-water mark
        therefore rebuilds the cache without paying for the corpus again — the difference between
        a request that answers in milliseconds and one that waits seconds on a large store.
        """
        marks = dict(previous.marks)
        cases = list(previous.cases)
        outcomes = list(previous.outcomes)
        rules = list(previous.rules)
        changes = list(previous.rule_changes)
        subjects = list(previous.subjects)
        executions = {key: list(value) for key, value in previous.executions.items()}
        checkbacks = {key: list(value) for key, value in previous.checkbacks.items()}
        readings = {key: list(value) for key, value in previous.readings.items()}
        warnings = {key: list(value) for key, value in previous.warnings.items()}

        rows = self._rows_after("cases", marks["cases"])
        cases.extend(Case.model_validate_json(row["payload"]) for row in rows)
        marks["cases"] = _high_water(rows, marks["cases"])

        rows = self._rows_after("outcomes", marks["outcomes"])
        outcomes.extend(Outcome.model_validate_json(row["payload"]) for row in rows)
        marks["outcomes"] = _high_water(rows, marks["outcomes"])

        rows = self._rows_after("rule_versions", marks["rule_versions"])
        rules.extend(RuleVersion.model_validate_json(row["payload"]) for row in rows)
        marks["rule_versions"] = _high_water(rows, marks["rule_versions"])

        rows = self._rows_after("rule_changes", marks["rule_changes"])
        changes.extend(RuleChange.model_validate_json(row["payload"]) for row in rows)
        marks["rule_changes"] = _high_water(rows, marks["rule_changes"])

        rows = self._rows_after("subjects", marks["subjects"])
        subjects.extend(Subject.model_validate_json(row["payload"]) for row in rows)
        marks["subjects"] = _high_water(rows, marks["subjects"])

        rows = self._rows_after("executions", marks["executions"])
        for row in rows:
            executions.setdefault(row["case_id"], []).append(
                (
                    as_utc(datetime.fromisoformat(row["known_at"])),
                    Execution.model_validate_json(row["payload"]),
                )
            )
        marks["executions"] = _high_water(rows, marks["executions"])

        rows = self._rows_after("checkbacks", marks["checkbacks"])
        for row in rows:
            item = CheckBack.model_validate_json(row["payload"])
            checkbacks.setdefault(item.case_id, []).append(item)
        marks["checkbacks"] = _high_water(rows, marks["checkbacks"])

        rows = self._rows_after("checkback_readings", marks["checkback_readings"])
        touched: set[str] = set()
        for row in rows:
            reading = CheckBackReading.model_validate_json(row["payload"])
            readings.setdefault(reading.checkback_id, []).append(reading)
            touched.add(reading.checkback_id)
        for checkback_id in touched:
            readings[checkback_id].sort(key=lambda item: (item.known_at, item.id))
        marks["checkback_readings"] = _high_water(rows, marks["checkback_readings"])

        rows = self._rows_after("case_warnings", marks["case_warnings"])
        warned: set[str] = set()
        for row in rows:
            warning = CaseWarning.model_validate_json(row["payload"])
            warnings.setdefault(warning.case_id, []).append(warning)
            warned.add(warning.case_id)
        for case_id in warned:
            warnings[case_id].sort(key=lambda item: (item.known_at, item.id))
        marks["case_warnings"] = _high_water(rows, marks["case_warnings"])

        return _Decoded(
            cases=tuple(cases),
            outcomes=tuple(outcomes),
            rules=tuple(rules),
            rule_changes=tuple(changes),
            subjects=tuple(subjects),
            executions=executions,
            checkbacks=checkbacks,
            readings=readings,
            warnings=warnings,
            marks=marks,
        )

    def _rows_after(self, table: str, after: int) -> list[sqlite3.Row]:
        return self._conn.execute(
            f"SELECT rowid AS _rid, * FROM {table} WHERE rowid > ? ORDER BY rowid", (after,)
        ).fetchall()

    def cases(self, as_of: datetime) -> tuple[Case, ...]:
        return self.visible_at(as_of).cases

    def decided_rounds(self, agent_id: str, *, before: datetime, arm: str | None = None) -> int:
        """How many rounds one agent decided before `before`, without decoding a case.

        Counting them from `cases()` decodes every case in the store, which a demo tick that
        only needs the number paid once per pass on a corpus of thousands.
        """

        sql = "SELECT COUNT(DISTINCT decided_at) FROM cases WHERE agent_id = ? AND decided_at < ?"
        params: list[Any] = [agent_id, as_utc(before).isoformat()]
        if arm is not None:
            sql += " AND json_extract(payload, '$.arm') = ?"
            params.append(arm)
        return int(self._conn.execute(sql, params).fetchone()[0])

    def outcomes(self, as_of: datetime) -> tuple[Outcome, ...]:
        return self.visible_at(as_of).outcomes

    def rule_versions(self, as_of: datetime) -> tuple[RuleVersion, ...]:
        return self.visible_at(as_of).rule_versions

    def memory_versions(self, as_of: datetime) -> tuple[RuleVersion, ...]:
        """Every version knowable at as_of, including ones recall no longer uses."""
        return tuple(
            rule
            for rule in self._rules_closed_at(as_utc(as_of))
            if rule.known_at <= as_utc(as_of) and rule.valid_from <= as_utc(as_of)
        )

    def subjects(self, as_of: datetime) -> tuple[Subject, ...]:
        return self.visible_at(as_of).subjects

    def get_case(self, case_id: str, as_of: datetime) -> Case | None:
        """One case and its own rows. Nothing else in the store is read."""
        cutoff = as_utc(as_of)
        row = self._conn.execute("SELECT payload FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            return None
        case = Case.model_validate_json(row["payload"])
        if case.known_at > cutoff or case.decided_at > cutoff:
            return None
        outcome = self.latest_outcome(case_id, cutoff)
        if outcome is not None:
            case = case.model_copy(update={"outcome": outcome})
        elif self._conn.execute("SELECT 1 FROM outcomes WHERE case_id = ? LIMIT 1", (case_id,)).fetchone():
            case = case.model_copy(update={"outcome": OutcomePending(case_id=case_id)})
        return self._decorate_case(
            case,
            cutoff,
            executions=self._executions_by_case((case_id,)),
            checkbacks=self._checkbacks_by_case((case_id,)),
            readings=self._readings_by_checkback((case_id,)),
            warnings=self._warnings_by_case((case_id,)),
        )

    def decision_record(self, case_id: str) -> Case:
        row = self._conn.execute("SELECT payload FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            raise PriorError("not_found", f"no case {case_id}", field="case_id")
        return Case.model_validate_json(row["payload"])

    def known_at(self, object_id: str) -> datetime | None:
        for table in ("cases", "rule_versions", "subjects"):
            row = self._conn.execute(
                f"SELECT known_at FROM {table} WHERE id = ?", (object_id,)
            ).fetchone()
            if row is not None:
                return as_utc(datetime.fromisoformat(row["known_at"]))
        row = self._conn.execute(
            "SELECT known_at FROM checkback_readings WHERE id = ? OR checkback_id = ?"
            " ORDER BY known_at LIMIT 1",
            (object_id, object_id),
        ).fetchone()
        if row is not None:
            return as_utc(datetime.fromisoformat(row["known_at"]))
        row = self._conn.execute(
            "SELECT known_at FROM checkbacks WHERE id = ?",
            (object_id,),
        ).fetchone()
        if row is not None:
            return as_utc(datetime.fromisoformat(row["known_at"]))
        return None

    def record_case(
        self,
        case: Case,
        *,
        horizons: Sequence[str] | None = None,
        trace: dict[str, Any] | None = None,
    ) -> Case:
        with self._lock:
            return self._record_case_locked(case, horizons=horizons, trace=trace)

    def _record_case_locked(
        self,
        case: Case,
        *,
        horizons: Sequence[str] | None = None,
        trace: dict[str, Any] | None = None,
    ) -> Case:
        if case.snapshot.seen_at > case.decided_at:
            raise PriorError(
                "time_order_violation",
                "snapshot.seen_at must be at or before decided_at",
                field="snapshot.seen_at",
            )
        if case.decided_at > case.recorded_at:
            raise PriorError(
                "time_order_violation",
                "decided_at must be at or before recorded_at",
                field="decided_at",
            )
        if case.known_at < case.decided_at:
            raise PriorError(
                "lineage_violation",
                "known_at cannot be earlier than decided_at",
                field="known_at",
            )
        self._bound(case.known_at, self._input_times(case.inputs))
        if self._conn.execute("SELECT 1 FROM cases WHERE id = ?", (case.id,)).fetchone():
            raise PriorError("conflict", f"case {case.id} already exists", field="id")
        reject_secrets(case.snapshot, "snapshot")
        reject_secrets(case.instrument, "instrument")
        # Regime tags come from the CoinGecko-derived facts already on the snapshot. Derive them
        # once at the write, so every read path sees the same tags and a later derivation cannot
        # rewrite what the agent knew.
        enriched = with_regime(case.snapshot.facts)
        if enriched != case.snapshot.facts:
            case = case.model_copy(
                update={"snapshot": case.snapshot.model_copy(update={"facts": enriched})}
            )
        if "arm" in case.snapshot.facts:
            raise PriorError(
                "invalid_request",
                "arm belongs on the case, not in snapshot.facts",
                field="arm",
            )
        if case.check_backs:
            raise PriorError(
                "invalid_request",
                "check-backs are scheduled by the store, not handed in",
                field="check_backs",
            )
        if trace is None:
            trace = self._decision_trace(case)
        # Deterministic receipt stamp, applied unconditionally: recording time.
        # Caller-supplied values are discarded so a case cannot claim receipt before
        # its decision, and wall-clock stamping would break reproducible rebuilds.
        case = case.model_copy(update={"received_at": case.recorded_at})
        stored = case.model_copy(update={"outcome": None, "check_backs": (), "warnings": ()})
        execution = case.execution
        scheduled = tuple(schedule_checkbacks(stored, horizons))
        warnings = tuple(
            CaseWarning(
                id=warning_id(stored.id, "record", text),
                case_id=stored.id,
                stage="record",
                text=text,
                known_at=stored.recorded_at,
                synthetic=stored.synthetic,
            )
            for text in case.warnings
        )
        try:
            self._conn.execute(
                "INSERT INTO cases (id, payload, decided_at, recorded_at, known_at, agent_id)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    stored.id,
                    stored.model_dump_json(exclude_none=True),
                    stored.decided_at.isoformat(),
                    stored.recorded_at.isoformat(),
                    stored.known_at.isoformat(),
                    stored.agent_id,
                ),
            )
            for item in scheduled:
                self._insert_checkback(item)
            if execution is not None:
                self._insert_execution(execution)
            for warning in warnings:
                self._insert_warning(warning)
            self._commit()
        except Exception:
            self._conn.rollback()
            raise
        if trace is not None:
            self.record_recall_trace(trace["trace_id"], stored.id, stored.known_at, trace)
        return self._decorate_case(
            stored,
            stored.recorded_at,
            executions={
                stored.id: [] if execution is None else [(execution.known_at, execution)]
            },
            checkbacks={stored.id: list(scheduled)},
            readings={},
            warnings={stored.id: list(warnings)},
        )

    def _decision_trace(self, case: Case) -> dict[str, Any] | None:
        """The timeline for a decision that arrived with a recall but no trace of its own.

        Every path that decides records its case here, and more than one of them runs
        outside the API route that used to be the only writer of a trace. A case that
        names a recall is a decision that went through retrieval, so the trace is taken
        here — at the cutoff the case names, over the store as it stands — rather than
        left for a caller to remember. The trace id is the one the case already names, so
        the case and its timeline agree; a caller that captured its own timeline passes
        it in and nothing is measured twice.
        """
        recalled = case.recalled
        trace_id = getattr(recalled, "trace_id", None) if recalled is not None else None
        if not isinstance(trace_id, str) or not trace_id:
            return None
        if self._conn.execute("SELECT 1 FROM recall_traces WHERE trace_id = ?", (trace_id,)).fetchone():
            return None
        from prior.services.decisions import traced_recall

        _, trace = traced_recall(self, case.model_copy(update={"recalled": None}))
        return {**trace, "trace_id": trace_id}

    def record_outcome(self, outcome: Outcome) -> Outcome:
        with self._lock:
            return self._record_outcome_locked(outcome)

    def _record_outcome_locked(self, outcome: Outcome) -> Outcome:
        case = self._require_case(outcome.case_id)
        if outcome.known_at < outcome.settled_at:
            raise PriorError(
                "lineage_violation",
                "outcome known_at cannot be earlier than settled_at",
                field="known_at",
            )
        self._bound(outcome.known_at, [case.known_at, *self._input_times(outcome.inputs or (outcome.case_id,))])
        try:
            self._conn.execute(
                "INSERT INTO outcomes (case_id, version, payload, settled_at, known_at) VALUES (?, ?, ?, ?, ?)",
                (
                    outcome.case_id,
                    outcome.version,
                    outcome.model_dump_json(exclude_none=True),
                    outcome.settled_at.isoformat(),
                    outcome.known_at.isoformat(),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise PriorError("conflict", f"outcome {outcome.case_id} v{outcome.version} exists") from exc
        if outcome.attribution is None:
            self._insert_warning(
                CaseWarning(
                    id=warning_id(outcome.case_id, "settle", SETTLE_NO_ATTRIBUTION),
                    case_id=outcome.case_id,
                    stage="settle",
                    text=SETTLE_NO_ATTRIBUTION,
                    known_at=outcome.known_at,
                    synthetic=outcome.synthetic,
                )
            )
        self._commit()
        return outcome

    def record_rule(self, version: RuleVersion) -> RuleVersion:
        with self._lock:
            return self._record_rule_locked(version)

    def _record_rule_locked(self, version: RuleVersion) -> RuleVersion:
        from prior.core.conditions import validate_condition

        validate_condition(version.condition)
        if not version.evidence:
            raise PriorError("invalid_request", "a rule version needs evidence case ids", field="evidence")
        times = self._evidence_times(version.evidence)
        times.extend(self._input_times(version.inputs))
        self._bound(version.known_at, times)
        try:
            self._conn.execute(
                "INSERT INTO rule_versions (id, payload, valid_from, valid_to, known_at) VALUES (?, ?, ?, ?, ?)",
                (
                    version.id,
                    version.model_dump_json(exclude_none=True),
                    version.valid_from.isoformat(),
                    None if version.valid_to is None else version.valid_to.isoformat(),
                    version.known_at.isoformat(),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise PriorError("conflict", f"rule version {version.id} exists") from exc
        self._commit()
        return version

    def record_subject(self, subject: Subject) -> Subject:
        with self._lock:
            return self._record_subject_locked(subject)

    def _record_subject_locked(self, subject: Subject) -> Subject:
        if self._conn.execute("SELECT 1 FROM subjects WHERE id = ?", (subject.id,)).fetchone():
            raise PriorError("conflict", f"subject {subject.id} already exists", field="id")
        self._conn.execute(
            "INSERT INTO subjects (id, payload, known_at) VALUES (?, ?, ?)",
            (subject.id, subject.model_dump_json(exclude_none=True), subject.known_at.isoformat()),
        )
        self._commit()
        return subject

    def _bound(self, known_at: datetime, input_times: list[datetime]) -> None:
        if input_times and known_at < max(input_times):
            raise PriorError(
                "lineage_violation",
                "known_at cannot be earlier than any input's known_at",
                field="known_at",
            )

    def _evidence_times(self, evidence: tuple[str, ...]) -> list[datetime]:
        times: list[datetime] = []
        for case_id in evidence:
            case = self._require_case(case_id)
            times.append(case.known_at)
            times.extend(
                as_utc(datetime.fromisoformat(row["known_at"]))
                for row in self._conn.execute(
                    "SELECT known_at FROM outcomes WHERE case_id = ?", (case_id,)
                ).fetchall()
            )
        return times

    def _input_times(self, inputs: tuple[str, ...]) -> list[datetime]:
        times: list[datetime] = []
        for object_id in inputs:
            known = self.known_at(object_id)
            if known is None:
                raise PriorError("lineage_violation", f"unknown input {object_id}", field="inputs")
            times.append(known)
        return times

    def _require_case(self, case_id: str) -> Case:
        row = self._conn.execute("SELECT payload FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            raise PriorError("not_found", f"no case {case_id}", field="case_id")
        return Case.model_validate_json(row["payload"])

    def _load_cases(self) -> tuple[Case, ...]:
        rows = self._conn.execute("SELECT payload FROM cases").fetchall()
        return tuple(Case.model_validate_json(row["payload"]) for row in rows)

    def _load_outcomes(self) -> tuple[Outcome, ...]:
        rows = self._conn.execute("SELECT payload FROM outcomes").fetchall()
        return tuple(Outcome.model_validate_json(row["payload"]) for row in rows)

    def _load_rules(self) -> tuple[RuleVersion, ...]:
        rows = self._conn.execute("SELECT payload FROM rule_versions").fetchall()
        return tuple(RuleVersion.model_validate_json(row["payload"]) for row in rows)

    def _load_subjects(self) -> tuple[Subject, ...]:
        rows = self._conn.execute("SELECT payload FROM subjects").fetchall()
        return tuple(Subject.model_validate_json(row["payload"]) for row in rows)

    def due_checkbacks(self, now: datetime) -> tuple[CheckBack, ...]:
        clock = as_utc(now)
        decoded = self._decode()
        due: list[CheckBack] = []
        for items in decoded.checkbacks.values():
            for item in items:
                readings = decoded.readings.get(item.id)
                latest = readings[-1] if readings else None
                if latest is not None and latest.status == "settled":
                    continue
                if (
                    latest is not None
                    and latest.status in {"failed", "expired"}
                    and latest.attempts >= MAX_ATTEMPTS
                ):
                    continue
                ready = item.due_at <= clock
                if latest is not None and latest.next_retry_at is not None:
                    ready = latest.next_retry_at <= clock
                if ready:
                    due.append(item)
        return tuple(due)

    def case_checkbacks(self, case_id: str) -> tuple[CheckBack, ...]:
        return self._load_checkbacks((case_id,))

    def checkback_readings(self, checkback_id: str) -> tuple[CheckBackReading, ...]:
        return tuple(
            CheckBackReading.model_validate_json(row["payload"])
            for row in self._conn.execute(
                "SELECT payload FROM checkback_readings WHERE checkback_id = ? ORDER BY known_at, id",
                (checkback_id,),
            ).fetchall()
        )

    def agent_checkbacks(
        self,
        as_of: datetime,
        agent_id: str,
        *,
        status: str | None = None,
        horizon: str | None = None,
        case_id: str | None = None,
        overdue: bool = False,
        order: str = "due_at_asc",
    ) -> tuple[CheckBack, ...]:
        """Visible check-backs for one agent, filtered and ordered in SQL, statuses as of `as_of`.

        Each row is merged with its latest reading at or before `as_of`, the same way
        `_decorate_case` merges them, so a settled check-back's `known_at` is its read time.
        """
        cutoff = as_utc(as_of).isoformat()
        ordering = {
            "due_at_asc": "cb.due_at ASC, cb.id ASC",
            "due_at_desc": "cb.due_at DESC, cb.id ASC",
            "known_at_asc": "COALESCE(r.known_at, cb.known_at) ASC, cb.id ASC",
            "known_at_desc": "COALESCE(r.known_at, cb.known_at) DESC, cb.id ASC",
        }[order]
        rows = self._conn.execute(
            f"""
            SELECT cb.payload AS payload, r.payload AS reading
            FROM checkbacks cb
            JOIN cases c ON c.id = cb.case_id
            LEFT JOIN checkback_readings r ON r.id = (
                SELECT r2.id FROM checkback_readings r2
                WHERE r2.checkback_id = cb.id AND r2.known_at <= ?
                ORDER BY r2.known_at DESC, r2.id DESC
                LIMIT 1
            )
            WHERE c.agent_id = ?
              AND cb.known_at <= ?
              AND (? IS NULL OR cb.horizon = ?)
              AND (? IS NULL OR cb.case_id = ?)
              AND (? IS NULL OR COALESCE(json_extract(r.payload, '$.status'), json_extract(cb.payload, '$.status'), 'pending') = ?)
              AND (? = 0 OR (COALESCE(json_extract(r.payload, '$.status'), json_extract(cb.payload, '$.status'), 'pending') = 'pending' AND cb.due_at < ?))
            ORDER BY {ordering}
            """,
            (
                cutoff,
                agent_id,
                cutoff,
                horizon,
                horizon,
                case_id,
                case_id,
                status,
                status,
                int(overdue),
                cutoff,
            ),
        ).fetchall()
        return tuple(
            apply_reading(
                CheckBack.model_validate_json(row["payload"]),
                None if row["reading"] is None else CheckBackReading.model_validate_json(row["reading"]),
            )
            for row in rows
        )

    def cases_by_id(self, case_ids: Sequence[str], as_of: datetime) -> dict[str, Case]:
        """The named cases only, decorated at `as_of` (outcome, check-backs, execution, warnings)."""
        wanted = tuple(dict.fromkeys(case_ids))
        if not wanted:
            return {}
        cutoff = as_utc(as_of)
        marks = ",".join("?" for _ in wanted)
        cases = tuple(
            Case.model_validate_json(row["payload"])
            for row in self._conn.execute(f"SELECT payload FROM cases WHERE id IN ({marks})", wanted)
        )
        outcomes = tuple(
            Outcome.model_validate_json(row["payload"])
            for row in self._conn.execute(f"SELECT payload FROM outcomes WHERE case_id IN ({marks})", wanted)
        )
        view = visible_at(
            {"cases": cases, "outcomes": outcomes, "rule_versions": (), "subjects": ()}, cutoff
        )
        executions = self._executions_by_case(wanted)
        checkbacks = self._checkbacks_by_case(wanted)
        readings = self._readings_by_checkback(wanted)
        warnings = self._warnings_by_case(wanted)
        return {
            case.id: self._decorate_case(
                case,
                cutoff,
                executions=executions,
                checkbacks=checkbacks,
                readings=readings,
                warnings=warnings,
            )
            for case in view.cases
        }

    def append_checkback_reading(self, reading: CheckBackReading) -> None:
        with self._lock:
            return self._append_checkback_reading_locked(reading)

    def _append_checkback_reading_locked(self, reading: CheckBackReading) -> None:
        if reading.known_at < reading.due_at:
            raise PriorError("time_order_violation", "known_at cannot be earlier than due_at", field="known_at")
        self._conn.execute(
            "INSERT INTO checkback_readings (id, checkback_id, known_at, payload) VALUES (?, ?, ?, ?)",
            (reading.id, reading.checkback_id, reading.known_at.isoformat(), reading.model_dump_json(exclude_none=True)),
        )
        self._commit()

    def latest_outcome(self, case_id: str, as_of: datetime | None = None) -> Outcome | None:
        cutoff = None if as_of is None else as_utc(as_of)
        latest: Outcome | None = None
        rows = self._conn.execute(
            "SELECT payload FROM outcomes WHERE case_id = ? ORDER BY version", (case_id,)
        ).fetchall()
        for row in rows:
            outcome = Outcome.model_validate_json(row["payload"])
            if cutoff is not None and (outcome.known_at > cutoff or outcome.settled_at > cutoff):
                continue
            if latest is None or outcome.version > latest.version:
                latest = outcome
        return latest

    def record_execution(self, execution: Execution) -> Execution:
        with self._lock:
            return self._record_execution_locked(execution)

    def _record_execution_locked(self, execution: Execution) -> Execution:
        self._require_case(execution.case_id)
        self._insert_execution(execution)
        self._commit()
        return execution

    def executions(self, case_id: str) -> tuple[Execution, ...]:
        """Every stored execution for one case, oldest version first. Read-only, no as_of."""
        rows = self._conn.execute(
            "SELECT payload FROM executions WHERE case_id = ? ORDER BY version", (case_id,)
        ).fetchall()
        return tuple(Execution.model_validate_json(row["payload"]) for row in rows)

    def latest_execution(self, case_id: str) -> Execution | None:
        rows = self.executions(case_id)
        return rows[-1] if rows else None

    def execution_by_sig(self, case_id: str, tx_sig: str) -> Execution | None:
        """The row a repeat of this signature already stored, so a retry is not a new version."""
        for execution in reversed(self.executions(case_id)):
            if execution.tx_sig == tx_sig:
                return execution
        return None

    def _insert_execution(self, execution: Execution) -> None:
        self._conn.execute(
            "INSERT INTO executions (case_id, version, known_at, payload) VALUES (?, ?, ?, ?)",
            (execution.case_id, execution.version, execution.known_at.isoformat(), execution.model_dump_json(exclude_none=True)),
        )

    def record_execution_quality(self, quality: ExecutionQuality) -> ExecutionQuality:
        """Append one measurement of one execution version. A re-measure is a new version, never a rewrite.

        The version is assigned here rather than by the caller: a read of the newest version
        followed by an insert is not one unit, so two writers measuring the same execution would
        both claim the same number and the second insert would die on the primary key. The retry
        covers the writers this process does not hold the lock for.
        """
        with self._lock:
            for attempt in range(5):
                numbered = quality.model_copy(update={"version": self._next_quality_version(quality)})
                try:
                    return self._record_quality_locked(numbered)
                except sqlite3.IntegrityError:
                    self._conn.rollback()
                    if attempt == 4:
                        raise
            raise PriorError("conflict", f"no version of {quality.case_id} could be numbered")

    def _next_quality_version(self, quality: ExecutionQuality) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 FROM execution_quality"
            " WHERE case_id = ? AND execution_version = ?",
            (quality.case_id, quality.execution_version),
        ).fetchone()
        return int(row[0])

    def _record_quality_locked(self, quality: ExecutionQuality) -> ExecutionQuality:
        self._require_case(quality.case_id)
        self._insert_quality(quality)
        self._commit()
        return quality

    def _insert_quality(self, quality: ExecutionQuality) -> None:
        self._conn.execute(
            "INSERT INTO execution_quality"
            " (case_id, execution_version, version, known_at, status, slippage_bps,"
            " slippage_usd, fees_usd, total_cost_usd, payload)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                quality.case_id,
                quality.execution_version,
                quality.version,
                quality.known_at.isoformat(),
                quality.status,
                quality.slippage_bps,
                quality.slippage_usd,
                quality.fees_usd,
                quality.total_cost_usd,
                quality.model_dump_json(exclude_none=True),
            ),
        )

    def quality_versions(self, case_id: str) -> tuple[ExecutionQuality, ...]:
        """Every measurement of this case's executions, oldest first. Read-only, no as_of."""
        rows = self._conn.execute(
            "SELECT payload FROM execution_quality WHERE case_id = ? ORDER BY execution_version, version",
            (case_id,),
        ).fetchall()
        return tuple(ExecutionQuality.model_validate_json(row["payload"]) for row in rows)

    def execution_quality(self, case_id: str, *, as_of: datetime | None = None) -> ExecutionQuality | None:
        """The newest measurement: the newest execution version, measured as late as possible."""
        rows = self.quality_versions(case_id)
        if as_of is not None:
            rows = tuple(row for row in rows if row.known_at <= as_utc(as_of))
        return rows[-1] if rows else None

    def execution_qualities(
        self, case_ids: Sequence[str], *, as_of: datetime | None = None
    ) -> dict[str, ExecutionQuality]:
        """The newest measurement per case in one query, for a page or an aggregate."""
        if not case_ids:
            return {}
        marks = ", ".join("?" for _ in case_ids)
        cutoff = "" if as_of is None else " AND known_at <= ?"
        params = tuple(case_ids) if as_of is None else (*case_ids, as_utc(as_of).isoformat())
        rows = self._conn.execute(
            "SELECT case_id, payload FROM execution_quality"
            f" WHERE case_id IN ({marks}){cutoff} ORDER BY case_id, execution_version, version",
            params,
        ).fetchall()
        latest: dict[str, ExecutionQuality] = {}
        for row in rows:
            latest[row["case_id"]] = ExecutionQuality.model_validate_json(row["payload"])
        return latest

    def append_warning(self, warning: CaseWarning) -> CaseWarning:
        with self._lock:
            return self._append_warning_locked(warning)

    def _append_warning_locked(self, warning: CaseWarning) -> CaseWarning:
        self._require_case(warning.case_id)
        self._insert_warning(warning)
        self._commit()
        return warning

    def _insert_warning(self, warning: CaseWarning) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO case_warnings (id, case_id, stage, known_at, payload) VALUES (?, ?, ?, ?, ?)",
            (
                warning.id,
                warning.case_id,
                warning.stage,
                warning.known_at.isoformat(),
                warning.model_dump_json(exclude_none=True),
            ),
        )

    def case_warnings(self, case_id: str) -> tuple[CaseWarning, ...]:
        rows = self._conn.execute(
            "SELECT payload FROM case_warnings WHERE case_id = ? ORDER BY known_at, id",
            (case_id,),
        ).fetchall()
        return tuple(CaseWarning.model_validate_json(row["payload"]) for row in rows)

    def record_replay_audit(
        self,
        *,
        case_id: str,
        passed: bool,
        replay_match: bool,
        violations: int,
        known_at: datetime,
        store_version: int | None = None,
        body: dict[str, Any] | None = None,
    ) -> ReplayAudit:
        with self._lock:
            return self._record_replay_audit_locked(case_id=case_id, passed=passed, replay_match=replay_match, violations=violations, known_at=known_at, store_version=store_version, body=body)

    def _record_replay_audit_locked(
        self,
        *,
        case_id: str,
        passed: bool,
        replay_match: bool,
        violations: int,
        known_at: datetime,
        store_version: int | None = None,
        body: dict[str, Any] | None = None,
    ) -> ReplayAudit:
        clock = as_utc(known_at)
        version = self._writes if store_version is None else store_version
        payload = None if body is None else json.dumps(body, default=str)
        self._conn.execute(
            """
            INSERT INTO replay_audits (
                case_id, passed, replay_match, violations, known_at, store_version, payload
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(case_id) DO UPDATE SET
                passed = excluded.passed,
                replay_match = excluded.replay_match,
                violations = excluded.violations,
                known_at = excluded.known_at,
                store_version = excluded.store_version,
                payload = excluded.payload
            """,
            (case_id, int(passed), int(replay_match), int(violations), clock.isoformat(), int(version), payload),
        )
        self._commit(logged=True)
        return ReplayAudit(
            case_id=case_id,
            passed=bool(passed),
            replay_match=bool(replay_match),
            violations=int(violations),
            known_at=clock,
            store_version=int(version),
            body=body,
        )

    def replay_audit(self, case_id: str) -> ReplayAudit | None:
        row = self._conn.execute(
            "SELECT case_id, passed, replay_match, violations, known_at, store_version, payload"
            " FROM replay_audits WHERE case_id = ?",
            (case_id,),
        ).fetchone()
        if row is None:
            return None
        raw = row["payload"]
        return ReplayAudit(
            case_id=row["case_id"],
            passed=bool(row["passed"]),
            replay_match=bool(row["replay_match"]),
            violations=int(row["violations"]),
            known_at=as_utc(datetime.fromisoformat(row["known_at"])),
            store_version=int(row["store_version"]),
            body=None if raw is None else json.loads(raw),
        )

    def replay_audit_counts(self, agent_id: str, as_of: datetime) -> tuple[int, int]:
        """(passed, total) for one agent's audited cases, as knowable at as_of."""
        row = self._conn.execute(
            """
            SELECT COUNT(*) AS total, COALESCE(SUM(a.passed), 0) AS passed
            FROM cases c
            JOIN replay_audits a ON a.case_id = c.id
            WHERE c.agent_id = ?
              AND julianday(c.known_at) <= julianday(?)
              AND julianday(a.known_at) <= julianday(?)
            """,
            (agent_id, as_utc(as_of).isoformat(), as_utc(as_of).isoformat()),
        ).fetchone()
        return int(row["passed"]), int(row["total"])

    def unaudited_case_ids(self, limit: int) -> tuple[str, ...]:
        """Replayable cases with no audit row, oldest decided first."""
        rows = self._conn.execute(
            """
            SELECT c.id FROM cases c
            LEFT JOIN replay_audits a ON a.case_id = c.id
            WHERE a.case_id IS NULL
              AND json_extract(c.payload, '$.recalled.trace_id') IS NOT NULL
            ORDER BY c.decided_at, c.id
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return tuple(row["id"] for row in rows)

    def record_recall_trace(
        self,
        trace_id: str,
        case_id: str,
        known_at: datetime,
        payload: dict[str, Any],
    ) -> None:
        with self._lock:
            return self._record_recall_trace_locked(trace_id, case_id, known_at, payload)

    def _record_recall_trace_locked(
        self,
        trace_id: str,
        case_id: str,
        known_at: datetime,
        payload: dict[str, Any],
    ) -> None:
        """One timeline per trace id, known when its case is known."""
        self._conn.execute(
            "INSERT OR IGNORE INTO recall_traces (trace_id, case_id, known_at, payload) VALUES (?, ?, ?, ?)",
            (trace_id, case_id, format_utc(as_utc(known_at)), json.dumps(payload, default=str)),
        )
        self._commit()

    def recall_trace(self, case_id: str, as_of: datetime) -> dict[str, Any] | None:
        """The newest timeline for the case that was already known at the cutoff."""
        row = self._conn.execute(
            """
            SELECT payload FROM recall_traces
            WHERE case_id = ? AND julianday(known_at) <= julianday(?)
            ORDER BY known_at DESC, trace_id DESC
            LIMIT 1
            """,
            (case_id, format_utc(as_utc(as_of))),
        ).fetchone()
        return None if row is None else json.loads(row["payload"])

    def get_rule(self, rule_id: str) -> RuleVersion:
        matched = [rule for rule in self._load_rules() if rule.id == rule_id or rule.handle == rule_id]
        if not matched:
            raise PriorError("not_found", f"no rule {rule_id}", field="id")
        exact = [rule for rule in matched if rule.id == rule_id]
        if exact:
            return exact[0]
        return max(matched, key=lambda rule: rule.version)

    def rule_changes(self, as_of: datetime) -> tuple[RuleChange, ...]:
        cutoff = as_utc(as_of)
        return tuple(
            sorted(
                (change for change in self._load_rule_changes() if change.known_at <= cutoff),
                key=lambda change: (change.at, change.id),
            )
        )

    def record_rule_change(self, change: RuleChange) -> RuleChange:
        with self._lock:
            return self._record_rule_change_locked(change)

    def _record_rule_change_locked(self, change: RuleChange) -> RuleChange:
        self._conn.execute(
            "INSERT OR IGNORE INTO rule_changes (id, rule_version_id, known_at, payload) VALUES (?, ?, ?, ?)",
            (
                change.id,
                change.rule_version_id,
                change.known_at.isoformat(),
                change.model_dump_json(exclude_none=True),
            ),
        )
        self._commit()
        return change

    def key_count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS n FROM api_keys").fetchone()
        return int(row["n"])

    def record_agent(self, agent: Agent) -> Agent:
        with self._lock:
            return self._record_agent_locked(agent)

    def _record_agent_locked(self, agent: Agent) -> Agent:
        """Upsert by id: naming the same agent again renames it and keeps its first `created_at`."""
        held = self.agent(agent.id)
        stored = agent if held is None else agent.model_copy(
            update={
                "owner_name": agent.owner_name or held.owner_name,
                "owner_email": agent.owner_email or held.owner_email,
                "created_at": held.created_at,
                "account_id": agent.account_id or held.account_id,
            }
        )
        self._conn.execute(
            """
            INSERT OR REPLACE INTO agents (id, name, owner_name, owner_email, created_at, account_id, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                stored.id,
                stored.name,
                stored.owner_name,
                stored.owner_email,
                stored.created_at.isoformat(),
                stored.account_id,
                stored.model_dump_json(exclude_none=True),
            ),
        )
        self._commit()
        return stored

    def agent(self, agent_id: str) -> Agent | None:
        row = self._conn.execute("SELECT payload FROM agents WHERE id = ?", (agent_id,)).fetchone()
        return None if row is None else Agent.model_validate_json(row["payload"])

    def upsert_account(
        self,
        *,
        external_id: str,
        email: str | None,
        name: str | None,
        now: datetime,
    ) -> Account:
        with self._lock:
            return self._upsert_account_locked(external_id=external_id, email=email, name=name, now=now)

    def _upsert_account_locked(
        self,
        *,
        external_id: str,
        email: str | None,
        name: str | None,
        now: datetime,
    ) -> Account:
        """One account per external id. Naming it again updates the profile it carries and keeps its id."""
        held = self.account_by_external_id(external_id)
        clock = as_utc(now)
        if held is None:
            account = Account(
                id=f"acct_{uuid4().hex}",
                external_id=external_id,
                email=email,
                name=name,
                created_at=clock,
            )
            self._conn.execute(
                """
                INSERT INTO accounts (id, external_id, email, name, created_at, payload)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    account.id,
                    account.external_id,
                    account.email,
                    account.name,
                    account.created_at.isoformat(),
                    account.model_dump_json(exclude_none=True),
                ),
            )
        else:
            account = held.model_copy(
                update={
                    "email": email or held.email,
                    "name": name or held.name,
                }
            )
            self._conn.execute(
                "UPDATE accounts SET email = ?, name = ?, payload = ? WHERE id = ?",
                (
                    account.email,
                    account.name,
                    account.model_dump_json(exclude_none=True),
                    account.id,
                ),
            )
        self._commit()
        return account

    def account(self, account_id: str) -> Account | None:
        row = self._conn.execute("SELECT payload FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return None if row is None else Account.model_validate_json(row["payload"])

    def account_by_external_id(self, external_id: str) -> Account | None:
        row = self._conn.execute("SELECT payload FROM accounts WHERE external_id = ?", (external_id,)).fetchone()
        return None if row is None else Account.model_validate_json(row["payload"])

    def agents_for_account(self, account_id: str) -> tuple[Agent, ...]:
        rows = self._conn.execute(
            "SELECT payload FROM agents WHERE account_id = ? ORDER BY created_at, id",
            (account_id,),
        ).fetchall()
        return tuple(Agent.model_validate_json(row["payload"]) for row in rows)

    def agent_case_stats(self, agent_id: str) -> tuple[int, datetime | None, datetime | None]:
        """One aggregate: how many cases the agent has, and the span of their decisions."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS n, MIN(decided_at) AS first, MAX(decided_at) AS last FROM cases"
            " WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()
        return (
            int(row["n"]),
            None if row["first"] is None else as_utc(datetime.fromisoformat(row["first"])),
            None if row["last"] is None else as_utc(datetime.fromisoformat(row["last"])),
        )

    def usage_counts(
        self,
        agent_id: str,
        *,
        start: datetime,
        end: datetime,
        day_start: datetime,
        day_end: datetime,
    ) -> tuple[int, int, int]:
        """Three aggregates, never a decode: cases recorded in the window, calls and errors inside the day."""
        period = self._conn.execute(
            "SELECT COUNT(*) AS n FROM cases WHERE agent_id = ? AND recorded_at >= ? AND recorded_at < ?",
            (agent_id, as_utc(start).isoformat(), as_utc(end).isoformat()),
        ).fetchone()
        day = self._conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN status >= 400 THEN 1 ELSE 0 END), 0) AS errors"
            " FROM api_calls WHERE agent_id = ? AND known_at >= ? AND known_at < ?",
            (agent_id, as_utc(day_start).isoformat(), as_utc(day_end).isoformat()),
        ).fetchone()
        return int(period["n"]), int(day["n"]), int(day["errors"])

    def recall_count(self, agent_id: str, *, start: datetime, end: datetime) -> int:
        """Recalls that produced one of this agent's cases inside the window."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM recall_traces t JOIN cases c ON c.id = t.case_id"
            " WHERE c.agent_id = ? AND t.known_at >= ? AND t.known_at < ?",
            (agent_id, as_utc(start).isoformat(), as_utc(end).isoformat()),
        ).fetchone()
        return int(row["n"])

    def issue_key(
        self,
        *,
        name: str,
        env: str,
        scopes: tuple[str, ...],
        agent_id: str | None,
        synthetic: bool,
        now: datetime,
        secret: str | None = None,
        created_by: KeyCreator | None = None,
        kind: str | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[ApiKey, str]:
        with self._lock:
            return self._issue_key_locked(name=name, env=env, scopes=scopes, agent_id=agent_id, synthetic=synthetic, now=now, secret=secret, created_by=created_by, kind=kind, expires_at=expires_at)

    def _issue_key_locked(
        self,
        *,
        name: str,
        env: str,
        scopes: tuple[str, ...],
        agent_id: str | None,
        synthetic: bool,
        now: datetime,
        secret: str | None = None,
        created_by: KeyCreator | None = None,
        kind: str | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[ApiKey, str]:
        if env not in {"test", "live"}:
            raise PriorError("invalid_request", "env must be test or live", field="env")
        if kind is not None and kind not in {"user", "session", "service", "bootstrap", "guest"}:
            raise PriorError(
                "invalid_request", "kind must be user, session, service, bootstrap, or guest", field="kind"
            )
        allowed = {"record", "recall", "read", "admin", "provision"}
        if not scopes or any(scope not in allowed for scope in scopes):
            raise PriorError(
                "invalid_request", "scopes must be record, recall, read, admin, or provision", field="scopes"
            )
        clock = as_utc(now)
        prefix = _TOKEN_PREFIX.get(kind or "user", f"pr_{env}_")
        token = secret if secret is not None else prefix + secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        key = ApiKey(
            id=f"key_{uuid4().hex}",
            name=name,
            prefix=token[:16],
            env=env,  # type: ignore[arg-type]
            scopes=scopes,  # type: ignore[arg-type]
            agent_id=agent_id,
            created_at=clock,
            known_at=clock,
            synthetic=synthetic,
            created_by=created_by,
            kind=kind,  # type: ignore[arg-type]
            expires_at=None if expires_at is None else as_utc(expires_at),
        )
        self._conn.execute(
            "INSERT INTO api_keys (id, token_hash, known_at, payload) VALUES (?, ?, ?, ?)",
            (key.id, digest, clock.isoformat(), key.model_dump_json(exclude_none=True)),
        )
        self._commit()
        return key, token

    def key_for_token(self, token: str) -> ApiKey | None:
        """The issued key this token names, expired or revoked included, or None when it was never issued."""
        if not token.startswith(_ACCEPTED_PREFIXES):
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        row = self._conn.execute(
            "SELECT payload FROM api_keys WHERE token_hash = ?",
            (digest,),
        ).fetchone()
        return None if row is None else ApiKey.model_validate_json(row["payload"])

    def authenticate(self, token: str, *, now: datetime | None = None) -> ApiKey | None:
        key = self.key_for_token(token)
        if key is None:
            return None
        clock = as_utc(now or datetime.now(timezone.utc))
        if key.expires_at is not None and key.expires_at <= clock:
            return None
        revoked = self._conn.execute(
            "SELECT known_at FROM api_key_revocations WHERE key_id = ?",
            (key.id,),
        ).fetchone()
        if revoked is None:
            return key
        return key.model_copy(update={"revoked_at": as_utc(datetime.fromisoformat(revoked["known_at"]))})

    def key(self, key_id: str) -> ApiKey | None:
        row = self._conn.execute("SELECT payload FROM api_keys WHERE id = ?", (key_id,)).fetchone()
        return None if row is None else ApiKey.model_validate_json(row["payload"])

    def revoke_key(self, key_id: str, at: datetime) -> ApiKey:
        with self._lock:
            return self._revoke_key_locked(key_id, at)

    def _revoke_key_locked(self, key_id: str, at: datetime) -> ApiKey:
        row = self._conn.execute("SELECT payload FROM api_keys WHERE id = ?", (key_id,)).fetchone()
        if row is None:
            raise PriorError("not_found", f"no key {key_id}", field="key_id")
        clock = as_utc(at)
        try:
            self._conn.execute(
                "INSERT INTO api_key_revocations (key_id, known_at) VALUES (?, ?)",
                (key_id, clock.isoformat()),
            )
        except sqlite3.IntegrityError as exc:
            raise PriorError("conflict", f"key {key_id} is already revoked") from exc
        self._commit()
        return ApiKey.model_validate_json(row["payload"]).model_copy(update={"revoked_at": clock})

    def list_keys(self, as_of: datetime) -> tuple[ApiKey, ...]:
        cutoff = as_utc(as_of)
        found: list[ApiKey] = []
        rows = self._conn.execute("SELECT id, payload, known_at FROM api_keys").fetchall()
        for row in rows:
            if as_utc(datetime.fromisoformat(row["known_at"])) > cutoff:
                continue
            key = ApiKey.model_validate_json(row["payload"])
            revoked = self._conn.execute(
                "SELECT known_at FROM api_key_revocations WHERE key_id = ?",
                (key.id,),
            ).fetchone()
            if revoked is not None and as_utc(datetime.fromisoformat(revoked["known_at"])) <= cutoff:
                key = key.model_copy(update={"revoked_at": as_utc(datetime.fromisoformat(revoked["known_at"]))})
            found.append(key)
        return tuple(found)

    def key_last_used(self, as_of: datetime) -> dict[str, datetime]:
        """The last call each key made, up to the cutoff: one grouped query, no payload decode."""
        cutoff = as_utc(as_of)
        rows = self._conn.execute(
            "SELECT key_id, MAX(known_at) AS last FROM api_calls WHERE known_at <= ? GROUP BY key_id",
            (cutoff.isoformat(),),
        ).fetchall()
        return {row["key_id"]: as_utc(datetime.fromisoformat(row["last"])) for row in rows}

    def write_heartbeat(self, beat: Heartbeat, *, now: datetime) -> Heartbeat:
        with self._lock:
            return self._write_heartbeat_locked(beat, now=now)

    def _write_heartbeat_locked(self, beat: Heartbeat, *, now: datetime) -> Heartbeat:
        self._conn.execute(
            """
            INSERT INTO worker_heartbeat (id, known_at, payload) VALUES ('worker', ?, ?)
            ON CONFLICT(id) DO UPDATE SET known_at = excluded.known_at, payload = excluded.payload
            """,
            (as_utc(now).isoformat(), beat.model_dump_json(exclude_none=True)),
        )
        self._commit()
        return beat

    def heartbeat(self) -> Heartbeat | None:
        row = self._conn.execute("SELECT payload FROM worker_heartbeat WHERE id = 'worker'").fetchone()
        if row is None:
            return None
        return Heartbeat.model_validate_json(row["payload"])

    def case_counts(self, as_of: datetime) -> tuple[int, int]:
        """Cases recorded and settled at `as_of`, counted in SQL without decoding a payload.

        A case counts as settled when its newest outcome visible at the cutoff did.
        """
        cutoff = as_utc(as_of).isoformat()
        row = self._conn.execute(
            """
            WITH live AS (
                SELECT id FROM cases WHERE known_at <= ? AND decided_at <= ?
            ),
            latest AS (
                SELECT o.case_id, o.payload,
                       ROW_NUMBER() OVER (PARTITION BY o.case_id ORDER BY o.version DESC) AS rank
                FROM outcomes o JOIN live ON live.id = o.case_id
                WHERE o.known_at <= ? AND o.settled_at <= ?
            )
            SELECT
                (SELECT COUNT(*) FROM live) AS recorded,
                (SELECT COUNT(*) FROM latest
                 WHERE rank = 1
                   AND COALESCE(json_extract(payload, '$.status'), 'settled') = 'settled') AS settled
            """,
            (cutoff, cutoff, cutoff, cutoff),
        ).fetchone()
        return int(row["recorded"]), int(row["settled"])

    def write_counts(self, counts: StoreCounts) -> StoreCounts:
        with self._lock:
            return self._write_counts_locked(counts)

    def _write_counts_locked(self, counts: StoreCounts) -> StoreCounts:
        """Record the counts the worker just took, so health can answer without touching cases."""
        self._conn.execute(
            """
            INSERT INTO store_counts (id, recorded, settled, known_at) VALUES ('store', ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                recorded = excluded.recorded,
                settled = excluded.settled,
                known_at = excluded.known_at
            """,
            (counts.recorded, counts.settled, as_utc(counts.known_at).isoformat()),
        )
        self._commit()
        return counts

    def counts(self) -> StoreCounts | None:
        row = self._conn.execute(
            "SELECT recorded, settled, known_at FROM store_counts WHERE id = 'store'"
        ).fetchone()
        if row is None:
            return None
        return StoreCounts(
            recorded=int(row["recorded"]),
            settled=int(row["settled"]),
            known_at=as_utc(datetime.fromisoformat(row["known_at"])),
        )

    def record_api_call(
        self,
        *,
        key_id: str,
        agent_id: str | None,
        method: str,
        path: str,
        status: int,
        now: datetime,
    ) -> ApiCall | None:
        with self._lock:
            return self._record_api_call_locked(key_id=key_id, agent_id=agent_id, method=method, path=path, status=status, now=now)

    def _record_api_call_locked(
        self,
        *,
        key_id: str,
        agent_id: str | None,
        method: str,
        path: str,
        status: int,
        now: datetime,
    ) -> ApiCall | None:
        """Attribute one call to one agent. A service key has no agent, so its calls are not attributed."""
        if agent_id is None:
            return None
        clock = as_utc(now)
        call = ApiCall(
            id=f"call_{uuid4().hex}",
            key_id=key_id,
            agent_id=agent_id,
            method=method,
            path=path,
            status=int(status),
            known_at=clock,
        )
        self._conn.execute(
            "INSERT INTO api_calls (id, key_id, agent_id, method, path, status, known_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (call.id, call.key_id, call.agent_id, call.method, call.path, call.status, call.known_at.isoformat()),
        )
        self._commit(logged=True)
        return call

    def api_calls(self, as_of: datetime, *, agent_id: str | None = None) -> tuple[ApiCall, ...]:
        cutoff = as_utc(as_of)
        rows = self._conn.execute(
            "SELECT id, key_id, agent_id, method, path, status, known_at FROM api_calls ORDER BY known_at, id"
        ).fetchall()
        found = [
            ApiCall(
                id=row["id"],
                key_id=row["key_id"],
                agent_id=row["agent_id"],
                method=row["method"],
                path=row["path"],
                status=int(row["status"]),
                known_at=as_utc(datetime.fromisoformat(row["known_at"])),
            )
            for row in rows
            if as_utc(datetime.fromisoformat(row["known_at"])) <= cutoff
        ]
        if agent_id is not None:
            found = [call for call in found if call.agent_id == agent_id]
        return tuple(found)

    def count_api_calls(
        self,
        *,
        key_id: str,
        path: str,
        status_below: int,
        start: datetime,
        end: datetime,
    ) -> int:
        """One COUNT over the (key_id, known_at) index; the quota check runs this per call."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM api_calls"
            " WHERE key_id = ? AND path = ? AND status < ? AND known_at >= ? AND known_at <= ?",
            (
                key_id,
                path,
                int(status_below),
                as_utc(start).isoformat(),
                as_utc(end).isoformat(),
            ),
        ).fetchone()
        return int(row["n"])

    def save_eval(self, report: EvalSummary) -> EvalSummary:
        with self._lock:
            return self._save_eval_locked(report)

    def _save_eval_locked(self, report: EvalSummary) -> EvalSummary:
        empty = {name for name in ("series", "cases") if getattr(report, name) is None}
        self._conn.execute(
            "INSERT INTO eval_reports (id, known_at, payload) VALUES (?, ?, ?)",
            (report.id, report.known_at.isoformat(), report.model_dump_json(exclude=empty or None)),
        )
        self._commit()
        return report

    def evals(self, as_of: datetime, agent_id: str | None = None) -> tuple[EvalSummary, ...]:
        cutoff = as_utc(as_of)
        rows = self._conn.execute("SELECT payload, known_at FROM eval_reports").fetchall()
        visible = [
            EvalSummary.model_validate_json(row["payload"])
            for row in rows
            if as_utc(datetime.fromisoformat(row["known_at"])) <= cutoff
        ]
        if agent_id is not None:
            visible = [item for item in visible if item.dataset in {None, agent_id}]
        return tuple(sorted(visible, key=lambda item: (item.known_at, item.id), reverse=True))

    def eval_report(self, eval_id: str) -> EvalSummary | None:
        row = self._conn.execute("SELECT payload FROM eval_reports WHERE id = ?", (eval_id,)).fetchone()
        if row is None:
            return None
        return EvalSummary.model_validate_json(row["payload"])

    def publish_eval(self, agent_id: str, report: dict, known_at: datetime) -> None:
        with self._lock:
            return self._publish_eval_locked(agent_id, report, known_at)

    def _publish_eval_locked(self, agent_id: str, report: dict, known_at: datetime) -> None:
        """Record the frozen public comparison for one agent. A second publish of the same agent is a no-op."""

        self._conn.execute(
            "INSERT OR IGNORE INTO published_evals (agent_id, known_at, payload) VALUES (?, ?, ?)",
            (agent_id, as_utc(known_at).isoformat(), json.dumps(report)),
        )
        self._commit()

    def published_eval(self, agent_id: str, as_of: datetime) -> dict | None:
        row = self._conn.execute(
            "SELECT payload, known_at FROM published_evals WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()
        if row is None or as_utc(datetime.fromisoformat(row["known_at"])) > as_utc(as_of):
            return None
        loaded = json.loads(row["payload"])
        return loaded if isinstance(loaded, dict) else None

    def latest_eval(self, as_of: datetime, agent_id: str | None = None) -> EvalSummary | None:
        cutoff = as_utc(as_of)
        rows = self._conn.execute("SELECT payload, known_at FROM eval_reports").fetchall()
        visible = [
            EvalSummary.model_validate_json(row["payload"])
            for row in rows
            if as_utc(datetime.fromisoformat(row["known_at"])) <= cutoff
        ]
        if agent_id is not None:
            visible = [item for item in visible if item.dataset in {None, agent_id}]
        if not visible:
            return None
        return max(visible, key=lambda item: item.known_at)

    def remember_idempotency(self, key_id: str, idem_key: str, body_hash: str, status: int, response_json: str, now: datetime) -> None:
        with self._lock:
            return self._remember_idempotency_locked(key_id, idem_key, body_hash, status, response_json, now)

    def _remember_idempotency_locked(self, key_id: str, idem_key: str, body_hash: str, status: int, response_json: str, now: datetime) -> None:
        self._conn.execute(
            """
            INSERT INTO idempotency (key_id, idem_key, body_hash, status, response_json, known_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (key_id, idem_key, body_hash, status, response_json, as_utc(now).isoformat()),
        )
        self._commit()

    def idempotency(self, key_id: str, idem_key: str) -> tuple[str, int, str] | None:
        row = self._conn.execute(
            "SELECT body_hash, status, response_json FROM idempotency WHERE key_id = ? AND idem_key = ?",
            (key_id, idem_key),
        ).fetchone()
        if row is None:
            return None
        return row["body_hash"], int(row["status"]), row["response_json"]

    def _insert_checkback(self, item: CheckBack) -> None:
        self._conn.execute(
            "INSERT INTO checkbacks (id, case_id, horizon, due_at, known_at, payload) VALUES (?, ?, ?, ?, ?, ?)",
            (
                item.id,
                item.case_id,
                item.horizon,
                item.due_at.isoformat(),
                item.known_at.isoformat(),
                item.model_dump_json(exclude_none=True),
            ),
        )

    def _checkbacks_by_case(self, case_ids: Sequence[str] | None = None) -> dict[str, list[CheckBack]]:
        grouped: dict[str, list[CheckBack]] = {}
        for item in self._load_checkbacks(case_ids):
            grouped.setdefault(item.case_id, []).append(item)
        return grouped

    def _readings_by_checkback(
        self, case_ids: Sequence[str] | None = None
    ) -> dict[str, list[CheckBackReading]]:
        grouped: dict[str, list[CheckBackReading]] = {}
        for row in self._load_readings(case_ids):
            grouped.setdefault(row.checkback_id, []).append(row)
        return grouped

    def _warnings_by_case(self, case_ids: Sequence[str] | None = None) -> dict[str, list[CaseWarning]]:
        rows = self._conn.execute(
            "SELECT payload FROM case_warnings"
            + ("" if case_ids is None else f" WHERE case_id IN ({','.join('?' for _ in case_ids)})")
            + " ORDER BY known_at, id",
            () if case_ids is None else tuple(case_ids),
        ).fetchall()
        grouped: dict[str, list[CaseWarning]] = {}
        for row in rows:
            item = CaseWarning.model_validate_json(row["payload"])
            grouped.setdefault(item.case_id, []).append(item)
        return grouped

    def _decorate_case(
        self,
        case: Case,
        cutoff: datetime,
        *,
        executions: dict[str, list[tuple[datetime, Execution]]] | None = None,
        checkbacks: dict[str, list[CheckBack]] | None = None,
        readings: dict[str, list[CheckBackReading]] | None = None,
        warnings: dict[str, list[CaseWarning]] | None = None,
    ) -> Case:
        executions = self._executions_by_case() if executions is None else executions
        checkbacks = self._checkbacks_by_case() if checkbacks is None else checkbacks
        readings = self._readings_by_checkback() if readings is None else readings
        warnings = self._warnings_by_case() if warnings is None else warnings
        visible_checkbacks = []
        for item in checkbacks.get(case.id, ()):
            if item.known_at > cutoff:
                continue
            item_readings = [
                row for row in readings.get(item.id, ()) if row.known_at <= cutoff
            ]
            visible_checkbacks.append(
                apply_reading(item, item_readings[-1] if item_readings else None)
            )
        visible_executions = [row for when, row in executions.get(case.id, ()) if when <= cutoff]
        execution = visible_executions[-1] if visible_executions else None
        visible_warnings = tuple(
            item.text for item in warnings.get(case.id, ()) if item.known_at <= cutoff
        )
        return case.model_copy(
            update={
                "check_backs": tuple(visible_checkbacks),
                "execution": execution,
                "warnings": visible_warnings,
            }
        )

    def _executions_by_case(
        self, case_ids: Sequence[str] | None = None
    ) -> dict[str, list[tuple[datetime, Execution]]]:
        """Executions in version order, per case: one query instead of one per case."""
        if case_ids is None:
            rows = self._conn.execute(
                "SELECT case_id, payload, known_at FROM executions ORDER BY case_id, version"
            ).fetchall()
        else:
            marks = ", ".join("?" for _ in case_ids)
            rows = self._conn.execute(
                "SELECT case_id, payload, known_at FROM executions"
                f" WHERE case_id IN ({marks}) ORDER BY case_id, version",
                tuple(case_ids),
            ).fetchall()
        grouped: dict[str, list[tuple[datetime, Execution]]] = {}
        for row in rows:
            grouped.setdefault(row["case_id"], []).append(
                (
                    as_utc(datetime.fromisoformat(row["known_at"])),
                    Execution.model_validate_json(row["payload"]),
                )
            )
        return grouped

    def _rules_closed_at(self, cutoff: datetime) -> tuple[RuleVersion, ...]:
        decoded = self._decode()
        return _closed_rules(decoded.rules, decoded.rule_changes, cutoff)

    def _load_checkbacks(self, case_ids: Sequence[str] | None = None) -> tuple[CheckBack, ...]:
        rows = self._conn.execute(
            "SELECT payload FROM checkbacks"
            + ("" if case_ids is None else f" WHERE case_id IN ({','.join('?' for _ in case_ids)})"),
            () if case_ids is None else tuple(case_ids),
        ).fetchall()
        return tuple(CheckBack.model_validate_json(row["payload"]) for row in rows)

    def _load_readings(self, case_ids: Sequence[str] | None = None) -> tuple[CheckBackReading, ...]:
        rows = self._conn.execute(
            "SELECT payload FROM checkback_readings"
            + (
                ""
                if case_ids is None
                else f" WHERE checkback_id IN (SELECT id FROM checkbacks WHERE case_id IN ({','.join('?' for _ in case_ids)}))"
            )
            + " ORDER BY known_at, id",
            () if case_ids is None else tuple(case_ids),
        ).fetchall()
        return tuple(CheckBackReading.model_validate_json(row["payload"]) for row in rows)

    def _load_rule_changes(self) -> tuple[RuleChange, ...]:
        rows = self._conn.execute("SELECT payload FROM rule_changes").fetchall()
        return tuple(RuleChange.model_validate_json(row["payload"]) for row in rows)


def apply_reading(item: CheckBack, reading: CheckBackReading | None) -> CheckBack:
    """A check-back with its latest reading's status, read time and prices applied."""
    if reading is None:
        return item
    return item.model_copy(
        update={
            "status": reading.status,
            "known_at": reading.known_at,
            "price_usd": reading.price_usd,
            "liquidity_usd": reading.liquidity_usd,
            "sol_price_usd": reading.sol_price_usd,
            "resolution": reading.resolution,
            "source": reading.source,
            "attempts": reading.attempts,
            "error": reading.error,
        }
    )
