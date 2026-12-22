import assert from "node:assert/strict";
import { createServer, type Socket } from "node:net";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import {
  Prior,
  PriorValidationError,
  RouteUnavailable,
  TransportError,
  type RuleQuery,
} from "../src/index.js";

const AS_OF = "2026-11-15T12:00:00Z";

test("a rule status outside the five version states is a type error", () => {
  const current: RuleQuery = { asOf: AS_OF, status: "current" };
  assert.equal(current.status, "current");
  // @ts-expect-error the API filters on rule version states, and "active" is not one
  const unknown: RuleQuery = { asOf: AS_OF, status: "active" };
  assert.equal(unknown.status, "active");
});

test("a missing asOf throws and does not call the API", async () => {
  let called = 0;
  const prior = new Prior({
    apiKey: "pr_test_unused",
    baseUrl: "http://127.0.0.1:9",
    retryIntervalMs: null,
    fetch: async () => {
      called += 1;
      throw new Error("fetch should not run");
    },
  });
  await assert.rejects(() => prior.recall({ asOf: undefined as unknown as string }), PriorValidationError);
  await assert.rejects(() => prior.cases.list({ asOf: undefined as unknown as string }), PriorValidationError);
  await assert.rejects(() => prior.cases.show("case_x", undefined as unknown as string), PriorValidationError);
  await assert.rejects(() => prior.memory.get("R-1", undefined as unknown as string), PriorValidationError);
  await assert.rejects(() => prior.rules.list({ asOf: undefined as unknown as string }), PriorValidationError);
  await assert.rejects(() => prior.overview({ asOf: undefined as unknown as string }), PriorValidationError);
  await assert.rejects(() => prior.usage.summary(undefined as unknown as string), PriorValidationError);
  await assert.rejects(() => prior.cases.similar("case_x", undefined as unknown as string), PriorValidationError);
  await assert.rejects(() => prior.evals.list({ asOf: undefined as unknown as string }), PriorValidationError);
  await assert.rejects(() => prior.evals.run({ asOf: undefined as unknown as string }), PriorValidationError);
  await assert.rejects(() => prior.adapters.list({ asOf: undefined as unknown as string }), PriorValidationError);
  assert.equal(called, 0);
  prior.close();
});

test("date-only asOf is midnight UTC, not now", async () => {
  let sent = "";
  const prior = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    fetch: async (url) => {
      sent = String(url);
      return new Response(JSON.stringify({ items: [], next_cursor: null, trace_id: "tr_fixture" }), { status: 200 });
    },
  });
  await prior.cases.list({ asOf: "2026-11-30" });
  assert.match(sent, /as_of=2026-11-30T00%3A00%3A00Z/);
  assert.doesNotMatch(sent, /as_of=2026-12/);
  prior.close();
});

test("recall timeout returns an empty degraded result and does not invent cases", async () => {
  const prior = new Prior({
    apiKey: "pr_test_unused",
    timeoutMs: 30,
    retryIntervalMs: null,
    fetch: (_url, init) =>
      new Promise((_resolve, reject) => {
        const onAbort = () => {
          reject(new DOMException("The operation was aborted due to timeout", "TimeoutError"));
        };
        if (init?.signal?.aborted) {
          onAbort();
          return;
        }
        init?.signal?.addEventListener("abort", onAbort, { once: true });
      }),
  });
  const result = await prior.recall({ asOf: AS_OF, facts: { top10_holders_pct: 41.2 }, seenAt: AS_OF });
  assert.equal(result.degraded, true);
  assert.equal(result.reason, "timeout");
  assert.equal(result.decision_hint, null);
  assert.deepEqual(result.rules, []);
  assert.deepEqual(result.similar_cases, []);
  assert.equal(result.as_of, AS_OF);
  assert.match(result.trace_id, /^tr_client_/);
  prior.close();
});

test("recall keeps a size_down decision hint instead of dropping it", async () => {
  const prior = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    fetch: async () =>
      new Response(
        JSON.stringify({
          trace_id: "tr_fixture",
          as_of: AS_OF,
          decision_hint: "size_down",
          rules: [],
          playbooks: [],
          similar_cases: [],
          retrieved: [],
          max_known_at: AS_OF,
          degraded: false,
        }),
        { status: 200 },
      ),
  });
  const result = await prior.recall({ asOf: AS_OF, facts: {}, seenAt: AS_OF });
  assert.equal(result.decision_hint, "size_down");
  prior.close();
});

test("a hanging socket aborts recall instead of blocking the caller", async () => {
  const sockets = new Set<Socket>();
  const server = createServer((socket) => {
    sockets.add(socket);
    socket.on("error", () => undefined);
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("no port");
  const prior = new Prior({
    apiKey: "pr_test_unused",
    baseUrl: `http://127.0.0.1:${address.port}`,
    timeoutMs: 100,
    retryIntervalMs: null,
  });
  try {
    const result = await Promise.race([
      prior.recall({ asOf: AS_OF, seenAt: AS_OF }),
      new Promise<never>((_resolve, reject) => {
        setTimeout(() => reject(new Error("abort did not fire")), 2_000);
      }),
    ]);
    assert.equal(result.degraded, true);
    assert.equal(result.reason, "timeout");
    assert.deepEqual(result.similar_cases, []);
  } finally {
    prior.close();
    for (const socket of sockets) socket.destroy();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

test("record against a closed port spills and does not throw", async () => {
  const dir = await mkdtemp(join(tmpdir(), "prior-spill-"));
  const spillPath = join(dir, "spill.jsonl");
  const prior = new Prior({
    apiKey: "pr_test_unused",
    baseUrl: "http://127.0.0.1:9",
    recordBudgetMs: 2_000,
    retryIntervalMs: null,
    spillPath,
    strict: false,
  });
  const receipt = await prior.record(recordInput());
  assert.equal(receipt.accepted, false);
  assert.equal(receipt.spilled, true);
  assert.equal(receipt.queued, true);
  const lines = (await readFile(spillPath, "utf8")).trim().split("\n");
  assert.equal(lines.length, 1);
  const spilled = JSON.parse(lines[0] ?? "") as { body: { id: string; synthetic: boolean } };
  assert.equal(spilled.body.id, receipt.id);
  assert.equal(spilled.body.synthetic, true);
  prior.close();
  await rm(dir, { recursive: true, force: true });
});

test("strict record throws when the API is down", async () => {
  const prior = new Prior({
    apiKey: "pr_test_unused",
    baseUrl: "http://127.0.0.1:9",
    recordBudgetMs: 2_000,
    retryIntervalMs: null,
    spillPath: join(tmpdir(), "prior-strict-unused.jsonl"),
    strict: true,
  });
  await assert.rejects(() => prior.record(recordInput()), (error: unknown) => {
    assert.equal((error as Error).name, "RecordError");
    return true;
  });
  prior.close();
});

test("missing routes throw RouteUnavailable and do not call fetch", async () => {
  let called = 0;
  const prior = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    fetch: async () => {
      called += 1;
      throw new Error("fetch should not run");
    },
  });
  assert.throws(() => prior.consolidate(), RouteUnavailable);
  assert.throws(() => prior.leakTest(), RouteUnavailable);
  assert.throws(() => Prior.local(), RouteUnavailable);
  assert.equal(called, 0);
  prior.close();
});

test("a secret in facts is refused before any request", async () => {
  let called = 0;
  const prior = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    fetch: async () => {
      called += 1;
      throw new Error("fetch should not run");
    },
  });
  await assert.rejects(
    () => prior.record({ ...recordInput(), facts: { private_key: "nope" } }),
    PriorValidationError,
  );
  assert.equal(called, 0);
  prior.close();
});

test("record defaults seen and decided to the recall cutoff", async () => {
  let sent: Record<string, unknown> = {};
  const prior = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    fetch: async (_url, init) => {
      sent = JSON.parse(String((init as RequestInit).body)) as Record<string, unknown>;
      return new Response('{"error":{"type":"invalid_request","message":"stop after the body"}}', {
        status: 400,
      });
    },
  });
  const input = recordInput();
  const receipt = await prior.record({
    action: input.action,
    synthetic: input.synthetic,
    instrument: input.instrument,
    facts: input.facts,
    recall: recallFixture(),
  });
  assert.equal(receipt.accepted, false);
  assert.equal(sent.decided_at, AS_OF);
  assert.equal((sent.snapshot as { seen_at: string }).seen_at, AS_OF);
  assert.deepEqual((sent.recalled as { cutoff: string }).cutoff, AS_OF);
  assert.ok(new Date(String(sent.recorded_at)) >= new Date(String(sent.decided_at)));
  prior.close();
});

test("a decidedAt off the recall cutoff is refused before any request", async () => {
  let called = 0;
  const prior = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    fetch: async () => {
      called += 1;
      throw new Error("fetch should not run");
    },
  });
  await assert.rejects(
    () =>
      prior.record({
        action: "skip",
        synthetic: true,
        instrument: { mint: "fixture-mint", symbol: "FIXTURE", venue: "fixture" },
        decidedAt: "2026-11-15T13:00:00Z",
        recall: recallFixture(),
      }),
    (error: unknown) => {
      assert.ok(error instanceof PriorValidationError);
      assert.match((error as Error).message, /decided_at must equal the recall cutoff/);
      return true;
    },
  );
  assert.equal(called, 0);
  prior.close();
});

test("record without a recall needs a decidedAt", async () => {
  let called = 0;
  const prior = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    fetch: async () => {
      called += 1;
      throw new Error("fetch should not run");
    },
  });
  await assert.rejects(
    () =>
      prior.record({
        action: "skip",
        synthetic: true,
        instrument: { mint: "fixture-mint", symbol: "FIXTURE", venue: "fixture" },
      }),
    PriorValidationError,
  );
  assert.equal(called, 0);
  prior.close();
});

test("recall does not send k and does not default as_of", async () => {
  const prior = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    fetch: async () => new Response("{}", { status: 200 }),
  });
  await assert.rejects(
    () => prior.recall({ asOf: AS_OF, k: 5, seenAt: AS_OF }),
    PriorValidationError,
  );
  prior.close();
});

test("jupiter wrap calls the user function and does not send a signer", async () => {
  let body = "";
  const prior = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    fetch: async (_url, init) => {
      body = String(init?.body ?? "");
      return new Response(JSON.stringify({ error: { type: "not_found", message: "unknown route" } }), { status: 404 });
    },
  });
  const swap = prior.adapters.jupiter.wrap(async (input) => ({
    status: "filled",
    txSig: SIG,
    private_key: "do-not-store",
    echoed: input.private_key,
  }));
  const fill = await swap({ caseId: "case_fixture", private_key: "signer-stays-local", amount: 1 });
  assert.equal(fill.echoed, "signer-stays-local");
  assert.equal(body.includes("signer-stays-local"), false);
  assert.equal(body.includes("do-not-store"), false);
  assert.equal(body.includes("quote_price"), false);
  assert.equal(body.includes(SIG), true);
  assert.equal(swap.lastRecording?.recorded, false);
  assert.equal(swap.lastRecording?.error instanceof RouteUnavailable, true);
  assert.deepEqual(swap.lastRecording?.execution, { status: "filled", txSig: SIG });
});

test("jupiter wrap keeps the explorer link the execution route returns", async () => {
  const seen: { url: string; body: string }[] = [];
  const prior = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    fetch: async (url, init) => {
      seen.push({ url: String(url), body: String(init?.body ?? "") });
      return new Response(JSON.stringify(executionFixture()), { status: 201 });
    },
  });
  const swap = prior.adapters.jupiter.wrap(async () => ({ status: "filled", txSig: SIG, fillPrice: 0.0011 }));
  const fill = await swap({ caseId: "case_fixture" });
  assert.equal(fill.status, "filled");
  assert.equal(seen[0]?.url.endsWith("/cases/case_fixture/execution"), true);
  assert.deepEqual(JSON.parse(seen[0]?.body ?? "{}"), {
    status: "filled",
    recorded_by: "jupiter",
    tx_sig: SIG,
    fill_price: 0.0011,
  });
  assert.equal(swap.lastRecording?.recorded, true);
  assert.equal(swap.lastRecording?.explorerUrl, `https://solscan.io/tx/${SIG}`);
  prior.close();
});

test("a refused signature is not sent and the fill still records", async () => {
  let body = "";
  const prior = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    fetch: async (_url, init) => {
      body = String(init?.body ?? "");
      return new Response(JSON.stringify(executionFixture({ tx_sig: null, explorer_url: null })), { status: 201 });
    },
  });
  const swap = prior.adapters.jupiter.wrap(async () => ({ status: "filled", txSig: "not-a-signature" }));
  await swap({ caseId: "case_fixture" });
  assert.equal(JSON.parse(body).tx_sig, undefined);
  assert.equal(swap.lastRecording?.explorerUrl, null);
  prior.close();
});

test("an execution that fails retryably spills to its own route and flushes back to it", async () => {
  const dir = await mkdtemp(join(tmpdir(), "prior-exec-spill-"));
  const spillPath = join(dir, "spill.jsonl");
  const down = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    spillPath,
    fetch: async () => new Response(JSON.stringify({ error: { type: "upstream_unavailable", message: "boom" } }), { status: 503 }),
  });
  const swap = down.adapters.jupiter.wrap(async () => ({ status: "filled", txSig: SIG }));
  await swap({ caseId: "case_fixture" });
  assert.equal(swap.lastRecording?.recorded, false);
  down.close();

  const lines = (await readFile(spillPath, "utf8")).trim().split("\n");
  assert.equal(lines.length, 1);
  const spilled = JSON.parse(lines[0] ?? "") as { route: string; body: { status: string; tx_sig: string } };
  assert.equal(spilled.route, "/cases/case_fixture/execution");
  assert.equal(spilled.body.tx_sig, SIG);

  const urls: string[] = [];
  const up = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    spillPath,
    fetch: async (url) => {
      urls.push(String(url));
      return new Response(JSON.stringify(executionFixture()), { status: 201 });
    },
  });
  assert.equal(await up.flush(), 1);
  assert.equal(urls[0]?.endsWith("/cases/case_fixture/execution"), true);
  up.close();
  await rm(dir, { recursive: true, force: true });
});

test("recordExecution posts the fields and returns the stored version", async () => {
  const sent: { url: string; body: Record<string, unknown> }[] = [];
  const prior = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    fetch: async (url, init) => {
      sent.push({ url: String(url), body: JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown> });
      return new Response(JSON.stringify(executionFixture({ version: 2 })), { status: 201 });
    },
  });
  const stored = await prior.cases.recordExecution("case_fixture", {
    status: "filled",
    txSig: SIG,
    fillPrice: 0.0011,
    filledPct: 100,
    feesUsd: 0.02,
  });
  assert.equal(stored.version, 2);
  assert.equal(stored.explorer_url, `https://solscan.io/tx/${SIG}`);
  assert.deepEqual(sent[0]?.body, {
    status: "filled",
    tx_sig: SIG,
    fill_price: 0.0011,
    filled_pct: 100,
    fees_usd: 0.02,
  });
  prior.close();
});

test("every new read sends its route and as_of and parses the response", async () => {
  const calls: string[] = [];
  const prior = new Prior({
    apiKey: "pr_test_unused",
    retryIntervalMs: null,
    fetch: async (url) => {
      const path = new URL(String(url)).pathname.replace(/^\/v1/, "");
      calls.push(path);
      return new Response(JSON.stringify(fixtureFor(path)), { status: 200 });
    },
  });

  const who = await prior.whoami();
  assert.equal(who.agent.id, "ag_fixture");
  assert.equal(who.server.version, "0.2.0");

  const rules = await prior.rules.list({ asOf: AS_OF, status: "proposed" });
  assert.equal(rules.items[0]?.handle, "R-1");
  assert.deepEqual(rules.items[0]?.stats.fires_7d, [0, 1, 0, 0, 0, 0, 0]);
  assert.equal((await prior.rules.get("rv_1", AS_OF)).status, "proposed");
  assert.equal((await prior.rules.approve("rv_1")).status, "current");

  const overview = await prior.overview({ asOf: AS_OF, window: "7d" });
  assert.equal(overview.metrics.trades_taken.value, 3);

  const usage = await prior.usage.get({ asOf: AS_OF });
  assert.equal(usage.items[0]?.calls, 12);
  assert.equal((await prior.usage.summary(AS_OF)).used.cases, 9);

  const evals = await prior.evals.list({ asOf: AS_OF });
  assert.equal(evals.items[0]?.prior_minus_no_memory_pct, 2.4);
  const report = (await prior.evals.get("eval_1")) as { id: string; cases: number };
  assert.equal(report.id, "eval_1");
  assert.equal(report.cases, 4);
  assert.equal((await prior.evals.run({ asOf: AS_OF })).status, "running");

  const similar = await prior.cases.similar("case_fixture", AS_OF, 3);
  assert.equal(similar.items[0]?.similarity, 0.91);

  const adapters = await prior.adapters.list({ asOf: AS_OF });
  assert.equal(adapters.items[0]?.readings, 4);

  const account = await prior.provision.createAccount({ externalId: "acme" });
  assert.equal(account.id, "acc_fixture");
  assert.equal((await prior.provision.listAgents("acc_fixture"))[0]?.id, "ag_fixture");
  assert.equal((await prior.provision.mintSessionKey({ accountId: "acc_fixture", agentId: "ag_fixture" })).token, "pr_live_fixture");
  assert.equal((await prior.provision.guestSandbox.create()).status, "ready");

  assert.deepEqual(calls, [
    "/whoami",
    "/rules",
    "/rules/rv_1",
    "/rules/rv_1/approve",
    "/overview",
    "/usage",
    "/usage/summary",
    "/evals",
    "/evals/eval_1",
    "/evals/run",
    "/cases/case_fixture/similar",
    "/adapters",
    "/provision/accounts",
    "/provision/accounts/acc_fixture/agents",
    "/provision/session-keys",
    "/provision/guest-sandbox",
  ]);
  prior.close();
});

test("TransportError is the down-API type", () => {
  const error = new TransportError("upstream_unavailable");
  assert.equal(error.message, "upstream_unavailable");
});

const SIG = "5".repeat(88);

function executionFixture(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    case_id: "case_fixture",
    version: 1,
    status: "filled",
    fills: [],
    filled_pct: 100,
    quote_price: null,
    fill_price: 0.0011,
    slippage_pct: null,
    fees_usd: null,
    tx_sig: SIG,
    recorded_by: "jupiter",
    known_at: "2026-12-01T12:00:00Z",
    synthetic: false,
    explorer_url: `https://solscan.io/tx/${SIG}`,
    ...overrides,
  };
}

function fixtureFor(path: string): Record<string, unknown> {
  if (path === "/whoami") {
    return {
      key: { id: "key_fixture", name: "fixture", prefix: "pr_test_fixt", env: "test", scopes: ["read"] },
      agent: {
        id: "ag_fixture",
        name: "Fixture",
        created_at: "2026-11-01T00:00:00Z",
        cases: 2,
        first_case_at: null,
        last_case_at: null,
      },
      owner: { name: null, email: null },
      account: null,
      plan: null,
      server: { version: "0.2.0", as_of: AS_OF },
    };
  }
  if (path === "/overview") {
    return {
      as_of: AS_OF,
      window: "7d",
      metrics: {
        trades_taken: { value: 3, previous: 1, delta: 2 },
        trades_skipped: { value: 1, previous: 0, delta: 1 },
        win_rate: { value: 66.7, previous: 0, delta: 66.7 },
        losses_avoided_usd: { value: 12.5, previous: 0, delta: 12.5 },
      },
      daily_saved: [],
      memory_health: {},
      needs_input: [],
      changes: [],
      recent_decisions: [],
    };
  }
  if (path === "/usage/summary") {
    return {
      period: { start: "2026-11-01T00:00:00Z", end: "2026-12-01T00:00:00Z" },
      plan: null,
      used: { cases: 9, calls_today: 3, errors_today: 0 },
    };
  }
  if (path === "/evals/run") return { id: "eval_running", status: "running" };
  if (path.startsWith("/evals/eval_")) {
    return {
      id: "eval_1",
      dataset: "ag_fixture",
      mode: "walk_forward",
      arms: [],
      cases: 4,
      series: null,
      holdout: {},
      deltas: {},
      disagreements: [],
      known_at: AS_OF,
      trace_id: null,
      synthetic: true,
    };
  }
  if (path.startsWith("/rules/") && (path.endsWith("/approve") || path.endsWith("/pause") || path.endsWith("/reject"))) {
    return memoryFixture("current");
  }
  if (path.startsWith("/rules/")) return ruleFixture("proposed");
  if (path === "/rules") return pageFixture([ruleFixture("proposed")]);
  if (path === "/usage") {
    return pageFixture([
      { id: "2026-11-15:key_fixture", day: "2026-11-15", key_id: "key_fixture", key_name: "fixture", prefix: "pr_test", calls: 12, errors: 1 },
    ]);
  }
  if (path === "/evals") {
    return pageFixture([
      {
        id: "eval_1",
        dataset: "ag_fixture",
        mode: "walk_forward",
        known_at: AS_OF,
        cases: 4,
        prior_minus_no_memory_pct: 2.4,
        ci_low: 0.2,
        ci_high: 4.6,
      },
    ]);
  }
  if (path === "/adapters") {
    return pageFixture([
      { id: "jupiter", name: "jupiter", status: "ok", last_status: "ok", last_sync: AS_OF, readings: 4, failed: 0 },
    ]);
  }
  if (path === "/provision/accounts") {
    return { id: "acc_fixture", external_id: "acme", email: null, name: null, created_at: AS_OF };
  }
  if (path === "/provision/accounts/acc_fixture/agents") {
    return { items: [{ id: "ag_fixture", name: "Fixture", created_at: AS_OF, cases: 2 }] };
  }
  if (path === "/provision/session-keys") {
    return { token: "pr_live_fixture", key_id: "key_session", expires_at: AS_OF };
  }
  if (path === "/provision/guest-sandbox") {
    return { agent_id: "ag_guest", status: "ready", token: "pr_test_guest", key_id: "key_guest", expires_at: AS_OF };
  }
  if (path.endsWith("/similar")) {
    return {
      items: [
        {
          case_id: "case_old",
          symbol: "FIXTURE",
          similarity: 0.91,
          action: "skip",
          label: "dump_avoided",
          excess_return_pct: -2.1,
          settled_at: AS_OF,
        },
      ],
      next_cursor: null,
      trace_id: "tr_fixture",
      total: 1,
    };
  }
  throw new Error(`no fixture for ${path}`);
}

function pageFixture(items: Record<string, unknown>[]): Record<string, unknown> {
  return { items, next_cursor: null, trace_id: "tr_fixture" };
}

function memoryFixture(status: string): Record<string, unknown> {
  return {
    id: "rv_1",
    handle: "R-1",
    agent_id: "ag_fixture",
    kind: "rule",
    version: 2,
    status,
    text: "skip fresh mints with thin liquidity",
    known_at: AS_OF,
    valid_from: AS_OF,
    valid_to: null,
    subject_id: null,
    evidence: ["case_fixture"],
    synthetic: true,
  };
}

function ruleFixture(status: string): Record<string, unknown> {
  return {
    ...memoryFixture(status),
    rule_id: "rv_1",
    condition: null,
    effect: { type: "skip" },
    evidence_count: 1,
    stats: { fires_7d: [0, 1, 0, 0, 0, 0, 0], fired: 1, excess_30d_pct: null },
    versions: [memoryFixture(status)],
  };
}

function recordInput() {
  return {
    action: "skip" as const,
    synthetic: true,
    instrument: { mint: "fixture-mint", symbol: "FIXTURE", venue: "fixture" },
    facts: { note: "synthetic fixture, not a price" },
    seenAt: "2026-11-15T11:59:59Z",
    decidedAt: AS_OF,
    recordedAt: "2026-11-15T12:00:01Z",
    reasoning: "Synthetic fixture. Not a real token.",
    kind: "spot" as const,
  };
}

function recallFixture() {
  return {
    trace_id: "tr_fixture",
    as_of: AS_OF,
    decision_hint: "skip" as const,
    rules: [],
    playbooks: [],
    similar_cases: [],
    retrieved: [
      {
        type: "rule" as const,
        id: "rv_1",
        handle: "R-1",
        known_at: AS_OF,
        matched: true,
        score: 1,
      },
    ],
    max_known_at: AS_OF,
    degraded: false,
  };
}
