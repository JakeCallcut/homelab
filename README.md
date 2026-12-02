# Jake's Homelab

Dashboard for Raspberry Pi 5 Homelab, Electricity and gas costs from Octopus, Pi system stats, network overview, and broadband speed tests, on one page. Reachable from anywhere over Tailscale.

---

## Opening it

| Where | Address |
| --- | --- |
| Anywhere, with Tailscale on | http://homelab:8080 |
| Anywhere, without MagicDNS | http://*pi-tailscale-ip*:8080 |

Only the Pi itself and devices on the tailnet can open it, at home too. To also allow
the plain home network (http://homelab.local:8080), add the subnet to `ALLOWED_NETWORKS`
in `.env`. Glances listens on the Pi only.

## Maintenance commands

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
| `NEWS_FEEDS` | Comma separated RSS or Atom URLs. Defaults to BBC Edinburgh, Fife & East and Edinburgh Live. Headlines alternate between feeds. Empty switches the card off. |
| `NEWS_MINUTES` / `NEWS_ITEMS` | How often feeds are fetched (30) and how many headlines show (6). |
| `ALLOWED_NETWORKS` | Who may connect. Defaults to the Pi and Tailscale: `127.0.0.0/8,::1/128,100.64.0.0/10,fd7a:115c:a1e0::/48`. Append e.g. `,192.168.1.0/24` for the home network. |
| `ALLOWED_HOSTS` | Names the page answers to. Defaults to `homelab,homelab.local,localhost,127.0.0.1`; the Pi's Tailscale name and IPs are added automatically. |
| `TAILSCALE_SOCKET` | Where tailscaled's socket is. The default, `/var/run/tailscale/tailscaled.sock`, is what the compose file mounts. |

Colours, layout and wording live at the top of `dashboard/static/index.html`. Everything
that fetches or calculates is in `dashboard/app.py`.

## Updating

```bash
cd ~/homelab
git pull                              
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

**"Forbidden" or "Unknown host" instead of the page**
"Forbidden" means the request did not come over Tailscale: turn Tailscale on, or add the
network to `ALLOWED_NETWORKS`. "Unknown host" means the address used is not a name the
page knows: use `homelab`, or add the name to `ALLOWED_HOSTS`.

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
