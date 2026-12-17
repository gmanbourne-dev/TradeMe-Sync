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

# ------------------------------------------------------------------ General
DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
DB_PATH = os.path.join(DATA_DIR, "tm_sync.db")
TIMEZONE = os.environ.get("TZ", "Pacific/Auckland")
SCHEDULER_ENABLED = _bool("SCHEDULER_ENABLED", "true")
BUILD_TIME = os.environ.get("BUILD_TIME", "")
