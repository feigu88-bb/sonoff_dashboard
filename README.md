# SONOFF MINI-1GSP Energy Dashboard

This is a local web dashboard for controlling up to 20 or more SONOFF MINI-1GSP (MINI ONE PM) switches and watching their energy use. It talks to each switch over its local OpenEdge JSON-RPC API. It does not use the cloud or the eWeLink account, and it needs nothing beyond Python.

**What it does**
- Shows **one card per switch**, laid out in two rows (10 across for 20 devices). Each card has:
  - an on/off toggle
  - live watts and today's kWh
  - a power chart scaled to that device, labeled with its scale (watts) and times along the bottom
  - 14 days of daily-energy bars
  - **click the name to rename it, or the IP address to change it**: Enter saves, Esc cancels. A new address takes effect at once, and the switch's password is kept.

  Hover a chart to see the exact reading at that point. Hover a card's "Today" line for lifetime kWh, volts and amps.
- **Updates every second.** Status comes from the switches themselves, so a press of the physical button or a wall switch shows up within about 1–2 s.
- **Shows state at a glance:** cards that are on have a slow green pulse and cards that are off have a red outline. A switch that stops answering for 3 seconds shows **Device offline**, in grey, and a newly added one shows "Connecting…" until its first reply. Hover "Device offline" to see the error.
- **Lets you arrange the cards.** Drag a card onto another to move it, or focus its ⋮⋮ handle and use ← → (one place) or ↑ ↓ (one row). The order is saved on the server, so it's the same on every screen.
- Shows live power, energy today and the count of switches on across the top, with shared ranges for every card: power 15 min to 7 d, daily energy 7, 14 or 30 d.
- Has **All on / All off** buttons, and lets you add, edit or remove devices and set the tariff from the browser.
- Has a **light/dark button** (sun/moon, top right). It follows your device's setting until you pick one, and then remembers the choice in that browser. Works on phones too (the cards scroll sideways).

## Quick start

```bash
python3 server.py --demo        # start with 20 simulated devices, to try it out
python3 server.py               # your real devices (creates devices.json on first run)
```

**Demo mode** can be switched on and off live in **Devices & settings**, with no restart.
- **Your cards stay in place:** same names, order and IP addresses, fed simulated readings and a month of made-up history instead of live data. Each card gets a believable pattern from its name, so a "water heater" cycles at about 1.5 kW and a "fridge" cycles at about 140 W.
- **Your real switches are never switched while it's on.** Toggles and All on / All off only change the simulated data. The real switches keep being read and logged in the background, and their history (`energy.db`) is kept separate from the demo's (`demo.db`).
- **You can still add, rename, reorder or remove switches,** and those changes are saved for real.
- **The 20 sample seats** get demo patterns of their own (the Sofa cycles like a heater, and so on). If you remove every card, demo mode shows the seats again until you add a switch.
- **The choice is saved** in `devices.json` and wins over `--demo` / `SONOFF_DEMO`, which only set the mode for the very first start.

Open `http://<computer-ip>:8080` from any phone or PC on your network.

**First run:** the device list starts with **20 sample seats** (Sofa, Armchair, …), so the dashboard has cards right away. Their addresses are placeholders in `192.0.2.x`, a range reserved for documentation that never reaches a real device, so until you change them they show **Device offline** and nothing on your network is contacted. To use them:
- **Turn a seat into one of your switches:** click its IP address on the card and type the switch's address. Rename it the same way, and set a password under **Devices & settings → Edit** if the switch has one.
- **Or remove seats** you don't need under **Devices & settings**, and add your switches there or in `devices.json` (see `devices.example.json`).

The seats are added only once. Removing them doesn't bring them back, and an existing `devices.json` that already lists switches is never changed. The card order follows the order in that file.

Requirements: Python 3.8 or newer on an always-on machine on the same LAN as the switches, such as a Raspberry Pi, NAS or home server. It needs no pip installs.

## Run it in Docker

```bash
docker compose up -d --build      # build and start in the background
docker compose logs -f            # watch the log (Ctrl+C to stop watching)
```

Open `http://<computer-ip>:8080` and add your switches in the browser. Before the first start, edit `compose.yaml`:

- **`TZ`**: set your time zone, for example `America/New_York` or `Europe/London`. Daily energy totals split at midnight in this zone, so a wrong value shifts every bar.
- **`SONOFF_AUTH`**: uncomment it to require a login (recommended).
- **`SONOFF_DEMO: "1"`** is **on** in this repo, so the first start shows 20 simulated devices. Switch demo mode off (or on) any time in **Devices & settings**. That choice is saved and wins over `SONOFF_DEMO` from then on.

**Where your data lives:** `devices.json` and `energy.db` are kept in the Docker volume `sonoff-data` (mounted at `/data`), so they survive `docker compose down`, rebuilds and upgrades. `docker compose down -v` deletes them.

```bash
docker compose cp sonoff-dashboard:/data/devices.json .      # back up your device list
docker compose cp devices.json sonoff-dashboard:/data/       # restore it, then: docker compose restart
git pull && docker compose up -d --build                     # upgrade to a newer version
```

**Networking:** the container reaches your switches by IP address through the host, so the default setup works with no changes. Add switches by **IP address**: `.local` names such as `MINI-1GSP.local` don't resolve inside the container, even with host networking. If your Docker setup blocks containers from reaching the LAN, use `network_mode: host` in `compose.yaml` in place of `ports` (Linux only).

**Running a second copy** (for example a demo next to your real one): copy the whole folder, add a `.env` file containing `HOST_PORT=8081` to the copy, and run `docker compose up -d --build` there. Each folder is its own Compose project with its own container and data volume, and the copy is served on port 8081. Don't point two copies at the same real switches, because that doubles the load on them. Use `SONOFF_DEMO: "1"` or other switches in the copy instead.

**Raspberry Pi / NAS:** the image is based on `python:3.12-slim`, which is published for ARM as well as x86, so the same commands work on a Pi 3/4/5.

**Without compose:**
```bash
docker build -t sonoff-dashboard .
docker run -d --name sonoff-dashboard --restart unless-stopped -p 8080:8080 \
  -e TZ=America/New_York -e SONOFF_AUTH=admin:change-me -v sonoff-data:/data sonoff-dashboard
```

The image runs as a non-root user and has a health check (`/healthz`), so `docker ps` shows whether the server is answering. `docker stop` shuts it down cleanly and saves the last readings.

## Device setup

1. Get each MINI-1GSP onto your Wi-Fi (setup AP or the eWeLink app).
2. Give each one a **DHCP reservation** in your router so its IP doesn't change.
3. Open `http://<device-ip>` (or `http://MINI-1GSP.local`) for the OpenEdge console and set a password if you want one. The dashboard's *User* defaults to `admin`.
4. Add the switch in the dashboard with that IP, user and password.

## Options

```
--port 8080            port to serve on
--host 0.0.0.0         interface (127.0.0.1 = this machine only)
--auth user:password   require a login for the dashboard itself (recommended)
--demo                 20 simulated devices
```

These settings live in `devices.json`:

| key | default | meaning |
|---|---|---|
| `poll_seconds` | `1` | how often each switch is read (minimum 1) |
| `timeout_seconds` | `1.5` | how long to wait for a switch's reply |
| `price_per_kwh`, `currency` | `0.15`, `$` | tariff for the cost figures |
| `meter_scale` | `100` | divides raw meter values (the MINI-1GSP reports 0.01 W / 0.01 kWh) |

To run it at boot without Docker, put `python3 /path/to/server.py --auth you:pass` in a systemd service, or use `@reboot` in crontab. All options can also be set by environment variable: `SONOFF_PORT`, `SONOFF_HOST`, `SONOFF_AUTH`, `SONOFF_DEMO`, and `SONOFF_DATA_DIR` (where `devices.json` and `energy.db` are kept; default: next to `server.py`).

## How the page and the server fit together

```
 Browser (index.html)  ⇄  server.py  ⇄  MINI-1GSP × N   (POST http://<ip>/rpc, JSON-RPC, digest auth)
                              │
                    energy.db (history) · devices.json (config + card order)
```

`server.py` is the only thing that talks to the switches. Each switch gets its **own polling thread** over a kept-alive connection, so a slow or dead switch never delays the others. A switch counts as offline after 3 missed replies in a row, and it's then retried with back-off (up to every 30 s) until it answers. The page only ever talks to the server:

| Page calls | Server does |
|---|---|
| `GET /api/state` (every 1 s) | latest state of every switch, from memory: no switch is contacted |
| `GET /api/power?minutes=N` (every 5 s) | chart points from `energy.db` |
| `GET /api/energy?days=N` (every 60 s) | kWh per day per switch |
| `POST /api/devices/<id>/switch` | `Switch.Set`, then reads the relay back |
| `POST /api/all` | same for every switch, in parallel; switches already offline fail at once |
| `POST /api/order` | saves the card order to `devices.json` |
| `POST /api/devices`, `DELETE /api/devices/<id>`, `POST /api/settings` | manage devices and settings |

Because there's one poller, several people viewing the dashboard don't add load on the switches.

A banner appears only when live data isn't available. That covers three cases: the page can't reach `server.py` at all (it then shows simulated data and switches to live data as soon as the server answers), the server stops answering (it keeps the last values and retries every second), or the server was started with `--demo`.

**Device calls used:** `Switch.GetStatus`, `Switch.Set`, `Meter.GetStatus` (`power` in 0.01 W, `total_energy` in 0.01 kWh), each with `{"id": <channel>}`.

**Please verify on first run.** The ×100 scaling of power and energy follows SONOFF's API docs as used by the evcc project. I'm *assuming* the same scaling for `voltage` and `current`. Compare against the switch's own OpenEdge console, and adjust `meter_scale`, or the V/A lines in `Mini1GSP.read()`, if needed.

## Storage

- `energy.db` keeps **every reading for the last ~26 h** (for the 15 min to 24 h charts) and **1-minute averages forever** (for 7-day charts and daily totals). At 1 s polling, 20 switches add roughly 10 MB a year of 1-minute data. The raw readings stay around 100–200 MB because older ones are pruned.
- Daily energy comes from each switch's lifetime `total_energy` counter, so energy used while the server was off is still counted, on the next day it sees. A counter reset (such as a factory reset) is handled.
- `devices.json` stores device passwords in **plain text**, so keep the folder private. It's excluded from git by `.gitignore`.

## Files

- `server.py`: device polling, SQLite logging, JSON API, and serving the page (standard library only)
- `index.html`: the dashboard (single file, no external libraries)
- `devices.example.json`: config template
- `Dockerfile`, `compose.yaml`, `.dockerignore`: Docker setup
