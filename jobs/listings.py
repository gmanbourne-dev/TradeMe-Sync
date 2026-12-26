"""
Shopify products -> our Trade Me listings (Buy Now only, multiple quantity).

Each run, for every selected product (LISTING_SKUS / LISTING_PRODUCT_IDS, or LISTING_ALL):
  - build the listing from Shopify using the rules files (listing_rules.py)
  - no listing yet ............ list it (photos uploaded first)
  - listing closed ............ relist it with today's details (new listing number)
    (every listing closes after listing_days at end_time, or early if it sells out)
  - live, details changed ..... edit it (price, quantity, text, shipping, photos)
  - stock 0 ................... withdraw it; relisted when stock comes back
  - no longer listable ........ withdraw it (inactive, excluded by a rule, removed
                                from LISTING_PRODUCT_IDS)

dry  = build every listing and ask Trade Me to validate it. Nothing is created,
       no photos are uploaded and the listings table is not touched.
live = does it for real, at most LISTING_MAX_WRITES Trade Me writes per run.
"""
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import requests

import config
import db
import listing_rules as rules
import shopify_client as shop
import trademe as tm

NAME = "listings"
MAGIC = ((b"\xff\xd8", "JPG"), (b"\x89PNG", "PNG"), (b"GIF8", "GIF"), (b"BM", "BMP"))


class Budget:
    def __init__(self, n):
        self.left = n

    def take(self):
        if self.left <= 0:
            return False
        self.left -= 1
        return True


def _utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


CLOSE_GRACE_MIN = 15      # Trade Me takes a few minutes to close a listing at its end time
RELIST_RETRY_HOURS = 3    # "not found" this soon after closing = not closed yet: retry


def _ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ended(row):
    return bool(row["end_time"]) and row["end_time"] <= _ago(CLOSE_GRACE_MIN)


def _fail_text(resp):
    return (resp.get("Description") or json.dumps(resp))[:400]


# --------------------------------------------------------------------- photos
def _download(url):
    sep = "&" if "?" in url else "?"
    for extra in (f"width={config.LISTING_PHOTO_WIDTH}", f"width={config.LISTING_PHOTO_WIDTH}&format=jpg"):
        r = requests.get(f"{url}{sep}{extra}", timeout=60)
        r.raise_for_status()
        for magic, kind in MAGIC:
            if r.content.startswith(magic):
                return r.content, kind
    raise ValueError(f"photo isn't JPG/PNG/GIF: {url}")


def _photo_ids(b, row, log):
    """Reuse uploaded photos while the Shopify photos are unchanged; otherwise upload."""
    if row and row["photo_key"] == b.photo_key and row["photo_ids"]:
        return json.loads(row["photo_ids"])
    ids = []
    for url in b.photos:
        data, kind = _download(url)
        name = urlsplit(url).path.rsplit("/", 1)[-1] or f"{b.pid}.jpg"
        ids.append(tm.upload_photo(data, name, kind))
    if ids:
        log.info(f"  uploaded {len(ids)} photo(s)")
    return ids


# --------------------------------------------------------------------- actions
def _save(b, row, **kw):
    base = dict(product_id=b.pid, sku=b.sku, title=b.title, qty=b.qty,
                price=f"{b.price:.2f}" if b.price is not None else None, shipping=b.shipping)
    if row:
        base.update(listing_id=row["listing_id"], end_time=row["end_time"],
                    req_hash=row["req_hash"], photo_key=row["photo_key"], photo_ids=row["photo_ids"])
    base.update(kw)
    db.listing_save(**base)


def _publish(b, row, log, relist):
    """New listing, or relist of a closed one. Returns True on success."""
    photo_ids = _photo_ids(b, row, log)
    end = rules.end_time_utc(rules_cfg.L)
    req = rules.full_request(b, photo_ids, end)
    if relist:
        try:
            resp = tm.relist_with_edits(row["listing_id"], req)
        except tm.TradeMeError as e:
            if "not found" not in str(e).lower():
                raise
            # Just past its end time, Trade Me may not have closed it yet: try again
            # next run rather than flag it.
            if row["end_time"] and row["end_time"] > _ago(RELIST_RETRY_HOURS * 60):
                _save(b, row, status="closed", photo_key=b.photo_key, photo_ids=json.dumps(photo_ids),
                      message=f"listing {row['listing_id']} not closed on Trade Me yet, relist next run")
                log.info(f"  listing {row['listing_id']} not closed on Trade Me yet, will relist next run")
                return None
            # Never list as new automatically: if the old listing is somehow still
            # live that would make a duplicate. "List as new" on the dashboard clears it.
            _save(b, row, status="error", photo_key=b.photo_key, photo_ids=json.dumps(photo_ids),
                  message=f"listing {row['listing_id']} can't be relisted (not found). "
                          "Check it has closed on Trade Me, then use 'List as new'.")
            log.error(f"  listing {row['listing_id']} can't be relisted (not found), needs 'List as new'")
            return False
    else:
        resp = tm.list_item(req)
    if not resp.get("Success"):
        _save(b, row, status="error", message=f"Trade Me refused: {_fail_text(resp)}",
              photo_key=b.photo_key, photo_ids=json.dumps(photo_ids))
        log.error(f"  Trade Me refused: {_fail_text(resp)}")
        return False
    lid = resp["ListingId"]
    _save(b, row, listing_id=lid, status="live", end_time=end, req_hash=b.req_hash,
          photo_key=b.photo_key, photo_ids=json.dumps(photo_ids), message=resp.get("Description") or "")
    log.info(f"  {'RELISTED' if relist else 'LISTED'} as {lid}, closes {end} UTC")
    return True


def _edit(b, row, log):
    photo_ids = _photo_ids(b, row, log)
    req = rules.full_request(b, photo_ids, row["end_time"])
    resp = tm.edit_item(row["listing_id"], req)
    if resp.get("Success"):
        _save(b, row, status="live", req_hash=b.req_hash, photo_key=b.photo_key,
              photo_ids=json.dumps(photo_ids), message="edited")
        log.info(f"  EDITED {row['listing_id']}")
        return True
    text = _fail_text(resp)
    # Sold out or ended earlier than we expected: it's closed, relist next run.
    if any(w in text.lower() for w in ("closed", "not live", "only live", "expired", "could not find")):
        _save(b, row, status="closed", message=f"closed early: {text}")
        log.info(f"  listing {row['listing_id']} has closed ({text}), will relist")
    else:
        _save(b, row, status="live", message=f"edit refused: {text}")
        log.error(f"  edit refused: {text}")
    return False


def _withdraw(row, reason, new_status, log, b=None):
    resp = tm.withdraw(row["listing_id"], config.LISTING_WITHDRAW_REASON)
    text = _fail_text(resp)
    if resp.get("Success") or "could not find" in text.lower():
        kw = dict(status=new_status, message=reason)
        if b:
            _save(b, row, **kw)
        else:
            db.listing_save(product_id=row["product_id"], **kw)
        log.info(f"  WITHDRAWN {row['listing_id']} ({reason})")
        return True
    log.error(f"  withdraw refused: {text}")
    return False


# ------------------------------------------------------------------------ run
rules_cfg = None


def _select(log):
    if config.LISTING_SKUS or config.LISTING_PRODUCT_IDS:
        products = []
        if config.LISTING_SKUS:
            products, missing = shop.products_by_skus(config.LISTING_SKUS)
            log.info(f"{len(config.LISTING_SKUS)} SKU(s) selected in LISTING_SKUS")
            for sku in missing:
                log.warn(f"SKU {sku}: not found in Shopify")
        if config.LISTING_PRODUCT_IDS:
            log.info(f"{len(config.LISTING_PRODUCT_IDS)} product ID(s) selected in LISTING_PRODUCT_IDS")
            have = {str(p["legacyResourceId"]) for p in products}
            products += [p for p in shop.products_by_ids(config.LISTING_PRODUCT_IDS)
                         if str(p["legacyResourceId"]) not in have]
        return products
    if config.LISTING_ALL:
        log.info("LISTING_ALL: every active product")
        return shop.products("status:active", log=log)
    return None


def run(log):
    global rules_cfg
    mode = config.LISTING_MODE
    rules_cfg = rules.Rules()
    log.info(f"Trade Me calls in the last hour: {tm.calls_last_hour()} of {config.TM_CALLS_PER_HOUR}")
    log.info(f"Trade Me {config.TM_ENV}, mode {mode.upper()}, max {config.LISTING_MAX_WRITES} writes, "
             f"{config.LISTING_PAYMENT_METHODS} payment, "
             f"{rules_cfg.L.get('listing_days')} days closing {rules_cfg.L.get('end_time')}")
    log.info(f"{len(rules_cfg.categories)} SKU categories loaded from trademe_categories.csv")

    products = _select(log)
    if products is None:
        return "No products selected (set LISTING_SKUS, LISTING_PRODUCT_IDS or LISTING_ALL=true)"
    log.info(f"{len(products)} product(s) read from Shopify")

    budget = Budget(config.LISTING_MAX_WRITES)
    rule_skips = {}
    n = {"listed": 0, "relisted": 0, "edited": 0, "withdrawn": 0, "valid": 0,
         "unchanged": 0, "skipped": 0, "no_stock": 0, "errors": 0, "waiting": 0}

    state = {"quota": None}

    def call(fn, *args, **kw):
        """Run a Trade Me call; on quota, note it and return None (the run then winds down)."""
        try:
            return fn(*args, **kw)
        except tm.QuotaReached as e:
            if not state["quota"]:
                state["quota"] = str(e)
                log.warn(f"Stopping Trade Me changes for this run: {e}")
            return None

    for p in products:
        if state["quota"]:
            n["waiting"] += 1
            continue
        b = rules.build(p, rules_cfg)
        label = f"{b.pid} {b.sku or '(no SKU)'} '{b.title[:60]}'"
        for w in b.warnings:
            log.warn(f"{label}: {w}")
        row = db.listing_get(b.pid) if mode == "live" else None
        live = bool(row and row["listing_id"] and row["status"] == "live")

        if b.skip:
            n["skipped"] += 1
            if b.skip.startswith("rule:"):          # excluded on purpose: counted, not listed one by one
                rule_skips[b.skip] = rule_skips.get(b.skip, 0) + 1
            else:                                   # something to fix in Shopify: list it
                log.info(f"{label}: SKIP {b.skip}")
            if live and mode == "live":
                if budget.take():
                    n["withdrawn"] += call(_withdraw, row, f"not listable: {b.skip}", "removed", log) or 0
                else:
                    n["waiting"] += 1
            continue

        # ------------------------------------------------------------- dry
        if mode != "live":
            if b.qty <= 0:
                n["no_stock"] += 1
                log.info(f"{label}: stock 0, would not list")
                continue
            if not budget.take():
                n["waiting"] += 1
                continue
            req = rules.full_request(b, [], rules.end_time_utc(rules_cfg.L))
            resp = call(tm.validate_listing, req)
            if resp is None:
                n["waiting"] += 1
                continue
            if resp.get("Success"):
                n["valid"] += 1
                log.info(f"{label}: VALID ${b.price:.2f} x{b.qty}, cat {req['Category']}, "
                         f"{b.shipping}, {len(b.photos)} photo(s)")
            else:
                n["errors"] += 1
                log.error(f"{label}: Trade Me would refuse: {_fail_text(resp)}")
            log.info("  request:\n" + db.dumps(req))
            continue

        # ------------------------------------------------------------ live
        if live and _ended(row):
            _save(b, row, status="closed", message="closed at end time")
            row, live = db.listing_get(b.pid), False

        if b.qty <= 0:
            if live:
                if budget.take():
                    n["withdrawn"] += call(_withdraw, row, "stock 0", "out_of_stock", log, b) or 0
                else:
                    n["waiting"] += 1
            else:
                n["no_stock"] += 1
                if not row or row["status"] != "out_of_stock":
                    _save(b, row, status="out_of_stock", message="stock 0")
            continue

        if live and row["req_hash"] == b.req_hash and row["qty"] == b.qty \
                and row["photo_key"] == b.photo_key:
            n["unchanged"] += 1
            continue

        if not budget.take():
            n["waiting"] += 1
            continue
        log.info(f"{label}: ${b.price:.2f} x{b.qty}, {b.shipping}")
        try:
            if live:
                n["edited"] += _edit(b, row, log)
            elif row and row["listing_id"]:
                ok = _publish(b, row, log, relist=True)
                n["relisted" if ok else "waiting" if ok is None else "errors"] += 1
            else:
                ok = _publish(b, row, log, relist=False)
                n["listed" if ok else "errors"] += 1
        except tm.QuotaReached as e:
            if not state["quota"]:
                state["quota"] = str(e)
                log.warn(f"Stopping Trade Me changes for this run: {e}")
            n["waiting"] += 1
            continue
        except (tm.TradeMeError, requests.RequestException, ValueError) as e:
            n["errors"] += 1
            # A live listing stays "live" (only the message changes) so it is never relisted twice.
            _save(b, row, status="live" if live else "error", message=f"error: {e}"[:500])
            log.error(f"  {type(e).__name__}: {e}")

    # Live listings for products that were not read at all this run
    # (removed from LISTING_PRODUCT_IDS, deleted, or no longer active).
    if mode == "live":
        read = {str(p["legacyResourceId"]) for p in products}
        gone = [r for r in db.listings_with_status("live") if r["product_id"] not in read]
        live_total = len(db.listings_with_status("live"))
        if gone and len(gone) > max(5, live_total // 5):
            log.warn(f"{len(gone)} of {live_total} live listings have no product this run. "
                     "That looks like a selection or Shopify problem, so none were withdrawn.")
        else:
            for r in gone:
                if state["quota"] or not budget.take():
                    n["waiting"] += 1
                    continue
                log.info(f"{r['product_id']} '{(r['title'] or '')[:60]}': no longer selected")
                n["withdrawn"] += call(_withdraw, r, "no longer selected", "removed", log) or 0

    for reason, count in sorted(rule_skips.items(), key=lambda kv: -kv[1]):
        log.info(f"{count} skipped by {reason}")
    if n["waiting"]:
        why = "Trade Me hourly quota" if state["quota"] else f"write limit {config.LISTING_MAX_WRITES}"
        log.info(f"{n['waiting']} waiting for the next run ({why})")
    if mode != "live":
        return (f"{len(products)} products: {n['valid']} valid, {n['errors']} refused, "
                f"{n['skipped']} skipped, {n['no_stock']} no stock, {n['waiting']} not checked yet [dry run]")
    return (f"{len(products)} products: {n['listed']} listed, {n['relisted']} relisted, {n['edited']} edited, "
            f"{n['withdrawn']} withdrawn, {n['unchanged']} unchanged, {n['skipped']} skipped, "
            f"{n['no_stock']} no stock, {n['errors']} error(s), {n['waiting']} waiting")
