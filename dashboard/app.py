"""Homelab dashboard: Octopus energy (electricity and gas), system and network stats."""

import asyncio
import contextlib
import ipaddress
import json
import os
import re
import socket
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

MOCK = os.environ.get("MOCK", "").lower() in ("1", "true", "yes")
API_KEY = os.environ.get("OCTOPUS_API_KEY", "")
ACCOUNT = os.environ.get("OCTOPUS_ACCOUNT", "")
GLANCES_URL = os.environ.get("GLANCES_URL", "http://localhost:61208").rstrip("/")
PING_HOSTS = [h.strip() for h in os.environ.get("PING_HOSTS", "1.1.1.1,8.8.8.8").split(",") if h.strip()]
POLL_MINUTES = int(os.environ.get("POLL_MINUTES", "30"))
SPEEDTEST_HOURS = float(os.environ.get("SPEEDTEST_HOURS", "6"))
GAS_UNITS = os.environ.get("GAS_UNITS", "m3").lower()          # m3 (SMETS2) or kwh (SMETS1)
CALORIFIC_VALUE = float(os.environ.get("CALORIFIC_VALUE", "39.5"))
SCAN_SUBNET = os.environ.get("SCAN_SUBNET", "")
SCAN_MINUTES = int(os.environ.get("SCAN_MINUTES", "5"))
MONITOR_URLS = [u.strip() for u in os.environ.get("MONITOR_URLS", "https://www.jakecallcut.dev, https://www.rachelgrosse.studio, https://thedailyfare.app, https://selbury.com, https://selbury.co.uk, https://wattthehack.uk").split(",") if u.strip()]
MONITOR_MINUTES = int(os.environ.get("MONITOR_MINUTES", "5"))
WEATHER_LAT = float(os.environ.get("WEATHER_LAT", "55.9533"))
WEATHER_LON = float(os.environ.get("WEATHER_LON", "-3.1883"))
WEATHER_LOCATION = os.environ.get("WEATHER_LOCATION", "Edinburgh")
WEATHER_MINUTES = int(os.environ.get("WEATHER_MINUTES", "30"))
TAILSCALE_SOCKET = os.environ.get("TAILSCALE_SOCKET", "/var/run/tailscale/tailscaled.sock")
NEWS_FEEDS = [u.strip() for u in os.environ.get(
    "NEWS_FEEDS",
    "https://feeds.bbci.co.uk/news/scotland/edinburgh_east_and_fife/rss.xml,"
    "https://www.edinburghlive.co.uk/news/edinburgh-news/?service=rss",
).split(",") if u.strip()]
NEWS_MINUTES = int(os.environ.get("NEWS_MINUTES", "30"))
NEWS_ITEMS = int(os.environ.get("NEWS_ITEMS", "6"))
# Who may connect: the Pi itself and Tailscale (100.64.0.0/10 and its IPv6 range).
# Add your home subnet, e.g. 192.168.1.0/24, to allow the plain LAN as well.
ALLOWED_NETWORKS = [ipaddress.ip_network(n.strip(), strict=False) for n in os.environ.get(
    "ALLOWED_NETWORKS", "127.0.0.0/8,::1/128,100.64.0.0/10,fd7a:115c:a1e0::/48",
).split(",") if n.strip()]
# Names the page may be opened by. The Pi's own Tailscale name and IPs are added automatically.
ALLOWED_HOSTS = {h.strip().lower() for h in os.environ.get(
    "ALLOWED_HOSTS", "homelab,homelab.local,localhost,127.0.0.1",
).split(",") if h.strip()}
SCRATCHPAD_LIMIT = 65536  # characters
DB_PATH = os.environ.get("DB_PATH", "/data/dashboard.db")
LOCAL_TZ = ZoneInfo(os.environ.get("TZ", "Europe/London"))
OCTOPUS = "https://api.octopus.energy/v1"

# Gas volume to energy: m3 x volume correction x calorific value / 3.6
GAS_FACTOR = 1.02264 * CALORIFIC_VALUE / 3.6

FUELS = {
    "electricity": {
        "points": "electricity_meter_points",
        "identifier": "mpan",
        "meter_path": "electricity-meter-points",
        "tariff_path": "electricity-tariffs",
    },
    "gas": {
        "points": "gas_meter_points",
        "identifier": "mprn",
        "meter_path": "gas-meter-points",
        "tariff_path": "gas-tariffs",
    },
}

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="Homelab dashboard")

# ---------------------------------------------------------------- database


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        # Version 1 of this table had no fuel column. The data is re-fetchable
        # from Octopus, so an old table is simply replaced.
        existing = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='consumption'"
        ).fetchone()
        if existing:
            columns = [c["name"] for c in conn.execute("PRAGMA table_info(consumption)")]
            if "fuel" not in columns:
                conn.execute("DROP TABLE consumption")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS consumption (
                fuel TEXT NOT NULL,
                interval_start TEXT NOT NULL,
                kwh REAL NOT NULL,
                pence REAL,
                PRIMARY KEY (fuel, interval_start)
            );
            CREATE TABLE IF NOT EXISTS speedtest (
                measured_at TEXT PRIMARY KEY,
                down_mbps REAL,
                up_mbps REAL,
                ping_ms REAL
            );
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            """
        )


def meta_get(key, default=None):
    with db() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(key, value):
    with db() as conn:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def meta_float(key):
    try:
        return float(meta_get(key))
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ octopus


def product_code(tariff_code):
    """E-1R-AGILE-24-10-01-C -> AGILE-24-10-01"""
    parts = tariff_code.split("-")
    return "-".join(parts[2:-1]) if len(parts) >= 5 else tariff_code


async def octopus_get(client, url, **params):
    r = await client.get(url, params=params or None, auth=(API_KEY, ""), timeout=30)
    r.raise_for_status()
    return r.json()


def current_tariff(agreements):
    now = datetime.now(timezone.utc)
    for agreement in agreements or []:
        valid_to = agreement.get("valid_to")
        if valid_to is None or datetime.fromisoformat(valid_to) > now:
            return agreement.get("tariff_code")
    return None


async def discover_meters(client):
    """Find the MPAN, MPRN, meter serials and tariffs on the account."""
    data = await octopus_get(client, f"{OCTOPUS}/accounts/{ACCOUNT}/")
    found = {}
    for prop in data.get("properties", []):
        for fuel, spec in FUELS.items():
            for point in prop.get(spec["points"], []):
                if point.get("is_export") or fuel in found:
                    continue
                meters = point.get("meters") or []
                if not meters:
                    continue
                tariff = current_tariff(point.get("agreements"))
                found[fuel] = (point[spec["identifier"]], meters[-1]["serial_number"], tariff)
                meta_set(f"{fuel}_id", point[spec["identifier"]])
                meta_set(f"{fuel}_serial", meters[-1]["serial_number"])
                if tariff:
                    meta_set(f"{fuel}_tariff", tariff)
    if not found:
        raise RuntimeError("No meters found on this account")
    return found


def stored_meters():
    found = {}
    for fuel in FUELS:
        identifier = meta_get(f"{fuel}_id")
        serial = meta_get(f"{fuel}_serial")
        if identifier and serial:
            found[fuel] = (identifier, serial, meta_get(f"{fuel}_tariff"))
    return found


async def fetch_rates(client, fuel, tariff_code, period_from, period_to):
    url = (
        f"{OCTOPUS}/products/{product_code(tariff_code)}"
        f"/{FUELS[fuel]['tariff_path']}/{tariff_code}/standard-unit-rates/"
    )
    data = await octopus_get(
        client, url,
        period_from=period_from.isoformat(), period_to=period_to.isoformat(), page_size=1500,
    )
    rates = [
        (
            datetime.fromisoformat(item["valid_from"]),
            datetime.fromisoformat(item["valid_to"]) if item.get("valid_to") else None,
            item["value_inc_vat"],
        )
        for item in data.get("results", [])
    ]
    rates.sort(key=lambda r: r[0])
    return rates


async def fetch_standing_charge(client, fuel, tariff_code):
    url = (
        f"{OCTOPUS}/products/{product_code(tariff_code)}"
        f"/{FUELS[fuel]['tariff_path']}/{tariff_code}/standing-charges/"
    )
    data = await octopus_get(client, url, page_size=1)
    results = data.get("results") or []
    return results[0]["value_inc_vat"] if results else None


def rate_for(rates, moment):
    match = None
    for valid_from, valid_to, value in rates:
        if valid_from <= moment and (valid_to is None or moment < valid_to):
            match = value
    return match


async def fetch_consumption(client, fuel, identifier, serial, period_from, period_to):
    url = f"{OCTOPUS}/{FUELS[fuel]['meter_path']}/{identifier}/meters/{serial}/consumption/"
    data = await octopus_get(
        client, url,
        period_from=period_from.isoformat(), period_to=period_to.isoformat(),
        order="period-forward", page_size=25000,
    )
    return data.get("results", [])


async def poll_fuel(client, fuel, identifier, serial, tariff, period_from, period_to):
    readings = await fetch_consumption(client, fuel, identifier, serial, period_from, period_to)

    rates = []
    if tariff:
        with contextlib.suppress(Exception):
            rates = await fetch_rates(client, fuel, tariff, period_from, period_to)
        with contextlib.suppress(Exception):
            standing = await fetch_standing_charge(client, fuel, tariff)
            if standing is not None:
                meta_set(f"{fuel}_standing", standing)

    rows = []
    for item in readings:
        start = datetime.fromisoformat(item["interval_start"])
        value = item["consumption"]
        if fuel == "gas" and GAS_UNITS == "m3":
            value *= GAS_FACTOR
        unit_rate = rate_for(rates, start)
        pence = round(value * unit_rate, 4) if unit_rate is not None else None
        rows.append((fuel, start.astimezone(timezone.utc).isoformat(), round(value, 5), pence))

    if rows:
        with db() as conn:
            conn.executemany(
                "INSERT INTO consumption (fuel, interval_start, kwh, pence) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(fuel, interval_start) DO UPDATE SET kwh = excluded.kwh, "
                "pence = COALESCE(excluded.pence, consumption.pence)",
                rows,
            )
    if rates:
        now_rate = rate_for(rates, datetime.now(timezone.utc))
        if now_rate is not None:
            meta_set(f"{fuel}_current_rate", now_rate)


async def poll_octopus():
    if not API_KEY or not ACCOUNT:
        return
    async with httpx.AsyncClient() as client:
        meters = stored_meters() or await discover_meters(client)
        period_to = datetime.now(timezone.utc)
        period_from = period_to - timedelta(days=7)
        for fuel, (identifier, serial, tariff) in meters.items():
            try:
                await poll_fuel(client, fuel, identifier, serial, tariff, period_from, period_to)
            except Exception as exc:
                meta_set(f"{fuel}_error", str(exc))
            else:
                meta_set(f"{fuel}_error", "")
        meta_set("last_poll", datetime.now(timezone.utc).isoformat())


async def octopus_loop():
    while True:
        try:
            await poll_octopus()
        except Exception as exc:
            meta_set("last_error", f"{datetime.now(timezone.utc).isoformat()}: {exc}")
        await asyncio.sleep(POLL_MINUTES * 60)


# ------------------------------------------------------------------- energy


def fuel_summary(fuel):
    with db() as conn:
        rows = conn.execute(
            "SELECT interval_start, kwh, pence FROM consumption WHERE fuel = ? "
            "ORDER BY interval_start",
            (fuel,),
        ).fetchall()
    if not rows:
        return None

    standing = meta_float(f"{fuel}_standing") or 0.0
    days, latest = {}, None
    for row in rows:
        start = datetime.fromisoformat(row["interval_start"]).astimezone(LOCAL_TZ)
        latest = start if latest is None or start > latest else latest
        entry = days.setdefault(
            start.date().isoformat(),
            {"date": start.date().isoformat(), "kwh": 0.0, "pence": 0.0, "half_hours": []},
        )
        entry["kwh"] += row["kwh"]
        entry["pence"] += row["pence"] or 0.0
        entry["half_hours"].append({"time": start.strftime("%H:%M"), "kwh": round(row["kwh"], 3)})

    ordered = sorted(days.values(), key=lambda d: d["date"])
    for entry in ordered:
        entry["kwh"] = round(entry["kwh"], 2)
        entry["cost"] = round((entry.pop("pence") + standing) / 100, 2)

    complete = [d for d in ordered if len(d["half_hours"]) >= 46]
    recent = complete[-7:] or ordered[-7:]
    return {
        "days": ordered[-7:],
        "last_full_day": complete[-1] if complete else ordered[-1],
        "average_daily_cost": round(sum(d["cost"] for d in recent) / len(recent), 2),
        "standing_charge_p": round(standing, 2) if standing else None,
        "current_rate_p": meta_float(f"{fuel}_current_rate"),
        "latest_reading": latest.strftime("%a %d %b, %H:%M") if latest else None,
        "error": meta_get(f"{fuel}_error") or None,
    }


def energy_summary():
    fuels = {fuel: fuel_summary(fuel) for fuel in FUELS}
    fuels = {fuel: data for fuel, data in fuels.items() if data}

    combined = {}
    for fuel, data in fuels.items():
        for day in data["days"]:
            entry = combined.setdefault(day["date"], {"date": day["date"], "cost": 0.0})
            entry[fuel] = day["cost"]
            entry["cost"] = round(entry["cost"] + day["cost"], 2)
    week = sorted(combined.values(), key=lambda d: d["date"])

    last_full = None
    if fuels:
        shared = min(data["last_full_day"]["date"] for data in fuels.values())
        last_full = {
            "date": shared,
            "cost": round(sum(
                next((d["cost"] for d in data["days"] if d["date"] == shared), 0.0)
                for data in fuels.values()
            ), 2),
            "fuels": {
                fuel: next((d for d in data["days"] if d["date"] == shared), None)
                for fuel, data in fuels.items()
            },
        }

    return {
        "fuels": fuels,
        "week": week,
        "last_full_day": last_full,
        "average_daily_cost": round(sum(d["cost"] for d in week) / len(week), 2) if week else None,
        "gas_units": GAS_UNITS,
        "last_poll": meta_get("last_poll"),
        "last_error": meta_get("last_error"),
    }


# ------------------------------------------------------- system and network

_glances_prefix = None


async def glances(section):
    global _glances_prefix
    async with httpx.AsyncClient(timeout=5) as client:
        for prefix in ([_glances_prefix] if _glances_prefix else ["/api/4", "/api/3"]):
            try:
                r = await client.get(f"{GLANCES_URL}{prefix}/{section}")
                if r.status_code == 200:
                    _glances_prefix = prefix
                    return r.json()
            except httpx.HTTPError:
                return None
    return None


async def ping(host):
    """Three pings: average latency, jitter and packet loss."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ping", "-c", "3", "-W", "2", host,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        times = [float(t) for t in re.findall(r"time=([\d.]+) ms", out.decode())]
        if not times:
            return None
        return {
            "avg": round(sum(times) / len(times), 1),
            "jitter": round(max(times) - min(times), 1),
            "loss": round(100 * (3 - len(times)) / 3),
        }
    except Exception:
        return None


async def run_speedtest():
    """Broadband speed test. Returns the stored row, or None if it could not run."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "speedtest", "--format=json", "--accept-license", "--accept-gdpr",
            "--progress=no",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=180)
        if proc.returncode != 0:
            msg = err.decode().strip() or out.decode().strip() or f"exit code {proc.returncode}"
            meta_set("speedtest_error", msg)
            return None
        raw = out.decode().strip()
        # --format=json should emit a single object, but some versions
        # mix in progress lines — grab the last complete JSON object.
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                raw = line
                break
        result = json.loads(raw)
        row = (
            datetime.now(timezone.utc).isoformat(),
            round(result["download"]["bandwidth"] * 8 / 1e6, 2),
            round(result["upload"]["bandwidth"] * 8 / 1e6, 2),
            round(result["ping"]["latency"], 1),
        )
        with db() as conn:
            conn.execute("INSERT OR REPLACE INTO speedtest VALUES (?, ?, ?, ?)", row)
            conn.execute(
                "DELETE FROM speedtest WHERE measured_at NOT IN "
                "(SELECT measured_at FROM speedtest ORDER BY measured_at DESC LIMIT 96)"
            )
        meta_set("speedtest_error", "")
        return row
    except Exception as exc:
        meta_set("speedtest_error", str(exc))
        return None


async def speedtest_loop():
    if SPEEDTEST_HOURS <= 0:
        return
    await asyncio.sleep(60)  # let the Pi settle after a reboot
    while True:
        await run_speedtest()
        await asyncio.sleep(SPEEDTEST_HOURS * 3600)


def speedtest_history():
    with db() as conn:
        rows = conn.execute(
            "SELECT measured_at, down_mbps, up_mbps, ping_ms FROM speedtest "
            "ORDER BY measured_at DESC LIMIT 24"
        ).fetchall()
    history = [
        {
            "at": datetime.fromisoformat(r["measured_at"]).astimezone(LOCAL_TZ).strftime("%a %H:%M"),
            "iso": r["measured_at"],
            "down": r["down_mbps"], "up": r["up_mbps"], "ping": r["ping_ms"],
        }
        for r in rows
    ]
    history.reverse()
    return history


_cached_devices = []


def _detect_subnet():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        parts = ip.split(".")
        return f"{parts[0]}.{parts[1]}.{parts[2]}.0/24"
    except Exception:
        return None


async def _resolve_mdns(ip):
    """Resolve an IP to a hostname via mDNS (host's Avahi daemon over D-Bus)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "avahi-resolve-address", ip,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        if proc.returncode == 0:
            parts = out.decode().strip().split("\t")
            if len(parts) >= 2:
                return parts[1].strip()
    except Exception:
        pass
    return None


async def scan_devices():
    global _cached_devices
    subnet = SCAN_SUBNET or _detect_subnet()
    if not subnet:
        return _cached_devices
    try:
        proc = await asyncio.create_subprocess_exec(
            "nmap", "-sn", subnet,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
        devices = []
        for block in re.split(r"Nmap scan report for ", out.decode()):
            if not block.strip():
                continue
            lines = block.strip().split("\n")
            m = re.match(r"(.+?) \((\d+\.\d+\.\d+\.\d+)\)", lines[0])
            if m:
                hostname, ip = m.group(1), m.group(2)
            else:
                m = re.match(r"(\d+\.\d+\.\d+\.\d+)", lines[0])
                if not m:
                    continue
                hostname, ip = None, m.group(1)
            mac = vendor = None
            for line in lines[1:]:
                m = re.match(r"MAC Address: ([0-9A-Fa-f:]+)(?: \((.+?)\))?", line)
                if m:
                    mac, vendor = m.group(1), m.group(2)
            if not hostname:
                try:
                    hostname = socket.gethostbyaddr(ip)[0]
                except (socket.herror, socket.gaierror, OSError):
                    pass
            devices.append({"ip": ip, "mac": mac, "hostname": hostname, "vendor": vendor})
        # Resolve remaining hostnames via mDNS in parallel
        unresolved = [(i, devices[i]["ip"]) for i in range(len(devices)) if not devices[i]["hostname"]]
        if unresolved:
            names = await asyncio.gather(*(_resolve_mdns(ip) for _, ip in unresolved))
            for (i, _), name in zip(unresolved, names):
                if name:
                    devices[i]["hostname"] = name
        devices.sort(key=lambda d: tuple(int(p) for p in d["ip"].split(".")))
        _cached_devices = devices
        meta_set("last_scan", datetime.now(timezone.utc).isoformat())
    except Exception as exc:
        meta_set("scan_error", str(exc))
    return _cached_devices


async def scan_loop():
    if SCAN_MINUTES <= 0:
        return
    await asyncio.sleep(10)
    while True:
        await scan_devices()
        await asyncio.sleep(SCAN_MINUTES * 60)


_cached_weather = None

OPEN_METEO = "https://api.open-meteo.com/v1/forecast"


async def fetch_weather():
    global _cached_weather
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(OPEN_METEO, params={
                "latitude": WEATHER_LAT,
                "longitude": WEATHER_LON,
                "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min",
                "timezone": str(LOCAL_TZ),
                "forecast_days": 5,
            })
            r.raise_for_status()
            data = r.json()
            current = data.get("current", {})
            daily = data.get("daily", {})
            _cached_weather = {
                "location": WEATHER_LOCATION,
                "temperature": current.get("temperature_2m"),
                "feels_like": current.get("apparent_temperature"),
                "humidity": current.get("relative_humidity_2m"),
                "wind_speed": current.get("wind_speed_10m"),
                "weather_code": current.get("weather_code"),
                "forecast": [
                    {
                        "date": daily["time"][i],
                        "code": daily["weather_code"][i],
                        "high": daily["temperature_2m_max"][i],
                        "low": daily["temperature_2m_min"][i],
                    }
                    for i in range(len(daily.get("time", [])))
                ],
            }
    except Exception as exc:
        meta_set("weather_error", str(exc))
    return _cached_weather


async def weather_loop():
    while True:
        await fetch_weather()
        await asyncio.sleep(WEATHER_MINUTES * 60)


# --------------------------------------------------------- website monitor

_cached_websites = []


async def check_url(client, url):
    try:
        start = asyncio.get_event_loop().time()
        r = await client.get(url, follow_redirects=True, timeout=10)
        ms = round((asyncio.get_event_loop().time() - start) * 1000)
        return {"url": url, "up": 200 <= r.status_code < 400, "status": r.status_code, "response_ms": ms}
    except Exception:
        return {"url": url, "up": False, "status": None, "response_ms": None}


async def check_websites():
    global _cached_websites
    if not MONITOR_URLS:
        return _cached_websites
    async with httpx.AsyncClient() as client:
        _cached_websites = list(await asyncio.gather(*(check_url(client, url) for url in MONITOR_URLS)))
    return _cached_websites


async def monitor_loop():
    if not MONITOR_URLS:
        return
    while True:
        await check_websites()
        await asyncio.sleep(MONITOR_MINUTES * 60)


# --------------------------------------------------------------- local news

_cached_news = []
ATOM = "{http://www.w3.org/2005/Atom}"


def _feed_time(text):
    """RSS dates are RFC 822, Atom dates are ISO 8601."""
    text = (text or "").strip()
    if not text:
        return None
    for parse in (parsedate_to_datetime, lambda t: datetime.fromisoformat(t.replace("Z", "+00:00"))):
        with contextlib.suppress(TypeError, ValueError, IndexError):
            moment = parse(text)
            return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    return None


async def fetch_feed(client, url):
    r = await client.get(url, follow_redirects=True, timeout=15)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    channel = root.find("channel")
    if channel is not None:  # RSS 2.0
        source = channel.findtext("title") or ""
        entries = [(i.findtext("title"), i.findtext("link"), i.findtext("pubDate"))
                   for i in channel.iter("item")]
    else:  # Atom
        source = root.findtext(f"{ATOM}title") or ""
        entries = []
        for e in root.iter(f"{ATOM}entry"):
            link = e.find(f"{ATOM}link[@rel='alternate']")
            if link is None:
                link = e.find(f"{ATOM}link")
            entries.append((e.findtext(f"{ATOM}title"), link.get("href") if link is not None else None,
                            e.findtext(f"{ATOM}published") or e.findtext(f"{ATOM}updated")))
    # "Edinburgh Live - Edinburgh News" -> "Edinburgh Live"
    source = source.split(" - ")[0].strip() or httpx.URL(url).host
    items = []
    for title, link, published in entries:
        title, link = (title or "").strip(), (link or "").strip()
        if not title or not link.startswith(("https://", "http://")):
            continue
        moment = _feed_time(published)
        items.append({"title": title, "link": link, "source": source,
                      "published": moment.astimezone(timezone.utc).isoformat() if moment else None})
    return items


async def check_news():
    global _cached_news
    if not NEWS_FEEDS:
        return _cached_news
    async with httpx.AsyncClient(headers={"User-Agent": "homelab-dashboard"}) as client:
        results = await asyncio.gather(*(fetch_feed(client, u) for u in NEWS_FEEDS), return_exceptions=True)
    failed = [f"{u}: {r}" for u, r in zip(NEWS_FEEDS, results) if isinstance(r, Exception)]
    meta_set("news_error", " · ".join(failed))
    # Newest first within each feed, then take turns between feeds so a busy
    # feed can't push a quieter one off the card.
    feeds = [sorted(r, key=lambda i: i["published"] or "", reverse=True)
             for r in results if not isinstance(r, Exception)]
    merged, seen = [], set()
    for rank in range(max(map(len, feeds), default=0)):
        for feed in feeds:
            if rank < len(feed) and feed[rank]["title"].lower() not in seen:
                seen.add(feed[rank]["title"].lower())
                merged.append(feed[rank])
    if merged:
        _cached_news = merged[:NEWS_ITEMS]
    return _cached_news


async def news_loop():
    if not NEWS_FEEDS:
        return
    while True:
        await check_news()
        await asyncio.sleep(NEWS_MINUTES * 60)


# ---------------------------------------------------------------- tailscale


_tailscale_hosts = set()  # this Pi's tailnet name and IPs, learnt from tailscaled


def _ts_time(value):
    """Tailscale writes its zero time (year 1) for 'never'."""
    if not value or value.startswith("0001-"):
        return None
    with contextlib.suppress(ValueError):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return None


async def tailscale_status():
    """Tailnet devices from tailscaled's local API, over its unix socket."""
    if not TAILSCALE_SOCKET or not Path(TAILSCALE_SOCKET).exists():
        return None
    try:
        transport = httpx.AsyncHTTPTransport(uds=TAILSCALE_SOCKET)
        async with httpx.AsyncClient(transport=transport, timeout=3) as client:
            r = await client.get("http://local-tailscaled.sock/localapi/v0/status")
            r.raise_for_status()
            data = r.json()
    except Exception as exc:
        return {"error": str(exc) or type(exc).__name__}

    me = data.get("Self") or {}
    fqdn = (me.get("DNSName") or "").rstrip(".").lower()
    _tailscale_hosts.update(filter(None, [fqdn, fqdn.split(".")[0], *(me.get("TailscaleIPs") or [])]))

    now = datetime.now(timezone.utc)
    running = data.get("BackendState") == "Running"

    def node(peer, is_self=False):
        expiry = _ts_time(peer.get("KeyExpiry"))
        last = _ts_time(peer.get("LastSeen"))
        dns = (peer.get("DNSName") or "").split(".")[0]
        return {
            "name": dns or peer.get("HostName") or "unknown",
            "ip": (peer.get("TailscaleIPs") or [None])[0],
            "os": peer.get("OS") or "",
            "online": bool(peer.get("Online")) or (is_self and running),
            "last_seen": last.isoformat() if last else None,
            "key_expiry_days": round((expiry - now).total_seconds() / 86400, 1) if expiry else None,
            "exit_node": bool(peer.get("ExitNode")),
            "self": is_self,
        }

    # Mullvad exit nodes appear as peers with a Location; leave them out unless in use.
    peers = [node(p) for p in (data.get("Peer") or {}).values()
             if not p.get("Location") or p.get("ExitNode")]
    peers.sort(key=lambda n: (not n["online"], n["name"].lower()))
    nodes = ([node(data["Self"], is_self=True)] if data.get("Self") else []) + peers
    tailnet = data.get("CurrentTailnet") or {}
    return {
        "state": data.get("BackendState"),
        "tailnet": tailnet.get("MagicDNSSuffix") or data.get("MagicDNSSuffix"),
        "version": (data.get("Version") or "").split("-")[0],
        "health": data.get("Health") or [],
        "exit_node": next((n["name"] for n in peers if n["exit_node"]), None),
        "nodes": nodes,
    }


async def system_stats():
    cpu, mem, sensors, fs, net, uptime = await asyncio.gather(
        glances("cpu"), glances("mem"), glances("sensors"),
        glances("fs"), glances("network"), glances("uptime"),
    )
    stats = {"reachable": cpu is not None}

    if cpu:
        stats["cpu_percent"] = round(cpu.get("total", 0), 1)
    if mem:
        stats["memory_percent"] = round(mem.get("percent", 0), 1)
        stats["memory_used_gb"] = round(mem.get("used", 0) / 1e9, 2)
        stats["memory_total_gb"] = round(mem.get("total", 0) / 1e9, 2)
    if isinstance(sensors, list):
        for sensor in sensors:
            label = str(sensor.get("label", "")).lower()
            if any(word in label for word in ("cpu", "thermal", "temp")):
                with contextlib.suppress(TypeError, ValueError):
                    stats["cpu_temp"] = round(float(sensor.get("value")), 1)
                    break
    if isinstance(fs, list):
        # Prefer the mount at "/"; fall back to the largest real filesystem.
        real = [d for d in fs if d.get("size", 0) > 0
                and d.get("fs_type", "") not in ("tmpfs", "devtmpfs", "squashfs", "overlay")]
        root = next((d for d in fs if d.get("mnt_point") == "/"), None)
        disk = root or (max(real, key=lambda d: d["size"]) if real else None)
        if disk:
            stats["disk_percent"] = round(disk.get("percent", 0), 1)
            stats["disk_used_gb"] = round(disk.get("used", 0) / 1e9, 1)
            stats["disk_total_gb"] = round(disk.get("size", 0) / 1e9, 1)
    if uptime:
        stats["uptime"] = uptime if isinstance(uptime, str) else uptime.get("seconds")

    live = None
    if isinstance(net, list):
        for iface in net:
            name = iface.get("interface_name", "")
            if name.startswith(("lo", "veth", "docker", "br-", "tailscale")):
                continue
            rx = iface.get("bytes_recv_rate_per_sec")
            tx = iface.get("bytes_sent_rate_per_sec")
            if rx is None and iface.get("time_since_update"):
                rx = iface.get("rx", 0) / iface["time_since_update"]
                tx = iface.get("tx", 0) / iface["time_since_update"]
            if rx is None:
                continue
            total = rx + (tx or 0)
            if live is None or total > live["total"]:
                live = {"interface": name, "rx": rx, "tx": tx or 0, "total": total}
    return stats, live


async def network_stats(live):
    latencies = await asyncio.gather(*(ping(h) for h in PING_HOSTS))
    history = speedtest_history()
    return {
        "interface": live["interface"] if live else None,
        "live_down_mbps": round(live["rx"] * 8 / 1e6, 2) if live else None,
        "live_up_mbps": round(live["tx"] * 8 / 1e6, 2) if live else None,
        "latency": [
            {"host": host, **(result or {"avg": None, "jitter": None, "loss": 100})}
            for host, result in zip(PING_HOSTS, latencies)
        ],
        "speedtest": history[-1] if history else None,
        "speedtest_history": history,
        "speedtest_error": meta_get("speedtest_error") or None,
        "speedtest_every_hours": SPEEDTEST_HOURS,
    }


# -------------------------------------------------------------- sample data


def sample_summary():
    """Plausible data for previewing the page without a Pi or an Octopus key."""
    import math
    import random

    random.seed(7)
    today = datetime.now(LOCAL_TZ).date()

    def build(fuel, base, evening, rate, standing):
        days = []
        for offset in range(6, -1, -1):
            day = today - timedelta(days=offset)
            half_hours = []
            for slot in range(48):
                hour = slot / 2
                shape = base + evening * math.exp(-((hour - 19) ** 2) / 8)
                if fuel == "gas":
                    shape += 0.9 * math.exp(-((hour - 7) ** 2) / 3)
                half_hours.append({
                    "time": f"{slot // 2:02d}:{'30' if slot % 2 else '00'}",
                    "kwh": round(shape * random.uniform(0.8, 1.25), 3),
                })
            kwh = round(sum(h["kwh"] for h in half_hours), 2)
            days.append({"date": day.isoformat(), "kwh": kwh, "half_hours": half_hours,
                         "cost": round((kwh * rate + standing) / 100, 2)})
        return {
            "days": days,
            "last_full_day": days[-2],
            "average_daily_cost": round(sum(d["cost"] for d in days) / len(days), 2),
            "standing_charge_p": standing,
            "current_rate_p": rate,
            "latest_reading": datetime.now(LOCAL_TZ).strftime("%a %d %b, %H:%M"),
            "error": None,
        }

    fuels = {
        "electricity": build("electricity", 0.16, 0.42, 24.56, 52.0),
        "gas": build("gas", 0.35, 0.8, 6.24, 31.2),
    }
    combined = {}
    for fuel, data in fuels.items():
        for day in data["days"]:
            entry = combined.setdefault(day["date"], {"date": day["date"], "cost": 0.0})
            entry[fuel] = day["cost"]
            entry["cost"] = round(entry["cost"] + day["cost"], 2)
    week = sorted(combined.values(), key=lambda d: d["date"])
    shared = fuels["electricity"]["days"][-2]["date"]

    history = []
    start = datetime.now(LOCAL_TZ) - timedelta(hours=72)
    for i in range(12):
        moment = start + timedelta(hours=6 * i)
        history.append({
            "at": moment.strftime("%a %H:%M"),
            "iso": moment.astimezone(timezone.utc).isoformat(),
            "down": round(random.uniform(58, 72), 1),
            "up": round(random.uniform(16, 19), 1),
            "ping": round(random.uniform(9, 16), 1),
        })

    sample_weather = {
        "location": "Edinburgh",
        "temperature": 14,
        "feels_like": 12,
        "humidity": 72,
        "wind_speed": 18.5,
        "weather_code": 3,
        "forecast": [
            {"date": today.isoformat(), "code": 3, "high": 15, "low": 9},
            {"date": (today + timedelta(days=1)).isoformat(), "code": 61, "high": 13, "low": 8},
            {"date": (today + timedelta(days=2)).isoformat(), "code": 2, "high": 16, "low": 10},
            {"date": (today + timedelta(days=3)).isoformat(), "code": 80, "high": 14, "low": 9},
            {"date": (today + timedelta(days=4)).isoformat(), "code": 1, "high": 17, "low": 11},
        ],
    }

    sample_devices = [
        {"ip": "192.168.1.1", "mac": "AA:BB:CC:00:00:01", "hostname": "router.local", "vendor": "TP-Link"},
        {"ip": "192.168.1.12", "mac": "AA:BB:CC:00:00:02", "hostname": "jakes-mbp.local", "vendor": "Apple"},
        {"ip": "192.168.1.15", "mac": "AA:BB:CC:00:00:03", "hostname": "jakes-iphone.local", "vendor": "Apple"},
        {"ip": "192.168.1.20", "mac": "AA:BB:CC:00:00:04", "hostname": "living-room-tv.local", "vendor": "Samsung"},
        {"ip": "192.168.1.25", "mac": "AA:BB:CC:00:00:05", "hostname": None, "vendor": "Amazon"},
        {"ip": "192.168.1.50", "mac": None, "hostname": "homelab.local", "vendor": None},
        {"ip": "192.168.1.88", "mac": "AA:BB:CC:00:00:07", "hostname": None, "vendor": "Sonos"},
    ]

    sample_websites = [
        {"url": u, "up": True, "status": 200, "response_ms": 142} for u in MONITOR_URLS
    ]

    now = datetime.now(timezone.utc)
    ago = lambda **kw: (now - timedelta(**kw)).isoformat()  # noqa: E731
    sample_news = [
        {"title": t, "link": "https://www.bbc.co.uk/news/scotland/edinburgh_east_and_fife",
         "source": s, "published": ago(minutes=m)}
        for t, s, m in [
            ("Tram line extension consultation opens to the public", "BBC News", 25),
            ("Leith Walk cycle lane works to finish ahead of schedule", "Edinburgh Live", 80),
            ("Christmas market opening hours confirmed for Princes Street", "BBC News", 190),
            ("Council sets out plans for new Meadows lighting", "Edinburgh Live", 300),
            ("Hibs and Hearts both in action at the weekend", "Edinburgh Live", 420),
            ("Yellow weather warning for wind across the east", "BBC News", 610),
        ]
    ]
    sample_tailscale = {
        "state": "Running", "tailnet": "tail1234.ts.net", "version": "1.90.6",
        "health": [], "exit_node": None,
        "nodes": [
            {"name": "homelab", "ip": "100.101.12.4", "os": "linux", "online": True, "last_seen": None,
             "key_expiry_days": 152.0, "exit_node": False, "self": True},
            {"name": "jakes-iphone", "ip": "100.88.41.9", "os": "iOS", "online": True, "last_seen": None,
             "key_expiry_days": 9.5, "exit_node": False, "self": False},
            {"name": "jakes-mbp", "ip": "100.72.3.110", "os": "macOS", "online": True, "last_seen": None,
             "key_expiry_days": 120.0, "exit_node": False, "self": False},
            {"name": "work-laptop", "ip": "100.90.7.22", "os": "windows", "online": False,
             "last_seen": ago(hours=27), "key_expiry_days": 60.0, "exit_node": False, "self": False},
        ],
    }

    return {
        "weather": sample_weather,
        "devices": sample_devices,
        "websites": sample_websites,
        "news": sample_news,
        "tailscale": sample_tailscale,
        "energy": {
            "fuels": fuels,
            "week": week,
            "last_full_day": {
                "date": shared,
                "cost": round(sum(d["cost"] for d in week if d["date"] == shared), 2),
                "fuels": {fuel: data["days"][-2] for fuel, data in fuels.items()},
            },
            "average_daily_cost": round(sum(d["cost"] for d in week) / len(week), 2),
            "gas_units": "m3",
            "last_poll": datetime.now(timezone.utc).isoformat(),
            "last_error": None,
        },
        "system": {
            "reachable": True, "cpu_percent": 12.4, "cpu_temp": 47.8,
            "memory_used_gb": 1.62, "memory_total_gb": 8.19, "memory_percent": 19.8,
            "disk_used_gb": 9.4, "disk_total_gb": 58.2, "disk_percent": 16.1,
            "uptime": "6 days, 4:12:09",
        },
        "network": {
            "interface": "eth0", "live_down_mbps": 3.41, "live_up_mbps": 0.82,
            "latency": [
                {"host": "1.1.1.1", "avg": 11.3, "jitter": 1.4, "loss": 0},
                {"host": "8.8.8.8", "avg": 13.9, "jitter": 2.1, "loss": 0},
            ],
            "speedtest": history[-1],
            "speedtest_history": history,
            "speedtest_error": None,
            "speedtest_every_hours": 6,
        },
    }


# ----------------------------------------------------------------- security


def _client_allowed(address):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return any(ip in net for net in ALLOWED_NETWORKS)


def _hostname(netloc):
    """'homelab:8080' -> 'homelab', '[fd7a::1]:8080' -> 'fd7a::1'"""
    netloc = (netloc or "").strip().lower()
    if netloc.startswith("["):
        return netloc[1:netloc.find("]")]
    return (netloc.rsplit(":", 1)[0] if netloc.count(":") == 1 else netloc).rstrip(".")


@app.middleware("http")
async def guard(request: Request, call_next):
    # Only the Pi and the tailnet may connect, not the rest of the home network.
    if not _client_allowed(request.client.host if request.client else ""):
        return PlainTextResponse("Forbidden", status_code=403)
    # Only answer to our own names, so a hostile DNS name pointed at the Pi
    # (DNS rebinding) cannot read the page from another site.
    host_header = request.headers.get("host", "")
    if _hostname(host_header) not in ALLOWED_HOSTS | _tailscale_hosts:
        return PlainTextResponse("Unknown host", status_code=400)
    # Changes must come from this page, not from another site the browser is on.
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin is not None and urlsplit(origin).netloc.lower() != host_header.lower():
            return PlainTextResponse("Cross-site request refused", status_code=403)
        if request.headers.get("sec-fetch-site") in ("cross-site", "same-site"):
            return PlainTextResponse("Cross-site request refused", status_code=403)
    return await call_next(request)


# ------------------------------------------------------------------- routes


@app.on_event("startup")
async def startup():
    init_db()
    if not MOCK:
        await tailscale_status()  # learn the tailnet name before the first request
        asyncio.create_task(octopus_loop())
        asyncio.create_task(speedtest_loop())
        asyncio.create_task(scan_loop())
        asyncio.create_task(weather_loop())
        asyncio.create_task(monitor_loop())
        asyncio.create_task(news_loop())


@app.get("/api/summary")
async def summary():
    if MOCK:
        return JSONResponse(sample_summary())
    (system, live), tailscale = await asyncio.gather(system_stats(), tailscale_status())
    network = await network_stats(live)
    return JSONResponse({
        "energy": energy_summary(), "system": system,
        "network": network, "devices": _cached_devices,
        "weather": _cached_weather, "websites": _cached_websites,
        "news": _cached_news, "tailscale": tailscale,
    })


@app.post("/api/refresh")
async def refresh():
    if not MOCK:
        await poll_octopus()
    return {"status": "ok"}


@app.post("/api/speedtest")
async def speedtest_now():
    if MOCK:
        return {"status": "ok"}
    return {"status": "ok" if await run_speedtest() else "failed"}


@app.get("/api/scratchpad")
async def scratchpad_get():
    return {"text": meta_get("scratchpad", "")}


@app.post("/api/scratchpad")
async def scratchpad_set(request: Request):
    # A JSON content type can't be sent cross-site without a CORS preflight, which this app never grants.
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return JSONResponse({"detail": "Send JSON"}, status_code=415)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"detail": "Invalid JSON"}, status_code=400)
    text = body.get("text", "") if isinstance(body, dict) else None
    if not isinstance(text, str):
        return JSONResponse({"detail": "text must be a string"}, status_code=400)
    if len(text) > SCRATCHPAD_LIMIT:
        return JSONResponse({"detail": f"Limit is {SCRATCHPAD_LIMIT} characters"}, status_code=413)
    meta_set("scratchpad", text)
    return {"status": "ok"}


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


# Browsers ask for these at the site root, whatever the page links to.
ICONS = {
    "favicon.ico": "image/x-icon",
    "favicon.svg": "image/svg+xml",
    "apple-touch-icon.png": "image/png",
}


@app.get("/{name}", include_in_schema=False)
async def icon(name: str):
    if name not in ICONS:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return FileResponse(STATIC / name, media_type=ICONS[name], headers={"Cache-Control": "public, max-age=86400"})
