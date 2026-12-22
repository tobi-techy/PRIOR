/** JSON the FastAPI app returns. Field names stay snake_case. Methods are camelCase. */

export type Action =
  | "buy"
  | "sell"
  | "skip"
  | "bet_yes"
  | "bet_no"
  | "open_long"
  | "open_short"
  | "close";

export type MarketKind = "spot" | "prediction" | "perp";

export interface Instrument {
  chain?: string;
  mint: string;
  symbol: string;
  market_id?: string | null;
  venue?: string | null;
}

export interface Snapshot {
  seen_at: string;
  facts: Record<string, unknown>;
}

export interface RetrievedItem {
  type: "rule" | "playbook" | "case";
  id: string;
  /** The rule handle as it read at the cutoff, when the server stored one. */
  handle?: string | null;
  known_at: string;
  matched: boolean | null;
  score: number | null;
}

export interface RuleView {
  id: string;
  handle: string;
  version: number;
  kind: string;
  effect: { type: string; value?: number | null };
  text: string;
  matched: boolean;
  known_at: string;
  subject_id: string | null;
}

/** Recall JSON, plus client-only fields on a timeout (`degraded`, `reason`). */
export interface RecallResult {
  trace_id: string;
  as_of: string;
  decision_hint: "skip" | "size_down" | "proceed" | null;
  rules: RuleView[];
  playbooks: RuleView[];
  similar_cases: unknown[];
  retrieved: RetrievedItem[];
  max_known_at: string | null;
  degraded: boolean;
  reason?: string;
}

export interface Page<T> {
  items: T[];
  next_cursor: string | null;
  trace_id: string;
}

export interface CaseJson {
  id: string;
  agent_id: string;
  subject_id: string | null;
  env: string;
  kind: MarketKind;
  action: Action;
  instrument: Instrument;
  decided_at: string;
  snapshot: Snapshot;
  reasoning: string | null;
  recalled: {
    trace_id: string;
    cutoff: string;
    retrieved: RetrievedItem[];
    max_known_at: string | null;
  } | null;
  recorded_at: string;
  known_at: string;
  inputs: string[];
  synthetic: boolean;
  size: { quote_ccy: string; quote_amount: number; leverage?: number | null; probability?: number | null } | null;
  execution: ExecutionJson | null;
  check_backs: unknown[];
  trace_id: string;
  outcome: { status: string; label?: string; [key: string]: unknown } | null;
}

export interface ExecutionJson {
  version?: number;
  status?: string;
  quote_price?: number | null;
  fill_price?: number | null;
  slippage_pct?: number | null;
  fees_usd?: number | null;
  tx_sig?: string | null;
  filled_pct?: number | null;
  explorer_url?: string | null;
}

/** The execution as a list row carries it: enough to price the trade, no fills or per-fill prices. */
export interface ExecutionSummaryJson {
  status: ExecutionStatus;
  tx_sig: string | null;
  explorer_url: string | null;
  filled_pct: number | null;
  /** Fees paid for this fill. Present so a list can be netted without reading every case. */
  fees_usd?: number | null;
  slippage_pct?: number | null;
}

/** The slim row `GET /cases?fields=summary` returns: no snapshot, reasoning or fills. */
export interface CaseSummaryJson {
  id: string;
  agent_id: string;
  subject_id: string | null;
  env: string;
  kind: MarketKind;
  action: Action;
  instrument: Instrument;
  decided_at: string;
  size: CaseJson["size"];
  warnings: string[];
  synthetic: boolean;
  execution: ExecutionSummaryJson | null;
  outcome: CaseJson["outcome"];
}

/** Server case plus client flags. accepted is false when the store has not confirmed the write. */
export interface RecordedCase {
  id: string;
  trace_id: string;
  action: string;
  queued: boolean;
  spilled: boolean;
  accepted: boolean;
  error: string | null;
  agent_id?: string;
  synthetic?: boolean;
  instrument?: Instrument;
  snapshot?: Snapshot;
  kind?: MarketKind;
  decided_at?: string;
  recorded_at?: string;
  known_at?: string;
  reasoning?: string | null;
  outcome?: CaseJson["outcome"];
}

export interface MemoryItem {
  id: string;
  handle: string;
  agent_id: string;
  kind: "rule" | "playbook";
  version: number;
  status: string;
  text: string;
  known_at: string;
  valid_from: string;
  valid_to: string | null;
  subject_id: string | null;
  evidence: string[];
  synthetic: boolean;
}

export interface ReplayAudit {
  trace_id: string;
  case_id: string;
  cutoff: string;
  replay_match: boolean;
  violations: { detail: string }[];
  max_known_at: string | null;
  objects_touched: number;
  objects: { type: string; id: string; known_at: string }[];
  excluded_as_future: Record<string, number>;
  passed: boolean;
}

export interface ApiKeyJson {
  id: string;
  name: string;
  prefix: string;
  env: "test" | "live";
  scopes: string[];
  agent_id: string;
  created_at: string;
  known_at: string;
  revoked_at: string | null;
  synthetic: boolean;
  token?: string;
}

export type ExecutionStatus = "filled" | "failed" | "partial" | "not_sent";

export interface Fill {
  qty: number;
  price: number;
  at: string;
}

/** What POST /cases/{id}/execution accepts. `status` is the one required field. */
export interface ExecutionInput {
  status: ExecutionStatus;
  fills?: Fill[];
  filledPct?: number;
  quotePrice?: number;
  fillPrice?: number;
  slippagePct?: number;
  feesUsd?: number;
  txSig?: string;
  recordedBy?: string;
}

/** A stored execution version. `explorer_url` is the server's link for `tx_sig`, null without one. */
export interface ExecutionRecord {
  case_id: string;
  version: number;
  status: ExecutionStatus;
  fills: Fill[];
  filled_pct: number | null;
  quote_price: number | null;
  fill_price: number | null;
  slippage_pct: number | null;
  fees_usd: number | null;
  tx_sig: string | null;
  recorded_by: string | null;
  known_at: string;
  synthetic: boolean;
  explorer_url: string | null;
}

export interface SimilarCase {
  case_id: string;
  symbol: string;
  similarity: number;
  action: Action;
  label: string | null;
  excess_return_pct: number | null;
  settled_at: string | null;
}

export interface RuleStatsJson {
  fires_7d: number[];
  fired: number;
  excess_30d_pct: number | null;
  [key: string]: unknown;
}

export interface RuleVersionJson extends MemoryItem {
  change: { change: string; at: string; known_at: string } | null;
}

/** A rule row: the newest version plus its lineage, evidence and the gate's own numbers. */
export interface RuleJson {
  id: string;
  rule_id: string;
  handle: string;
  agent_id: string;
  subject_id: string | null;
  kind: string;
  status: string;
  version: number;
  text: string;
  condition: unknown;
  effect: { type: string; value?: number | null };
  evidence: string[];
  evidence_count: number;
  valid_from: string;
  valid_to: string | null;
  known_at: string;
  synthetic: boolean;
  stats: RuleStatsJson;
  versions: RuleVersionJson[];
}

export type RuleStatus = "proposed" | "current" | "replaced" | "revoked" | "paused";

export interface RuleQuery {
  asOf: Date | string;
  kind?: string;
  status?: RuleStatus;
  subject?: string;
  q?: string;
  scope?: "agent" | "subject";
  cursor?: string;
  limit?: number;
}

export interface MetricJson {
  value: number;
  previous: number;
  delta: number;
}

/** GET /overview: the console's first screen, every number sliced at as_of. */
export interface OverviewJson {
  as_of: string;
  window: string;
  metrics: Record<"trades_taken" | "trades_skipped" | "win_rate" | "losses_avoided_usd", MetricJson>;
  daily_saved: unknown[];
  memory_health: Record<string, unknown>;
  needs_input: unknown[];
  changes: unknown[];
  recent_decisions: CaseJson[];
}

export interface UsageRow {
  id: string;
  day: string;
  key_id: string;
  key_name: string | null;
  prefix: string | null;
  calls: number;
  errors: number;
}

export interface UsageSummary {
  period: { start: string; end: string };
  plan: { id: string; name: string; cases_per_month: number | null; calls_per_day: number | null } | null;
  used: {
    cases: number;
    recalls: number;
    active_rules: number;
    calls_today: number;
    errors_today: number;
  };
  resets_at: string;
  [key: string]: unknown;
}

export interface EvalRow {
  id: string;
  dataset: string | null;
  mode: string | null;
  known_at: string;
  cases: number | null;
  prior_minus_no_memory_pct: number | null;
  ci_low: number | null;
  ci_high: number | null;
}

export interface EvalReport {
  id: string;
  dataset: string | null;
  mode: string | null;
  arms: unknown[];
  cases: number | null;
  series: unknown[] | null;
  holdout: Record<string, Record<string, number | null>>;
  deltas: Record<string, Record<string, number | null>>;
  disagreements: string[];
  known_at: string;
  trace_id: string | null;
  synthetic: boolean;
}

/** A run that has been claimed: 202 with an id the caller polls through evals.get. */
export interface EvalRun {
  id: string;
  status: "running" | "done" | "failed";
}

export interface AdapterRow {
  id: string;
  name: string;
  status: string;
  last_status: string;
  last_sync: string | null;
  readings: number;
  failed: number;
}

export interface WhoamiJson {
  key: { id: string; name: string; prefix: string; env: "test" | "live"; scopes: string[] };
  agent: {
    id: string;
    name: string;
    created_at: string | null;
    cases: number;
    first_case_at: string | null;
    last_case_at: string | null;
  };
  owner: { name: string | null; email: string | null };
  account: { id: string; email: string | null; name: string | null } | null;
  plan: { id: string; name: string } | null;
  server: { version: string; as_of: string };
}

export interface ProvisionedAccount {
  id: string;
  external_id: string;
  email: string | null;
  name: string | null;
  created_at: string;
}

export interface ProvisionedAgent {
  id: string;
  name: string;
  created_at: string;
  cases?: number;
}

export interface SessionKeyJson {
  token: string;
  key_id: string;
  expires_at: string;
}

export interface GuestSandboxJson {
  agent_id: string;
  status: "building" | "ready";
  poll_after_ms?: number;
  token?: string;
  key_id?: string;
  expires_at?: string;
}
