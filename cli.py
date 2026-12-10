import argparse
import os
import sys

import json
import time
import uuid

from . import core as c
from . import tg
from datetime import timedelta


def _token_or_exit():
    tok = c.load_token()
    if not tok:
        print("X_BEARER_TOKEN not found (env var or x_radar/.env). See .env.example.")
        return None
    return tok


FIXTURE = os.path.join(c.HERE, "tests", "fixtures", "trends_sample.json")


def _fmt_count(n):
    return c.fmt_num(n) if n is not None else "n/a"


def _print_trend_selection(got, taken, skipped):
    print("Trends: got %d, skipped (politics) %d, taken %d" % (len(got), len(skipped), len(taken)))
    for t, hit in skipped:
        print("  %s [skip: politics] (match: %s, count %s)" % (t["name"], hit.lstrip("="), _fmt_count(t["tweet_count"])))


def _resolve_niches(args, cfg):
    """--niche ids (any, even disabled) + --niches (enabled=true). Returns (list, error_message)."""
    all_n = cfg.get("niches", [])
    ids = list(args.niche or [])
    known = {n["id"] for n in all_n}
    bad = [x for x in ids if x not in known]
    if bad:
        return None, "Unknown niche id: %s. Known: %s" % (", ".join(bad), ", ".join(sorted(known)))
    chosen = [n for n in all_n if n["id"] in ids or (args.niches and n.get("enabled", False))]
    return chosen, None


def cmd_scan(args, getter=c.http_get, now=None, db=None, cfg=None, token=None, fixture=None):
    cfg = cfg or c.load_config(args.config)
    now = now or c.utcnow()
    tc = c.trends_cfg(cfg)
    use_trends = not getattr(args, "no_trends", False)
    niches, err = _resolve_niches(args, cfg)
    if err:
        print(err)
        return 2
    if not use_trends and not niches:
        print("Nothing to scan: trends disabled (--no-trends) and no niches selected (--niches / --niche id).")
        return 2
    try:
        for n in niches:
            c.build_query(n, cfg)
    except c.QueryTooLong as e:
        print("ERROR: " + str(e))
        return 2
    run_cap = cfg.get("run_post_read_cap", 1000)

    if args.dry_run:
        taken = []
        if use_trends:
            got = c.merge_trends(c.load_trend_fixture(fixture or FIXTURE, tc["woeids"]))
            taken, skipped = c.select_trends(got, tc)
            print("[dry-run] trends from fixture %s (no network)" % os.path.relpath(fixture or FIXTURE, c.HERE))
            for w in tc["woeids"]:
                print("  would request: " + c.trends_url(w, tc))
            _print_trend_selection(got, taken, skipped)
            for t in taken:
                try:
                    q = c.build_trend_query(t["name"], cfg)
                except c.QueryTooLong as e:
                    print("[dry-run] topic=%s SKIPPED: %s" % (t["name"], e))
                    continue
                print("[dry-run] topic=%s (count %s) pages<=%d" % (t["name"], _fmt_count(t["tweet_count"]),
                                                                  tc["max_pages_per_trend"]))
                print("  URL: " + c.make_url("/tweets/search/recent", c.trend_search_params(t["name"], cfg, now)))
                print("  query (%d chars): %s" % (len(q), q))
        for n in niches:
            print("[dry-run] niche=%s pages<=%d" % (n["id"], cfg["max_pages_per_niche"]))
            print("  URL: " + c.make_url("/tweets/search/recent", c.search_params(n, cfg, now)))
            print("  query (%d chars): %s" % (len(c.build_query(n, cfg)), c.build_query(n, cfg)))
        n_req = len(tc["woeids"]) if use_trends else 0
        mx_posts = min(run_cap, len(taken) * tc["max_pages_per_trend"] * tc["max_results_per_trend"]
                       + len(niches) * cfg["max_pages_per_niche"] * 100)
        print("[dry-run] max cost of this run: %d posts x $%.3f + %d trend requests x $%.2f = $%.3f "
              "(run cap %d posts)" % (mx_posts, c.COST_PER_READ, n_req, c.COST_PER_TREND_REQUEST,
                                      c.money(mx_posts, n_req), run_cap))
        print("[dry-run] no network, no DB writes")
        return 0

    token = token or _token_or_exit()
    if not token:
        return 2
    db = db or c.open_db()
    date = now.strftime("%Y-%m-%d")
    cap = cfg["daily_post_read_cap"]
    used = c.reads_today(db, date)
    if used >= cap:
        print("Daily cap reached: %d >= %d unique posts for %s UTC. Scan skipped." % (used, cap, date))
        return 0
    rows, total_new, rc, trend_reqs = [], 0, 0, 0
    jobs = []  # (label, kind, obj)
    if use_trends:
        try:
            got, st = c.fetch_trends(db, token, cfg, now, getter=getter)
            trend_reqs = st["requests"]
            taken, skipped = c.select_trends(got, tc)
            print("Trend requests: %d made, %d from cache (refresh %d min)" % (
                st["requests"], st["cached"], tc["refresh_minutes"]))
            _print_trend_selection(got, taken, skipped)
            jobs += [(t["name"], "trend", t) for t in taken]
        except c.RateLimited as e:
            print("HTTP 429 on trends: %s. Run stopped, no retries." % c.reset_message(e.reset_ts))
            rc = 1
    if rc == 0:
        jobs += [(n["id"], "niche", n) for n in niches]
    for label, kind, obj in jobs:
        left = cap - c.reads_today(db, date)
        if left <= 0:
            print("Daily cap reached mid-run, stopping.")
            rc = 1
            break
        run_left = run_cap - total_new
        if run_left <= 0:
            print("Run cap reached: %d >= %d new posts. Run stopped." % (total_new, run_cap))
            rc = 1
            break
        try:
            fn = c.scan_trend if kind == "trend" else c.scan_niche
            r = fn(db, token, obj, cfg, now, getter=getter, cap_left=min(left, run_left))
        except c.RateLimited as e:
            print("HTTP 429 on %s '%s': %s. Run stopped, no retries." % (kind, label, c.reset_message(e.reset_ts)))
            rc = 1
            break
        except c.QueryTooLong as e:
            print("SKIP %s: %s" % (kind, e))
            continue
        except Exception as e:  # noqa: BLE001
            print("ERROR %s '%s': %s" % (kind, label, c.scrub(str(e), token)))
            rc = 1
            continue
        total_new += r["new"]
        rows.append((label, r))
    print("%-32s %6s %8s %8s %9s" % ("topic", "pages", "got", "new/day", "est $"))
    for label, r in rows:
        print("%-32s %6d %8d %8d %9.3f" % (label[:32], r["pages"], r["got"], r["new"], r["new"] * c.COST_PER_READ))
    run_cost = c.money(total_new, trend_reqs)
    print("This run: %d new paid reads ($%.3f) + %d trend requests ($%.2f) = $%.3f (run cap %d posts)" % (
        total_new, total_new * c.COST_PER_READ, trend_reqs, trend_reqs * c.COST_PER_TREND_REQUEST, run_cost, run_cap))
    t, tr = c.reads_today(db, date), c.trend_requests_on(db, date)
    print("Today (UTC %s): %d reads + %d trend requests = $%.3f" % (date, t, tr, c.money(t, tr)))
    return rc


def cmd_digest(args, now=None, db=None, cfg=None):
    cfg = cfg or c.load_config(args.config)
    now = now or c.utcnow()
    db = db or c.open_db()
    rows = c.latest_rows(db)
    l1, l2 = c.select_lists(rows, cfg, now)
    summary = c.select_summary(rows, cfg, now)
    text = c.render_digest(l1, l2, cfg, now, summary=summary, counts=c.topic_counts(db))
    out = args.out or os.path.join(c.HERE, "digests", now.strftime("%Y-%m-%d_%H") + ".md")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print("Digest written: %s (list1: %d, list2: %d posts; summary: %d + %d)" % (
        out, sum(map(len, l1.values())), sum(map(len, l2.values())), len(summary[0]), len(summary[1])))
    return 0


def cmd_check_ids(args, getter=c.http_get, token=None, db=None, now=None):
    ids, skipped = c.ids_from_csv(args.csv)
    print("IDs: %d valid, %d rows skipped ([?] or no link)" % (len(ids), skipped))
    if not ids:
        return 0
    token = token or _token_or_exit()
    if not token:
        return 2
    db = db or c.open_db()
    now = now or c.utcnow()
    date = now.strftime("%Y-%m-%d")
    print("%-20s %-16s %10s %12s %8s %10s %7s %8s" % (
        "id", "user", "followers", "impressions", "likes", "bookmarks", "like%", "ratio"))
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        try:
            data = c.api_get_json(c.make_url("/tweets", c.lookup_params(chunk)), token, getter)
        except c.RateLimited as e:
            print("HTTP 429: %s. Stopped." % c.reset_message(e.reset_ts))
            return 1
        except Exception as e:  # noqa: BLE001
            print("ERROR: " + c.scrub(str(e), token))
            return 1
        items = c.parse_response(data)
        c.log_reads(db, date, [x["id"] for x in items])
        db.commit()
        for it in items:
            imp = it["impressions"]
            pct = (100.0 * it["likes"] / imp) if imp else 0.0
            print("%-20s %-16s %10d %12d %8d %10d %6.2f%% %8.1f" % (
                it["id"], "@" + (it["username"] or "?"), it["followers"], imp, it["likes"],
                it["bookmarks"], pct, imp / max(it["followers"], 1)))
        got = {x["id"] for x in items}
        for m in chunk:
            if m not in got:
                print("%-20s not returned (deleted/protected/invalid)" % m)
    return 0


def cmd_cost(args, now=None, db=None):
    from datetime import timedelta
    now = now or c.utcnow()
    db = db or c.open_db()
    today = now.strftime("%Y-%m-%d")
    wk = (now - timedelta(days=6)).strftime("%Y-%m-%d")
    t, w = c.reads_today(db, today), c.reads_since(db, wk)
    tt, tw = c.trend_requests_on(db, today), c.trend_requests_since(db, wk)
    print("Today (UTC %s): %d reads + %d trend requests = $%.3f" % (today, t, tt, c.money(t, tt)))
    print("Last 7 days (from %s): %d reads + %d trend requests = $%.3f" % (wk, w, tw, c.money(w, tw)))
    print("(local estimate: 1 read per unique post per UTC day x $0.005; $0.01 per trends request)")
    return 0


NOTIFY_FIXTURE = os.path.join(c.HERE, "tests", "fixtures", "notify_sample.json")


def _load_notify_fixture(path):
    """Mock data for notify --dry-run: in-memory DB. Returns (db, now, already_notified_ids)."""
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    now = c.parse_iso(raw["now"])
    db = c.open_db(":memory:")
    for tp in raw["topics"]:
        items = []
        for p in tp["posts"]:
            items.append({
                "id": str(p["id"]), "author_id": "u_" + p["username"], "username": p["username"],
                "name": p["username"], "followers": p["followers"], "text": p["text"],
                "created_at": c.iso(now - timedelta(hours=p["age_hours"])), "lang": "en",
                "media_type": p.get("media_type"), "impressions": p["impressions"], "likes": p["likes"],
                "reposts": 0, "replies": 0, "quotes": 0, "bookmarks": p["bookmarks"]})
        c.save_items(db, None, items, c.iso(now), "trend", tp["topic"])
        c.save_topic_meta(db, tp["topic"], tp.get("tweet_count"), c.iso(now))
    for pid in raw.get("already_notified", []):
        db.execute("INSERT INTO notified(post_id,list,sent_at,message_id) VALUES(?,?,?,?)",
                   (str(pid), "list1", c.iso(now), 1))
    db.commit()
    return db, now, raw.get("already_notified", [])


def cmd_notify(args, now=None, db=None, cfg=None, creds=None, poster=tg.http_post,
               sleep=time.sleep, clock=time.monotonic):
    """Per-chat delivery log (chat_delivery): no row = queued, 'sending' = claimed, 'delivered',
    'unknown' = request may have reached Telegram (held, never resent blindly), 'legacy' = sent
    before per-chat accounting. Chats are independent; rc 1 if the primary chat stopped or an
    extra chat stopped on anything but 403 (bot blocked / not started). 'unknown' is checked
    automatically at the start of every run by message ids (_auto_verify)."""
    cfg = cfg or c.load_config(args.config)
    dry = getattr(args, "dry_run", False)
    fixture = getattr(args, "fixture", None)
    if fixture:
        if not dry:
            print("--fixture is allowed only with --dry-run")
            return 2
        db, now, _ = _load_notify_fixture(fixture)
    now = now or c.utcnow()
    token = chat = None
    if not dry:
        token, chat = creds if creds is not None else tg.load_creds()
        if not token or not chat:
            print("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not found (env or x_radar/.env). See .env.example.")
            return 2
    db = db or c.open_db()
    if dry:
        notified = {r[0] for r in db.execute("SELECT post_id FROM notified")}
        msgs, left = tg.build_issue(c.latest_rows(db), notified, c.topic_counts(db), cfg, now)
        if not msgs:
            print("Notify: no new posts, nothing to send.")
            return 0
        for i, (text, us) in enumerate(msgs, 1):
            print("----- [dry-run] message %d/%d, %d chars, %d entries -----" % (i, len(msgs), tg.len16(text), len(us)))
            print(text)
        print("----- [dry-run] nothing sent, nothing marked; %d eligible posts did not fit the limits -----" % left)
        return 0
    chats = tg.chat_ids(chat)
    _seed_chats(db, chats)
    _expire_sending(db, now)
    log = lambda m: print(tg.tg_scrub(m, token))  # noqa: E731
    senders = {cid: tg.Sender(token, cid, poster=poster, sleep=sleep, clock=clock, log=log) for cid in chats}
    for cid in chats:
        _auto_verify(db, cid, senders[cid], now, primary=cid == chats[0])
    rows, counts = c.latest_rows(db), c.topic_counts(db)
    plans = {}
    for cid in chats:
        done = {r[0] for r in db.execute("SELECT post_id FROM chat_delivery WHERE chat_id=?", (cid,))}
        plans[cid] = tg.build_issue(rows, done, counts, cfg, now)
    if not any(m for m, _ in plans.values()):
        print("Notify: no new posts, nothing to send.")
        return 0
    stats = {cid: {"msgs": 0, "posts": 0, "unknown": 0, "stop": None} for cid in chats}
    # Round-robin over chats: pacing is per chat, so chats do not wait for each other.
    for i in range(max(len(m) for m, _ in plans.values())):
        for cid in chats:
            msgs = plans[cid][0]
            st = stats[cid]
            if i >= len(msgs) or st["stop"] is not None:
                continue
            text, us = msgs[i]
            attempt = _claim(db, cid, us, now, text)
            if attempt is None:
                print("chat %s: message skipped, its posts are already claimed for this chat." % cid)
                continue
            try:
                mid = senders[cid].send(text)
            except tg.TgStop as e:
                st["stop"] = e
                if e.delivery_unknown:
                    # The request may have reached Telegram: never resend blindly.
                    _set_status(db, attempt, "unknown", error=tg.tg_scrub(e, token))
                    st["unknown"] += len(us)
                    print("chat %s: delivery result unknown, %d posts held until verified." % (cid, len(us)))
                else:
                    db.execute("DELETE FROM chat_delivery WHERE attempt_id=?", (attempt,))
                    db.commit()
                print("chat %s: STOPPED: %s" % (cid, tg.tg_scrub(e, token)))
                continue
            _set_status(db, attempt, "delivered", mid=mid,
                        notified=[(u["post_id"], u["list"]) for u in us] if cid == chats[0] else None)
            st["msgs"] += 1
            st["posts"] += len(us)
    rc = 0
    for cid in chats:
        st, left = stats[cid], plans[cid][1]
        line = "chat %s: sent %d messages (%d posts)" % (cid, st["msgs"], st["posts"])
        if st["unknown"]:
            line += "; %d posts delivery-unknown" % st["unknown"]
        if st["stop"] is not None:
            line += "; stopped, the rest stays queued for this chat"
            if cid == chats[0] or st["stop"].code != 403:
                rc = 1
        print(line + "; %d eligible posts did not fit the limits." % left)
    ok = sum(1 for cid in chats if stats[cid]["stop"] is None)
    if len(chats) > 1:
        print("Recipients: %d of %d chats got everything" % (ok, len(chats)))
    return rc


STALE_SENDING = timedelta(hours=1)


def _seed_chats(db, chats):
    """A chat seen for the first time inherits the old single log as 'legacy', so the switch to
    per-chat accounting does not resend history. Old reservations become 'unknown'. The old log
    kept message ids of the primary chat only, so only the primary gets them."""
    for cid in chats:
        if db.execute("SELECT 1 FROM delivery_chats WHERE chat_id=?", (cid,)).fetchone():
            continue
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM delivery_chats WHERE chat_id=?", (cid,)).fetchone():
            db.execute("INSERT INTO delivery_chats(chat_id,since) VALUES(?,?)", (cid, c.iso(c.utcnow())))
            db.execute("INSERT OR IGNORE INTO chat_delivery(chat_id,post_id,list,status,message_id,updated_at) "
                       "SELECT ?,post_id,list,'legacy',CASE WHEN ? THEN message_id END,COALESCE(sent_at,'') "
                       "FROM notified", (cid, cid == chats[0]))
            if cid == chats[0]:
                db.execute("INSERT OR IGNORE INTO bot_messages(chat_id,message_id,sent_at) "
                           "SELECT ?,message_id,MIN(sent_at) FROM notified WHERE message_id IS NOT NULL "
                           "GROUP BY message_id", (cid,))
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='notification_uncertain'").fetchone():
                db.execute("INSERT OR IGNORE INTO chat_delivery(chat_id,post_id,status,updated_at,error) "
                           "SELECT ?,post_id,'unknown',attempted_at,'reserved by the old notify' "
                           "FROM notification_uncertain", (cid,))
        db.commit()


def _expire_sending(db, now):
    """'sending' older than STALE_SENDING means the process died between send and record."""
    db.execute("BEGIN IMMEDIATE")
    db.execute("UPDATE chat_delivery SET status='unknown', error='process stopped between send and record' "
               "WHERE status='sending' AND updated_at < ?", (c.iso(now - STALE_SENDING),))
    db.commit()


def _claim(db, cid, us, now, text):
    """Atomically mark the message's posts 'sending' for this chat. None if any is already claimed.
    The attempt keeps its text and the last known bot message id (anchor) for later verification."""
    ids = [u["post_id"] for u in us]
    db.execute("BEGIN IMMEDIATE")
    taken = db.execute("SELECT 1 FROM chat_delivery WHERE chat_id=? AND post_id IN (%s) LIMIT 1" %
                       ",".join("?" for _ in ids), [cid] + ids).fetchone()
    if taken:
        db.rollback()
        return None
    attempt = uuid.uuid4().hex
    prev = db.execute("SELECT MAX(message_id) FROM bot_messages WHERE chat_id=?", (cid,)).fetchone()[0]
    db.execute("INSERT INTO delivery_attempts(attempt_id,chat_id,text,prev_mid,created_at) VALUES(?,?,?,?,?)",
               (attempt, cid, text, prev, c.iso(now)))
    db.executemany("INSERT INTO chat_delivery(chat_id,post_id,list,status,attempt_id,updated_at) "
                   "VALUES(?,?,?,'sending',?,?)", [(cid, u["post_id"], u["list"], attempt, c.iso(now)) for u in us])
    db.commit()
    return attempt


def _set_status(db, attempt, status, mid=None, error=None, notified=None):
    at = c.iso(c.utcnow())
    db.execute("BEGIN IMMEDIATE")
    db.execute("UPDATE chat_delivery SET status=?, message_id=COALESCE(?,message_id), error=?, updated_at=? "
               "WHERE attempt_id=?", (status, mid, error, at, attempt))
    if mid is not None:
        db.execute("INSERT OR IGNORE INTO bot_messages(chat_id,message_id,sent_at) "
                   "SELECT chat_id,?,? FROM delivery_attempts WHERE attempt_id=?", (mid, at, attempt))
    for pid, lst in notified or ():
        db.execute("INSERT OR IGNORE INTO notified(post_id,list,sent_at,message_id) VALUES(?,?,?,?)",
                   (pid, lst, at, mid))
    db.commit()


def _resolve(db, chat_id, post_ids, verdict, mid=None, primary=False):
    """verdict 'found' -> delivered, 'absent' -> back to queue; anything else leaves 'unknown'."""
    marks = ",".join("?" for _ in post_ids)
    db.execute("BEGIN IMMEDIATE")
    if verdict == "found":
        db.execute("UPDATE chat_delivery SET status='delivered', message_id=COALESCE(?,message_id), error=NULL, "
                   "updated_at=? WHERE chat_id=? AND status='unknown' AND post_id IN (%s)" % marks,
                   [mid, c.iso(c.utcnow()), chat_id] + post_ids)
        if mid is not None:
            db.execute("INSERT OR IGNORE INTO bot_messages(chat_id,message_id,sent_at) VALUES(?,?,?)",
                       (chat_id, mid, c.iso(c.utcnow())))
        if primary:
            db.execute("INSERT OR IGNORE INTO notified(post_id,list,sent_at,message_id) "
                       "SELECT post_id,COALESCE(list,'list1'),updated_at,message_id FROM chat_delivery "
                       "WHERE chat_id=? AND post_id IN (%s)" % marks, [chat_id] + post_ids)
    elif verdict == "absent":
        db.execute("DELETE FROM chat_delivery WHERE chat_id=? AND status='unknown' AND post_id IN (%s)" % marks,
                   [chat_id] + post_ids)
    db.commit()


def _unknown_groups(db, chat_id):
    """-> [(attempt_id or post_id, [post_ids])] of unknown deliveries for the chat."""
    groups = {}
    for pid, attempt in db.execute("SELECT post_id, attempt_id FROM chat_delivery "
                                   "WHERE chat_id=? AND status='unknown' ORDER BY post_id", (chat_id,)):
        groups.setdefault(attempt or pid, []).append(pid)
    return list(groups.items())


PROBE_WINDOW = 10     # ids probed after the anchor when no later bot message is known
PROBE_TAIL = 3        # ...and the last ones must be empty: that is the end of the chat
PROBE_MAX_AGE = timedelta(hours=40)  # bot messages stay editable; keep well inside Telegram's 48 h


def _auto_verify(db, cid, sender, now, primary=False):
    """Resolve 'unknown' deliveries of one chat by message ids, without visible changes.

    In a private chat message ids grow by one per message (ours and the user's). Every attempt
    stores the last known bot message id before it (anchor A). Ids after A that are not our
    recorded messages are probed: if none is a bot message, the message never arrived -> queue
    again; if there are exactly as many bot messages as unknown attempts, each is compared by
    re-sending the same text as an edit ('not modified' = it is ours). Anything else stays
    unknown for a manual check (x_radar delivery)."""
    rows = db.execute("SELECT DISTINCT a.attempt_id, a.text, a.prev_mid, a.created_at FROM delivery_attempts a "
                      "JOIN chat_delivery d ON d.attempt_id=a.attempt_id "
                      "WHERE a.chat_id=? AND d.status='unknown' ORDER BY a.created_at, a.attempt_id",
                      (cid,)).fetchall()
    groups = {}
    for att, text, prev, created in rows:
        groups.setdefault(prev, []).append((att, text, created))
    for anchor, atts in groups.items():
        verdict = _verify_gap(db, cid, sender, now, anchor, atts)
        if verdict is None:
            print("chat %s: %d unknown deliveries could not be confirmed automatically; held, check by hand "
                  "(x_radar delivery)." % (cid, len(atts)))
            continue
        for att, mid, how in verdict:
            ids = [r[0] for r in db.execute("SELECT post_id FROM chat_delivery WHERE attempt_id=? AND "
                                            "status='unknown'", (att,))]
            _resolve(db, cid, ids, how, mid, primary=primary)
            print("chat %s: unknown delivery checked: %s" % (
                cid, "message %s is in the chat, not resent" % mid if how == "found"
                else "message is not in the chat, %d posts queued again" % len(ids)))


def _verify_gap(db, cid, sender, now, anchor, atts):
    """-> [(attempt_id, message_id, 'found'|'absent')] or None when not certain."""
    if anchor is None or any(now - c.parse_iso(cr) > PROBE_MAX_AGE for _, _, cr in atts):
        return None
    known = {r[0] for r in db.execute("SELECT message_id FROM bot_messages WHERE chat_id=?", (cid,))}
    upper = min((m for m in known if m > anchor), default=None)
    if upper is not None and upper - anchor - 1 > PROBE_WINDOW:
        return None
    ids = range(anchor + 1, upper if upper is not None else anchor + PROBE_WINDOW + 1)
    owner = {}
    for mid in ids:
        if mid in known:
            continue
        owner[mid] = tg.probe_owner(sender, mid)
        if owner[mid] is None:
            return None
    if upper is None and any(owner.get(m) != "missing" for m in list(ids)[-PROBE_TAIL:]):
        return None  # the chat may continue past the window
    bots = sorted(m for m, o in owner.items() if o == "bot")
    if not bots:
        return [(att, None, "absent") for att, _, _ in atts]
    if len(bots) != len(atts):
        return None
    out = []
    for (att, text, _), mid in zip(atts, bots):
        r = tg.probe_text(sender, mid, text)
        if r is None:
            return None
        if r == "changed":
            print("chat %s: message %s was another bot message, it now holds the digest text." % (cid, mid))
        out.append((att, mid, "found"))
    return out


def cmd_delivery(args, db=None, creds=None):
    """Show unknown deliveries per chat, or resolve one group by hand after checking the chat."""
    db = db or c.open_db()
    primary = None
    if args.resolve:
        cid, key = args.resolve
        if not (args.found or args.absent):
            print("--resolve needs --found or --absent.")
            return 2
        ids = dict(_unknown_groups(db, cid)).get(key)
        if not ids:
            print("No unknown deliveries with id %s for chat %s." % (key, cid))
            return 2
        chat = creds[1] if creds is not None else tg.load_creds()[1]
        primary = (tg.chat_ids(chat) or [None])[0]
        _resolve(db, cid, ids, "found" if args.found else "absent", primary=cid == primary)
        print("chat %s: %d posts marked %s." % (cid, len(ids), "delivered" if args.found else "absent (queued again)"))
        return 0
    rows = db.execute("SELECT chat_id, status, COUNT(*) FROM chat_delivery GROUP BY chat_id, status "
                      "ORDER BY chat_id, status").fetchall()
    if not rows:
        print("No per-chat delivery records yet.")
        return 0
    for cid, status, n in rows:
        print("chat %s: %s %d" % (cid, status, n))
    for (cid,) in db.execute("SELECT DISTINCT chat_id FROM chat_delivery WHERE status='unknown' ORDER BY chat_id"):
        for key, ids in _unknown_groups(db, cid):
            print("unknown: chat %s id %s posts %s" % (cid, key, ",".join(ids)))
    return 0


def cmd_tg_setup(args, creds=None, poster=tg.http_post):
    token = (creds[0] if creds is not None else tg.load_creds()[0])
    if not token:
        print("TELEGRAM_BOT_TOKEN not found (env or x_radar/.env). See .env.example.")
        return 2
    try:
        chats = tg.setup_chats(token, poster)
    except tg.TgStop as e:
        print("tg-setup failed: %s" % tg.tg_scrub(e, token))
        return 1
    if not chats:
        print("No chats found. Send /start to the bot (for a group/channel: add the bot and write a message), then rerun.")
        return 0
    print("%-16s %-12s %s" % ("chat_id", "type", "name"))
    for ch in chats:
        print("%-16s %-12s %s" % (ch["id"], ch["type"], tg.tg_scrub(ch["name"], token)))
    print("Put the chosen id into x_radar/.env as TELEGRAM_CHAT_ID (this command writes nothing).")
    return 0


def cmd_tg_test(args, creds=None, poster=tg.http_post, sleep=time.sleep, clock=time.monotonic):
    token, chat = creds if creds is not None else tg.load_creds()
    if not token or not chat:
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not found (env or x_radar/.env). See .env.example.")
        return 2
    rc = 0
    for cid in tg.chat_ids(chat):
        sender = tg.Sender(token, cid, poster=poster, sleep=sleep, clock=clock, log=lambda m: print(tg.tg_scrub(m, token)))
        try:
            sender.send("<b>XRadar</b> · connection test: the bot is connected")
            print("tg-test: message sent to %s." % cid)
        except tg.TgStop as e:
            print("tg-test failed for %s: %s" % (cid, tg.tg_scrub(e, token)))
            rc = 1
    return rc


def cmd_run(args, **kw):
    """scan, then notify. A scan config/token error (rc 2) skips notify; a partial scan (rc 1) still notifies."""
    rc = cmd_scan(args)
    if rc == 2:
        return rc
    rc2 = cmd_notify(args, **kw)
    return rc2 or rc


def build_parser():
    p = argparse.ArgumentParser(prog="x_radar")
    p.add_argument("--config", default=None, help="path to config.json")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--niche", nargs="+", help="scan these niche ids (even if disabled), in addition to trends")
    s.add_argument("--niches", action="store_true", help="also scan niches with enabled=true")
    s.add_argument("--no-trends", action="store_true", help="skip trends (niches only)")
    s.add_argument("--dry-run", action="store_true")
    d = sub.add_parser("digest")
    d.add_argument("--out")
    k = sub.add_parser("check-ids")
    k.add_argument("--csv", required=True)
    sub.add_parser("cost")
    n = sub.add_parser("notify")
    n.add_argument("--dry-run", action="store_true", help="print messages, send and mark nothing")
    n.add_argument("--fixture", help="mock data JSON (only with --dry-run)")
    v = sub.add_parser("delivery", help="per-chat delivery log; resolve unknown deliveries by hand")
    v.add_argument("--resolve", nargs=2, metavar=("CHAT_ID", "ID"), help="group id from the listing")
    g = v.add_mutually_exclusive_group()
    g.add_argument("--found", action="store_true", help="message is in the chat: mark delivered")
    g.add_argument("--absent", action="store_true", help="message is surely not in the chat: queue again")
    sub.add_parser("tg-setup")
    sub.add_parser("tg-test")
    r = sub.add_parser("run", help="scan, then notify")
    r.add_argument("--niche", nargs="+")
    r.add_argument("--niches", action="store_true")
    r.add_argument("--no-trends", action="store_true")
    r.add_argument("--dry-run", action="store_true")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    return {"scan": cmd_scan, "digest": cmd_digest, "check-ids": cmd_check_ids,
            "cost": cmd_cost, "notify": cmd_notify, "tg-setup": cmd_tg_setup,
            "tg-test": cmd_tg_test, "run": cmd_run, "delivery": cmd_delivery}[args.cmd](args)
