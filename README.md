# NoxNode

![Python](https://img.shields.io/badge/Python-3.12%2B-10b981?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-WebSocket-0ea5e9?style=flat-square&logo=fastapi&logoColor=white)
![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20Cross--Platform-334155?style=flat-square)
![License](https://img.shields.io/badge/License-MIT-emerald?style=flat-square)

A lightweight remote device monitoring and file management dashboard built with **FastAPI**, **WebSockets**, and **ngrok**, paired with a standalone cross-platform Python device client.

---

## Features

- **Live Web Dashboard** — Real-time device status (`online` / `offline`), local & peer IP tracking, OS/CPU metadata, hard drive usage, latency ping, and persistent device history (`data/devices.json`).
- **Remote File Browser** — Browse drives and directories, upload files with live percentage progress, stream downloads, open/run target files, and delete files safely (folders are protected from deletion).
- **Chunked File Transfers** — Streams uploads and downloads in `1 MB` chunks to keep memory usage low and support large files without single-shot size limits.
- **Hybrid Random Check-In & On-Demand Live Session** — Clients avoid holding an idle 24/7 WebSocket open; instead they check in over HTTPS at randomized intervals (`10s–30s`), execute any queued tasks, and upgrade to a live WebSocket only when the dashboard is actively interacting.
- **Lifetime Auto-Reconnect & Network Detection** — Automatically recovers from DNS failures, SSL/TLS errors, server downtime (`HTTP 502/503/504`), and timeouts, waking up immediately when a local network interface change is detected.
- **Persistent Device Identity** — Generates and saves a stable `device_id` in `data/.device_id` (or `.device_id` when running standalone) so devices keep the same identity across restarts.

---

## Project Structure

| Path | Description |
| :--- | :--- |
| `main.py` | Thin server entrypoint (delegates to `app.main`) |
| `app/` | Modular FastAPI server package (`config.py`, `auth.py`, `models.py`, `registry.py`, `routes.py`, `tunnel.py`, `utils.py`, `main.py`) |
| `data/` | Runtime state directory (`devices.json`, `.server_auth.json`, `.device_id`) — gitignored |
| `start.bat` | Windows launcher that bootstraps `.venv`, installs `requirements.txt`, and starts `main.py` |
| `requirements.txt` | Python dependencies (`fastapi`, `uvicorn`, `websockets`, `pyngrok`) |
| `client.py` | Cross-platform standalone Python device client |
| `static/` | Web UI assets (`index.html`, `device.html`, `login.html`, `favicon.svg`) |
| `LICENSE` | MIT License |

---

## Quick Start

### 1. Clone & Install

```bash
git clone https://github.com/<your-username>/noxnode.git
cd noxnode
pip install -r requirements.txt
```

*(On Windows, you can skip manual `pip install` and just run `start.bat`, which creates `.venv` and installs dependencies automatically.)*

### 2. Start the Server (ngrok)

Make sure ngrok is authenticated on your machine (`ngrok config add-authtoken <your-token>`), then start the server (runs locally on port `8000` behind an ngrok HTTPS tunnel):

```powershell
# Windows launcher
start.bat

# Or directly with Python
python main.py
```

> `main.py` automatically generates a random dashboard password on first launch, saves it to `data/.server_auth.json`, and prints both the public ngrok URL and password in the terminal.

Open the printed `Dashboard: https://...ngrok-free.dev` URL in your browser and sign in.

### 3. Run a Device Client

Set `DEFAULT_SERVER_URL` in `client.py` to your printed ngrok URL, then run:

```bash
pip install websockets
python client.py
```

---

## Architecture Overview

1. **Idle Mode:** The client polls `POST /api/device/checkin` at randomized `10s–30s` intervals.
2. **Queued Commands:** If the dashboard sends a command while the client is sleeping, the server queues it and delivers it on the next check-in; the client executes it and reports back via `POST /api/device/task-result`.
3. **Live Mode:** When a user opens a device page or browses/transfers files, `connect_live` upgrades the client to `/ws/device` for real-time directory listing and `1 MB` chunked transfers. After `60s` of inactivity, the server sends `{"type": "sleep"}` and the client returns to randomized check-ins.

---

## Security Notes

- Never commit `data/`, `.server_auth.json`, `devices.json`, or `.device_id` to version control (all are excluded in `.gitignore`).
