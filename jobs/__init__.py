"""
Job runner: every job gets a RunLog, and each run is recorded in the database
with its status, one-line summary and full log (shown on the dashboard).
"""
import threading
import traceback
from datetime import datetime

import db

_running = {}          # job name -> True while running (stops overlapping runs)
_guard = threading.Lock()


class RunLog:
    def __init__(self, run_id=None):
        self.lines = []
        self.warnings = 0
        self.errors = 0
        self.run_id = run_id
        self._saved = datetime.now()

    def _add(self, level, msg):
        self.lines.append(f"{datetime.now():%H:%M:%S} {level:<5} {msg}")
        if self.run_id and (datetime.now() - self._saved).total_seconds() >= 10:
            self._saved = datetime.now()
            db.run_progress(self.run_id, self.lines)

    def info(self, msg):
        self._add("INFO", msg)

    def warn(self, msg):
        self.warnings += 1
        self._add("WARN", msg)

    def error(self, msg):
        self.errors += 1
        self._add("ERROR", msg)


def is_running(name):
    return _running.get(name, False)


def run(name, func, mode):
    """Run func(log) -> summary string. Never raises; always records the run."""
    with _guard:
        if _running.get(name):
            return None
        _running[name] = True
    run_id = db.run_start(name, mode)
    log = RunLog(run_id)
    try:
        summary = func(log) or ""
        status = "error" if log.errors else "warning" if log.warnings else "ok"
    except Exception as e:  # noqa: BLE001 - we want every failure on the dashboard
        log.error(f"{type(e).__name__}: {e}")
        log.lines.append(traceback.format_exc())
        summary, status = f"Failed: {e}", "error"
    finally:
        _running[name] = False
    db.run_finish(run_id, status, summary, log.lines)
    return run_id
