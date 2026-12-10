Task: move X Radar on the server `<SERVER_IP>` from cron to a systemd service that restarts itself on failure.

What already exists (done by Claude on 19.10.2026):
- Code in `/home/fisher/x_radar_app/x_radar`, owned by `fisher`. Next to it are `.env` (permissions 600) and `x_radar.db` with the history of sent posts.
- `server/scheduler.py` is a long-lived process. Once a day at 16:00 Europe/Warsaw it runs `python3 -m x_radar run --niches --no-trends`. At most 2 attempts per day; it keeps state in `server/state.json` and writes a log to `server/scheduler.log`.
- It is currently kept alive by the `fisher` user's crontab: two lines, `*/5` and `@reboot`, both through `flock -n .../server/.lock`.

Why Claude did not do it: root does not accept key login, `fisher` has passwordless sudo only for the funding-scanner commands, and Claude does not enter passwords. It has no way to install units into `/etc/systemd/system`.

What to do:
1. Create `/etc/systemd/system/x-radar.service`:
   - `User=fisher`, `Group=fisher`, `WorkingDirectory=/home/fisher/x_radar_app`;
   - `ExecStart=/usr/bin/flock -n /home/fisher/x_radar_app/x_radar/server/.lock /usr/bin/python3 /home/fisher/x_radar_app/x_radar/server/scheduler.py`;
   - `Restart=always`, `RestartSec=30`;
   - `WantedBy=multi-user.target`.
   No timer is needed: the 16:00 Warsaw time and the protection against repeated spending are already inside `scheduler.py`.
2. Remove from the `fisher` crontab only the two X Radar lines and the comment above them. Do not touch anything else in the crontab. Then stop the process started by cron: `pkill -f x_radar/server/scheduler.py`.
3. `systemctl daemon-reload && systemctl enable --now x-radar.service`.
4. Verify:
   - `systemctl is-active` and `is-enabled` show active and enabled;
   - exactly one copy of `scheduler.py` is running;
   - a new "scheduler up" line has appeared in `scheduler.log`;
   - after `kill -9` of the process, systemd brings it back in about 30 seconds;
   - after all checks, one copy is still running.
5. Do not run `x_radar run` manually: every run costs X API money and sends messages to the bot.

Forbidden:
- changing access: SSH, keys, sudoers, users, passwords, firewall;
- touching other services on the server (funding-scanner and others);
- changing `.env`, `x_radar.db` and `server/state.json`;
- printing tokens in chat.

At the end, write briefly:
- the full text of the unit;
- what was removed from the crontab;
- the results of the checks from step 4 with the command output;
- if something did not work, what exactly and why.
