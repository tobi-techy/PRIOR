import { ApiError, PriorValidationError, RecordError, RouteUnavailable, TransportError, publicError, retryable } from "./errors.js";
import { Http, asObject, type FetchLike } from "./http.js";
import { rejectSecrets } from "./secrets.js";
import { appendSpill, readSpill, replaceSpill } from "./spill.js";
import { formatCutoff, newId, requireAsOf } from "./time.js";
import type {
  Action,
  ApiKeyJson,
  CaseJson,
  EvalReport,
  EvalRow,
  EvalRun,
  ExecutionInput,
  ExecutionRecord,
  GuestSandboxJson,
  Instrument,
  MarketKind,
  MemoryItem,
  OverviewJson,
  Page,
  ProvisionedAccount,
  ProvisionedAgent,
  RecallResult,
  RecordedCase,
  ReplayAudit,
  RuleJson,
  RuleQuery,
  RuleView,
  SessionKeyJson,
  SimilarCase,
  UsageRow,
  UsageSummary,
  WhoamiJson,
} from "./types.js";
import { Adapters } from "./adapters.js";

const ACTIONS = new Set<Action>([
  "buy",
  "sell",
  "skip",
  "bet_yes",
  "bet_no",
  "open_long",
  "open_short",
  "close",
]);
const KINDS = new Set<MarketKind>(["spot", "prediction", "perp"]);
const RECORD_TIMEOUT_MS = 10_000;
const READ_TIMEOUT_MS = 10_000;

export interface PriorOptions {
  apiKey: string;
  baseUrl?: string;
  timeoutMs?: number;
  recordBudgetMs?: number;
  strict?: boolean;
  spillPath?: string;
  retryIntervalMs?: number | null;
  fetch?: FetchLike;
}

export interface RecallInput {
  asOf: Date | string;
  subject?: string;
  instrument?: Instrument;
  facts?: Record<string, unknown>;
  seenAt?: Date | string;
  timeoutMs?: number;
  /** The served recall route does not apply k. Passing it is a typed error, not a silent ignore. */
  k?: number;
}

export interface RecordInput {
  action: Action;
  synthetic: boolean;
  instrument: Instrument;
  facts?: Record<string, unknown>;
  /** Defaults to the recall cutoff when `recall` is attached, otherwise required. */
  seenAt?: Date | string;
  /** Defaults to the recall cutoff when `recall` is attached, otherwise required. At or after `seenAt`. */
  decidedAt?: Date | string;
  /** Defaults to now. At or after `decidedAt`. */
  recordedAt?: Date | string;
  subject?: string;
  reasoning?: string;
  sizeUsd?: number;
  kind?: MarketKind;
  knownAt?: Date | string;
  agentId?: string;
  recall?: RecallResult;
}

export interface ListQuery {
  asOf: Date | string;
  outcome?: string;
  subject?: string;
  kind?: string;
  action?: string;
  mint?: string;
  symbol?: string;
  label?: string;
  cursor?: string;
  limit?: number;
  status?: string;
  from?: Date | string;
  to?: Date | string;
  needsReview?: boolean;
  scope?: "agent" | "subject";
}

interface Slot {
  body: Record<string, unknown>;
  result: Record<string, unknown> | null;
  error: unknown;
  abandoned: boolean;
  done: Promise<void>;
  finish: () => void;
}

export class Prior {
  readonly strict: boolean;
  readonly timeoutMs: number;
  readonly recordBudgetMs: number;
  readonly cases: Cases;
  readonly memory: Memory;
  readonly checkbacks: Checkbacks;
  readonly keys: Keys;
  readonly evals: Evals;
  readonly rules: Rules;
  readonly usage: Usage;
  readonly provision: Provision;
  readonly adapters: Adapters;

  private readonly http: Http;
  private readonly spillPath: string;
  private readonly timer: ReturnType<typeof setInterval> | null;
  private chain: Promise<void> = Promise.resolve();
  private closed = false;

  constructor(options: PriorOptions) {
    this.strict = options.strict ?? false;
    this.timeoutMs = options.timeoutMs ?? 300;
    this.recordBudgetMs = options.recordBudgetMs ?? 50;
    this.spillPath = options.spillPath ?? ".prior/spill.jsonl";
    this.http = new Http(
      options.apiKey,
      options.baseUrl ?? "https://api.prior.dev/v1",
      options.fetch ?? fetch,
    );
    this.cases = new Cases(this);
    this.memory = new Memory(this);
    this.checkbacks = new Checkbacks(this);
    this.keys = new Keys(this);
    this.evals = new Evals(this);
    this.rules = new Rules(this);
    this.usage = new Usage(this);
    this.provision = new Provision(this);
    this.adapters = new Adapters(this);
    const interval = options.retryIntervalMs === undefined ? 5_000 : options.retryIntervalMs;
    if (interval !== null && interval > 0) {
      this.timer = setInterval(() => {
        void this.flush().catch(() => undefined);
      }, interval);
      this.timer.unref?.();
    } else {
      this.timer = null;
    }
  }

  /** This package does not open SQLite. Local mode is the Python store. */
  static local(): never {
    throw new RouteUnavailable("local", "sqlite");
  }

  close(): void {
    this.closed = true;
    if (this.timer) clearInterval(this.timer);
  }

  async flush(): Promise<number> {
    await this.chain;
    const pending = await readSpill(this.spillPath);
    const remaining: typeof pending = [];
    let delivered = 0;
    for (const item of pending) {
      if (!item.body || typeof item.body !== "object") {
        remaining.push(item);
        continue;
      }
      try {
        await this.http.request({
          method: "POST",
          path: item.route,
          body: item.body,
          timeoutMs: RECORD_TIMEOUT_MS,
        });
        delivered += 1;
      } catch (error) {
        if (alreadyStored(error)) {
          delivered += 1;
          continue;
        }
        remaining.push({ ...item, error: publicError(error).slice(0, 200) });
      }
    }
    await replaceSpill(this.spillPath, remaining);
    return delivered;
  }

  async recall(input: RecallInput): Promise<RecallResult> {
    const asOf = requireAsOf(input.asOf);
    if (input.k !== undefined) {
      throw new PriorValidationError("the recall route does not apply k. Omit it. This client will not pretend the result was limited.");
    }
    const seenAt = input.seenAt === undefined ? asOf : formatCutoff(input.seenAt);
    if (new Date(seenAt).getTime() > new Date(asOf).getTime()) {
      throw new PriorValidationError("time_order_violation: snapshot.seen_at must be at or before as_of");
    }
    const body: Record<string, unknown> = {
      snapshot: { seen_at: seenAt, facts: input.facts ?? {} },
      as_of: asOf,
    };
    if (input.subject !== undefined) {
      if (!input.subject.startsWith("sub_")) {
        throw new PriorValidationError("the recall route stores subject_id, not an external subject");
      }
      body.subject_id = input.subject;
    }
    if (input.instrument !== undefined) {
      body.instrument = instrumentBody(input.instrument);
    }
    const timeout = input.timeoutMs ?? this.timeoutMs;
    try {
      const result = await this.http.request({
        method: "POST",
        path: "/recall",
        body,
        timeoutMs: Math.max(timeout, 1),
      });
      return parseRecall(asObject(result.body, "recall"));
    } catch (error) {
      if (error instanceof PriorValidationError) throw error;
      if (error instanceof ApiError && error.errorType === "time_order_violation") throw error;
      if (error instanceof TransportError && error.message === "timeout") {
        return emptyRecall(asOf, "timeout");
      }
      if (this.strict) throw error;
      if (error instanceof TransportError || error instanceof ApiError) {
        return emptyRecall(asOf, error instanceof ApiError ? error.errorType : "upstream_unavailable");
      }
      throw error;
    }
  }

  async record(input: RecordInput): Promise<RecordedCase> {
    const caseId = newId("case");
    const traceId = newId("tr");
    try {
      return await this.recordBody(caseId, traceId, input);
    } catch (error) {
      if (error instanceof PriorValidationError) throw error;
      if (this.strict) {
        if (error instanceof RecordError) throw error;
        throw new RecordError(publicError(error), { cause: error });
      }
      return {
        id: caseId,
        trace_id: traceId,
        action: input.action,
        queued: false,
        spilled: false,
        accepted: false,
        error: publicError(error),
      };
    }
  }

  async replay(caseId: string, asOf: Date | string): Promise<ReplayAudit> {
    if (!caseId) throw new PriorValidationError("case_id is required");
    const cutoff = requireAsOf(asOf);
    const result = await this.http.request({
      method: "POST",
      path: `/cases/${encodeURIComponent(caseId)}/replay`,
      body: { as_of: cutoff },
      timeoutMs: RECORD_TIMEOUT_MS,
    });
    return parseReplay(asObject(result.body, "replay"));
  }

  /** No consolidate route. Does not run consolidation in this process. */
  consolidate(): never {
    throw new RouteUnavailable("POST", "/consolidate");
  }

  /** No leak-test route. Does not run the harness in this process. */
  leakTest(): never {
    throw new RouteUnavailable("POST", "/leak-test");
  }

  /** The key that called, the agent it is scoped to, and the server's clock. No as_of: the route reads now. */
  async whoami(): Promise<WhoamiJson> {
    const payload = await this.get("/whoami", {});
    return payload as unknown as WhoamiJson;
  }

  async overview(query: { asOf: Date | string; window?: "24h" | "7d" | "30d" }): Promise<OverviewJson> {
    const payload = await this.get("/overview", {
      as_of: requireAsOf(query.asOf),
      window: query.window,
    });
    return payload as unknown as OverviewJson;
  }

  async get(path: string, query: Record<string, string | number | boolean | undefined>): Promise<Record<string, unknown>> {
    const result = await this.http.request({
      method: "GET",
      path,
      query,
      timeoutMs: this.timeoutMs,
    });
    return asObject(result.body, path);
  }

  async post(path: string, body: Record<string, unknown>): Promise<Record<string, unknown>> {
    const result = await this.http.request({
      method: "POST",
      path,
      body,
      timeoutMs: RECORD_TIMEOUT_MS,
    });
    return asObject(result.body, path);
  }

  async getPage<T>(
    path: string,
    query: Record<string, string | number | boolean | undefined>,
    map: (item: Record<string, unknown>) => T,
  ): Promise<Page<T>> {
    const payload = await this.http.request({
      method: "GET",
      path,
      query,
      timeoutMs: READ_TIMEOUT_MS,
    });
    return parsePage(asObject(payload.body, path), map);
  }

  /** Keep a write that failed for a reason worth retrying, tagged with the route that replays it. */
  async retryLater(route: string, body: Record<string, unknown>, error: unknown): Promise<void> {
    await appendSpill(this.spillPath, body, publicError(error), route);
  }

  private async recordBody(caseId: string, traceId: string, input: RecordInput): Promise<RecordedCase> {
    rejectSecrets(input.facts ?? {});
    rejectSecrets(input.instrument, "instrument");
    if (!ACTIONS.has(input.action)) {
      throw new PriorValidationError(`action is not a case action: ${input.action}`);
    }
    if (typeof input.synthetic !== "boolean") {
      throw new PriorValidationError("synthetic is required");
    }
    const cutoff = input.recall === undefined ? undefined : formatCutoff(input.recall.as_of);
    const decided =
      input.decidedAt === undefined ? cutoff : formatCutoff(input.decidedAt);
    if (decided === undefined) {
      throw new PriorValidationError("decidedAt is required unless recall is attached");
    }
    if (cutoff !== undefined && decided !== cutoff) {
      throw new PriorValidationError("decided_at must equal the recall cutoff when recall is attached");
    }
    const seen = input.seenAt === undefined ? decided : formatCutoff(input.seenAt);
    const recorded = input.recordedAt === undefined ? latest(decided, formatCutoff(new Date())) : formatCutoff(input.recordedAt);
    if (new Date(seen) > new Date(decided) || new Date(decided) > new Date(recorded)) {
      throw new PriorValidationError("time_order_violation: snapshot.seen_at <= decided_at <= recorded_at");
    }
    const body: Record<string, unknown> = {
      id: caseId,
      action: input.action,
      synthetic: input.synthetic,
      instrument: instrumentBody(input.instrument),
      snapshot: { seen_at: seen, facts: input.facts ?? {} },
      decided_at: decided,
      recorded_at: recorded,
    };
    if (input.knownAt !== undefined) body.known_at = formatCutoff(input.knownAt);
    if (input.kind !== undefined) {
      if (!KINDS.has(input.kind)) throw new PriorValidationError(`kind is not a market kind: ${input.kind}`);
      body.kind = input.kind;
    }
    if (input.subject !== undefined) {
      if (!input.subject.startsWith("sub_")) {
        throw new PriorValidationError("the record route stores subject_id, not an external subject");
      }
      body.subject_id = input.subject;
    }
    if (input.agentId !== undefined) body.agent_id = input.agentId;
    if (input.reasoning !== undefined) body.reasoning = input.reasoning;
    if (input.sizeUsd !== undefined) body.size = { quote_ccy: "USDC", quote_amount: input.sizeUsd };
    if (input.recall !== undefined) body.recalled = recalledBlock(input.recall);
    const slot = this.submit(body);
    const finished = await wait(slot, this.recordBudgetMs);
    if (!finished) {
      if (this.strict) {
        throw new RecordError("record exceeded the trade-path budget; write still in flight");
      }
      return { id: caseId, trace_id: traceId, action: input.action, queued: true, spilled: false, accepted: false, error: null };
    }
    if (slot.error) {
      if (retryable(slot.error)) {
        await appendSpill(this.spillPath, body, publicError(slot.error));
      }
      if (this.strict) throw new RecordError(publicError(slot.error), { cause: slot.error });
      return {
        id: caseId,
        trace_id: traceId,
        action: input.action,
        queued: retryable(slot.error),
        spilled: retryable(slot.error),
        accepted: false,
        error: publicError(slot.error),
      };
    }
    const payload = slot.result ?? {};
    const recordedCase = parseCase(payload);
    return {
      ...recordedCase,
      id: recordedCase.id || caseId,
      trace_id: recordedCase.trace_id || traceId,
      action: recordedCase.action || input.action,
      queued: false,
      spilled: false,
      accepted: true,
      error: null,
    };
  }

  private submit(body: Record<string, unknown>): Slot {
    if (this.closed) throw new RecordError("record queue is closed");
    let finish: () => void = () => undefined;
    const done = new Promise<void>((resolve) => {
      finish = resolve;
    });
    const slot: Slot = { body, result: null, error: null, abandoned: false, done, finish };
    this.chain = this.chain.then(() => this.execute(slot));
    return slot;
  }

  private async execute(slot: Slot): Promise<void> {
    try {
      const result = await this.http.request({
        method: "POST",
        path: "/cases",
        body: slot.body,
        timeoutMs: RECORD_TIMEOUT_MS,
      });
      slot.result = asObject(result.body, "record");
    } catch (error) {
      slot.error = error;
    } finally {
      const abandoned = slot.abandoned;
      slot.finish();
      if (abandoned && slot.error && retryable(slot.error)) {
        await appendSpill(this.spillPath, slot.body, publicError(slot.error));
      }
    }
  }
}

export class Cases {
  constructor(private readonly client: Prior) {}

  async list(query: ListQuery): Promise<Page<CaseJson>> {
    const payload = await this.client.get("/cases", listQuery(query));
    return parsePage(payload, parseCase);
  }

  async show(caseId: string, asOf: Date | string): Promise<CaseJson> {
    if (!caseId) throw new PriorValidationError("case_id is required");
    const payload = await this.client.get(`/cases/${encodeURIComponent(caseId)}`, { as_of: requireAsOf(asOf) });
    return parseCase(payload);
  }

  async lineage(caseId: string, asOf: Date | string): Promise<Page<Record<string, unknown>>> {
    if (!caseId) throw new PriorValidationError("case_id is required");
    const payload = await this.client.get(`/cases/${encodeURIComponent(caseId)}/lineage`, {
      as_of: requireAsOf(asOf),
    });
    return parsePage(payload, (item) => item);
  }

  /** The neighbours the recall arm would have compared this case with. */
  async similar(caseId: string, asOf: Date | string, k?: number): Promise<Page<SimilarCase>> {
    if (!caseId) throw new PriorValidationError("case_id is required");
    return this.client.getPage(
      `/cases/${encodeURIComponent(caseId)}/similar`,
      { as_of: requireAsOf(asOf), k },
      (item) => item as unknown as SimilarCase,
    );
  }

  /** Append one execution version. A repeated txSig returns the row already stored, not a new version. */
  async recordExecution(caseId: string, input: ExecutionInput): Promise<ExecutionRecord> {
    if (!caseId) throw new PriorValidationError("case_id is required");
    const payload = await this.client.post(
      `/cases/${encodeURIComponent(caseId)}/execution`,
      executionFields(input),
    );
    return payload as unknown as ExecutionRecord;
  }
}

function executionFields(input: ExecutionInput): Record<string, unknown> {
  const body: Record<string, unknown> = { status: input.status };
  if (input.fills !== undefined) body.fills = input.fills;
  if (input.filledPct !== undefined) body.filled_pct = input.filledPct;
  if (input.quotePrice !== undefined) body.quote_price = input.quotePrice;
  if (input.fillPrice !== undefined) body.fill_price = input.fillPrice;
  if (input.slippagePct !== undefined) body.slippage_pct = input.slippagePct;
  if (input.feesUsd !== undefined) body.fees_usd = input.feesUsd;
  if (input.txSig !== undefined) body.tx_sig = input.txSig;
  if (input.recordedBy !== undefined) body.recorded_by = input.recordedBy;
  return body;
}

export class Memory {
  constructor(private readonly client: Prior) {}

  async list(query: ListQuery): Promise<Page<MemoryItem>> {
    const payload = await this.client.get("/memory", listQuery(query));
    return parsePage(payload, (item) => item as unknown as MemoryItem);
  }

  async get(handle: string, asOf: Date | string): Promise<MemoryItem> {
    if (!handle) throw new PriorValidationError("handle is required");
    const payload = await this.client.get(`/memory/${encodeURIComponent(handle)}`, { as_of: requireAsOf(asOf) });
    return payload as unknown as MemoryItem;
  }

  async promote(ruleId: string): Promise<Record<string, unknown>> {
    if (!ruleId) throw new PriorValidationError("rule id is required");
    return this.client.post(`/memory/${encodeURIComponent(ruleId)}/promote`, {});
  }

  async revoke(ruleId: string): Promise<Record<string, unknown>> {
    if (!ruleId) throw new PriorValidationError("rule id is required");
    return this.client.post(`/memory/${encodeURIComponent(ruleId)}/revoke`, {});
  }
}

export class Checkbacks {
  constructor(private readonly client: Prior) {}

  async list(query: ListQuery): Promise<Page<Record<string, unknown>>> {
    const payload = await this.client.get("/checkbacks", listQuery(query));
    return parsePage(payload, (item) => item);
  }
}

export class Keys {
  constructor(private readonly client: Prior) {}

  async list(asOf: Date | string): Promise<Page<ApiKeyJson>> {
    const payload = await this.client.get("/keys", { as_of: requireAsOf(asOf) });
    return parsePage(payload, (item) => item as unknown as ApiKeyJson);
  }

  async create(body: { name: string; scopes?: string[]; env?: "test" | "live"; synthetic?: boolean }): Promise<ApiKeyJson> {
    const payload = await this.client.post("/keys", body);
    return payload as unknown as ApiKeyJson;
  }

  async revoke(keyId: string): Promise<ApiKeyJson> {
    if (!keyId) throw new PriorValidationError("key id is required");
    const payload = await this.client.post(`/keys/${encodeURIComponent(keyId)}/revoke`, {});
    return payload as unknown as ApiKeyJson;
  }
}

export class Evals {
  constructor(private readonly client: Prior) {}

  async list(query: { asOf: Date | string; limit?: number; cursor?: string }): Promise<Page<EvalRow>> {
    return this.client.getPage(
      "/evals",
      { as_of: requireAsOf(query.asOf), limit: query.limit, cursor: query.cursor },
      (item) => item as unknown as EvalRow,
    );
  }

  async get(evalId: string): Promise<EvalReport | EvalRun> {
    if (!evalId) throw new PriorValidationError("eval id is required");
    const payload = await this.client.get(`/evals/${encodeURIComponent(evalId)}`, {});
    return payload as unknown as EvalReport | EvalRun;
  }

  async latest(asOf: Date | string): Promise<EvalReport> {
    const payload = await this.client.get("/evals/latest", { as_of: requireAsOf(asOf) });
    return payload as unknown as EvalReport;
  }

  /**
   * Claim a walk-forward run on the server. It answers 202 with an id; poll it with evals.get.
   * This client does not run the harness in this process.
   */
  async run(query: { asOf: Date | string }): Promise<EvalRun> {
    const payload = await this.client.post(`/evals/run?as_of=${encodeURIComponent(requireAsOf(query.asOf))}`, {});
    return payload as unknown as EvalRun;
  }
}

export class Rules {
  constructor(private readonly client: Prior) {}

  async list(query: RuleQuery): Promise<Page<RuleJson>> {
    return this.client.getPage(
      "/rules",
      {
        as_of: requireAsOf(query.asOf),
        kind: query.kind,
        status: query.status,
        subject: query.subject,
        q: query.q,
        scope: query.scope,
        cursor: query.cursor,
        limit: query.limit,
      },
      (item) => item as unknown as RuleJson,
    );
  }

  async get(ruleId: string, asOf: Date | string): Promise<RuleJson> {
    if (!ruleId) throw new PriorValidationError("rule id is required");
    const payload = await this.client.get(`/rules/${encodeURIComponent(ruleId)}`, { as_of: requireAsOf(asOf) });
    return payload as unknown as RuleJson;
  }

  async approve(ruleId: string): Promise<MemoryItem> {
    return this.decide(ruleId, "approve");
  }

  async pause(ruleId: string): Promise<MemoryItem> {
    return this.decide(ruleId, "pause");
  }

  async reject(ruleId: string): Promise<MemoryItem> {
    return this.decide(ruleId, "reject");
  }

  private async decide(ruleId: string, action: "approve" | "pause" | "reject"): Promise<MemoryItem> {
    if (!ruleId) throw new PriorValidationError("rule id is required");
    const payload = await this.client.post(`/rules/${encodeURIComponent(ruleId)}/${action}`, {});
    return payload as unknown as MemoryItem;
  }
}

export class Usage {
  constructor(private readonly client: Prior) {}

  async get(query: { asOf: Date | string; limit?: number; cursor?: string }): Promise<Page<UsageRow>> {
    return this.client.getPage(
      "/usage",
      { as_of: requireAsOf(query.asOf), limit: query.limit, cursor: query.cursor },
      (item) => item as unknown as UsageRow,
    );
  }

  async summary(asOf: Date | string): Promise<UsageSummary> {
    const payload = await this.client.get("/usage/summary", { as_of: requireAsOf(asOf) });
    return payload as unknown as UsageSummary;
  }
}

/** Account, agent and session-key provisioning. Only a `provision` key can call these routes. */
export class Provision {
  readonly guestSandbox: GuestSandbox;

  constructor(private readonly client: Prior) {
    this.guestSandbox = new GuestSandbox(client);
  }

  async createAccount(input: { externalId: string; email?: string; name?: string }): Promise<ProvisionedAccount> {
    if (!input.externalId) throw new PriorValidationError("external_id is required");
    const body: Record<string, unknown> = { external_id: input.externalId };
    if (input.email !== undefined) body.email = input.email;
    if (input.name !== undefined) body.name = input.name;
    return (await this.client.post("/provision/accounts", body)) as unknown as ProvisionedAccount;
  }

  async listAgents(accountId: string): Promise<ProvisionedAgent[]> {
    if (!accountId) throw new PriorValidationError("account id is required");
    const payload = await this.client.get(`/provision/accounts/${encodeURIComponent(accountId)}/agents`, {});
    const items = payload.items;
    return Array.isArray(items) ? (items as ProvisionedAgent[]) : [];
  }

  async createAgent(accountId: string, input: { name: string }): Promise<ProvisionedAgent> {
    if (!accountId) throw new PriorValidationError("account id is required");
    if (!input.name) throw new PriorValidationError("name is required");
    const payload = await this.client.post(`/provision/accounts/${encodeURIComponent(accountId)}/agents`, {
      name: input.name,
    });
    return payload as unknown as ProvisionedAgent;
  }

  async mintSessionKey(input: {
    accountId: string;
    agentId: string;
    ttlSeconds?: number;
  }): Promise<SessionKeyJson> {
    if (!input.accountId) throw new PriorValidationError("account id is required");
    if (!input.agentId) throw new PriorValidationError("agent id is required");
    const body: Record<string, unknown> = { account_id: input.accountId, agent_id: input.agentId };
    if (input.ttlSeconds !== undefined) body.ttl_seconds = input.ttlSeconds;
    return (await this.client.post("/provision/session-keys", body)) as unknown as SessionKeyJson;
  }

  async revokeSessionKey(keyId: string): Promise<{ id: string; revoked_at: string }> {
    if (!keyId) throw new PriorValidationError("key id is required");
    const payload = await this.client.post(`/provision/session-keys/${encodeURIComponent(keyId)}/revoke`, {});
    return payload as unknown as { id: string; revoked_at: string };
  }
}

export class GuestSandbox {
  constructor(private readonly client: Prior) {}

  /** A ready sandbox answers 201 with a token; an empty pool answers 202 with an id to poll. */
  async create(input: { agentId?: string } = {}): Promise<GuestSandboxJson> {
    const body: Record<string, unknown> = {};
    if (input.agentId !== undefined) body.agent_id = input.agentId;
    const payload = await this.client.post("/provision/guest-sandbox", body);
    return payload as unknown as GuestSandboxJson;
  }

  async status(agentId: string): Promise<GuestSandboxJson> {
    if (!agentId) throw new PriorValidationError("agent id is required");
    const payload = await this.client.get(`/provision/guest-sandbox/${encodeURIComponent(agentId)}`, {});
    return payload as unknown as GuestSandboxJson;
  }
}

function listQuery(query: ListQuery): Record<string, string | number | boolean | undefined> {
  return {
    as_of: requireAsOf(query.asOf),
    outcome: query.outcome,
    subject: query.subject,
    kind: query.kind,
    action: query.action,
    mint: query.mint,
    symbol: query.symbol,
    label: query.label,
    cursor: query.cursor,
    limit: query.limit,
    status: query.status,
    from: query.from === undefined ? undefined : formatCutoff(query.from),
    to: query.to === undefined ? undefined : formatCutoff(query.to),
    needs_review: query.needsReview === undefined ? undefined : query.needsReview ? "true" : "false",
    scope: query.scope,
  };
}

function instrumentBody(instrument: Instrument): Record<string, unknown> {
  if (!instrument.mint || !instrument.symbol) {
    throw new PriorValidationError("instrument.mint and instrument.symbol are required");
  }
  return {
    chain: instrument.chain ?? "solana",
    mint: instrument.mint,
    symbol: instrument.symbol,
    market_id: instrument.market_id ?? null,
    venue: instrument.venue ?? null,
  };
}

function recalledBlock(recall: RecallResult): Record<string, unknown> {
  const retrieved = recall.retrieved.map((item) => ({
    type: item.type,
    id: item.id,
    handle: item.handle ?? undefined,
    known_at: item.known_at,
    matched: item.matched,
    score: item.score,
  }));
  return {
    trace_id: recall.trace_id,
    cutoff: recall.as_of,
    retrieved,
    max_known_at: recall.max_known_at,
  };
}

function emptyRecall(asOf: string, reason: string): RecallResult {
  return {
    trace_id: newId("tr_client"),
    as_of: asOf,
    decision_hint: null,
    rules: [],
    playbooks: [],
    similar_cases: [],
    retrieved: [],
    max_known_at: null,
    degraded: true,
    reason,
  };
}

function parseRecall(payload: Record<string, unknown>): RecallResult {
  if (typeof payload.trace_id !== "string" || !payload.trace_id) {
    throw new PriorValidationError("recall response has no trace_id");
  }
  if (typeof payload.as_of !== "string") {
    throw new PriorValidationError("recall response has no as_of");
  }
  return {
    trace_id: payload.trace_id,
    as_of: payload.as_of,
    decision_hint:
      payload.decision_hint === "skip" || payload.decision_hint === "size_down" || payload.decision_hint === "proceed"
        ? payload.decision_hint
        : null,
    rules: Array.isArray(payload.rules) ? (payload.rules as RuleView[]) : [],
    playbooks: Array.isArray(payload.playbooks) ? (payload.playbooks as RuleView[]) : [],
    similar_cases: Array.isArray(payload.similar_cases) ? payload.similar_cases : [],
    retrieved: Array.isArray(payload.retrieved) ? (payload.retrieved as RecallResult["retrieved"]) : [],
    max_known_at: typeof payload.max_known_at === "string" ? payload.max_known_at : null,
    degraded: payload.degraded === true,
  };
}

function parseCase(payload: Record<string, unknown>): CaseJson {
  if (typeof payload.id !== "string" || !payload.id) {
    throw new PriorValidationError("case response has no id");
  }
  const recalled = payload.recalled;
  let traceId = typeof payload.trace_id === "string" ? payload.trace_id : "";
  if (!traceId && recalled && typeof recalled === "object" && "trace_id" in recalled) {
    const nested = (recalled as { trace_id?: unknown }).trace_id;
    if (typeof nested === "string") traceId = nested;
  }
  if (!traceId) throw new PriorValidationError("case response has no trace_id");
  return { ...(payload as unknown as CaseJson), trace_id: traceId };
}

function parseReplay(payload: Record<string, unknown>): ReplayAudit {
  if (typeof payload.trace_id !== "string" || !payload.trace_id) {
    throw new PriorValidationError("replay response has no trace_id");
  }
  if (typeof payload.replay_match !== "boolean" || !Array.isArray(payload.violations)) {
    throw new PriorValidationError("replay response is missing audit fields");
  }
  return payload as unknown as ReplayAudit;
}

function parsePage<T>(payload: Record<string, unknown>, map: (item: Record<string, unknown>) => T): Page<T> {
  if (typeof payload.trace_id !== "string" || !payload.trace_id) {
    throw new PriorValidationError("list response has no trace_id");
  }
  if (!Array.isArray(payload.items)) {
    throw new PriorValidationError("list response has no items list");
  }
  return {
    trace_id: payload.trace_id,
    items: payload.items.map((item) => map(asObject(item, "item"))),
    next_cursor: typeof payload.next_cursor === "string" ? payload.next_cursor : null,
  };
}

function alreadyStored(error: unknown): boolean {
  return error instanceof ApiError && error.errorType === "conflict" && error.field === "id";
}

function wait(slot: { done: Promise<void>; abandoned: boolean }, budgetMs: number): Promise<boolean> {
  return new Promise((resolve) => {
    let settled = false;
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      slot.abandoned = true;
      resolve(false);
    }, budgetMs);
    slot.done.then(
      () => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(true);
      },
      () => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(true);
      },
    );
  });
}

/** The later of two formatted cutoffs, so a default never lands before the decision. */
function latest(left: string, right: string): string {
  return new Date(left) > new Date(right) ? left : right;
}
