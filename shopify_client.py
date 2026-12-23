"""
Shopify Admin GraphQL client (client credentials grant, same as Silent Order).
Tokens last ~24h; cached in memory and refreshed 5 minutes early.
"""
import threading
import time

import requests

import config


class ShopifyError(Exception):
    pass


_lock = threading.Lock()
_token = {"value": None, "expires": 0}


def configured():
    return all([config.SHOPIFY_STORE, config.SHOPIFY_CLIENT_ID, config.SHOPIFY_CLIENT_SECRET])


def _get_token(force=False):
    with _lock:
        if not force and _token["value"] and time.time() < _token["expires"]:
            return _token["value"]
        if not configured():
            raise ShopifyError("Shopify settings missing from .env (SHOPIFY_STORE, SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET)")
        r = requests.post(f"https://{config.SHOPIFY_STORE}/admin/oauth/access_token", timeout=15,
                          data={"grant_type": "client_credentials",
                                "client_id": config.SHOPIFY_CLIENT_ID,
                                "client_secret": config.SHOPIFY_CLIENT_SECRET})
        if r.status_code >= 400:
            raise ShopifyError(f"Shopify token request failed: HTTP {r.status_code} {r.text[:300]}")
        d = r.json()
        _token["value"] = d["access_token"]
        _token["expires"] = time.time() + d.get("expires_in", 86399) - 300
        return _token["value"]


def gql(query, variables=None):
    url = f"https://{config.SHOPIFY_STORE}/admin/api/{config.SHOPIFY_API_VERSION}/graphql.json"
    for attempt in (1, 2):
        r = requests.post(url, json={"query": query, "variables": variables or {}}, timeout=30,
                          headers={"X-Shopify-Access-Token": _get_token(force=attempt == 2),
                                   "Content-Type": "application/json"})
        if r.status_code == 401 and attempt == 1:
            continue
        if r.status_code >= 400:
            raise ShopifyError(f"Shopify HTTP {r.status_code}: {r.text[:300]}")
        d = r.json()
        if d.get("errors"):
            raise ShopifyError(str(d["errors"])[:500])
        return d["data"]


# ------------------------------------------------------------------ lookups
VARIANT_BY_SKU = """
query($q: String!) {
  productVariants(first: 5, query: $q) {
    nodes { id sku title inventoryQuantity inventoryItem { requiresShipping measurement { weight { value unit } } } product { id title status vendor } }
  }
}"""


def variant_by_sku(sku):
    """Exact SKU match only. Returns (variant or None, note)."""
    nodes = gql(VARIANT_BY_SKU, {"q": f'sku:"{sku}"'})["productVariants"]["nodes"]
    exact = [n for n in nodes if (n.get("sku") or "").strip().lower() == sku.strip().lower()]
    if not exact:
        return None, "SKU not found in Shopify"
    if len(exact) > 1:
        return None, f"SKU matches {len(exact)} variants in Shopify"
    return exact[0], "ok"


ORDER_BY_SOURCE = """
query($q: String!) { orders(first: 5, query: $q) { nodes { id name sourceIdentifier tags } } }"""


def purchase_tag(purchase_id):
    return f"TM{purchase_id}"


def existing_order(purchase_id):
    """Safety net against duplicates if the local database is ever lost.
    Every order we create carries a tag TM<purchaseId>, which Shopify can search exactly."""
    nodes = gql(ORDER_BY_SOURCE, {"q": f"tag:'{purchase_tag(purchase_id)}'"})["orders"]["nodes"]
    return nodes[0] if nodes else None


# ------------------------------------------------------------------- create
ORDER_CREATE = """
mutation($order: OrderCreateOrderInput!, $options: OrderCreateOptionsInput) {
  orderCreate(order: $order, options: $options) {
    order { id name totalPriceSet { shopMoney { amount } } }
    userErrors { field message }
  }
}"""


def create_order(order_input):
    d = gql(ORDER_CREATE, {
        "order": order_input,
        "options": {"inventoryBehaviour": "DECREMENT_OBEYING_POLICY",
                    "sendReceipt": False, "sendFulfillmentReceipt": False},
    })["orderCreate"]
    if d["userErrors"]:
        raise ShopifyError("; ".join(f'{e.get("field")}: {e["message"]}' for e in d["userErrors"]))
    return d["order"]


# ------------------------------------------------------------ product fetch
PRODUCTS = """
query($first: Int!, $after: String, $q: String) {
  products(first: $first, after: $after, query: $q) {
    nodes {
      id legacyResourceId title handle vendor status tags onlineStoreUrl descriptionHtml
      metafields(first: 30, namespace: "custom") { nodes { key type value } }
      collections(first: 50) { nodes { legacyResourceId title } }
      media(first: 20) { nodes { ... on MediaImage { image { url } } } }
      variants(first: 2) { nodes {
        sku price inventoryQuantity barcodes: barcode
        inventoryItem { tracked measurement { weight { unit value } } }
      } }
    }
    pageInfo { hasNextPage endCursor }
  }
}"""


def _gql_patient(query, variables):
    """gql() with waits when Shopify throttles (big catalogue fetches)."""
    for attempt in range(6):
        try:
            return gql(query, variables)
        except ShopifyError as e:
            if "THROTTLED" not in str(e) or attempt == 5:
                raise
            time.sleep(2 ** attempt)


def products(query="status:active", log=None):
    """All products matching a Shopify search query, with what a listing needs."""
    out, after = [], None
    while True:
        if log and out and len(out) % 500 == 0:
            log.info(f"  {len(out)} products read from Shopify so far")
        page = _gql_patient(PRODUCTS, {"first": 50, "after": after, "q": query})["products"]
        for n in page["nodes"]:
            for v in n["variants"]["nodes"]:          # one barcode field -> list shape used by the rules
                bc = v.pop("barcodes", None)
                v["barcodes"] = {"nodes": [{"value": bc}] if bc else []}
            out.append(n)
        if not page["pageInfo"]["hasNextPage"]:
            return out
        after = page["pageInfo"]["endCursor"]


def products_by_ids(ids):
    out = []
    ids = [str(i).strip() for i in ids if str(i).strip()]
    for i in range(0, len(ids), 40):
        chunk = ids[i:i + 40]
        out += products(" OR ".join(f"id:{x}" for x in chunk))
    return out


def products_by_skus(skus):
    """Products whose (single) variant SKU exactly matches one of skus (case-insensitive).
    Returns (products, skus not found)."""
    want = {str(x).strip().lower(): str(x).strip() for x in skus if str(x).strip()}
    found = {}
    keys = list(want)
    for i in range(0, len(keys), 25):
        chunk = [want[k] for k in keys[i:i + 25]]
        q = " OR ".join('sku:"' + k.replace('"', '') + '"' for k in chunk)
        for p in products(q):
            for v in p["variants"]["nodes"]:
                k = (v.get("sku") or "").strip().lower()
                if k in want:
                    found[str(p["legacyResourceId"])] = p
                    want[k] = None
    missing = [v for v in want.values() if v]
    return list(found.values()), missing


def vendors():
    """Every product vendor in Shopify."""
    out, after = [], None
    while True:
        d = _gql_patient("""query($after: String) { productVendors(first: 100, after: $after) {
            edges { node } pageInfo { hasNextPage endCursor } } }""", {"after": after})["productVendors"]
        out += [e["node"] for e in d["edges"]]
        if not d["pageInfo"]["hasNextPage"]:
            return out
        after = d["pageInfo"]["endCursor"]
