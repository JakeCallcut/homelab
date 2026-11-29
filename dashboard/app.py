"""Homelab dashboard: Octopus energy (electricity and gas), system and network stats."""

import asyncio
import contextlib
import json
import os
import re
import socket
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse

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
MONITOR_URLS = [u.strip() for u in os.environ.get("MONITOR_URLS", "https://www.jakecallcut.dev, https://www.rachelgrosse.studio, https://thedailyfare.app").split(",") if u.strip()]
MONITOR_MINUTES = int(os.environ.get("MONITOR_MINUTES", "5"))
WEATHER_LAT = float(os.environ.get("WEATHER_LAT", "55.9533"))
WEATHER_LON = float(os.environ.get("WEATHER_LON", "-3.1883"))
WEATHER_LOCATION = os.environ.get("WEATHER_LOCATION", "Edinburgh")
WEATHER_MINUTES = int(os.environ.get("WEATHER_MINUTES", "30"))
MUSIC_DIR = Path(os.environ.get("MUSIC_DIR", "/music"))
MUSIC_SPEAKER = os.environ.get("MUSIC_SPEAKER", "").strip()     # Bluetooth address, connected before playing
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


# -------------------------------------------------------------------- music


async def connect_speaker():
    """Connect the Bluetooth speaker through the host's BlueZ, over the mounted D-Bus socket.

    Speakers drop off when they sleep, so this runs before every play. Raises RuntimeError
    with a readable message if the speaker cannot be reached.
    """
    if not MUSIC_SPEAKER:
        return
    device = "/org/bluez/hci0/dev_" + MUSIC_SPEAKER.upper().replace(":", "_")

    async def bluez(*args, timeout):
        proc = await asyncio.create_subprocess_exec(
            "dbus-send", "--system", "--print-reply", f"--reply-timeout={timeout * 1000}",
            "--dest=org.bluez", device, *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout + 5)
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError("Bluetooth did not answer")
        if proc.returncode != 0:
            msg = err.decode(errors="replace").strip()
            if "UnknownObject" in msg or "UnknownMethod" in msg:
                msg = f"{MUSIC_SPEAKER} is not paired with the Pi"
            elif "ServiceUnknown" in msg:
                msg = "Bluetooth is not running on the Pi"
            elif "system_bus_socket" in msg:
                msg = "Cannot reach the Pi's D-Bus"
            elif "AlreadyConnected" not in msg:
                msg = f"Could not connect to the speaker, is it on and in range? ({msg})"
            raise RuntimeError(msg)
        return out.decode(errors="replace")

    connected = await bluez(
        "org.freedesktop.DBus.Properties.Get", "string:org.bluez.Device1", "string:Connected",
        timeout=5,
    )
    if "boolean true" in connected:
        return
    try:
        await bluez("org.bluez.Device1.Connect", timeout=20)
    except RuntimeError as exc:
        if "AlreadyConnected" not in str(exc):
            raise
    await asyncio.sleep(3)  # give PipeWire a moment to add the speaker as an output


class MusicPlayer:
    """Plays the mp3s in MUSIC_DIR in order, looping, through mpg123's remote-control mode.

    Sound goes to the host's PipeWire (PULSE_SERVER), which routes it to the Bluetooth speaker.
    """

    def __init__(self):
        self.proc = None
        self.lock = asyncio.Lock()
        self.tracks = []
        self.index = 0
        self.state = "stopped"          # stopped, playing or paused
        self.error = None
        self.started = 0.0
        self.failures = 0

    def scan(self):
        if not MUSIC_DIR.is_dir():
            self.tracks = []
            return
        self.tracks = sorted(
            (p for p in MUSIC_DIR.rglob("*") if p.is_file() and p.suffix.lower() == ".mp3"),
            key=lambda p: str(p).lower(),
        )

    async def _send(self, command):
        self.proc.stdin.write((command + "\n").encode())
        await self.proc.stdin.drain()

    async def _ensure_process(self):
        if self.proc and self.proc.returncode is None:
            return
        self.proc = await asyncio.create_subprocess_exec(
            "mpg123", "-R", "-o", "pulse",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        await self._send("SILENCE")  # no per-frame progress lines
        asyncio.create_task(self._watch(self.proc))

    async def _watch(self, proc):
        """Follow mpg123's status lines and move to the next track when one ends."""
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").strip()
            if line.startswith("@E "):
                self.error = line[3:]
            elif "error: " in line and not line.startswith("@"):
                self.error = line.split("error: ", 1)[1]   # from stderr, e.g. no sound server
            elif line == "@P 0" and proc is self.proc and self.state == "playing":
                async with self.lock:
                    await self._track_ended()
        await proc.wait()
        if proc is self.proc and self.state != "stopped":
            self.state = "stopped"
            self.error = self.error or f"mpg123 exited with code {proc.returncode}"

    async def _load(self, index):
        self.index = index
        self.state = "playing"
        self.started = asyncio.get_running_loop().time()
        await self._send(f"LOAD {self.tracks[index]}")

    async def _track_ended(self):
        # A track that ends almost at once did not play: bad file or no audio device.
        # Stop rather than spin through the whole folder.
        if asyncio.get_running_loop().time() - self.started < 2:
            self.failures += 1
        else:
            self.failures = 0
        if self.failures >= min(len(self.tracks), 3):
            self.state = "stopped"
            self.error = self.error or "Tracks are ending immediately, check the speaker and PipeWire"
            return
        if self.index + 1 >= len(self.tracks):
            self.scan()  # back to the start, picking up any files added since
            if not self.tracks:
                self.state = "stopped"
                return
            await self._load(0)
        else:
            await self._load(self.index + 1)

    async def _pause_toggle(self):
        try:
            await self._send("PAUSE")
            self.state = "paused" if self.state == "playing" else "playing"
        except (OSError, ConnectionError):
            self.state = "stopped"  # mpg123 died; the next press starts it again

    async def toggle(self):
        async with self.lock:
            if self.state == "playing":
                await self._pause_toggle()
                return self.status()

            try:
                await connect_speaker()
            except RuntimeError as exc:
                self.error = str(exc)
                return self.status()

            if self.state == "paused":
                self.error = None
                await self._pause_toggle()
                return self.status()

            self.scan()
            if not self.tracks:
                self.error = f"No mp3 files in {MUSIC_DIR}"
                return self.status()
            self.error = None
            self.failures = 0
            try:
                await self._ensure_process()
                await self._load(0)
            except (OSError, ConnectionError) as exc:
                self.state = "stopped"
                self.error = f"Could not start mpg123: {exc}"
        return self.status()

    def status(self):
        track = None
        if self.state != "stopped" and self.index < len(self.tracks):
            track = self.tracks[self.index].stem
        return {"state": self.state, "track": track, "error": self.error}


player = MusicPlayer()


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

    return {
        "weather": sample_weather,
        "music": _mock_music,
        "devices": sample_devices,
        "websites": sample_websites,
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


# ------------------------------------------------------------------- routes


@app.on_event("startup")
async def startup():
    init_db()
    if not MOCK:
        asyncio.create_task(octopus_loop())
        asyncio.create_task(speedtest_loop())
        asyncio.create_task(scan_loop())
        asyncio.create_task(weather_loop())
        asyncio.create_task(monitor_loop())


@app.get("/api/summary")
async def summary():
    if MOCK:
        return JSONResponse(sample_summary())
    system, live = await system_stats()
    network = await network_stats(live)
    return JSONResponse({
        "energy": energy_summary(), "system": system,
        "network": network, "devices": _cached_devices,
        "weather": _cached_weather, "websites": _cached_websites,
        "music": player.status(),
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


_mock_music = {"state": "stopped", "track": None, "error": None}


@app.get("/api/music")
async def music_status():
    return _mock_music if MOCK else player.status()


@app.post("/api/music/toggle")
async def music_toggle():
    if MOCK:
        playing = _mock_music["state"] == "playing"
        _mock_music.update(state="paused" if playing else "playing", track="Sample track")
        return _mock_music
    return await player.toggle()


@app.get("/api/scratchpad")
async def scratchpad_get():
    return {"text": meta_get("scratchpad", "")}


@app.post("/api/scratchpad")
async def scratchpad_set(request: Request):
    body = await request.json()
    meta_set("scratchpad", body.get("text", ""))
    return {"status": "ok"}


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")
