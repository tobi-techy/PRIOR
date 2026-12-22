import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";

import { Prior, RouteUnavailable } from "../src/index.js";

const SDK = existsSync(join(process.cwd(), "test/serve.py")) ? process.cwd() : join(process.cwd(), "sdk");
const ROOT = join(SDK, "..");
const PYTHON = join(ROOT, ".venv/bin/python");
const AS_OF = "2026-11-15T12:00:01Z";
const SIG = "5".repeat(88);
const LATER = () => new Date(Date.now() + 60_000).toISOString();
const FIXTURE = join(SDK, "test/fixtures/recall.response.json");

interface Boot {
  baseUrl: string;
  apiKey: string;
  agentId: string;
  stop: () => void;
}

const LIVE_SKIP = existsSync(PYTHON) ? false : "create .venv with `uv venv --python 3.12 .venv && uv pip install -e .` to run the live test";

test("client against the FastAPI app", { skip: LIVE_SKIP }, async () => {
  const boot = await startApi();
  const spill = join(SDK, ".tmp-spill.jsonl");
  const prior = new Prior({
    apiKey: boot.apiKey,
    baseUrl: boot.baseUrl,
    timeoutMs: 2_000,
    recordBudgetMs: 2_000,
    retryIntervalMs: null,
    spillPath: spill,
    strict: false,
  });
  try {
    const recorded = await prior.record({
      action: "skip",
      synthetic: true,
      agentId: boot.agentId,
      kind: "spot",
      instrument: { chain: "solana", mint: "fixture-mint", symbol: "FIXTURE", venue: "fixture" },
      facts: { note: "synthetic fixture, not a market price" },
      seenAt: "2026-11-15T11:59:59Z",
      decidedAt: "2026-11-15T12:00:00Z",
      recordedAt: AS_OF,
      reasoning: "Synthetic fixture. Not a real token.",
    });
    assert.equal(recorded.accepted, true, recorded.error ?? "");
    assert.equal(typeof recorded.trace_id, "string");
    assert.equal(recorded.trace_id.length > 0, true);
    assert.equal(recorded.action, "skip");
    assert.equal(recorded.synthetic, true);
    assert.equal(recorded.instrument?.mint, "fixture-mint");
    assert.equal("price_usd" in (recorded.snapshot?.facts ?? {}), false);

    const recalled = await prior.recall({
      asOf: AS_OF,
      seenAt: "2026-11-15T11:59:59Z",
      facts: { note: "synthetic fixture, not a market price" },
      instrument: { mint: "fixture-mint", symbol: "FIXTURE", venue: "fixture" },
    });
    assert.equal(typeof recalled.trace_id, "string");
    assert.equal(recalled.degraded, false);
    assert.equal(
      recalled.decision_hint === "skip" ||
        recalled.decision_hint === "size_down" ||
        recalled.decision_hint === "proceed",
      true,
    );
    assert.equal(Array.isArray(recalled.similar_cases), true);
    assert.equal(recalled.similar_cases.length, 0);
    const fixture = JSON.parse(await readFile(FIXTURE, "utf8")) as { response: Record<string, unknown> };
    assert.deepEqual(Object.keys(recalled).sort(), Object.keys(fixture.response).sort());

    const page = await prior.cases.list({ asOf: AS_OF });
    assert.equal(typeof page.trace_id, "string");
    assert.equal(page.items.some((item) => item.id === recorded.id), true);
    const shown = await prior.cases.show(recorded.id, AS_OF);
    assert.equal(shown.id, recorded.id);
    assert.equal(shown.trace_id.length > 0, true);
    assert.equal(shown.action, "skip");

    const audit = await prior.replay(recorded.id, AS_OF);
    assert.equal(typeof audit.trace_id, "string");
    assert.equal(typeof audit.replay_match, "boolean");
    assert.equal(Array.isArray(audit.violations), true);

    const checks = await prior.checkbacks.list({ asOf: AS_OF });
    assert.equal(typeof checks.trace_id, "string");
    assert.equal(Array.isArray(checks.items), true);

    assert.throws(() => prior.consolidate(), RouteUnavailable);
    assert.throws(() => prior.leakTest(), RouteUnavailable);
    await assert.rejects(prior.evals.latest(AS_OF), (error: unknown) => {
      assert.equal((error as { errorType?: string }).errorType, "not_found");
      return true;
    });

    const swap = prior.adapters.jupiter.wrap(async (input) => ({
      status: "filled",
      txSig: SIG,
      fillPrice: 0.0011,
      amount: input.amount,
    }));
    const fill = await swap({ case: recorded, inputMint: "usdc", outputMint: "fixture-mint", amount: 1 });
    assert.equal(fill.status, "filled");
    assert.equal(fill.txSig, SIG);
    assert.equal("private_key" in fill, false);
    assert.equal(swap.lastRecording?.recorded, true);
    assert.equal(swap.lastRecording?.error, null);
    assert.equal(swap.lastRecording?.explorerUrl, `https://solscan.io/tx/${SIG}`);

    const stored = await prior.cases.recordExecution(recorded.id, { status: "filled", fillPrice: 0.0012 });
    assert.equal(stored.version, 2);
    assert.equal(stored.fill_price, 0.0012);
    const repeated = await prior.cases.recordExecution(recorded.id, { status: "filled", txSig: SIG });
    assert.equal(repeated.version, 1);
    assert.equal(repeated.explorer_url, `https://solscan.io/tx/${SIG}`);
    const withExecution = await prior.cases.show(recorded.id, LATER());
    assert.equal(withExecution.execution?.version, 2);
    assert.equal(withExecution.execution?.fill_price, 0.0012);

    await assert.rejects(
      () => prior.cases.recordExecution(recorded.id, { status: "filled", txSig: "not-a-signature" }),
      (error: unknown) => {
        assert.equal((error as { errorType?: string }).errorType, "invalid_signature");
        return true;
      },
    );

    const who = await prior.whoami();
    assert.equal(who.agent.id, boot.agentId);
    assert.equal(typeof who.server.version, "string");

    const proposed = await prior.rules.list({ asOf: LATER(), status: "proposed" });
    assert.equal(proposed.items.some((item) => item.id === "rv_ts_proposed"), true);
    const approved = await prior.rules.approve("rv_ts_proposed");
    assert.equal(approved.status, "current");

    await assert.rejects(
      () =>
        prior.adapters.jupiter.wrap(async () => {
          throw new Error("swap failed");
        })({ caseId: recorded.id }),
      /swap failed/,
    );

    const flushSpill = join(SDK, ".tmp-flush.jsonl");
    const down = new Prior({
      apiKey: boot.apiKey,
      baseUrl: "http://127.0.0.1:9",
      recordBudgetMs: 2_000,
      retryIntervalMs: null,
      spillPath: flushSpill,
    });
    const spilled = await down.record({
      action: "skip",
      synthetic: true,
      kind: "spot",
      instrument: { mint: "fixture-mint", symbol: "FIXTURE", venue: "fixture" },
      facts: { note: "spilled fixture, not a price" },
      seenAt: "2026-11-15T11:59:59Z",
      decidedAt: "2026-11-15T12:00:00Z",
      recordedAt: "2026-11-15T12:00:01Z",
    });
    assert.equal(spilled.spilled, true);
    down.close();
    const up = new Prior({
      apiKey: boot.apiKey,
      baseUrl: boot.baseUrl,
      recordBudgetMs: 2_000,
      retryIntervalMs: null,
      spillPath: flushSpill,
    });
    assert.equal(await up.flush(), 1);
    const after = await up.cases.list({ asOf: "2026-11-15T12:00:02Z" });
    assert.equal(after.items.some((item) => item.id === spilled.id), true);
    up.close();
  } finally {
    prior.close();
    boot.stop();
  }
});

test("committed fixture is labeled and matches a recall response", async () => {
  const raw = JSON.parse(await readFile(FIXTURE, "utf8")) as {
    _fixture: string;
    response: { trace_id: string; degraded: boolean; similar_cases: unknown[]; rules: unknown[] };
  };
  assert.match(raw._fixture, /FIXTURE/);
  assert.equal(typeof raw.response.trace_id, "string");
  assert.equal(raw.response.degraded, false);
  assert.equal(Array.isArray(raw.response.similar_cases), true);
  assert.equal(Array.isArray(raw.response.rules), true);
});

function startApi(): Promise<Boot> {
  return new Promise((resolve, reject) => {
    const child = spawn(PYTHON, [join(SDK, "test/serve.py")], { cwd: ROOT, stdio: ["pipe", "pipe", "pipe"] });
    let buffer = "";
    const timer = setTimeout(() => {
      child.kill();
      reject(new Error(`API harness did not start: ${buffer}`));
    }, 20_000);
    child.stderr.on("data", (chunk: Buffer) => {
      buffer += chunk.toString();
    });
    child.stdout.on("data", (chunk: Buffer) => {
      buffer += chunk.toString();
      const line = buffer.split("\n").find((item) => item.includes("baseUrl"));
      if (!line) return;
      clearTimeout(timer);
      const parsed = JSON.parse(line) as { baseUrl: string; apiKey: string; agentId: string };
      resolve({
        ...parsed,
        stop: () => {
          child.stdin.end();
          child.kill();
        },
      });
    });
    child.on("error", (error) => {
      clearTimeout(timer);
      reject(error);
    });
  });
}
