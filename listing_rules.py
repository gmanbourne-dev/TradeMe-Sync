"""
Shopify product -> Trade Me listing request.

Shopify is the source of truth: everything comes from the product, plus these
rules: price markup and rounding, brand, plain-text description, Trade Me
category, shipping by supplier group and weight band. The rules files live in
DATA_DIR/rules (edited on the dashboard's Rules page, see rules_store.py). Rules files live in rules/ in the image; a copy
in DATA_DIR/rules/ wins, so rules can be changed without a rebuild.

  tm_config.toml          listing rules
  shipping_templates.csv  supplier group, weight band, shipping options
  trademe_categories.csv  Shopify SKU -> Trade Me category ID
                          (a custom.trademe_category metafield on the product wins)
"""
import csv
import hashlib
import json
import math
import os
import re
import tomllib
from datetime import datetime, time, timedelta, timezone
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

import config

TITLE_MAX, SUBTITLE_MAX, DESC_MAX, SKU_MAX = 80, 50, 2048, 50
MAX_QTY = 1000
MAX_PHOTOS = 20
PICKUP_DEMAND, PICKUP_FORBID = 2, 3
SHIP_CUSTOM = 4
DURATION_END_DATE = 0
PAYMENT_CODES = {"BankDeposit": 1, "CreditCard": 2, "Cash": 4, "Ping": 32, "Afterpay": 64}


# ------------------------------------------------------------------- loading
def rules_path(name):
    override = os.path.join(config.DATA_DIR, "rules", name)
    return override if os.path.exists(override) else os.path.join(config.RULES_DIR, name)


def load_config():
    with open(rules_path("tm_config.toml"), "rb") as f:
        return tomllib.load(f)


def parse_options(text):
    """'Express Nationwide $7.90; Rural Nationwide $8.90' -> [(method, price)]"""
    out = []
    for part in (text or "").split(";"):
        m = re.match(r"\s*(.+?)\s+\$([\d,]+(?:\.\d+)?)\s*$", part)
        if m:
            out.append((m.group(1), float(m.group(2).replace(",", ""))))
    return out


def load_templates():
    """group -> sorted list of (min_kg, max_kg, name, pickup_only, [(method, price)])"""
    t = {}
    with open(rules_path("shipping_templates.csv"), encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            pickup = r["options"].lower().startswith("pick up only")
            t.setdefault(r["group"], []).append(
                (float(r["min_kg"]), float(r["max_kg"]), r["template_name"], pickup,
                 [] if pickup else parse_options(r["options"])))
    for g in t.values():
        g.sort()
    return t


def load_categories():
    """Shopify SKU (case-insensitive) -> Trade Me category ID."""
    path = rules_path("trademe_categories.csv")
    if not os.path.exists(path):
        return {}
    m = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            sku, cat = (row.get("sku") or "").strip(), (row.get("category_id") or "").strip()
            if sku and cat:
                m[sku.lower()] = cat
    return m


class Rules:
    """Everything a run needs, loaded once per run."""

    def __init__(self):
        self.cfg = load_config()
        self.templates = load_templates()
        self.categories = load_categories()
        self.L = self.cfg.get("listing", {})
        # Trade Me Shipping Templates made by the shipping_templates job, used on
        # listings once [shipping_templates] use_on_listings = true.
        self.ship_tmpl = {}
        if self.cfg.get("shipping_templates", {}).get("use_on_listings"):
            from jobs import shipping_templates   # here: that module imports this one
            self.ship_tmpl = shipping_templates.ids()


# ------------------------------------------------------------ HTML -> text
class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.bold = [], 0

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.parts.append("\n")
        elif tag in ("p", "div", "ul", "ol", "table") or re.fullmatch(r"h\d", tag):
            self.parts.append("\n\n" if tag == "p" else "\n")
            if re.fullmatch(r"h\d", tag):
                self.bold += 1
        elif tag == "li":
            self.parts.append("\n> ")
        elif tag in ("strong", "b"):
            self.bold += 1

    def handle_endtag(self, tag):
        if tag in ("strong", "b") or re.fullmatch(r"h\d", tag):
            self.bold = max(0, self.bold - 1)
        if tag in ("p", "div", "tr") or re.fullmatch(r"h\d", tag):
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data.upper() if self.bold else data)


def html_to_text(s):
    p = _Text()
    p.feed(s or "")
    t = "".join(p.parts).replace("\xa0", " ")
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = re.sub(r"\n[ \t]+", "\n", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def fit_description(text, limit=DESC_MAX, note=""):
    """Trade Me allows 2048 characters (CRLF line breaks count as 2).
    Too long: cut at the last paragraph, then line, then word that fits, and
    finish with `note` (e.g. where to find the full details)."""
    crlf = text.replace("\r\n", "\n").replace("\n", "\r\n")
    if len(crlf) <= limit:
        return crlf, False
    tail = "..." + (f"\r\n\r\n{note}" if note else "")
    room = limit - len(tail)
    cut = crlf[:room]
    for sep in ("\r\n\r\n", "\r\n", " "):
        i = cut.rfind(sep)
        if i > room * 0.6:
            cut = cut[:i]
            break
    return cut.rstrip() + tail, True


# ------------------------------------------------------------------ helpers
def to_kg(w):
    if not w or w.get("value") is None:
        return None
    v, u = float(w["value"]), w.get("unit", "KILOGRAMS")
    return {"KILOGRAMS": v, "GRAMS": v / 1000, "POUNDS": v * 0.453592,
            "OUNCES": v * 0.0283495}.get(u, v)


def metafield(p, key):
    for m in (p.get("metafields") or {}).get("nodes", []):
        if m["key"] == key:
            return m["value"]
    return None


def ship_group(vendor, R):
    g = R.cfg.get("shipping", {}).get("vendor_group", {}).get(vendor)
    if g:
        return g
    base = vendor.split(" - ")[0].strip()
    return base if base in R.templates else None


def band_for(group, kg, R):
    for lo, hi, name, pickup, options in R.templates.get(group, []):
        # bands are written like 0.5-2.0; treat a band as (previous max, max]
        if kg <= hi and kg >= lo - 0.0011:
            return name, pickup, options
    return None, False, []


def brand_for(p, R):
    b = (metafield(p, "brand") or "").strip()
    if b:
        return b, "metafield"
    bc = R.cfg.get("brands", {})
    if p["vendor"] in bc.get("vendor_override", {}):
        return bc["vendor_override"][p["vendor"]], "override"
    first = re.split(r"[\s\-–,/]+", p["title"].strip())[0]
    not_brands = {w.lower() for w in bc.get("not_brands", [])}
    if first.lower() in not_brands or not re.match(r"^[A-Za-z][A-Za-z0-9&.]+$", first):
        return "", "none"
    return bc.get("word_fix", {}).get(first, first), "title"


def rule_skip(p, price, R):
    """Reason string if the config rules exclude this product, else None."""
    r = R.cfg.get("rules", {})
    for k, val in r.get("exclude_if_metafield", {}).items():
        if (metafield(p, k) or "").strip().lower() == str(val).lower():
            return f"rule: {k} = {val}"
    for k, val in r.get("require_metafield", {}).items():
        if (metafield(p, k) or "").strip().lower() != str(val).lower():
            return f"rule: requires {k} = {val}"
    block = {str(c) for c in r.get("exclude_collections", [])}
    if block:
        for c in (p.get("collections") or {}).get("nodes", []):
            if str(c.get("legacyResourceId")) in block:
                return f"rule: in collection '{c.get('title')}'"
    tags = {t.lower() for t in p.get("tags") or []}
    hit = tags & {t.lower() for t in r.get("exclude_tags", [])}
    if hit:
        return f"rule: tag {', '.join(sorted(hit))}"
    if p["vendor"] in r.get("exclude_vendors", []):
        return "rule: vendor excluded"
    if r.get("only_vendors") and p["vendor"] not in r["only_vendors"]:
        return "rule: vendor not in only_vendors"
    if r.get("min_price") and price < r["min_price"]:
        return f"rule: price below {r['min_price']}"
    if r.get("max_price") and price > r["max_price"]:
        return f"rule: price above {r['max_price']}"
    return None


def tm_price(shop_price, L):
    """Shopify price -> Trade Me price using the markup and rounding in [listing]."""
    p = shop_price * (1 + float(L.get("price_markup_percent", 0)) / 100)
    mode = L.get("price_rounding", "cents")
    if mode == "ten_cents":
        p = round(p, 1)
    elif mode == "dollar":
        p = round(p)
    elif mode == "round_up_dollar":
        p = math.ceil(p - 1e-9)
    elif mode == "ninety":
        whole = math.floor(p)
        p = whole + 0.90 if p <= whole + 0.90 + 1e-9 else whole + 1.90
    return round(p, 2)


def shorten(text, limit):
    if len(text) <= limit:
        return text
    cut = text[:limit]
    i = cut.rfind(" ")
    return (cut[:i] if i > limit * 0.6 else cut).rstrip(" -,")


def scheduled_end(L):
    """Close at a set time of day? Trade Me charges $0.25 per listing (and per
    relist) for a scheduled end time, so it's off unless scheduled_end = true."""
    return bool(L.get("scheduled_end", False))


def end_time_utc(L, now=None):
    """Closing time as Trade Me UTC text. With a scheduled end: N days from today
    at end_time (NZ). Without: N days from now, which is when Trade Me closes a
    listing given a plain N-day Duration (free)."""
    tz = ZoneInfo(config.TIMEZONE)
    now = now or datetime.now(tz)
    if not scheduled_end(L):
        end = now.astimezone(timezone.utc) + timedelta(days=int(L.get("listing_days", 2)))
        return end.strftime("%Y-%m-%dT%H:%M:%SZ")
    hh, mm = (int(x) for x in str(L.get("end_time", "21:00")).split(":")[:2])
    day = now.astimezone(tz).date() + timedelta(days=int(L.get("listing_days", 2)))
    end = datetime.combine(day, time(hh, mm), tz).astimezone(timezone.utc)
    return end.strftime("%Y-%m-%dT%H:%M:%SZ")


def photo_urls(p):
    urls = [n["image"]["url"] for n in (p.get("media") or {}).get("nodes", [])
            if n and n.get("image")]
    return list(dict.fromkeys(urls))[:MAX_PHOTOS]      # same photo once only


WORD_MAX = 20     # Trade Me refuses titles/subtitles with a longer word


def break_long_words(text, limit=WORD_MAX):
    """Trade Me won't take a word over 20 characters in a title or subtitle.
    Split such a word after a + / . - _ , (keeps it readable, e.g.
    'GSB12V-35+ GDR12V-110'); failing that, at 20 characters."""
    out = []
    for w in text.split(" "):
        while len(w) > limit:
            cut = max(w.rfind(c, 0, limit) for c in "+/.-_,")
            cut = cut + 1 if cut > 0 else limit
            out.append(w[:cut])
            w = w[cut:]
        out.append(w)
    return " ".join(x for x in out if x)


def digest(obj):
    return hashlib.sha1(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


# --------------------------------------------------------------------- build
class Built:
    """Result of building one product."""

    def __init__(self, pid, title):
        self.pid, self.title = pid, title
        self.skip = None          # reason the product can't be listed
        self.warnings = []
        self.request = None       # Trade Me request WITHOUT PhotoIds / Duration / EndDateTime
        self.qty = 0
        self.sku = ""
        self.price = None
        self.shipping = ""        # template name, for the dashboard
        self.photos = []          # source photo URLs
        self.req_hash = None      # change detection (excludes qty, photos, end time)
        self.photo_key = None


def build(p, R):
    pid = str(p["legacyResourceId"])
    b = Built(pid, p["title"])
    nodes = (p.get("variants") or {}).get("nodes") or []
    b.sku = ((nodes[0].get("sku") if nodes else "") or "").strip()   # for log labels, even when skipped

    def skip(reason):
        b.skip = reason
        return b

    if p.get("status") != "ACTIVE":
        return skip("not active")
    if not p.get("onlineStoreUrl"):
        return skip("not on online store")
    variants = p["variants"]["nodes"]
    if len(variants) != 1:
        return skip(f"{len(variants)} variants (expected 1)")
    v = variants[0]
    price = float(v["price"])
    why = rule_skip(p, price, R)
    if why:
        return skip(why)
    kg = to_kg(((v.get("inventoryItem") or {}).get("measurement") or {}).get("weight"))
    if not kg:
        return skip("no weight")
    group = ship_group(p["vendor"], R)
    if not group:
        return skip(f"vendor '{p['vendor']}' has no shipping group (add to tm_config.toml)")
    tmpl, pickup_only, options = band_for(group, kg, R)
    if not tmpl:
        return skip(f"no '{group}' shipping band for {kg:g} kg (add one to shipping_templates.csv)")
    if not pickup_only and not options:
        return skip(f"shipping band '{tmpl}' has no options")

    L = R.L
    tracked = (v.get("inventoryItem") or {}).get("tracked")
    stock = (max(0, int(v.get("inventoryQuantity") or 0)) if tracked
             else int(L.get("untracked_stock", 10)))
    sku = (v.get("sku") or "").strip()
    cat = (metafield(p, "trademe_category") or "").strip() or R.categories.get(sku.lower())
    if not cat:
        return skip("no Trade Me category (add the SKU to trademe_categories.csv "
                    "or set the custom.trademe_category metafield)")
    brand, _ = brand_for(p, R)
    gtin = next((x["value"] for x in (v.get("barcodes") or {}).get("nodes", [])), "")

    title = break_long_words(p["title"].strip())
    if len(title) > TITLE_MAX:
        b.warnings.append(f"title {len(title)} chars, shortened to {TITLE_MAX}")
        title = shorten(title, TITLE_MAX)
    subtitle = break_long_words((L.get("subtitle_prefix", "") + sku).strip()) if sku else ""
    if len(subtitle) > SUBTITLE_MAX:
        b.warnings.append("subtitle too long, shortened")
        subtitle = subtitle[:SUBTITLE_MAX]
    if not sku:
        b.warnings.append("no variant SKU (sales can't be matched to Shopify)")
    elif len(sku) > SKU_MAX:
        return skip(f"SKU longer than {SKU_MAX} characters")
    body = html_to_text(p.get("descriptionHtml"))
    # Freight items (over the courier limit): say up front it goes to a depot.
    fnote = str(L.get("freight_note", "")).strip()      # off unless set
    if fnote and not pickup_only and kg > float(L.get("courier_max_kg", 25)):
        body = fnote + "\n\n" + body
    desc, cut = fit_description(body, note=str(L.get("truncated_note", "")).strip())
    if cut:
        b.warnings.append(f"description shortened to {DESC_MAX} characters")
    if not desc:
        return skip("no description")
    b.photos = photo_urls(p)
    if not b.photos:
        b.warnings.append("no photos")

    tm = tm_price(price, L)
    req = {
        "Category": cat,
        "Title": title,
        "Description": [desc],
        "StartPrice": tm,
        "BuyNowPrice": tm,
        "Quantity": min(stock, MAX_QTY),        # Quantity makes it Buy Now only
        # One shipping charge per purchase only for light items: the courier limit is
        # 25 kg, so heavier items bought together may need separate parcels.
        # "Shipping rate is per order": several of THIS listing bought at once pay one
        # shipping charge (not the whole cart; that's combined shipping). Light items,
        # plus groups whose supplier charges per order whatever the quantity (Bosch).
        "IsFlatShippingCharge": kg <= float(L.get("combine_shipping_max_kg", 5))
                                or group in set(L.get("no_combined_groups", [])),
        "IsBrandNew": True,
        "SendPaymentInstructions": True,
        "PaymentMethods": [PAYMENT_CODES[m] for m in config.LISTING_PAYMENT_METHODS],
    }
    if subtitle:
        req["Subtitle"] = subtitle
    if sku:
        req["SKU"] = sku
    if pickup_only:
        req["Pickup"] = PICKUP_DEMAND
    else:
        req["Pickup"] = PICKUP_FORBID
        tid = R.ship_tmpl.get(tmpl)
        if tid:
            # Structured template: carrier, destinations, delivery times and combined
            # shipping all come from the template. Trade Me won't take a start price
            # alongside one (Buy Now + Quantity is enough). Per order/per item stays.
            req["ShippingTemplateId"] = tid
            req.pop("StartPrice", None)
            tmpl = f"{tmpl} (template {tid})"
        else:
            req["ShippingOptions"] = [{"Type": SHIP_CUSTOM, "Price": price_, "Method": method}
                                      for method, price_ in options[:10]]
    spec = {k: val for k, val in (("Brand", brand), ("GTIN", gtin)) if val}
    if spec:
        req["ProductSpecification"] = spec

    b.qty = req.pop("Quantity")
    b.request = req
    b.sku, b.price, b.shipping = sku, tm, tmpl
    b.req_hash = digest(req)
    b.photo_key = digest(b.photos)
    b.days = int(L.get("listing_days", 2))
    b.scheduled = scheduled_end(L)
    return b


def full_request(b, photo_ids, end_utc):
    """The complete request Trade Me needs (Edit needs every field, every time)."""
    req = dict(b.request)
    req["Quantity"] = b.qty
    if getattr(b, "scheduled", False):
        req["Duration"] = DURATION_END_DATE          # $0.25 scheduled end time
        req["EndDateTime"] = end_utc
    else:
        req["Duration"] = getattr(b, "days", 2)      # plain 2-day listing: no fee
    if photo_ids:
        req["PhotoIds"] = list(dict.fromkeys(photo_ids))   # Trade Me refuses a photo twice
    return req
