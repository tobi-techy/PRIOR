# Prior cross-surface issue review

**Review date:** 7 December 2026 at `4c5580ff276744f16c7ec59bfa445d8e8f4e7c2c`  
**Status re-verified:** 14 December 2026 at `90e8a5f` (current `main`)  
**Scope:** Python SDK, TypeScript SDK, REST API, console contract, agent setup instructions, MCP, store, replay, and the published documentation (rendered from `docs/` in this tree; see the path map below).

This report records reproducible behavior in this checkout. It is intended as an implementation handoff. The examples use synthetic cases, temporary SQLite databases, and a dummy string (`DUMMY_NOT_A_REAL_KEY`); no wallet secret or trade was used. A passing test suite does not negate the failures below: the missing combinations are not covered by those tests.

## Status on `main` (`90e8a5f`, 14 December 2026)

`main` now contains fixes for four of the six findings and part of a fifth. Whoever picks this up should read the **Status** line under each issue before implementing anything: four of them are already merged, and a green re-implementation of merged work is wasted effort.

| # | Finding | Status on `main` | Fix |
|---|---|---|---|
| 1 | SDK recall→record fails replay | **Fixed** | `#127` |
| 2 | Retrieval identity: handle vs version id, similar cases | **Fixed** | `#127` |
| 3 | Test/live and synthetic data mix within one agent | **Partly fixed**: the case list is partitioned, recall/similar/MCP/case-detail are not | `#130`; remaining gaps written down in [`docs/internal/partition.md`](../docs/internal/partition.md) |
| 4 | REST and MCP accept forbidden secret fields | **Fixed** | `#129` |
| 5 | MCP list→get rule handoff fails with `rule_id` | **Fixed** | `#131` |
| 6 | TypeScript rules example filters on a status that does not exist | **Example and type fixed; the filter semantics the review flagged are still open** | `#131` |

The re-verification used the public `prior.sdk.Prior.local` client and a real `create_app(store)` server on `127.0.0.1`, with the same fixtures as the original reproductions; the observed results are quoted under each issue. Two findings still need work: the unwritten half of the `(agent_id, env)` partition (Issue 3), and which version `status` filters on (Issue 6).

## Where the cited documentation lives

The pages cited below are rendered from files in this tree, and the deployed URLs drift away from them. A fixer should edit these files:

| Page | File |
|---|---|
| quickstart | [`docs/get-started/quickstart.mdx`](../docs/get-started/quickstart.mdx) |
| agent setup prompt | [`docs/agents/setup-prompt.mdx`](../docs/agents/setup-prompt.mdx) |
| MCP reference | [`docs/agents/mcp.mdx`](../docs/agents/mcp.mdx) |
| replay concepts | [`docs/concepts/replay.mdx`](../docs/concepts/replay.mdx) |
| console tour | [`docs/console/tour.mdx`](../docs/console/tour.mdx) |
| safety | [`docs/safety.mdx`](../docs/safety.mdx) |
| TypeScript operations | [`docs/typescript/operations.mdx`](../docs/typescript/operations.mdx) |
| status | [`docs/status.mdx`](../docs/status.mdx) |
| CLI reference | [`docs/reference/cli.mdx`](../docs/reference/cli.mdx) |

## Environment and verification method

| Item | Environment used |
|---|---|
| Host | Linux `7.3.6-300.fc45.x86_64`, x86_64, unprivileged UID 1000 |
| Python | CPython 3.12.15 in `/tmp/prior-test-venv`; editable install of this checkout with `[dev]` |
| Python dependencies | Pydantic 2.14.4, FastAPI 0.165.0, Uvicorn 0.55.0, pytest 9.2.0 |
| TypeScript | Node 22.23.3, npm 10.9.9; `npm ci` in `sdk/` |
| Storage | A new SQLite file under `TemporaryDirectory()` for each focused reproduction |
| HTTP verification | FastAPI `TestClient` against `create_app(store)`; separate localhost Uvicorn `/health` check returned HTTP 200 |
| Live documentation | `https://prior.mintlify.site/` returned HTTP 200; its published Markdown pages and `/llms-full.txt` were read on 7 December 2026 |
| Test suites | `python -m pytest -q`: **952 passed, 1 skipped, 17 subtests passed**. `npm test --prefix sdk`: **18 passed** when the live integration test could use the temporary Python environment |

The first Python suite run stopped at an MCP HTTP test because the restricted sandbox could not use localhost sockets. The focused test and full suite completed with localhost socket access. The TypeScript unit test had the same sandbox constraint. The one Python skip is a file ownership test requiring `CAP_CHOWN`/root. The suite results above are from the completed runs, not the stalled runs.

**Limits of this review:** No hosted Prior service, deployed console UI, real CoinGecko/Jupiter feed, wallet, or live trade was used. The console pages describe a design and [the status page](https://prior.mintlify.site/status) says UI wiring is next. Findings about that UI concern its documented data contract and the API it would consume, not a running console frontend.

## Issue 1 — A normal Python SDK recall→record sequence fails replay

**Priority:** High. **Surface:** Python SDK, agent setup prompt, quickstart, replay. **Type:** Code behavior and incorrect documentation example.

**Status on `main`: fixed (`#127`).** The published local sequence on `90e8a5f` now returns `accepted=True, passed=True, violations=[]`: `record()` takes its `decided_at` from the attached recall's cutoff, and the REST record route refuses a `decided_at` that disagrees with it. The transport question below is the part of this issue that is still unanswered.

### Contract and reproduction

The live [quickstart](https://prior.mintlify.site/get-started/quickstart) and [agent setup prompt](https://prior.mintlify.site/agents/setup-prompt) call `recall()` immediately before `record(..., recall=mem)` without passing timestamps. The quickstart prints `replay passed: True`; the landing page asserts it.

With the pinned Python environment and an empty temporary database, the published sequence accepted the case but failed replay:

```python
from tempfile import TemporaryDirectory
from prior.sdk import Prior

with TemporaryDirectory() as directory:
    p = Prior.local(f"{directory}/prior.db", agent_id="launch-scout", strict=True)
    token = {"mint": "fixture-mint", "symbol": "FIX", "venue": "fixture"}
    facts = {"price_usd": 0.0412, "sol_price_usd": 238.10,
             "top10_holders_pct": 41.2}
    mem = p.recall(instrument=token, facts=facts)
    case = p.record("buy", instrument=token, facts=facts, recall=mem,
                    kind="spot", synthetic=True)
    audit = p.replay(case.id)
    print(case.accepted, audit.passed, audit.violations)
    p.close()
```

Observed: `accepted=True`, `passed=False`, violation `recalled.cutoff is not decided_at`. In the focused run, the two timestamps differed by about **0.8 ms**. [`recall()`](../prior/sdk/client.py) chooses `utc_now()` for its cutoff; [`record()`](../prior/sdk/client.py) independently chooses `utc_now()` for `seen_at` and then uses that as `decided_at`. [`replay()`](../prior/replay.py) requires the stored recalled cutoff to equal `case.decided_at` exactly. This is a deterministic incompatibility, not a flaky clock or late market data.

**Impact:** The primary advertised integration pattern produces a failing audit on an otherwise valid decision. An agent following the setup prompt will likely add a test that fails, or may ignore a real audit failure because the quickstart taught it to expect a pass.

### Recommended mitigation

Define one canonical cutoff for an SDK decision and carry it through recall, record, and replay. A minimal compatibility fix is to default `record.decided_at` to `recall.cutoff` when a non-degraded `recall` is supplied, while enforcing `seen_at <= cutoff <= recorded_at`. If `decided_at` is meant to represent the later moment the strategy actually decided, preserve that separate event time and make replay use the stored recall cutoff; do not silently claim that the later time was the retrieval cutoff. Pick one documented contract and enforce it at write time. Update the Python quickstart, agent prompt, and landing page to use and explain it.

**Regression test:** Use the *public* `prior.sdk.Prior` to recall, record with the returned recall object, and replay without manually supplied timestamps. Assert the case was accepted and the audit passes. Existing [local SDK tests](../prior/sdk/tests/test_local.py) do not attach their recall result to the case in their passing replay test.

### Still open: the stored retrieval set has two owners

The cutoff is now consistent, but *who owns the recalled set* still depends on the transport, and the report says nothing about it, so a reader has no way to know which recall the audit proves.

- **Local mode (`Prior.local`)**: the caller's `recall=` argument is stored and audited. The agent's own retrieval is what replay rebuilds.
- **HTTP (`POST /v1/cases`)**: the route builds the `Case` without the client's `recalled` field and [`record_decision`](../prior/services/decisions.py) attaches a recall the server runs at `decided_at`. The caller's retrieval set is silently discarded; the audit then proves the server's retrieval, not the one the agent says it saw.

Verified on `90e8a5f` against a served `create_app(store)`:

```text
POST /v1/cases   recalled.cutoff = decided_at - 3h
  -> 400 invalid_request: decided_at must equal the recall cutoff when recall is attached
```

So a mismatched cutoff is now refused, which closes the failure but not the question. Accepted fix: either store the caller's `recalled` block over HTTP and audit it (the two transports then agree), or document that over HTTP the server owns the retrieval set and recomputes it at `decided_at`, and say so where `recall`/`record` are described. The one thing to avoid is leaving both behaviours implied.

## Issue 2 — SDK recall identities and replay identities disagree

**Priority:** High. **Surface:** Python SDK, replay, similar-case memory, quickstart. **Type:** Code behavior and incorrect documentation examples.

**Status on `main`: fixed (`#127`).** Replay now audits against immutable rule-version ids, and the SDK's stored retrieval carries them: a local recall→record→replay whose retrieval hits a `current` rule returns `accepted=True, passed=True, violations=[]` on `90e8a5f`, with `recalled.retrieved` naming `rv_r14_v1` rather than the `R-14` display handle.

This is independent of Issue 1: supplying the same explicit timestamp to recall and record removes the cutoff violation but **does not** fix these retrieval mismatches.

### Rule hit

In the documented “teach R-14” scenario, the SDK’s [`_recalled_block()`](../prior/sdk/client.py) stores a matched rule by its display `handle`, such as `R-14`. Core [`recall()`](../prior/recall.py) emits a `RetrievedItem` whose ID is the immutable rule-version ID, such as `rv_r14_v1`. [`replay()`](../prior/replay.py) compares the two sets and asks the store for the `known_at` of the SDK’s claimed ID. The store has `rv_r14_v1`, not `R-14`.

Focused result with a current rule, explicit matching timestamps, and the same facts:

```text
recall: rule id=rv_r14_v1, handle=R-14, hint=skip
replay: passed=False
violations:
  - retrieval set does not match the stored decision record
  - stored retrieval rule R-14 is not in storage
```

The live [quickstart](https://prior.mintlify.site/get-started/quickstart) shows this rule scenario as `replay passed: True`.

### Similar case

The SDK adds similar cases to the stored `recalled.retrieved` set. Core `recall()` returns similar cases separately but its `retrieved` tuple contains rules/playbooks only. After recording one earlier case, recalling it as a similar case for a second decision, and recording the second decision with explicit matching timestamps, replay returned:

```text
similar_cases: [<first case ID>]
replay_match=False
passed=False
violations: ["retrieval set does not match the stored decision record"]
```

The similar case may influence the hint through [`services.policy.decide()`](../prior/services/policy.py). Yet the replay comparison and `objects_touched` list do not use the same representation for it. This also weakens the literal [replay documentation](https://prior.mintlify.site/concepts/replay) statement that the audit checks every object the decision touched.

**Impact:** Useful memory makes the replay proof fail. A strategy that starts with an empty store can appear healthy and then lose its audit guarantee as soon as a rule or similar case exists. The failure is not evidence of lookahead; it is an identity/representation mismatch.

### Recommended mitigation

Use immutable IDs as the audit identity everywhere. Keep `handle` only for display. Decide whether similar cases are retrievable audit objects; because they can affect the decision, the stronger contract is to include their IDs, scores, and effective `known_at` in both stored and rebuilt retrieval sets and in `objects_touched`/`max_known_at`. Preserve deterministic ordering and a single score normalization rule. Update the wire schema and migrate or version older decision records carefully so historical cases are not silently reinterpreted.

**Regression tests:** Record via the public SDK and replay (a) an empty-memory case, (b) a case with a matched rule, (c) a case with a similar settled case, and (d) both together. Assert exact immutable IDs, scores, cutoff, `objects_touched`, and pass/fail behavior. Test a deliberately future rule and future outcome still fail or are excluded. Current [core replay tests](../tests/test_prior_replay.py) build records through a different path, and the [SDK local test](../prior/sdk/tests/test_local.py) does not attach recall.

## Issue 3 — Test/live and synthetic data mix within one agent

**Priority:** Critical for data integrity. **Surface:** REST API, MCP, local SDK, store, console contract, learning and evals. **Type:** Missing isolation boundary; documentation claim is false.

**Status on `main`: partly fixed (`#130`).** `GET /v1/cases` is now partitioned by key environment, and `POST /v1/cases` binds `env` to the key. The rest of the namespace is still open, and [`docs/internal/partition.md`](../docs/internal/partition.md) now says so in the same order this issue ranked the gaps. Verified still open on `90e8a5f`:

| Probe | Result |
|---|---|
| `POST /v1/cases` with a **test** key and `synthetic: false` | `201`, stored `env=test, synthetic=False` |
| MCP `prior_record_case` with a test key and body `env: "live", synthetic: false` | stored `env=live, synthetic=False` |
| `GET /v1/cases` with a live key vs a test key of one agent | partitioned (fixed) |
| recall / similar cases, `GET /v1/cases/{id}` | not partitioned (unchanged) |

So the list boundary is real and the rest is not, which is exactly the state `docs/internal/partition.md` records; no page should claim "they never mix" until the table above is all "fixed".

The [console tour](https://prior.mintlify.site/console/tour) says “Test / Live … They never mix.” The [quickstart](https://prior.mintlify.site/get-started/quickstart) says `synthetic=True` marks test data so it never mixes with real results.

### Observed behavior

1. Create two API keys for **the same** `agent_id`: one `env="test"`, one `env="live"`.
2. Record `case_test` with the test key and `case_live` with the live key. Both `POST /v1/cases` calls returned **201**.
3. Call `GET /v1/cases` with each key. Both responses contained **both** `case_test (test)` and `case_live (live)`.
4. In local SDK mode, record a synthetic case for an agent, then recall with the same agent and another instrument. That synthetic case appeared in `similar_cases`; `synthetic` did not isolate recall.
5. An authenticated MCP `prior_record_case` call made with a **test** key and body fields `env="live", synthetic=False` succeeded and stored a live, non-synthetic case. MCP `prior_check` also accepted an `env="live"` trade under a test key (while retaining the key’s synthetic flag).

The REST [case list](../prior/api/routes/cases.py) filters by `agent_id`, not key environment. Core [recall](../prior/recall.py) and [similarity](../prior/services/similar.py) do not take an environment or synthetic partition. [RuleVersion](../prior/core/models.py) does not have an environment field. MCP [`prior_record_case`](../prior/mcp/tools.py) and [`prior_check`](../prior/mcp/tools.py) allow client-supplied `env`; the former also accepts client-supplied `synthetic` while the tool dispatcher supplies the authenticated key separately. The REST record route binds `env` to the key, but does not prevent a test key from submitting `synthetic=False`.

**Impact:** Test cases can appear in live views and influence similar-case advice, rules, consolidation, and evaluation for a shared agent. Live activity is visible to a test key with the same agent ID and `read` scope. MCP can mislabel a write across the claimed key environment boundary. This is a data-quality and authorization issue even though the existing tests do enforce *agent-to-agent* tenancy.

### Recommended mitigation

Define a memory namespace that includes at least `(agent_id, env)` and decide explicitly whether `synthetic` is a separate partition within an environment. Bind `env` and the allowed `synthetic` value to the authenticated key for **every HTTP write surface**, including MCP; reject contradictory caller fields. Apply the namespace to all reads, recall, similarity, rule evidence, consolidation, check-backs, evals, and console aggregates. If the intent is instead “one agent ID per environment,” enforce that model in key issuance and state it in the docs; merely filtering the console list would leave learning contaminated. Since existing rule versions lack `env`, design a migration or quarantine for ambiguous historical data before claiming isolation.

**Regression tests:** Same agent with one test key and one live key: verify case detail/list, recall, similar cases, rule list, check-backs, overview, evals, MCP list/check/record, and key-scoped writes cannot cross. Include contradictory `env` and `synthetic` values on both REST and MCP. Existing [tenancy tests](../tests/api/test_tenancy.py) mainly exercise different agent IDs and therefore do not prove this boundary.

## Issue 4 — REST and MCP accept fields documented as forbidden secrets

**Priority:** Critical for credential handling. **Surface:** REST API, MCP, store, safety documentation. **Type:** Missing server-side validation.

**Status on `main`: fixed (`#129`).** One validator sits at the write boundary and both surfaces call it. Verified on `90e8a5f`, with the same harmless sentinel:

```text
POST /v1/cases   facts.private_key = "DUMMY_NOT_A_REAL_KEY"
  -> 422 invalid_request / secret_field / field "snapshot.facts.private_key"
MCP prior_record_case   facts.seed_phrase = "DUMMY_NOT_A_REAL_KEY"
  -> PriorError / secret_field / field "snapshot.facts.seed_phrase"
```

Both name the offending **path** and neither echoes the value.

The live [safety page](https://prior.mintlify.site/safety) promises that Prior refuses facts named `private_key`, `secret_key`, `seed`, `seed_phrase`, `mnemonic`, `keypair`, or `secret`. The Python and TypeScript SDKs and adapters contain protections, but the store and server do not provide the same guarantee to direct callers.

### Observed behavior

With a harmless sentinel value, an authenticated `POST /v1/cases` containing:

```json
{"snapshot":{"seen_at":"<current UTC time>","facts":{"private_key":"DUMMY_NOT_A_REAL_KEY"}}}
```

returned **201**. Reading the case from the SQLite store returned `snapshot.facts.private_key == "DUMMY_NOT_A_REAL_KEY"`. A direct MCP `prior_record_case` call did the same. Only the rest of the required Case fields were added to the request. No actual secret was sent.

The REST [record route](../prior/api/routes/cases.py) passes `snapshot` to `Snapshot.model_validate`; [`Snapshot`](../prior/core/models.py) accepts arbitrary facts, and [`Store.record_case`](../prior/store/sqlite.py) writes the resulting JSON. MCP [`prior_record_case`](../prior/mcp/tools.py) reaches the same store without the SDK’s recursive secret check. MCP’s API-token pattern check is not a general private-key-field check.

**Impact:** A caller using REST or MCP can persist sensitive material in an append-only case. Any authorized case read can then return it. SDK-side validation alone cannot satisfy the platform-level “No keys, ever” promise.

### Recommended mitigation

Put one recursive, input-value-safe validator at the common server/store write boundary and invoke it before serialization or side effects. Cover fact keys at any depth, instrument and metadata, the 64-byte Solana keypair-array shape, and any other accepted free-form payload. Reuse the same validator from Python SDK, TypeScript SDK, REST, and MCP so behavior cannot drift. Return only the offending **field path**, never its value, in errors or logs. Avoid claiming that arbitrary secret strings can be detected perfectly; document the exact names and shapes rejected. For existing contaminated databases, treat the data as exposed: rotate affected credentials and perform a controlled data-remediation/migration process. The append-only policy requires an explicit exception or replacement strategy for removal.

**Regression tests:** Submit a sentinel `private_key` and nested `seed_phrase` through REST and MCP and assert rejection, no case row, no spill/audit row containing the value, and no value in error text. Also verify the existing Python and TypeScript SDK protections remain consistent. Current secret tests largely cover SDKs and adapters, not direct REST/MCP record requests.

## Issue 5 — MCP list→get rule handoff fails with `rule_id`

**Priority:** Medium. **Surface:** MCP and agent workflows. **Type:** API identifier mismatch.

**Status on `main`: fixed (`#131`).** [`_find_rule`](../prior/mcp/tools.py) now matches `version.id`, `version.rule_id` and `version.handle`, so the `rule_id` that `prior_rules` returns resolves directly in `prior_get_rule`.

The live [MCP reference](https://prior.mintlify.site/agents/mcp) says `prior_get_rule` requires `rule_id`. `prior_rules` returns a row containing both `id` (version ID) and `rule_id` (logical rule ID). A rule with `id="rv_123"`, `rule_id="rule_123"`, `handle="R-1"` produced:

```text
prior_rules:       rule_id=rule_123, id=rv_123
prior_get_rule("rule_123"): not_found
prior_get_rule("rv_123"):   succeeds
prior_get_rule("R-1"):      succeeds
```

[`prior_get_rule`](../prior/mcp/tools.py) checks `version.id` or `version.handle` but not `version.rule_id`. Existing [MCP tests](../prior/mcp/tests/test_tools.py) use handles, so the documented list→get round trip is untested.

**Impact:** An agent that passes the `rule_id` it just received from `prior_rules` cannot inspect that rule’s versions or current version. This is especially likely for generated IDs where `rule_id`, version ID, and display handle differ.

**Recommended mitigation:** Accept `version.rule_id` as well as version ID and handle, or rename the argument and output contract consistently. Preserve agent scoping and handle ambiguity deterministically. Add a test that feeds the `rule_id` from `prior_rules` directly to `prior_get_rule`.

## Issue 6 — TypeScript rules example filters on a status that does not exist

**Priority:** Low to medium. **Surface:** TypeScript documentation and rules API. **Type:** Documentation error, plus permissive typing.

**Status on `main`: the example and the type are fixed (`#131`); the filter semantics are still open.** [`docs/typescript/operations.mdx`](../docs/typescript/operations.mdx) now uses `status: "current"` and `RuleQuery.status` is typed as `RuleStatus` in [`sdk/src/types.ts`](../sdk/src/types.ts). What remains is the second half of this finding: `status` selects the **newest** version's state, not "the lineage has a version in this state".

The live [TypeScript operations guide](https://prior.mintlify.site/typescript/operations) uses:

```ts
await prior.rules.list({ asOf: new Date(), status: "active", scope: "agent" });
```

The [rule model](../prior/core/models.py) statuses are `proposed`, `current`, `replaced`, `revoked`, and `paused`. In a focused run against a current rule, `status=active` returned **0** rows and `status=current` returned **1**. The TypeScript [`RuleQuery.status`](../sdk/src/types.ts) is typed as an unrestricted `string`, so the erroneous example compiles.

**The `status` filter also has a semantics gap, still open.** [`_rule_matches`](../prior/api/routes/rules.py) compares only `versions[-1].status`, the newest version, so a filter for a state held by an earlier version of the lineage finds nothing. One lineage, `current` v1 plus `proposed` v2, at a cutoff after both:

```text
GET /v1/rules                -> [('rule_line', 'proposed', 2)]
GET /v1/rules?status=current -> []
```

**Impact:** Copying the example makes a populated agent appear to have no active rules, and a lineage mid-edit disappears from a `current` listing even though agents are still governed by its current version.

**Recommended mitigation:** Change the example to `status: "current"`; type `RuleQuery.status` as the documented status union, and add a compile-time or documentation-snippet check plus a small live API assertion. Separately, decide and document whether `status` means "the newest version has this state" or "any version has this state", then make `_rule_matches` and the docs agree; the latter reading is what governance questions usually want.

## Other documentation and product boundaries

- The console screenshots and controls are design previews. The live console pages say so, and the [status page](https://prior.mintlify.site/status) says UI wiring is next. The repository contains a [typed console API client](../console/client.py), not a runnable frontend. Keep this distinction prominent on pages that use present-tense verbs such as “click” or “press ⌘J”.
- The [CLI reference](https://prior.mintlify.site/reference/cli) notes that worker distillation and the live demo feed import modules from the repository’s `scripts/` directory, so those paths require a source checkout. This is an acknowledged packaging limitation, not a newly reproduced failure. The ordinary SDK, API, and MCP paths were tested without a live market feed.
- The published eval report in [README](../README.md) does **not** establish trading lift: the prediction set changed no decisions, and the spot set changed one of 506; its confidence interval includes zero. Treat console screenshots or explanatory examples implying strong lift as illustrations unless paired with a clearly labeled result and dataset.

## Suggested implementation order and acceptance gate

1. **Contain sensitive writes:** centralize secret-field validation for REST, MCP, and store writes; add sentinel-based negative tests.
2. **Define and enforce memory partitions:** key-bound `env`/`synthetic` on writes, and a complete partition on reads and learning. Audit existing data before enabling a claim of separation.
3. **Repair replay semantics:** one canonical cutoff; one immutable retrieval identity schema; include similar cases and outcomes that influence advice in the audit. Then update the published quickstart and agent instructions.
4. **Fix contract edges:** MCP `rule_id` lookup and the TypeScript `current` status example/type.
5. **Run a cross-surface acceptance matrix:** the same fixture through Python SDK, REST, TypeScript SDK, and MCP; compare accepted writes, visible reads, recall advice, and replay. Keep the existing full Python/TypeScript suites as regression gates, but do not use their green status alone as evidence that these cross-surface contracts hold.

No repository source changes were made as part of this review; this Markdown file is the deliverable.

### How each finding was reproduced

Every claim above comes from a probe run against `main` at `90e8a5f` with `/Users/tobi/Development/PRIOR/.venv/bin/python`. The technique behind each, so they can be repeated without keeping the scripts:

- **Issues 1-2, 5-6 (SDK, replay, rules):** build a throwaway `Store` on a temp path, seed an agent, a test key, one case and one rule with the fixtures in [prior/fixtures/tests/prior_factory.py](../prior/fixtures/tests/prior_factory.py), and keep `known_at` in order (case oldest, then each rule version), because `Store.record_rule` rejects a version older than an input it depends on. HTTP probes run `create_app(store)` through `uvicorn` on an ephemeral port in a background thread and pass the key as `Authorization: Bearer`.
- **Issue 3 (partition):** write through each surface with a **test** key and a body claiming `env: "live"`, `synthetic: false`, then read the stored row back and compare with the same agent's live key.
- **Issue 4 (secrets):** submit a harmless sentinel such as `"DUMMY_NOT_A_REAL_KEY"` under `facts.private_key` (REST) and `facts.seed_phrase` (MCP), and assert the error names the path without echoing the value.
- **Issue 6 (filter semantics):** one lineage with a `current` v1 and a `proposed` v2, then compare `GET /v1/rules` with `GET /v1/rules?status=current`.

Fixtures used a temp directory and an ephemeral port, so nothing touched the repository, its default database, or a live key. If these become permanent, the natural home is one cross-surface matrix test in `tests/` over a single fixture rather than one script per finding.
