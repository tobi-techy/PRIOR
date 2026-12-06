import { ApiError, PriorValidationError, RouteUnavailable, TransportError, retryable } from "./errors.js";
import type { AdapterRow, ExecutionInput, Page } from "./types.js";
import { requireAsOf } from "./time.js";
import type { Prior } from "./client.js";

const EXECUTION_ROUTE = "/cases/{id}/execution";
const SIGNATURE = /^[1-9A-HJ-NP-Za-km-z]{87,88}$/;

export interface SwapInput {
  case?: { id?: string };
  caseId?: string;
  inputMint?: string;
  outputMint?: string;
  amount?: number | string;
  [key: string]: unknown;
}

export interface Recording {
  recorded: boolean;
  route: string;
  execution: ExecutionInput | null;
  explorerUrl: string | null;
  error: RouteUnavailable | ApiError | PriorValidationError | TransportError | null;
}

export type Wrapped<T> = ((input: SwapInput) => Promise<T>) & {
  lastRecording: Recording | null;
};

/** Read surface for the check-back sources that wrote this agent's readings. */
export class Adapters {
  readonly jupiter: JupiterAdapter;

  constructor(private readonly client: Prior) {
    this.jupiter = new JupiterAdapter(client);
  }

  async list(query: { asOf: Date | string; limit?: number; cursor?: string }): Promise<Page<AdapterRow>> {
    return this.client.getPage(
      "/adapters",
      { as_of: requireAsOf(query.asOf), limit: query.limit, cursor: query.cursor },
      (item) => item as unknown as AdapterRow,
    );
  }
}

/**
 * Wraps the caller's swap function. It does not sign, and it does not invent a fill.
 * The fill it reads off the result is appended through POST /cases/{id}/execution, and the
 * signature that comes back carries the explorer link. A retryable failure is spilled with
 * its route, so the next flush posts it back to the execution route, not to /cases.
 */
export class JupiterAdapter {
  constructor(private readonly client: Prior) {}

  wrap<T>(fn: (input: SwapInput) => T | Promise<T>): Wrapped<T> {
    const wrapped = (async (input: SwapInput) => {
      let result: T;
      try {
        result = await fn(input);
      } catch (error) {
        wrapped.lastRecording = await this.note(input, null, error);
        throw error;
      }
      const execution = extractExecution(result);
      wrapped.lastRecording = await this.note(input, execution, null);
      if (this.client.strict && wrapped.lastRecording.error) {
        throw wrapped.lastRecording.error;
      }
      return result;
    }) as Wrapped<T>;
    wrapped.lastRecording = null;
    return wrapped;
  }

  private async note(
    input: SwapInput,
    execution: ExecutionInput | null,
    swapError: unknown,
  ): Promise<Recording> {
    const caseId = input.caseId ?? input.case?.id;
    if (!caseId) {
      return {
        recorded: false,
        route: EXECUTION_ROUTE,
        execution,
        explorerUrl: null,
        error: new PriorValidationError("case id is required to attach an execution"),
      };
    }
    const route = `/cases/${encodeURIComponent(caseId)}/execution`;
    const body = executionBody(execution, swapError !== null);
    try {
      const stored = await this.client.post(route, body);
      return {
        recorded: true,
        route,
        execution,
        explorerUrl: typeof stored.explorer_url === "string" ? stored.explorer_url : null,
        error: null,
      };
    } catch (error) {
      if (error instanceof ApiError && error.status === 404 && error.message.includes("unknown route")) {
        return {
          recorded: false,
          route: EXECUTION_ROUTE,
          execution,
          explorerUrl: null,
          error: new RouteUnavailable("POST", EXECUTION_ROUTE),
        };
      }
      if (retryable(error)) {
        await this.client.retryLater(route, { ...body, id: caseId }, error);
      }
      if (error instanceof ApiError || error instanceof PriorValidationError || error instanceof TransportError) {
        return { recorded: false, route, execution, explorerUrl: null, error };
      }
      return {
        recorded: false,
        route,
        execution,
        explorerUrl: null,
        error: new TransportError("upstream_unavailable"),
      };
    }
  }
}

function executionBody(execution: ExecutionInput | null, failed: boolean): Record<string, unknown> {
  const body: Record<string, unknown> = {
    status: execution?.status ?? (failed ? "failed" : "filled"),
    recorded_by: "jupiter",
  };
  if (execution === null) return body;
  if (execution.txSig !== undefined && SIGNATURE.test(execution.txSig)) body.tx_sig = execution.txSig;
  if (execution.filledPct !== undefined) body.filled_pct = execution.filledPct;
  if (execution.quotePrice !== undefined) body.quote_price = execution.quotePrice;
  if (execution.fillPrice !== undefined) body.fill_price = execution.fillPrice;
  if (execution.slippagePct !== undefined) body.slippage_pct = execution.slippagePct;
  if (execution.feesUsd !== undefined) body.fees_usd = execution.feesUsd;
  if (execution.recordedBy !== undefined) body.recorded_by = execution.recordedBy;
  if (execution.fills !== undefined) body.fills = execution.fills;
  return body;
}

function extractExecution(result: unknown): ExecutionInput | null {
  if (!result || typeof result !== "object") return null;
  const source = result as Record<string, unknown>;
  const picked: ExecutionInput = { status: "filled" };
  const status = source.status;
  if (status === "filled" || status === "failed" || status === "partial" || status === "not_sent") {
    picked.status = status;
  }
  copyNumber(picked, "quotePrice", source.quote_price ?? source.quotePrice);
  copyNumber(picked, "fillPrice", source.fill_price ?? source.fillPrice);
  copyNumber(picked, "slippagePct", source.slippage_pct ?? source.slippagePct);
  copyNumber(picked, "feesUsd", source.fees_usd ?? source.feesUsd);
  copyNumber(picked, "filledPct", source.filled_pct ?? source.filledPct);
  const sig = source.tx_sig ?? source.txSig ?? source.signature;
  if (typeof sig === "string") picked.txSig = sig;
  return picked;
}

type NumberKey = "quotePrice" | "fillPrice" | "slippagePct" | "feesUsd" | "filledPct";

function copyNumber(target: ExecutionInput, key: NumberKey, value: unknown): void {
  if (typeof value === "number" && Number.isFinite(value)) {
    target[key] = value;
  }
}
