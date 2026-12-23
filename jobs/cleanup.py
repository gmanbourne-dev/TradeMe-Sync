"""
One-off: withdraw every current Trade Me listing that TradeMe Sync did NOT create
(e.g. listings left behind by Omnivore / Trade Runner). Manual only, never scheduled.

dry  = list what would be withdrawn (count + first 50); changes nothing.
live = withdraw them, at most CLEANUP_MAX per run (run again for the rest).
Listings TradeMe Sync created (in the listings table) are never touched.
"""
import time

import config
import db
import trademe as tm

NAME = "cleanup"


def _current_listings(log):
    items, page = [], 1
    while True:
        d = tm.get("MyTradeMe/SellingItems/All.json", {"page": page, "rows": 500})
        batch = d.get("List") or []
        items += batch
        log.info(f"  page {page}: {len(batch)} listing(s), {d.get('TotalCount')} in total")
        if not batch or len(items) >= int(d.get("TotalCount") or 0):
            return items
        page += 1


def run(log):
    mode = config.CLEANUP_MODE
    log.info(f"Trade Me {config.TM_ENV}, mode {mode.upper()}, max {config.CLEANUP_MAX} withdrawals, "
             f"{config.CLEANUP_PAUSE_SECONDS:g} s apart")
    items = _current_listings(log)
    ours = {str(r["listing_id"]) for r in db.all_listing_ids()}
    targets = [i for i in items if str(i.get("ListingId")) not in ours]
    log.info(f"{len(items)} current listing(s): {len(items) - len(targets)} made by TradeMe Sync (kept), "
             f"{len(targets)} not made by it")
    if mode != "live":
        for i in targets[:50]:
            log.info(f"  would withdraw {i.get('ListingId')} '{(i.get('Title') or '')[:70]}'")
        if len(targets) > 50:
            log.info(f"  ... and {len(targets) - 50} more")
        return f"{len(targets)} would be withdrawn, {len(items) - len(targets)} kept [dry run]"

    done = failed = 0
    for n_, i in enumerate(targets[:config.CLEANUP_MAX]):
        if n_ and config.CLEANUP_PAUSE_SECONDS:
            time.sleep(config.CLEANUP_PAUSE_SECONDS)   # keep Trade Me's emails to us at a safe rate
        lid = i.get("ListingId")
        try:
            resp = tm.withdraw(lid, "No longer available")
        except tm.QuotaReached as e:
            log.warn(f"Stopped: {e}")
            break
        except tm.TradeMeError as e:
            failed += 1
            log.error(f"  {lid}: {e}")
            continue
        if resp.get("Success"):
            done += 1
            log.info(f"  WITHDRAWN {lid} '{(i.get('Title') or '')[:70]}'")
        else:
            failed += 1
            log.error(f"  {lid}: refused: {resp.get('Description')}")
    left = len(targets) - done - failed
    return f"{done} withdrawn, {failed} refused, {left} left for the next run, {len(items) - len(targets)} kept"
