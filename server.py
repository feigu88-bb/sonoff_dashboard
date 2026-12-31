#!/usr/bin/env python3
"""
SONOFF MINI-1GSP dashboard server.

Talks to each device's local JSON-RPC API (POST http://<ip>/rpc, digest auth),
logs power/energy readings to SQLite, and serves the web dashboard.

Every device is polled on its own thread (default once a second), over a
kept-alive HTTP connection, so one slow or unreachable switch never delays
the others. Unreachable switches are retried with back-off.

Standard library only. Python 3.8+.

    python3 server.py                 # use devices.json
    python3 server.py --demo          # 20 simulated devices, no hardware needed
    python3 server.py --port 8080 --auth admin:secret

Settings (devices.json) and history (energy.db) are kept next to this file, or in
the folder named by SONOFF_DATA_DIR (the Docker image uses /data).
"""
import argparse
import base64
import hashlib
import http.client
import json
import os
import random
import re
import signal
import sqlite3
import threading
import time
import zlib
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("SONOFF_DATA_DIR") or HERE
CONFIG_PATH = os.path.join(DATA_DIR, "devices.json")
DEFAULT_CONFIG = {
    "poll_seconds": 1,
    "price_per_kwh": 0.15,
    "currency": "$",
    "meter_scale": 100,  # MINI-1GSP reports power in 0.01 W and energy in 0.01 kWh
    "timeout_seconds": 1.5,
    "devices": [],
}
RAW_KEEP_HOURS = 26  # full-resolution readings kept this long; older data lives in 1-minute rollups


# --------------------------------------------------------------------------- #
# Digest auth (RFC 7616: MD5 and SHA-256, qop=auth)
# --------------------------------------------------------------------------- #

def _parse_challenge(header):
    header = re.sub(r"^\s*Digest\s+", "", header, flags=re.I)
    return {k.lower(): v1 or v2 for k, v1, v2 in
            re.findall(r'(\w+)=(?:"([^"]*)"|([^\s,]*))', header)}


def _digest_header(ch, nc, user, password, method, path):
    algo = ch.get("algorithm", "MD5").upper()
    h = (lambda s: hashlib.sha256(s.encode()).hexdigest()) if algo.startswith("SHA-256") \
        else (lambda s: hashlib.md5(s.encode()).hexdigest())
    ncs = "%08x" % nc
    cnonce = os.urandom(8).hex()
    ha1 = h(f"{user}:{ch['realm']}:{password}")
    if algo.endswith("-SESS"):
        ha1 = h(f"{ha1}:{ch['nonce']}:{cnonce}")
    ha2 = h(f"{method}:{path}")
    qop = "auth" if "auth" in [q.strip() for q in ch.get("qop", "").split(",")] else None
    resp = h(f"{ha1}:{ch['nonce']}:{ncs}:{cnonce}:{qop}:{ha2}") if qop else h(f"{ha1}:{ch['nonce']}:{ha2}")
    parts = [f'username="{user}"', f'realm="{ch["realm"]}"', f'nonce="{ch["nonce"]}"',
             f'uri="{path}"', f'algorithm={ch.get("algorithm", "MD5")}', f'response="{resp}"']
    if qop:
        parts += [f"qop={qop}", f"nc={ncs}", f'cnonce="{cnonce}"']
    if "opaque" in ch:
        parts.append(f'opaque="{ch["opaque"]}"')
    return "Digest " + ", ".join(parts)


# --------------------------------------------------------------------------- #
# Devices
# --------------------------------------------------------------------------- #

class RpcError(Exception):
    pass


class Mini1GSP:
    """One MINI-1GSP (or any SONOFF OpenEdge device) over HTTP JSON-RPC, one kept-alive connection."""

    def __init__(self, cfg, scale, timeout):
        self.cfg = cfg
        self.scale = float(scale or 100)
        self.timeout = float(timeout or 1.5)
        self.lock = threading.Lock()  # poll thread and switch commands share the connection
        self.conn = None
        self.challenge = None
        self.nc = 0
        self._id = 0
        host = cfg["host"].strip().rstrip("/")
        host = re.sub(r"^https?://", "", host).split("/")[0]
        self.hostport = host

    def _connect(self):
        if self.conn is None:
            self.conn = http.client.HTTPConnection(self.hostport, timeout=self.timeout)
        return self.conn

    def _drop(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001
                pass
        self.conn = None

    def _post(self, body):
        headers = {"Content-Type": "application/json", "Connection": "keep-alive"}
        pw = self.cfg.get("password") or ""
        if pw and self.challenge:
            self.nc += 1
            headers["Authorization"] = _digest_header(
                self.challenge, self.nc, self.cfg.get("user") or "admin", pw, "POST", "/rpc")
        conn = self._connect()
        conn.request("POST", "/rpc", body=body, headers=headers)
        r = conn.getresponse()
        data = r.read()
        if (r.getheader("Connection") or "").lower() == "close":
            self._drop()
        return r.status, r.getheader("WWW-Authenticate") or "", data

    def call(self, method, params=None):
        with self.lock:
            self._id += 1
            body = json.dumps({"id": self._id, "src": "dashboard", "method": method,
                               **({"params": params} if params is not None else {})}).encode()
            last_err = None
            for attempt in range(3):
                try:
                    status, www, data = self._post(body)
                except (OSError, http.client.HTTPException) as e:
                    # stale kept-alive socket: reconnect once, then give up
                    self._drop()
                    last_err = e
                    if attempt == 0:
                        continue
                    raise RpcError(f"unreachable ({e.__class__.__name__}: {e})") from None
                if status == 401:
                    if not self.cfg.get("password"):
                        raise RpcError("device requires a password")
                    if "digest" not in www.lower():
                        raise RpcError("unsupported auth")
                    if self.challenge and attempt > 0 and "stale=true" not in www.lower():
                        raise RpcError("wrong user or password")
                    self.challenge, self.nc = _parse_challenge(www), 0
                    continue
                if status != 200:
                    raise RpcError(f"HTTP {status}")
                resp = json.loads(data or b"{}")
                if resp.get("error"):
                    err = resp["error"]
                    raise RpcError(f'{err.get("message", "error")} ({err.get("code")})')
                return resp.get("result", {})
            raise RpcError(str(last_err or "authentication failed"))

    def read(self):
        ch = int(self.cfg.get("channel", 1))
        sw = self.call("Switch.GetStatus", {"id": ch})
        out = {"on": bool(sw.get("on"))}
        try:
            m = self.call("Meter.GetStatus", {"id": ch})
            out["power_w"] = float(m.get("power", 0)) / self.scale
            out["total_kwh"] = float(m.get("total_energy", 0)) / self.scale
            if "voltage" in m:
                out["voltage"] = float(m["voltage"]) / self.scale
            if "current" in m:
                out["current"] = float(m["current"]) / self.scale
        except RpcError as e:
            if str(e).startswith("unreachable"):
                raise
        return out

    def set(self, on):
        self.call("Switch.Set", {"id": int(self.cfg.get("channel", 1)), "on": bool(on)})

    def read_switch(self):
        return bool(self.call("Switch.GetStatus", {"id": int(self.cfg.get("channel", 1))}).get("on"))

    def close(self):
        with self.lock:
            self._drop()


SIM_GUESSES = [  # demo mode: pick a believable load pattern from a switch's name
    (("heater", "boiler", "radiator", "heat pump", " ac", "air con", "aircon"), ("heater", 1500)),
    (("fridge", "freezer", "cooler", "wine"), ("fridge", 140)),
    (("pump", "pool", "well", "sump"), ("pump", 750)),
    (("lamp", "light", "led", "bulb"), ("lamp", 60)),
    (("tv", "television", "soundbar", "stereo", "speaker", "console"), ("tv", 110)),
    (("wash", "dish", "dryer"), ("cycle", 2000)),
    (("desk", "pc", "computer", "office", "monitor", "printer"), ("desk", 180)),
    (("ev", "charger", "car", "tesla"), ("ev", 3500)),
    (("coffee", "kettle", "toaster", "oven", "microwave"), ("coffee", 1300)),
    (("server", "router", "modem", "nas", "aquarium", "tank"), ("flat", 120)),
]
SIM_FALLBACK = [("heater", 1200), ("fridge", 140), ("pump", 600), ("lamp", 60), ("tv", 110),
                ("cycle", 1800), ("desk", 180), ("flat", 150), ("coffee", 1300)]


def sim_profile(cfg):
    if cfg.get("sim"):
        return tuple(cfg["sim"])
    seat = SEAT_PROFILES.get(str(cfg.get("name", "")))
    if seat:
        return seat
    name = " " + str(cfg.get("name", "")).lower() + " "
    for words, prof in SIM_GUESSES:
        if any(w in name for w in words):
            return prof
    return SIM_FALLBACK[zlib.crc32(str(cfg.get("id", "")).encode()) % len(SIM_FALLBACK)]


class SimDevice:
    """Fake device for demo mode: one of the demo seats, or a stand-in for one of your switches."""

    def __init__(self, cfg, start_on=None):
        self.cfg = cfg
        self.kind, self.rated = sim_profile(cfg)
        self.on = cfg.get("start_on", True) if start_on is None else bool(start_on)
        self.offline = cfg.get("offline", False)
        self.total = random.uniform(40, 600)
        self.last = time.time()
        self.seed = random.random() * 1000

    def power_at(self, t, on=True):
        if not on:
            return 0.0
        r, k = self.rated, self.kind
        dt = datetime.fromtimestamp(t)
        hr = dt.hour + dt.minute / 60
        rnd = (hash((int(t // 60), self.seed)) % 1000) / 1000
        if k == "heater":
            return r if rnd < (0.75 if (6 <= hr < 9 or 17 <= hr < 23) else 0.25) else r * 0.02
        if k == "fridge":
            return r if (int(t + self.seed) // 600) % 3 == 0 else 4.0
        if k == "pump":
            return r if 9 <= hr < 17 else 1.5
        if k == "lamp":
            return r if (hr >= 17.5 or hr < 0.5) else 0.5
        if k == "tv":
            return r if 19 <= hr < 23 else 4.0
        if k == "cycle":
            return (r if rnd < 0.3 else 120) if (int(t + self.seed) // 3600) % 6 == 0 else 1.5
        if k == "desk":
            return r * (0.7 if 8 <= hr < 18 else 0.05) + random.uniform(-5, 5)
        if k == "ev":
            return r if (1 <= hr < 6) else 0.0
        if k == "coffee":
            return r if (int(t + self.seed) // 60) % 240 < 3 else 2.0
        return r + random.uniform(-4, 4)  # flat

    def read(self):
        if self.offline:
            raise RpcError("unreachable (timed out)")
        now = time.time()
        p = max(0.0, self.power_at(now, self.on))
        self.total += p * (now - self.last) / 3.6e6
        self.last = now
        return {"on": self.on, "power_w": p, "total_kwh": self.total,
                "voltage": 230 + random.uniform(-2, 2), "current": p / 230}

    def set(self, on):
        if self.offline:
            raise RpcError("unreachable (timed out)")
        self.on = bool(on)

    def read_switch(self):
        return self.on

    def close(self):
        pass


DEMO_DEVICES = [
    ("Sofa", "heater", 1800), ("Armchair", "fridge", 140), ("Recliner", "pump", 750),
    ("Barstool", "lamp", 60), ("Bench", "tv", 110), ("Ottoman", "cycle", 1900),
    ("Rocker", "cycle", 2100), ("Beanbag", "cycle", 2600), ("Chair", "fridge", 160),
    ("Throne", "fridge", 90), ("Swing", "desk", 180), ("Hammock", "flat", 210),
    ("Couch", "ev", 3500), ("Loveseat", "heater", 1200), ("Futon", "heater", 900),
    ("Stool", "lamp", 40), ("Chaise", "pump", 400), ("Saddle", "flat", 65),
    ("Pouf", "coffee", 1300), ("Toilet", "heater", 950),
]


SEAT_PROFILES = {n: (k, r) for n, k, r in DEMO_DEVICES}


def seed_devices():
    """The 20 sample seats, as ordinary device entries. Their addresses are in 192.0.2.0/24, a range
    reserved for documentation that never reaches a real device, so nothing on your network is
    contacted until you give a card a real switch's IP."""
    return [{"id": re.sub(r"[^a-z0-9]+", "-", n.lower()).strip("-"), "name": n,
             "host": f"192.0.2.{41 + i}", "user": "admin", "password": "", "channel": 1}
            for i, (n, _k, _r) in enumerate(DEMO_DEVICES)]


# --------------------------------------------------------------------------- #
# Storage: raw readings for the last ~day, 1-minute rollups forever
# --------------------------------------------------------------------------- #

class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        self.pending = []
        with self.lock:
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;
                CREATE TABLE IF NOT EXISTS readings(
                    device TEXT, ts REAL, power_w REAL, total_kwh REAL, is_on INTEGER);
                CREATE INDEX IF NOT EXISTS ix_dev_ts ON readings(device, ts);
                CREATE TABLE IF NOT EXISTS minutes(
                    device TEXT, minute INTEGER, avg_w REAL, max_w REAL, total_kwh REAL,
                    PRIMARY KEY(device, minute));
            """)
            row = self.db.execute("SELECT MAX(minute) FROM minutes").fetchone()
            self.rolled_to = (row[0] + 60) if row and row[0] else 0

    def add(self, device, ts, power, total, on):
        with self.lock:
            self.pending.append((device, ts, power, total, 1 if on else 0))

    def flush(self):
        with self.lock:
            if self.pending:
                self.db.executemany("INSERT INTO readings VALUES(?,?,?,?,?)", self.pending)
                self.pending = []
                self.db.commit()

    def rollup(self, prune=False):
        """Fold finished minutes of raw readings into the minutes table; optionally prune old raw rows."""
        upto = int(time.time() // 60) * 60
        with self.lock:
            start = self.rolled_to or (self.db.execute("SELECT MIN(ts) FROM readings").fetchone()[0] or upto)
            start = int(start // 60) * 60
            if start < upto:
                self.db.execute("""
                    INSERT OR REPLACE INTO minutes
                    SELECT device, CAST(ts / 60 AS INTEGER) * 60 AS m, AVG(power_w), MAX(power_w), MAX(total_kwh)
                    FROM readings WHERE ts >= ? AND ts < ? AND power_w IS NOT NULL
                    GROUP BY device, m""", (start, upto))
                self.rolled_to = upto
            if prune:
                self.db.execute("DELETE FROM readings WHERE ts < ?", (time.time() - RAW_KEEP_HOURS * 3600,))
            self.db.commit()

    def power_series(self, since, buckets=240):
        now = time.time()
        span = max(1.0, now - since)
        step = max(1.0, span / buckets)
        raw = span <= 3 * 3600
        with self.lock:
            if raw:
                rows = self.db.execute(
                    """SELECT device, CAST((ts - ?) / ? AS INTEGER) AS b, AVG(power_w)
                       FROM readings WHERE ts >= ? AND power_w IS NOT NULL
                       GROUP BY device, b""", (since, step, since)).fetchall()
            else:
                rows = self.db.execute(
                    """SELECT device, CAST((minute + 30 - ?) / ? AS INTEGER) AS b, AVG(avg_w)
                       FROM minutes WHERE minute >= ?
                       GROUP BY device, b""", (since, step, since - 60)).fetchall()
                # the newest minutes aren't rolled up yet: fill them from raw
                rows += self.db.execute(
                    """SELECT device, CAST((ts - ?) / ? AS INTEGER) AS b, AVG(power_w)
                       FROM readings WHERE ts >= ? AND power_w IS NOT NULL
                       GROUP BY device, b""", (since, step, max(since, self.rolled_to))).fetchall()
        out = {}
        for dev, b, p in rows:
            if b is None or b < 0:
                continue
            out.setdefault(dev, {})[b] = p
        return {dev: [[round(since + (b + 0.5) * step), round(p, 2)] for b, p in sorted(d.items())]
                for dev, d in out.items()}, step

    def daily_energy(self, days):
        """kWh per device per local day, from the device's lifetime counter (1-minute rollups)."""
        start = (datetime.now() - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
        with self.lock:
            rows = self.db.execute(
                """SELECT device, date(minute, 'unixepoch', 'localtime') AS d, MIN(total_kwh), MAX(total_kwh)
                   FROM minutes WHERE minute >= ? AND total_kwh IS NOT NULL
                   GROUP BY device, d ORDER BY device, d""", (start.timestamp(),)).fetchall()
        out, prev = {}, {}
        for dev, d, lo, hi in rows:
            base = prev.get(dev)
            used = hi - base if base is not None and hi >= base else hi - lo
            prev[dev] = hi
            out.setdefault(dev, {})[d] = round(max(0.0, used), 4)
        first_day = (start + timedelta(days=1)).strftime("%Y-%m-%d")
        return {dev: {d: v for d, v in days_.items() if d >= first_day} for dev, days_ in out.items()}

    def today_base(self, device):
        """Counter value at the start of today (last reading before midnight, else first of today)."""
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self.lock:
            r = self.db.execute("SELECT total_kwh FROM minutes WHERE device=? AND minute<? AND total_kwh IS NOT NULL "
                                "ORDER BY minute DESC LIMIT 1", (device, midnight)).fetchone()
            if not r:
                r = self.db.execute("SELECT MIN(total_kwh) FROM readings WHERE device=? AND ts>=?",
                                    (device, midnight)).fetchone()
        return r[0] if r and r[0] is not None else None


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #

class DeviceSet:
    """One set of devices (your real switches, or the demo's simulated ones) with its own
    polling threads, live state and history database."""

    def __init__(self, app, sim, store, source):
        self.app, self.sim, self.store, self._source = app, sim, store, source
        self.devices, self.state, self.bases = {}, {}, {}
        self.lock = threading.RLock()

    @property
    def list(self):
        return self._source()

    def build(self):
        cfg = self.app.config
        with self.lock:
            new = {}
            for d in self.list:
                old = self.devices.get(d["id"])
                if old is not None and old.cfg == d:
                    new[d["id"]] = old
                    continue
                if self.sim:  # a stand-in starts in the same on/off state as the real switch, if known
                    real_on = self.app.real.state.get(d["id"], {}).get("on") if "sim" not in d else None
                    new[d["id"]] = SimDevice(d, start_on=real_on)
                else:
                    new[d["id"]] = Mini1GSP(d, cfg.get("meter_scale"), cfg.get("timeout_seconds"))
            for dev_id, old in self.devices.items():
                if new.get(dev_id) is not old:
                    old.close()
                    self.state.pop(dev_id, None)  # removed, or settings changed: start fresh
            started = [i for i, dev in new.items() if self.devices.get(i) is not dev]
            self.devices = new
        for dev_id in started:
            threading.Thread(target=self._poll, args=(dev_id, new[dev_id]), daemon=True).start()

    def _poll(self, dev_id, dev):
        fails = 0
        while self.devices.get(dev_id) is dev:
            t0 = time.time()
            try:
                r = dev.read()
                r.update(online=True, error=None, last_seen=t0, fails=0)
                self.state[dev_id] = r
                self.store.add(dev_id, t0, r.get("power_w"), r.get("total_kwh"), r["on"])
                fails = 0
            except Exception as e:  # noqa: BLE001 - any failure shows on the card
                fails += 1
                prev = self.state.get(dev_id, {})
                # one missed reply isn't "offline": flag it after 3 in a row
                self.state[dev_id] = {**prev, "online": fails < 3 and prev.get("online", False),
                                      "error": str(e)[:120], "fails": fails}
            period = float(self.app.config.get("poll_seconds", 1))
            wait = period if fails < 3 else min(30.0, period * 2 ** min(fails - 2, 5))
            time.sleep(max(0.05, wait - (time.time() - t0)))

    def backfill(self, ids=None):
        """Demo only: 30 days of 1-minute history plus the last hour at full resolution."""
        now = time.time()
        rows_min, rows_raw = [], []
        hour_ago = now - 3600
        done = []
        for dev_id, dev in list(self.devices.items()):
            if ids is not None and dev_id not in ids:
                continue
            # the made-up history ends at the meter reading the device is already reporting,
            # so readings taken while this runs and "today" totals stay consistent
            m0 = int((now - 30 * 86400) // 60) * 60
            mins = range(m0, int(hour_ago), 60)
            secs = [float(m0 + 60 * len(mins)) + i for i in range(int(now - (m0 + 60 * len(mins))))]
            p_min = [max(0.0, dev.power_at(m)) for m in mins]
            p_sec = [max(0.0, dev.power_at(t, True if t < now - 300 else dev.on)) for t in secs]
            total = dev.total - (sum(p_min) * 60 + sum(p_sec)) / 3.6e6
            for m, p in zip(mins, p_min):
                total += p * 60 / 3.6e6
                rows_min.append((dev_id, m, p, p, total))
            for t, p in zip(secs, p_sec):
                total += p / 3.6e6
                rows_raw.append((dev_id, t, p, total, 1))
            done.append(dev_id)
        with self.store.lock:
            self.store.db.executemany("INSERT OR REPLACE INTO minutes VALUES(?,?,?,?,?)", rows_min)
            self.store.db.executemany("INSERT INTO readings VALUES(?,?,?,?,?)", rows_raw)
            self.store.db.commit()
            self.store.rolled_to = min(self.store.rolled_to or 1e18, int(hour_ago // 60) * 60)
        self.store.rollup()
        for dev_id in done:
            self.bases.pop(dev_id, None)  # recompute "today" from the new history

    def today_kwh(self, dev_id, total):
        if total is None:
            return 0.0
        today = datetime.now().strftime("%Y-%m-%d")
        cached = self.bases.get(dev_id)
        if not cached or cached[0] != today or cached[1] is None:
            cached = (today, self.store.today_base(dev_id))
            self.bases[dev_id] = cached
        base = cached[1]
        if base is None or total < base:  # no history yet, or the counter was reset
            self.bases[dev_id] = (today, total)
            return 0.0
        return total - base

    def snapshot_devices(self):
        devs = []
        for d in list(self.list):
            s = self.state.get(d["id"], {})
            online = s.get("online", False)
            # offline = 3 missed replies in a row; before that a new device is still connecting
            status = "online" if online else ("offline" if s.get("fails", 0) >= 3 else "connecting")
            devs.append({
                "id": d["id"], "name": d.get("name") or d["id"], "host": d.get("host", ""),
                "channel": d.get("channel", 1),
                "online": online, "status": status, "on": s.get("on"),
                "power_w": s.get("power_w"), "total_kwh": s.get("total_kwh"),
                "voltage": s.get("voltage"), "current": s.get("current"),
                "today_kwh": self.today_kwh(d["id"], s.get("total_kwh")),
                "error": s.get("error"), "last_seen": s.get("last_seen"),
            })
        return devs

    def switch(self, dev_id, on):
        dev = self.devices.get(dev_id)
        if dev is None:
            raise KeyError(dev_id)
        st = self.state.get(dev_id, {})
        if st.get("fails", 0) >= 3:  # known offline: fail fast instead of waiting out timeouts
            raise RpcError("offline: " + (st.get("error") or "not responding"))
        if on == "toggle":
            on = not st.get("on", False)
        dev.set(bool(on))
        actual = dev.read_switch()  # read back what the relay actually did; power follows on the next poll
        r = {**self.state.get(dev_id, {}), "on": actual, "online": True, "error": None, "fails": 0}
        if not actual:
            r["power_w"] = 0.0
        self.state[dev_id] = r
        return r

    def switch_all(self, on):
        results, threads = {}, []

        def one(dev_id):
            try:
                self.switch(dev_id, on)
                results[dev_id] = "ok"
            except Exception as e:  # noqa: BLE001
                results[dev_id] = str(e)
        for dev_id in list(self.devices):
            t = threading.Thread(target=one, args=(dev_id,))
            t.start()
            threads.append(t)
        for t in threads:
            t.join(10)
        return results


class App:
    """Runs your real switches all the time. Demo mode shows the same cards fed with simulated
    readings and history (or 20 demo seats if no switches are set up). The real switches keep
    being read and logged in the background, and are never switched while demo mode is on."""

    def __init__(self, demo=False):
        self.lock = threading.RLock()
        os.makedirs(DATA_DIR, exist_ok=True)
        self.config = self._load_config()
        self.real = DeviceSet(self, False, Store(os.path.join(DATA_DIR, "energy.db")), lambda: self.config["devices"])
        self.real.build()
        self.demo_set = None
        self.seats = [  # demo devices used only while no real switches are set up
            {"id": re.sub(r"[^a-z0-9]+", "-", n.lower()).strip("-"), "name": n,
             "host": f"192.168.1.{41 + i}", "channel": 1, "sim": (k, r),
             "start_on": i not in (2, 15), "offline": i == 16}
            for i, (n, k, r) in enumerate(DEMO_DEVICES)]
        # a choice saved from the Devices & settings switch wins; --demo / SONOFF_DEMO only set the first-run default
        self.demo = bool(self.config.get("demo_mode", demo))
        if self.demo:
            self._ensure_demo()
        threading.Thread(target=self._housekeeping, daemon=True).start()

    @property
    def cur(self):
        return self.demo_set if self.demo else self.real

    # config ------------------------------------------------------------- #
    def _load_config(self):
        if not os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "w") as f:
                json.dump({k: v for k, v in DEFAULT_CONFIG.items()}, f, indent=2)
        with open(CONFIG_PATH) as f:
            cfg = {**DEFAULT_CONFIG, **json.load(f)}
        cfg["devices"] = list(cfg.get("devices") or [])
        if not cfg.get("seeded"):
            # first run (or a list that has never been filled): start with the 20 sample seats,
            # once only, so removing them all later doesn't bring them back
            if not cfg["devices"]:
                cfg["devices"] = seed_devices()
            cfg["seeded"] = True
            tmp = CONFIG_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(cfg, f, indent=2)
            os.replace(tmp, CONFIG_PATH)
        return cfg

    def _save_config(self):
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.config, f, indent=2)
        os.replace(tmp, CONFIG_PATH)

    def _ensure_demo(self):
        """Create the simulated devices (once per run) with a fresh month of made-up history."""
        with self.lock:
            if self.demo_set is not None:
                return
            path = os.path.join(DATA_DIR, "demo.db")
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(path + suffix):
                    os.remove(path + suffix)
            ds = DeviceSet(self, True, Store(path), lambda: self.config["devices"] or self.seats)
            ds.build()
            ds.backfill()
            self.demo_set = ds

    def _sync_demo(self):
        """After your switches change: give the demo new stand-ins (with history) for added ones."""
        ds = self.demo_set
        if ds is None:
            return
        try:  # a demo hiccup must never fail a change to your real devices
            before = set(ds.devices)
            ds.build()
            added = set(ds.devices) - before
            if added:
                ds.backfill(added)
        except Exception as e:  # noqa: BLE001
            print("demo update error:", e)

    def set_demo(self, on):
        on = bool(on)
        if on:
            self._ensure_demo()
        with self.lock:
            self.demo = on
            self.config["demo_mode"] = on
            self._save_config()

    def _housekeeping(self):
        n = 0
        while True:
            time.sleep(1)
            n += 1
            for ds in (self.real, self.demo_set):
                if ds is None:
                    continue
                try:
                    ds.store.flush()
                    if n % 30 == 0:
                        ds.store.rollup(prune=(n % 3600 == 0))
                except Exception as e:  # noqa: BLE001
                    print("storage error:", e)

    def flush_all(self):
        for ds in (self.real, self.demo_set):
            if ds is not None:
                ds.store.flush()
                ds.store.rollup()

    # API ---------------------------------------------------------------- #
    def snapshot(self):
        return {
            "demo": self.demo,
            "settings": {**{k: self.config.get(k) for k in ("poll_seconds", "price_per_kwh", "currency")},
                         "demo_mode": self.demo},
            "demo_kind": (None if not self.demo else "mirror" if self.config["devices"] else "seats"),
            "devices": self.cur.snapshot_devices(),
            "server_time": time.time(),
        }

    def switch(self, dev_id, on):
        return self.cur.switch(dev_id, on)

    def switch_all(self, on):
        return self.cur.switch_all(on)

    def upsert_device(self, d):
        if self.demo and not self.config["devices"]:  # renaming a demo seat: in memory only
            for dd in self.seats:
                if dd["id"] == d.get("id"):
                    if str(d.get("name") or "").strip():
                        dd["name"] = str(d["name"]).strip()[:80]
                    if str(d.get("host") or "").strip():
                        dd["host"] = str(d["host"]).strip()
                    return dd["id"]
        d = {k: v for k, v in d.items() if k in ("id", "name", "host", "user", "password", "channel")}
        if not d.get("host"):
            raise ValueError("host is required")
        d["host"] = d["host"].strip()
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::\d{1,5})?", d["host"]):
            raise ValueError("invalid IP address or hostname")
        if "name" in d:
            d["name"] = str(d["name"]).strip()[:80]
            if not d["name"]:
                raise ValueError("name can't be empty")
        d["id"] = re.sub(r"[^a-z0-9-]+", "-", (d.get("id") or d.get("name") or d["host"]).lower()).strip("-")
        if d.get("channel") not in (None, ""):
            d["channel"] = int(d["channel"])
        else:
            d.pop("channel", None)
        with self.lock:
            devs = self.config["devices"]
            for i, old in enumerate(devs):
                if old["id"] == d["id"]:  # edit: keep anything not sent (password, user, channel)
                    if not d.get("password"):
                        d.pop("password", None)
                    devs[i] = {**old, **d}
                    break
            else:
                d.setdefault("channel", 1)
                devs.append(d)
            self._save_config()
        self.real.build()
        self._sync_demo()
        return d["id"]

    def delete_device(self, dev_id):
        with self.lock:
            self.config["devices"][:] = [d for d in self.config["devices"] if d["id"] != dev_id]
            self._save_config()
        self.real.build()
        self._sync_demo()

    def reorder(self, ids):
        with self.lock:
            pos = {i: n for n, i in enumerate(ids)}
            lst = self.cur.list
            lst.sort(key=lambda d: pos.get(d["id"], len(pos)))
            if lst is self.config["devices"]:  # your own cards (also in demo mode): keep the order
                self._save_config()

    def update_settings(self, s):
        for k, cast in (("price_per_kwh", float), ("currency", str), ("poll_seconds", float)):
            if k in s and s[k] not in (None, ""):
                self.config[k] = cast(s[k])
        self.config["poll_seconds"] = max(1.0, self.config["poll_seconds"])
        self._save_config()
        if "demo_mode" in s:
            self.set_demo(s["demo_mode"] in (True, 1, "1", "true", "on"))


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return  # a browser closed its connection: normal, not worth a traceback
        super().handle_error(request, client_address)


def make_handler(app, auth):
    expected = "Basic " + base64.b64encode(auth.encode()).decode() if auth else None

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # keep-alive for the page's once-a-second refresh

        def log_message(self, *a):
            pass

        def _send(self, code, obj=None, ctype="application/json", raw=None):
            body = raw if raw is not None else json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _authed(self):
            if not expected or self.headers.get("Authorization") == expected:
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="SONOFF dashboard"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}") if n else {}

        def do_GET(self):
            if self.path == "/healthz":  # for Docker / monitoring; no auth, no device data
                return self._send(200, {"ok": True})
            if not self._authed():
                return
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path in ("/", "/index.html"):
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    return self._send(200, ctype="text/html; charset=utf-8", raw=f.read())
            if u.path == "/api/state":
                return self._send(200, app.snapshot())
            if u.path == "/api/power":
                minutes = max(1.0, float(q.get("minutes", ["60"])[0]))
                series, step = app.cur.store.power_series(time.time() - minutes * 60)
                return self._send(200, {"series": series, "step": step})
            if u.path == "/api/energy":
                days = max(1, min(366, int(q.get("days", ["14"])[0])))
                return self._send(200, {"days": app.cur.store.daily_energy(days)})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._authed():
                return
            path = urlparse(self.path).path
            try:
                body = self._body()
                m = re.fullmatch(r"/api/devices/([^/]+)/switch", path)
                if m:
                    return self._send(200, app.switch(m.group(1), body.get("on", "toggle")))
                if path == "/api/all":
                    return self._send(200, app.switch_all(bool(body.get("on"))))
                if path == "/api/devices":
                    return self._send(200, {"id": app.upsert_device(body)})
                if path == "/api/order":
                    app.reorder([str(i) for i in body.get("ids", [])])
                    return self._send(200, {"ok": True})
                if path == "/api/demo":
                    app.set_demo(bool(body.get("on")))
                    return self._send(200, app.snapshot())
                if path == "/api/settings":
                    app.update_settings(body)
                    return self._send(200, {"ok": True})
            except KeyError:
                return self._send(404, {"error": "unknown device"})
            except Exception as e:  # noqa: BLE001
                return self._send(502, {"error": str(e)})
            self._send(404, {"error": "not found"})

        def do_DELETE(self):
            if not self._authed():
                return
            m = re.fullmatch(r"/api/devices/([^/]+)", urlparse(self.path).path)
            if m:
                try:
                    app.delete_device(m.group(1))
                except Exception as e:  # noqa: BLE001
                    return self._send(409, {"error": str(e)})
                return self._send(200, {"ok": True})
            self._send(404, {"error": "not found"})

    return Handler


def main():
    ap = argparse.ArgumentParser(description="SONOFF MINI-1GSP dashboard")
    env = os.environ.get
    ap.add_argument("--host", default=env("SONOFF_HOST", "0.0.0.0"), help="interface to listen on (default all)")
    ap.add_argument("--port", type=int, default=int(env("SONOFF_PORT", "8080")))
    ap.add_argument("--demo", action="store_true", default=env("SONOFF_DEMO", "") not in ("", "0", "false"),
                    help="20 simulated devices, no hardware (or SONOFF_DEMO=1)")
    ap.add_argument("--auth", default=env("SONOFF_AUTH") or None,
                    help="protect the dashboard with user:password, HTTP basic (or SONOFF_AUTH)")
    args = ap.parse_args()

    app = App(demo=args.demo)
    srv = Server((args.host, args.port), make_handler(app, args.auth))
    shown = "localhost" if args.host in ("0.0.0.0", "") else args.host
    print(f"SONOFF dashboard on http://{shown}:{args.port}  "
          f"({'demo mode, ' if app.demo else ''}{len(app.real.list)} real device(s), "
          f"polling every {app.config['poll_seconds']:g} s, data in {DATA_DIR})")
    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)  # `docker stop` sends SIGTERM
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.flush_all()  # keep the last second of readings
        print("stopped")


if __name__ == "__main__":
    main()
