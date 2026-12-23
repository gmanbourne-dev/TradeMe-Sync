"""
Trade Me sales -> Shopify orders.

For each sold item in the window (ORDER_SOLD_FILTER):
  - skip if already handled (local database, then a Shopify tag check)
  - skip if paid with a method we don't import (ORDER_PAYMENT_METHODS)
  - find the SKU (listing SKU field, else "Testntools <SKU>" in subtitle/title)
  - match it to exactly one Shopify variant
  - build the order: Trade Me prices incl. GST, 15% GST tax lines,
    shipping line, paid transaction, tags, no customer emails
  - dry mode: log the order only; live mode: create it
"""
import re
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

import config
import db
import shopify_client as shop
import trademe as tm

NAME = "order_sync"
START_KEY = "order_start"   # sales before this (first run) are ignored
SKU_IN_TEXT = re.compile(r"Testntools\s+(\S+)", re.I)
CENT = Decimal("0.01")


def money(x):
    return Decimal(str(x or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def gst_of(incl):
    rate = Decimal(str(config.GST_RATE))
    return (incl * rate / (1 + rate)).quantize(CENT, rounding=ROUND_HALF_UP)


def find_sku(item):
    if (item.get("SKU") or "").strip():
        return item["SKU"].strip(), "listing SKU"
    for field in ("Subtitle", "Title"):
        m = SKU_IN_TEXT.search(item.get(field) or "")
        if m:
            return m.group(1), f"{field.lower()} text"
    return None, None


def _money_set(amount):
    return {"shopMoney": {"amount": str(amount), "currencyCode": "NZD"}}


def _gst_line(amount):
    return [{"title": "GST", "rate": config.GST_RATE, "priceSet": _money_set(gst_of(amount))}]


def build_order(item, variant):
    qty = int(item.get("QuantitySold") or 1)
    unit = money(item.get("Price") or item.get("SalePrice"))
    lines_total = unit * qty
    ship = money(item.get("TotalShippingPrice") or item.get("ShippingPrice"))
    total = lines_total + ship
    addr = item.get("DeliveryAddress") or {}
    buyer = item.get("Buyer") or {}
    full_name = (addr.get("Name") or f'{buyer.get("FirstName") or ""} {buyer.get("LastName") or ""}'.strip()
                 or buyer.get("Nickname") or "").strip()
    first, _, last = full_name.partition(" ")
    pay = tm.PAYMENT_METHODS.get(item.get("PaymentMethod"), str(item.get("PaymentMethod")))
    paid = pay in ("Ping", "Afterpay", "CreditCard") and not item.get("IsPaymentPending", False)
    pid = item.get("PurchaseId")

    address = {
        "firstName": first or None, "lastName": last or None,
        "address1": addr.get("Address1"), "address2": addr.get("Address2") or addr.get("Suburb"),
        "city": addr.get("City"), "zip": addr.get("Postcode"),
        "countryCode": "NZ", "phone": addr.get("PhoneNumber"),
    }
    order = {
        "currency": "NZD",
        "taxesIncluded": True,
        "test": config.ORDER_TEST_FLAG,
        "financialStatus": "PAID" if paid else "PENDING",
        "sourceName": "trademe",
        "sourceIdentifier": str(pid),
        "tags": [config.ORDER_TAG, shop.purchase_tag(pid)],
        "note": (f"{config.ORDER_NOTE_PREFIX}\n" if config.ORDER_NOTE_PREFIX else "") + (f"Trade Me listing #{item.get('ListingId')}, purchase {pid}, "
                 f"buyer {buyer.get('Nickname') or '?'}, paid by {pay}"
                 + (f"\nMessage from buyer: {item['MessageFromBuyer']}" if item.get("MessageFromBuyer") else "")),
        "customAttributes": [
            {"key": "Trade Me listing", "value": str(item.get("ListingId"))},
            {"key": "Trade Me purchase", "value": str(pid)},
            {"key": "Trade Me buyer", "value": str(buyer.get("Nickname") or "")},
        ],
        "lineItems": [{
            "variantId": variant["id"],
            "quantity": qty,
            "requiresShipping": True,
            "priceSet": _money_set(unit),
            "taxLines": _gst_line(lines_total),
        }],
        "shippingLines": [{
            "title": re.sub(r"^\$[\d,.]+\s*", "", item.get("SelectedShipping") or "") or "Trade Me shipping",
            "code": "trademe",
            "source": "trademe",
            "priceSet": _money_set(ship),
            "taxLines": _gst_line(ship),
        }],
    }
    weight = ((variant.get("inventoryItem") or {}).get("measurement") or {}).get("weight")
    if weight and weight.get("value"):
        order["lineItems"][0]["weight"] = {"value": weight["value"], "unit": weight["unit"]}
    if buyer.get("Email"):
        order["email"] = buyer["Email"]
    if addr.get("PhoneNumber"):
        order["phone"] = addr["PhoneNumber"]
    if addr.get("Address1"):
        order["shippingAddress"] = address
        order["billingAddress"] = address
    if paid:
        order["transactions"] = [{"kind": "SALE", "status": "SUCCESS",
                                  "gateway": config.ORDER_PAYMENT_GATEWAY, "amountSet": _money_set(total)}]
    return order, total, pay


def run(log):
    mode = config.ORDER_SYNC_MODE
    log.info(f"Trade Me {config.TM_ENV}, sold filter {config.ORDER_SOLD_FILTER}, mode {mode.upper()}, "
             f"payment methods {','.join(config.ORDER_PAYMENT_METHODS)}")
    start = db.get_setting(START_KEY)
    if not start:
        start = db.now()
        db.set_setting(START_KEY, start)
        log.info(f"First run: only sales after {start} will be imported "
                 "(earlier ones were handled before TradeMe Sync)")
    start_ms = datetime.fromisoformat(start).timestamp() * 1000
    items = tm.sold_items(config.ORDER_SOLD_FILTER)
    log.info(f"{len(items)} sold item(s) returned, importing sales after {start}")
    created = skipped = errors = seen = 0
    before = 0

    for item in items:
        pid = item.get("PurchaseId")
        label = f"purchase {pid} / listing {item.get('ListingId')} '{item.get('Title')}'"
        m = re.search(r"/Date\((\d+)", str(item.get("SoldDate") or ""))
        if m and int(m.group(1)) < start_ms:
            before += 1
            continue
        prev = db.order_get(pid)
        if prev and prev["status"] in ("created", "skipped"):
            seen += 1
            continue

        pay = tm.PAYMENT_METHODS.get(item.get("PaymentMethod"), str(item.get("PaymentMethod")))
        base = dict(purchase_id=pid, listing_id=item.get("ListingId"), title=item.get("Title"),
                    qty=item.get("QuantitySold"), payment=pay,
                    buyer=(item.get("Buyer") or {}).get("Nickname"), sold_date=item.get("SoldDate"))

        addr = item.get("DeliveryAddress") or {}
        log.info(f"{label}: paid by {pay}, qty {item.get('QuantitySold')}, "
                 f"price {item.get('Price')}, shipping {item.get('TotalShippingPrice')} "
                 f"({item.get('SelectedShipping')}), total {item.get('TotalSalePrice')}\n"
                 f"    buyer {(item.get('Buyer') or {}).get('Nickname')}, "
                 f"email {(item.get('Buyer') or {}).get('Email') or '(none)'}, "
                 f"phone {addr.get('PhoneNumber') or '(none)'}\n"
                 f"    address {', '.join(v for v in (addr.get('Name'), addr.get('Address1'), addr.get('Address2'), addr.get('Suburb'), addr.get('City'), addr.get('Postcode')) if v) or '(none)'}\n"
                 f"    message from buyer: {item.get('MessageFromBuyer') or '(none)'}")
        if mode != "live":
            log.info("RAW Trade Me sold item:\n" + db.dumps(item))

        if pay not in config.ORDER_PAYMENT_METHODS:
            # Not paid yet (or paid another way) - leave it, re-check next run.
            log.info(f"{label}: payment '{pay}' not imported yet, will re-check")
            continue

        sku, sku_src = find_sku(item)
        if not sku:
            log.warn(f"{label}: no SKU on listing")
            errors += 1
            if mode == "live":
                db.order_save(**base, status="error", message="No SKU on listing")
            continue

        if shop.configured():
            variant, note = shop.variant_by_sku(sku)
        elif mode != "live":
            variant, note = {"id": "(Shopify not set up yet)", "product": {"title": "?"}}, "ok"
            log.warn(f"{label}: Shopify not set up in .env - SKU {sku} not checked")
        else:
            raise shop.ShopifyError("Shopify settings missing from .env - can't run in live mode")
        if not variant:
            log.warn(f"{label}: SKU {sku} - {note}")
            errors += 1
            if mode == "live":
                db.order_save(**base, sku=sku, status="error", message=f"SKU {sku}: {note}")
            continue

        order, total, _ = build_order(item, variant)
        tm_total = money(item.get("TotalSalePrice"))
        if tm_total and tm_total != total:
            log.warn(f"{label}: our total {total} != Trade Me TotalSalePrice {tm_total}")
        if not item.get("DeliveryAddress"):
            log.warn(f"{label}: no delivery address (pick-up?)")
        if not (item.get("Buyer") or {}).get("Email"):
            log.info(f"{label}: no buyer email from Trade Me - Shopify can't send the shipping email")

        log.info(f"{label}: SKU {sku} (from {sku_src}) -> {variant['product']['title']} "
                 f"x{order['lineItems'][0]['quantity']}, total ${total}, {order['financialStatus']}")

        if mode != "live":
            log.info("DRY RUN order:\n" + db.dumps(order))
            continue

        existing = shop.existing_order(pid)
        if existing:
            log.info(f"{label}: already in Shopify as {existing['name']}, recording it")
            db.order_save(**base, sku=sku, total=str(total), status="created",
                          shopify_order=existing["name"], shopify_id=existing["id"], message="found existing")
            skipped += 1
            continue
        try:
            o = shop.create_order(order)
            db.order_save(**base, sku=sku, total=str(total), status="created",
                          shopify_order=o["name"], shopify_id=o["id"], message="")
            log.info(f"{label}: CREATED Shopify order {o['name']}")
            created += 1
        except shop.ShopifyError as e:
            db.order_save(**base, sku=sku, total=str(total), status="error", message=str(e)[:500])
            log.error(f"{label}: Shopify refused: {e}")
            errors += 1

    if before:
        log.info(f"{before} sale(s) from before {start} ignored")
    return (f"{len(items)} sold, {created} created, {skipped} already in Shopify, "
            f"{errors} problem(s), {seen} done earlier" + ("" if mode == "live" else " [dry run]"))
