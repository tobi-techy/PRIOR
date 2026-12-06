# prior-sdk

Thin ESM client for the Prior HTTP API. Node 18+. It does not open SQLite, and it does not reimplement consolidation, the eval harness, or the time filter.

`prior` is already an unrelated package on npm, so this one is `prior-sdk`. Current version: 0.2.0. The full guide is in [docs/typescript](../docs/typescript/index.mdx).

```bash
npm install prior-sdk
```

```ts
import { Prior } from "prior-sdk";

const prior = new Prior({ apiKey: process.env.PRIOR_API_KEY ?? "" });

// What does memory say at the moment of the decision?
const mem = await prior.recall({
  asOf: "2026-12-05T12:00:00Z",
  facts: { top10_holders_pct: 41.2 },
  seenAt: "2026-12-05T11:59:59Z",
});

// Record the decision. The case id is the handle for everything after it.
const recorded = await prior.record({
  action: "buy",
  synthetic: true,
  instrument: { mint: "<mint>", symbol: "MOODENG", venue: "jupiter" },
  facts: { top10_holders_pct: 41.2 },
  seenAt: "2026-12-05T11:59:59Z",
  decidedAt: "2026-12-05T12:00:00Z",
  recordedAt: "2026-12-05T12:00:01Z",
  reasoning: "R-14 fired, liquidity above the floor",
  recall: mem,
});

// Run the swap, then store the fill on the case.
const swap = prior.adapters.jupiter.wrap(mySwapFn);
const fill = await swap({ case: recorded, inputMint: USDC, outputMint: mint, amount: 50_000_000 });

console.log(swap.lastRecording?.explorerUrl);
// https://solscan.io/tx/<signature>

await prior.cases.recordExecution(recorded.id, {
  status: "filled",
  txSig: fill.txSig,
  fillPrice: 0.00113,
  filledPct: 100,
  feesUsd: 0.02,
});
```

Reads take `asOf`. A missing `asOf` throws; it is never filled with the current time.

`record` returns within `recordBudgetMs` (default 50). If the API is down and `strict` is false, the case is spilled to disk and `flush()` retries it. `strict: true` raises `RecordError`.

`recall` times out at `timeoutMs` (default 300) and returns an empty `degraded: true` result. That result is not a server trace: `reason` is `timeout` and `trace_id` starts with `tr_client_`.

`cases.recordExecution(caseId, input)` posts to `/cases/{id}/execution` and returns the stored version. A `txSig` is sent only when it is a base58 Solana signature of 87 or 88 characters, and the response's `explorer_url` is the Solscan link for it. Repeating a signature returns the row already stored instead of appending a version, so a retried swap does not double-count.

`adapters.jupiter.wrap` calls your function and does not sign. A signer in the arguments stays in your function; it is never copied into a request. The wrapper reads only the execution fields your function returned and does not invent a price. It then posts the fill to the case's execution route and leaves `lastRecording.recorded`, `lastRecording.explorerUrl` and `lastRecording.error` for you. A retryable failure spills to the execution route and flushes there, not to `/cases`. A thrown swap error is re-raised.

The rest of the API is one method each: `whoami()`, `overview({ asOf })`, `usage.get`/`usage.summary`, `rules.list`/`get`/`approve`/`pause`/`reject`, `evals.list`/`get`/`latest`/`run`, `cases.list`/`show`/`similar`, `adapters.list`, `memory.*`, `checkbacks.*`, `replay`, `provision.*` and `guestSandbox.*`.

`consolidate()` and `leakTest()` throw `RouteUnavailable`. Those routes are not on this API, and this package does not run them locally.

Record does not send `Idempotency-Key`. Each record carries a client-generated case id, so a retry after a lost response comes back as `conflict` on `id`. A flush that sees that conflict counts the case as delivered, because the case id was already stored.

Response fields match the JSON the server returns (`trace_id`, `items`, `next_cursor`). List rows are `items`, not a renamed `cases` array.
