# x_radar: сканер «залетевших» постов X

Python 3.11, только stdlib. Сеть вызывается только командами `scan` (без --dry-run), `check-ids`, `notify` (без --dry-run), `tg-setup`, `tg-test`, `run`.

## Ключ
Скопируй `.env.example` в `.env` и впиши `X_BEARER_TOKEN=...` (или экспортируй переменную окружения).
`.env` и `*.db` в `.gitignore`. Токен нигде не печатается и вырезается из текстов ошибок.
Для Telegram там же: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (токен бота так же вырезается из любого вывода). В `TELEGRAM_CHAT_ID` можно перечислить несколько чатов через запятую. Первый главный: если ему не дошло, рассылка останавливается и посты не помечаются отправленными. Если не дошло дополнительному (не нажал /start, заблокировал бота), этот чат пропускается до конца прогона, остальные получают всё. Каждый получатель должен сначала нажать /start в боте.

## Запуск
Из папки `/Users/USER/work_folder_claude`:

    python3 -m x_radar scan --dry-run                    # без сети: тренды из tests/fixtures/trends_sample.json, темы и URL
    python3 -m x_radar scan                              # прогон по трендам (по умолчанию только тренды)
    python3 -m x_radar scan --niches                     # + ниши с enabled=true
    python3 -m x_radar scan --niche crypto gaming        # + конкретные ниши (даже если enabled=false)
    python3 -m x_radar scan --no-trends --niche crypto   # только ниши, без трендов
    python3 -m x_radar digest [--out file.md]            # digests/YYYY-MM-DD_HH.md
    python3 -m x_radar check-ids --csv path.csv          # калибровка по ссылкам из CSV
    python3 -m x_radar cost                              # расход сегодня / 7 дней
    python3 -m x_radar tg-setup                          # getUpdates: chat_id, тип и название чатов (после /start боту); .env не меняет
    python3 -m x_radar tg-test                           # одно тестовое сообщение
    python3 -m x_radar notify [--dry-run]                # выпуск в Telegram из ещё не отправленных постов
    python3 -m x_radar notify --dry-run --fixture x_radar/tests/fixtures/notify_sample.json   # на моковых данных
    python3 -m x_radar run                               # scan, затем notify (для launchd)

Либо `python3 x_radar/run.py <cmd>` из любой папки. Тесты (офлайн, на моках): `python3 -m unittest discover -s x_radar/tests -t .`

## Режим трендов (основной)
1. `GET /2/trends/by/woeid/{woeid}?max_trends=N` для каждого woeid из `trends.woeids` (США 23424977, мир 1). Цена $0,01 за запрос.
   Ответ читается устойчиво: `data[]`, имя `trend_name` или `name`, счётчик `tweet_count` или `post_count` (может не быть).
2. Результат кешируется в БД на `trends.refresh_minutes` (60): повторный `scan` в этот срок трендов не запрашивает и денег не тратит.
3. Тренды всех woeid объединяются, дубли убираются (без учёта регистра и `#`; остаётся запись с большим счётчиком),
   сортировка по `tweet_count` по убыванию, без счётчика в конец.
4. Фильтр политики `trends.blocklist`; пропущенные печатаются как `[skip: politics]`. Из оставшихся берутся первые `trends.use_top_n` (10).
5. По каждой теме один поисковый запрос: `#Tag` и одно слово как есть, иначе фраза в кавычках (кавычки внутри названия убираются;
   одиночное слово со спецсимволами или `OR/AND/NOT` тоже берётся в кавычки), плюс
   `lang:en -is:retweet -is:reply min_likes:<min_likes>`. `start_time` = сейчас − 24 ч, `sort_order` = `trends.sort_order`
   (`relevancy`: для больших тем `recency` дал бы только последние минуты), `trends.max_results_per_trend` (100) × `trends.max_pages_per_trend` (1).
6. Посты пишутся с `source='trend'`, `topic=<название тренда>`; счётчик тренда хранится в таблице `topic_meta` для заголовков digest.

Digest: сверху два общих раздела (топ-20 по × из списка 1 и топ-20 по просмотрам из списка 2, `summary_top_n`),
затем списки 1 и 2 по темам (темы по убыванию счётчика тренда, `top_n_per_topic`/`top_n` на тему). Ниши в digest идут после трендов.

### Blocklist (НА УТВЕРЖДЕНИЕ: стартовый список составлен мной, не согласован)
`config.json` → `trends.blocklist`. Элемент = подстрока, без учёта регистра (`Trump` ловит `#Trump2028`).
Элемент с префиксом `=` = целое слово, без букв сразу до/после (`=ICE` ловит `ICE raids`, но не `Nice`, `Justice`; `=Harris` не ловит `Harrison`).
Чтобы разрешить тему, удали слово; чтобы запретить, добавь строку. Правка конфига применяется со следующего `scan`
(кеш трендов хранит сырой список, фильтр применяется при каждом прогоне).

## Ниши (опция, по умолчанию выключены)
Блок `niches` сохранён, у всех `"enabled": false`, ключевые слова не менялись (**черновик, на утверждение**).
Включить постоянно: поставь `"enabled": true` нужным нишам и запускай `scan --niches`. Разово: `scan --niche id`.
Ниши запускаются в дополнение к трендам (отключить тренды: `--no-trends`). Запрос ниши: `(<keywords>) lang:en -is:retweet -is:reply min_likes:20`, ≤ 512.

## Конфиг
`config.json`: пороги list1/list2, лимиты, `trends`, `niches`.

## Расход
Оценка локальная, не счёт X: `reads_log` = уникальные посты за UTC-сутки × $0,005; запросы трендов (`trend_requests`, по UTC-дням) × $0,01.
Успешный ответ = учтённый запрос; ошибки и 429 не считаются.
Защиты: `daily_post_read_cap` (20000, прогон не стартует и останавливается) и `run_post_read_cap` (1000 новых постов за прогон;
проверяется перед каждой страницей, поэтому превышение возможно не более чем на одну страницу).
`scan` печатает: тренды получены/пропущены/взяты, по каждой теме страницы и посты, итог $ за прогон и за сегодня. `check-ids` тоже пишет в reads_log.
Максимум за прогон при дефолтах: 10 тем × 1 страница × 100 = 1000 постов ($5,00) + 2 запроса трендов ($0,02) = $5,02.

## Боевой запуск на сервере (с 19.10.2026)
- Сервер `<user>@<SERVER_IP>`, ключ `~/.ssh/codex_admin_funding`, папка `/home/fisher/x_radar_app/x_radar` (копия этой папки, с `.env` и `x_radar.db`).
- systemd-сервис `x-radar.service` (поставил Codex 19.10, User=fisher, Restart=always, RestartSec=30) держит `server/scheduler.py` под `flock -n`. Если процесс упал, через 30 с он снова работает. Cron больше не используется.
- Планировщик раз в день в 16:00 Europe/Warsaw запускает `run --niches --no-trends`. Пропущенный запуск догоняется до 19:00. В день максимум 2 попытки, вторая только после сбоя (падение, таймаут 45 мин, rc 2+), через 15 минут.
- Журнал в `server/scheduler.log`, состояние по дням в `server/state.json`.
- Обновить код: `rsync` папки x_radar без `.env`, `x_radar.db` и `server/state.json`, иначе затрёшь серверную историю. Перезапуск не нужен: каждый прогон идёт новым процессом. Сам `scheduler.py` подхватывается после `pkill -f server/scheduler.py`: systemd перезапустит его через 30 с.

## Запуск раз в час через launchd (пример, НЕ установлен)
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

Включение (когда решишь): `launchctl load ~/Library/LaunchAgents/com.xradar.run.plist`.
Токен берётся из `x_radar/.env`. Проверь, что `/usr/bin/python3` это 3.11+, иначе укажи полный путь к нужному.

## Telegram (notify)
Конфиг `telegram`: `max_messages_per_run` 20, `max_per_topic` 7, `max_list2` 10, `max_entries_per_run` 30.
- Берутся посты, прошедшие list1/list2 (пороги и возраст ≤ `max_age_hours` из конфига) и отсутствующие в таблице `notified`.
  Пост, уже отправленный в любом списке, не уходит больше никогда. Пост, проходящий оба списка, показывается один раз, в list1.
  list2 = только посты, не проходящие list1. Нет новых постов: ничего не отправляется.
- Лучшие по сортировке (list1 по ×, list2 по просмотрам) в пределах лимитов; остальные не помечаются и могут уйти позже.
- Лимиты Telegram: пауза ≥1,1 с между сообщениями; для чата с отрицательным id (и не числового, например `@channel`) ≥3,1 с (≤20/мин);
  текст ≤4096, деление только между записями (заголовок раздела не отрывается от первой записи), в следующих сообщениях «(продолжение 2/3)».
  429: ждём `retry_after`+1 с, повтор один раз; второй 429 или любая другая ошибка: стоп, неотправленное не помечается.
  Пост помечается в `notified` только после ok=true на сообщение с этой записью.
- parse_mode=HTML, пользовательский текст экранирован, превью ссылок выключено (`link_preview_options.is_disabled`). Время заголовка: Europe/Warsaw.

Пример выпуска (форматирование чисел `fmt_num`: 542 / 8,9k / 1,2M; × с одним знаком, если не целое):

    XRadar 19.10 · 14:00

    📈 Nvidia · 125k постов
    1. @gpu_nerd · 3k → 100k (×33,3)
    хук (курсив): первая строка поста до 120 символов, без t.co
    🎬 видео · ❤️ 5,4k · 🔖 2,1k
    https://x.com/gpu_nerd/status/1003

    🔥 Начинает залетать
    1. @bigtech · 180k просмотров · 🔖 3,7k
    хук
    🎬 видео · https://x.com/bigtech/status/1004

## Допущения
- Пост, найденный в нескольких темах/нишах, хранится с темой первого обнаружения.
- Старая БД мигрирует сама: добавляются `source`, `topic`; старым постам `source='niche'`, `topic=niche`. Колонка `niche` осталась (для трендов NULL).
- Отбор по последнему снапшоту; followers = followers_at_fetch.
- media_type: video/animated_gif в дайджесте как video; нет медиа как text.
