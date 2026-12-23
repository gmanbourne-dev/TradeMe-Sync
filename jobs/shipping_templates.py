"""
Shipping bands (Rules page) -> Trade Me structured Shipping Templates.

Trade Me search favours listings that use Shipping Templates (carrier, destination
and expected delivery time shown in search results). This job keeps one template
per supplier group and weight band, built from the shipping table, so the
dashboard stays the one place rates are edited.

  - courier bands only (up to [shipping_templates] max_kg, default 25 kg);
    heavier and pick-up-only bands keep the custom free-text shipping
  - every option uses the carrier set in tm_config.toml (default "Other")
  - "Express Auckland $9.90" -> product "Express ...", destination Auckland
  - Trade Me needs a Nationwide option: when a product (Express/Standard/Rural)
    has none, its South Island option (the dearest) becomes Nationwide
  - bands up to combine_shipping_max_kg get a free combined-shipping option

dry  = read Trade Me's carriers, products, regions and our existing templates,
       and log the templates that would be created or updated. Nothing changes.
live = create / update the templates and remember their IDs (per database, so
       sandbox and live keep their own).
"""
import hashlib
import json
import re

import db
import listing_rules as rules
import shopify_client as shop
import trademe as tm

NAME = "shipping_templates"
KEY = "shiptmpl:"            # settings key prefix: band template_name -> {"id", "hash"}
DEFAULTS = {"mode": "dry", "use_on_listings": False, "carrier": "Other", "handling_days": 1,
            "order_cutoff": "14:00", "max_kg": 25, "name_prefix": "TMS",
            "freight_templates": True, "freight_days": "2-4"}
# Option word -> Trade Me product name. "Freight" options (over 25 kg) go to depot,
# as they did in Omnivore ("Other - To depot (2-4 days)").
PRODUCT_NAME = {"freight": "to depot"}
DESTS = ("Nationwide", "Auckland", "North Island", "South Island")


def settings(cfg=None):
    cfg = cfg if cfg is not None else rules.load_config()
    return {**DEFAULTS, **cfg.get("shipping_templates", {})}


def mode():
    try:
        return str(settings()["mode"]).lower()
    except Exception:          # noqa: BLE001 - a broken rules file shows up in the run itself
        return "dry"


def ids():
    """band template_name -> Trade Me ShippingTemplateId (templates already created)."""
    out = {}
    with db.conn() as c:
        for r in c.execute("SELECT key, value FROM settings WHERE key LIKE ?", (KEY + "%",)):
            try:
                out[r["key"][len(KEY):]] = int(json.loads(r["value"])["id"])
            except (ValueError, KeyError, TypeError):
                pass
    return out


def _clean_name(s):
    return re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 .]", " ", s)).strip()[:50]


def _timespan(days, sample):
    """Format a handling time the way Trade Me writes its own TimeSpans."""
    if isinstance(sample, str) and sample.startswith("P"):
        return f"P{days}D"
    return f"{days}.00:00:00" if days else "00:00:00"


def _list(x):
    """Trade Me collections come back as a bare list or wrapped in an object."""
    if isinstance(x, list):
        return x
    if isinstance(x, dict):
        for v in x.values():
            if isinstance(v, list):
                return v
    return []


def _lookup(log):
    """Carrier products and regions from Trade Me (3 calls)."""
    S = settings()
    carriers = _list(tm.get("Shipping/Carriers.json"))
    log.info("Carriers: " + ", ".join(f"{c.get('Name')} ({c.get('CarrierId', c.get('Id'))})" for c in carriers))
    carrier = next((c for c in carriers if str(c.get("Name", "")).lower() == str(S["carrier"]).lower()), None)
    if not carrier:
        raise tm.TradeMeError(f"carrier '{S['carrier']}' not in Trade Me's list (set [shipping_templates] carrier)")
    cid = carrier.get("CarrierId", carrier.get("Id"))
    products = _list(tm.get(f"Shipping/Carriers/{cid}/Products.json"))
    for p in products:
        log.info(f"  product {p.get('CarrierProductId')}: {p.get('Name')} | delivery "
                 f"{p.get('MinimumDeliveryTime')} to {p.get('MaximumDeliveryTime')} | rural {p.get('IsRural')} "
                 f"| combined {p.get('IsCombined')}")
    regions = _list(tm.get("Shipping/Regions.json"))
    log.info("Regions: " + ", ".join(f"{r.get('Name')} ({r.get('RegionId')})" for r in regions))
    return products, {str(r.get("Name", "")).lower(): r["RegionId"] for r in regions}


def _days(ts):
    """ISO duration like P2D / PT0S / PT12H -> days (float)."""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?)?", str(ts or ""))
    if not m:
        return 99.0
    d, h, mi = (int(x or 0) for x in m.groups())
    return d + h / 24 + mi / 1440


def _product(products, word, chosen=None):
    """Carrier product for Express / Standard / Rural: a fixed ID from
    [shipping_templates] products if set, otherwise the fastest product whose
    name is exactly that word (Trade Me has several 'Rural' and 'Standard'
    products with different delivery times)."""
    pid = (chosen or {}).get(word)
    if pid:
        return next((p for p in products if p.get("CarrierProductId") == int(pid)), None)
    w = PRODUCT_NAME.get(word.lower(), word.lower())
    if word.lower() == "freight":
        depot = [p for p in products if str(p.get("Name", "")).strip().lower() == w]
        lo, _, hi = str((chosen or {}).get("_freight_days", "2-4")).partition("-")
        exact = [p for p in depot if (_days(p.get("MinimumDeliveryTime")), _days(p.get("MaximumDeliveryTime")))
                 == (float(lo or 0), float(hi or 0))]
        return (exact or sorted(depot, key=lambda p: _days(p.get("MaximumDeliveryTime"))) or [None])[0]
    cands = [p for p in products if not p.get("IsCombined")
             and str(p.get("Name", "")).strip().lower() == w
             and bool(p.get("IsRural")) == (w == "rural")]
    if not cands:
        cands = [p for p in products if not p.get("IsCombined") and str(p.get("Name", "")).lower().startswith(w)]
    return min(cands, key=lambda p: (_days(p.get("MaximumDeliveryTime")), _days(p.get("MinimumDeliveryTime"))),
               default=None)


def build_all(R, products, regions):
    """[(band_name, request, notes)] and [(band_name, problem)]"""
    S = settings(R.cfg)
    combine_max = float(R.L.get("combine_shipping_max_kg", 5))
    # Groups that never get a combined-shipping option: each item pays its own shipping
    # (e.g. Bosch ships direct for a flat fee per order, so it must not ride free on
    # another supplier's shipping in a mixed cart).
    no_combined = set(R.L.get("no_combined_groups", []))
    combined = next((p for p in products if p.get("IsCombined")), None)
    sample = next((p.get("MaximumDeliveryTime") for p in products if p.get("MaximumDeliveryTime")), None)
    out, bad = [], []
    for group, bands in sorted(R.templates.items()):
        for lo, hi, band_name, pickup, options in bands:
            if pickup:
                continue                     # pick up only: no shipping template
            freight = bool(options) and all(m.split(" ")[0].lower() == "freight" for m, _ in options)
            flat = group in no_combined          # e.g. supplier ships every item for one flat fee
            if hi > float(S["max_kg"]) and not flat and not (freight and S["freight_templates"]):
                continue                     # heavy but not freight options: custom shipping stays
            notes, opts, by_type = [], [], {}
            problem = None
            for method, price in options:
                word, _, dest = method.partition(" ")
                dest = dest.strip()
                if dest not in DESTS:
                    problem = f"'{method}': destination must be one of {', '.join(DESTS)}"
                    break
                prod = _product(products, word, {**(S.get("products") or {}), "_freight_days": S["freight_days"]})
                if not prod:
                    problem = f"'{method}': no '{word}' product for carrier {S['carrier']}"
                    break
                by_type.setdefault(word, []).append([dest, price, prod])
            if problem:
                bad.append((band_name, problem))
                continue
            for word, rows in by_type.items():
                if not any(d == "Nationwide" for d, _, _ in rows):
                    pick = next((r for r in rows if r[0] == "South Island"), None) or max(rows, key=lambda r: r[1])
                    notes.append(f"{word} {pick[0]} ${pick[1]:.2f} sent as {word} Nationwide "
                                 "(Trade Me needs a Nationwide option)")
                    pick[0] = "Nationwide"
                for dest, price, prod in rows:
                    o = {"Cost": price, "CarrierProductId": prod["CarrierProductId"]}
                    if dest != "Nationwide":
                        rid = regions.get(dest.lower())
                        if rid is None:
                            problem = f"region '{dest}' not in Trade Me's region list"
                            break
                        o["ShipToRegions"] = [rid]
                    opts.append(o)
            if problem:
                bad.append((band_name, problem))
                continue
            if hi <= combine_max and not flat:
                if combined:
                    opts.append({"Cost": 0, "CarrierProductId": combined["CarrierProductId"]})
                    notes.append("combined shipping free")
                else:
                    notes.append("no combined-shipping product for this carrier")
            if len(opts) > 10:
                bad.append((band_name, f"{len(opts)} options (Trade Me allows 10)"))
                continue
            req = {"Name": _clean_name(f"{S['name_prefix']} {band_name.replace(' - ', ' to ')}"),
                   "HandlingTime": _timespan(int(S["handling_days"]), sample),
                   "HandlingTimeCutOff": str(S["order_cutoff"]),
                   "ShippingOptions": opts}
            out.append((band_name, req, notes))
    return out, bad


def _describe(req, products, regions):
    pname = {p["CarrierProductId"]: (p.get("Name") if p.get("IsCombined") else
                                     f"{p.get('Name')} ({_days(p.get('MinimumDeliveryTime')):g}-"
                                     f"{_days(p.get('MaximumDeliveryTime')):g} days)")
             for p in products}
    rname = {v: k.title() for k, v in regions.items()}
    parts = []
    for o in req["ShippingOptions"]:
        dest = ", ".join(rname.get(r, str(r)) for r in o.get("ShipToRegions", [])) or "Nationwide"
        parts.append(f"{pname.get(o['CarrierProductId'])} {dest} ${o['Cost']:.2f}")
    return "; ".join(parts)


def run(log, live=None):
    live = (mode() == "live") if live is None else live
    R = rules.Rules()
    products, regions = _lookup(log)

    mine = _list(tm.get("Shipping/Templates.json"))
    existing = {t.get("ShippingTemplateId"): t for t in mine}
    log.info(f"{len(mine)} older shipping template(s) on the account (left alone): "
             + "; ".join(f"{t.get('Name')} ({t.get('ShippingTemplateId')})" for t in mine[:40]))
    if mine:                                # show one in full: confirms field formats
        log.info("Example template: " + json.dumps(tm.get(f"Shipping/Templates/{mine[0]['ShippingTemplateId']}.json"))[:1500])

    wanted, bad = build_all(R, products, regions)
    for name, why in bad:
        log.warn(f"{name}: not turned into a template, keeps custom shipping ({why})")

    created = updated = same = 0
    for band, req, notes in wanted:
        h = hashlib.sha1(json.dumps(req, sort_keys=True).encode()).hexdigest()[:16]
        saved = json.loads(db.get_setting(KEY + band, "null") or "null")
        tid = saved["id"] if saved and saved.get("id") in existing else None
        desc = _describe(req, products, regions) + (f"  [{'; '.join(notes)}]" if notes else "")
        if tid and saved.get("hash") == h:
            same += 1
            continue
        action = "update" if tid else "create"
        if not live:
            log.info(f"would {action}: {req['Name']} = {desc}")
            created += action == "create"
            updated += action == "update"
            continue
        try:
            if tid:
                r = tm.put(f"Shipping/Templates/{tid}.json", {**req, "ShippingTemplateId": tid})
            else:
                r = tm.post("Shipping/Templates.json", req)
                tid = r.get("ShippingTemplateId")
        except tm.QuotaReached:
            raise
        except tm.TradeMeError as e:
            log.error(f"{req['Name']}: {e}")
            continue
        if not r.get("Success") or not tid:
            log.error(f"{req['Name']}: Trade Me refused the template: {json.dumps(r)[:400]}")
            continue
        db.set_setting(KEY + band, json.dumps({"id": tid, "hash": h, "name": req["Name"]}))
        log.info(f"{action}d {req['Name']} (template {tid}) = {desc}")
        created += action == "create"
        updated += action == "update"

    _test_listings(log, R, heavy={b for b, req, _ in wanted
                                  if any("Freight" in n for n in [b]) or req["Name"] and _is_freight(req, products)})

    verb = "" if live else "would be "
    return (f"{len(wanted)} bands: {created} {verb}created, {updated} {verb}updated, {same} unchanged; "
            f"{len(bad)} band(s) kept on custom shipping")


def _is_freight(req, products):
    depot = {p["CarrierProductId"] for p in products
             if str(p.get("Name", "")).strip().lower() == PRODUCT_NAME["freight"]}
    return any(o["CarrierProductId"] in depot for o in req["ShippingOptions"])


def _test_listings(log, R, n=3, heavy=()):
    """Ask Trade Me to validate a few of our live listings as they'd be sent with
    a template (Selling/Validate: nothing is changed). Shows whether switching
    use_on_listings on is safe before any listing is touched."""
    have = ids()
    if not have:
        return
    rows = [r for r in db.listings_with_status("live") if r["shipping"] and
            r["shipping"].split(" (template")[0] in have]
    # always include a freight (To depot) listing if there is one
    rows = ([r for r in rows if r["shipping"].split(" (template")[0] in heavy][:1]
            + [r for r in rows if r["shipping"].split(" (template")[0] not in heavy])[:n]
    if not rows:
        log.info("Listing test skipped: no live listings in a band with a template yet")
        return
    R.ship_tmpl = have
    ok = 0
    for p in shop.products_by_ids([r["product_id"] for r in rows]):
        b = rules.build(p, R)
        if b.skip:
            log.info(f"Listing test: {b.sku} skipped ({b.skip})")
            continue
        row = next(r for r in rows if r["product_id"] == str(p["legacyResourceId"]))
        req = rules.full_request(b, json.loads(row["photo_ids"] or "[]"), rules.end_time_utc(R.L))
        resp = tm.validate_listing(req)
        if resp.get("Success"):
            ok += 1
            log.info(f"Listing test: {b.sku} VALID with {b.shipping}")
        else:
            log.error(f"Listing test: {b.sku} with {b.shipping}: Trade Me would refuse: "
                      f"{resp.get('Description') or json.dumps(resp)[:400]}")
            log.info("  request: " + json.dumps(req)[:1500])
    log.info(f"Listing test: {ok} of {len(rows)} listings valid with templates "
             "(validate only, nothing changed)")
