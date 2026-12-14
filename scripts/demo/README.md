# Demo harness

Two agents, one feed, memory on vs off. The same decision function runs twice per
subject: `case_with_*` sees Prior's memory, `case_without_*` sees an empty set.
Both arms share one `agent_id` per subject, both are paper (0.01 SOL quote), and
neither writes an execution row. The arm is on the Case.

There are two entry points.

## One live fill, measured

`scripts.demo.judge` is the demo behind the execution-quality claim, and the one command a
judge can run to see a fill priced off CoinGecko rather than off a fixture:

```bash
COINGECKO_API_KEY=... COINGECKO_TIER=pro python -m scripts.demo.judge
```

It seeds a fresh store (the lite book unless `--full`), reads the newest minute bars for one
Solana token, records one paper buy at the open of the next bar — the price an order pays when
it lands late — and measures it through `prior.services.execution_quality.measure_case`. The
measurement compares the fill to the close of the minute it landed in, which is the same rule the
API applies, so the printed slippage is what the console would show for that case.

Both prices come from CoinGecko's bars; only the fill is simulated, so the case and its execution
are stored `synthetic` and the print names the candle behind every figure. `--token` picks between
`SOL`, `JUP` and `USDC`, `--db` keeps the store, `--serve <port>` leaves its API up for the console
and prints a `pr_test_` read key for it (`--key` reuses one you already have), and `--json` prints
the same run machine readable. Without `COINGECKO_API_KEY`, or without two
bars to price against, it exits 2 and measures nothing: this script never invents a reference
price, and no test in the suite reaches CoinGecko.

## The acceptance run
`scripts.demo.run` builds a store from the bundled fixtures and verifies it end to
end. This is the command that has to stay green:

```bash
python -m scripts.demo.run --verify --store /tmp/demorun/demo.db
```

It prints the store's fingerprint and the audit result and exits 0 when both
match. `--json` prints the same as JSON. The fingerprint is over the cases as
written, so a change to what the recorder writes changes it.

## One live tick

`scripts.demo.loop` reads the live Jupiter prediction feed, selects markets,
records one `case_with_*` and one `case_without_*` per market through
`record_case`, then runs the check-backs that are due.

```bash
COINGECKO_TIER=pro PRIOR_DEMO_DB=~/.capy/work/demo-run/live.db \
  python -m scripts.demo.loop --json
```

The store defaults to `~/.capy/work/demo-loop/prior.db` and `PRIOR_DEMO_DB`
overrides it. A market a previous tick already recorded is not written again: its
two ids come back as `already_recorded` instead of a duplicate Case. Exit 2 means
the demo window is closed.

The tick decides at `max(tick start, feed seen_at)`. A snapshot fetched after the
tick start would otherwise be rejected by `prior.recall` as seen after its own
cutoff. Recall goes through the core `prior.recall.recall` path at
`store.visible_at(cutoff)`, the same call `prior/replay.py` recomputes, so a live
case replays exactly as the audit rebuilds it.

Empty fields are honest. `spot_status: "no_price_source"` with no `spot_cases`
means the spot arm could not read a price; `settled: 0` with a null delta means
nothing has settled yet. The loop never fills either with a number it did not
read.

Settling a case is not memory. `prior.recall.recall` retrieves rule versions,
which a distillation step writes separately; a settled case never becomes one on
its own. Until a rule version exists for the agent, the prior arm recalls nothing
and both arms decide identically, so the delta reads `0`, not a win. A live store
with settled pairs and no rule versions is the harness working and the memory
still empty.

`scripts/demo/distill.py` is the step that fills it, and only the gate fills it.
It runs `prior.services.consolidate.consolidate` over the store's own settled
cases at a cutoff, always on a copy, and keeps only what the gate returns as
accepted; each rule's evidence is the case ids the gate screened, so a reader can
replay it. A screen writes nothing, `--write` records the gate's returns into the
target, and a proposal whose evidence cites a case the gate did not screen is
refused and writes nothing. A store the step cannot read or a gate that raises is
reported as an `error` line and exits 1, never as an empty screen that passed. On
this store it screens the prediction arm's 8 settled cases and proposes none,
because `attribute()` computes excess on the same position at the same price, so
a lost bet returns the benchmark return on both sides and the gate never sees a
loss (MIM-109). A zero proposal is that, not the step failing.

## The Prior arm's transport

`--transport` picks how the Prior arm's recall and record reach Prior. The
`no_memory` baseline stays in-process either way: it is the same decision function
with an empty memory set, not a second service.

- `in-process` (default) calls `prior.recall` and `record_case` in the tick's own
  process, so the Prior case carries the arm label and a `case_with_<hash>` id.
- `mcp` calls the hosted endpoint at `POST /mcp` with one `pr_` key per agent:
  `prior_recall` for the hint, `prior_check` to record the decision with that
  recall attached, and `prior_list_cases` first, so a market the endpoint already
  holds is skipped instead of written twice. The URL comes from `PRIOR_MCP_URL` or
  `--mcp-url`, the keys from `PRIOR_MCP_KEY_AG_PREDICTION` and
  `PRIOR_MCP_KEY_AG_MEMECOIN`.

```bash
PRIOR_MCP_URL=https://prior.example/mcp \
PRIOR_MCP_KEY_AG_PREDICTION=pr_live_... \
PRIOR_MCP_KEY_AG_MEMECOIN=pr_live_... \
  python -m scripts.demo.loop --transport mcp --json
```

Every call names the agent it is made for, and the endpoint refuses a key that
belongs to another agent (`forbidden_scope` on `agent_id`) before it would adopt
it, so a key swapped between `PRIOR_MCP_KEY_AG_PREDICTION` and
`PRIOR_MCP_KEY_AG_MEMECOIN` is an error line, not a case filed under the wrong
agent. A call the key's scopes do not cover is refused the same way
(`prior_recall` needs `recall`, `prior_check` needs `recall` and `record`,
`prior_list_cases` needs `read`). Keys are read from the environment only and
never printed.

The endpoint writes its own Case. It carries the recall lineage and its own trace
but a generated `case_<uuid>` id and `arm: None`, because the arm is the demo's
label and the endpoint does not know it; the baseline keeps
`case_without_<hash>` and `arm: "no_memory"`. The pair still skips as a pair: a
second tick finds one of the two ids and writes neither.

A refused call is a tick `error` line with the endpoint's own error type, whether
the endpoint reports it in a tool result under HTTP 200 or beside a 429, and no
case is written for that subject. A key missing for an agent reports
`invalid_request` naming the variable to set. Neither falls back to a local write
nor invents a decision.

The endpoint has no check-back runner and no tool that settles a case, so under
`mcp` the tick's `ran`, `settled`, `failed` and `skipped` counts describe the local
baseline only. The tick says so: `checkbacks_scope` reads `both_arms` for
`in-process` and `baseline_only` for `mcp`, in `--json` output and on the line.
Hosted cases are settled by the service that owns that store.

## The spot arm's price source

The memecoin spot arm prices its token through CoinGecko onchain by mint, which
needs `COINGECKO_API_KEY`, and a **Pro** key needs `COINGECKO_TIER=pro`:

- The default tier is `demo`. A Pro key sent to the demo base returns a 400 with
  `error_code 10010` ("If you are using Pro API key, please change your root URL
  from api.coingecko.com to pro-api.coingecko.com").
- With the tier unset, the arm reports `spot_status: "no_price_source"` and
  records no spot case. It does not fall back to a demo key or a stale candle.
- Set the tier where the tick runs, not just once in a shell. A tier left to the
  environment default is a demo that dies quietly the first time someone runs it
  by hand.

Every Spot output carries "Data by Coingecko API".

### The cohort

One pinned mint records one pair, once, for as long as the store lives, which is
not enough settled spot cases for a promotion to ever see. A cohort file quotes
several:

```bash
COINGECKO_TIER=pro PRIOR_DEMO_DB=~/.capy/work/demo-run/live.db \
  python -m scripts.demo.loop --cohort scripts/demo/cohort.json
```

`scripts/demo/cohort.json` is the checked-in cohort: twelve Solana mints, each
with the pool, pair and price CoinGecko onchain answered for it when the file was
authored. The loop never reads `verified_price_usd` or `verified_liquidity_usd`;
they are the record that a live pool existed, not a price source, and the tick
quotes the live price it fetches. `PRIOR_DEMO_COHORT` names the same file, and
`--cohort` wins over it.

A tick quotes `COHORT_PER_TICK` (4) of the file's mints and rotates one window per
recorded spot round, so a twelve-mint cohort is covered in three ticks and the tail
of the file is never starved. With nothing configured the tick quotes the single
default mint, exactly as it always did; `PRIOR_DEMO_MINT` with `PRIOR_DEMO_SYMBOL`
quotes one mint of your own.

A spot case id carries the stamp of the decision it records, so a later tick over
the same mint is a new decision and a new pair. `already_recorded` means *this
decision is already in the store*, never *this mint has been seen*; a re-run of the
same tick writes nothing. `spot_subjects` names the mints this tick decided and
`spot_cases` the ids it wrote.

## Check-backs

A Check-back is created the moment a Case is recorded, skips included. The
horizons come from `prior/services/checkback.py`:

| Market | Horizons | The one that settles it |
|---|---|---|
| Spot | 1h · 6h · 24h · 7d | 24h |
| Prediction | resolution, polled hourly for up to 30 days | resolution |

A prediction check-back is due at `decided_at` and reads at `event_at`, 30 days
out, so it defers hourly ("market is not resolved") until the market settles. The
loop runs whatever `run_due` returns and reports its counts unchanged, deferrals
included. One pass reads at most `prior.services.runner.BUDGET` check-backs,
freshest due first; the rest stay due for the next pass, because a pass that read a
whole backlog stayed open longer than the worker's watchdog waits. A check-back
measures a price at its own instant, so a pass covers the live edge before it
spends what is left of its budget on the backlog behind it.

## The audit

`scripts/demo/audit.py` has no CLI. Call it over a store's case ids:

```python
from scripts.demo.audit import audit, leak

report = audit(path, case_ids)   # replay every case, count violations
honesty = leak(path)             # no knowledge from after a decision's cutoff
```

A replay violation or a leak violation is a defect, reported with the case id and
the exact violation text.

## The moments

`scripts/demo/find_moments.py` lists the cases the video is about: the instants
where Prior said skip, the baseline took the trade, and that take settled in the
red, plus any skip rule the store has since loosened. Each row carries the market,
the instant, the refuser when a store names one, the evidence ids behind it, and
what the take lost, worst loss first.

```sh
python -m scripts.demo.find_moments                       # live store, then the replay set
python -m scripts.demo.find_moments --json --limit 200    # every moment, machine readable
python -m scripts.demo.find_moments --no-replay           # live only
```

The live half pairs the two arms on one instant of one market, keyed by agent,
kind, `instrument.market_id or mint`, and `decided_at`. A pair counts only when the
`prior` case is a skip and the `no_memory` case is a take (`buy`, `bet_yes`,
`open_long`) whose settlement lost: `loss` or `rug`, or a bet the resolution went
against.

A store where both arms skipped is reported with its pairing counts and no moment.
That is not an empty result: it is what a store looks like before the first split
settles, and the live copy read on 5 December 2026 paired 144 instants at which both
arms made the identical call, so no moment existed until a split settled.

The replay half reads the shipped `evals/report.json` and looks each change up in
the frozen replay store, so a skip-loss moment can be shown before the live store
has settled one. A change counts as a skip only when the two arms' `skip_count`
gap equals the number of changes; otherwise the finder prints why it refused and
counts nothing. The replay header names the report it read and that report's own
`built_at`.

The refuser ladder is: the settlement's stored `attribution.refused_by` and
`refusal_evidence`, then the per-case `refused_by` and its evidence on the report's
change, then `prior.services.checkback.refusal_at` when that service exports it, and
otherwise `not recorded at decision time` with the reason printed. Nothing is
invented to fill the column.

A loosened skip is a rule version whose handle ends `-loose`, cited by its
`rule:<parent handle>` name and the missed `runner_missed` case ids in its evidence.

Prices and returns in a row come from the store that row was read from, under
"Data by Coingecko API".

## The loosening

`scripts/demo/loosening.py` prints the store catching its own over-caution, end to
end, from one run it makes itself.

```sh
python -m scripts.demo.loosening                 # the whole sequence, on the replay set
python -m scripts.demo.loosening --json          # every figure, machine readable
python -m scripts.demo.loosening --cutoff 2026-11-23   # one cohort: adopt there, read that day only
```

It walks `evals/dataset.json` in decision order with an empty memory, then at a
weekly cutoff runs `prior.services.consolidate.consolidate` over what has settled,
promotes the versions the gate accepted to `current`, and walks the rest of the
set with those rules live. Every skip carries the check-back's blame, so a rule
that refused a settled trade can be named by case. The walk runs to the instant the
last case settles, and the gate is run once more there: a loosened version of a
current rule — its handle ends `-loose` and its threshold is the parent's times
1.25 — is what the sequence prints.

The command stops at the first cutoff that supplies every field it prints, and its
first line states the commit, branch and read instant. Five things follow: the
parent handle with its condition and evidence ids and the trades it refused with
their counterfactual returns; the gate's own verdict on those refusals, saved
against missed, in its `skipped_excess` statistic; the loosened handle with the
threshold it moved from and to and the cases it cites; the trades it admits with
their returns and the paired delta against a parent arm that skipped at zero,
bootstrapped over decision days; and the trades it still refuses.

`--cutoff` pins the grid to one cutoff and closes the forward window at the end of
its decision day, so the refusals are one cohort: the day the rule was adopted, not
every day it stayed live. The default reads both decision days the rule spanned, so
the same rule shows fewer refusals pinned than unpinned; the header's window line
states which of the two a run is. A pinned run covers one decision day, so the block resample has a single block and
the command prints no paired interval rather than a zero-width one.

No figure is typed in. The handles, thresholds, evidence ids, case ids and returns
are read from the rules the gate wrote and the settlements the walk produced, and
`taking it %` is `attribution.decision_return_pct`, the counterfactual a skip is
priced at, never the entry's own excess. A cutoff that cannot supply a field is
listed with the field it lacked, and when no cutoff can the command exits 1 with
the reason instead of printing a hole.

### When the guard refuses the rule

On the current gate the blanket guard turns every rule this book proposes down
before the loosening can exist, so the same command prints the refusal instead:
a finished answer, exit 0, four blocks read from the run it just made.

- the candidate the gate is deciding about, its condition in JSON and in plain
  words, at the cutoff whose screen the guard alone turns down and whose share of
  the book sits nearest the ceiling;
- how often that condition fires — `blanket:412/414` read back as 412 of 414
  considered cases, the percentage, and the ceiling the guard enforces, imported
  from `prior.services.gate_stats.BLANKET_FRACTION` rather than restated;
- what the rule would have refused had it been live: the settled cases after the
  cutoff whose facts satisfy the condition, how many, how many returned
  positive, and their mean, median and up/down split of `taking it %`;
- the verdict, quoting the guard's own rejection string and stating that no rule
  is adopted at that cutoff and nothing is refused.

The sequence stays live underneath: if any cutoff on the grid supplies a
loosening, the command prints the sequence exactly as above and never reaches the
refusal screen. Exit 1 is kept for a run that can supply neither — a field that
does not exist — never for the normal answer that no loosening exists.
