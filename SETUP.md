# Homelab dashboard: setup guide

A Raspberry Pi running two containers: Glances (system stats) and a small Python service
that pulls your Octopus Energy data for electricity and gas, runs scheduled broadband
speed tests, and serves the dashboard page. Tailscale gives you access from anywhere
without opening any ports. The page has a light and dark theme, switched with the button
in the top right and remembered per device.

Files here:

```
docker-compose.yml        the two services
.env.example              template for your secrets
dashboard/app.py          Octopus polling, SQLite storage, JSON API
dashboard/static/index.html   the page
dashboard/Dockerfile      builds the dashboard image
```

---

## 0. Preview it on your laptop first (optional)

With Python 3.11 or newer:

```bash
cd dashboard
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
MOCK=1 DB_PATH=/tmp/dashboard.db uvicorn app:app --reload --port 8080
```

Open http://localhost:8080. `MOCK=1` serves sample data, so no Octopus key is needed and
nothing is fetched. `--reload` restarts on every save, which makes editing the page quick.

To preview with your real energy data before the Pi exists, drop `MOCK=1` and pass your
credentials instead:

```bash
OCTOPUS_API_KEY=sk_live_... OCTOPUS_ACCOUNT=A-1234ABCD \
DB_PATH=/tmp/dashboard.db uvicorn app:app --reload --port 8080
```

System stats will show as unavailable unless you also run Glances locally
(`brew install glances`, then `glances -w`).

## 1. Flash the card

On your laptop, install Raspberry Pi Imager. Choose your Pi model, then
**Raspberry Pi OS Lite (64-bit)** under "Raspberry Pi OS (other)", then your card.

When it asks whether to apply customisation settings, choose "Edit settings" and set:

- hostname: `homelab`
- username and password (remember these)
- Wi-Fi details, even if you plan to use Ethernet
- locale and time zone
- Services tab: enable SSH, using a password or your public key

Write the card, put it in the Pi, connect Ethernet if you can, and power it up.
Give it two minutes on first boot.

## 2. Log in and update

From your laptop:

```bash
ssh <your-username>@homelab.local
```

If the name does not resolve, find the Pi's IP address in your router's device list and
use that instead. Then:

```bash
sudo apt update && sudo apt full-upgrade -y
sudo rpi-eeprom-update -a
sudo reboot
```

## 3. Install Docker

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER
```

Log out and back in so the group change takes effect, then check it:

```bash
docker run --rm hello-world
```

Stop Docker logs filling the card:

```bash
sudo tee /etc/docker/daemon.json <<'EOF'
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "10m", "max-file": "3" }
}
EOF
sudo systemctl restart docker
```

## 4. Install Tailscale

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --ssh
```

Open the link it prints and sign in. Install Tailscale on your phone and laptop and sign
in with the same account. Find the Pi's Tailscale address with `tailscale ip -4`.

To use the Pi as a VPN when you are out, run
`sudo tailscale up --ssh --advertise-exit-node` and approve the exit node in the Tailscale
admin console.

## 5. Get your Octopus credentials

Sign in at octopus.energy, open your account dashboard and find the developer or API
section. Copy:

- the API key, which starts with `sk_live_`
- your account number, in the form `A-1234ABCD`

The dashboard finds both meters, their tariffs and the unit and standing rates from those
two values. Electricity and gas are handled separately and totalled on the page.

One setting to check in `.env`: `GAS_UNITS`. Smart meters fitted in the last few years
(SMETS2) report gas in cubic metres, which the dashboard converts to kWh; older SMETS1
meters report kWh already. The default is `m3`. If your gas figures come out roughly
eleven times too large or too small, switch it to `kwh`.

## 6. Copy the project onto the Pi

From the folder containing these files on your laptop:

```bash
scp -r . <your-username>@homelab.local:~/homelab
```

Then on the Pi:

```bash
cd ~/homelab
cp .env.example .env
nano .env        # paste your API key and account number, then Ctrl+O, Enter, Ctrl+X
chmod 600 .env
```

## 7. Start it

```bash
docker compose up -d --build
```

The first build takes a few minutes on a Pi. Check both containers are up:

```bash
docker compose ps
docker compose logs -f dashboard
```

## 8. Open it

On your home network: `http://homelab.local:8080`

From anywhere, with Tailscale running on your phone or laptop:
`http://<pi-tailscale-ip>:8080`

Energy figures appear once Octopus returns data. Smart meter readings arrive with about a
day's delay, so the page leads with your most recent complete day rather than today.
The button at the bottom forces a fresh fetch.

---

## Keeping it healthy

- Back up the folder: `tar czf homelab-backup.tar.gz ~/homelab` and copy it off the Pi.
  The `data/` folder holds your reading history.
- Update containers: `docker compose pull && docker compose up -d --build`
- Watch card wear: `df -h` and `docker system prune -f` occasionally.
- Logs: `docker compose logs --tail 50 dashboard`

## Changing things

- Poll more or less often: `POLL_MINUTES` in `.env`
- Speed test frequency: `SPEEDTEST_HOURS` in `.env`, or `0` to switch it off
- Ping different hosts: `PING_HOSTS` in `.env`, comma separated
- Gas units: `GAS_UNITS` and `CALORIFIC_VALUE` in `.env`
- Colours and layout: the top of `dashboard/static/index.html`
- After editing `app.py` or the page: `docker compose up -d --build`

## Troubleshooting

**No energy data, and `docker compose logs dashboard` shows a 401**
The API key is wrong or has a stray space. Check `.env`, then `docker compose up -d`.

**"No import electricity meter found"**
The account number is wrong, or the account has no smart meter data yet.

**Costs show as zero but kWh look right**
Your tariff's unit rates were not returned. Check the tariff code with
`docker compose exec dashboard python -c "import app; print(app.meta_get('tariff_code'))"`.

**"Glances is not responding"**
Check it is running with `curl localhost:61208/api/4/cpu`. If that returns 404, your
Glances version uses the older `api/3` path, which the dashboard falls back to
automatically; if it returns nothing, restart with `docker compose restart glances`.

**Gas figures look about eleven times wrong**
Your meter reports the other unit. Change `GAS_UNITS` in `.env` between `m3` and `kwh`,
then `docker compose up -d`. Existing readings correct themselves at the next poll.

**No gas shown at all**
The account has no gas meter, or the meter has not reported yet. Check with
`docker compose exec dashboard python -c "import app; print(app.stored_meters())"`.

**Speed tests never appear**
The first runs a minute after the container starts, then every `SPEEDTEST_HOURS`. Force
one with the button on the page, or `docker compose exec dashboard speedtest-cli --json`
to see the error. Ookla occasionally breaks `speedtest-cli`; if it stops working, swapping
to librespeed-cli only means changing `run_speedtest` in `app.py`.

**Cannot reach the page away from home**
Confirm Tailscale is connected on both devices (`tailscale status`) and use the Pi's
Tailscale IP, not `homelab.local`.

---

## Your own domain, private to you

Optional. This gives you `https://home.yourdomain.dev` with a real certificate, reachable
only from devices signed into your Tailscale account. Nothing is forwarded on your router
and nothing is exposed to the internet.

How it works: the domain's DNS record points at the Pi's Tailscale address, which is in
the 100.64.0.0/10 range that only your own devices can route to. Caddy gets its
certificate through a DNS challenge rather than an inbound connection, and refuses any
request that does not come from a Tailscale address.

**1. Get the Pi's Tailscale address**

```bash
tailscale ip -4        # something like 100.92.14.7
```

**2. Add the DNS record**

At your DNS host, add an A record for `home` pointing at that 100.x address. On Cloudflare
the record must be DNS only, with the orange proxy cloud switched off, because Cloudflare
cannot reach a private address.

**3. Make an API token**

Caddy proves you own the domain by writing a temporary DNS record. On Cloudflare:
My Profile, API Tokens, Create Token, Edit zone DNS template, restricted to this zone.
Using a different DNS host, change the module in `caddy/Dockerfile` and the `dns` line in
`caddy/Caddyfile` to match; the list is at https://caddyserver.com/download

**4. Fill in `.env`**

```
SITE_ADDRESS=home.yourdomain.dev
ACME_EMAIL=you@example.com
CLOUDFLARE_API_TOKEN=...
```

**5. Start it**

```bash
docker compose up -d --build
docker compose logs -f caddy      # watch the certificate being issued
```

The first certificate takes a minute or two while DNS propagates. Then open
`https://home.yourdomain.dev` with Tailscale connected.

**Tightening it further**

Bind Caddy to the Tailscale interface only, so it does not even answer on your home
network. In `docker-compose.yml`, change the caddy ports to your Tailscale address:

```yaml
    ports:
      - "100.92.14.7:443:443"
      - "100.92.14.7:443:443/udp"
```

**What this does and does not protect against**

Only devices signed into your Tailscale account can reach the page, and Tailscale itself
enforces that with key-based authentication. The 403 rule in the Caddyfile is a second
layer in case the port is ever published by accident. Anyone can look up the DNS record
and see the name and the private address, which tells them you use Tailscale and nothing
more useful than that.

The dashboard has no login of its own, which is fine while Tailscale is the only way in.
If you ever want it reachable without Tailscale, do not port forward: use a Cloudflare
Tunnel with Cloudflare Access in front, so Cloudflare requires a one-time code sent to
your email address before anyone reaches the Pi.
