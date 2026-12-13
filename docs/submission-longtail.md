# CoinGecko Long Tail submission: Prior

**CoinGecko Long Tail hackathon · December 2026 · Solana consumer apps**

Prior is a memory layer for trading agents on Solana. An agent calls Prior before it decides and again after the trade lands. Prior remembers every call, goes back later to find out how it turned out, and turns repeated mistakes into rules it hands back at the next decision. It does that only with what was actually knowable at the time, and every market number in it was read from the CoinGecko API.

## Links

| What | Where |
|---|---|
| Live console (app) | https://prior-console.omotadetobiloba.workers.dev |
| Live API | https://prior-api.fly.dev (`/livez`, `/v1/health`) |
| Repository (engine, API, docs) | https://github.com/tobi-techy/PRIOR |
| Repository (console) | https://github.com/tobi-techy/Prior-Web |
| Demo video (3 min) | _recorded walkthrough, link on the submission entry_ |
| Run it in one command | `python -m scripts.demo.e2e --promote` |

## What problem this solves

A trading agent on Solana makes hundreds of decisions a day and learns from none of them:

- It forgets. Last week's rug looks brand new this week.
- It never learns from what it skipped. If it passed on a token that then ran, nobody tells it.
- Its "lessons" can't be trusted. A backtest that peeks at tomorrow's price looks brilliant and means nothing.

Prior closes that loop. It stores each decision as a **Case** with the facts the agent saw, the rules it was given, and a `known_at` time for every value. It settles the Case later, audits the replay for lookahead, and proposes rules that must be approved by a human before they can gate anything. CoinGecko supplies the market facts on both ends: the price, volume and history at the decision, and the price that settles the outcome.

## How the CoinGecko API is used

Every price, return, volume and market cap in Prior is read from CoinGecko. There is no synthetic feed, no cached fixture copied inside the code, and no fallback number: when a value was not read, the store and the UI say so instead of filling it in.

| CoinGecko endpoint | What Prior does with it | Where |
|---|---|---|
| `GET /coins/markets` | Builds the spot universe and market caps for the replay set; the market cap tier a rule gates on comes from here | `evals/build.py` |
| `GET /coins/{id}/market_chart/range` | Hourly buckets over the case window: price at the decision bucket, 1h / 24h / 7d returns, hourly volume, and the 7-day history point count | `evals/build.py`, `prior/core/regime.py` |
| `GET /onchain/simple/networks/{network}/token_price/{address}` | Spot price for a Solana mint, used to settle a case against the token that was actually traded | `prior/adapters/prices/coingecko.py` |
| `GET /onchain/networks/{network}/tokens/{address}/ohlcv/hour?aggregate=1&limit=6&before_timestamp=` | Six hourly candles ending strictly before a recorded decision, so a case replayed from history gets the price path that existed then and not one minute more | `prior/adapters/prices/coingecko.py` |
| Tier check on the key | The worker pings the key's tier at startup and refuses to run on a mismatched `COINGECKO_TIER` (`demo` by default, `pro` when the key answers as Pro) | `prior/services/worker.py` |

What that produces in the product:

- **Market at decision.** The case panel shows the facts the snapshot carried, each with the source it came from and the time it was read. On the demo store: price `$0.0091` from `coingecko market_chart/range hourly bucket at the decision`, 24h volume `$10,841,090.34` from `coingecko`. A fact the snapshot never carried is a dash with `not read`, never a guess.
- **Regime tags.** `drawdown_7d`, `volume_spike`, `thin_volume` are derived from the CoinGecko series and shown as chips on the case. Rules can gate on them.
- **Settlement.** A check-back re-reads the price at 1h, 6h, 24h and 7d and records an outcome version. P&L and "excess vs SOL" are computed from those reads.
- **Quote sanity gate** (new in this hackathon, PR #150): when an execution records a fill price that drifted more than 5% from the CoinGecko reference for the same case, Prior appends a warning to the case rather than rewriting the fill. The gate never fabricates a fill price.

Failure behaviour, in the open:

- No `COINGECKO_API_KEY`, or a key that refuses the tier: the spot arm records no case and writes `no_price_source`. It does not record a price it did not read.
- A symbol with no matching bucket, or an on-chain mint with no pool on CoinGecko: the fact is `missing`, the case still records, and the UI says `not read`.

Attribution: every screen that shows market data carries **Data by CoinGecko API** in the console footer, the docs carry the same line, and API responses name the source per fact (`coingecko`, `coingecko_onchain`) — see [coingecko.mdx](coingecko.mdx). Prior stores the facts it read and the times it read them; it does not mirror or redistribute CoinGecko's datasets.

## How Solana is used

Prior is built for Solana spot and prediction markets, not adapted to them afterwards.

- **The unit of identity is a Solana mint.** A case is keyed by `mint` plus venue, and CoinGecko on-chain calls take `network=solana` with that mint address. There is no symbol-based lookup that could resolve to the wrong token.
- **Swaps go through Jupiter, wrapped, never signed.** `prior/adapters/jupiter.py` wraps the caller's own swap function and records the quote, fill price, slippage, fees and the transaction signature. It never holds a private key and never signs: Prior advises, the agent stays in control.
- **Signatures are checked as base58.** An execution only stores a signature that matches the 87–88 character base58 shape (`prior/services/executions.py`); anything else is refused rather than stored as a tx id.
- **SOL is a first-class benchmark.** `sol_price_usd` and `sol_return_24h_pct` are recorded with every case, and outcomes are reported both in USD and as excess return versus SOL, so "it went up" is not confused with "it beat the market".
- **Prediction markets.** `prior/adapters/jupiter_predict.py` reads Jupiter Predict markets and their resolutions and scores them with a Brier score, alongside the spot arm.
- **Regime tags are Solana-market regimes.** Thin pools, volume spikes and 7-day drawdowns are read from the token's own on-chain and CoinGecko series, so a rule can say "skip a thin pool" and mean it.

## What was built since 1 December 2026

Prior existed before this hackathon. These are the changes made inside the submission window, each reviewed and merged as its own pull request:

| Date | Change | PR |
|---|---|---|
| 13 Dec | Secret hygiene: no environment file, key or dump is committable; `.gitignore` covers `.env*` with `.env.example` allowed | Prior-Web #30 |
| 13 Dec | **Market at decision**: the API now serves the snapshot's market facts (price, liquidity, volume, pool age, buys/sells, regime tags) per case, each with its source and `known_at`; the console renders the block with regime chips and dashes instead of guesses | PRIOR #148, Prior-Web #31 |
| 13 Dec | **Demo path**: a documented, scripted replay demo (`scripts/demo/e2e.py`) that seeds recorded CoinGecko cases, records one clearly-labelled synthetic skip on a real recorded price path, settles it, and prints every value it read with its source; plus a docs page and end-to-end test | PRIOR #149 |
| 13 Dec | **Quote sanity gate**: an execution whose fill price drifted more than 5% from the CoinGecko reference appends a warning to the case (8 new tests) | PRIOR #150 |
| 14 Dec | **Hosted and CoinGecko docs**: status page updated to the live hosts, a new CoinGecko page with the endpoint table and failure modes, and stale "the hosted API isn't live yet" passages corrected across the docs | PRIOR #151 |
| 14 Dec | **Submission pack**: this document, the README sections the judges ask for, `.env.example` with every variable and no values, and screenshots from a real replay store | this PR |

Nothing in the window re-ran the evaluation, changed the promotion threshold, or altered a published number.

## Setup (from a clean machine to a working case)

```bash
git clone https://github.com/tobi-techy/PRIOR && cd PRIOR
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"            # or: pip install prior-sdk

cp .env.example .env               # then fill in COINGECKO_API_KEY
set -a && . ./.env && set +a

python -m scripts.demo.e2e --promote   # the whole loop, no API key needed: it replays recorded reads
```

To run the hosted surface locally instead:

```bash
python -m prior.api --db ./prior.db --port 8000      # REST API + /mcp
python -m prior.cli keys create --db ./prior.db --name demo --scopes record,recall,read --env test
```

Every variable the repo reads is listed, documented and empty in [`.env.example`](../.env.example). The file carries no values, so a clone cannot leak a key; the CoinGecko key stays in the environment of whoever runs the worker.

## Screenshots

Taken from a local console against a real replay store built by `python -m scripts.demo.e2e --db ./demo.db --promote` (51 recorded cases, prices and volumes read from CoinGecko, no sample fixtures). The console is the live one; the store is local, so the badge reads `Live` with no worker heartbeat.

**Cases, with outcomes settled from CoinGecko reads**

![Cases list with settled outcomes](images/console-cases-replay.jpg)

**Market at decision and what Prior looked at** — price `$0.0091` and 24h volume `$10.84M` with their CoinGecko sources and read times, regime chips `drawdown_7d` / `volume_spike`, and the decision inputs the agent was given.

![Market at decision and the decision inputs](images/console-market-and-inputs.jpg)

**Replay audit** — the same case replayed at its cutoff: 12 candidate rules excluded as future knowledge, 0 visible, and the market block underneath. This is the guarantee that makes the memory worth having.

![Replay audit excluding future rules](images/console-replay-audit.jpg)

## Three-minute demo script

1. **0:00–0:25** — what Prior is, one sentence, and the live console URL.
2. **0:25–1:00** — Cases list: 51 cases, 0 needing review, net realised P&L, each outcome settled from a CoinGecko read.
3. **1:00–1:45** — open a case: market at decision with sources and read times, regime chips, decision inputs, why the agent decided.
4. **1:45–2:20** — replay audit: the future rules excluded, the cutoff, the fact that the same inputs produce the same answer.
5. **2:20–2:45** — `python -m scripts.demo.e2e --promote` in a terminal: every value printed with its CoinGecko source, ending in a recall that shows the rule firing after promotion.
6. **2:45–3:00** — where CoinGecko is used (the endpoint table above) and the "Data by CoinGecko API" attribution.

## Limitations, stated plainly

- Prior advises; it never signs, holds a key or places a trade.
- The walk-forward eval published in the README does not separate the memory arm from the baseline on this set. That result is reported as it is, not rounded up.
- The hosted console and API are a single-operator deployment without an uptime commitment.
- The demo store's P&L comes from replayed historical cases, not from live trading.
- Several market-block rows (pool liquidity, pool age, buys/sells) depend on on-chain fields the demo store never read, so they render as `not read`. That is the intended behaviour of the design, not a missing feature.

---

Data by CoinGecko API.
