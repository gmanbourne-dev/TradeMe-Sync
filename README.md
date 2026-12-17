# TradeMe Sync

Internal Testntools tool, running in Docker on ZimaOS (port **8300**).

| Job | What it does | Default |
|---|---|---|
| `order_sync` | Reads Trade Me sold items and creates matching **Shopify orders** (SKU match, Trade Me prices incl. GST, 15% GST lines, shipping line, paid via Ping, tags `TradeMe` + `TM<purchaseId>`, no customer emails, stock decremented). | every 10 min |
| `feedback` | When a buyer leaves us **positive** feedback, places our standard positive feedback on them. Neutral/negative are left for manual handling. Only feedback received after first switch-on. | every 10 min |

Both jobs start in **dry** mode: they read and log what they *would* do and write nothing.
Switch to `live` in the .env file one job at a time, after checking the dry-run logs.

## Dashboard (http://zimaos:8300)

- Job cards: mode, last result, next run, **Run now**
- Recent runs, each with its full log
- Trade Me sales and what happened to each (with links to Shopify), **Retry** on errors
- Buyer feedback and our replies
- **Connection check**: tests the Trade Me and Shopify credentials (read-only)

## Files on ZimaOS

```
/DATA/AppData/testntools-shopify-sync/
  testntools-shopify-sync.env   # secrets + settings (see .env.example), chmod 600
  data/tm_sync.db               # SQLite state: runs, orders, feedback (survives updates)
  docker-compose.yml            # copy of the one in this repo
```

## Deploy / update

Every push to `main` builds `ghcr.io/gmanbourne-dev/trademe-sync:latest` (GitHub Actions).

```
cd /DATA/AppData/testntools-shopify-sync
docker compose pull && docker compose up -d
```

First time only: `docker login ghcr.io -u gmanbourne-dev` with a classic PAT that has `read:packages`
(same as Silent Order).

## Safety

- One gunicorn worker, so the scheduler exists once. Overlapping runs of a job are skipped.
- Duplicate orders prevented by the local database **and** a Shopify tag check (`TM<purchaseId>`).
- Sandbox orders are created as Shopify **test** orders (`ORDER_TEST_FLAG=true`).
- Purchases whose payment method isn't in `ORDER_PAYMENT_METHODS` are left and re-checked next run.
- Anything that can't be matched (no SKU, SKU not in Shopify) is logged as an error, not guessed.
