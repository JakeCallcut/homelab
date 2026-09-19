# Jake's Homelab

Electricity and gas costs from Octopus, Pi system stats, and broadband speed tests, on one
page. Runs on the Pi, reachable from anywhere over Tailscale.

First-time build instructions are in `SETUP.md`. This file is for using it.

---

## Opening it

| Where | Address |
| --- | --- |
| At home | http://homelab.local:8080 |
| Anywhere, with Tailscale on | http://*pi-tailscale-ip*:8080 |

Find the Tailscale address with `tailscale ip -4` on the Pi. Worth bookmarking on your
phone home screen, since the page is built for a narrow screen.

The theme button in the top right switches light and dark. The choice is saved per device,
so your phone and laptop can differ.

## Reading the page

**The big number** is the total cost of the most recent complete day, electricity plus gas,
including both standing charges. It is not today: smart meter readings reach Octopus about
a day late, so the page shows the last day it has full data for.

**The two rows underneath** split that figure by fuel, with the current unit rate and
standing charge for each.

**The weekly bars** are daily totals with electricity and gas stacked, most recent on the
right. The average is at the right of the caption line.

**The strip** is half-hourly usage for the last full day, midnight to midnight. Switch
between electricity and gas with the two buttons. Hovering a bar shows the time and kWh.

**Broadband** shows the last automatic speed test, a bar history of recent download speeds,
live throughput on the Pi's interface, and ping to each host with jitter and packet loss.
Live throughput is the Pi's own traffic, not the whole house.

**This machine** is processor load, temperature, memory, storage and uptime. The
temperature bar turns red above 70°C and memory above 90%.

**The two buttons at the bottom** force an energy refresh and run a speed test on demand.
The speed test takes about a minute and saturates your connection while it runs.

## Everyday commands

Run these from `~/homelab` on the Pi.

```bash
docker compose ps                      # are both containers up
docker compose logs -f dashboard       # follow the log, Ctrl+C to stop
docker compose logs --tail 50 glances
docker compose restart dashboard       # after a config change
docker compose up -d --build           # after editing app.py or index.html
docker compose down                    # stop everything
```

Quick health check without opening a browser:

```bash
curl -s localhost:8080/healthz
curl -s localhost:8080/api/summary | head -c 400
```

## Changing settings

Edit `.env`, then `docker compose up -d` to apply.

| Setting | Does what |
| --- | --- |
| `POLL_MINUTES` | How often Octopus is polled. 30 is plenty; the data is a day old anyway. |
| `SPEEDTEST_HOURS` | Hours between speed tests. `0` switches them off. |
| `PING_HOSTS` | Comma separated. Add your router's IP to separate home problems from internet ones. |
| `GAS_UNITS` | `m3` for most smart meters, `kwh` for older SMETS1. |
| `CALORIFIC_VALUE` | Gas energy content, 39.5 is the usual UK figure. Your bill states the exact one. |
| `TZ` | Affects which readings fall on which day. |

Colours, layout and wording live at the top of `dashboard/static/index.html`. Everything
that fetches or calculates is in `dashboard/app.py`.

## Updating

```bash
cd ~/homelab
git pull                               # if you edit on the MacBook and push
docker compose up -d --build
```

Update the Glances image occasionally:

```bash
docker compose pull && docker compose up -d
```

## Your data

Readings live in `data/dashboard.db`, a SQLite file. Poking about in it:

```bash
sudo apt install -y sqlite3
sqlite3 data/dashboard.db "SELECT fuel, date(interval_start) d, round(sum(kwh),2) kwh
  FROM consumption GROUP BY fuel, d ORDER BY d DESC LIMIT 14;"
sqlite3 data/dashboard.db "SELECT * FROM speedtest ORDER BY measured_at DESC LIMIT 10;"
sqlite3 data/dashboard.db "SELECT * FROM meta;"     # meter numbers, tariffs, last errors
```

Each poll fetches the last seven days and updates rows in place, so history accumulates
indefinitely from the day you started. Speed tests keep the most recent 96.

Back it up now and then, or before changing anything:

```bash
tar czf ~/homelab-backup-$(date +%F).tar.gz -C ~ homelab
```

To start the energy history over:

```bash
docker compose down
rm data/dashboard.db
docker compose up -d
```

Meters and tariffs are rediscovered automatically and the last seven days refill within a
minute.

## When something looks wrong

**Figures have not moved for a day or more**
Normal for a few hours. Beyond that, check `docker compose logs --tail 30 dashboard`.
Nothing in the log means the poll loop is fine and Octopus has no newer readings; smart
meter data can stall for a day or two at their end.

**Costs show but the kWh look implausible for gas**
Wrong `GAS_UNITS`. The two possibilities differ by a factor of about eleven.

**Cost is zero but kWh look right**
The unit rates did not come back, usually a tariff code Octopus did not recognise. Check
with `sqlite3 data/dashboard.db "SELECT * FROM meta WHERE key LIKE '%tariff%';"`.

**"Glances is not responding"**
`docker compose restart glances`, then `curl -s localhost:61208/api/4/cpu | head -c 100`.

**No speed tests appearing**
Run one manually: `docker compose exec dashboard speedtest-cli --json`. Ookla breaks this
tool from time to time. If it is broken, set `SPEEDTEST_HOURS=0` until you swap in
librespeed-cli, which means editing `run_speedtest` in `app.py`.

**Page unreachable when away from home**
Tailscale, nearly always. `tailscale status` on both ends, and use the Tailscale IP rather
than `homelab.local`, which only resolves on your home network.

**Page unreachable at home too**
SSH in and run `docker compose ps`. If the Pi itself is unreachable, it is a power or SD
card problem, not this software.

## Every month or so

```bash
sudo apt update && sudo apt full-upgrade -y
docker compose pull && docker compose up -d --build
docker system prune -f
df -h                                  # keep an eye on the card filling up
tar czf ~/homelab-backup-$(date +%F).tar.gz -C ~ homelab
```

Card wear is the thing most likely to kill this setup. If the Pi starts behaving oddly
after months of uptime, suspect the card before the software.

## Editing on the MacBook

```bash
cd dashboard
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
MOCK=1 DB_PATH=/tmp/dashboard.db uvicorn app:app --reload --port 8080
```

`MOCK=1` serves invented data, so no key and no Pi needed, and `--reload` picks up saves
immediately. Push when it looks right, then pull and rebuild on the Pi.

## Notes to self

- Octopus readings are always about a day behind. Live usage needs an Octopus Home Mini.
- The speed test briefly uses the whole connection, so it will interrupt a call.
- `.env` is not in git, and the API key is not in the repo. Keep it that way.
- Adding a service means another block in `docker-compose.yml` and a row on the page.
