"""
Minimal Trade Me API client.

Auth is OAuth 1.0a with PLAINTEXT signatures over HTTPS, using the token
generated for our own account (no browser sign-in flow needed).
"""
import base64
import time

import requests

import config

PAYMENT_METHODS = {0: "None", 1: "BankDeposit", 2: "CreditCard", 4: "Cash", 8: "SafeTrader",
                   16: "Other", 32: "Ping", 64: "Afterpay"}
FEEDBACK_TYPES = {0: "Negative", 1: "Positive", 2: "Neutral", 3: "TradeMe"}
FEEDBACK_STATUS = {0: "Ok", 1: "AlreadyPlaced", 2: "AlreadyEdited", 3: "ErrorDeleting", 4: "MemberNotFound",
                   5: "NotSelf", 6: "IncorrectMember", 7: "NotWinner", 8: "NotWinnerOffer", 10: "DatabaseError",
                   11: "NotSupported", 12: "NoFixedPriceOffer", 13: "InvalidFeedback"}


class TradeMeError(Exception):
    pass


def _auth_header():
    if not all([config.TM_CONSUMER_KEY, config.TM_CONSUMER_SECRET, config.TM_TOKEN, config.TM_TOKEN_SECRET]):
        raise TradeMeError("Trade Me keys missing from .env (TM_CONSUMER_KEY, TM_CONSUMER_SECRET, TM_TOKEN, TM_TOKEN_SECRET)")
    return ('OAuth oauth_consumer_key="{k}", oauth_token="{t}", '
            'oauth_signature_method="PLAINTEXT", oauth_signature="{cs}&{ts}"').format(
        k=config.TM_CONSUMER_KEY, t=config.TM_TOKEN,
        cs=config.TM_CONSUMER_SECRET, ts=config.TM_TOKEN_SECRET)


def _request(method, path, params=None, body=None, timeout=30):
    url = f"{config.TM_API}/{path}"
    for attempt in (1, 2):
        r = requests.request(method, url, params=params, json=body, timeout=timeout,
                             headers={"Authorization": _auth_header(), "Accept": "application/json"})
        if r.status_code == 429 and attempt == 1:      # rate limited: wait once, then retry
            time.sleep(min(int(r.headers.get("Retry-After") or 30), 120))
            continue
        break
    if r.status_code >= 400:
        raise TradeMeError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:400]}")
    return r.json() if r.content else {}


def get(path, params=None):
    return _request("GET", path, params=params)


def post(path, body):
    return _request("POST", path, body=body)


# --------------------------------------------------------------------- calls
def me():
    """Our own member summary (MemberId, Nickname, ...)."""
    return get("mytrademe/summary.json")


def sold_items(flt="Last3Days"):
    items, page = [], 1
    while True:
        data = get(f"mytrademe/solditems/{flt}.json", {"page": page, "rows": 50})
        batch = data.get("List") or []
        items += batch
        if not batch or len(items) >= (data.get("TotalCount") or 0):
            return items
        page += 1


def member_feedback(member_id, flt="Selling", since=None, max_pages=10):
    items, page = [], 1
    while page <= max_pages:
        params = {"page": page, "rows": 50}
        if since:
            params["since"] = since
        data = get(f"member/{member_id}/Feedback/{flt}.json", params)
        batch = data.get("List") or []
        items += batch
        if not batch or len(items) >= (data.get("TotalCount") or 0):
            break
        page += 1
    return items


def place_feedback(text, purchase_id=None, listing_id=None, positive=True):
    body = {"FeedbackType": 1 if positive else 2, "Text": text}
    if purchase_id:
        body["PurchaseId"] = purchase_id
    elif listing_id:
        body["ListingId"] = listing_id     # deprecated fallback for older trades
    return post("mytrademe/feedback.json", body)


# ------------------------------------------------------------------- selling
# Business-rule failures come back as HTTP 200 with Success false: always check it.
def validate_listing(req):
    return post("Selling/Validate.json", req)


def list_item(req):
    return post("Selling.json", req)


def edit_item(listing_id, req):
    """Edit needs the COMPLETE listing request: anything left out is reset to default."""
    return post("Selling/Edit.json", {**req, "ListingId": listing_id})


def relist_with_edits(listing_id, req):
    """Relist a CLOSED listing (expired, sold out or withdrawn). Returns the NEW ListingId."""
    return post("Selling/RelistWithEdits.json", {**req, "ListingId": listing_id})


def withdraw(listing_id, reason):
    return post("Selling/Withdraw.json", {"ListingId": listing_id, "Type": 2, "Reason": reason[:255]})


def upload_photo(data, filename, filetype):
    d = _request("POST", "photos/Add.json", timeout=90, body={
        "PhotoData": base64.b64encode(data).decode(), "FileName": filename, "FileType": filetype})
    if d.get("Status") != 1 or not d.get("PhotoId"):
        raise TradeMeError(f"photo upload refused (status {d.get('Status')})")
    return d["PhotoId"]


# ----------------------------------------------------------------- shipping
SALE_STATUSES = ("EmailSent", "PaymentReceived", "GoodsShipped", "SaleCompleted")


def set_sale_status(purchase_id, status):
    """Seller's status on a sale in our Sold Items list."""
    assert status in SALE_STATUSES
    return post(f"MyTradeMe/Status/{purchase_id}/{status}.json", {})


def add_tracking(purchase_ids, courier, tracking_ref):
    """Register a courier parcel against one or more sales to the same buyer."""
    return post("MyTradeMe/CourierParcels.json", {"Parcel": {
        "CourierCompany": courier, "TrackingReference": tracking_ref,
        "AuctionSoldIds": [int(p) for p in purchase_ids]}})
