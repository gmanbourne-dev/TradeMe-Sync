"""
TradeMe Sync - dashboard + scheduler.

Runs as ONE gunicorn worker (the scheduler must exist only once).
Dashboard on port 8300: job status, run now, run logs, imported orders,
feedback replies, and a connection check.
"""
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, abort, jsonify, redirect, render_template, request, url_for

import config
import db
import jobs
import rules_store
import shopify_client as shop
import trademe as tm
from jobs import feedback, listings, order_sync, rules_check, shipping_templates

app = Flask(__name__)
db.init()
rules_store.seed()        # rules live in DATA_DIR/rules; copied from the defaults once

JOBS = {
    listings.NAME: {"title": "Shopify products → Trade Me listings", "func": listings.run,
                    "mode": lambda: config.LISTING_MODE, "every": config.LISTING_MINUTES},
    order_sync.NAME: {"title": "Trade Me sales → Shopify orders", "func": order_sync.run,
                      "mode": lambda: config.ORDER_SYNC_MODE, "every": config.ORDER_SYNC_MINUTES},
    rules_check.NAME: {"title": "Check products against the rules (no Trade Me calls)", "func": rules_check.run,
                       "mode": lambda: "check", "every": 0},
    shipping_templates.NAME: {"title": "Shipping bands → Trade Me shipping templates", "func": shipping_templates.run,
                               "mode": shipping_templates.mode, "every": 0},
    feedback.NAME: {"title": "Reply to positive buyer feedback", "func": feedback.run,
                    "mode": lambda: config.FEEDBACK_MODE, "every": config.FEEDBACK_MINUTES},
}
TZ = ZoneInfo(config.TIMEZONE)


def run_job(name):
    j = JOBS[name]
    return jobs.run(name, j["func"], j["mode"]())


scheduler = BackgroundScheduler(timezone=config.TIMEZONE)
if config.SCHEDULER_ENABLED:
    for name, j in JOBS.items():
        if j["every"] > 0:
            scheduler.add_job(run_job, "interval", args=[name], minutes=j["every"], id=name,
                              max_instances=1, coalesce=True,
                              next_run_time=datetime.now(timezone.utc))
    scheduler.add_job(db.prune_runs, "cron", hour=3, id="prune")
    scheduler.start()


@app.context_processor
def inject_config():
    return {"cfg": config}


@app.template_filter("local")
def local_time(iso):
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone(TZ).strftime("%d %b %H:%M:%S")
    except ValueError:
        return iso


@app.route("/")
def index():
    cards = []
    for name, j in JOBS.items():
        sj = scheduler.get_job(name) if config.SCHEDULER_ENABLED else None
        cards.append({
            "name": name, "title": j["title"], "mode": j["mode"](), "every": j["every"],
            "last": db.last_run(name), "running": jobs.is_running(name),
            "next": sj.next_run_time.isoformat() if sj and sj.next_run_time else None,
        })
    return render_template("index.html", cards=cards,
                           runs=db.recent_runs(12), orders=db.recent_orders(50),
                           feedback=db.recent_feedback(50),
                           listings=db.recent_listings(200), listing_counts=db.listing_counts(),
                           feedback_start=db.get_setting(feedback.START_KEY),
                           nickname=db.get_setting("tm_nickname"))


@app.post("/run/<name>")
def run_now(name):
    if name not in JOBS:
        abort(404)
    if config.SCHEDULER_ENABLED:
        scheduler.add_job(run_job, args=[name], id=f"manual-{name}", replace_existing=True)
        # Give the job a moment to start, so the page shows it running and then
        # refreshes every 2 s until it finishes (see index.html).
        for _ in range(20):
            if jobs.is_running(name):
                break
            time.sleep(0.05)
    else:
        run_job(name)
    return redirect(url_for("index"))


@app.route("/runs/<int:run_id>")
def run_detail(run_id):
    r = db.get_run(run_id)
    if not r:
        abort(404)
    return render_template("run.html", r=r)


@app.post("/orders/<int:purchase_id>/retry")
def order_retry(purchase_id):
    """Forget an errored purchase so the next run tries it again."""
    row = db.order_get(purchase_id)
    if row and row["status"] == "error":
        db.order_delete(purchase_id)
    return redirect(url_for("index") + "#orders")


@app.post("/feedback/<int:feedback_id>/retry")
def feedback_retry(feedback_id):
    row = db.feedback_get(feedback_id)
    if row and row["status"] == "error":
        db.feedback_delete(feedback_id)
    return redirect(url_for("index") + "#feedback")


@app.post("/listings/<product_id>/new")
def listing_as_new(product_id):
    """Forget the old Trade Me listing number so the next run lists the product as new.
    Only for listings stuck in error after checking on Trade Me that the old one has closed."""
    row = db.listing_get(product_id)
    if row and row["status"] == "error":
        db.listing_save(product_id=product_id, listing_id=None, end_time=None, req_hash=None,
                        status="closed", message="cleared: list as new")
    return redirect(url_for("index") + "#listings")


# ---------------------------------------------------------------------- rules
def _rules_page(config_text=None, config_errors=None, msg=None, err=None, sku=None):
    try:
        vendor_rows = rules_store.vendor_table(shop.vendors())
        vendor_error = None
    except Exception as e:  # noqa: BLE001 - show the page even if Shopify is down
        vendor_rows, vendor_error = [], str(e)
    cats = rules_store.read_categories()
    found = None
    if sku:
        found = [r for r in cats if sku.strip().lower() in r["sku"].lower()][:25]
    return render_template(
        "rules.html",
        config_text=config_text if config_text is not None else rules_store.read_text("tm_config.toml"),
        config_errors=config_errors or [], shipping=rules_store.read_shipping(),
        ship_warnings=rules_store.check_shipping(rules_store.read_shipping())[1],
        vendor_rows=vendor_rows, vendor_error=vendor_error, cat_count=len(cats),
        sku=sku or "", found=found, msg=msg or request.args.get("msg"), err=err or request.args.get("err"))


@app.route("/rules")
def rules_view():
    return _rules_page(sku=request.args.get("sku"))


@app.post("/rules/config")
def rules_config_save():
    text = request.form.get("text", "")
    errs = rules_store.save_config(text)
    if errs:
        return _rules_page(config_text=text, config_errors=errs, err="Listing settings NOT saved - fix the errors below")
    return redirect(url_for("rules_view", msg="Listing settings saved. They apply from the next listings run.")
                    + "#settings")


@app.post("/rules/shipping")
def rules_shipping_save():
    rows = (request.get_json(silent=True) or {}).get("rows", [])
    errs, warns = rules_store.save_shipping(rows)
    return jsonify({"ok": not errs, "errors": errs, "warnings": warns})


@app.post("/rules/categories/set")
def rules_category_set():
    e = rules_store.set_category(request.form.get("sku", ""), request.form.get("category_id", ""),
                                 request.form.get("category_name", "").strip())
    sku = request.form.get("sku", "").strip()
    return redirect(url_for("rules_view", sku=sku, **({"err": e} if e else {"msg": f"Category for {sku} saved."}))
                    + "#categories")


@app.post("/rules/categories/delete")
def rules_category_delete():
    sku = request.form.get("sku", "").strip()
    rules_store.delete_category(sku)
    return redirect(url_for("rules_view", msg=f"{sku} removed from categories.") + "#categories")


@app.post("/rules/categories/upload")
def rules_categories_upload():
    f = request.files.get("file")
    if not f:
        return redirect(url_for("rules_view", err="Choose a CSV file first.") + "#categories")
    errs, n = rules_store.upload_categories(f.read().decode("utf-8-sig", errors="replace"))
    if errs:
        return redirect(url_for("rules_view", err="Categories NOT replaced: " + "; ".join(errs)) + "#categories")
    return redirect(url_for("rules_view", msg=f"Categories replaced: {n} SKUs.") + "#categories")


@app.route("/rules/categories.csv")
def rules_categories_download():
    from flask import Response
    return Response(rules_store.read_text("trademe_categories.csv"), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=trademe_categories.csv"})


@app.route("/check")
def check():
    """Connection test for Trade Me and Shopify (no writes)."""
    out = {"trade_me": {"env": config.TM_ENV}, "shopify": {"store": config.SHOPIFY_STORE or None}}
    try:
        me = tm.me()
        out["trade_me"].update(ok=True, nickname=me.get("Nickname"), member_id=me.get("MemberId"))
    except Exception as e:  # noqa: BLE001
        out["trade_me"].update(ok=False, error=str(e))
    if shop.configured():
        try:
            d = shop.gql("{ shop { name myshopifyDomain } }")
            out["shopify"].update(ok=True, name=d["shop"]["name"])
        except Exception as e:  # noqa: BLE001
            out["shopify"].update(ok=False, error=str(e))
    else:
        out["shopify"].update(ok=False, error="not set up in .env yet")
    if request.args.get("format") == "json":
        return jsonify(out)
    return render_template("check.html", out=out)


@app.route("/health")
def health():
    return {"ok": True, "build": config.BUILD_TIME}
