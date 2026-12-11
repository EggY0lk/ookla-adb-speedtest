# ookla-adb-speedtest

![Python](https://img.shields.io/badge/python-3776AB?style=flat-square&labelColor=1a1b26&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/fastapi-009688?style=flat-square&labelColor=1a1b26&logo=fastapi&logoColor=white)
![Tailwind](https://img.shields.io/badge/tailwindcss-06B6D4?style=flat-square&labelColor=1a1b26&logo=tailwindcss&logoColor=white)
![Chart.js](https://img.shields.io/badge/chart.js-FF6384?style=flat-square&labelColor=1a1b26&logo=chartdotjs&logoColor=white)
![SQLite](https://img.shields.io/badge/sqlite-003B57?style=flat-square&labelColor=1a1b26&logo=sqlite&logoColor=white)
![ADB](https://img.shields.io/badge/adb-4285F4?style=flat-square&labelColor=1a1b26&logo=android&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-7aa2f7?style=flat-square&labelColor=1a1b26)

A local, self-contained dashboard that runs the **official Ookla Speedtest CLI** on Android phones connected over ADB. One phone or several at once, repeated runs, live telemetry, and a persisted result history — all from `http://localhost:8080`.

## Features

- **Portable ADB, built in** — downloads Google's official platform-tools into `./tools/platform-tools/` and verifies `adb version`. Resolution order is portable → saved/`ADB_PATH` override → system `PATH`.
- **Official Ookla CLI, provisioned for you** — detects the phone's CPU with `uname -m`, downloads the matching official static Linux binary, verifies its ELF header, and pushes it to `/data/local/tmp/speedtest`.
- **One or many phones** — run a single device or fan a batch out across every selected phone.
- **Repeatable runs** — 1–10,000 iterations or continuous until stopped, with a 0–300 s delay and an on-screen countdown.
- **Server control** — auto-select the closest server, enter a server ID manually, or fetch and search the nearby server list returned by the phone.
- **Network context** — auto-captures network type, Wi-Fi SSID, RSSI, link speed and cellular type, plus an optional free-form tag (for example `5G n78 · Spot A`).
- **Live telemetry** — SSE stream drives download/upload/ping/jitter/loss cards, per-phase progress, a Chart.js trend, and min/avg/max stats.
- **History you own** — SQLite (`ookla_results.db`), the Ookla result URL for every run, and CSV/JSON export. No cloud, no scraping.

## Requirements

- Python 3.10+ (tested on 3.14)
- Windows, Linux or macOS host
- Android phone(s) with **Developer options → USB debugging** enabled and the RSA prompt accepted
- Internet access on the host for the one-time ADB and Ookla downloads

## Quick start

### Windows (PowerShell)

```powershell
cd ookla-adb-speedtest
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe server.py --open
```

### Linux / macOS

```bash
cd ookla-adb-speedtest
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python server.py --open
```

The dashboard is at <http://localhost:8080>. `--open` launches your browser. Add `--host 0.0.0.0` to expose it to your LAN (only do this on a trusted network — the API has no authentication).

`static/app.css` and `static/chart.umd.min.js` are checked in, so Node is **not** needed to run the app. Rebuild CSS only if you edit the UI:

```bash
npm install
npm run build:css
```

## First run

1. **Connection → Install Portable ADB.** This downloads the official Google platform-tools zip for your OS into `./tools/platform-tools/` and verifies the executable.
2. Plug in the phone, unlock it, and accept **Allow USB debugging**. Click **Refresh Devices**.
3. **Provision Phone Binary.** The app reads the phone architecture, downloads the matching official Ookla CLI archive into `./tools/ookla-cache/`, prepares an Android-patched copy, pushes it over ADB, runs `chmod 755`, and verifies it with `speedtest --version`. It also writes the phone-side support files described below.
4. Choose a server (auto is fine) and a run count, then **Start Batch**.

The binary is invoked strictly through `adb shell`:

```text
/data/local/tmp/speedtest --accept-license --accept-gdpr \
  --ca-certificate=/data/local/tmp/cacert.pem --format=json --progress=yes
```

### Android DNS/CA workaround

The official Linux CLI is a static Go build. It reads `/etc/resolv.conf`, but Android has no such file, so out of the box it queries `127.0.0.1:53` and fails with `Couldn't resolve host name (HostNotFoundException)` even when the phone's internet works. It also looks for Linux CA bundle paths that do not exist on Android.

Provisioning therefore:

- pushes a copy whose `/etc/resolv.conf` reference is rewritten to `/sdcard/res.conf` (same 16-byte length, so the binary layout is unchanged), and writes that file with public DNS servers;
- concatenates the phone's own trust store (`/apex/.../cacerts`, `/system/etc/security/cacerts`) into `/data/local/tmp/cacert.pem`, which every run passes via `--ca-certificate`.

The original archive in `tools/ookla-cache/` stays untouched; only the deployed copy differs.

Results are parsed from Ookla's JSON/JSON-line output. Nothing on the phone UI is scraped.

## Project layout

```text
ookla-adb-speedtest/
├── server.py                 FastAPI backend + ADB/Ookla provisioning + batch engine
├── static/
│   ├── index.html            dashboard (Tailwind classes + vanilla JS)
│   ├── app.css               compiled Tailwind build
│   ├── tailwind.input.css    Tailwind source
│   └── chart.umd.min.js      vendored Chart.js 4.4.7
├── tools/
│   ├── platform-tools/       portable adb (downloaded at runtime)
│   ├── ookla-cache/          cached official Ookla archives/binaries
│   └── settings.json         saved custom ADB path (if used)
├── ookla_results.db          SQLite history (created on first start)
├── requirements.txt
└── package.json              only needed to rebuild CSS
```

`tools/platform-tools/`, `tools/ookla-cache/` and the database are runtime artifacts and are ignored by git.

## API

All endpoints are local and unauthenticated.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/health` | Liveness, DB path, stored count |
| `GET` | `/api/status` | Host, ADB, settings, batch snapshot |
| `GET` | `/api/adb/status` | Resolve and version-check ADB |
| `POST` | `/api/adb/install` | Download/repair portable platform-tools |
| `GET`/`POST` | `/api/settings` | Read/save custom ADB path |
| `GET` | `/api/devices` | Authorized devices with model/Android/ABI |
| `GET` | `/api/device/binary?serial=…` | Phone binary status and architecture |
| `POST` | `/api/device/provision` | Push/verify the Ookla binary |
| `GET` | `/api/servers?serial=…` | Nearby Ookla servers |
| `GET` | `/api/network-context?serial=…` | Wi-Fi/cellular context snapshot |
| `POST` | `/api/batch/start` | Validate devices and start a batch |
| `POST` | `/api/batch/stop` | Stop the batch and kill phone processes |
| `GET` | `/api/results` | Stored runs + min/avg/max stats |
| `DELETE` | `/api/results` | Clear history (refused while running) |
| `GET` | `/api/export/csv` · `/api/export/json` | Download full history |
| `GET` | `/api/events` | SSE stream: snapshot, progress, logs, batch state |

## Configuration

Environment variables (optional):

| Variable | Default | Meaning |
|---|---|---|
| `OOKLA_TOOLS_DIR` | `./tools` | Portable tools/cache root |
| `OOKLA_DB_PATH` | `./ookla_results.db` | SQLite file |
| `OOKLA_CLI_VERSION` | `1.2.0` | Official Ookla CLI version to provision |
| `ADB_PATH` | unset | Fallback ADB executable (portable still wins) |

The CLI version is only configurable through the environment variable; `tools/settings.json` stores just the custom ADB path.

## Security

- Binds to `127.0.0.1` by default, no authentication (`--host 0.0.0.0` for trusted LAN only)
- Ookla license/GDPR acceptance handled during provisioning
- Inputs validated via Pydantic models
- ADB commands executed via `spawn` with argument arrays (no shell interpolation)

## Screenshots

<!-- TODO: Add screenshots of dashboard with batch controls, SSE live telemetry cards, Chart.js trend, history table with export -->

## Troubleshooting

- **"device unauthorized"** — unlock the phone and accept the RSA fingerprint prompt, then refresh. `adb kill-server` is not normally needed.
- **"binary is not ready"** — provision again. If the phone blocks execution of binaries from `/data/local/tmp`, root or a debuggable build may be required; most retail phones allow it.
- **Unsupported architecture** — the official CLI ships builds for `aarch64`, `armhf`, `x86_64` and `i386`. Very old ARMv6 phones are not supported.
- **Portable ADB broke** — click **Repair Portable ADB**. The app re-downloads and only swaps the directory after the new `adb version` succeeds.
- **Download failures** — corporate proxies/TLS inspection can block `dl.google.com` or `install.speedtest.net`. Download the archives manually into `tools/ookla-cache/` using the filenames shown in the error message, or set a custom ADB path and skip the ADB download.
- **"Couldn't resolve host name" / "Could not retrieve or read configuration"** — usually the phone was provisioned by an older version. Click **Provision Phone Binary** to install the Android DNS fix and CA bundle. If it still fails, check that the phone actually has internet, dismiss any captive-portal login, and disable VPN/Private DNS.
- **"Problem with the SSL CA cert"** — the phone CA bundle is missing or unreadable. Provision again to rebuild `/data/local/tmp/cacert.pem` from the Android trust store.
- **"Could not retrieve or read configuration" after a reboot** — `/sdcard` may be unavailable while the phone is locked; unlock it and provision again if the error persists.

## Notes

- Only one batch runs at a time. Devices within an iteration run concurrently; each device's run is independent.
- Stop sends `pkill -f /data/local/tmp/speedtest` to each phone and terminates the local ADB child process, so a stuck transfer does not keep burning data.
- Charts are limited to the last 80 successful runs; the table shows up to 500 loaded rows and exports include the full history.

## License

MIT. See [LICENSE](LICENSE).
