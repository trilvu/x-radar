import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from x_radar import core as c
from x_radar import cli

NOW = datetime(2026, 10, 19, 12, 0, 0, tzinfo=timezone.utc)
TOKEN = "SECRET_TOKEN_abc123XYZ"
CFG = c.load_config()
# tests do not depend on the production values of config.json
CFG.update(max_pages_per_niche=5, niche_sort_order="recency")
CFG["list1"] = dict(CFG["list1"], min_followers=0)  # tests own thresholds; live config may differ


def ts(age_h=1.0, extra_min=0):
    return c.iso(NOW - timedelta(hours=age_h, minutes=extra_min))


def tweet(i, author, age_h=1, imp=10000, likes=100, media=None):
    t = {"id": str(i), "author_id": author, "text": "Hook line %s\nsecond" % i, "lang": "en",
         "created_at": ts(age_h), "public_metrics": {"impression_count": imp, "like_count": likes,
         "retweet_count": 1, "reply_count": 2, "quote_count": 3, "bookmark_count": 4}}
    if media:
        t["attachments"] = {"media_keys": [media]}
    return t


def user(i, name, followers):
    return {"id": str(i), "username": name, "name": name.upper(), "public_metrics": {"followers_count": followers}}


PAGE1 = {"data": [tweet(1, "10", imp=9000, media="m1"), tweet(2, "11", imp=100000)],
         "includes": {"users": [user(10, "small", 900), user(11, "big", 2000000)],
                      "media": [{"media_key": "m1", "type": "video"}]},
         "meta": {"next_token": "TOK2", "result_count": 2}}
PAGE2 = {"data": [tweet(3, "10", imp=5000, media="m2"), tweet(1, "10", imp=9500, media="m1")],
         "includes": {"users": [user(10, "small", 900)], "media": [{"media_key": "m1", "type": "video"},
                                                                   {"media_key": "m2", "type": "photo"}]},
         "meta": {"result_count": 2}}


def fake_getter(pages, calls):
    def g(url, token):
        calls.append(url)
        i = len(calls) - 1
        return 200, {}, json.dumps(pages[min(i, len(pages) - 1)])
    return g


def mkdb():
    return c.open_db(":memory:")


class Parse(unittest.TestCase):
    def test_parse(self):
        items = c.parse_response(PAGE1)
        self.assertEqual(len(items), 2)
        a = items[0]
        self.assertEqual((a["username"], a["followers"], a["impressions"], a["media_type"]),
                         ("small", 900, 9000, "video"))
        self.assertEqual(a["bookmarks"], 4)

    def test_scan_two_pages_dedup(self):
        db, calls = mkdb(), []
        niche = CFG["niches"][0]
        r = c.scan_niche(db, TOKEN, niche, CFG, NOW, getter=fake_getter([PAGE1, PAGE2], calls), log=lambda *_: None)
        self.assertEqual(r, {"pages": 2, "got": 4, "new": 3})  # id 1 repeated -> counted once
        self.assertIn("next_token=TOK2", calls[1])
        self.assertEqual(db.execute("select count(*) from posts").fetchone()[0], 3)
        self.assertEqual(db.execute("select count(*) from snapshots").fetchone()[0], 4)
        self.assertEqual(db.execute("select url from posts where id='1'").fetchone()[0],
                         "https://x.com/small/status/1")
        # second run same UTC day: nothing new paid
        r2 = c.scan_niche(db, TOKEN, niche, CFG, NOW, getter=fake_getter([PAGE1, PAGE2], []), log=lambda *_: None)
        self.assertEqual(r2["new"], 0)
        # next UTC day: paid again
        r3 = c.scan_niche(db, TOKEN, niche, CFG, NOW + timedelta(days=1), getter=fake_getter([PAGE1, PAGE2], []),
                          log=lambda *_: None)
        self.assertEqual(r3["new"], 3)

    def test_max_pages(self):
        cfg = dict(CFG, max_pages_per_niche=1)
        calls = []
        r = c.scan_niche(mkdb(), TOKEN, CFG["niches"][0], cfg, NOW, getter=fake_getter([PAGE1, PAGE2], calls))
        self.assertEqual((r["pages"], len(calls)), (1, 1))

    def test_params(self):
        p = c.search_params(CFG["niches"][0], CFG, NOW)
        self.assertEqual(p["start_time"], "2026-10-18T12:00:00Z")
        self.assertEqual((p["max_results"], p["sort_order"]), ("100", "recency"))
        self.assertTrue(p["query"].endswith("lang:en -is:retweet -is:reply min_likes:%d" % CFG["min_likes"]))

    def test_429(self):
        def g(url, token):
            return 429, {"x-rate-limit-reset": "1800000000"}, "{}"
        with self.assertRaises(c.RateLimited) as e:
            c.scan_niche(mkdb(), TOKEN, CFG["niches"][0], CFG, NOW, getter=g)
        self.assertEqual(e.exception.reset_ts, 1800000000)


class Select(unittest.TestCase):
    def setUp(self):
        self.db = mkdb()

    def put(self, i, followers, imp, age_h=1.0, extra_min=0, niche="ai_tools"):
        self.db.execute("insert into posts(id,niche,author_id,text,created_at,lang,media_type,url,source,topic)"
                        " values(?,?,?,?,?,?,?,?,?,?)",
                        (str(i), niche, "a%d" % i, "t", ts(age_h, extra_min), "en", None, "u", "niche", niche))
        self.db.execute("insert into users values(?,?,?,?,?)", ("a%d" % i, "u%d" % i, "n", followers, ""))
        self.db.execute("insert into snapshots values(?,?,?,?,?,?,?,?,?)",
                        (str(i), "t", imp, 0, 0, 0, 0, 0, followers))

    def lists(self):
        return c.select_lists(c.latest_rows(self.db), CFG, NOW)

    def test_boundaries(self):
        self.put(1, 5000, 50000)          # followers == 5000, ratio exactly 10 -> in
        self.put(2, 5001, 60000)          # followers 5001 -> out of l1
        self.put(3, 500, 4999)            # views below min
        self.put(4, 500, 4999 + 1)        # views 5000, ratio 10 -> in
        self.put(5, 500, 5000, 24, 0)     # age exactly 24h -> in
        self.put(6, 500, 5000, 24, 1)     # 24h+1min -> out
        self.put(7, 1000, 9999)           # ratio 9.999 -> out
        l1, _ = self.lists()
        ids = {r["id"] for r in l1["ai_tools"]}
        self.assertEqual(ids, {"1", "4", "5"})

    def test_list2_and_overlap(self):
        self.put(1, 100, 80000)
        self.put(2, 3000000, 50000)
        self.put(3, 3000000, 49999)
        self.put(4, 3000000, 90000, 24, 1)
        l1, l2 = self.lists()
        self.assertEqual([r["id"] for r in l2["ai_tools"]], ["1", "2"])
        self.assertIn("1", [r["id"] for r in l1["ai_tools"]])  # in both lists

    def test_sort_topn_and_latest_snapshot(self):
        for i in range(10):
            self.put(i, 100, 10000 * (i + 1))
        l1, _ = self.lists()
        self.assertEqual(len(l1["ai_tools"]), 7)
        self.assertEqual(l1["ai_tools"][0]["id"], "9")
        # newer snapshot lowers views of post 9 -> falls out of top
        self.db.execute("insert into snapshots values('9','u',1000,0,0,0,0,0,100)")
        l1, _ = self.lists()
        self.assertNotIn("9", [r["id"] for r in l1["ai_tools"]])

    def test_zero_followers(self):
        self.put(1, 0, 5000)
        l1, _ = self.lists()
        self.assertEqual(l1["ai_tools"][0]["id"], "1")


class Fmt(unittest.TestCase):
    def test_nums(self):
        cases = {542: "542", 999: "999", 1000: "1k", 8900: "8.9k", 12345: "12.3k", 99999: "100k",
                 150000: "150k", 999999: "1M", 1200000: "1.2M", 3370000: "3.4M", 1000000: "1M"}
        for n, s in cases.items():
            self.assertEqual(c.fmt_num(n), s, n)

    def test_hook_kind(self):
        self.assertEqual(len(c.hook("x" * 300)), 120)
        self.assertEqual(c.hook("\n\n first \nsecond"), "first")
        self.assertEqual((c.fmt_kind("animated_gif"), c.fmt_kind("photo"), c.fmt_kind(None)),
                         ("video", "photo", "text"))

    def test_digest(self):
        db = mkdb()
        calls = []
        c.scan_niche(db, TOKEN, CFG["niches"][0], CFG, NOW, getter=fake_getter([PAGE1, PAGE2], calls))
        l1, l2 = c.select_lists(c.latest_rows(db), CFG, NOW)
        md = c.render_digest(l1, l2, CFG, NOW)
        self.assertIn("1. @small · 900 → 9.5k (×10)", md)
        self.assertIn("video · https://x.com/small/status/1", md)
        self.assertIn("@big · 2M → 100k", md)
        self.assertIn("### AI tools", md)


class Queries(unittest.TestCase):
    def test_all_niches_len(self):
        self.assertEqual(len(CFG["niches"]), 12)
        self.assertEqual({n["id"] for n in CFG["niches"] if n["enabled"]},
                         {"ai_tools"})  # production config.json: only ai_tools is enabled
        for n in CFG["niches"]:
            self.assertLessEqual(len(c.build_query(n, CFG)), 512, n["id"])

    def test_too_long(self):
        with self.assertRaises(c.QueryTooLong) as e:
            c.build_query({"id": "zz", "keywords": "a " * 400}, CFG)
        self.assertIn("zz", str(e.exception))


class Cli(unittest.TestCase):
    def run_cli(self, argv, **kw):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = kw.pop("fn")(cli.build_parser().parse_args(argv), **kw)
        return rc, buf.getvalue()

    def test_scan_output_no_token(self):
        db, calls = mkdb(), []
        rc, out = self.run_cli(["scan", "--no-trends", "--niche", "ai_tools"], fn=cli.cmd_scan, getter=fake_getter([PAGE1, PAGE2], calls),
                               now=NOW, db=db, token=TOKEN)
        self.assertEqual(rc, 0)
        self.assertIn("ai_tools", out)
        self.assertIn("$0.015", out)  # config: max_pages_per_niche=3, so both pages are read (3 new posts)
        self.assertNotIn(TOKEN, out)

    def test_error_body_scrubbed(self):
        def g(url, token):
            return 403, {}, '{"detail":"bad token %s Bearer %s"}' % (TOKEN, TOKEN)
        rc, out = self.run_cli(["scan", "--no-trends", "--niche", "ai_tools"], fn=cli.cmd_scan, getter=g, now=NOW, db=mkdb(), token=TOKEN)
        self.assertIn("HTTP 403", out)
        self.assertNotIn(TOKEN, out)

    def test_429_message(self):
        def g(url, token):
            return 429, {"x-rate-limit-reset": "1800000000"}, "{}"
        rc, out = self.run_cli(["scan"], fn=cli.cmd_scan, getter=g, now=NOW, db=mkdb(), token=TOKEN)
        self.assertEqual(rc, 1)
        self.assertIn("1800000000", out)
        self.assertEqual(out.count("HTTP 429"), 1)  # stopped at the first request, no retries

    def test_cap(self):
        db = mkdb()
        cfg = dict(CFG, daily_post_read_cap=2)
        c.log_reads(db, "2026-10-19", ["a", "b"])
        calls = []
        rc, out = self.run_cli(["scan"], fn=cli.cmd_scan, getter=fake_getter([PAGE1], calls), now=NOW, db=db,
                               cfg=cfg, token=TOKEN)
        self.assertEqual(calls, [])
        self.assertIn("Daily cap reached", out)

    def test_dry_run_no_token_needed(self):
        rc, out = self.run_cli(["scan", "--dry-run", "--no-trends", "--niche", "crypto"], fn=cli.cmd_scan, now=NOW)
        self.assertEqual(rc, 0)
        self.assertIn("api.x.com/2/tweets/search/recent?query=", out)
        self.assertNotIn("Bearer", out)

    def test_token_loading(self):
        self.assertEqual(c.load_token(env={"X_BEARER_TOKEN": " t1 "}), "t1")
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".env")
            open(p, "w").write("X_BEARER_TOKEN=fromfile\n")
            self.assertEqual(c.load_token(env={}, env_file=p), "fromfile")
            self.assertIsNone(c.load_token(env={}, env_file=os.path.join(d, "none")))

    def test_check_ids(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "e.csv")
            open(p, "w", encoding="utf-8").write(
                'a,ссылка x.com\n1,"https://x.com/u/status/111 (неполная)"\n2,"https://x.com/Nosta[?]/status/222"\n3,"нет"\n')
            ids, skipped = c.ids_from_csv(p)
            self.assertEqual((ids, skipped), (["111"], 2))
            page = {"data": [tweet(111, "10", imp=5000, likes=50)], "includes": {"users": [user(10, "small", 500)]}}
            calls = []
            rc, out = self.run_cli(["check-ids", "--csv", p], fn=cli.cmd_check_ids, getter=fake_getter([page], calls),
                                   token=TOKEN, db=mkdb(), now=NOW)
            self.assertIn("/2/tweets?ids=111", calls[0])
            self.assertIn("@small", out)
            self.assertIn("1.00%", out)
            self.assertNotIn(TOKEN, out)

    def test_real_csv_header(self):
        p = "/path/to/project/x_stream_nmjCrLPNJhc/x_radar_entries.csv"
        if os.path.exists(p):
            ids, skipped = c.ids_from_csv(p)
            self.assertTrue(all(i.isdigit() for i in ids))

    def test_cost(self):
        db = mkdb()
        c.log_reads(db, "2026-10-19", ["a", "b"])
        c.log_reads(db, "2026-10-15", ["a"])
        c.log_reads(db, "2026-10-01", ["a"])
        rc, out = self.run_cli(["cost"], fn=cli.cmd_cost, now=NOW, db=db)
        self.assertIn("2 reads + 0 trend requests = $0.010", out)
        self.assertIn("3 reads + 0 trend requests = $0.015", out)


# ---------------- trend mode ----------------
FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "trends_sample.json")


def trend_resp(*pairs, key="trend_name", cnt="tweet_count"):
    return {"data": [dict({key: n}, **({cnt: k} if k is not None else {})) for n, k in pairs]}


def trend_getter(calls, trends_by_woeid=None, search=PAGE1):
    """Answers /trends/ with fixture data and /tweets/search with `search`."""
    def g(url, token):
        calls.append(url)
        if "/trends/by/woeid/" in url:
            w = url.split("/woeid/")[1].split("?")[0]
            return 200, {}, json.dumps((trends_by_woeid or {}).get(w, {"data": []}))
        return 200, {}, json.dumps(search)
    return g


TC = CFG["trends"]


class TrendParse(unittest.TestCase):
    def test_both_field_names(self):
        a = c.parse_trends(trend_resp(("#A", 100), ("B c", None)))
        b = c.parse_trends(trend_resp(("x", 5), key="name", cnt="post_count"))
        self.assertEqual(a, [{"name": "#A", "tweet_count": 100}, {"name": "B c", "tweet_count": None}])
        self.assertEqual(b, [{"name": "x", "tweet_count": 5}])

    def test_robust(self):
        for bad in ({}, {"data": None}, {"data": "x"}, [], None, {"data": [None, 5, {}, {"trend_name": " "}]}):
            self.assertEqual(c.parse_trends(bad), [])
        r = c.parse_trends({"data": [{"trend_name": "n", "tweet_count": "1,200"}, {"trend_name": "m", "tweet_count": "?"}]})
        self.assertEqual([t["tweet_count"] for t in r], [1200, None])

    def test_dedup_sort(self):
        m = c.merge_trends([c.parse_trends(trend_resp(("#Nvidia", 100), ("Foo", None), ("Bar", 500))),
                            c.parse_trends(trend_resp(("nvidia", 300), ("BAR", 10), ("Baz", 50), key="name", cnt="post_count"))])
        self.assertEqual([(t["name"], t["tweet_count"]) for t in m],
                         [("Bar", 500), ("nvidia", 300), ("Baz", 50), ("Foo", None)])


class TrendBlocklist(unittest.TestCase):
    def test_blocklist(self):
        bl = TC["blocklist"]
        self.assertEqual(c.blocked_by("Trump tariffs", bl), "Trump")
        self.assertIsNotNone(c.blocked_by("#TRUMP2028", bl))
        self.assertIsNotNone(c.blocked_by("ICE raids", bl))
        self.assertIsNotNone(c.blocked_by("#MAGA", bl))
        for ok in ("Nice weather", "Justice League", "Vancouver", "Magazine cover", "Harrison Ford", "Taylor Swift"):
            self.assertIsNone(c.blocked_by(ok, bl), ok)

    def test_select_top_n_after_filter(self):
        tr = [{"name": "Trump x", "tweet_count": 9}] + [{"name": "T%d" % i, "tweet_count": 5} for i in range(20)]
        taken, skipped = c.select_trends(tr, dict(TC, use_top_n=3))
        self.assertEqual([t["name"] for t in taken], ["T0", "T1", "T2"])
        self.assertEqual(len(skipped), 1)


class TrendQuery(unittest.TestCase):
    def test_forms(self):
        tail = " lang:en -is:retweet -is:reply min_likes:%d" % CFG["min_likes"]
        self.assertEqual(c.build_trend_query("#Bitcoin", CFG), "#Bitcoin" + tail)
        self.assertEqual(c.build_trend_query("Messi", CFG), "Messi" + tail)
        self.assertEqual(c.build_trend_query("Champions League", CFG), '"Champions League"' + tail)
        self.assertEqual(c.build_trend_query('Dune "Part Three"', CFG), '"Dune Part Three"' + tail)
        self.assertEqual(c.build_trend_query('He said \u201cno\u201d', CFG), '"He said no"' + tail)
        self.assertEqual(c.build_trend_query("from:elon", CFG), '"from:elon"' + tail)
        self.assertEqual(c.build_trend_query("OR", CFG), '"OR"' + tail)

    def test_len_and_empty(self):
        with self.assertRaises(c.QueryTooLong):
            c.build_trend_query("word " * 120, CFG)
        with self.assertRaises(c.QueryTooLong):
            c.build_trend_query(' " " ', CFG)

    def test_params(self):
        p = c.trend_search_params("Messi", CFG, NOW)
        self.assertEqual((p["max_results"], p["sort_order"], p["start_time"]), ("20", "relevancy", "2026-10-18T12:00:00Z"))
        self.assertEqual(p["tweet.fields"], c.TWEET_FIELDS)
        self.assertEqual(c.trends_url(1, TC), "https://api.x.com/2/trends/by/woeid/1?max_trends=30")


class TrendFetch(unittest.TestCase):
    def test_cache_and_cost(self):
        db, calls = mkdb(), []
        g = trend_getter(calls, {"23424977": trend_resp(("A", 5)), "1": trend_resp(("B", 9))})
        t, st = c.fetch_trends(db, TOKEN, CFG, NOW, getter=g)
        self.assertEqual([x["name"] for x in t], ["B", "A"])
        self.assertEqual((st["requests"], len(calls)), (2, 2))
        self.assertEqual(c.trend_requests_on(db, "2026-10-19"), 2)
        # within refresh_minutes: no requests, no extra cost
        t2, st2 = c.fetch_trends(db, TOKEN, CFG, NOW + timedelta(minutes=59), getter=g)
        self.assertEqual((st2["requests"], st2["cached"], len(calls), t2), (0, 2, 2, t))
        self.assertEqual(c.trend_requests_on(db, "2026-10-19"), 2)
        # after refresh_minutes: requests again
        c.fetch_trends(db, TOKEN, CFG, NOW + timedelta(minutes=60), getter=g)
        self.assertEqual((len(calls), c.trend_requests_on(db, "2026-10-19")), (4, 4))
        # new UTC day counted separately
        c.fetch_trends(db, TOKEN, CFG, NOW + timedelta(days=1), getter=g)
        self.assertEqual(c.trend_requests_on(db, "2026-10-20"), 2)
        self.assertEqual(c.trend_requests_since(db, "2026-10-19"), 6)

    def test_failed_request_not_counted(self):
        db = mkdb()
        t, st = c.fetch_trends(db, TOKEN, CFG, NOW, getter=lambda u, k: (500, {}, "boom"), log=lambda *_: None)
        self.assertEqual((t, st["requests"], c.trend_requests_on(db, "2026-10-19")), ([], 0, 0))


class TrendScan(unittest.TestCase):
    def run_cli(self, argv, **kw):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.cmd_scan(cli.build_parser().parse_args(argv), **kw)
        return rc, buf.getvalue()

    def cfg(self, **kw):
        t = dict(TC, **kw.pop("trends", {}))
        return dict(CFG, trends=t, **kw)

    TR = {"23424977": trend_resp(("Trump rally", 900), ("Taylor Swift", 500), ("#Bitcoin", 300), ("Messi", 100))}

    def test_default_scan_trends_only(self):
        db, calls = mkdb(), []
        cfg = self.cfg(trends={"use_top_n": 2})
        rc, out = self.run_cli(["scan"], getter=trend_getter(calls, self.TR), now=NOW, db=db, cfg=cfg, token=TOKEN)
        self.assertEqual(rc, 0)
        self.assertEqual(len([u for u in calls if "/trends/" in u]), 2)
        self.assertEqual(len([u for u in calls if "search/recent" in u]), 2)  # use_top_n, no niche calls
        self.assertIn("Trump rally [skip: politics]", out)
        self.assertIn("got 4, skipped (politics) 1, taken 2", out)
        self.assertIn("2 trend requests ($0.02)", out)
        self.assertIn("Today (UTC 2026-10-19)", out)
        self.assertNotIn(TOKEN, out)
        rows = db.execute("select source, topic, niche from posts order by topic").fetchall()
        # mock returns the same post ids for both topics -> post keeps the topic of first discovery
        self.assertEqual(set(r[:2] for r in rows), {("trend", "Taylor Swift")})
        self.assertTrue(all(r[2] is None for r in rows))
        self.assertEqual(c.topic_counts(db)["Taylor Swift"], 500)

    def test_trend_cache_in_scan(self):
        db, calls = mkdb(), []
        cfg = self.cfg(trends={"use_top_n": 1})
        g = trend_getter(calls, self.TR)
        self.run_cli(["scan"], getter=g, now=NOW, db=db, cfg=cfg, token=TOKEN)
        n = len([u for u in calls if "/trends/" in u])
        rc, out = self.run_cli(["scan"], getter=g, now=NOW + timedelta(minutes=10), db=db, cfg=cfg, token=TOKEN)
        self.assertEqual(len([u for u in calls if "/trends/" in u]), n)
        self.assertEqual(c.trend_requests_on(db, "2026-10-19"), 2)
        self.assertIn("0 made, 2 from cache", out)

    def test_run_cap(self):
        db, calls = mkdb(), []
        cfg = self.cfg(run_post_read_cap=2)  # PAGE1 has 2 posts -> first topic hits the cap
        rc, out = self.run_cli(["scan"], getter=trend_getter(calls, self.TR), now=NOW, db=db, cfg=cfg, token=TOKEN)
        self.assertEqual(rc, 1)
        self.assertIn("Run cap reached", out)
        self.assertEqual(len([u for u in calls if "search/recent" in u]), 1)

    def test_niches_flags(self):
        cfg = self.cfg(niches=[dict(n, enabled=(n["id"] == "crypto")) for n in CFG["niches"]])
        rc, out = self.run_cli(["scan", "--dry-run"], now=NOW, cfg=cfg)
        self.assertNotIn("niche=", out)
        rc, out = self.run_cli(["scan", "--dry-run", "--niches"], now=NOW, cfg=cfg)
        self.assertIn("niche=crypto", out)
        self.assertEqual(out.count("niche="), 1)
        rc, out = self.run_cli(["scan", "--dry-run", "--no-trends", "--niche", "gaming"], now=NOW, cfg=cfg)
        self.assertIn("niche=gaming", out)
        self.assertNotIn("topic=", out)

    def test_dry_run_fixture(self):
        def boom(*a, **k):
            raise AssertionError("network")
        rc, out = self.run_cli(["scan", "--dry-run"], now=NOW, getter=boom)
        self.assertEqual(rc, 0)
        self.assertIn("[skip: politics]", out)
        self.assertEqual(out.count("[dry-run] topic="), 10)
        self.assertIn("api.x.com/2/tweets/search/recent?query=", out)
        self.assertIn("sort_order=relevancy", out)
        self.assertNotIn("Trump tariffs\n  URL", out)


class NichePolitics(unittest.TestCase):
    def test_blocklist_applies_to_post_text_and_username(self):
        db = mkdb()
        tw = [tweet(1, "u1", imp=60000), tweet(2, "u2", imp=60000), tweet(3, "u3", imp=60000)]
        tw[0]["text"] = "Hedge fund with an indoctrination camp, says DeSantis"
        page = {"data": tw, "includes": {"users": [user("u1", "user1", 100), user("u2", "RonDeSantis", 100),
                                                   user("u3", "user3", 100)]}}
        c.save_items(db, None, c.parse_response(page), c.iso(NOW), "niche", "finance")
        cfg = dict(CFG, trends=dict(CFG["trends"], blocklist=["DeSantis"]))
        a, b = c.eligible(c.latest_rows(db), cfg, NOW)
        self.assertEqual([r["id"] for r in a], ["3"])
        self.assertEqual([r["id"] for r in b], ["3"])


class MinFollowers(unittest.TestCase):
    def test_list1_skips_accounts_below_min_followers(self):
        db = mkdb()
        page = {"data": [tweet(1, "u1", imp=20000), tweet(2, "u2", imp=20000)],
                "includes": {"users": [user("u1", "user1", 0), user("u2", "user2", 15)]}}
        c.save_items(db, None, c.parse_response(page), c.iso(NOW), "niche", "finance")
        cfg = dict(CFG, list1=dict(CFG["list1"], min_followers=15))
        a, _ = c.eligible(c.latest_rows(db), cfg, NOW)
        self.assertEqual([r["id"] for r in a], ["2"])


class NicheMinViews(unittest.TestCase):
    def test_ai_tools_list1_threshold_is_2000_others_unchanged(self):
        self.assertEqual([n.get("list1_min_views") for n in CFG["niches"] if n["id"] == "ai_tools"], [2000])
        self.assertEqual(CFG["list1"]["min_views"], 5000)
        self.assertEqual(CFG["list2"]["min_views"], 50000)
        db = mkdb()
        for topic, base in (("ai_tools", 0), ("finance", 10)):
            page = {"data": [tweet(base + 1, "u%d" % (base + 1), imp=2000), tweet(base + 2, "u%d" % (base + 2), imp=1999),
                             tweet(base + 3, "u%d" % (base + 3), imp=5000)],
                    "includes": {"users": [user("u%d" % (base + i), "a%d" % (base + i), 100) for i in (1, 2, 3)]}}
            c.save_items(db, None, c.parse_response(page), c.iso(NOW), "niche", topic)
        a, b = c.eligible(c.latest_rows(db), CFG, NOW)
        self.assertEqual(sorted(r["id"] for r in a), ["1", "13", "3"])
        self.assertEqual(b, [])


class TrendDigest(unittest.TestCase):
    def test_group_by_topic_and_summary(self):
        db = mkdb()
        c.save_topic_meta(db, "Topic B", 900, "x")
        c.save_topic_meta(db, "Topic A", 100, "y")
        for i, (topic, imp, fol) in enumerate([("Topic A", 20000, 100), ("Topic B", 9000, 500), ("Topic B", 60000, 100)], 1):
            page = {"data": [tweet(i, "u%d" % i, imp=imp)], "includes": {"users": [user("u%d" % i, "user%d" % i, fol)]}}
            items = c.parse_response(page)
            c.save_items(db, None, items, c.iso(NOW), "trend", topic)
        rows = c.latest_rows(db)
        l1, l2 = c.select_lists(rows, CFG, NOW)
        self.assertEqual(set(l1), {"Topic A", "Topic B"})
        top, rising = c.select_summary(rows, CFG, NOW)
        self.assertEqual([r["id"] for r in top], ["3", "1", "2"])  # by ratio desc: 600, 200, 18
        self.assertEqual([r["id"] for r in rising], ["3"])
        md = c.render_digest(l1, l2, CFG, NOW, summary=(top, rising), counts=c.topic_counts(db))
        self.assertLess(md.index("### Topic B (900 posts)"), md.index("### Topic A (100 posts)"))
        self.assertIn("## Top by × (all topics)", md)
        self.assertIn("## Starting to take off (all topics)", md)
        self.assertIn("[Topic B] Hook line 3", md)

    def test_summary_cap(self):
        cfg = dict(CFG, summary_top_n=2)
        rows = [{"id": str(i), "topic": "t%d" % i, "followers": 100, "impressions": 60000 + i, "created_at": ts(1),
                 "text": "", "media_type": None, "url": "", "username": "u"} for i in range(5)]
        top, rising = c.select_summary(rows, cfg, NOW)
        self.assertEqual((len(top), len(rising)), (2, 2))


class OldDb(unittest.TestCase):
    def test_migration(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "old.db")
            import sqlite3
            o = sqlite3.connect(p)
            o.executescript("""CREATE TABLE posts(id TEXT PRIMARY KEY, niche TEXT, author_id TEXT, text TEXT,
                created_at TEXT, lang TEXT, media_type TEXT, url TEXT);
                CREATE TABLE users(id TEXT PRIMARY KEY, username TEXT, name TEXT, followers_count INTEGER, updated_at TEXT);
                CREATE TABLE snapshots(post_id TEXT, fetched_at TEXT, impressions INTEGER, likes INTEGER, reposts INTEGER,
                replies INTEGER, quotes INTEGER, bookmarks INTEGER, followers_at_fetch INTEGER);
                CREATE TABLE reads_log(utc_date TEXT, post_id TEXT, UNIQUE(utc_date, post_id));""")
            o.execute("insert into posts values('1','crypto','a','t',?, 'en', NULL, 'u')", (ts(1),))
            o.execute("insert into snapshots values('1','t',9000,0,0,0,0,0,100)")
            o.commit()
            o.close()
            db = c.open_db(p)
            r = c.latest_rows(db)
            self.assertEqual((r[0]["topic"], r[0]["source"], r[0]["niche"]), ("crypto", "niche", "crypto"))
            db.close()
            c.open_db(p).close()  # idempotent


if __name__ == "__main__":
    unittest.main()
