Задача: перевести X Radar на сервере `<SERVER_IP>` с cron на systemd-сервис, который сам поднимается при падении.

Что уже есть (сделал Claude 19.10.2026):
- Код в `/home/fisher/x_radar_app/x_radar`, владелец `fisher`. Рядом лежат `.env` (права 600) и `x_radar.db` с историей отправленных постов.
- `server/scheduler.py` — долгоживущий процесс. Раз в день в 16:00 Europe/Warsaw он запускает `python3 -m x_radar run --niches --no-trends`. В день не больше 2 попыток, состояние хранит в `server/state.json`, журнал пишет в `server/scheduler.log`.
- Сейчас его держит crontab пользователя `fisher`: две строки, `*/5` и `@reboot`, обе через `flock -n .../server/.lock`.

Почему это не сделал Claude: root по ключу не пускает, у `fisher` sudo без пароля только на команды фандинг-сканера, а пароли Claude не вводит. Ставить юниты в `/etc/systemd/system` ему нечем.

Что сделать:
1. Создай `/etc/systemd/system/x-radar.service`:
   - `User=fisher`, `Group=fisher`, `WorkingDirectory=/home/fisher/x_radar_app`;
   - `ExecStart=/usr/bin/flock -n /home/fisher/x_radar_app/x_radar/server/.lock /usr/bin/python3 /home/fisher/x_radar_app/x_radar/server/scheduler.py`;
   - `Restart=always`, `RestartSec=30`;
   - `WantedBy=multi-user.target`.
   Таймер не нужен: время 16:00 по Варшаве и защита от повторных трат уже внутри `scheduler.py`.
2. Убери из crontab `fisher` только две строки X Radar и комментарий над ними. Ничего другого в crontab не трогай. Затем останови процесс, который запустил cron: `pkill -f x_radar/server/scheduler.py`.
3. `systemctl daemon-reload && systemctl enable --now x-radar.service`.
4. Проверь:
   - `systemctl is-active` и `is-enabled` показывают active и enabled;
   - запущена ровно одна копия `scheduler.py`;
   - в `scheduler.log` появилась новая строка «scheduler up»;
   - после `kill -9` процесса systemd поднимает его примерно через 30 секунд;
   - после всех проверок по-прежнему работает одна копия.
5. Не запускай `x_radar run` вручную: каждый прогон стоит денег X API и шлёт сообщения в бота.

Запрещено:
- менять доступы: SSH, ключи, sudoers, пользователей, пароли, firewall;
- трогать другие сервисы на сервере (funding-scanner и прочие);
- менять `.env`, `x_radar.db` и `server/state.json`;
- выводить токены в чат.

В конце коротко напиши:
- полный текст юнита;
- что удалено из crontab;
- результаты проверок из п.4 с выводом команд;
- если что-то не получилось, что именно и почему.
