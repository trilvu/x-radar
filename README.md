# x_radar: a scanner for "taking off" X posts

Python 3.11, stdlib only. The network is used only by the commands `scan` (without --dry-run), `check-ids`, `notify` (without --dry-run), `tg-setup`, `tg-test`, `run`.

## Setup: what to put where

### 1. Requirements
- Python **3.11+** (stdlib only, nothing to `pip install`). On Windows also run `pip install tzdata` (needed for the Europe/Warsaw time zone) and set `PYTHONUTF8=1` (otherwise printing emoji to the console fails).
- An X API **Bearer token** (X Developer Portal → your app → Keys and tokens → Bearer Token). Reads are paid: see "Spend" below.
- A Telegram bot token from [@BotFather](https://t.me/BotFather) (`/newbot`).

### 2. Get the code into a folder named `x_radar`
The code is a Python package and is imported as `x_radar`, so the folder **must** be called `x_radar` (the repo name `x-radar` will not work):

    mkdir xr && cd xr
    git clone https://github.com/trilvu/x-radar.git x_radar

All commands below are run from the parent folder (`xr` here), not from inside `x_radar`.

### 3. Create `x_radar/.env`
    cp x_radar/.env.example x_radar/.env

Fill in three lines (no quotes, no spaces around `=`):

| Key | Where to get it | Example |
|---|---|---|
| `X_BEARER_TOKEN` | X Developer Portal → Keys and tokens → Bearer Token | `X_BEARER_TOKEN=AAAA...` |
| `TELEGRAM_BOT_TOKEN` | @BotFather after `/newbot` | `TELEGRAM_BOT_TOKEN=123456789:AA...` |
| `TELEGRAM_CHAT_ID` | step 4 below | `TELEGRAM_CHAT_ID=123456789` or `123456789,-1001234567890` |

On a server: `chmod 600 x_radar/.env`. Never commit `.env` (it is in `.gitignore`). Environment variables with the same names override the file.

### 4. Find `TELEGRAM_CHAT_ID`
1. Open your bot in Telegram and press **/start** (for a group or channel: add the bot and post any message there).
2. Run `python3 -m x_radar tg-setup`. It prints `chat_id`, type and name of every chat that wrote to the bot.
3. Copy the id into `.env` as `TELEGRAM_CHAT_ID`. Several chats: comma-separated, the first one is the primary (see "Key").
4. Check: `python3 -m x_radar tg-test` must deliver a test message to every chat.

### 5. Choose what to scan (`x_radar/config.json`)
- **Niches** (what production uses): `niches[]`, each with `id`, `name`, `keywords` (an X search query, ≤ 512 chars together with the filters) and `enabled`. Currently only `ai_tools` has `"enabled": true`.
- **Trends**: `trends.woeids` (regions, `1` = worldwide, `23424977` = USA), `use_top_n`, `blocklist`.
- **Thresholds**: `list1` (small accounts that took off: followers between `min_followers` and `max_followers`, at least `min_views`, views/followers ≥ `min_ratio`), `list2` (any account with ≥ `min_views`), both no older than `max_age_hours`. A niche may override `list1_min_views`.
- **Money caps**: `daily_post_read_cap`, `run_post_read_cap`. Keep them; they stop a run before it overspends.
- **Telegram volume**: `telegram.max_messages_per_run`, `max_per_topic`, `max_list2`, `max_entries_per_run`.

### 6. Check without spending money
    python3 -m x_radar scan --dry-run
    python3 -m x_radar notify --dry-run --fixture x_radar/tests/fixtures/notify_sample.json

Both work offline and send nothing.

### 7. First real run
    python3 -m x_radar run --niches --no-trends    # same as production: enabled niches only, then Telegram
    python3 -m x_radar cost                        # what it cost

Each real run spends X API money (up to ~$5 with the default caps) and posts to the bot.

### 8. Run daily
Start `server/scheduler.py` as a long-lived process (it runs the command above once a day at 16:00 Europe/Warsaw, catches up until 19:00, max 2 attempts a day). On Linux use a systemd unit, see "Production run on the server" and `server/CODEX_SYSTEMD_PROMPT.md`; replace the paths `/home/fisher/x_radar_app` with yours. Files created at runtime and never to be copied over: `.env`, `x_radar.db` (history of sent posts), `server/state.json`, `server/scheduler.log`.

## Key
Copy `.env.example` to `.env` and put `X_BEARER_TOKEN=...` in it (or export the environment variable).
`.env` and `*.db` are in `.gitignore`. The token is never printed and is stripped from error texts.
For Telegram, the same file holds `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` (the bot token is likewise stripped from any output). `TELEGRAM_CHAT_ID` may list several chats separated by commas. The first one is the primary: if delivery to it fails, the broadcast stops and posts are not marked as sent. If delivery to an additional chat fails (the user did not press /start or blocked the bot), that chat is skipped for the rest of the run and the others receive everything. Every recipient must press /start in the bot first.

## Running
From the folder `/Users/USER/work_folder_claude`:

    python3 -m x_radar scan --dry-run                    # no network: trends from tests/fixtures/trends_sample.json, topics and URLs
    python3 -m x_radar scan                              # run over trends (trends only by default)
    python3 -m x_radar scan --niches                     # + niches with enabled=true
    python3 -m x_radar scan --niche crypto gaming        # + specific niches (even if enabled=false)
    python3 -m x_radar scan --no-trends --niche crypto   # niches only, no trends
    python3 -m x_radar digest [--out file.md]            # digests/YYYY-MM-DD_HH.md
    python3 -m x_radar check-ids --csv path.csv          # calibration against links from a CSV
    python3 -m x_radar cost                              # spend today / 7 days
    python3 -m x_radar tg-setup                          # getUpdates: chat_id, type and title of chats (after /start to the bot); does not change .env
    python3 -m x_radar tg-test                           # one test message
    python3 -m x_radar notify [--dry-run]                # Telegram digest from posts not yet sent
    python3 -m x_radar notify --dry-run --fixture x_radar/tests/fixtures/notify_sample.json   # on mock data
    python3 -m x_radar run                               # scan, then notify (for launchd)

Or `python3 x_radar/run.py <cmd>` from any folder. Tests (offline, on mocks): `python3 -m unittest discover -s x_radar/tests -t .`

## Trends mode (primary)
1. `GET /2/trends/by/woeid/{woeid}?max_trends=N` for each woeid in `trends.woeids` (USA 23424977, world 1). Costs $0.01 per request.
   The response is parsed defensively: `data[]`, name as `trend_name` or `name`, counter as `tweet_count` or `post_count` (may be absent).
2. The result is cached in the DB for `trends.refresh_minutes` (60): a repeated `scan` within that window does not request trends and spends no money.
3. Trends from all woeids are merged and duplicates removed (case-insensitive and ignoring `#`; the entry with the larger counter is kept),
   sorted by `tweet_count` descending, entries without a counter go last.
4. The `trends.blocklist` policy filter; skipped ones are printed as `[skip: politics]`. From the rest, the first `trends.use_top_n` (10) are taken.
5. One search query per topic: `#Tag` and a single word as is, otherwise a phrase in quotes (quotes inside the name are removed;
   a single word with special characters or `OR/AND/NOT` is also quoted), plus
   `lang:en -is:retweet -is:reply min_likes:<min_likes>`. `start_time` = now − 24 h, `sort_order` = `trends.sort_order`
   (`relevancy`: for big topics `recency` would return only the last few minutes), `trends.max_results_per_trend` (100) × `trends.max_pages_per_trend` (1).
6. Posts are written with `source='trend'`, `topic=<trend name>`; the trend counter is stored in the `topic_meta` table for digest headings.

Digest: at the top two overall sections (top 20 by × from list 1 and top 20 by views from list 2, `summary_top_n`),
then lists 1 and 2 by topic (topics ordered by trend counter descending, `top_n_per_topic`/`top_n` per topic). Niches come after trends in the digest.

### Blocklist (PENDING APPROVAL: the starter list was compiled by me, not agreed)
`config.json` → `trends.blocklist`. An item is a substring, case-insensitive (`Trump` matches `#Trump2028`).
An item prefixed with `=` is a whole word, with no letters immediately before/after (`=ICE` matches `ICE raids` but not `Nice`, `Justice`; `=Harris` does not match `Harrison`).
To allow a topic, remove the word; to forbid one, add a line. Config edits apply from the next `scan`
(the trend cache stores the raw list, the filter is applied on every run).

## Niches
Production scans niches only (`run --niches --no-trends`); at the moment only `ai_tools` is enabled.
To enable permanently: set `"enabled": true` on the needed niches and run `scan --niches`. One-off: `scan --niche id`.
Niches run in addition to trends (disable trends with `--no-trends`). Niche query: `(<keywords>) lang:en -is:retweet -is:reply min_likes:20`, ≤ 512.

## Config
`config.json`: list1/list2 thresholds, limits, `trends`, `niches`.

## Spend
The estimate is local, not an X invoice: `reads_log` = unique posts per UTC day × $0.005; trend requests (`trend_requests`, per UTC day) × $0.01.
A successful response counts as a request; errors and 429s do not.
Safeguards: `daily_post_read_cap` (20000, the run does not start and stops) and `run_post_read_cap` (1000 new posts per run;
checked before each page, so it can be exceeded by at most one page).
`scan` prints: trends fetched/skipped/taken, pages and posts per topic, the $ total for the run and for today. `check-ids` also writes to reads_log.
Maximum per run with defaults: 10 topics × 1 page × 100 = 1000 posts ($5.00) + 2 trend requests ($0.02) = $5.02.

## Production run on the server (since 19.10.2026)
- Server `<user>@<SERVER_IP>`, key `~/.ssh/codex_admin_funding`, folder `/home/fisher/x_radar_app/x_radar` (a copy of this folder, with `.env` and `x_radar.db`).
- The systemd service `x-radar.service` (installed by Codex on 19.10, User=fisher, Restart=always, RestartSec=30) keeps `server/scheduler.py` running under `flock -n`. If the process dies, it is running again after 30 s. Cron is no longer used.
- Once a day at 16:00 Europe/Warsaw the scheduler runs `run --niches --no-trends`. A missed run is caught up until 19:00. At most 2 attempts per day; the second only after a failure (crash, 45-minute timeout, rc 2+), 15 minutes later.
- The log is in `server/scheduler.log`, per-day state in `server/state.json`.
- To update the code: `rsync` the x_radar folder without `.env`, `x_radar.db` and `server/state.json`, otherwise you will overwrite the server history. No restart is needed: every run is a new process. `scheduler.py` itself is picked up after `pkill -f server/scheduler.py`: systemd restarts it after 30 s.

## Hourly run via launchd (example, NOT installed)
`~/Library/LaunchAgents/com.xradar.run.plist`:

    <?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
    <plist version="1.0"><dict>
      <key>Label</key><string>com.xradar.run</string>
      <key>ProgramArguments</key><array>
        <string>/usr/bin/python3</string>
        <string>/Users/USER/work_folder_claude/x_radar/run.py</string>
        <string>run</string>
      </array>
      <key>StartInterval</key><integer>3600</integer>
      <key>StandardOutPath</key><string>/Users/USER/work_folder_claude/x_radar/scan.log</string>
      <key>StandardErrorPath</key><string>/Users/USER/work_folder_claude/x_radar/scan.log</string>
    </dict></plist>

To enable (when you decide to): `launchctl load ~/Library/LaunchAgents/com.xradar.run.plist`.
The token is taken from `x_radar/.env`. Check that `/usr/bin/python3` is 3.11+, otherwise give the full path to the right one.

## Telegram (notify)
`telegram` config: `max_messages_per_run` 20, `max_per_topic` 7, `max_list2` 10, `max_entries_per_run` 30.
- Posts are taken that passed list1/list2 (thresholds and age ≤ `max_age_hours` from the config) and are absent from the `notified` table.
  A post already sent in any list is never sent again. A post that passes both lists is shown once, in list1.
  list2 = only posts that do not pass list1. No new posts: nothing is sent.
- The best by sort order (list1 by ×, list2 by views) within the limits; the rest are not marked and may go out later.
- Telegram limits: pause ≥1.1 s between messages; for a chat with a negative id (and a non-numeric one, e.g. `@channel`) ≥3.1 s (≤20/min);
  text ≤4096, splitting only between entries (a section heading is never separated from its first entry), later messages carry "(продолжение 2/3)" (Russian for "continued 2/3"; this is the literal runtime string).
  429: wait `retry_after`+1 s, retry once; a second 429 or any other error: stop, unsent posts are not marked.
  A post is marked in `notified` only after ok=true for the message containing that entry.
- parse_mode=HTML, user text is escaped, link previews are disabled (`link_preview_options.is_disabled`). Heading time: Europe/Warsaw.

Example digest (number formatting `fmt_num`: 542 / 8,9k / 1,2M; × with one decimal if not an integer). This is the literal runtime output, so the Russian strings and decimal commas are unchanged ("постов" = posts, "просмотров" = views, "видео" = video):

    XRadar 19.10 · 14:00

    📈 Nvidia · 125k постов
    1. @gpu_nerd · 3k → 100k (×33,3)
    hook (italic): first line of the post up to 120 characters, without t.co
    🎬 видео · ❤️ 5,4k · 🔖 2,1k
    https://x.com/gpu_nerd/status/1003

    🔥 Начинает залетать
    1. @bigtech · 180k просмотров · 🔖 3,7k
    hook
    🎬 видео · https://x.com/bigtech/status/1004

## Assumptions
- A post found in several topics/niches is stored with the topic of first discovery.
- An old DB migrates itself: `source` and `topic` are added; old posts get `source='niche'`, `topic=niche`. The `niche` column remains (NULL for trends).
- Selection is based on the latest snapshot; followers = followers_at_fetch.
- media_type: video/animated_gif appear in the digest as video; no media is text.
