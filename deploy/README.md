# Deploying Prior on Fly.io

One machine runs the API (with `/mcp`) and the worker side by side, sharing one SQLite file on a Fly volume. A Fly volume attaches to a single machine, so the two are not split into process groups.

## First deploy

```sh
fly auth login
fly launch --no-deploy --copy-config --name prior-api   # keep fly.toml as is
fly volumes create prior_data --size 1 --region lhr

fly secrets set \
  COINGECKO_API_KEY=... \
  COINGECKO_TIER=pro \
  PRIOR_BOOTSTRAP_ADMIN_KEY=pr_live_$(openssl rand -hex 24) \
  PRIOR_CONSOLE_ORIGIN=http://localhost:3000,https://prior-console.omotadetobiloba.workers.dev

fly deploy
```

Keep the bootstrap key somewhere safe: it is the first admin key, applied once to an empty store and ignored after that.

`fly.toml` already lists the deployed console (`https://prior-console.omotadetobiloba.workers.dev`) next to `http://localhost:3000`. A secret of the same name overrides `fly.toml`, so if you set `PRIOR_CONSOLE_ORIGIN` as a secret it must carry every origin the browser console is served from, or its preflight fails and the console shows nothing.

## Check it

```sh
curl https://prior-api.fly.dev/health
curl -H "Authorization: Bearer $PRIOR_BOOTSTRAP_ADMIN_KEY" https://prior-api.fly.dev/v1/keys
```

`/health` shows `last_checkback_at` and `last_distill_at` once the worker has run a pass.

## Issue agent keys

```sh
fly ssh console -C "prior keys create --db /data/prior.db --name 'Claude Desktop' --agent ag_demo --scopes record,recall,read --env live"
```

The token prints once. Point an MCP client at `https://prior-api.fly.dev/mcp` with `Authorization: Bearer <token>`.

## Settings

| Variable | Default | What it does |
| --- | --- | --- |
| `PRIOR_WORKER` | `1` | Run the worker next to the API. |
| `PRIOR_WORKER_LIVE` | `1` | Record a live demo tick each pass before settling (the two-arm loop). `0` settles check-backs only. |
| `PRIOR_WORKER_INTERVAL` | `60` | Seconds between check-back passes. |
| `PRIOR_DISTILL_INTERVAL` | `900` | Seconds between distillation passes. |
| `COINGECKO_TIER` | none | `demo` or `pro`, and it must match the key: `pro` sends it to `pro-api.coingecko.com` with `x-cg-pro-api-key`, `demo` to `api.coingecko.com` with `x-cg-demo-api-key`. There is no default and `fly.toml` does not set it, so the worker refuses to start until it is set. At start it pings both hosts once, prints the tier that answered, and exits with `COINGECKO_TIER=… is refused by CoinGecko with this key, which answers on …` when the two disagree. It is a secret, not an image setting: `fly secrets set COINGECKO_TIER=pro`. |
| `PRIOR_CONSOLE_ORIGIN` | `http://localhost:3000` | Comma-separated browser origins allowed to call the API; blanks are dropped and a trailing slash is ignored. |

The worker refuses to run without `COINGECKO_API_KEY` or without a `COINGECKO_TIER` its key answers on; the API keeps serving and the worker retries every 10 seconds. A live tick that could not price an arm prints its `tick_errors` to the log rather than passing silently.

## Auto deploy

`.github/workflows/deploy.yml` deploys after CI passes on `main`. It skips until a `FLY_API_TOKEN` repo secret exists (`fly tokens create deploy`).

## Backups

Not yet. Snapshot the volume with `fly volumes snapshots create` before risky changes. Litestream to R2 or S3 is the next step once a bucket exists.
