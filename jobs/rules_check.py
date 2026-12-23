"""
Manual check: every active Shopify product against the rules, without touching
Trade Me. Lists products that can't list because of missing data (no shipping
group, no shipping band for their weight, no weight, no category, several
variants), split into products that are released now and products currently
blocked by a rule (they'd hit the problem once released).
"""
import listing_rules as rules
import shopify_client as shop

NAME = "rules_check"


def run(log):
    R = rules.Rules()
    products = shop.products("status:active", log=log)
    log.info(f"{len(products)} active products read from Shopify")
    problems = {}          # reason -> [(released?, label)]
    for p in products:
        variants = p["variants"]["nodes"]
        v = variants[0] if variants else {}
        sku = (v.get("sku") or "").strip()
        label = f"{sku or '(no SKU)'} | {p['vendor']} | {p['title'][:70]}"
        price = float(v.get("price") or 0)
        blocked = rules.rule_skip(p, price, R)
        released = not blocked and bool(p.get("onlineStoreUrl"))
        issues = []
        if len(variants) != 1:
            issues.append(f"{len(variants)} variants")
        kg = rules.to_kg(((v.get("inventoryItem") or {}).get("measurement") or {}).get("weight"))
        group = rules.ship_group(p["vendor"], R)
        if not group:
            issues.append(f"vendor '{p['vendor']}' has no shipping group")
        if not kg:
            issues.append("no weight")
        elif group:
            tmpl, _, _ = rules.band_for(group, kg, R)
            if not tmpl:
                issues.append(f"no '{group}' shipping band for {kg:g} kg")
        cat = (rules.metafield(p, "trademe_category") or "").strip() or R.categories.get(sku.lower())
        if not cat:
            issues.append("no Trade Me category")
        for i in issues:
            key = i if "band for" not in i else i.split(" for ")[0] + " for its weight"
            problems.setdefault(key, []).append((released, f"{label} ({i})" if "band" in i else label))

    now = sum(1 for items in problems.values() for r, _ in items if r)
    later = sum(1 for items in problems.values() for r, _ in items if not r)
    for reason, items in sorted(problems.items(), key=lambda kv: -len(kv[1])):
        rel = [x for r, x in items if r]
        blk = [x for r, x in items if not r]
        log.warn(f"{reason}: {len(rel)} released now, {len(blk)} blocked for now")
        for x in rel:
            log.info(f"  NOW      {x}")
        for x in blk:
            log.info(f"  blocked  {x}")
    return (f"{len(products)} products checked: {now} problem(s) on released products, "
            f"{later} on products still blocked")
