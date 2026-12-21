"""
SQLite state, kept in the mounted data/ folder so it survives container updates.

  runs        one row per job run (status, summary, full log)
  orders      every Trade Me purchase seen, and what happened to it
  feedback    every buyer feedback seen, and our reply
  listings    one row per Shopify product we list on Trade Me (live mode only)
  settings    small key/value store (e.g. feedback start time)
"""
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

import config

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job TEXT NOT NULL,
    mode TEXT,
    started TEXT NOT NULL,
    finished TEXT,
    status TEXT,              -- running | ok | warning | error
    summary TEXT,
    log TEXT
);
CREATE TABLE IF NOT EXISTS orders (
    purchase_id INTEGER PRIMARY KEY,
    listing_id INTEGER,
    title TEXT,
    sku TEXT,
    qty INTEGER,
    total TEXT,
    payment TEXT,
    buyer TEXT,
    sold_date TEXT,
    status TEXT,              -- created | skipped | error
    shopify_order TEXT,       -- e.g. #1234
    shopify_id TEXT,
    message TEXT,
    updated TEXT,
    ship_status TEXT,         -- sent | no_tracking | error  (tracking job)
    tracking TEXT,            -- courier + number sent to Trade Me
    ship_message TEXT
);
CREATE TABLE IF NOT EXISTS feedback (
    feedback_id INTEGER PRIMARY KEY,
    listing_id INTEGER,
    purchase_id INTEGER,
    buyer TEXT,
    their_text TEXT,
    date_entered TEXT,
    status TEXT,              -- replied | already | skipped | error
    message TEXT,
    updated TEXT
);
CREATE TABLE IF NOT EXISTS listings (
    product_id TEXT PRIMARY KEY,  -- Shopify product ID (legacy number)
    sku TEXT,
    title TEXT,
    listing_id INTEGER,           -- current (or last) Trade Me listing
    status TEXT,                  -- live | closed | out_of_stock | removed | error
    qty INTEGER,
    price TEXT,
    shipping TEXT,                -- shipping band name
    end_time TEXT,                -- UTC close time of the current listing
    req_hash TEXT,                -- what we last sent (change detection)
    photo_key TEXT,               -- which Shopify photos the photo_ids are for
    photo_ids TEXT,               -- JSON list of Trade Me photo IDs
    message TEXT,
    updated TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def conn():
    os.makedirs(config.DATA_DIR, exist_ok=True)
    with _lock:
        c = sqlite3.connect(config.DB_PATH)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()


MIGRATIONS = [  # columns added after the first release (older databases)
    ("orders", "ship_status", "TEXT"),
    ("orders", "tracking", "TEXT"),
    ("orders", "ship_message", "TEXT"),
]


def init():
    with conn() as c:
        c.executescript(SCHEMA)
        for table, col, typ in MIGRATIONS:
            have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if col not in have:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")


# ------------------------------------------------------------------ settings
def get_setting(key, default=None):
    with conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default


def set_setting(key, value):
    with conn() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


# ---------------------------------------------------------------------- runs
def run_start(job, mode):
    with conn() as c:
        cur = c.execute("INSERT INTO runs(job,mode,started,status,log) VALUES(?,?,?,?,?)",
                        (job, mode, now(), "running", ""))
        return cur.lastrowid


def run_finish(run_id, status, summary, log_lines):
    with conn() as c:
        c.execute("UPDATE runs SET finished=?, status=?, summary=?, log=? WHERE id=?",
                  (now(), status, summary, "\n".join(log_lines), run_id))


def recent_runs(limit=50, job=None):
    with conn() as c:
        if job:
            return c.execute("SELECT * FROM runs WHERE job=? ORDER BY id DESC LIMIT ?", (job, limit)).fetchall()
        return c.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def get_run(run_id):
    with conn() as c:
        return c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()


def last_run(job):
    with conn() as c:
        return c.execute("SELECT * FROM runs WHERE job=? ORDER BY id DESC LIMIT 1", (job,)).fetchone()


def prune_runs(keep=2000):
    with conn() as c:
        c.execute("DELETE FROM runs WHERE id NOT IN (SELECT id FROM runs ORDER BY id DESC LIMIT ?)", (keep,))


# -------------------------------------------------------------------- orders
def order_get(purchase_id):
    with conn() as c:
        return c.execute("SELECT * FROM orders WHERE purchase_id=?", (purchase_id,)).fetchone()


def order_save(**row):
    row["updated"] = now()
    cols = ",".join(row)
    qs = ",".join("?" * len(row))
    upd = ",".join(f"{k}=excluded.{k}" for k in row if k != "purchase_id")
    with conn() as c:
        c.execute(f"INSERT INTO orders({cols}) VALUES({qs}) ON CONFLICT(purchase_id) DO UPDATE SET {upd}",
                  tuple(row.values()))


def orders_awaiting_shipment(limit=200):
    with conn() as c:
        return c.execute("SELECT * FROM orders WHERE status='created' AND shopify_id IS NOT NULL "
                         "AND (ship_status IS NULL OR ship_status='') ORDER BY updated LIMIT ?",
                         (limit,)).fetchall()


def order_ship_save(purchase_id, ship_status, tracking, message):
    with conn() as c:
        c.execute("UPDATE orders SET ship_status=?, tracking=?, ship_message=? WHERE purchase_id=?",
                  (ship_status, tracking, message, purchase_id))


def order_delete(purchase_id):
    with conn() as c:
        c.execute("DELETE FROM orders WHERE purchase_id=?", (purchase_id,))


def recent_orders(limit=100):
    with conn() as c:
        return c.execute("SELECT * FROM orders ORDER BY updated DESC LIMIT ?", (limit,)).fetchall()


# ------------------------------------------------------------------ feedback
def feedback_get(feedback_id):
    with conn() as c:
        return c.execute("SELECT * FROM feedback WHERE feedback_id=?", (feedback_id,)).fetchone()


def feedback_save(**row):
    row["updated"] = now()
    cols = ",".join(row)
    qs = ",".join("?" * len(row))
    upd = ",".join(f"{k}=excluded.{k}" for k in row if k != "feedback_id")
    with conn() as c:
        c.execute(f"INSERT INTO feedback({cols}) VALUES({qs}) ON CONFLICT(feedback_id) DO UPDATE SET {upd}",
                  tuple(row.values()))


def feedback_delete(feedback_id):
    with conn() as c:
        c.execute("DELETE FROM feedback WHERE feedback_id=?", (feedback_id,))


def recent_feedback(limit=100):
    with conn() as c:
        return c.execute("SELECT * FROM feedback ORDER BY updated DESC LIMIT ?", (limit,)).fetchall()


# ------------------------------------------------------------------ listings
def listing_get(product_id):
    with conn() as c:
        return c.execute("SELECT * FROM listings WHERE product_id=?", (str(product_id),)).fetchone()


def listing_save(**row):
    row["product_id"] = str(row["product_id"])
    row["updated"] = now()
    cols = ",".join(row)
    qs = ",".join("?" * len(row))
    upd = ",".join(f"{k}=excluded.{k}" for k in row if k != "product_id")
    with conn() as c:
        c.execute(f"INSERT INTO listings({cols}) VALUES({qs}) ON CONFLICT(product_id) DO UPDATE SET {upd}",
                  tuple(row.values()))


def listings_with_status(*statuses):
    with conn() as c:
        qs = ",".join("?" * len(statuses))
        return c.execute(f"SELECT * FROM listings WHERE status IN ({qs})", statuses).fetchall()


def recent_listings(limit=200):
    with conn() as c:
        return c.execute("SELECT * FROM listings ORDER BY updated DESC LIMIT ?", (limit,)).fetchall()


def listing_counts():
    with conn() as c:
        return {r["status"]: r["n"] for r in
                c.execute("SELECT status, COUNT(*) n FROM listings GROUP BY status").fetchall()}


def to_dicts(rows):
    return [dict(r) for r in rows]


def dumps(obj):
    return json.dumps(obj, indent=2, default=str)
