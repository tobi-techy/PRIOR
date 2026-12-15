"""What the published REST reference says about each route, beyond what the code implies.

`scripts.docs.export_openapi` builds the specification from the FastAPI app and fills every
operation with the words in `OPERATIONS`. A route in `prior/api/routes/*.ROUTES` with no entry
here fails the export, so the reference cannot silently fall behind the API, and an entry for a
route that no longer exists fails it too.
"""

from __future__ import annotations

from typing import Any

SCOPE_NOTE = {
    "read": "Needs a key with the `read` scope.",
    "record": "Needs a key with the `record` scope.",
    "recall": "Needs a key with the `recall` scope.",
    "decide": "Needs a key with the `decide` scope: `admin`, or a guest key inside its own sandbox.",
    "admin": "Needs a key with the `admin` scope.",
    "provision": "Needs a `provision` key, the service key a console holds. `admin` does not imply it.",
    "public": "Public. No key is needed.",
}

PARAMS: dict[str, dict[str, Any]] = {
    "as_of": {
        "type": "string",
        "description": "ISO-8601 instant or a UTC date. The read returns only what was knowable at that moment. Defaults to now.",
    },
    "limit": {
        "type": "integer",
        "description": "Page size. Default 50, capped at 200.",
    },
    "cursor": {
        "type": "string",
        "description": "A `next_cursor` from an earlier page. A cursor that is not in the list returns 400.",
    },
    "window": {
        "type": "string",
        "enum": ["24h", "7d", "30d"],
        "description": "The comparison window. Default `7d`.",
    },
    "q": {
        "type": "string",
        "description": "Free text search over the listing.",
    },
    "status": {
        "type": "string",
        "description": "Only rows in this state.",
    },
    "kind": {
        "type": "string",
        "description": "Only rules of this kind.",
    },
    "subject": {
        "type": "string",
        "description": "Only rows scoped to this subject ID.",
    },
    "scope": {
        "type": "string",
        "enum": ["agent", "subject"],
        "description": "`agent` keeps only rules that apply to the whole agent, `subject` only rules bound to one subject.",
    },
    "rule_id": {
        "type": "string",
        "description": "Only this rule's versions.",
    },
    "sort": {
        "type": "string",
        "description": "Ordering for the listing.",
    },
    "fields": {
        "type": "string",
        "enum": ["summary"],
        "description": "`summary` returns the lighter projection the console lists with.",
    },
    "action": {
        "type": "string",
        "description": "Only cases that decided this way, so `buy`, `sell` or `skip`.",
    },
    "decision": {
        "type": "string",
        "description": "Only cases whose decision hint was this one.",
    },
    "k": {
        "type": "integer",
        "description": "How many similar cases to return. Default 5, at most 20.",
    },
    "view": {
        "type": "string",
        "enum": ["joined"],
        "description": "`joined` returns each check back next to its case and its latest reading.",
    },
    "overdue": {
        "type": "boolean",
        "description": "Only readings whose due time has passed without a result.",
    },
    "horizon": {
        "type": "string",
        "description": "Only readings at this horizon, so `1h`, `24h`, `7d` or `resolution`.",
    },
    "case_id": {
        "type": "string",
        "description": "Only readings for this case.",
    },
    "stream": {
        "type": "string",
        "enum": ["1", "true", "yes"],
        "description": "Stream the recall as server-sent events, one named step per event.",
    },
    "mint": {
        "type": "string",
        "description": "The Solana mint address, base58.",
        "in_path": True,
    },
    "case_id_path": {
        "type": "string",
        "description": "The case ID.",
        "in_path": True,
    },
    "rule_id_path": {
        "type": "string",
        "description": "The rule version ID. A rule's `rule_id` handle and its version `id` both resolve.",
        "in_path": True,
    },
}

BODIES: dict[str, dict[str, Any]] = {
    "case": {
        "summary": "The decision",
        "description": "The instrument, the facts the agent saw, and what it decided. `recorded_at` and `synthetic` are required. `snapshot.seen_at` and its `facts` are what the recall returned, unchanged.",
    },
    "execution": {
        "summary": "One execution",
        "description": "One version of how the decision filled. A repeated `tx_sig` is the row already stored, not a new one.",
    },
    "recall": {
        "summary": "The facts to recall against",
        "description": "The snapshot to match on, and the moment to answer for. The server returns only rules and cases knowable at `as_of`.",
    },
    "key": {
        "summary": "The key to issue",
        "description": "A key is scoped to one agent and one environment. A key can only issue scopes it already holds.",
    },
    "reject": {
        "summary": "Why the proposal is retired",
        "description": "An optional reason, stored on the change.",
    },
    "replay": {
        "summary": "The agent to copy from",
        "description": "Optional. The demo agent is `base_agent_id`, then `PRIOR_DEMO_AGENT_ID`, then `ag_demo`. `limit` copies the newest N cases by `decided_at`.",
    },
    "eval_run": {
        "summary": "The comparison to run",
        "description": "`mode` is `walk_forward`, the only mode there is.",
    },
    "empty": {
        "summary": "No body",
        "description": "This route takes no request body. Send `{}` or nothing.",
    },
}

# ("METHOD", "/v1/path") -> tag, summary, description, params, body, responses.
OPERATIONS: dict[tuple[str, str], dict[str, Any]] = {
    ("GET", "/v1/cases"): {
        "tag": "Cases",
        "summary": "List cases",
        "description": "Every case this key's agent recorded in its own environment, newest first. Each row carries the instrument, the decision, the snapshot's facts with the moment each was read, and the settled outcome when there is one. `fields=summary` returns the lighter projection the console lists with.",
        "params": ["as_of", "limit", "cursor", "q", "action", "decision", "sort", "fields"],
        "example": "GET /cases",
    },
    ("POST", "/v1/cases"): {
        "tag": "Cases",
        "summary": "Record a case",
        "description": "Store one decision together with the facts it was made on. `snapshot.seen_at` and its `facts` come straight from the recall, so the case holds what the agent actually saw. `horizons` sets the check backs to schedule; without it the case gets its kind's defaults. Returns 201 with the stored case and its replay audit, which is `{\"state\": \"pending\"}` until the worker audits it.",
        "body": "case",
        "request_example": "POST /cases",
        "example": "POST /cases",
        "status": 201,
    },
    ("GET", "/v1/cases/{case_id}"): {
        "tag": "Cases",
        "summary": "Get a case",
        "description": "One case with everything it holds: the snapshot, the decision, the outcome, the executions, the check backs with their latest readings, the market block as it stood at the decision, and the stored replay audit once the worker has run it.",
        "params": ["case_id_path", "as_of"],
        "example": "GET /cases/{case_id}",
    },
    ("POST", "/v1/cases/{case_id}/execution"): {
        "tag": "Cases",
        "summary": "Record an execution",
        "description": "Append one execution version to a case: `status` is `filled`, `failed`, `partial` or `not_sent`, with `fills`, `filled_pct`, `quote_price`, `fill_price`, `slippage_pct`, `fees_usd` and the `tx_sig` when there is one. A fill is measured against CoinGecko minute bars when the deployment holds a key, and reported as pending when it does not.",
        "params": ["case_id_path"],
        "body": "execution",
        "request_example": "POST /cases/{case_id}/execution",
        "example": "POST /cases/{case_id}/execution",
        "status": 201,
    },
    ("GET", "/v1/cases/{case_id}/lineage"): {
        "tag": "Cases",
        "summary": "Get a case's lineage",
        "description": "Every object whose knowledge time is later than the cutoff: the cases, readings, rules and outcomes a replay at `as_of` would have to know about. An empty list is the proof that the decision could have been made then.",
        "params": ["case_id_path", "as_of"],
        "example": "GET /cases/{case_id}/lineage",
    },
    ("GET", "/v1/cases/{case_id}/similar"): {
        "tag": "Cases",
        "summary": "Get similar cases",
        "description": "The agent's cases most similar to this one, as known when it was decided. Each item carries `case_id`, `symbol`, `similarity` and `action`, plus `label`, `excess_return_pct` and `settled_at` once it settled.",
        "params": ["case_id_path", "as_of", "k"],
        "example": "GET /cases/{case_id}/similar",
    },
    ("GET", "/v1/cases/{case_id}/trace"): {
        "tag": "Cases",
        "summary": "Get a case's recall trace",
        "description": "The timed recall steps stored when the case was recorded: `visible_at`, `rules`, `similar` and `decide`, each with its `at`, `ms` and `detail`. A case recorded without a trace returns 404.",
        "params": ["case_id_path", "as_of"],
        "example": "GET /cases/{case_id}/trace",
    },
    ("POST", "/v1/cases/{case_id}/replay"): {
        "tag": "Cases",
        "summary": "Replay a case",
        "description": "Re-run the lookahead audit over the case's lineage at `as_of` and return every object the replay consulted with the time it became knowable. The stored audit is returned on the case as `replay`.",
        "params": ["case_id_path", "as_of"],
        "example": "POST /cases/{case_id}/replay",
    },
    ("GET", "/v1/cases/{case_id}/onchain"): {
        "tag": "On chain mints",
        "summary": "Compare a case's mint with mainnet",
        "description": "Read the case's mint account straight from a Solana RPC and put it next to what the case recorded. `recorded_agrees` is `true` or `false` when both sides carry the fact, and `null` when a side does not, so a missing reading never reads as a disagreement. The read is marked `read now, not at decision time`: it is a later check, never a fact folded back into the case.",
        "params": ["case_id_path", "as_of"],
        "example": "GET /cases/{case_id}/onchain",
    },
    ("GET", "/v1/mints/{mint}/onchain"): {
        "tag": "On chain mints",
        "summary": "Read a mint on chain",
        "description": "Decode an SPL mint account from a Solana RPC: the program that owns it (`spl_token` or `token_2022`), decimals, supply, and whether the mint and freeze authorities are still live or revoked. A bad address is `bad_address`, a mint with no account is `missing_account`. The RPC URL is never echoed.",
        "params": ["mint"],
        "example": "GET /mints/{mint}/onchain",
    },
    ("POST", "/v1/recall"): {
        "tag": "Recall",
        "summary": "Recall before a decision",
        "description": "The call an agent makes before it decides. Given the facts it is looking at and the moment it is deciding, it returns the rules and the past cases knowable at that moment, the matching memory, similar settled cases, and a `decision_hint` of `proceed` or `skip` with the reasons for it. Nothing learned after `as_of` is visible. `stream=1` returns the same work as server-sent events, one named step per event.",
        "params": ["stream"],
        "body": "recall",
        "request_example": "POST /recall",
        "example": "POST /recall",
    },
    ("GET", "/v1/rules"): {
        "tag": "Rules",
        "summary": "List rules",
        "description": "The latest version of every rule this agent holds, with its condition, status and the counts it was learned from. Filter by `status`, `kind`, `subject` or `scope`.",
        "params": ["as_of", "limit", "cursor", "status", "kind", "subject", "scope", "q"],
        "example": "GET /rules",
    },
    ("GET", "/v1/rules/{rule_id}"): {
        "tag": "Rules",
        "summary": "Get a rule",
        "description": "One rule with its full version history: what changed, when, by whom, and the tracked stats each version carries.",
        "params": ["rule_id_path", "as_of"],
        "example": "GET /rules/{rule_id}",
    },
    ("POST", "/v1/rules/{rule_id}/approve"): {
        "tag": "Rules",
        "summary": "Approve a proposed rule",
        "description": "Promote a proposed version to `current`, which is what lets it gate a recall. Approving a version that is not proposed returns 400.",
        "params": ["rule_id_path"],
        "body": "empty",
        "status": 200,
    },
    ("POST", "/v1/rules/{rule_id}/pause"): {
        "tag": "Rules",
        "summary": "Pause a live rule",
        "description": "Take a `current` rule out of the gate without retiring it. A paused rule stops matching in recall and can be resumed later. Pausing a version that is not current returns 400.",
        "params": ["rule_id_path"],
        "body": "empty",
        "status": 200,
    },
    ("POST", "/v1/rules/{rule_id}/reject"): {
        "tag": "Rules",
        "summary": "Reject a proposed rule",
        "description": "Retire a proposal with an optional `reason`. Only a proposed version is rejected; a live one returns 409, because a rule that has gated decisions is paused, not deleted.",
        "params": ["rule_id_path"],
        "body": "reject",
        "status": 200,
    },
    ("GET", "/v1/memory"): {
        "tag": "Memory",
        "summary": "List memory",
        "description": "The memory an agent recalls with, newest first: promoted rules, playbooks and the learned lessons they came from, each citing the cases behind it. Filter by `status`, `kind`, `subject`, `scope` or a single `rule_id`.",
        "params": ["as_of", "limit", "cursor", "status", "kind", "subject", "scope", "rule_id"],
        "example": "GET /memory",
    },
    ("GET", "/v1/memory/{rule_id}"): {
        "tag": "Memory",
        "summary": "Get a memory item",
        "description": "One memory item with its rule history, the cases it was learned from, and its current gate status.",
        "params": ["rule_id_path", "as_of"],
        "example": "GET /memory/{rule_id}",
    },
    ("POST", "/v1/memory/{rule_id}/promote"): {
        "tag": "Memory",
        "summary": "Promote memory",
        "description": "Promote a learned item in the memory table so recall returns it. This is the human action in the loop: nothing gates a recall until someone promotes it.",
        "params": ["rule_id_path"],
        "body": "empty",
        "status": 200,
    },
    ("POST", "/v1/memory/{rule_id}/revoke"): {
        "tag": "Memory",
        "summary": "Revoke memory",
        "description": "Retire a learned item so recall stops returning it. The history stays readable.",
        "params": ["rule_id_path"],
        "body": "empty",
        "status": 200,
    },
    ("GET", "/v1/checkbacks"): {
        "tag": "Check backs",
        "summary": "List check backs",
        "description": "The readings scheduled against settled and pending cases: `1h`, `6h`, `24h`, `7d` and `close` or `resolution`, each with its due time, its status and its last error when a pass failed. `view=joined` returns each reading next to its case and the settled numbers.",
        "params": ["as_of", "limit", "cursor", "status", "view", "sort", "overdue", "horizon", "case_id"],
        "example": "GET /checkbacks",
    },
    ("GET", "/v1/evals"): {
        "tag": "Evals",
        "summary": "List evals",
        "description": "Every completed walk-forward report for this agent, newest first: the arms, the weeks, the counts and the scripts behind them.",
        "params": ["as_of", "limit", "cursor"],
        "example": "GET /evals",
    },
    ("GET", "/v1/evals/latest"): {
        "tag": "Evals",
        "summary": "Get the latest eval",
        "description": "The newest report for this agent, which is the one the console's Evals tab leads with.",
        "params": ["as_of"],
        "example": "GET /evals/latest",
    },
    ("GET", "/v1/evals/published"): {
        "tag": "Evals",
        "summary": "Get the published eval",
        "description": "The frozen public comparison for the calling agent. Another agent's report is not here, and an agent with no published report gets 404.",
        "params": ["as_of"],
    },
    ("GET", "/v1/evals/{eval_id}"): {
        "tag": "Evals",
        "summary": "Get an eval",
        "description": "One report in full, including the per week table and the arms it compared.",
        "params": ["as_of"],
        "example": "GET /evals/{eval_id}",
    },
    ("POST", "/v1/evals/run"): {
        "tag": "Evals",
        "summary": "Run an eval",
        "description": "Start a walk-forward run over this agent's settled cases and return 202 with an `id` and `status: running`. The report lands on `GET /evals/{eval_id}` when the run finishes.",
        "body": "eval_run",
        "status": 202,
        "example": "POST /evals/run",
    },
    ("POST", "/v1/distill/run"): {
        "tag": "Evals",
        "summary": "Run consolidation",
        "description": "Screen the gate over this agent's settled cases and write the rules it accepts, as proposals. Nothing is promoted by this call. Returns what it considered, how many candidates it tried and the rule it proposed, if any.",
        "body": "empty",
        "example": "POST /distill/run",
    },
    ("GET", "/v1/overview"): {
        "tag": "Analysis",
        "summary": "Get the overview",
        "description": "The agent's numbers for a window next to the window before it: decisions, hit rate, dollars saved and missed, and an `execution_quality` block for the window's fills. `window` is `24h`, `7d` or `30d`.",
        "params": ["as_of", "window"],
        "example": "GET /overview",
    },
    ("GET", "/v1/usage"): {
        "tag": "Analysis",
        "summary": "List usage",
        "description": "Usage rows for the calling agent: cases recorded, recalls served and calls made, broken down by day and by key. Guest traffic counts under `guest`.",
        "params": ["as_of", "limit", "cursor"],
        "example": "GET /usage",
    },
    ("GET", "/v1/usage/summary"): {
        "tag": "Analysis",
        "summary": "Get the usage summary",
        "description": "The current calendar month: the `plan` with its `cases_per_month` and `calls_per_day` limits, what is `used`, and when it `resets_at`. `active_rules` counts rules whose newest visible version is current.",
        "params": ["as_of"],
        "example": "GET /usage/summary",
    },
    ("GET", "/v1/adapters"): {
        "tag": "Analysis",
        "summary": "List adapters",
        "description": "The execution adapters this agent has used, with the fills they recorded and how much of that fills was measured against a published candle.",
        "params": ["as_of", "limit", "cursor"],
        "example": "GET /adapters",
    },
    ("GET", "/v1/subjects"): {
        "tag": "Analysis",
        "summary": "List subjects",
        "description": "The subjects this agent trades, which are mints or markets a case can be scoped to, with their case counts and the rules bound to them.",
        "params": ["as_of", "limit", "cursor", "q"],
        "example": "GET /subjects",
    },
    ("GET", "/v1/subjects/{subject_id}"): {
        "tag": "Analysis",
        "summary": "Get a subject",
        "description": "One subject with its stats: cases, settled outcomes, hit rate and the rules scoped to it.",
        "params": ["as_of"],
    },
    ("GET", "/v1/keys"): {
        "tag": "Keys",
        "summary": "List keys",
        "description": "The keys this agent holds, never their tokens: `id`, `name`, `prefix`, `env`, `scopes`, `kind`, `created_by` and `last_used_at`. Session, service and guest keys are left out.",
        "params": ["as_of", "limit", "cursor"],
        "example": "GET /keys",
    },
    ("POST", "/v1/keys"): {
        "tag": "Keys",
        "summary": "Issue a key",
        "description": "Issue a key scoped to this agent and environment. The token is in the 201 response and is shown once. A key can only issue scopes it holds itself, and an agent can issue at most 20 keys an hour.",
        "body": "key",
        "request_example": "POST /keys",
        "example": "POST /keys",
        "status": 201,
    },
    ("POST", "/v1/keys/{key_id}/revoke"): {
        "tag": "Keys",
        "summary": "Revoke a key",
        "description": "Revoke one key. Every later call on it returns 401.",
        "body": "empty",
        "status": 200,
    },
    ("GET", "/v1/whoami"): {
        "tag": "System",
        "summary": "Get the calling key",
        "description": "The key that made the call, never its token: `id`, `name`, `prefix`, `env` and `scopes`, plus its agent with a case count and first and last case times, the owner, the console account, the `plan` and the server version.",
        "example": "GET /whoami",
    },
    ("GET", "/v1/health"): {
        "tag": "System",
        "summary": "Get health",
        "description": "The store's `cases_recorded` and `cases_settled`, the version, and the worker's last pass: `worker_alive`, `last_cycle_at`, `stale_after_seconds`, `due`, `deferred`, `failed` and `expired`. The worker fields are `null` until the worker has run a pass.",
        "example": "GET /health",
    },
    ("POST", "/v1/provision/accounts"): {
        "tag": "Provisioning",
        "summary": "Create or update an account",
        "description": "A `provision` route: creates or updates the account with `external_id`, storing `email` and `name` beside it. Accounts and agents belong to the console, never to an agent's trading data.",
        "body": "empty",
        "status": 201,
    },
    ("GET", "/v1/provision/accounts/{account_id}/agents"): {
        "tag": "Provisioning",
        "summary": "List an account's agents",
        "description": "A `provision` route: the agents the account holds, with their case counts and last activity.",
    },
    ("POST", "/v1/provision/accounts/{account_id}/agents"): {
        "tag": "Provisioning",
        "summary": "Create an agent",
        "description": "A `provision` route: adds an agent to the account. An account holds at most five, and creating a sixth returns 409.",
        "body": "empty",
        "status": 201,
    },
    ("POST", "/v1/provision/accounts/{account_id}/agents/{agent_id}/replay"): {
        "tag": "Provisioning",
        "summary": "Fill an agent from the demo replay",
        "description": "A `provision` route: copies the demo agent's cases, readings, outcomes, traces, rules and eval report onto one of the account's own agents, newest `limit` cases first. A repeat call only tops up. An agent that holds cases of its own returns 409.",
        "body": "replay",
        "status": 200,
    },
    ("POST", "/v1/provision/session-keys"): {
        "tag": "Provisioning",
        "summary": "Mint a session key",
        "description": "A `provision` route: issues a short lived key with `read`, `recall`, `record` and `admin` for a console session, `ttl_seconds` from 1 to 3600 and 900 by default. The server rejects the token once it expires.",
        "body": "empty",
        "status": 201,
    },
    ("POST", "/v1/provision/session-keys/{key_id}/revoke"): {
        "tag": "Provisioning",
        "summary": "Revoke a session key",
        "description": "A `provision` route: revokes one session key before its time is up.",
        "body": "empty",
        "status": 200,
    },
    ("POST", "/v1/provision/guest-sandbox"): {
        "tag": "Provisioning",
        "summary": "Hand out a guest sandbox",
        "description": "A `provision` route: a copy of the demo agent under a new `guest_...` ID. A ready sandbox returns 201 with `token`, `key_id`, `expires_at` and `agent_id`; otherwise the call starts building one and returns 202 with `status: building` and `poll_after_ms`.",
        "body": "empty",
        "status": 201,
        "alt_status": 202,
    },
    ("GET", "/v1/provision/guest-sandbox/{agent_id}"): {
        "tag": "Provisioning",
        "summary": "Poll a guest sandbox",
        "description": "A `provision` route: 202 while the sandbox builds, then 201 with the key. A sandbox that was already claimed returns 409.",
        "status": 201,
        "alt_status": 202,
    },
}

TAGS: tuple[dict[str, str], ...] = (
    {"name": "Cases", "summary": "Record a decision, read it back, replay it", "description": "Every decision an agent makes becomes a case: the facts it saw, the rules it was given, what it decided, and what actually filled."},
    {"name": "Recall", "summary": "The call before a decision", "description": "What the agent asks before it acts. Only what was knowable at that moment comes back."},
    {"name": "Rules", "summary": "What recall returns and the gate applies", "description": "Rules are proposed by consolidation, promoted by a human, and then gate a recall."},
    {"name": "Memory", "summary": "The memory table", "description": "Promoted rules, playbooks and the cases they were learned from."},
    {"name": "Check backs", "summary": "Settling a case after the fact", "description": "A worker reads each case again at 1h, 6h, 24h, 7d or resolution and settles the outcome."},
    {"name": "Evals", "summary": "Walk-forward measurement", "description": "The comparison that says whether memory beats the same policy without it, reported week by week."},
    {"name": "Analysis", "summary": "Overview, usage, adapters, subjects", "description": "The reads behind the console's dashboard tabs."},
    {"name": "Keys", "summary": "Scoped credentials", "description": "A key is scoped to one agent, one environment and a set of scopes."},
    {"name": "On chain mints", "summary": "Reading Solana mint state", "description": "The mint's own account, read over RPC, and what a case recorded about it."},
    {"name": "Provisioning", "summary": "Console accounts and guests", "description": "Only a `provision` service key may call these, and they never read an agent's trading data."},
    {"name": "System", "summary": "Health and identity", "description": "The two reads every client makes on startup."},
)
