"""Config, token, API client, storage, selection, formatting."""
import csv
import json
import os
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
API_BASE = "https://api.x.com/2"
MAX_QUERY_LEN = 512
COST_PER_READ = 0.005
COST_PER_TREND_REQUEST = 0.01

TWEET_FIELDS = "public_metrics,created_at,author_id,lang,attachments"
EXPANSIONS = "author_id,attachments.media_keys"
USER_FIELDS = "public_metrics,username,name"
MEDIA_FIELDS = "type"


class RateLimited(Exception):
    def __init__(self, reset_ts):
        self.reset_ts = reset_ts
        super().__init__("HTTP 429")


class QueryTooLong(Exception):
    pass


# ---------- config / token ----------
def load_config(path=None):
    with open(path or os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        return json.load(f)


def load_env_var(name, env=None, env_file=None):
    """Value of `name` from the environment, else from x_radar/.env (KEY=value lines). None if absent."""
    env = os.environ if env is None else env
    v = env.get(name)
    if v:
        return v.strip()
    p = env_file or os.path.join(HERE, ".env")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith(name + "="):
                    v = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if v:
                        return v
    return None


def load_token(env=None, env_file=None):
    return load_env_var("X_BEARER_TOKEN", env, env_file)


def scrub(text, token):
    if token:
        text = text.replace(token, "***")
        text = text.replace(urllib.parse.quote(token, safe=""), "***")
    return re.sub(r"(?i)bearer\s+[A-Za-z0-9%_\-\.=]+", "Bearer ***", text)


# ---------- time ----------
def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


# ---------- query / requests ----------
def build_query(niche, cfg):
    q = "(%s) lang:%s -is:retweet -is:reply min_likes:%d" % (
        niche["keywords"], cfg.get("lang", "en"), cfg["min_likes"])
    if len(q) > MAX_QUERY_LEN:
        raise QueryTooLong("niche '%s': query is %d chars (max %d)" % (niche["id"], len(q), MAX_QUERY_LEN))
    return q


def search_params(niche, cfg, now, next_token=None):
    p = {
        "query": build_query(niche, cfg),
        "start_time": iso(now - timedelta(hours=24)),
        "max_results": "100",
        "sort_order": cfg.get("niche_sort_order", "recency"),
        "tweet.fields": TWEET_FIELDS,
        "expansions": EXPANSIONS,
        "user.fields": USER_FIELDS,
        "media.fields": MEDIA_FIELDS,
    }
    if next_token:
        p["next_token"] = next_token
    return p


# ---------- trends ----------
TRENDS_DEFAULTS = {
    "woeids": [23424977, 1],
    "max_trends": 30,
    "use_top_n": 10,
    "refresh_minutes": 60,
    "max_results_per_trend": 100,
    "max_pages_per_trend": 1,
    "sort_order": "relevancy",
    "blocklist": [],
}


def trends_cfg(cfg):
    out = dict(TRENDS_DEFAULTS)
    out.update(cfg.get("trends") or {})
    return out


def _to_count(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):
        try:
            return int(float(v.replace(",", "").strip()))
        except ValueError:
            return None
    return None


def parse_trends(data):
    """API JSON -> [{'name', 'tweet_count'|None}]. Tolerates trend_name/name, tweet_count/post_count, gaps."""
    rows = data.get("data") if isinstance(data, dict) else None
    out = []
    for t in rows if isinstance(rows, list) else []:
        if isinstance(t, str):
            name, cnt = t, None
        elif isinstance(t, dict):
            name = t.get("trend_name") or t.get("name")
            cnt = _to_count(t.get("tweet_count", t.get("post_count")))
            if cnt is None:
                cnt = _to_count(t.get("post_count"))
        else:
            continue
        if not isinstance(name, str) or not name.strip():
            continue
        out.append({"name": name.strip(), "tweet_count": cnt})
    return out


def trend_key(name):
    return re.sub(r"\s+", " ", name.strip().lstrip("#").strip()).lower()


def merge_trends(lists):
    """Union of several trend lists: dedup ignoring case and '#', sort by tweet_count desc, no count last."""
    seen = {}
    order = []
    for lst in lists:
        for t in lst:
            k = trend_key(t["name"])
            if not k:
                continue
            if k not in seen:
                seen[k] = dict(t)
                order.append(k)
            else:
                cur = seen[k]
                a, b = cur["tweet_count"], t["tweet_count"]
                if b is not None and (a is None or b > a):
                    seen[k] = dict(t)
    items = [seen[k] for k in order]
    items.sort(key=lambda t: (t["tweet_count"] is None, -(t["tweet_count"] or 0)))
    return items


def blocked_by(name, blocklist):
    """Returns the matching blocklist entry or None. Entry = case-insensitive substring;
    entry starting with '=' = whole word (no letters directly before/after), for short words like ICE."""
    low = name.lower()
    for entry in blocklist:
        e = entry.strip()
        if not e:
            continue
        if e.startswith("="):
            w = e[1:].strip().lower()
            if w and re.search(r"(?<![^\W\d_])" + re.escape(w) + r"(?![^\W\d_])", low):
                return entry
        elif e.lower() in low:
            return entry
    return None


def select_trends(trends, tcfg):
    """Returns (taken, skipped). skipped = [(trend, blocklist entry)]. taken is cut to use_top_n."""
    taken, skipped = [], []
    for t in trends:
        hit = blocked_by(t["name"], tcfg["blocklist"])
        if hit:
            skipped.append((t, hit))
        else:
            taken.append(t)
    return taken[:tcfg["use_top_n"]], skipped


def trend_phrase(name):
    """Hashtag / single word as is, otherwise a quoted phrase. Inner quotes are removed."""
    n = re.sub(r'["\u201c\u201d\u201e\u00ab\u00bb\\]', " ", name)
    n = re.sub(r"\s+", " ", n).strip()
    if not n:
        return None
    if " " not in n and re.fullmatch(r"#?\w+", n) and n.upper() not in ("OR", "AND", "NOT"):
        return n
    return '"%s"' % n


def build_trend_query(name, cfg):
    ph = trend_phrase(name)
    if ph is None:
        raise QueryTooLong("trend '%s': empty after cleanup" % name)
    q = "%s lang:%s -is:retweet -is:reply min_likes:%d" % (ph, cfg.get("lang", "en"), cfg["min_likes"])
    if len(q) > MAX_QUERY_LEN:
        raise QueryTooLong("trend '%s': query is %d chars (max %d)" % (name, len(q), MAX_QUERY_LEN))
    return q


def trend_search_params(name, cfg, now, next_token=None):
    tc = trends_cfg(cfg)
    p = {
        "query": build_trend_query(name, cfg),
        "start_time": iso(now - timedelta(hours=24)),
        "max_results": str(tc["max_results_per_trend"]),
        "sort_order": tc["sort_order"],
        "tweet.fields": TWEET_FIELDS,
        "expansions": EXPANSIONS,
        "user.fields": USER_FIELDS,
        "media.fields": MEDIA_FIELDS,
    }
    if next_token:
        p["next_token"] = next_token
    return p


def trends_url(woeid, tcfg):
    return make_url("/trends/by/woeid/%d" % int(woeid), {"max_trends": tcfg["max_trends"]})


def load_trend_fixture(path, woeids):
    """Dry-run source. Fixture = {"<woeid>": <API response>, ...} or a single API response for all woeids."""
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    if "data" in raw:
        return [parse_trends(raw)]
    return [parse_trends(raw.get(str(w), {})) for w in woeids]


def lookup_params(ids):
    return {
        "ids": ",".join(ids),
        "tweet.fields": TWEET_FIELDS,
        "expansions": EXPANSIONS,
        "user.fields": USER_FIELDS,
        "media.fields": MEDIA_FIELDS,
    }


def make_url(path, params):
    return API_BASE + path + "?" + urllib.parse.urlencode(params)


def http_get(url, token):
    """Real network call. Returns (status, headers_dict_lowercase, body_text)."""
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token,
                                               "User-Agent": "x-radar/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        return e.code, {k.lower(): v for k, v in e.headers.items()}, body


def api_get_json(url, token, getter=http_get):
    """Returns parsed JSON. Raises RateLimited on 429; RuntimeError(status, scrubbed body) otherwise."""
    status, headers, body = getter(url, token)
    if status == 429:
        try:
            reset = int(headers.get("x-rate-limit-reset", ""))
        except ValueError:
            reset = None
        raise RateLimited(reset)
    if status != 200:
        raise RuntimeError("HTTP %s: %s" % (status, scrub(body, token)[:1000]))
    return json.loads(body)


def reset_message(reset_ts):
    if reset_ts is None:
        return "x-rate-limit-reset header missing"
    dt = datetime.fromtimestamp(reset_ts, timezone.utc)
    return "limit resets at %s UTC (epoch %d)" % (dt.strftime("%Y-%m-%d %H:%M:%S"), reset_ts)


# ---------- storage ----------
SCHEMA = """
CREATE TABLE IF NOT EXISTS posts(
  id TEXT PRIMARY KEY, niche TEXT, author_id TEXT, text TEXT, created_at TEXT,
  lang TEXT, media_type TEXT, url TEXT, source TEXT, topic TEXT);
CREATE TABLE IF NOT EXISTS users(
  id TEXT PRIMARY KEY, username TEXT, name TEXT, followers_count INTEGER, updated_at TEXT);
CREATE TABLE IF NOT EXISTS snapshots(
  post_id TEXT, fetched_at TEXT, impressions INTEGER, likes INTEGER, reposts INTEGER,
  replies INTEGER, quotes INTEGER, bookmarks INTEGER, followers_at_fetch INTEGER);
CREATE INDEX IF NOT EXISTS idx_snap_post ON snapshots(post_id, fetched_at);
CREATE TABLE IF NOT EXISTS reads_log(
  utc_date TEXT, post_id TEXT, UNIQUE(utc_date, post_id));
CREATE TABLE IF NOT EXISTS trend_requests(utc_date TEXT PRIMARY KEY, n INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS trends_cache(
  woeid INTEGER PRIMARY KEY, fetched_at TEXT, max_trends INTEGER, payload TEXT);
CREATE TABLE IF NOT EXISTS topic_meta(topic TEXT PRIMARY KEY, tweet_count INTEGER, updated_at TEXT);
CREATE TABLE IF NOT EXISTS notified(
  post_id TEXT PRIMARY KEY, list TEXT NOT NULL, sent_at TEXT, message_id INTEGER);
CREATE TABLE IF NOT EXISTS chat_delivery(
  chat_id TEXT NOT NULL, post_id TEXT NOT NULL, list TEXT, status TEXT NOT NULL, attempt_id TEXT,
  message_id INTEGER, updated_at TEXT NOT NULL, error TEXT, PRIMARY KEY(chat_id, post_id));
CREATE INDEX IF NOT EXISTS idx_delivery_attempt ON chat_delivery(attempt_id);
CREATE TABLE IF NOT EXISTS delivery_chats(chat_id TEXT PRIMARY KEY, since TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS delivery_attempts(
  attempt_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, text TEXT NOT NULL, prev_mid INTEGER, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_messages(
  chat_id TEXT NOT NULL, message_id INTEGER NOT NULL, sent_at TEXT, PRIMARY KEY(chat_id, message_id));
"""


def open_db(path=None):
    db = sqlite3.connect(path or os.path.join(HERE, "x_radar.db"))
    db.executescript(SCHEMA)
    cols = {r[1] for r in db.execute("PRAGMA table_info(posts)")}
    for col in ("source", "topic"):  # migrate DBs created before trend mode
        if col not in cols:
            db.execute("ALTER TABLE posts ADD COLUMN %s TEXT" % col)
    db.execute("UPDATE posts SET source='niche' WHERE source IS NULL")
    db.execute("UPDATE posts SET topic=niche WHERE topic IS NULL")
    db.commit()
    return db


def parse_response(data):
    """Normalise API JSON -> list of dicts with post+user+metrics."""
    inc = data.get("includes", {}) or {}
    users = {u["id"]: u for u in inc.get("users", [])}
    media = {m["media_key"]: m.get("type") for m in inc.get("media", [])}
    out = []
    for t in data.get("data", []) or []:
        pm = t.get("public_metrics", {}) or {}
        u = users.get(t.get("author_id"), {})
        keys = (t.get("attachments") or {}).get("media_keys") or []
        types = [media.get(k) for k in keys if media.get(k)]
        mt = "video" if any(x in ("video", "animated_gif") for x in types) else (types[0] if types else None)
        out.append({
            "id": t["id"], "author_id": t.get("author_id"), "text": t.get("text", ""),
            "created_at": t.get("created_at"), "lang": t.get("lang"), "media_type": mt,
            "username": u.get("username"), "name": u.get("name"),
            "followers": (u.get("public_metrics") or {}).get("followers_count", 0),
            "impressions": pm.get("impression_count", 0), "likes": pm.get("like_count", 0),
            "reposts": pm.get("retweet_count", 0), "replies": pm.get("reply_count", 0),
            "quotes": pm.get("quote_count", 0), "bookmarks": pm.get("bookmark_count", 0),
        })
    return out


def post_url(username, pid):
    return "https://x.com/%s/status/%s" % (username or "i", pid)


def log_reads(db, utc_date, ids):
    """Insert ids into reads_log; return number of NEW (paid) ones."""
    new = 0
    for i in ids:
        cur = db.execute("INSERT OR IGNORE INTO reads_log(utc_date, post_id) VALUES(?,?)", (utc_date, i))
        new += cur.rowcount
    return new


def save_items(db, niche_id, items, fetched_at, source="niche", topic=None):
    """niche_id: niche id for source='niche', None for trends. topic defaults to niche_id."""
    topic = topic if topic is not None else niche_id
    for it in items:
        if it["author_id"]:
            db.execute("""INSERT INTO users(id,username,name,followers_count,updated_at) VALUES(?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET username=excluded.username,name=excluded.name,
                followers_count=excluded.followers_count,updated_at=excluded.updated_at""",
                       (it["author_id"], it["username"], it["name"], it["followers"], fetched_at))
        db.execute("""INSERT INTO posts(id,niche,author_id,text,created_at,lang,media_type,url,source,topic)
            VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET text=excluded.text,
            media_type=excluded.media_type""",
                   (it["id"], niche_id, it["author_id"], it["text"], it["created_at"], it["lang"],
                    it["media_type"], post_url(it["username"], it["id"]), source, topic))
        db.execute("""INSERT INTO snapshots(post_id,fetched_at,impressions,likes,reposts,replies,quotes,
            bookmarks,followers_at_fetch) VALUES(?,?,?,?,?,?,?,?,?)""",
                   (it["id"], fetched_at, it["impressions"], it["likes"], it["reposts"], it["replies"],
                    it["quotes"], it["bookmarks"], it["followers"]))
    db.commit()


def save_topic_meta(db, topic, tweet_count, when):
    db.execute("""INSERT INTO topic_meta(topic,tweet_count,updated_at) VALUES(?,?,?)
        ON CONFLICT(topic) DO UPDATE SET tweet_count=excluded.tweet_count,updated_at=excluded.updated_at""",
               (topic, tweet_count, when))
    db.commit()


def topic_counts(db):
    return {t: n for t, n in db.execute("SELECT topic, tweet_count FROM topic_meta")}


def add_trend_requests(db, utc_date, n=1):
    db.execute("""INSERT INTO trend_requests(utc_date,n) VALUES(?,?)
        ON CONFLICT(utc_date) DO UPDATE SET n=n+excluded.n""", (utc_date, n))
    db.commit()


def trend_requests_on(db, utc_date):
    r = db.execute("SELECT n FROM trend_requests WHERE utc_date=?", (utc_date,)).fetchone()
    return r[0] if r else 0


def trend_requests_since(db, from_date):
    return db.execute("SELECT COALESCE(SUM(n),0) FROM trend_requests WHERE utc_date>=?", (from_date,)).fetchone()[0]


def money(reads, trend_reqs):
    return reads * COST_PER_READ + trend_reqs * COST_PER_TREND_REQUEST


def reads_today(db, utc_date):
    return db.execute("SELECT COUNT(*) FROM reads_log WHERE utc_date=?", (utc_date,)).fetchone()[0]


def reads_since(db, from_date):
    return db.execute("SELECT COUNT(*) FROM reads_log WHERE utc_date>=?", (from_date,)).fetchone()[0]


# ---------- scan ----------
def _scan_pages(db, token, label, params_fn, max_pages, now, getter, log, cap_left, save_fn):
    date = now.strftime("%Y-%m-%d")
    fetched_at = iso(now)
    pages = got = new = 0
    nt = None
    while pages < max_pages:
        if cap_left is not None and new >= cap_left:
            log("  [%s] read cap reached, stopping" % label)
            break
        url = make_url("/tweets/search/recent", params_fn(nt))
        data = api_get_json(url, token, getter)
        pages += 1
        items = parse_response(data)
        got += len(items)
        new += log_reads(db, date, [i["id"] for i in items])
        save_fn(items, fetched_at)
        nt = (data.get("meta") or {}).get("next_token")
        if not nt:
            break
    return {"pages": pages, "got": got, "new": new}


def scan_niche(db, token, niche, cfg, now, getter=http_get, log=print, cap_left=None):
    """Returns dict(pages, got, new). Propagates RateLimited."""
    return _scan_pages(db, token, niche["id"], lambda nt: search_params(niche, cfg, now, nt),
                       cfg["max_pages_per_niche"], now, getter, log, cap_left,
                       lambda items, at: save_items(db, niche["id"], items, at, "niche", niche["id"]))


def scan_trend(db, token, trend, cfg, now, getter=http_get, log=print, cap_left=None):
    """trend = {'name', 'tweet_count'}. Posts stored with source='trend', topic=name."""
    tc = trends_cfg(cfg)
    name = trend["name"]
    r = _scan_pages(db, token, name, lambda nt: trend_search_params(name, cfg, now, nt),
                    tc["max_pages_per_trend"], now, getter, log, cap_left,
                    lambda items, at: save_items(db, None, items, at, "trend", name))
    save_topic_meta(db, name, trend.get("tweet_count"), iso(now))
    return r


def fetch_trends(db, token, cfg, now, getter=http_get, log=print):
    """Trends for all woeids, cached in DB for refresh_minutes. Each real request is counted ($0.01).
    Returns (merged_trends, {'requests', 'cached'}). Propagates RateLimited."""
    tc = trends_cfg(cfg)
    date = now.strftime("%Y-%m-%d")
    lists, stats = [], {"requests": 0, "cached": 0}
    for w in tc["woeids"]:
        row = db.execute("SELECT fetched_at, max_trends, payload FROM trends_cache WHERE woeid=?", (w,)).fetchone()
        if row and row[1] == tc["max_trends"]:
            age = (now - parse_iso(row[0])).total_seconds() / 60.0
            if 0 <= age < tc["refresh_minutes"]:
                lists.append(json.loads(row[2]))
                stats["cached"] += 1
                continue
        try:
            data = api_get_json(trends_url(w, tc), token, getter)
        except RateLimited:
            raise
        except Exception as e:  # noqa: BLE001
            log("ERROR trends woeid %s: %s" % (w, scrub(str(e), token)))
            continue
        add_trend_requests(db, date)
        stats["requests"] += 1
        parsed = parse_trends(data)
        db.execute("""INSERT INTO trends_cache(woeid,fetched_at,max_trends,payload) VALUES(?,?,?,?)
            ON CONFLICT(woeid) DO UPDATE SET fetched_at=excluded.fetched_at,max_trends=excluded.max_trends,
            payload=excluded.payload""", (w, iso(now), tc["max_trends"], json.dumps(parsed)))
        db.commit()
        lists.append(parsed)
    return merge_trends(lists), stats


# ---------- selection ----------
def latest_rows(db):
    q = """SELECT p.id,p.niche,p.author_id,p.text,p.created_at,p.media_type,p.url,
                  u.username,s.impressions,s.likes,s.bookmarks,s.followers_at_fetch,s.fetched_at,
                  COALESCE(p.topic,p.niche),COALESCE(p.source,'niche')
           FROM posts p
           JOIN snapshots s ON s.rowid=(SELECT s2.rowid FROM snapshots s2 WHERE s2.post_id=p.id
                                         ORDER BY s2.fetched_at DESC, s2.rowid DESC LIMIT 1)
           LEFT JOIN users u ON u.id=p.author_id"""
    cols = ["id", "niche", "author_id", "text", "created_at", "media_type", "url", "username",
            "impressions", "likes", "bookmarks", "followers", "fetched_at", "topic", "source"]
    return [dict(zip(cols, r)) for r in db.execute(q)]


def age_hours(row, now):
    return (now - parse_iso(row["created_at"])).total_seconds() / 3600.0


def ratio_of(row):
    return row["impressions"] / max(row["followers"], 1)


def eligible(rows, cfg, now):
    """All rows passing list1 / list2 thresholds, untruncated, unsorted."""
    c1, c2 = cfg["list1"], cfg["list2"]
    blocklist = cfg.get("trends", {}).get("blocklist", [])
    # a niche may lower/raise list1 min_views for itself ("list1_min_views" in its config entry)
    views1 = {n["id"]: n["list1_min_views"] for n in cfg.get("niches", []) if "list1_min_views" in n}
    a, b = [], []
    for r in rows:
        if blocked_by("%s %s" % (r.get("text") or "", r.get("username") or ""), blocklist):
            continue
        age = age_hours(r, now)
        min1 = views1.get(r.get("topic"), c1["min_views"])
        if (c1.get("min_followers", 0) <= r["followers"] <= c1["max_followers"] and r["impressions"] >= min1
                and ratio_of(r) >= c1["min_ratio"] and age <= c1["max_age_hours"]):
            a.append(r)
        if r["impressions"] >= c2["min_views"] and age <= c2["max_age_hours"]:
            b.append(r)
    return a, b


def select_lists(rows, cfg, now):
    """Per-topic lists: ({topic: rows by ratio desc, top_n}, {topic: rows by views desc, top_n})."""
    c1, c2 = cfg["list1"], cfg["list2"]
    n1 = c1.get("top_n_per_topic", c1.get("top_n_per_niche", 7))
    a, b = eligible(rows, cfg, now)
    l1, l2 = {}, {}
    for r in a:
        l1.setdefault(r["topic"], []).append(r)
    for r in b:
        l2.setdefault(r["topic"], []).append(r)
    for k in l1:
        l1[k].sort(key=ratio_of, reverse=True)
        l1[k] = l1[k][:n1]
    for k in l2:
        l2[k].sort(key=lambda r: r["impressions"], reverse=True)
        l2[k] = l2[k][:c2["top_n"]]
    return l1, l2


def select_summary(rows, cfg, now):
    """Cross-topic lists: top by ratio from list1 and top by views from list2 (summary_top_n each)."""
    n = cfg.get("summary_top_n", 20)
    a, b = eligible(rows, cfg, now)
    a.sort(key=ratio_of, reverse=True)
    b.sort(key=lambda r: r["impressions"], reverse=True)
    return a[:n], b[:n]


# ---------- formatting ----------
def fmt_num(n):
    n = int(n)
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        v = round(n / 1000, 1) if n < 100_000 else round(n / 1000)
        if v < 1000:
            s = ("%.1f" % v).replace(".", ",") if n < 100_000 else str(int(v))
            return s.replace(",0", "") + "k"
        n = 1_000_000
    v = round(n / 1_000_000, 1)
    return ("%.1f" % v).replace(".", ",").replace(",0", "") + "M"


def fmt_ratio(r):
    return str(int(r))  # integer, as in X Radar: ×16, ×424


def hook(text, limit=120):
    line = next((l.strip() for l in (text or "").splitlines() if l.strip()), "")
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def fmt_kind(mt):
    return "video" if mt in ("video", "animated_gif") else ("photo" if mt == "photo" else "text")


def _row_lines(out, i, r, with_ratio, topic_tag=False):
    tail = " (×%s)" % fmt_ratio(ratio_of(r)) if with_ratio else ""
    out.append("%d. @%s · %s → %s%s" % (i, r["username"] or "?", fmt_num(r["followers"]),
                                        fmt_num(r["impressions"]), tail))
    pre = "[%s] " % r["topic"] if topic_tag and r.get("topic") else ""
    out.append("   %s%s" % (pre, hook(r["text"])))
    out.append("   %s · %s" % (fmt_kind(r["media_type"]), r["url"]))


def render_digest(l1, l2, cfg, now, summary=None, counts=None):
    """l1/l2 = per-topic dicts; summary = (top_ratio_rows, top_views_rows) or None; counts = {topic: tweet_count}."""
    names = {n["id"]: n["name"] for n in cfg.get("niches", [])}
    niche_order = [n["id"] for n in cfg.get("niches", [])]
    counts = counts or {}
    out = ["# X Radar %s UTC" % now.strftime("%Y-%m-%d %H:00"), ""]

    def topic_order(lst):
        ts = list(lst)
        trends = [t for t in ts if t not in names]
        trends.sort(key=lambda t: (counts.get(t) is None, -(counts.get(t) or 0), t.lower()))
        return trends + [t for t in niche_order if t in lst]

    def flat(title, rows, ratio_label):
        out.append("## " + title)
        out.append("")
        if not rows:
            out.append("_пусто_")
            out.append("")
            return
        for i, r in enumerate(rows, 1):
            _row_lines(out, i, r, ratio_label, topic_tag=True)
        out.append("")

    def section(title, lst, ratio_label):
        out.append("## " + title)
        out.append("")
        if not lst:
            out.append("_пусто_")
            out.append("")
            return
        for tp in topic_order(lst):
            rows = lst.get(tp)
            if not rows:
                continue
            head = names.get(tp, tp)
            if counts.get(tp) is not None:
                head += " (%s постов)" % fmt_num(counts[tp])
            out.append("### " + head)
            for i, r in enumerate(rows, 1):
                _row_lines(out, i, r, ratio_label)
            out.append("")

    if summary is not None:
        flat("Топ по × (все темы)", summary[0], True)
        flat("Начинает залетать (все темы)", summary[1], False)
    section("Список 1: залетели у малых аккаунтов, по темам", l1, True)
    section("Список 2: начинает залетать, по темам", l2, False)
    return "\n".join(out)


# ---------- check-ids ----------
def ids_from_csv(path):
    ids, skipped = [], 0
    with open(path, encoding="utf-8-sig", newline="") as f:
        rd = csv.reader(f)
        header = next(rd)
        col = next((i for i, h in enumerate(header) if "ссылка" in h.lower() or "link" in h.lower()
                    or "url" in h.lower()), None)
        if col is None:
            raise ValueError("no link column in header: %s" % header)
        for row in rd:
            if col >= len(row):
                continue
            link = row[col]
            m = re.search(r"x\.com/[^/\s]+/status/(\d+)", link)
            if "[?]" in link or not m:
                skipped += 1
                continue
            if m.group(1) not in ids:
                ids.append(m.group(1))
    return ids, skipped
