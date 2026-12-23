"""
Rules files: one copy, in DATA_DIR/rules/, edited on the dashboard's Rules page.

On first start each file is copied from the defaults built into the image
(rules/); after that the data copy is the only one used. Every save is checked
first and the previous version kept as <name>.bak.
"""
import csv
import io
import os
import re
import shutil
import tomllib

import config
import listing_rules as rules

FILES = ("tm_config.toml", "shipping_templates.csv", "trademe_categories.csv")
SHIP_COLS = ("group", "band", "min_kg", "max_kg", "template_name", "options")


def data_dir():
    return os.path.join(config.DATA_DIR, "rules")


def path(name):
    return os.path.join(data_dir(), name)


def seed():
    """Copy any missing rules file from the built-in defaults."""
    os.makedirs(data_dir(), exist_ok=True)
    copied = []
    for name in FILES:
        if not os.path.exists(path(name)):
            shutil.copyfile(os.path.join(config.RULES_DIR, name), path(name))
            copied.append(name)
    # Settings sections added in later versions go into the existing copy too,
    # so the Rules page shows every setting.
    cfg = path("tm_config.toml")
    with open(cfg, encoding="utf-8-sig") as f:
        text = f.read()
    if "[shipping_templates]" not in text:
        with open(os.path.join(config.RULES_DIR, "_shipping_templates_block.txt"), encoding="utf-8") as f:
            block = f.read()
        _write("tm_config.toml", text.rstrip("\n") + "\n" + block)
        copied.append("tm_config.toml [shipping_templates]")
    # scheduled_end (added 23 Dec): show it, set to false, under end_time.
    with open(cfg, encoding="utf-8-sig") as f:
        text = f.read()
    if not re.search(r"(?m)^\s*scheduled_end\s*=", text):
        line = ("# Trade Me charges $0.25 per listing and per relist for a scheduled end time.\n"
                "# false = listings run listing_days from when they're listed (free), then relist;\n"
                "# end_time is then not used.\n"
                "scheduled_end    = false\n")
        m = re.search(r"(?m)^end_time\s*=.*\n", text)
        text = text[:m.end()] + line + text[m.end():] if m else text.rstrip("\n") + "\n" + line
        _write("tm_config.toml", text)
        copied.append("tm_config.toml scheduled_end")
    return copied


def read_text(name):
    with open(path(name), encoding="utf-8-sig") as f:
        return f.read()


def _write(name, text):
    p = path(name)
    if os.path.exists(p):
        shutil.copyfile(p, p + ".bak")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, p)


# ------------------------------------------------------------ listing settings
def check_config(text):
    """Errors (list) for tm_config.toml text; empty list = OK."""
    try:
        cfg = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        return [f"Format error: {e}"]
    errs = []
    L = cfg.get("listing", {})
    for key, kind in (("listing_days", int), ("untracked_stock", int), ("price_markup_percent", (int, float)),
                      ("combine_shipping_max_kg", (int, float))):
        if key in L and not isinstance(L[key], kind):
            errs.append(f"[listing] {key} must be a number")
    if "end_time" in L and not re.fullmatch(r"\d{1,2}:\d{2}", str(L["end_time"])):
        errs.append('[listing] end_time must look like "21:00"')
    if L.get("price_rounding", "cents") not in ("cents", "ten_cents", "dollar", "round_up_dollar", "ninety"):
        errs.append("[listing] price_rounding must be cents, ten_cents, dollar, round_up_dollar or ninety")
    for c in cfg.get("rules", {}).get("exclude_collections", []):
        if not str(c).isdigit():
            errs.append(f"[rules] exclude_collections: '{c}' isn't a collection ID number")
    T = cfg.get("shipping_templates", {})
    if str(T.get("mode", "dry")).lower() not in ("dry", "live"):
        errs.append('[shipping_templates] mode must be "dry" or "live"')
    if "use_on_listings" in T and not isinstance(T["use_on_listings"], bool):
        errs.append("[shipping_templates] use_on_listings must be true or false")
    if "order_cutoff" in T and not re.fullmatch(r"\d{2}:\d{2}", str(T["order_cutoff"])):
        errs.append('[shipping_templates] order_cutoff must look like "14:00"')
    for word, pid in (T.get("products") or {}).items():
        if not str(pid).isdigit():
            errs.append(f"[shipping_templates] products: {word} = '{pid}' isn't a carrier product ID")
    for key in ("handling_days", "max_kg"):
        if key in T and not isinstance(T[key], (int, float)):
            errs.append(f"[shipping_templates] {key} must be a number")
    groups = {r["group"] for r in read_shipping()}
    ncg = cfg.get("listing", {}).get("no_combined_groups", [])
    if not isinstance(ncg, list):
        errs.append('no_combined_groups must be a list, e.g. ["Bosch"]')
    else:
        errs += [f"no_combined_groups: '{g}' is not a shipping group" for g in ncg if g not in groups]
    for vendor, g in cfg.get("shipping", {}).get("vendor_group", {}).items():
        if g not in groups:
            errs.append(f"[shipping.vendor_group] '{vendor}' -> '{g}': no shipping group called '{g}'")
    return errs


def save_config(text):
    errs = check_config(text)
    if not errs:
        _write("tm_config.toml", text.replace("\r\n", "\n"))
    return errs


# -------------------------------------------------------------------- shipping
def read_shipping():
    with open(path("shipping_templates.csv"), encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _num(v):
    return float(str(v).strip())


def _name(group, band, lo, hi):
    if hi >= 9999:
        return f"{group} {band} {lo:g}+ kg"
    return f"{group} {band} {lo:g} - {hi:g} kg"


def check_shipping(rows):
    """(errors, warnings, cleaned rows) for rows of dicts group/band/min_kg/max_kg/options."""
    errs, warns, clean = [], [], []
    for i, r in enumerate(rows, 1):
        g, band = str(r.get("group", "")).strip(), str(r.get("band", "")).strip()
        opts = str(r.get("options", "")).strip()
        where = f"Row {i} ({g or '?'} {band})"
        if not g or not band:
            errs.append(f"{where}: group and band are required")
            continue
        try:
            lo, hi = _num(r.get("min_kg")), _num(r.get("max_kg"))
        except ValueError:
            errs.append(f"{where}: min and max kg must be numbers")
            continue
        if lo >= hi:
            errs.append(f"{where}: min kg must be less than max kg")
        pickup = opts.lower().startswith("pick up only")
        if not pickup:
            parsed = rules.parse_options(opts)
            if not parsed:
                errs.append(f"{where}: options must look like 'Express Nationwide $7.90; Rural Nationwide $10.90' "
                            "or 'Pick up only $0.00'")
            elif len(parsed) != len([p for p in opts.split(";") if p.strip()]):
                errs.append(f"{where}: one of the options isn't 'Method $price'")
            elif len(parsed) > 10:
                errs.append(f"{where}: Trade Me allows at most 10 shipping options")
        clean.append({"group": g, "band": band, "min_kg": f"{lo:g}", "max_kg": f"{hi:g}",
                      "template_name": _name(g, band, lo, hi), "options": opts})
    by = {}
    for r in clean:
        by.setdefault(r["group"], []).append((float(r["min_kg"]), float(r["max_kg"]), r["band"]))
    for g, bands in by.items():
        bands.sort()
        for (lo1, hi1, b1), (lo2, hi2, b2) in zip(bands, bands[1:]):
            if lo2 < hi1 - 0.001:
                errs.append(f"{g}: bands {b1} and {b2} overlap ({b1} ends {hi1:g} kg, {b2} starts {lo2:g} kg)")
            elif lo2 > hi1 + 0.001:
                warns.append(f"{g}: nothing between {hi1:g} and {lo2:g} kg (products there are skipped)")
    return errs, warns, clean


def save_shipping(rows):
    errs, warns, clean = check_shipping(rows)
    if not errs:
        clean.sort(key=lambda r: (r["group"].lower(), float(r["min_kg"])))
        out = io.StringIO()
        w = csv.DictWriter(out, fieldnames=SHIP_COLS, lineterminator="\n")
        w.writeheader()
        w.writerows(clean)
        _write("shipping_templates.csv", out.getvalue())
    return errs, warns


# ------------------------------------------------------------------ categories
def read_categories():
    with open(path("trademe_categories.csv"), encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _write_categories(rows):
    rows = sorted(rows, key=lambda r: r["sku"].lower())
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=("sku", "category_id", "category_name"), lineterminator="\n",
                       extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    _write("trademe_categories.csv", out.getvalue())


def set_category(sku, category_id, name=""):
    sku, category_id = sku.strip(), category_id.strip()
    if not sku or not category_id.isdigit():
        return "SKU and a numeric Trade Me category ID are required"
    rows = read_categories()
    for r in rows:
        if r["sku"].lower() == sku.lower():
            r["category_id"] = category_id
            if name:
                r["category_name"] = name
            break
    else:
        rows.append({"sku": sku, "category_id": category_id, "category_name": name})
    _write_categories(rows)
    return None


def delete_category(sku):
    rows = [r for r in read_categories() if r["sku"].lower() != sku.strip().lower()]
    _write_categories(rows)


def upload_categories(text):
    """Replace the whole file. Returns (errors, row count)."""
    rows = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))
    if not rows or not {"sku", "category_id"} <= set(rows[0]):
        return ["The file needs columns sku and category_id (category_name optional)"], 0
    bad = [r["sku"] for r in rows if not str(r.get("category_id", "")).strip().isdigit()]
    if bad:
        return [f"{len(bad)} row(s) without a numeric category_id, e.g. {', '.join(bad[:5])}"], 0
    seen, dup = set(), []
    for r in rows:
        k = r["sku"].strip().lower()
        if k in seen:
            dup.append(r["sku"])
        seen.add(k)
    if dup:
        return [f"{len(dup)} duplicate SKU(s), e.g. {', '.join(dup[:5])}"], 0
    _write_categories([{k: (v or "").strip() for k, v in r.items()} for r in rows])
    return [], len(rows)


# --------------------------------------------------------------------- vendors
def vendor_table(vendors):
    """How each Shopify vendor gets its shipping: [(vendor, group, how, bands)]."""
    R = rules.Rules()
    mapping = R.cfg.get("shipping", {}).get("vendor_group", {})
    out = []
    for v in vendors:
        g = rules.ship_group(v, R)
        how = ("set in Listing settings" if v in mapping else
               "matched by name" if g else "NO GROUP: products skipped")
        bands = " ".join(f"{name.split()[len(g.split())]}" for _, _, name, _, _ in R.templates.get(g, [])) if g else ""
        out.append((v, g or "", how, bands))
    return out
