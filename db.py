"""
SQLite state, kept in the mounted data/ folder so it survives container updates.

  runs        one row per job run (status, summary, full log)
  orders      every Trade Me purchase seen, and what happened to it
  feedback    every buyer feedback seen, and our reply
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
    updated TEXT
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


def init():
    with conn() as c:
        c.executescript(SCHEMA)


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


def to_dicts(rows):
    return [dict(r) for r in rows]


def dumps(obj):
    return json.dumps(obj, indent=2, default=str)
