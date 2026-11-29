# Jake's Homelab

Dashboard for Raspberry Pi 5 Homelab, Electricity and gas costs from Octopus, Pi system stats, network overview, and broadband speed tests, on one page. Reachable from anywhere over Tailscale.

---

## Opening it

| Where | Address |
| --- | --- |
| At home | http://homelab.local:8080 |
| Anywhere, with Tailscale on | http://*pi-tailscale-ip*:8080 |
| Anywhere, with MagicDNS | http://homelab:8080|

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
| `MUSIC_SPEAKER` | Bluetooth address of the speaker the Music button connects to before playing. |
| `AUDIO_UID` | User id that runs PipeWire on the Pi (`id -u`). Only needed if it isn't 1000. |

Colours, layout and wording live at the top of `dashboard/static/index.html`. Everything
that fetches or calculates is in `dashboard/app.py`.

## Music

The play/pause button on the dashboard plays every mp3 in `~/homelab/music` (subfolders
included) on a Bluetooth speaker, in filename order, looping at the end. Drop new files in at
any time; they are picked up when the list loops or the next time it starts.

```bash
mkdir -p ~/homelab/music
scp *.mp3 <you>@homelab.local:~/homelab/music/   # from the MacBook
```

The container sends sound to PipeWire on the Pi, and PipeWire sends it to the speaker. Pressing
play also connects the speaker first if it has dropped off, so it can be left to sleep.

### One-off setup on the Pi

1. Install PipeWire and keep it running without anyone logged in:

   ```bash
   sudo apt install -y pipewire pipewire-pulse wireplumber libspa-0.2-bluetooth
   sudo loginctl enable-linger $USER
   systemctl --user enable --now pipewire pipewire-pulse wireplumber
   ```

2. WirePlumber normally only turns on Bluetooth audio for someone sitting at the Pi. Tell it
   not to wait for that. Check the version with `wireplumber --version`, then:

   ```bash
   # 0.5 or later
   mkdir -p ~/.config/wireplumber/wireplumber.conf.d
   printf 'wireplumber.profiles = {\n  main = {\n    monitor.bluez.seat-monitoring = disabled\n  }\n}\n' \
     > ~/.config/wireplumber/wireplumber.conf.d/80-headless.conf

   # 0.4
   mkdir -p ~/.config/wireplumber/bluetooth.lua.d
   echo 'bluez_monitor.properties["with-logind"] = false' \
     > ~/.config/wireplumber/bluetooth.lua.d/80-headless.lua

   systemctl --user restart wireplumber
   ```

3. Pair the speaker. Put it in pairing mode, then:

   ```bash
   bluetoothctl
   power on
   scan on          # wait for the speaker's name and address to show up
   pair AA:BB:CC:DD:EE:FF
   trust AA:BB:CC:DD:EE:FF
   connect AA:BB:CC:DD:EE:FF
   exit
   ```

4. Add `MUSIC_SPEAKER=AA:BB:CC:DD:EE:FF` to `.env`, then `docker compose up -d --build`.

If music plays somewhere else (HDMI, say), `wpctl status` lists the outputs and
`wpctl set-default <id>` picks the speaker. Problems show up as a red line under the
button: "not paired" means step 3, and a sound-server error means PipeWire isn't running
(`systemctl --user status pipewire-pulse`).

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
