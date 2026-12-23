"""
All settings come from environment variables (the .env file on ZimaOS).
Nothing secret is ever stored in the repo.
"""
import os
from dotenv import load_dotenv

load_dotenv()


def _list(name, default=""):
    return [x.strip() for x in os.environ.get(name, default).split(",") if x.strip()]


def _bool(name, default="false"):
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- Trade Me
TM_ENV = os.environ.get("TM_ENV", "sandbox").strip().lower()          # sandbox | live
TM_API = {"sandbox": "https://api.tmsandbox.co.nz/v1",
          "live": "https://api.trademe.co.nz/v1"}[TM_ENV]
TM_SITE = {"sandbox": "https://www.tmsandbox.co.nz",
           "live": "https://www.trademe.co.nz"}[TM_ENV]
TM_CONSUMER_KEY = os.environ.get("TM_CONSUMER_KEY", "")
TM_CONSUMER_SECRET = os.environ.get("TM_CONSUMER_SECRET", "")
TM_TOKEN = os.environ.get("TM_TOKEN", "")
TM_TOKEN_SECRET = os.environ.get("TM_TOKEN_SECRET", "")

# ----------------------------------------------------------------- Shopify
# Dev Dashboard app, client credentials grant (same pattern as Silent Order).
SHOPIFY_STORE = os.environ.get("SHOPIFY_STORE", "")                 # testntools.myshopify.com
SHOPIFY_CLIENT_ID = os.environ.get("SHOPIFY_CLIENT_ID", "")
SHOPIFY_CLIENT_SECRET = os.environ.get("SHOPIFY_CLIENT_SECRET", "")
SHOPIFY_API_VERSION = os.environ.get("SHOPIFY_API_VERSION", "2025-10")  # orderCreate needs 2025-10+

# --------------------------------------------------------------- Job: orders
# dry  = read Trade Me and log what WOULD be created; writes nothing anywhere
# live = create Shopify orders
ORDER_SYNC_MODE = os.environ.get("ORDER_SYNC_MODE", "dry").strip().lower()
ORDER_SYNC_MINUTES = int(os.environ.get("ORDER_SYNC_MINUTES", "10"))
ORDER_SOLD_FILTER = os.environ.get("ORDER_SOLD_FILTER", "Last3Days")
# Trade Me payment methods we import. Live: Ping only. Sandbox has no Ping.
ORDER_PAYMENT_METHODS = _list("ORDER_PAYMENT_METHODS", "Ping" if TM_ENV == "live" else "Ping,BankDeposit")
ORDER_PAYMENT_GATEWAY = os.environ.get("ORDER_PAYMENT_GATEWAY", "Ping")
ORDER_TAG = os.environ.get("ORDER_TAG", "TradeMe")
GST_RATE = 0.15
# Text put at the top of every order note. Defaults to a warning in sandbox.
# Set ORDER_NOTE_PREFIX= (empty) to turn it off, or set it while testing live.
ORDER_NOTE_PREFIX = os.environ.get(
    "ORDER_NOTE_PREFIX",
    "TRADEME SYNC TEST ORDER ONLY - DO NOT SEND" if TM_ENV == "sandbox" else "").strip()
# Sandbox orders are flagged as Shopify test orders (easy to spot and delete).
ORDER_TEST_FLAG = _bool("ORDER_TEST_FLAG", "true" if TM_ENV == "sandbox" else "false")

# ------------------------------------------------------------- Job: feedback
FEEDBACK_MODE = os.environ.get("FEEDBACK_MODE", "dry").strip().lower()
FEEDBACK_MINUTES = int(os.environ.get("FEEDBACK_MINUTES", "10"))
FEEDBACK_TEXT = os.environ.get("FEEDBACK_TEXT", "").replace("\\n", "\n") or (
    "Thank you for ordering from Testntools!\n\n"
    "We appreciate how quick and easy you were to deal with.\n\n"
    "If you'd like anything in the future, feel free to place an order on our website. "
    "If you need advice first, just ask, we're here to help.\n\n"
    "The Team at Testntools."
)

# ------------------------------------------------------------- Job: listings
# dry  = build each listing and ask Trade Me to VALIDATE it; creates nothing
# live = list, edit, relist and withdraw our listings for real
LISTING_MODE = os.environ.get("LISTING_MODE", "dry").strip().lower()
LISTING_MINUTES = int(os.environ.get("LISTING_MINUTES", "30"))
# Which products to list. Nothing is listed until one of these is set:
#   LISTING_SKUS = Shopify SKUs, comma separated (drip-feed / testing)
#   LISTING_PRODUCT_IDS = Shopify product IDs, comma separated
#   LISTING_ALL = true   every active product that passes the rules
LISTING_PRODUCT_IDS = _list("LISTING_PRODUCT_IDS")
LISTING_SKUS = _list("LISTING_SKUS")                  # same, by Shopify SKU (easier)
LISTING_ALL = _bool("LISTING_ALL")
# Most Trade Me write calls per run (list, relist, edit, withdraw, validate).
# New listings and photo uploads are the slow part; the rest catches up next run.
LISTING_MAX_WRITES = int(os.environ.get("LISTING_MAX_WRITES", "25"))
# Live Marketplace listings must offer Ping. Sandbox has no Ping.
LISTING_PAYMENT_METHODS = _list("LISTING_PAYMENT_METHODS", "Ping" if TM_ENV == "live" else "BankDeposit")
LISTING_PHOTO_WIDTH = int(os.environ.get("LISTING_PHOTO_WIDTH", "1600"))
LISTING_WITHDRAW_REASON = os.environ.get("LISTING_WITHDRAW_REASON", "Out of stock")

# Trade Me allows about 1,000 API calls per hour per account. All jobs share this
# budget; when it's used up, runs stop and carry on next run.
TM_CALLS_PER_HOUR = int(os.environ.get("TM_CALLS_PER_HOUR", "900"))

# ------------------------------------------------------------- Job: cleanup
# One-off, manual only: withdraw current listings TradeMe Sync didn't create.
CLEANUP_MODE = os.environ.get("CLEANUP_MODE", "dry").strip().lower()
CLEANUP_MAX = int(os.environ.get("CLEANUP_MAX", "500"))
# Trade Me emails us for every withdrawn listing; too many at once and Google
# throttles ALL mail to our inbox. Pause between withdrawals (6 s = 10/minute).
CLEANUP_PAUSE_SECONDS = float(os.environ.get("CLEANUP_PAUSE_SECONDS", "6"))

# ------------------------------------------------------------------ General
DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
RULES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rules")
# One database per Trade Me environment, so sandbox listings, sales, feedback and
# cached member details never mix with the live account's.
DB_PATH = os.path.join(DATA_DIR, "tm_sync.db" if TM_ENV != "live" else "tm_sync_live.db")
TIMEZONE = os.environ.get("TZ", "Pacific/Auckland")
SCHEDULER_ENABLED = _bool("SCHEDULER_ENABLED", "true")
BUILD_TIME = os.environ.get("BUILD_TIME", "")
