"""
Shopify fulfilments -> Trade Me shipping updates.

For every Trade Me sale this app created a Shopify order for (orders table):
  - not fulfilled yet in Shopify ...... wait, check again next run
  - fulfilled WITH tracking ........... register the courier parcel on Trade Me
                                        (tracking shows on the sale) + status GoodsShipped
  - fulfilled without tracking ........ status GoodsShipped only
  - order cancelled in Shopify ........ nothing sent, recorded so it isn't checked again

dry  = log what would be sent; nothing sent, nothing recorded.
live = send it. Each sale is handled once.
"""
import config
import db
import shopify_client as shop
import trademe as tm

NAME = "tracking"


def _fail(resp):
    return (resp.get("Description") or str(resp))[:300]


def run(log):
    mode = config.TRACKING_MODE
    rows = db.orders_awaiting_shipment()
    log.info(f"Trade Me {config.TM_ENV}, mode {mode.upper()}, {len(rows)} sale(s) not marked shipped yet")
    if not rows:
        return "nothing waiting"
    orders = shop.order_fulfilments([r["shopify_id"] for r in rows])
    sent = waiting = errors = 0

    for r in rows:
        pid = r["purchase_id"]
        o = orders.get(r["shopify_id"])
        label = f"purchase {pid} ({r['shopify_order']}, {r['sku']})"
        if not o:
            log.warn(f"{label}: Shopify order not found")
            continue
        if o.get("cancelledAt"):
            log.info(f"{label}: cancelled in Shopify, nothing to send")
            if mode == "live":
                db.order_ship_save(pid, "cancelled", None, "order cancelled in Shopify")
            continue
        done = [f for f in o["fulfillments"] if f["status"] == "SUCCESS"]
        if not done:
            waiting += 1
            continue

        tracks = [(t.get("company") or "", t.get("number") or "")
                  for f in done for t in (f.get("trackingInfo") or []) if t.get("number")]
        if tracks:
            company, number = tracks[0]
            courier = config.TRACKING_COURIERS.get(company, company) or "Other"
            what = f"{courier} {number}"
            log.info(f"{label}: fulfilled, tracking {what}" + (f" (Shopify: {company})" if courier != company else ""))
        else:
            courier = number = None
            what = "no tracking"
            log.info(f"{label}: fulfilled without tracking")
        if len(tracks) > 1:
            log.warn(f"{label}: {len(tracks)} tracking numbers in Shopify, sending the first only")

        if mode != "live":
            continue
        problems = []
        if number:
            resp = tm.add_tracking([pid], courier, number)
            if not resp.get("Success") and "already" not in _fail(resp).lower():
                problems.append(f"tracking refused: {_fail(resp)}")
        resp = tm.set_sale_status(pid, "GoodsShipped")
        if not resp.get("Success"):
            problems.append(f"status refused: {_fail(resp)}")
        if problems:
            errors += 1
            db.order_ship_save(pid, "error", what, "; ".join(problems))
            log.error(f"{label}: " + "; ".join(problems))
        else:
            sent += 1
            db.order_ship_save(pid, "sent" if number else "no_tracking", what, "")
            log.info(f"{label}: SENT to Trade Me ({what}, Goods shipped)")

    return (f"{len(rows)} waiting: {sent} sent, {waiting} not fulfilled yet, {errors} error(s)"
            + ("" if mode == "live" else " [dry run]"))
