# TradeMe Sync

Internal Testntools tool, running in Docker on ZimaOS (port **8300**).

| Job | What it does | Default |
|---|---|---|
| `listings` | Lists our Shopify products on Trade Me as **Buy Now only, multiple quantity** listings, using the rules in `rules/` (8% markup rounded to .90, brand, plain-text description, Trade Me category by Shopify SKU (`rules/trademe_categories.csv`, or a `custom.trademe_category` metafield), shipping options by supplier and weight band). Each listing runs `listing_days` and closes at `end_time` (2 days, 9pm), then is **relisted** with fresh details. Price/qty/text changes are **edited** onto live listings; stock 0 **withdraws** (relisted when stock returns). Products only listed once chosen in `LISTING_SKUS`, `LISTING_PRODUCT_IDS` or `LISTING_ALL=true`. Dry mode asks Trade Me to *validate* each listing. | every 30 min |
| `order_sync` | Reads Trade Me sold items and creates matching **Shopify orders** (SKU match, Trade Me prices incl. GST, 15% GST lines, shipping line, paid via Ping, tags `TradeMe` + `TM<purchaseId>`, no customer emails, stock decremented). | every 10 min |
| `tracking` | When a Trade Me order is **fulfilled in Shopify**, sends its tracking number to Trade Me as a courier parcel and marks the sale **Goods shipped** (no tracking: status only). Courier names can be mapped with `TRACKING_COURIERS`. Each sale once; failures show with **Resend**. | every 10 min |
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
  data/tm_sync.db               # SQLite state: runs, listings, orders, feedback (survives updates)
  data/rules/                   # optional: edited copies of tm_config.toml,
                                #   shipping_templates.csv or trademe_categories.csv
                                #   (override the copies built into the image)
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
- Listings: at most `LISTING_MAX_WRITES` Trade Me writes per run. A live listing is never
  relisted or listed again automatically if Trade Me can't find it (no duplicates): it shows
  as an error with a **List as new** button. If most live listings suddenly have no Shopify
  product in a run, nothing is withdrawn and a warning is logged.
- Anything that can't be matched (no SKU, SKU not in Shopify) is logged as an error, not guessed.
