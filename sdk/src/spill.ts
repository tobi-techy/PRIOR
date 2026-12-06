import { readFile, rename, unlink, writeFile, mkdir } from "node:fs/promises";
import { dirname } from "node:path";

/** One write that did not land. `route` is where it is replayed, never assumed to be /cases. */
export interface SpillItem {
  id: string;
  route: string;
  body: Record<string, unknown>;
  error: string;
}

export const CASES_ROUTE = "/cases";

let chain: Promise<void> = Promise.resolve();

function locked<T>(fn: () => Promise<T>): Promise<T> {
  const run = chain.then(fn, fn);
  chain = run.then(
    () => undefined,
    () => undefined,
  );
  return run;
}

export function appendSpill(
  path: string,
  body: Record<string, unknown>,
  error: string,
  route: string = CASES_ROUTE,
): Promise<void> {
  const id = typeof body.id === "string" ? body.id : "";
  const line = JSON.stringify({ id, route, body, error: error.slice(0, 200) }) + "\n";
  return locked(async () => {
    await mkdir(dirname(path), { recursive: true });
    const { appendFile } = await import("node:fs/promises");
    await appendFile(path, line, "utf8");
  });
}

export function readSpill(path: string): Promise<SpillItem[]> {
  return locked(async () => {
    let text: string;
    try {
      text = await readFile(path, "utf8");
    } catch (error) {
      if (isMissing(error)) return [];
      throw error;
    }
    const items: SpillItem[] = [];
    for (const line of text.split("\n")) {
      if (!line.trim()) continue;
      const parsed: unknown = JSON.parse(line);
      if (parsed && typeof parsed === "object" && "body" in parsed) {
        const item = parsed as SpillItem;
        items.push({
          ...item,
          id: typeof item.id === "string" ? item.id : "",
          route: typeof item.route === "string" && item.route ? item.route : CASES_ROUTE,
        });
      }
    }
    return items;
  });
}

export function replaceSpill(path: string, items: SpillItem[]): Promise<void> {
  return locked(async () => {
    if (items.length === 0) {
      try {
        await unlink(path);
      } catch (error) {
        if (!isMissing(error)) throw error;
      }
      return;
    }
    await mkdir(dirname(path), { recursive: true });
    const next = path + ".tmp";
    await writeFile(next, items.map((item) => JSON.stringify(item)).join("\n") + "\n", "utf8");
    await rename(next, path);
  });
}

function isMissing(error: unknown): boolean {
  return Boolean(error && typeof error === "object" && "code" in error && error.code === "ENOENT");
}
