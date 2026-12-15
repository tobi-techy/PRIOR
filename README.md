<p align="center">
  <img alt="Prior. Memory for trading agents." src="docs/assets/prior-banner.png" width="100%">
</p>

<h3 align="center">Your trading agent remembers every call, finds out how it went, and learns before the next one.</h3>

<p align="center">
  Time-honest by design. Prior can never hand your agent something it couldn't have known at the moment it decided.
</p>

<p align="center">
  <a href="https://prior-console.omotadetobiloba.workers.dev">Live console</a> ·
  <a href="https://prior-api.fly.dev/v1/health">Live API</a> ·
  <a href="docs/submission-longtail.md">CoinGecko Long Tail submission (Dec 2026)</a>
</p>

<p align="center">
  <a href="#quickstart">Quickstart</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#core-ideas">Core ideas</a> ·
  <a href="#a-case-from-start-to-finish">Example</a> ·
  <a href="#status">Status</a> ·
  <a href="#faq">FAQ</a> ·
  <a href="docs/PRIOR-TECHNICAL-SPEC.md">Spec</a>
</p>

---

## Try it

| | |
|---|---|
| **Console** | <https://prior-console.omotadetobiloba.workers.dev> — Overview, Cases, Memory, Check-backs, Evals, Adapters and Usage, with the replay audit for any decision, all reading the deployed API below |
| **API** | <https://prior-api.fly.dev> — `/livez` is open; every other route wants a `pr_live_` or `pr_test_` key |
| **Locally, no server** | `python -m scripts.demo.e2e --promote` records, settles and learns in one command ([what it proves](#run-the-whole-loop-in-one-command)) |
| **One live fill** | `COINGECKO_API_KEY=<key> COINGECKO_TIER=pro python -m scripts.demo.judge` prices a paper fill against CoinGecko's newest minute bars and prints what it cost ([how](#measure-a-fill-against-coingeckos-own-minute)) |
| **Plain REST** | `curl https://prior-api.fly.dev/health` — version, cases recorded and settled, and when the worker last ran. Every route that touches memory wants `Authorization: Bearer pr_test_...` |

Market data on the console and in these examples is Coingecko's: `Data by Coingecko API`.

---

## Contents

- [Try it](#try-it)
- [Why Prior](#why-prior)
- [How it works](#how-it-works)
- [Core ideas](#core-ideas)
- [Two clocks, no lookahead](#two-clocks-no-lookahead)
- [A Case from start to finish](#a-case-from-start-to-finish)
- [Quickstart](#quickstart)
- [SDK reference](#sdk-reference)
- [CLI reference](#cli-reference)
- [Check-backs and outcomes](#check-backs-and-outcomes)
- [How Prior learns](#how-prior-learns)
- [Evals](#evals)
- [Venues and adapters](#venues-and-adapters)
- [Safety](#safety)
- [Built for the CoinGecko Long Tail hackathon](#built-for-the-coingecko-long-tail-hackathon)
- [Status](#status)
- [CoinGecko Long Tail submission](#coingecko-long-tail-submission)
- [Repo layout](#repo-layout)
- [Tests](#tests)
- [FAQ](#faq)

---

## Why Prior

Trading agents make the same mistake twice.

- **They forget.** Last week's rug looks brand new this week.
- **They never learn from what they skipped.** If the agent passed on a token that went 5x, nobody tells it.
- **Their "lessons" can't be trusted.** When an agent says it learned something, there's usually no way to prove the lesson didn't peek at the future. A backtest that sees tomorrow's price looks brilliant and means nothing.

Prior is a memory layer your agent calls **before** and **after** every decision. It records what happened, goes back later to see how it turned out, turns repeated mistakes into rules, and hands those rules back at the next decision. It does all of that only with what was actually known at the time.

> Prior advises. It never signs a transaction, holds a key or places a trade. Your agent stays in control.

---

## How it works

Four steps, on a loop.

| | Step | What happens |
|---|---|---|
| 1 | **Record** | Every bet, trade **or skip** becomes a **Case**: what the agent saw, what it decided, why, and what actually filled. |
| 2 | **Check back** | Later (1h, 6h, 24h, 7d, or when a market resolves) Prior looks again and settles the Case: win, loss, dump avoided, runner missed and so on. |
| 3 | **Learn** | Patterns across settled Cases become proposed **Rules** (from losses) and **Playbooks** (from wins). Each cites the Cases it came from. You promote it before it goes live. |
| 4 | **Recall** | Before the next decision, the agent asks "what do I know, as of now?" and gets the matching rules, similar past Cases and a hint: `skip` or `proceed`. |

```
   your agent
      │
      ├── 1. recall(facts, as_of=now) ──────►  rules + similar cases + hint
      │
      ├── decide and trade  (your code, your keys)
      │
      └── 2. record(case) ──────────────────►  Case
                                                 │
                          3. check back  1h · 6h · 24h · 7d · resolution
                                                 │
                                              Outcome   (scored vs a benchmark)
                                                 │
                                   4. consolidate ──►  proposed Rule / Playbook
                                                 │
                                         you promote ──►  live · versioned · revocable
```

---

## Core ideas

| Term | Plain meaning |
|---|---|
| **Agent** | One trading bot. It has its own memory and its own API keys, like a workspace. |
| **Subject** | Who or what a decision was for, such as one user's wallet. Rules can apply to one subject or the whole agent. |
| **Case** | One decision: the snapshot of facts the agent saw, the action (`buy`, `skip`, `bet_yes` …), the reasoning, what it recalled and the execution. |
| **Check-back** | A scheduled look at the market after the decision. |
| **Outcome** | What a check-back found, as a label plus numbers. A Case can get several outcome versions as more check-backs land. |
| **Rule** | A learned "don't" or "be careful", e.g. *skip when top-10 holders own over 30%*. It has a condition, an effect and evidence. |
| **Playbook** | A learned "this works", e.g. *size up when the pool is over 6h old and volume is rising*. |
| **Version** | Rules never change in place. Every edit, promotion, pause or revoke is a new version with its own dates. |
| **As of** | The moment you're asking from. Every read in Prior takes one. |

---

## Why this is not just RAG

Retrieval gives an agent text that looks similar. Prior does two things a vector store cannot, and both are visible in one command.

1. **The audit is the retrieval.** Every Case stores the recall it actually made and the cutoff it made it at. `prior replay <case> --audit` re-runs `visible_at(T)` and lists the rules that were visible and the ones it excluded because they were known later. A wrong answer is caught, named, and attached to the Case; it is not buried in a prompt. In the console the same stored audit is the first card on the case panel, green or red.
2. **Skips are settled, not discarded.** A skip is a Case with a check-back. If the token then falls more than 50% the outcome is `dump_avoided`; if it doubles it is `runner_missed`. That is how the system can learn a "don't" and can also learn when a "don't" was too cautious. RAG has no outcome to score and no way to learn that it refused a winner.

The two together are the claim: memory that can be audited at the moment of the decision, and memory that is corrected by what the decision actually did.

---

## Two clocks, no lookahead

This is the part that makes Prior different, so here it is slowly.

Every object carries **two kinds of time**:

| Field | Question it answers |
|---|---|
| `seen_at`, `decided_at` | When did the agent see the data, and when did it act? |
| `known_at` | When did *this fact, outcome or rule version* become knowable? |
| `valid_from`, `valid_to` | When was this rule version in force? |

Every read goes through **one gate**, `visible_at(T)`. It only returns things with `known_at <= T`, and for rules also `valid_from <= T` and no `valid_to` yet. An outcome that wasn't settled at `T` comes back as `pending`, with no label.

**Why it matters.** Say the agent bought $WIF at 14:00 and it dumped at 18:00. A rule learned from that dump has `known_at = 18:00` or later. If you replay a 15:00 decision, that rule simply isn't there, because it couldn't have been.

That gives you **deterministic replay**:

```bash
prior replay case_8f2c --audit
```

It rebuilds the decision with exactly the memory it had and checks every rule and outcome it touched. If anything has `known_at` after the decision, the audit fails and names it.

```json
{
  "case_id": "case_8f2c",
  "cutoff": "2026-11-12T15:00:00Z",
  "replay_match": true,
  "objects_touched": 4,
  "max_known_at": "2026-11-12T14:58:10Z",
  "violations": [],
  "passed": true
}
```

---

## A Case from start to finish

A memecoin spot agent looking at a new token on Jupiter.

**1. Recall, before deciding.** The agent sends what it sees:

```python
mem = prior.recall(
    instrument={"mint": "<mint>", "symbol": "MOODENG", "venue": "jupiter"},
    facts={"top10_holders_pct": 41.2, "liquidity_usd": 412_000, "pool_age_min": 38},
)
```

Prior answers with what was knowable right now (example values):

```json
{
  "decision_hint": "skip",
  "rules": [
    {
      "id": "R-14", "version": 3,
      "text": "Skip when top-10 holders own more than 30%.",
      "condition": {"all": [{"fact": "top10_holders_pct", "op": ">", "value": 30}]},
      "effect": {"type": "skip"},
      "evidence": ["case_41a0", "case_5b77", "case_7c19"]
    }
  ],
  "similar_cases": [],
  "max_known_at": "2026-11-29T09:12:00Z"
}
```

**2. Record the decision, even a skip.**

```python
prior.record("skip", instrument=token, facts=facts, recall=mem,
             kind="spot", reasoning="R-14 fired: 41% in top 10")
```

**3. Check back.** Prior looks at the price at 1h, 6h, 24h and 7d. At 24h the token is down 63%, so the outcome is `dump_avoided`. If it had gone up 3x instead, it would be `runner_missed`, and that evidence would count *against* R-14.

**4. Learn.** If R-14 starts missing more runners than dumps it avoids, consolidation proposes a looser version (say, over 45% instead of over 30%) with the Cases that justify it. You review it and promote it or not.

---

## Quickstart

Needs Python 3.11 or newer. `pip install prior-sdk` installs pydantic 2.14.4, fastapi 0.165.0, and uvicorn 0.55.0, pinned from PyPI on 3 Dec 2026.

```bash
python -m venv .venv && source .venv/bin/activate
pip install prior-sdk
```

To work on Prior itself, clone this repository and run `pip install -e .` instead.

### Record and recall (local mode)

Local mode keeps everything in one SQLite file, so there's no server to run.

```python
from prior.sdk import Prior

prior = Prior.local("./prior.db", agent_id="ag_demo")

token = {"mint": "<mint>", "symbol": "MOODENG", "venue": "jupiter"}
facts = {"top10_holders_pct": 41.2, "liquidity_usd": 412_000, "pool_age_min": 38}

# 1. Ask what you know, as of now
mem = prior.recall(instrument=token, facts=facts)

# 2. Decide with your own logic, then record it. Skips are recorded too.
action = "skip" if mem.decision_hint == "skip" else "buy"
prior.record(action, instrument=token, facts=facts, recall=mem,
             size_usd=50, kind="spot", reasoning="why the agent did this",
             synthetic=True)

prior.close()
```

### See the audit catch a leak

```bash
python examples/prior_local.py
```

It records a Case, recalls it, then sneaks in a rule from the future. The replay audit catches it and names the rule.

### Run the whole loop in one command

```bash
python -m scripts.demo.e2e --promote
```

It builds a temporary store, seeds the recorded cases, records one synthetic skip on a real recorded CoinGecko price path, settles its 1h and 24h check-backs, runs consolidation, promotes the first proposal under the kill switch, and recalls the same facts before and after the promotion. Every step prints what it read; a step that cannot supply a value says so instead of filling it in. Add `--db ./demo.db` to keep the store and `--json` for the same run as JSON. The price source and read time are printed with each reading, and the run is attributed `Data by Coingecko API`.

Consolidation may propose no rule on a given set. The command prints that result rather than inventing a proposal; the recall step still shows the seeded rules moving the hint across the cutoff.

### Measure a fill against CoinGecko's own minute

```bash
COINGECKO_API_KEY=<key> COINGECKO_TIER=pro python -m scripts.demo.judge
```

It seeds a fresh store, reads the newest minute bars CoinGecko has for the token, records one paper buy at the open of the next bar — the price an order pays when it lands late — and measures it through the same service the API runs. It prints the decision minute and its close, the fill bar and its open, the close the measurement compared against, then slippage in bps, fees, and the total cost of the fill, each naming the candle it came from. The case is stored `synthetic`, because the fill is simulated even though both prices are CoinGecko's. Add `--token JUP` or `--token USDC` to price another Solana token, `--db ./demo.db` to keep the store, `--serve 8000` to leave its API running with a `pr_test_` read key it prints for the console, and `--json` for the same run as JSON.

Without a key, or without two bars to price against, it exits 2 and measures nothing: this command never invents a reference price. `python -m scripts.demo.e2e` needs no key.

---

## SDK reference

| Call | What it does | Guarantee |
|---|---|---|
| `Prior.local(path, agent_id=...)` | Open a local SQLite memory | One file, no server |
| `prior.recall(instrument, facts, as_of=None, subject=None, k=5)` | Rules, playbooks, similar Cases and a hint, as of `as_of` (default now) | Times out at **300 ms** and returns an empty `degraded` result instead of raising |
| `prior.record(action, instrument, facts, recall, reasoning, size_usd, kind, subject)` | Save a decision as a Case | Returns in under **50 ms**. If the store is down the Case is spilled to disk and retried. Never raises into your loop unless `strict=True` |
| `prior.flush()` | Retry anything spilled | |
| `prior.replay(case_id)` | Deterministic replay and lookahead audit | Same inputs, same answer, every time |
| `prior.cases.list(...)`, `prior.cases.get(id)` | Read Cases as of a time | Goes through `visible_at` |

`kind` is `spot`, `prediction` or `perp`. `action` is one of `buy`, `sell`, `skip`, `bet_yes`, `bet_no`, `open_long`, `open_short` or `close`.

A hosted client (`Prior(api_key=...)`) is in the SDK and will point at the `/v1` API once that lands. The TypeScript client is `prior-sdk` on npm (`npm install prior-sdk`), sourced in `sdk/`. It wraps this API and does not open a second store.

---

## CLI reference

```bash
export PRIOR_DB=./prior.db
export PRIOR_AGENT_ID=ag_demo

python -m prior.cli cases list --since 7d
python -m prior.cli cases list --outcome loss --as-of 2026-11-30
python -m prior.cli cases show <case_id>
python -m prior.cli recall --facts facts.json --as-of 2026-11-30
python -m prior.cli replay <case_id> --audit
python -m prior.cli leak-test
python -m prior.cli mint So11111111111111111111111111111111111111112
```

- After `pip install prior-sdk`, replay also works as `prior replay <case_id> --audit --db ./prior.db`.
- `prior checkbacks run --db ./prior.db` reads due check-backs and appends outcome versions. It needs `COINGECKO_API_KEY`, and a **Pro** key needs `COINGECKO_TIER=pro`: the default tier is `demo`, so a Pro key on the demo base returns a 400 (`error_code 10010`) and the read reports no price. CoinGecko onchain price is a live pool price, not a historical candle, and the command does not invent one. `known_at` is the time the read returns.
- `python -m prior.api --db ./prior.db` serves the same SQLite file. Reads take `as_of` and go through `visible_at`. Lists return `{items, next_cursor}`. Keys use `pr_live_` and `pr_test_`. Only the hash is stored. Postgres waits. There is no second database.
- Add `--json` to any command for scripts.
- `leak-test` runs the time-honesty checks against the Cases in your database and exits non-zero on failure. An empty database doesn't count as a pass.
- `prior mint <address>` reads one Solana mint account from an RPC node and prints the authorities, decimals, supply and slot. It needs no database and no CoinGecko key, and `SOLANA_RPC_URL` picks the node. It exits `1` when the account could not be read and prints the reason instead of a value.

---

## Check-backs and outcomes

Check-backs are created the moment a Case is recorded, **including skips**.

| Market | Check-backs | The one that settles it |
|---|---|---|
| Spot | 1h · 6h · 24h · 7d | 24h |
| Perp | 1h · 6h · 24h · close | close (or liquidation) |
| Prediction | resolution, polled hourly for up to 30 days | resolution |

A failed read retries three times (60s, 5m, 15m), then stays `failed` until retried by hand. Every check-back writes a new outcome version. Old ones are never changed.

| Label | Meaning |
|---|---|
| `win` / `loss` / `flat` | A trade that made, lost or roughly broke even |
| `dump_avoided` | A skip, and the price fell more than 50% within 24h |
| `runner_missed` | A skip, and the price more than doubled within 24h |
| `rug` | Liquidity pulled or price went to zero |
| `resolved_yes` / `resolved_no` | A prediction market settled |

**Scored fairly.** Each outcome is compared with a benchmark over the same window (SOL for spot, the market's own price for prediction), giving `excess_return_pct`. A trade that lost 10% while the market lost 20% did *better* than the market, and Prior won't learn a "don't" from it. Prediction bets also get a **Brier score**, so you can see whether the agent's probabilities are honest.

---

## How Prior learns

Consolidation reads settled Cases (only those whose outcome was known by the time it runs) and **proposes** new rule and playbook versions. It never promotes on its own.

- **Evidence or nothing.** A proposal lists the Cases behind it, and its condition must actually match them. A draft whose text doesn't match its own condition is rejected.
- **No noise rules.** Candidate rules go through a Benjamini-Hochberg false-discovery check, so random streaks don't become rules.
- **Not too cautious.** If a skip rule has missed more runners than dumps it avoided over the last 30 days, Prior proposes a looser version.
- **Excess return, not raw PnL.** Rules are learned from how a decision did *against the benchmark*.
- **Kill switch.** Every rule carries `pause_if: rolling_30d_edge < 0 or ci95.high < 0`, so a rule that stops paying for itself gets paused. (The automatic pause is being wired in now.)
- **Missing facts never match.** If the agent didn't have a fact, no rule that needs it can fire.

---

## Evals

Does memory actually help? Prior answers that with a **walk-forward eval** over a frozen list of Cases. It uses one decision function, and the arms differ only in what memory they're allowed to see.

| Arm | Sees |
|---|---|
| `no_memory` | Nothing. A fixed checklist only (mint and freeze authority, thin liquidity, token age) |
| `prior` | Rule versions and settled outcomes with `known_at <= decided_at` |
| `shuffled` | The same amount of memory, scrambled. A control: if this does as well as `prior`, the memory isn't the reason |

The report lists every decision where the arms disagree, with the real outcome beside it. It doesn't name a winner for you.

<!-- replay-set:start -->
Prior replay set, 2869 cases, read from `evals/dataset.json` and `evals/prediction-set.json`. 2869 of them settled, one render at 2026-12-12T11:28:12.008228Z on commit `854fe4b`, store fingerprint `3aa4192f1f73eb9a`.

Public arm comparison. Excess is the harness's settled excess against the benchmark it already names (Data by Coingecko API). Rugs, scams and runners missed are counted from the frozen set's settle labels, not from a new search. An arm avoids a rug or a scam only by skipping that case. This set does not separate the arms: the gate refused the conditions it priced, and every `prior - no_memory` interval includes zero, so the lift is not a win.

| Agent | Slice | Arm | Cases | Excess vs benchmark (%) | Scams/rugs avoided | Runners missed | `prior - no_memory` (%) | 95% CI |
|---|---|---|---|---|---|---|---|---|
| `ag_replay_prediction` | held-out weeks | `no_memory` | 473 | -99.9939 | 0 | 0 |  |  |
| `ag_replay_prediction` | held-out weeks | `raw_notes` | 473 | -99.9939 | 0 | 0 |  |  |
| `ag_replay_prediction` | held-out weeks | `rules_no_checkback` | 473 | -99.9939 | 0 | 0 |  |  |
| `ag_replay_prediction` | held-out weeks | `prior` | 473 | -99.9939 | 0 | 0 | 0 | [0, 0] |
| `ag_replay_prediction` | held-out weeks | `shuffled` | 473 | -99.9939 | 0 | 0 |  |  |
| `ag_replay_spot` | held-out weeks | `no_memory` | 101 | -0.0529706 | 0 | 0 |  |  |
| `ag_replay_spot` | held-out weeks | `raw_notes` | 101 | -0.0529706 | 0 | 0 |  |  |
| `ag_replay_spot` | held-out weeks | `rules_no_checkback` | 101 | -0.0529706 | 0 | 0 |  |  |
| `ag_replay_spot` | held-out weeks | `prior` | 101 | -0.157173 | 0 | 0 | -0.0886407 | [-0.183677, 0.0405789] |
| `ag_replay_spot` | held-out weeks | `shuffled` | 101 | -0.0529706 | 0 | 0 |  |  |

| Agent | Slice | Arm | Cases | Excess vs benchmark (%) | Scams/rugs avoided | Runners missed | `prior - no_memory` (%) | 95% CI |
|---|---|---|---|---|---|---|---|---|
| `ag_replay_prediction` | whole set | `no_memory` | 2363 | -85.1978 | 0 | 0 |  |  |
| `ag_replay_prediction` | whole set | `raw_notes` | 2363 | -85.1978 | 0 | 0 |  |  |
| `ag_replay_prediction` | whole set | `rules_no_checkback` | 2363 | -85.1978 | 0 | 0 |  |  |
| `ag_replay_prediction` | whole set | `prior` | 2363 | -85.1978 | 0 | 0 | 0 | [0, 0] |
| `ag_replay_prediction` | whole set | `shuffled` | 2363 | -85.1978 | 0 | 0 |  |  |
| `ag_replay_spot` | whole set | `no_memory` | 506 | 0.0788971 | 0 | 0 |  |  |
| `ag_replay_spot` | whole set | `raw_notes` | 506 | 0.0788971 | 0 | 0 |  |  |
| `ag_replay_spot` | whole set | `rules_no_checkback` | 506 | 0.0788971 | 0 | 0 |  |  |
| `ag_replay_spot` | whole set | `prior` | 506 | 0.233058 | 0 | 0 | 0.139422 | [-0.00255203, 0.360838] |
| `ag_replay_spot` | whole set | `shuffled` | 506 | 0.0788971 | 0 | 0 |  |  |

| Agent | Arm | Cases | Skips | Mean excess when proceed (%) | Rules active | Rule versions |
|---|---|---|---|---|---|---|
| `ag_replay_prediction` | `no_memory` | 2363 | 0 | -85.1978 | 0 | 0 |
| `ag_replay_prediction` | `raw_notes` | 2363 | 0 | -85.1978 | 0 | 0 |
| `ag_replay_prediction` | `rules_no_checkback` | 2363 | 0 | -85.1978 | 0 | 0 |
| `ag_replay_prediction` | `prior` | 2363 | 0 | -85.1978 | 0 | 0 |
| `ag_replay_prediction` | `shuffled` | 2363 | 0 | -85.1978 | 0 | 0 |
| `ag_replay_spot` | `no_memory` | 506 | 0 | 0.0788971 | 0 | 0 |
| `ag_replay_spot` | `raw_notes` | 506 | 0 | 0.0788971 | 1 | 1 |
| `ag_replay_spot` | `rules_no_checkback` | 506 | 0 | 0.0788971 | 0 | 0 |
| `ag_replay_spot` | `prior` | 506 | 32 | 0.233058 | 1 | 1 |
| `ag_replay_spot` | `shuffled` | 506 | 0 | 0.0788971 | 1 | 1 |

`prior - no_memory` per set, in % per case, the same read the harness makes of a whole walk: the memory arm's settled excess against the same policy with no memory, where a refused case is a position never taken and so earns zero. Intervals are 1000 block bootstrap resamples by decision day at 95%, and the blocks column counts the decision days each interval was resampled over.

| Agent | Set | Cases | Refusals | Blocks | `prior - no_memory` (%) | 95% CI |
|---|---|---|---|---|---|---|
| `ag_replay_prediction` | whole set | 2363 | 0 | 89 | 0 | [0, 0] |
| `ag_replay_prediction` | tuning weeks | 1890 | 0 | 84 | 0 | [0, 0] |
| `ag_replay_prediction` | held-out weeks | 473 | 0 | 6 | 0 | [0, 0] |
| `ag_replay_spot` | whole set | 506 | 32 | 13 | 0.139422 | [-0.00255203, 0.360838] |
| `ag_replay_spot` | tuning weeks | 405 | 22 | 11 | 0.196297 | [0.039273, 0.430427] |
| `ag_replay_spot` | held-out weeks | 101 | 10 | 3 | -0.0886407 | [-0.183677, 0.0405789] |

`ag_replay_prediction`: the gate priced 77 conditions for `prior` and refused 77, so no rule was adopted and all five arms take the same decision on all 2363 cases. The search is priced per condition, and 2363 cases do not buy one that clears the gate: 0 over 89 decision days is what a walk reads when nothing moved, not a figure that failed to compute.

`ag_replay_spot`: the gate priced 33 conditions for `prior` and refused 32, so 1 condition in 1 version is left standing at the end of the walk. 32 of 506 decisions differ between the arms, and the 32 decisions where the arms differ are all refusals, `neighbour:loss` on 32. 0.139422 lies inside [-0.00255203, 0.360838], so this set does not separate the arms.

The cut is the walk's own: the last 20% of each set by decision time, so no other week range was tried and none was chosen to move a sign. A thin held-out tail resamples over few blocks, so its interval is wide for that reason and not because the arms are close.

The arms disagree on 32 decisions; `evals/report.json` lists each case id with its real outcome and excess beside it, and the 3 worked examples it carries, each with what named it and the evidence ids that fired.

Every case names 3375 decision-time sources and 2869 outcome sources by public url and timestamp in `evals/dataset.json` and `evals/prediction-set.json`. Data by Coingecko API.

Replay audit over the full set: 2869 cases, 0 lookahead violations, passed true. Leak sweep: 2871 cutoffs, 0 violations, passed true.

`ag_replay_prediction`: over the held-out weeks, 473 cases from 2026-11-24T18:28:26.501000Z to 2026-11-29T21:07:10.026000Z with 0 of them refused (0.0%), `prior` reads 0 points per case against `no_memory`, interval [0, 0] over 6 decision days, so the interval reaches zero at its lower end and this window does not separate the two arms. In the tuning weeks the same read is 0, interval [0, 0] over 84 decision days, so the interval reaches zero at its lower end and this window does not separate the two arms. The whole set reads 0, interval [0, 0] over 89 decision days, with 0 of 2363 cases refused (0.0%).

`ag_replay_spot`: over the held-out weeks, 101 cases from 2026-11-16T00:00:00Z to 2026-11-30T00:00:00Z with 10 of them refused (9.9%), `prior` reads -0.0886407 points per case against `no_memory`, interval [-0.183677, 0.0405789] over 3 decision days, so the interval spans zero and this window does not separate the two arms. In the tuning weeks the same read is 0.196297, interval [0.039273, 0.430427] over 11 decision days, so the interval stays above zero and this window favours the memory. The whole set reads 0.139422, interval [-0.00255203, 0.360838] over 13 decision days, with 32 of 506 cases refused (6.3%).

`ag_replay_prediction`: `prior` refused nothing on this set, 0 skips over 2363 cases, so there is no refuser to split. The gate priced 77 conditions for it and refused 77 (blanket:100/101 1, blanket:1009/1013 1, blanket:101/101 1, blanket:101/103 1, blanket:1011/1142 1, blanket:1013/1013 1, blanket:1014/1018 1, blanket:1014/1145 1, blanket 980 more, fdr 66, holdout_sign 11, interval 76, n_effective 1, undoing 13); the other 980 are each named in `evals/report.json`. Across 2363 consolidations its gate priced 77 conditions, refused 77, and the consolidator proposed 0 rule versions. It registers one candidate per numeric fact the losers share, deduped by the set of cases it fires on, and passes over a condition that already answers every case considered, so a book derived only from losses registers no candidate and the family is empty at any size.

`ag_replay_spot`: `prior` skipped 32 of 506 cases, and 32 neighbour evidence with no rule named.  The 10 cases it refused in the held-out weeks returned a mean 0.895271% per case, so on that tail the skip gave that gain up on average. By name: `neighbour:loss` refused 32; every refused case is listed in `evals/report.json` under `refused_cases` with its refuser, the ids that layer cited and the return the case then made. Across 506 consolidations its gate priced 33 conditions, refused 32, and the consolidator proposed 40 rule versions.

`ag_replay_prediction`: the five arms take the same decision on all 2363 cases and `prior` holds no rule at the end of the walk, so there is no lift to show here. The gate priced 77 conditions for it and refused 77 (blanket:100/101 1, blanket:1009/1013 1, blanket:101/101 1, blanket:101/103 1, blanket:1011/1142 1, blanket:1013/1013 1, blanket:1014/1018 1, blanket:1014/1145 1, blanket 980 more, fdr 66, holdout_sign 11, interval 76, n_effective 1, undoing 13); the other 980 are each named in `evals/report.json`. That is why this arm is empty: the search is priced per condition, and 2363 cases do not buy one that clears the gate.
`ag_replay_spot`: `prior` is 0.139422 points per case against `no_memory`, interval [-0.00255203, 0.360838] over 13 decision days, so the interval spans zero and this set does not separate the two arms. It holds 1 condition in 1 version against `no_memory`'s none, and the arms disagree on 32 of 506 decisions. The gate priced 33 conditions for it and refused 32 (blanket:105/112 1, blanket:109/112 1, blanket:110/112 1, blanket:111/112 1, blanket:112/112 1, blanket:147/150 1, blanket:150/150 1, blanket:182/186 1, blanket 30 more, fdr 20, holdout_sign 8, interval 27, no_holdout 3); the other 30 are each named in `evals/report.json`. In plain words: on this set the memory comes out 0.139422 points per case ahead of the same policy without it, but the interval reaches zero, so the set does not separate the two arms and there is no lift here to stand on. The gate, the thresholds and the stats stay as they are until a render separates the two arms.
<!-- replay-set:end -->

---

## Venues and adapters

Adapters wrap **your** function. They read quotes and results and attach the execution to the Case. They never sign.

| Venue | Market | Status | How outcomes are checked |
|---|---|---|---|
| **Jupiter** | Spot swaps, Solana memecoins | Built | CoinGecko on-chain token price by mint |
| **Jupiter Predict** | Prediction markets, YES / NO | In progress | Market resolution |
| **Phoenix** | Perps | Stretch goal | Phoenix market data and funding |
| **Custom** | Any function you wrap | Built | A price function you supply |

```python
from prior.adapters import jupiter

swap = jupiter.wrap(my_swap_fn)   # your function, your signer
```

The wrapper records quote, fill, slippage, fees and the transaction signature. A failed swap is stored as `failed` and the original error is re-raised.

A spot arm prices its token through CoinGecko onchain by mint, which needs `COINGECKO_API_KEY`, and a Pro key needs `COINGECKO_TIER=pro` because the default tier is `demo`. Without both, the arm records no spot case and says `no_price_source` instead of a price; it never fills the gap with a number it did not read.

Spot prices: Data by CoinGecko API.

### Where Solana is

- **Mints and networks.** A token is a Solana mint on a named network, and CoinGecko is asked for that mint's onchain price rather than for a ticker that could be a different token.
- **Swaps.** The Jupiter adapter wraps your swap function: it reads the quote, the fill, the fees and the transaction signature the swap returned, and refuses anything that looks like a secret key. It never signs.
- **Proof.** A stored signature becomes a Solscan link on the case (`execution.explorer_url`), so a judge can open the transaction behind a claim.
- **Prediction markets.** The Jupiter Predict adapter carries Solana markets, YES / NO bets, resolution and a Brier score.
- **The mint account.** `prior/adapters/solana/mint.py` reads a token's mint account over RPC and decodes the 82 byte layout itself: whether a mint authority or freeze authority is still live, the supply, the decimals and the owner program. `GET /v1/mints/{mint}/onchain` serves that read and `GET /v1/cases/{id}/onchain` sets a fresh one beside the two authority facts a case recorded, saying which side is which and that the second read is now. See [the mint account itself](docs/concepts/onchain-mints.mdx).
- **Benchmark.** Excess return is measured against SOL, priced from CoinGecko, so a token that rose only with SOL scores zero.

---

## Safety

- **No keys, ever.** Adapters refuse to store anything that looks like a private key or keypair (`KeypairRefusal`).
- **Append-only.** The database blocks `UPDATE` and `DELETE` on Cases, outcomes and rule versions.
- **Human in the loop.** Rules are proposed, not promoted, until you say so.
- **Never in your way.** A slow or broken Prior can't stall or crash your trading loop.

---

## Built for the CoinGecko Long Tail hackathon

Prior is an entry in the [Superteam x CoinGecko Long Tail](https://superteam.fun/earn/hackathon/long-tail/) hackathon (AI Agents track, build window 1–15 Dec 2026, submissions close Tue 15 Dec 2026, 23:59 UTC).

**Everything in this repository was written inside that window.** The first commit is dated 1 Dec 2026 and `git log --reverse` walks forward from it; there is no earlier history and no separate product behind this one. The pieces below are the work the entry rests on, each built here, and each testable in this checkout.

### What CoinGecko data decides

Prior is only as honest as the prices it reads, so every CoinGecko reading is stored next to the decision it justified, with the source and the moment it came from, rather than reduced to a number with no provenance.

| Where | Endpoint | What it decides |
|---|---|---|
| Check-backs | `GET /onchain/simple/networks/{network}/token_price/{addresses}` | How a decision actually turned out, hours after it was made: a skip that missed a runner, a buy's return, the outcome a rule learns from |
| Execution quality | `GET /onchain/networks/{network}/tokens/{token}/ohlcv/minute` | What each real fill cost: the close of the minute the fill landed in, so slippage is measured against a published candle, then stored with the source, the endpoint and the candle's own timestamp |
| Excess vs SOL | `GET /simple/price?ids=solana&vs_currencies=usd` | The benchmark: a token that rose only because SOL rose scores zero excess return |

### Where it shows up

- **`GET /cases/{id}`** carries `execution_quality`: reference price, fill price, slippage in bps and USD, fees, total cost, plus `source`, `endpoint` and `candle_time`. A fill whose minute has no published candle is stored as `not_measured` with the reason; the backfill pass retries it later. Nothing is estimated.
- **`GET /overview`** carries the same thing as a window summary: fills, measured, not measured, median slippage and total hidden cost.
- **`scripts/backfill_execution_quality.py`** measures the fills recorded before the measurement existed, at CoinGecko's public pacing, with `--dry-run` and `--limit`.
- **`scripts/demo/judge.py`** (`python -m scripts.demo.judge`) is the one command a judge can run to see it work: it reads the token's newest minute bars, records one paper fill at the open of the next bar, measures it, and prints the two candles, the slippage and the total cost, each naming the CoinGecko number behind it.
- **The console** (Prior-Web) shows it as an "Execution quality" block on the case panel and an "Execution cost" card on the overview, both under the required `Data by Coingecko API` attribution.

### Sending one case to someone

A case is the unit judges and reviewers argue about, so the console can hand one out: **Share** on a case mints a read-only `/share/case/{id}` link signed with `SHARE_SECRET` (falling back to `BETTER_AUTH_SECRET`) that expires seven days after it is minted and 404s for anyone without the signature. It needs a console in single-key mode, where one server credential can answer a visitor with no session; a multi-agent console refuses and says so rather than minting a link that cannot open. Which is why a local demo — `prior serve --db ./demo.db`, then the console against it — is also the way to hand someone a real case from your own store.

### How the price path stays honest

- A key is required. Without `COINGECKO_API_KEY` those paths record no price and say why: `no_price_source` on a case, `not_measured` with a reason on a fill.
- `COINGECKO_TIER` must match the key (`demo` by default, `pro` for a Pro key), because a mismatch answers `401` and used to fail a check-back instead of reporting it.
- A tick that could not be priced says so and is retried on the next pass; it is never settled as flat.
- Tests never call CoinGecko: measurement only runs when a price client is injected, and the suites use stubs.

---

## Status

Prior is being built in the open for the Superteam x CoinGecko **Long Tail** hackathon, with CoinGecko data driving what the agent remembers and how its trades are checked back. Submissions close Tue 15 Dec 2026, 23:59 UTC; the submission notes are in [docs/submission-longtail.md](docs/submission-longtail.md). It was previously entered in the Solana **Perps and Prediction** hackathon, which closed Tue 8 Dec 2026, 22:00 WAT.

| Piece | What it does | State |
|---|---|---|
| Store and replay audit | Append-only SQLite, `visible_at(T)`, lookahead audit, leak sweep, stored audit body | ✅ Built, self-hosted |
| SDK and CLI | Non-blocking record, safe recall, replay, leak-test | ✅ Built, self-hosted |
| Adapters | Jupiter and custom swap wrap, never signs | ✅ Built |
| Check-back and settle | Check-backs for every Case, outcome versions, CoinGecko price | ✅ Built, needs a CoinGecko key |
| Execution quality | Each real fill measured against CoinGecko's onchain minute candle: slippage, fees, total cost, and the source it came from | ✅ Built · #153 |
| Consolidation | Proposes rules and playbooks, too-cautious loop, FDR | ✅ Built |
| Walk-forward eval | Five arms, held-out and whole set, excess vs the harness benchmark | ✅ Published, and this set does not separate the arms |
| Console client | Typed reads and the Prior-Web console (Cases, Memory, Replay, Evals, Keys) | ✅ Built, self-hosted |
| REST API and keys | `/v1` server, scoped `pr_live_` / `pr_test_` keys | ✅ Built |
| Check-back runner | Settles due Cases on a schedule (`prior worker`, `prior checkbacks watch`) | ✅ Built, needs a CoinGecko key |
| Jupiter Predict adapter | Markets, bets, resolution, Brier score | ✅ Built |
| Prediction-market demo path | One prediction Case recorded and scored | ✅ In the replay set and tests |
| MCP server | `/mcp` for Claude, Cursor and Codex, ten tools incl. `prior_check` | 🟡 In review · #31 |

The published comparison is the table under [Evals](#evals). On the held-out weeks, `prior` minus `no_memory` is -0.0886407 for the spot agent, interval [-0.183677, 0.0405789], and 0 for the prediction agent, interval [0, 0]. On the whole set the spot agent reads 0.139422, interval [-0.00255203, 0.360838], and the prediction agent reads 0, interval [0, 0]. Every interval includes zero. The gate refused the conditions it priced, so this is not a win.

**What is not claimed.** An uptime commitment or production readiness. The API and console are live at [prior-api.fly.dev](https://prior-api.fly.dev/v1/health) and [the console](https://prior-console.omotadetobiloba.workers.dev) as a single-operator deployment, and they run self-hosted from the same code. Every price, volume and regime input on the spot arm is CoinGecko: `COINGECKO_API_KEY` plus a `COINGECKO_TIER` the key answers on. Without them the spot arm records no price and says so; it does not substitute a number.

The older checklist now imports as `prior.checklist`. It is frozen. New work goes in the rest of `prior/`.

---

## CoinGecko Long Tail submission

Submitted to the **CoinGecko Long Tail** hackathon, December 2026. Full notes, the endpoint-by-endpoint detail and the three-minute demo script live in [docs/submission-longtail.md](docs/submission-longtail.md).

- **Live console:** https://prior-console.omotadetobiloba.workers.dev
- **Live API:** https://prior-api.fly.dev (`/livez`, `/v1/health`)
- **Repos:** [PRIOR](https://github.com/tobi-techy/PRIOR) (engine, API, docs) · [Prior-Web](https://github.com/tobi-techy/Prior-Web) (console)

### Setup

```bash
git clone https://github.com/tobi-techy/PRIOR && cd PRIOR
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env                # fill in COINGECKO_API_KEY, nothing else is required
set -a && . ./.env && set +a
python -m scripts.demo.e2e --promote
```

Every variable in [`.env.example`](.env.example) — CoinGecko key and tier, database path, console origin, API and MCP keys — is listed with a description and left empty; no key is committed. The demo command replays recorded reads, so it runs without a key. For the hosted surface locally, run `python -m prior.api --db ./prior.db --port 8000` and issue a key with `python -m prior.cli keys create --db ./prior.db --name demo --scopes record,recall,read --env test`.

### How the CoinGecko API is used

| Endpoint | What Prior does with it | Where |
|---|---|---|
| `/coins/markets` | Spot universe and market caps, including the market-cap tier a rule gates on | `evals/build.py` |
| `/coins/{id}/market_chart/range` | Hourly buckets: decision-time price, 1h / 24h / 7d returns, hourly volume, 7-day history points | `evals/build.py`, `prior/core/regime.py` |
| `/onchain/simple/networks/{network}/token_price/{address}` | Spot price by Solana mint, used to settle a case's outcome | `prior/adapters/prices/coingecko.py` |
| `/onchain/networks/{network}/tokens/{address}/ohlcv/hour` | Hourly candles strictly before a recorded decision, so a replayed case sees only the path that existed then | `prior/adapters/prices/coingecko.py` |

The worker also pings the key's tier and refuses to run on a mismatched `COINGECKO_TIER`. Those reads become the **market at decision** block on every case (each fact with its source and read time), the **regime tags** rules gate on (`drawdown_7d`, `volume_spike`, `thin_volume`), and the settlement reads behind every outcome and P&L. A value that was not read is a dash with `not read`; with no key the arm writes `no_price_source` and records no price rather than guessing. Every screen that shows market data carries **Data by CoinGecko API**, and API responses name the source per fact (`coingecko`, `coingecko_onchain`). See [docs/coingecko.mdx](docs/coingecko.mdx).

### How Solana is used

- **Cases are keyed by Solana mint**, and CoinGecko on-chain calls use `network=solana` with that mint, so no symbol lookup can resolve to the wrong token.
- **Jupiter swaps are wrapped, never signed.** `prior/adapters/jupiter.py` wraps your swap function and records the quote, fill, slippage, fees and transaction signature; Prior holds no key and never signs.
- **Signatures are validated as base58** (87–88 chars) before an execution stores one.
- **The mint account is read over RPC.** `mint_authority_active` and `freeze_authority_active` are decoded from the mint's own 82 bytes, and the same read is available per case at `GET /v1/cases/{id}/onchain` to compare against what the case recorded.
- **SOL is the benchmark.** `sol_price_usd` and `sol_return_24h_pct` are recorded per case, and outcomes report excess return versus SOL as well as USD.
- **Prediction markets** come from Jupiter Predict (`prior/adapters/jupiter_predict.py`), scored with a Brier score.

### What was built since 1 December 2026

- **Market at decision** (PRIOR #148, Prior-Web #31): the API serves each case's market facts with source and `known_at`, and the console renders them with regime chips and dashes instead of guesses.
- **Demo path** (PRIOR #149): a scripted replay demo that seeds recorded CoinGecko cases, records one clearly-labelled synthetic skip on a real recorded price path, settles it, and prints every value with its source — plus a docs page and an end-to-end test.
- **Quote sanity gate** (PRIOR #150): a fill price more than 5% away from the CoinGecko reference appends a warning to the case instead of rewriting the fill.
- **Hosted and CoinGecko docs** (PRIOR #151): live host URLs on the status page, a CoinGecko page with the endpoint table and failure modes, and stale "not live yet" passages corrected.
- **Secret hygiene and this submission pack** (Prior-Web #30, this PR): no environment file is committable, `.env.example` documents every variable, and these README sections and screenshots ship with it.
- **On-chain mint reads** (this change): `prior/adapters/solana/mint.py` decodes a Solana mint account from its own bytes, `GET /v1/mints/{mint}/onchain` and `GET /v1/cases/{id}/onchain` serve it, and `prior mint <address>` reads one from a terminal. A failed read is a `reason_code`, never a value.

Nothing in the window re-ran the evaluation or changed a published number.

### Screenshots

Captured from the console against a real replay store (`python -m scripts.demo.e2e --db ./demo.db --promote`: 51 recorded cases, prices and volumes read from CoinGecko).

![Cases with outcomes settled from CoinGecko reads](docs/images/console-cases-replay.jpg)

![Market at decision: price and volume with sources and read times, regime chips, and the decision inputs](docs/images/console-market-and-inputs.jpg)

![Replay audit: 12 candidate rules excluded as future knowledge, 0 visible](docs/images/console-replay-audit.jpg)

---

## Repo layout

```
prior/
  core/        models, the visible_at time gate, condition logic
  store/       SQLite store with append-only triggers
  services/    checkback, settle, consolidate, evals
  adapters/    jupiter, custom, prices/coingecko
  sdk/         Prior client: local and hosted, queue, disk spill
  cli/         python -m prior.cli
  recall.py    recall as of a cutoff
  replay.py    deterministic replay and lookahead audit
console/       typed client for the dashboard
examples/      prior_local.py: record, recall, then fail an audit on purpose
docs/          technical spec and brand assets
tests/         leak, append-only, replay, check-back, consolidation, eval
prior/checklist/  frozen checklist, formerly tracemind
```

---


## Tests

```bash
pip install -e ".[dev]"
python -m pytest -q
```

The `dev` extra carries `httpx2`, which `fastapi.testclient` needs at import time: `prior.mcp.tests.test_api_parity` fails at import on a clean `pip install -e .` without it.

What the important ones prove:

| Test | Proves |
|---|---|
| Leak sweep | Across 50 random cutoffs, no read returns anything from after the cutoff |
| Replay | 100 replays match their stored recall exactly, and a seeded future rule fails the audit |
| Append-only | `UPDATE` and `DELETE` are refused, including replace |
| Skip check-back | A skip gets check-backs and can settle as `dump_avoided` or `runner_missed` |
| Too-cautious | A skip rule that misses runners gets a looser proposal |
| Missing facts | A rule needing a fact the agent didn't have doesn't match, and nothing crashes |
| Non-blocking SDK | With the store down, `record` returns in under 50 ms and the Case lands later |

---

## FAQ

**Is this a trading bot?**
No. Prior is memory for a trading bot. Your agent makes the calls. Prior remembers them, checks how they went and tells the agent what it has learned.

**Does it predict prices?**
No. It learns from your agent's own track record, not from forecasting.

**Why record skips?**
Because most lessons hide there. A rule that skips everything looks safe until you count the runners it missed.

**Why not just use raw PnL?**
Raw PnL punishes the agent for market-wide moves it couldn't control. Prior scores against a benchmark so it learns from the agent's choices, not the market's mood.

**What does "time-honest" really mean?**
For any past decision you can prove which memory it used, and that all of it existed before the decision. Run `prior replay <case> --audit` and check.

**What changed in the strengthened build (13 Dec 2026)?**
- Attribution now grades decisions: `luck_flag` is computed from intent vs excess (good/bad decision × good/bad outcome) and `decision_quality` reflects it, so consolidation can down-weight lucky losses instead of treating every win as skill.
- The learning gate is tiered: a candidate failing only soft statistical reasons (interval, effective-n, holdout) surfaces as a **provisional** rule that advises `size_down` (0.5) rather than vanishing, with a 30-day review date and 90-day expiry. Validated rules still skip outright; blanket/evidence/text/FDR failures stay rejected. Prediction candidates whose skipped excess is identically zero are screened on a **Brier edge** (worse-than-coin calibration) instead of a constant.
- Candidate search is broader but guarded: facts present in ≥80% of the tuning book (not only fully-covered books), bool/regime facts (`regime_low_liquidity == true`) when they add a distinct majority set, and depth-2 conjunctions only when strictly purer than both parents and needed to clear the evidence floor — existing family counts on covered books are unchanged.
- Retrieval weights facts by loss-vs-win separation learned from the agent's own settled cases and decays old neighbours (30-day half-life); recall returns up to 12 neighbours with tier, regime tags, screen stats and evidence counts.
- Settlement honours the case's intent horizon, per-case skip thresholds (diagnostics or facts, spec defaults otherwise), keeps every horizon in `price_path`, and passes perp funding through.
- The store is thread-safe (one lock around reads/writes on the shared connection), stamps a deterministic `received_at` at record time, scopes subjects by agent, validates every rule condition at write, and the kill switch can **resume** a paused rule once its rolling edge turns passing again (`change="resumed"`). The local SDK `list_cases` accepts optional `limit`/`cursor` paging.

**Can a rule go live by itself?**
No. Consolidation only proposes. A person promotes, and any rule can be paused or revoked at any time.

**What happens if Prior is down?**
Your agent keeps trading. `record` spills to disk and retries, and `recall` returns an empty `degraded` result.

---

<p align="center">
  <a href="docs/PRIOR-TECHNICAL-SPEC.md">Read the full technical spec</a>
</p>

<p align="center"><sub>prior · the past is known, the future is open</sub></p>












