"""Telegram delivery: issue building (X Radar format), message splitting, rate-limited sender."""
import html
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

from . import core as c

TZ = ZoneInfo("Europe/Warsaw")
API = "https://api.telegram.org"
MSG_LIMIT = 4096
PAUSE_CHAT = 1.1    # >= 1 s between messages to one chat
PAUSE_GROUP = 3.1   # groups/channels: <= 20 messages per minute
PAUSE_MARGIN = 0.01
CONT_RESERVE = len("(продолжение 99/99)\n\n")

TG_DEFAULTS = {"max_messages_per_run": 20, "max_per_topic": 7, "max_list2": 10, "max_entries_per_run": 30}


class TgStop(Exception):
    """Sending must stop. Message is already scrubbed.

    delivery_unknown is true when the request may have reached Telegram but its
    response was lost. Such a request must not be retried automatically.
    """

    def __init__(self, message, delivery_unknown=False, code=None):
        super().__init__(message)
        self.delivery_unknown = delivery_unknown
        self.code = code


def tg_cfg(cfg):
    out = dict(TG_DEFAULTS)
    out.update(cfg.get("telegram") or {})
    return out


def tg_scrub(text, token):
    text = str(text)
    if token:
        text = text.replace(token, "***")
    return re.sub(r"bot\d+:[A-Za-z0-9_\-]+", "bot***", text)


def load_creds(env=None, env_file=None):
    return (c.load_env_var("TELEGRAM_BOT_TOKEN", env, env_file),
            c.load_env_var("TELEGRAM_CHAT_ID", env, env_file))


# ---------- transport ----------
def http_post(token, method, payload):
    """Real network call. Returns (status, parsed_json_dict). Network errors -> TgStop (scrubbed)."""
    req = urllib.request.Request(
        "%s/bot%s/%s" % (API, token, method), data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "x-radar/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status, body = r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        raise TgStop("network error: %s" % tg_scrub(e, token), delivery_unknown=True)
    try:
        return status, json.loads(body)
    except ValueError:
        return status, {"ok": False, "description": body[:300]}


class Sender:
    """Sends messages one by one with Telegram-safe pacing and 429 handling."""

    def __init__(self, token, chat_id, poster=http_post, sleep=time.sleep, clock=time.monotonic, log=print):
        self.token, self.chat_id = token, str(chat_id)
        self.poster, self.sleep, self.clock, self.log = poster, sleep, clock, log
        self.pause = PAUSE_GROUP if not re.fullmatch(r"\d+", self.chat_id) else PAUSE_CHAT
        self.last = None

    def _pace(self):
        if self.last is not None:
            wait = self.pause - (self.clock() - self.last)
            if wait > 0:
                self.sleep(wait + PAUSE_MARGIN)

    def _call(self, method, payload):
        try:
            return self.poster(self.token, method, payload)
        except TgStop:
            raise
        except Exception as e:  # noqa: BLE001
            raise TgStop("request failed: %s" % tg_scrub(e, self.token), delivery_unknown=True)

    def request(self, method, payload):
        """One paced call without retries -> (status, body). Raises TgStop."""
        self._pace()
        try:
            return self._call(method, payload)
        finally:
            self.last = self.clock()

    def send(self, text):
        """Returns message_id. Raises TgStop (second 429 or any other error)."""
        payload = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML",
                   "link_preview_options": {"is_disabled": True}}
        for attempt in (1, 2):
            self._pace()
            status, body = self._call("sendMessage", payload)
            self.last = self.clock()
            if status == 200 and body.get("ok"):
                return (body.get("result") or {}).get("message_id")
            code = body.get("error_code", status)
            if code == 429:
                if attempt == 2:
                    raise TgStop("HTTP 429 twice in a row, sending stopped; the rest stays queued", code=429)
                try:
                    ra = float((body.get("parameters") or {}).get("retry_after"))
                except (TypeError, ValueError):
                    ra = 5.0
                self.log("Telegram 429: waiting %.0f s and retrying once" % (ra + 1))
                self.sleep(ra + 1)
                continue
            raise TgStop("Telegram error %s: %s" % (code, tg_scrub(body.get("description", ""), self.token)),
                         code=code)


# ---------- delivery probes (private chats: message ids are sequential per chat) ----------
def _probe(sender, method, payload):
    """-> 'ok' | 'not_modified' | 'not_found' | 'cant_edit' | None (any other answer: unclear)."""
    try:
        status, body = sender.request(method, dict(payload, chat_id=sender.chat_id))
    except TgStop:
        return None
    if status == 200 and body.get("ok"):
        return "ok"
    desc = str(body.get("description", "")).lower()
    if body.get("error_code", status) != 400:
        return None
    for key, res in (("message is not modified", "not_modified"), ("message to edit not found", "not_found"),
                     ("message can't be edited", "cant_edit")):
        if key in desc:
            return res
    return None


def probe_owner(sender, mid):
    """Who owns message mid, with no visible change for our messages (they carry no buttons):
    'bot' (ours, no buttons), 'other' (user's/service message, or a bot message with buttons),
    'missing', or None (unclear)."""
    r = _probe(sender, "editMessageReplyMarkup", {"message_id": mid})
    return {"not_modified": "bot", "cant_edit": "other", "ok": "other", "not_found": "missing"}.get(r)


def probe_text(sender, mid, text):
    """Re-send the same text as an edit: 'same' if message mid already has exactly this text,
    'changed' if Telegram applied it (the message now holds this text), None if unclear."""
    r = _probe(sender, "editMessageText", {"message_id": mid, "text": text, "parse_mode": "HTML",
                                           "link_preview_options": {"is_disabled": True}})
    return {"not_modified": "same", "ok": "changed"}.get(r)


def chat_ids(value):
    """TELEGRAM_CHAT_ID may list several chats: "111,222 333". First one is primary."""
    return [x for x in re.split(r"[,\s]+", str(value or "").strip()) if x]


class MultiSender:
    """Primary chat drives the run exactly like Sender; extra chats are best-effort.

    A failure in an extra chat (bot not started, blocked, 429 twice) is logged, that chat
    is skipped for the rest of the run, and neither the primary nor the others stop.
    """

    def __init__(self, token, chats, log=print, **kw):
        ids = chat_ids(chats)
        self.log = log
        self.primary = Sender(token, ids[0], log=log, **kw)
        self.extra = [Sender(token, i, log=log, **kw) for i in ids[1:]]
        self.failed = {}

    def send(self, text):
        mid = self.primary.send(text)
        for s in self.extra:
            if s.chat_id in self.failed:
                continue
            try:
                s.send(text)
            except TgStop as e:
                self.failed[s.chat_id] = str(e)
                self.log("chat %s skipped for this run: %s" % (s.chat_id, e))
        return mid


def setup_chats(token, poster=http_post):
    """getUpdates -> [{'id','type','name'}] (unique by id). Raises TgStop."""
    try:
        status, body = poster(token, "getUpdates", {"timeout": 0})
    except TgStop:
        raise
    except Exception as e:  # noqa: BLE001
        raise TgStop("request failed: %s" % tg_scrub(e, token))
    if status != 200 or not body.get("ok"):
        raise TgStop("Telegram error %s: %s" % (body.get("error_code", status),
                                                tg_scrub(body.get("description", ""), token)))
    seen = {}
    for u in body.get("result") or []:
        for key in ("message", "edited_message", "channel_post", "edited_channel_post", "my_chat_member"):
            ch = (u.get(key) or {}).get("chat")
            if ch and ch.get("id") is not None and ch["id"] not in seen:
                name = ch.get("title") or ("@" + ch["username"] if ch.get("username") else None) or \
                    " ".join(x for x in (ch.get("first_name"), ch.get("last_name")) if x) or "?"
                if ch.get("username") and ch.get("title"):
                    name += " (@%s)" % ch["username"]
                seen[ch["id"]] = {"id": ch["id"], "type": ch.get("type", "?"), "name": name}
    return list(seen.values())


# ---------- issue building ----------
def esc(s):
    return html.escape(s or "", quote=False)


def len16(s):
    return len(s.encode("utf-16-le")) // 2


def tg_hook(text, limit=120):
    return c.hook(re.sub(r"https?://t\.co/\S*", "", text or ""), limit)


def kind_label(mt):
    return {"video": "🎬 видео", "photo": "🖼 фото"}.get(c.fmt_kind(mt), "📝 текст")


def entry_list1(n, r, niche=None):
    lines = ["%d. @%s · %s → %s (×%s)" % (n, esc(r["username"] or "?"), c.fmt_num(r["followers"]),
                                          c.fmt_num(r["impressions"]), c.fmt_ratio(c.ratio_of(r)))]
    if niche:
        lines[0] += " · %s" % esc(niche)
    h = tg_hook(r["text"])
    if h:
        lines.append("<i>%s</i>" % esc(h))
    lines.append("%s · ❤️ %s · 🔖 %s" % (kind_label(r["media_type"]), c.fmt_num(r["likes"]),
                                         c.fmt_num(r["bookmarks"])))
    lines.append(esc(r["url"]))
    return "\n".join(lines)


def entry_list2(n, r):
    lines = ["%d. @%s · %s просмотров · 🔖 %s" % (n, esc(r["username"] or "?"), c.fmt_num(r["impressions"]),
                                                  c.fmt_num(r["bookmarks"]))]
    h = tg_hook(r["text"])
    if h:
        lines.append("<i>%s</i>" % esc(h))
    lines.append("%s · %s" % (kind_label(r["media_type"]), esc(r["url"])))
    return "\n".join(lines)


def header_text(now):
    return "<b>XRadar %s</b>" % now.astimezone(TZ).strftime("%d.%m")


def select_candidates(rows, notified, cfg, now):
    """Returns (l1_rows, l2_rows): not-yet-notified posts, capped. l1 sorted by ratio desc, l2 by views desc.
    A post eligible for list1 is never shown in list2."""
    t = tg_cfg(cfg)
    fresh = [r for r in rows if r["id"] not in notified]
    a, b = c.eligible(fresh, cfg, now)
    in_a = {r["id"] for r in a}
    b = [r for r in b if r["id"] not in in_a]
    key1 = lambda r: (-c.ratio_of(r), r["id"])  # noqa: E731
    by_topic = {}
    for r in sorted(a, key=key1):
        by_topic.setdefault(r["topic"], []).append(r)
    cand1 = [r for lst in by_topic.values() for r in lst[:t["max_per_topic"]]]
    cand1.sort(key=key1)
    cand1 = cand1[:t["max_entries_per_run"]]  # cap for list1 only; list2 has its own max_list2
    b.sort(key=lambda r: (-r["impressions"], r["id"]))
    return cand1, b[:t["max_list2"]]


def build_units(l1, l2, cfg, counts):
    """-> list of units {'text','post_id','list','section'}; every niche of list1 and of list2 is its own
    section (own message). Niches ordered by their best post (× for list1, views for list2), posts inside
    keep that order. Section header is glued to its first entry; empty niches produce nothing."""
    names = {n["id"]: n["name"] for n in cfg.get("niches", [])}
    units = []
    for lst, rows, title, entry in (("list1", l1, "📈 <b>%s</b>", entry_list1),
                                    ("list2", l2, "🔥 <b>Начинает залетать · %s</b>", entry_list2)):
        groups = {}
        for r in rows:  # rows are already sorted best-first
            groups.setdefault(r["topic"], []).append(r)
        for tp in groups:  # dict keeps first-seen order = order of each niche's best post
            head = title % esc(names.get(tp, tp))
            if lst == "list1" and counts.get(tp) is not None:
                head += " · %s постов" % c.fmt_num(counts[tp])
            for i, r in enumerate(groups[tp], 1):
                body = entry(i, r)
                units.append({"text": (head + "\n" + body) if i == 1 else body, "post_id": r["id"],
                              "list": lst, "section": (lst, tp)})
    return units


def pack(units, header):
    """Split into messages (lists of units), each <= 4096 incl. headers. Every section starts a new
    message; a section longer than one message continues in the next one, split on entry boundaries."""
    msgs = []
    used = 0
    for u in units:
        sec = u.get("section")
        if not msgs or sec != msgs[-1][-1].get("section"):
            msgs.append([u])
            used = (len16(header) + 2 if len(msgs) == 1 else 0) + len16(u["text"])
            continue
        need = len16(u["text"]) + 2
        if used + need > MSG_LIMIT:
            msgs.append([u])
            used = CONT_RESERVE + len16(u["text"])
            continue
        msgs[-1].append(u)
        used += need
    return msgs


def render(msgs, header):
    """-> [(text, units)]; first message carries the issue header, a message that continues the previous
    section starts with '(продолжение)', others start straight with their section header."""
    out = []
    prev = None
    for i, us in enumerate(msgs):
        body = "\n\n".join(u["text"] for u in us)
        if i == 0:
            body = header + "\n\n" + body
        elif prev is not None and us[0].get("section") == prev:
            body = "(продолжение)\n\n" + body
        out.append((body, us))
        prev = us[-1].get("section")
    return out


def build_issue(rows, notified, counts, cfg, now):
    """-> (messages [(text, units)], not_sent). Messages already cut to max_messages_per_run;
    not_sent = eligible fresh posts left out by any cap (entries, per-topic, list2, messages)."""
    l1, l2 = select_candidates(rows, notified, cfg, now)
    a, b = c.eligible([r for r in rows if r["id"] not in notified], cfg, now)
    total = len({r["id"] for r in a} | {r["id"] for r in b})
    units = build_units(l1, l2, cfg, counts)
    if not units:
        return [], 0
    header = header_text(now)
    msgs = pack(units, header)
    k = tg_cfg(cfg)["max_messages_per_run"]
    sent = sum(len(m) for m in msgs[:k])
    return render(msgs[:k], header), total - sent
