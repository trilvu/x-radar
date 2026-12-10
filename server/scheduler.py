#!/usr/bin/env python3
"""Daily X Radar scheduler for the server.

Scans niches once a day at RUN_AT Europe/Warsaw, then sends the digest from the local DB.
x-radar.service (systemd, Restart=always) keeps this running under `flock -n`, so a
crashed or killed scheduler is back in ~30 s and only one copy ever runs.

Spend guard: at most MAX_ATTEMPTS scans per Warsaw day. Telegram delivery retries use
only the saved DB and never repeat a scan. A missed 16:00 is caught up only until
CATCHUP_UNTIL. The day's state lives in state.json next to this file.
"""
import datetime as dt
import json
import os
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Warsaw")
RUN_AT = dt.time(16, 0)
CATCHUP_UNTIL = dt.time(19, 0)
MAX_ATTEMPTS = 2
MAX_NOTIFY_ATTEMPTS = 5
RETRY_AFTER = dt.timedelta(minutes=15)
RUN_TIMEOUT = 45 * 60
HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(os.path.dirname(HERE))  # dir that contains the x_radar package
STATE = os.path.join(HERE, "state.json")
LOG = os.path.join(HERE, "scheduler.log")
LOG_MAX = 2_000_000


def log(msg):
    if os.path.exists(LOG) and os.path.getsize(LOG) > LOG_MAX:
        os.replace(LOG, LOG + ".1")
    with open(LOG, "a", encoding="utf-8") as f:
        f.write("%s %s\n" % (dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S %Z"), msg))


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(s):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f)
    os.replace(tmp, STATE)


def due(now, s):
    """True if a run should start now, given today's state."""
    if not (RUN_AT <= now.time() < CATCHUP_UNTIL):
        return False
    day = s.get(now.date().isoformat(), {})
    if day.get("ok"):
        return False
    last = day.get("last")
    if last is not None and now - dt.datetime.fromisoformat(last) < RETRY_AFTER:
        return False
    if day.get("scan_done"):
        return day.get("notify_attempts", 0) < MAX_NOTIFY_ATTEMPTS
    return day.get("attempts", 0) < MAX_ATTEMPTS


def run_once(now, s):
    key = now.date().isoformat()
    day = s.setdefault(key, {})
    if not day.get("scan_done"):
        day["attempts"] = day.get("attempts", 0) + 1
        day["last"] = now.isoformat()
        save_state(s)
        log("scan start (attempt %d)" % day["attempts"])
        with open(LOG, "a", encoding="utf-8") as out:
            try:
                scan_rc = subprocess.run(
                    [sys.executable, "-m", "x_radar", "scan", "--niches", "--no-trends"],
                    cwd=APP, stdout=out, stderr=subprocess.STDOUT, timeout=RUN_TIMEOUT).returncode
            except subprocess.TimeoutExpired:
                scan_rc = "timeout"
        day["scan_rc"] = scan_rc
        day["scan_done"] = scan_rc in (0, 1)
        save_state(s)
        log("scan end rc=%s" % scan_rc)
        if not day["scan_done"]:
            return

    day["notify_attempts"] = day.get("notify_attempts", 0) + 1
    day["last"] = now.isoformat()
    save_state(s)
    log("notify start (attempt %d)" % day["notify_attempts"])
    with open(LOG, "a", encoding="utf-8") as out:
        try:
            notify_rc = subprocess.run([sys.executable, "-m", "x_radar", "notify"],
                                       cwd=APP, stdout=out, stderr=subprocess.STDOUT,
                                       timeout=RUN_TIMEOUT).returncode
        except subprocess.TimeoutExpired:
            notify_rc = "timeout"
    day["notify_rc"] = notify_rc
    day["ok"] = notify_rc == 0
    for old in sorted(s)[:-30]:
        del s[old]
    save_state(s)
    log("notify end rc=%s" % notify_rc)


def main():
    log("scheduler up, pid %d" % os.getpid())
    while True:
        now = dt.datetime.now(TZ)
        s = load_state()
        if due(now, s):
            run_once(now, s)
        time.sleep(30)


if __name__ == "__main__":
    main()
