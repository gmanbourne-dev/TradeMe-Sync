"""
Minimal Trade Me API client.

Auth is OAuth 1.0a with PLAINTEXT signatures over HTTPS, using the token
generated for our own account (no browser sign-in flow needed).
"""
import base64
import threading
import time
from collections import deque
from datetime import datetime, timedelta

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


class QuotaReached(TradeMeError):
    """Trade Me's hourly call quota (about 1,000/hour) is used up: stop, carry on next run."""


# ---- hourly call budget, shared by every job (one app process) -------------
_calls = deque()                 # times of calls in the last hour
_blocked_until = 0.0             # after a 429: no calls until this time
_lock = threading.Lock()


def calls_last_hour():
    with _lock:
        cutoff = time.time() - 3600
        while _calls and _calls[0] < cutoff:
            _calls.popleft()
        return len(_calls)


def _take_call():
    global _blocked_until
    now = time.time()
    if now < _blocked_until:
        raise QuotaReached("Trade Me hourly quota reached, waiting until "
                           f"{datetime.fromtimestamp(_blocked_until):%H:%M}")
    if calls_last_hour() >= config.TM_CALLS_PER_HOUR:
        raise QuotaReached(f"our own limit of {config.TM_CALLS_PER_HOUR} Trade Me calls/hour reached")
    with _lock:
        _calls.append(now)


def _blocked_after_429():
    """Trade Me's quota is per clock hour: block until just after the next hour."""
    global _blocked_until
    nxt = (datetime.now().replace(minute=0, second=0, microsecond=0) + timedelta(hours=1, minutes=1))
    _blocked_until = nxt.timestamp()


def _auth_header():
    if not all([config.TM_CONSUMER_KEY, config.TM_CONSUMER_SECRET, config.TM_TOKEN, config.TM_TOKEN_SECRET]):
        raise TradeMeError("Trade Me keys missing from .env (TM_CONSUMER_KEY, TM_CONSUMER_SECRET, TM_TOKEN, TM_TOKEN_SECRET)")
    return ('OAuth oauth_consumer_key="{k}", oauth_token="{t}", '
            'oauth_signature_method="PLAINTEXT", oauth_signature="{cs}&{ts}"').format(
        k=config.TM_CONSUMER_KEY, t=config.TM_TOKEN,
        cs=config.TM_CONSUMER_SECRET, ts=config.TM_TOKEN_SECRET)


def _request(method, path, params=None, body=None, timeout=30):
    url = f"{config.TM_API}/{path}"
    _take_call()
    r = requests.request(method, url, params=params, json=body, timeout=timeout,
                         headers={"Authorization": _auth_header(), "Accept": "application/json"})
    if r.status_code == 429:
        _blocked_after_429()
        raise QuotaReached(f"Trade Me refused {method} {path}: hourly call quota used up "
                           f"(no Trade Me calls until {datetime.fromtimestamp(_blocked_until):%H:%M})")
    if r.status_code >= 400:
        raise TradeMeError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:400]}")
    return r.json() if r.content else {}


def get(path, params=None):
    return _request("GET", path, params=params)


def post(path, body):
    return _request("POST", path, body=body)


def put(path, body):
    return _request("PUT", path, body=body)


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
