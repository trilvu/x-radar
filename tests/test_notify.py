import copy
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock

from x_radar import cli
from x_radar import core as c
from x_radar import tg

NOW = datetime(2026, 10, 19, 12, 0, 0, tzinfo=timezone.utc)  # 14:00 Europe/Warsaw (CEST)
BOT = "123456:SECRET_bot_TOKEN-xyz"
CFG = c.load_config()
FIXTURE = os.path.join(c.HERE, "tests", "fixtures", "notify_sample.json")


def put(db, pid, user="u1", followers=500, imp=10000, likes=100, bm=10, topic="T1", media=None,
        age=2, text="Hook line\nsecond", count=None):
    it = {"id": str(pid), "author_id": "a_" + user, "username": user, "name": user, "followers": followers,
          "text": text, "created_at": c.iso(NOW - timedelta(hours=age)), "lang": "en", "media_type": media,
          "impressions": imp, "likes": likes, "reposts": 0, "replies": 0, "quotes": 0, "bookmarks": bm}
    c.save_items(db, None, [it], c.iso(NOW), "trend", topic)
    if count is not None:
        c.save_topic_meta(db, topic, count, c.iso(NOW))


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


class Poster:
    """Mock Telegram. script = list of (status, body) consumed per call; default ok."""

    def __init__(self, clock, script=None):
        self.clock, self.script, self.calls = clock, list(script or []), []
        self.mid = 100

    def __call__(self, token, method, payload):
        self.calls.append((self.clock.now(), method, payload))
        if self.script:
            r = self.script.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        self.mid += 1
        return 200, {"ok": True, "result": {"message_id": self.mid}}


def err(code, desc="bad", **params):
    b = {"ok": False, "error_code": code, "description": desc}
    if params:
        b["parameters"] = params
    return code, b


def run_notify(db, poster, clock, chat="42", cfg=None, dry=False):
    args = cli.build_parser().parse_args(["notify"] + (["--dry-run"] if dry else []))
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.cmd_notify(args, now=NOW, db=db, cfg=cfg or CFG, creds=(BOT, chat), poster=poster,
                            sleep=clock.sleep, clock=clock.now)
    return rc, buf.getvalue()


def cfg_with(**tgc):
    cfg = copy.deepcopy(CFG)
    cfg["telegram"] = dict(cfg.get("telegram", {}), **tgc)
    return cfg


def count_notified(db):
    return db.execute("SELECT COUNT(*) FROM notified").fetchone()[0]


def statuses(db, chat="42"):
    return dict(db.execute("SELECT status, COUNT(*) FROM chat_delivery WHERE chat_id=? GROUP BY status", (chat,)))


class Format(unittest.TestCase):
    def test_each_niche_own_message_sorted_by_ratio(self):
        db = c.open_db(":memory:")
        put(db, 1, "low", followers=1000, imp=20000, topic="A")
        put(db, 2, "high", followers=100, imp=20000, topic="B")
        put(db, 3, "mid", followers=500, imp=20000, topic="A")
        put(db, 4, "weak", followers=1000, imp=2000, topic="C")  # below thresholds: niche C sends nothing
        msgs, _ = tg.build_issue(c.latest_rows(db), set(), {}, cfg_with(), NOW)
        self.assertEqual(len(msgs), 2)
        self.assertIn("📈 <b>B</b>\n1. @high", msgs[0][0])
        self.assertTrue(msgs[1][0].startswith("📈 <b>A</b>\n1. @mid"))
        self.assertIn("2. @low", msgs[1][0])
        self.assertNotIn("<b>C</b>", "".join(m[0] for m in msgs))

    def test_header_warsaw_and_entries(self):
        db = c.open_db(":memory:")
        put(db, 1, "alice", followers=542, imp=8900, likes=1200, bm=340, topic="Nvidia", media="video", count=125000)
        put(db, 2, "bob", followers=2_000_000, imp=128_000, likes=50, bm=3700, topic="Nvidia", media="photo")
        clock = Clock()
        p = Poster(clock)
        rc, _ = run_notify(db, p, clock)
        self.assertEqual(rc, 0)
        self.assertEqual(len(p.calls), 2)  # list2 goes in its own message
        text = p.calls[0][2]["text"]
        self.assertTrue(text.startswith("<b>XRadar 19.10</b>\n\n📈 <b>Nvidia</b> · 125k posts\n"))
        self.assertIn("1. @alice · 542 → 8.9k (×16)\n<i>Hook line</i>\n🎬 video · ❤️ 1.2k · 🔖 340\n"
                      "https://x.com/alice/status/1", text)
        self.assertNotIn("Starting to take off", text)
        text = p.calls[1][2]["text"]
        self.assertIn("🔥 <b>Starting to take off · Nvidia</b>\n1. @bob · 128k views · 🔖 3.7k\n<i>Hook line</i>\n"
                      "🖼 photo · https://x.com/bob/status/2", text)
        pl = p.calls[0][2]
        self.assertEqual(pl["parse_mode"], "HTML")
        self.assertTrue(pl["link_preview_options"]["is_disabled"])

    def test_escape_and_tco(self):
        db = c.open_db(":memory:")
        put(db, 1, topic="A&B <x>", text="<b>hi</b> & bye https://t.co/AbC123 end\nline2")
        clock = Clock()
        p = Poster(clock)
        run_notify(db, p, clock)
        text = p.calls[0][2]["text"]
        self.assertIn("📈 <b>A&amp;B &lt;x&gt;</b>", text)
        self.assertIn("<i>&lt;b&gt;hi&lt;/b&gt; &amp; bye  end</i>", text)
        self.assertNotIn("t.co", text)

    def test_hook_limit_120(self):
        self.assertLessEqual(len(tg.tg_hook("x" * 500)), 120)


class Splitting(unittest.TestCase):
    def test_split_on_entry_boundaries(self):
        db = c.open_db(":memory:")
        for i in range(60):
            put(db, 1000 + i, "user%d" % i, topic="T%d" % (i % 3), text="W" * 118 + "<>&" * 3)
        cfg = cfg_with(max_messages_per_run=50, max_entries_per_run=60, max_per_topic=30)
        msgs, left = tg.build_issue(c.latest_rows(db), set(), {}, cfg, NOW)
        self.assertGreater(len(msgs), 1)
        self.assertEqual(left, 0)
        total = 0
        for i, (text, us) in enumerate(msgs, 1):
            self.assertLessEqual(tg.len16(text), 4096)
            self.assertEqual(text.count("https://x.com/"), len(us))  # no entry cut in half
            for u in us:
                self.assertIn(u["text"], text)
            total += len(us)
            if i == 1:
                self.assertTrue(text.startswith("<b>XRadar"))
            else:
                self.assertTrue(text.startswith(("(continued)\n\n", "📈 <b>T")))
                self.assertNotIn("XRadar", text)
        self.assertEqual(total, 60)

    def test_section_header_not_orphaned(self):
        units = [{"text": "x" * 2500, "post_id": "1", "list": "list1"},
                 {"text": "📈 <b>H</b>\n" + "y" * 2100, "post_id": "2", "list": "list1"},
                 {"text": "z" * 100, "post_id": "3", "list": "list1"}]
        msgs = tg.pack(units, "<b>h</b>")
        self.assertEqual([[u["post_id"] for u in m] for m in msgs], [["1"], ["2", "3"]])


class Sending(unittest.TestCase):
    def many(self, n=3, **kw):
        db = c.open_db(":memory:")
        for i in range(n):
            put(db, 500 + i, "u%d" % i, topic="T%d" % i, text="W" * 110, **kw)
        return db

    def test_pacing_private_and_group(self):
        for chat, minimum in (("42", 1.1), ("-1001234", 3.1)):
            db = self.many(4)
            cfg = cfg_with(max_per_topic=1)
            # force one entry per message
            with mock.patch.object(tg, "MSG_LIMIT", 400):
                clock = Clock()
                p = Poster(clock)
                rc, _ = run_notify(db, p, clock, chat=chat, cfg=cfg)
            self.assertEqual(rc, 0)
            self.assertGreaterEqual(len(p.calls), 3)
            times = [t for t, _, _ in p.calls]
            for a, b in zip(times, times[1:]):
                self.assertGreaterEqual(b - a, minimum, chat)

    def test_429_retry_then_ok(self):
        db = self.many(1)
        clock = Clock()
        p = Poster(clock, [err(429, "Too Many Requests", retry_after=7)])
        rc, _ = run_notify(db, p, clock)
        self.assertEqual(rc, 0)
        self.assertEqual(len(p.calls), 2)
        self.assertEqual(p.calls[0][2]["text"], p.calls[1][2]["text"])
        self.assertIn(8, clock.sleeps)  # retry_after + 1
        self.assertGreaterEqual(p.calls[1][0] - p.calls[0][0], 8)
        self.assertEqual(count_notified(db), 1)

    def test_second_429_stops_and_not_marked(self):
        db = self.many(3)
        clock = Clock()
        p = Poster(clock, [err(429, retry_after=2), err(429, retry_after=2)])
        with mock.patch.object(tg, "MSG_LIMIT", 400):
            rc, out = run_notify(db, p, clock, cfg=cfg_with(max_per_topic=1))
        self.assertEqual(rc, 1)
        self.assertEqual(len(p.calls), 2)  # no further attempts after the second 429
        self.assertEqual(count_notified(db), 0)
        self.assertIn("429", out)

    def test_400_stops_nothing_marked(self):
        db = self.many(3)
        clock = Clock()
        p = Poster(clock, [err(400, "Bad Request: can't parse entities")])
        rc, out = run_notify(db, p, clock)
        self.assertEqual(rc, 1)
        self.assertEqual(len(p.calls), 1)
        self.assertEqual(count_notified(db), 0)
        self.assertEqual(statuses(db), {})
        self.assertIn("can't parse entities", out)

    def test_ambiguous_timeout_is_suppressed_on_next_run(self):
        db = self.many(1)
        clock = Clock()
        p = Poster(clock, [TimeoutError("read timed out")])
        rc, out = run_notify(db, p, clock)
        self.assertEqual(rc, 1)
        self.assertIn("delivery result unknown", out)
        self.assertEqual(count_notified(db), 0)
        self.assertEqual(statuses(db), {"unknown": 1})

        rc, out = run_notify(db, p, clock)
        self.assertEqual(rc, 0)
        self.assertIn("no new posts", out)
        self.assertEqual(len(p.calls), 1)

    def test_explicit_rejection_removes_reservation_for_retry(self):
        db = self.many(1)
        clock = Clock()
        p = Poster(clock, [err(400, "Bad Request"),
                           (200, {"ok": True, "result": {"message_id": 22}})])
        rc, _ = run_notify(db, p, clock)
        self.assertEqual(rc, 1)
        self.assertEqual(statuses(db), {})
        rc, _ = run_notify(db, p, clock)
        self.assertEqual(rc, 0)
        self.assertEqual(len(p.calls), 2)
        self.assertEqual(count_notified(db), 1)

    def test_error_midway_keeps_earlier_marked_only(self):
        db = self.many(3)
        clock = Clock()
        p = Poster(clock, [None])  # placeholder replaced below
        p.script = [(200, {"ok": True, "result": {"message_id": 7}}), err(400, "boom")]
        with mock.patch.object(tg, "MSG_LIMIT", 400):
            rc, _ = run_notify(db, p, clock, cfg=cfg_with(max_per_topic=1))
        self.assertEqual(rc, 1)
        self.assertEqual(count_notified(db), 1)
        self.assertEqual(db.execute("SELECT message_id FROM notified").fetchone()[0], 7)

    def test_dedup_between_runs(self):
        db = self.many(2)
        clock = Clock()
        p = Poster(clock)
        run_notify(db, p, clock)
        n = len(p.calls)
        self.assertEqual(count_notified(db), 2)
        rc, out = run_notify(db, p, clock)
        self.assertEqual((rc, len(p.calls)), (0, n))

    def test_sent_in_list2_never_again_in_list1(self):
        db = c.open_db(":memory:")
        put(db, 1, "big", followers=1_000_000, imp=90000)
        clock = Clock()
        p = Poster(clock)
        run_notify(db, p, clock)
        self.assertEqual(db.execute("SELECT list FROM notified").fetchone()[0], "list2")
        # post gets small-account stats later -> still never resent
        put(db, 1, "big", followers=100, imp=90000)
        run_notify(db, p, clock)
        self.assertEqual(len(p.calls), 1)

    def test_both_lists_shown_once_in_list1(self):
        db = c.open_db(":memory:")
        put(db, 1, "small", followers=500, imp=80000)  # passes list1 and list2
        clock = Clock()
        p = Poster(clock)
        run_notify(db, p, clock)
        text = p.calls[0][2]["text"]
        self.assertEqual(text.count("status/1"), 1)
        self.assertNotIn("Starting to take off", text)
        self.assertEqual(db.execute("SELECT list FROM notified").fetchone()[0], "list1")

    def test_empty_run_zero_requests(self):
        db = c.open_db(":memory:")
        put(db, 1, imp=100)  # below thresholds
        clock = Clock()
        p = Poster(clock)
        rc, out = run_notify(db, p, clock)
        self.assertEqual((rc, len(p.calls)), (0, 0))

    def test_max_messages_per_run(self):
        db = self.many(8)
        cfg = cfg_with(max_messages_per_run=3, max_per_topic=1)
        clock = Clock()
        p = Poster(clock)
        with mock.patch.object(tg, "MSG_LIMIT", 400):
            run_notify(db, p, clock, cfg=cfg)
            self.assertEqual(len(p.calls), 3)
            sent = count_notified(db)
            self.assertTrue(0 < sent < 8)
            self.assertNotIn("XRadar", p.calls[2][2]["text"])
            run_notify(db, p, clock, cfg=cfg)
            run_notify(db, p, clock, cfg=cfg)
        self.assertEqual(count_notified(db), 8)

    def test_entry_caps_leave_rest_unmarked(self):
        db = c.open_db(":memory:")
        for i in range(10):
            put(db, i + 1, "u%d" % i, imp=10000 + i * 100, topic="T")
        for i in range(15):
            put(db, 100 + i, "v%d" % i, followers=10**6, imp=60000 + i, topic="T")
        cfg = cfg_with(max_per_topic=4, max_list2=5, max_entries_per_run=7)
        clock = Clock()
        p = Poster(clock)
        run_notify(db, p, clock, cfg=cfg)
        self.assertEqual(count_notified(db), 9)  # list1 capped at 4, list2 has its own cap of 5
        lists = dict(db.execute("SELECT list, COUNT(*) FROM notified GROUP BY list").fetchall())
        self.assertEqual(lists, {"list1": 4, "list2": 5})
        # best ones by sort went first
        sent = {r[0] for r in db.execute("SELECT post_id FROM notified")}
        self.assertIn("10", sent)
        self.assertNotIn("1", sent)

    def test_dry_run_sends_and_marks_nothing(self):
        db = self.many(2)
        clock = Clock()
        p = Poster(clock)
        rc, out = run_notify(db, p, clock, dry=True)
        self.assertEqual((rc, len(p.calls), count_notified(db)), (0, 0, 0))
        self.assertIn("XRadar 19.10", out)

    def test_fixture_dry_run(self):
        args = cli.build_parser().parse_args(["notify", "--dry-run", "--fixture", FIXTURE])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.cmd_notify(args)
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertNotIn("oldpost", out)  # already_notified
        self.assertNotIn("stale", out)    # older than 24h
        self.assertIn("bigtech", out)


class MultiChat(unittest.TestCase):
    def db(self, n=3):
        db = c.open_db(":memory:")
        for i in range(n):
            put(db, 700 + i, "u%d" % i, topic="T%d" % i, text="W" * 110)
        return db

    def test_chat_ids_parsing(self):
        self.assertEqual(tg.chat_ids("42, 222 333,"), ["42", "222", "333"])
        self.assertEqual(tg.chat_ids("42"), ["42"])

    def test_every_chat_gets_every_message_and_bad_extra_is_skipped(self):
        clock = Clock()
        calls = []

        def poster(token, method, payload):
            calls.append(payload["chat_id"])
            if payload["chat_id"] == "222":
                return err(403, "Forbidden: bot can't initiate conversation with a user")
            return 200, {"ok": True, "result": {"message_id": len(calls)}}

        db = self.db()
        with mock.patch.object(tg, "MSG_LIMIT", 400):
            rc, out = run_notify(db, poster, clock, chat="42,222,333", cfg=cfg_with(max_per_topic=1))
        self.assertEqual(rc, 0)
        n = calls.count("42")
        self.assertGreaterEqual(n, 2)
        self.assertEqual(calls.count("333"), n)
        self.assertEqual(calls.count("222"), 1)  # tried once, then skipped for the run
        self.assertEqual(db.execute("SELECT COUNT(*) FROM notified").fetchone()[0], 3)
        self.assertIn("2 of 3 chats", out)
        self.assertNotIn(BOT, out)

    def test_primary_failure_does_not_block_other_chats(self):
        clock = Clock()
        db = self.db(1)
        rc, _ = run_notify(db, Poster(clock, [err(400, "chat not found")]), clock, chat="42,333")
        self.assertEqual(rc, 1)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM notified").fetchone()[0], 0)
        self.assertEqual(statuses(db, "42"), {})
        self.assertEqual(statuses(db, "333"), {"delivered": 1})

    def test_tg_test_reports_each_chat(self):
        clock = Clock()
        p = Poster(clock, [(200, {"ok": True, "result": {"message_id": 1}}), err(403, "blocked")])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.cmd_tg_test(None, creds=(BOT, "42,222"), poster=p, sleep=clock.sleep, clock=clock.now)
        self.assertEqual(rc, 1)
        self.assertIn("sent to 42", buf.getvalue())
        self.assertIn("failed for 222", buf.getvalue())


class FakeTG:
    """Telegram with real per-chat message ids. Per chat, sendMessage follows a script:
    'ok', 'lost' (delivered, response lost), 'drop' (never delivered, timeout) or an (status, body)."""

    def __init__(self, **scripts):
        self.msgs = {}  # chat -> {mid: [author, text]}
        self.next = {}
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.calls = []
        self.edit_override = None

    def add(self, chat, author, text):
        mid = self.next.get(chat, 1)
        self.next[chat] = mid + 1
        self.msgs.setdefault(chat, {})[mid] = [author, text]
        return mid

    def bot_texts(self, chat):
        return [t for a, t in self.msgs.get(chat, {}).values() if a == "bot"]

    def copies(self, chat, needle):
        return sum(needle in t for t in self.bot_texts(chat))

    def __call__(self, token, method, payload):
        chat = str(payload["chat_id"])
        self.calls.append((method, chat))
        if method == "sendMessage":
            step = (self.scripts.get(chat) or ["ok"]).pop(0) if self.scripts.get(chat) else "ok"
            if step == "drop":
                raise TimeoutError("read timed out")
            if isinstance(step, tuple):
                return step
            mid = self.add(chat, "bot", payload["text"])
            if step == "lost":
                raise TimeoutError("read timed out")
            return 200, {"ok": True, "result": {"message_id": mid}}
        if self.edit_override:
            return self.edit_override
        m = self.msgs.get(chat, {}).get(payload["message_id"])
        if m is None:
            return err(400, "Bad Request: message to edit not found")
        if m[0] != "bot":
            return err(400, "Bad Request: message can't be edited")
        if method == "editMessageReplyMarkup" or m[1] == payload["text"]:
            return err(400, "Bad Request: message is not modified: specified new message content and "
                            "reply markup of the message are exactly the same")
        m[1] = payload["text"]
        return 200, {"ok": True, "result": {"message_id": payload["message_id"]}}


class PerChatDelivery(unittest.TestCase):
    """Each chat gets every message exactly once: lost responses are checked by message ids."""

    def db(self, n=1, path=":memory:"):
        db = c.open_db(path)
        for i in range(n):
            put(db, 900 + i, "u%d" % i, topic="T%d" % i, text="W" * 110)
        return db

    def run_(self, db, poster, chat="42", now=NOW):
        args = cli.build_parser().parse_args(["notify"])
        clock = Clock()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.cmd_notify(args, now=now, db=db, cfg=CFG, creds=(BOT, chat), poster=poster,
                                sleep=clock.sleep, clock=clock.now)
        return rc, buf.getvalue()

    def second_post_fails(self, how, chat="42", between=()):
        """First post delivered normally (gives the anchor), then a new post hits `how`."""
        db = self.db()
        fake = FakeTG(**{chat: ["ok", how]})
        self.assertEqual(self.run_(db, fake, chat=chat)[0], 0)
        put(db, 950, "late", topic="T9", text="W" * 110)
        rc, out = self.run_(db, fake, chat=chat)
        self.assertEqual(rc, 1)
        self.assertIn("delivery result unknown", out)
        self.assertEqual(statuses(db, chat).get("unknown"), 1)
        for who, text in between:
            fake.add(chat, who, text)
        return db, fake

    def assert_once(self, fake, chat="42"):
        for user in ("@u0", "@late"):
            self.assertEqual(fake.copies(chat, user), 1, user)

    def test_lost_response_message_found_not_resent(self):
        db, fake = self.second_post_fails("lost")
        rc, out = self.run_(db, fake)
        self.assertEqual(rc, 0)
        self.assertIn("is in the chat, not resent", out)
        self.assert_once(fake)
        self.assertEqual(statuses(db), {"delivered": 2})
        self.assertEqual(count_notified(db), 2)
        rc, out = self.run_(db, fake)
        self.assertIn("no new posts", out)
        self.assert_once(fake)

    def test_dropped_message_absent_resent_once(self):
        db, fake = self.second_post_fails("drop")
        self.assertEqual(fake.copies("42", "@late"), 0)
        rc, out = self.run_(db, fake)
        self.assertEqual(rc, 0)
        self.assertIn("not in the chat", out)
        self.assert_once(fake)
        self.assertEqual(statuses(db), {"delivered": 2})
        self.run_(db, fake)
        self.assert_once(fake)

    def test_user_messages_around_do_not_confuse(self):
        for how in ("lost", "drop"):
            db, fake = self.second_post_fails(how, between=[("user", "hi"), ("user", "/start")])
            rc, _ = self.run_(db, fake)
            self.assertEqual(rc, 0)
            self.assert_once(fake)

    def test_unclear_answer_holds_without_resend(self):
        db, fake = self.second_post_fails("lost")
        fake.edit_override = err(429, "Too Many Requests", retry_after=3)
        rc, out = self.run_(db, fake)
        self.assertIn("could not be confirmed", out)
        self.assertEqual(statuses(db).get("unknown"), 1)
        fake.edit_override = None
        rc, out = self.run_(db, fake)
        self.assertEqual(statuses(db), {"delivered": 2})
        self.assert_once(fake)

    def test_extra_bot_message_in_gap_is_unclear(self):
        db, fake = self.second_post_fails("lost", between=[("bot", "manual test message")])
        rc, out = self.run_(db, fake)
        self.assertIn("could not be confirmed", out)
        self.assertEqual(statuses(db).get("unknown"), 1)
        self.assertIn("manual test message", fake.bot_texts("42"))  # nothing was overwritten
        self.assert_once(fake)

    def test_first_message_without_anchor_is_manual(self):
        db = self.db()
        fake = FakeTG(**{"42": ["lost"]})
        self.run_(db, fake)
        rc, out = self.run_(db, fake)
        self.assertIn("could not be confirmed", out)
        self.assertEqual(fake.copies("42", "@u0"), 1)
        self.assertEqual([m for m, _ in fake.calls].count("sendMessage"), 1)

    def test_busy_chat_past_window_is_unclear(self):
        db, fake = self.second_post_fails("drop", between=[("user", "m%d" % i) for i in range(12)])
        rc, out = self.run_(db, fake)
        self.assertIn("could not be confirmed", out)
        self.assertEqual(fake.copies("42", "@late"), 0)
        self.assertEqual(statuses(db).get("unknown"), 1)

    def test_too_old_unknown_is_manual(self):
        db, fake = self.second_post_fails("lost")
        rc, out = self.run_(db, fake, now=NOW + timedelta(hours=41))
        self.assertIn("could not be confirmed", out)
        self.assertEqual(statuses(db).get("unknown"), 1)

    def test_crash_between_send_and_record(self):
        db = self.db()
        fake = FakeTG()
        self.run_(db, fake)
        put(db, 950, "late", topic="T9", text="W" * 110)
        real = cli._set_status

        def crash(db_, attempt, status, **kw):
            if status == "delivered" and kw.get("mid", 0) >= 2:
                raise SystemExit("killed")
            return real(db_, attempt, status, **kw)
        with mock.patch.object(cli, "_set_status", side_effect=crash):
            with self.assertRaises(SystemExit):
                self.run_(db, fake)
        self.assertEqual(statuses(db).get("sending"), 1)
        rc, out = self.run_(db, fake)  # soon after: may still be in flight elsewhere
        self.assertIn("no new posts", out)
        self.assert_once(fake)
        rc, out = self.run_(db, fake, now=NOW + timedelta(hours=2))  # stale -> unknown -> checked
        self.assertIn("is in the chat", out)
        self.assertEqual(statuses(db), {"delivered": 2})
        self.assert_once(fake)

    def test_parallel_run_does_not_duplicate(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "r.db")
            db1 = self.db(path=path)
            db2 = c.open_db(path)
            fake = FakeTG()
            inner = []

            def poster(token, method, payload):
                if not inner:  # a second notify starts while the first is mid-request
                    inner.append(self.run_(db2, fake))
                return fake(token, method, payload)
            rc, _ = self.run_(db1, poster)
            self.assertEqual(rc, 0)
            self.assertEqual(inner[0][0], 0)
            self.assertEqual(fake.copies("42", "@u0"), 1)
            self.assertEqual(count_notified(db1), 1)
            db1.close()
            db2.close()

    def test_claim_is_exclusive_across_connections(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "r.db")
            db1, db2 = self.db(path=path), c.open_db(path)
            us = [{"post_id": "900", "list": "list1"}]
            self.assertIsNotNone(cli._claim(db1, "42", us, NOW, "t"))
            self.assertIsNone(cli._claim(db2, "42", us, NOW, "t"))
            self.assertIsNotNone(cli._claim(db2, "333", us, NOW, "t"))  # another chat is independent
            db1.close()
            db2.close()

    def test_every_chat_checked_on_its_own(self):
        db = self.db()
        fake = FakeTG(**{"333": ["ok", "lost"], "222": ["ok", "drop"]})
        self.run_(db, fake, chat="42,222,333")
        put(db, 950, "late", topic="T9", text="W" * 110)
        rc, _ = self.run_(db, fake, chat="42,222,333")
        self.assertEqual(rc, 1)
        rc, _ = self.run_(db, fake, chat="42,222,333")
        self.assertEqual(rc, 0)
        for chat in ("42", "222", "333"):
            self.assert_once(fake, chat)
            self.assertEqual(statuses(db, chat), {"delivered": 2})

    def test_exact_error_retries_only_that_chat(self):
        db = self.db()
        fake = FakeTG(**{"333": [err(400, "Bad Request")]})
        rc, _ = self.run_(db, fake, chat="42,333")
        self.assertEqual(rc, 1)
        rc, _ = self.run_(db, fake, chat="42,333")
        self.assertEqual(rc, 0)
        self.assertEqual(fake.copies("42", "@u0"), 1)
        self.assertEqual(fake.copies("333", "@u0"), 1)

    def test_blocked_extra_chat_does_not_fail_run(self):
        fake = FakeTG(**{"222": [err(403, "Forbidden: bot was blocked by the user")]})
        rc, out = self.run_(self.db(), fake, chat="42,222")
        self.assertEqual(rc, 0)
        self.assertIn("1 of 2 chats", out)

    def test_old_log_is_not_resent_after_upgrade(self):
        db = self.db(2)
        db.execute("INSERT INTO notified(post_id,list,sent_at,message_id) VALUES('900','list1','x',1)")
        db.commit()
        fake = FakeTG()
        fake.add("42", "bot", "old digest")
        rc, _ = self.run_(db, fake, chat="42,333")
        self.assertEqual(rc, 0)
        for chat in ("42", "333"):
            self.assertEqual(fake.copies(chat, "@u0"), 0)
            self.assertEqual(fake.copies(chat, "@u1"), 1)
        self.assertEqual(statuses(db, "333"), {"legacy": 1, "delivered": 1})
        self.assertIsNone(db.execute("SELECT message_id FROM chat_delivery WHERE chat_id='333' "
                                     "AND status='legacy'").fetchone()[0])  # primary's id is not 333's

    def test_delivery_command_resolves_by_hand(self):
        db = self.db()
        fake = FakeTG(**{"42": ["drop"]})
        self.run_(db, fake)
        parse = cli.build_parser().parse_args
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.cmd_delivery(parse(["delivery"]), db=db, creds=(BOT, "42"))
        line = [x for x in buf.getvalue().splitlines() if x.startswith("unknown:")][0]
        key = line.split(" id ")[1].split()[0]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_delivery(parse(["delivery", "--resolve", "42", key]), db=db,
                                              creds=(BOT, "42")), 2)
            self.assertEqual(cli.cmd_delivery(parse(["delivery", "--resolve", "42", key, "--absent"]), db=db,
                                              creds=(BOT, "42")), 0)
        self.assertEqual(statuses(db), {})
        self.run_(db, fake)
        self.assertEqual(fake.copies("42", "@u0"), 1)


class Secrets(unittest.TestCase):
    def test_token_not_in_output(self):
        db = c.open_db(":memory:")
        put(db, 1)
        for script in ([err(400, "see https://api.telegram.org/bot%s/sendMessage" % BOT)],
                       [RuntimeError("conn to /bot%s/x failed %s" % (BOT, BOT))],
                       [err(429, retry_after=1), err(429, BOT, retry_after=1)]):
            db.execute("DELETE FROM notified")
            db.execute("DELETE FROM chat_delivery")
            db.commit()
            clock = Clock()
            p = Poster(clock, script)
            rc, out = run_notify(db, p, clock)
            self.assertEqual(rc, 1)
            self.assertNotIn(BOT, out)
            self.assertNotIn("SECRET_bot", out)

    def test_setup_lists_chats_and_scrubs(self):
        updates = {"ok": True, "result": [
            {"update_id": 1, "message": {"chat": {"id": 55, "type": "private", "first_name": "Andrew"}}},
            {"update_id": 2, "message": {"chat": {"id": -100777, "type": "supergroup", "title": "Radar chat"}}},
            {"update_id": 3, "channel_post": {"chat": {"id": -100888, "type": "channel", "title": "Ch", "username": "chx"}}},
            {"update_id": 4, "message": {"chat": {"id": 55, "type": "private", "first_name": "Andrew"}}}]}
        poster = lambda t, m, p: (200, updates)  # noqa: E731
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.cmd_tg_setup(None, creds=(BOT, None), poster=poster)
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        for s in ("55", "private", "Andrew", "-100777", "supergroup", "Radar chat", "-100888", "channel", "@chx"):
            self.assertIn(s, out)
        self.assertEqual(out.count("Andrew"), 1)
        self.assertNotIn(BOT, out)
        bad = lambda t, m, p: err(401, "Unauthorized " + BOT)  # noqa: E731
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.cmd_tg_setup(None, creds=(BOT, None), poster=bad)
        self.assertEqual(rc, 1)
        self.assertNotIn(BOT, buf.getvalue())

    def test_tg_test_sends_one(self):
        clock = Clock()
        p = Poster(clock)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.cmd_tg_test(None, creds=(BOT, "42"), poster=p, sleep=clock.sleep, clock=clock.now)
        self.assertEqual((rc, len(p.calls)), (0, 1))
        self.assertEqual(p.calls[0][1], "sendMessage")

    def test_env_loading_does_not_touch_real_env(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, ".env")
            with open(f, "w") as fh:
                fh.write('X_BEARER_TOKEN=xt\nTELEGRAM_BOT_TOKEN="%s"\nTELEGRAM_CHAT_ID=-100\n' % BOT)
            self.assertEqual(tg.load_creds(env={}, env_file=f), (BOT, "-100"))
            self.assertEqual(c.load_token(env={}, env_file=f), "xt")
            self.assertEqual(tg.load_creds(env={"TELEGRAM_CHAT_ID": "9"}, env_file=f)[1], "9")
            self.assertEqual(tg.load_creds(env={}, env_file=os.path.join(d, "none")), (None, None))


class RunCmd(unittest.TestCase):
    def test_run_is_scan_then_notify(self):
        order = []
        args = cli.build_parser().parse_args(["run"])
        with mock.patch.object(cli, "cmd_scan", lambda a: order.append("scan") or 0), \
                mock.patch.object(cli, "cmd_notify", lambda a, **k: order.append("notify") or 0):
            self.assertEqual(cli.cmd_run(args), 0)
        self.assertEqual(order, ["scan", "notify"])

    def test_run_skips_notify_when_scan_misconfigured(self):
        order = []
        args = cli.build_parser().parse_args(["run"])
        with mock.patch.object(cli, "cmd_scan", lambda a: order.append("scan") or 2), \
                mock.patch.object(cli, "cmd_notify", lambda a, **k: order.append("notify") or 0):
            self.assertEqual(cli.cmd_run(args), 2)
        self.assertEqual(order, ["scan"])


if __name__ == "__main__":
    unittest.main()
