from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

import asyncio
import base64
import ctypes
import json
import platform
import random
import re
import shutil
import socket
import ssl
import string
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse, urlunparse

import websockets

DEFAULT_SERVER_URL = ""  # Set your ngrok server URL here
MAX_TRANSFER_BYTES = 35 * 1024 * 1024
WS_MAX_SIZE = 50 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024  # 1 MB per chunk
MAX_OPEN_SESSIONS = 16
HEARTBEAT_SEC = 5.0
IP_POLL_SEC = 1.0
MAX_RETRY_SEC = 30.0
CHECKIN_MIN_SEC = 10.0
CHECKIN_MAX_SEC = 30.0
_BASE_DIR = Path(__file__).resolve().parent
_DATA_DIR = _BASE_DIR / "data"
DEVICE_ID_FILE = (_DATA_DIR / ".device_id") if _DATA_DIR.is_dir() else (_BASE_DIR / ".device_id")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_VALID_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def get_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def get_or_create_device_id(id_file: Path = DEVICE_ID_FILE) -> str:
    if id_file.exists():
        try:
            saved = id_file.read_text(encoding="utf-8").strip()
            if _VALID_ID_RE.fullmatch(saved):
                return saved
        except OSError:
            pass

    host = _SAFE_ID_RE.sub("-", socket.gethostname().lower()).strip("-") or "device"
    device_id = f"{host[:100]}-{uuid.uuid4().hex[:12]}"
    try:
        id_file.write_text(device_id, encoding="utf-8")
    except OSError:
        pass
    return device_id


def normalize_ws_url(raw_url: str) -> str:
    url = raw_url.strip()
    if not url:
        raise ValueError("Server URL cannot be empty.")

    if "://" not in url:
        scheme = "ws" if url.startswith(("localhost", "127.0.0.1")) else "wss"
        url = f"{scheme}://{url}"

    parsed = urlparse(url)
    if not parsed.netloc:
        raise ValueError("Invalid server URL: missing host.")

    scheme = parsed.scheme.lower()
    if scheme == "http":
        ws_scheme = "ws"
    elif scheme == "https":
        ws_scheme = "wss"
    elif scheme in ("ws", "wss"):
        ws_scheme = scheme
    else:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme}")

    path = parsed.path.rstrip("/")
    if not path or path == "/":
        path = "/ws/device"
    elif not path.endswith("/ws/device"):
        path = f"{path}/ws/device"

    return urlunparse((ws_scheme, parsed.netloc, path, "", "", ""))


def _windows_drive_roots() -> list[str]:
    try:
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        if bitmask:
            return [f"{letter}:\\" for i, letter in enumerate(string.ascii_uppercase) if bitmask & (1 << i)]
    except Exception:
        pass
    return [f"{letter}:\\" for letter in string.ascii_uppercase if os.path.exists(f"{letter}:\\")]


def get_hard_drives() -> list[dict[str, Any]]:
    drives: list[dict[str, Any]] = []
    if platform.system() == "Windows":
        candidates = _windows_drive_roots()
    else:
        candidates = ["/"]

    for path in candidates:
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        if usage.total <= 0:
            continue
        drives.append(
            {
                "drive": path.rstrip("\\") if platform.system() == "Windows" else path,
                "total_gb": round(usage.total / (1024 ** 3), 1),
                "used_gb": round(usage.used / (1024 ** 3), 1),
                "free_gb": round(usage.free / (1024 ** 3), 1),
                "percent": round((usage.used / usage.total) * 100, 1),
            }
        )
    return drives


def _normalize_path(raw_path: str) -> str:
    path = (raw_path or "").strip()
    if platform.system() == "Windows" and len(path) == 2 and path[1] == ":":
        path = f"{path}\\"
    if not path:
        path = "C:\\" if platform.system() == "Windows" else "/"
    return os.path.abspath(path)


def list_directory(raw_path: str) -> dict[str, Any]:
    resolved = _normalize_path(raw_path)
    if platform.system() == "Windows":
        drive, tail = os.path.splitdrive(resolved)
        stripped_tail = tail.rstrip("\\/")
        if not stripped_tail:
            parent = None
        else:
            parent = os.path.dirname(resolved.rstrip("\\/"))
            if parent and len(parent) == 2 and parent[1] == ":":
                parent = f"{parent}\\"
            elif drive and not parent:
                parent = f"{drive}\\"
    else:
        parent = os.path.dirname(resolved.rstrip("/")) or "/"
    if resolved == parent:
        parent = None

    entries: list[dict[str, Any]] = []
    try:
        with os.scandir(resolved) as it:
            for entry in it:
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    size = 0 if is_dir else entry.stat(follow_symlinks=False).st_size
                    entries.append(
                        {
                            "name": entry.name,
                            "path": entry.path,
                            "is_dir": is_dir,
                            "size": size,
                        }
                    )
                except OSError:
                    continue
    except OSError as exc:
        return {"path": resolved, "parent": parent, "entries": [], "error": str(exc)}

    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    return {"path": resolved, "parent": parent, "entries": entries, "error": None}


def _validate_upload_target(dir_path: str, filename: str) -> tuple[str, str] | dict[str, Any]:
    raw_name = (filename or "").strip()
    if not raw_name or "/" in raw_name or "\\" in raw_name or "\x00" in raw_name or raw_name in (".", ".."):
        return {"ok": False, "error": "Invalid filename"}
    target_dir = _normalize_path(dir_path)
    if not os.path.isdir(target_dir):
        return {"ok": False, "error": f"Directory not found: {target_dir}"}
    return target_dir, os.path.join(target_dir, raw_name)


def save_uploaded_file(dir_path: str, filename: str, content_b64: str) -> dict[str, Any]:
    validated = _validate_upload_target(dir_path, filename)
    if isinstance(validated, dict):
        return validated
    _, dest = validated
    tmp_path = f"{dest}.{uuid.uuid4().hex[:8]}.part"
    try:
        data = base64.b64decode(content_b64, validate=True)
        if len(data) > MAX_TRANSFER_BYTES:
            return {"ok": False, "error": "File exceeds 35 MB single-shot upload limit"}
        with open(tmp_path, "wb") as f:
            f.write(data)
        os.replace(tmp_path, dest)
        return {"ok": True, "path": dest, "size": len(data)}
    except Exception as exc:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        return {"ok": False, "error": str(exc)}


def delete_target_path(raw_path: str) -> dict[str, Any]:
    if not (raw_path or "").strip():
        return {"ok": False, "error": "Path cannot be empty"}
    resolved = _normalize_path(raw_path)
    if not os.path.lexists(resolved):
        return {"ok": False, "error": f"Path not found: {resolved}"}
    if os.path.isdir(resolved):
        return {"ok": False, "error": "Deleting folders is not allowed; only files can be deleted"}
    try:
        os.remove(resolved)
        return {"ok": True, "path": resolved}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def open_target_path(raw_path: str) -> dict[str, Any]:
    if not (raw_path or "").strip():
        return {"ok": False, "error": "Path cannot be empty"}
    resolved = _normalize_path(raw_path)
    if not os.path.exists(resolved):
        return {"ok": False, "error": f"Path not found: {resolved}"}
    try:
        system = platform.system()
        if system == "Windows":
            os.startfile(resolved)
        else:
            cmd = "open" if system == "Darwin" else "xdg-open"
            subprocess.Popen(
                [cmd, resolved],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        return {"ok": True, "path": resolved}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def read_file_b64(raw_path: str, max_bytes: int = MAX_TRANSFER_BYTES) -> dict[str, Any]:
    if not (raw_path or "").strip():
        return {"ok": False, "error": "Path cannot be empty"}
    resolved = _normalize_path(raw_path)
    if not os.path.isfile(resolved):
        return {"ok": False, "error": f"File not found: {resolved}"}
    try:
        if os.path.getsize(resolved) > max_bytes:
            return {"ok": False, "error": "File is too large for single-shot download"}
        with open(resolved, "rb") as f:
            data = f.read()
        return {
            "ok": True,
            "filename": os.path.basename(resolved),
            "content_b64": base64.b64encode(data).decode("ascii"),
        }
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


class ChunkSessionManager:
    """Streams large file uploads and downloads in small RAM-friendly chunks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.uploads: dict[str, dict[str, Any]] = {}
        self.downloads: dict[str, dict[str, Any]] = {}

    def upload_start(self, dir_path: str, filename: str) -> dict[str, Any]:
        validated = _validate_upload_target(dir_path, filename)
        if isinstance(validated, dict):
            return validated
        _, dest = validated
        with self._lock:
            if len(self.uploads) >= MAX_OPEN_SESSIONS:
                return {"ok": False, "error": "Too many active upload sessions"}
            upload_id = uuid.uuid4().hex
            tmp_path = f"{dest}.{upload_id[:8]}.part"
            try:
                fh = open(tmp_path, "wb")
            except OSError as exc:
                return {"ok": False, "error": str(exc)}
            self.uploads[upload_id] = {"fh": fh, "tmp_path": tmp_path, "dest": dest, "size": 0}
            return {"ok": True, "upload_id": upload_id}

    def upload_chunk(self, upload_id: str, chunk_b64: str) -> dict[str, Any]:
        with self._lock:
            sess = self.uploads.get(upload_id)
            if not sess:
                return {"ok": False, "error": "Upload session not found"}
            try:
                data = base64.b64decode(chunk_b64, validate=True)
                sess["fh"].write(data)
                sess["size"] += len(data)
                return {"ok": True, "size": sess["size"]}
            except Exception as exc:
                self._upload_abort_locked(upload_id)
                return {"ok": False, "error": str(exc)}

    def upload_finish(self, upload_id: str) -> dict[str, Any]:
        with self._lock:
            sess = self.uploads.pop(upload_id, None)
            if not sess:
                return {"ok": False, "error": "Upload session not found"}
            try:
                sess["fh"].close()
                os.replace(sess["tmp_path"], sess["dest"])
                return {"ok": True, "path": sess["dest"], "size": sess["size"]}
            except OSError as exc:
                try:
                    if os.path.exists(sess["tmp_path"]):
                        os.remove(sess["tmp_path"])
                except OSError:
                    pass
                return {"ok": False, "error": str(exc)}

    def _upload_abort_locked(self, upload_id: str) -> dict[str, Any]:
        sess = self.uploads.pop(upload_id, None)
        if not sess:
            return {"ok": True}
        try:
            sess["fh"].close()
        except OSError:
            pass
        try:
            if os.path.exists(sess["tmp_path"]):
                os.remove(sess["tmp_path"])
        except OSError:
            pass
        return {"ok": True}

    def upload_abort(self, upload_id: str) -> dict[str, Any]:
        with self._lock:
            return self._upload_abort_locked(upload_id)

    def download_start(self, raw_path: str) -> dict[str, Any]:
        if not (raw_path or "").strip():
            return {"ok": False, "error": "Path cannot be empty"}
        resolved = _normalize_path(raw_path)
        if not os.path.isfile(resolved):
            return {"ok": False, "error": f"File not found: {resolved}"}
        with self._lock:
            if len(self.downloads) >= MAX_OPEN_SESSIONS:
                return {"ok": False, "error": "Too many active download sessions"}
            try:
                size = os.path.getsize(resolved)
                fh = open(resolved, "rb")
            except OSError as exc:
                return {"ok": False, "error": str(exc)}
            download_id = uuid.uuid4().hex
            self.downloads[download_id] = {"fh": fh, "path": resolved, "size": size}
            return {
                "ok": True,
                "download_id": download_id,
                "filename": os.path.basename(resolved),
                "size": size,
            }

    def download_chunk(self, download_id: str, size: int = CHUNK_SIZE) -> dict[str, Any]:
        with self._lock:
            sess = self.downloads.get(download_id)
            if not sess:
                return {"ok": False, "error": "Download session not found"}
            chunk_bytes = max(1024, min(int(size or CHUNK_SIZE), 4 * 1024 * 1024))
            try:
                data = sess["fh"].read(chunk_bytes)
                eof = len(data) < chunk_bytes
                if eof:
                    self._download_close_locked(download_id)
                return {
                    "ok": True,
                    "chunk_b64": base64.b64encode(data).decode("ascii"),
                    "eof": eof,
                }
            except OSError as exc:
                self._download_close_locked(download_id)
                return {"ok": False, "error": str(exc)}

    def _download_close_locked(self, download_id: str) -> dict[str, Any]:
        sess = self.downloads.pop(download_id, None)
        if sess:
            try:
                sess["fh"].close()
            except OSError:
                pass
        return {"ok": True}

    def download_close(self, download_id: str) -> dict[str, Any]:
        with self._lock:
            return self._download_close_locked(download_id)

    def close_all(self) -> None:
        with self._lock:
            for uid in list(self.uploads):
                self._upload_abort_locked(uid)
            for did in list(self.downloads):
                self._download_close_locked(did)


def _build_op_handlers(chunks: ChunkSessionManager) -> dict[str, Callable[[dict[str, Any]], dict[str, Any]]]:
    return {
        "upload_file": lambda msg: save_uploaded_file(
            str(msg.get("dir_path") or ""),
            str(msg.get("filename") or ""),
            str(msg.get("content_b64") or ""),
        ),
        "upload_start": lambda msg: chunks.upload_start(
            str(msg.get("dir_path") or ""),
            str(msg.get("filename") or ""),
        ),
        "upload_chunk": lambda msg: chunks.upload_chunk(
            str(msg.get("upload_id") or ""),
            str(msg.get("chunk_b64") or ""),
        ),
        "upload_finish": lambda msg: chunks.upload_finish(str(msg.get("upload_id") or "")),
        "upload_abort": lambda msg: chunks.upload_abort(str(msg.get("upload_id") or "")),
        "download_file": lambda msg: read_file_b64(str(msg.get("path") or "")),
        "download_start": lambda msg: chunks.download_start(str(msg.get("path") or "")),
        "download_chunk": lambda msg: chunks.download_chunk(
            str(msg.get("download_id") or ""),
            int(msg.get("size") or CHUNK_SIZE),
        ),
        "download_close": lambda msg: chunks.download_close(str(msg.get("download_id") or "")),
        "delete_path": lambda msg: delete_target_path(str(msg.get("path") or "")),
        "open_file": lambda msg: open_target_path(str(msg.get("path") or "")),
    }


def build_device_payload(device_id: str, name: str) -> dict[str, Any]:
    return {
        "type": "register",
        "device_id": device_id,
        "name": name,
        "os": f"{platform.system()} {platform.release()}",
        "arch": platform.machine(),
        "python_version": platform.python_version(),
        "local_ip": get_local_ip(),
        "metadata": {
            "cpu_count": os.cpu_count(),
            "hostname": socket.gethostname(),
            "drives": get_hard_drives(),
        },
    }


def _classify_error(exc: Exception) -> str:
    if isinstance(exc, socket.gaierror):
        return f"DNS error ({exc})"
    if isinstance(exc, ssl.SSLError):
        return f"SSL/TLS error ({exc})"
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (502, 503, 504, 404):
            return f"Server offline (HTTP {exc.code})"
        return f"Server error (HTTP {exc.code})"
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return f"Connection timeout ({exc})"
    msg = str(exc)
    if "HTTP 502" in msg or "HTTP 503" in msg or "HTTP 404" in msg or "refused" in msg.lower():
        return f"Server offline ({exc})"
    return f"Connection lost ({exc})"


def _derive_http_base(ws_url: str) -> str:
    parsed = urlparse(ws_url)
    http_scheme = "https" if parsed.scheme == "wss" else "http"
    path = parsed.path[:-len("/ws/device")] if parsed.path.endswith("/ws/device") else parsed.path.rstrip("/")
    return urlunparse((http_scheme, parsed.netloc, path, "", "", ""))


def _post_json_sync(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    headers = {
        "Content-Type": "application/json",
        "ngrok-skip-browser-warning": "true",
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    ctx = ssl.create_default_context() if url.startswith("https://") else None
    with urllib.request.urlopen(req, timeout=15.0, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _execute_task_sync(
    msg: dict[str, Any],
    op_handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]],
) -> dict[str, Any] | None:
    mtype = msg.get("type")
    if mtype == "ping":
        return {"type": "pong", "sent_at": msg.get("sent_at")}
    if mtype == "list_dir":
        listing = list_directory(str(msg.get("path") or ""))
        return {
            "type": "dir_list",
            "request_id": msg.get("request_id"),
            **listing,
        }
    if mtype in op_handlers:
        try:
            result = op_handlers[mtype](msg)
        except Exception as exc:
            result = {"ok": False, "error": str(exc)}
        return {
            "type": "file_op_result",
            "request_id": msg.get("request_id"),
            **result,
        }
    return None


async def _wait_for_retry(delay_sec: float, prev_ip: str) -> bool:
    """Sleep up to delay_sec, returning True early if a live network interface returns."""
    seen_ip = prev_ip
    elapsed = 0.0
    while elapsed < delay_sec:
        step = min(IP_POLL_SEC, delay_sec - elapsed)
        await asyncio.sleep(step)
        elapsed += step
        now_ip = await asyncio.to_thread(get_local_ip)
        if now_ip == "127.0.0.1":
            seen_ip = "127.0.0.1"
        elif now_ip != seen_ip:
            print(f"[client] Network detected ({now_ip}), reconnecting immediately...")
            return True
    return False


async def _run_live_ws_session(
    ws_url: str,
    origin: str,
    headers: dict[str, str],
    device_id: str,
    name: str,
    heartbeat_sec: float,
    chunks: ChunkSessionManager,
    op_handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]],
) -> str:
    """Run an on-demand live WebSocket session until the server sends sleep or disconnects."""
    print(f"[client] Opening live session on {ws_url} as '{name}' ({device_id})...")
    async with websockets.connect(
        ws_url,
        origin=origin,
        additional_headers=headers,
        open_timeout=10,
        ping_interval=10,
        ping_timeout=10,
        close_timeout=5,
        max_size=WS_MAX_SIZE,
    ) as ws:
        reg_payload = await asyncio.to_thread(build_device_payload, device_id, name)
        await asyncio.wait_for(ws.send(json.dumps(reg_payload)), timeout=10.0)

        async def heartbeat_loop() -> None:
            last_ip = str(reg_payload.get("local_ip") or "")
            elapsed = 0.0
            try:
                while True:
                    await asyncio.sleep(IP_POLL_SEC)
                    elapsed += IP_POLL_SEC
                    current_ip = await asyncio.to_thread(get_local_ip)
                    ip_changed = current_ip != last_ip
                    if not ip_changed and elapsed < heartbeat_sec:
                        continue

                    if ip_changed:
                        print(f"[client] Network changed: {last_ip} -> {current_ip}")
                        last_ip = current_ip
                    elapsed = 0.0

                    drives = await asyncio.to_thread(get_hard_drives)
                    await asyncio.wait_for(
                        ws.send(
                            json.dumps(
                                {
                                    "type": "heartbeat",
                                    "metadata": {
                                        "local_ip": current_ip,
                                        "cpu_count": os.cpu_count(),
                                        "drives": drives,
                                    },
                                }
                            )
                        ),
                        timeout=10.0,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                try:
                    await ws.close()
                except Exception:
                    pass

        hb_task = asyncio.create_task(heartbeat_loop())
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")
                if mtype == "registered":
                    print("[client] Live session active on dashboard.")
                elif mtype == "sleep":
                    print("[client] No pending commands; returning to random check-in sleep.")
                    return "sleep"
                elif mtype == "error":
                    print(f"[client] Server error: {msg.get('message')}", file=sys.stderr)
                else:
                    reply = await asyncio.to_thread(_execute_task_sync, msg, op_handlers)
                    if reply is not None:
                        await asyncio.wait_for(ws.send(json.dumps(reply)), timeout=15.0)
        finally:
            hb_task.cancel()
            try:
                await hb_task
            except (asyncio.CancelledError, Exception):
                pass
            chunks.close_all()
    return "closed"


async def run_client(
    ws_url: str,
    device_id: str,
    name: str,
    heartbeat_sec: float,
) -> None:
    parsed = urlparse(ws_url)
    origin_scheme = "https" if parsed.scheme == "wss" else "http"
    origin = f"{origin_scheme}://{parsed.netloc}"
    http_base = _derive_http_base(ws_url)
    checkin_url = f"{http_base}/api/device/checkin"
    result_url = f"{http_base}/api/device/task-result"
    headers = {"ngrok-skip-browser-warning": "true"}
    backoff = 2.0

    while True:
        chunks = ChunkSessionManager()
        op_handlers = _build_op_handlers(chunks)
        last_known_ip = "127.0.0.1"
        try:
            last_known_ip = await asyncio.to_thread(get_local_ip)
            checkin_payload = await asyncio.to_thread(build_device_payload, device_id, name)
            last_known_ip = str(checkin_payload.get("local_ip") or last_known_ip)
            resp = await asyncio.to_thread(_post_json_sync, checkin_url, checkin_payload)
            backoff = 2.0

            tasks = resp.get("tasks") or []
            for task in tasks:
                if not isinstance(task, dict):
                    continue
                try:
                    reply = await asyncio.to_thread(_execute_task_sync, task, op_handlers)
                    if reply is not None:
                        result_payload = {"device_id": device_id, **reply}
                        await asyncio.to_thread(_post_json_sync, result_url, result_payload)
                except Exception as task_exc:
                    print(f"[client] Task error ({task.get('type')}): {task_exc}")

            if resp.get("connect_live"):
                await _run_live_ws_session(
                    ws_url,
                    origin,
                    headers,
                    device_id,
                    name,
                    heartbeat_sec,
                    chunks,
                    op_handlers,
                )

            wait_sec = random.uniform(CHECKIN_MIN_SEC, CHECKIN_MAX_SEC)
            if tasks:
                print(f"[client] Executed {len(tasks)} queued task(s). Next random check-in in {wait_sec:.0f}s...")
            else:
                print(f"[client] No server messages. Next random check-in in {wait_sec:.0f}s...")
            await _wait_for_retry(wait_sec, last_known_ip)

        except asyncio.CancelledError:
            chunks.close_all()
            raise
        except Exception as exc:
            chunks.close_all()
            print(f"[client] {_classify_error(exc)}. Retrying in {backoff:.0f}s...")
            woke_early = await _wait_for_retry(backoff, last_known_ip)
            backoff = 2.0 if woke_early else min(backoff * 1.5, MAX_RETRY_SEC)


def main() -> None:
    if not DEFAULT_SERVER_URL.strip():
        print("[error] Please set DEFAULT_SERVER_URL in client.py to your ngrok server URL.")
        raise SystemExit(1)

    ws_url = normalize_ws_url(DEFAULT_SERVER_URL)
    device_id = get_or_create_device_id()
    name = socket.gethostname()

    while True:
        try:
            asyncio.run(run_client(ws_url, device_id, name, HEARTBEAT_SEC))
        except KeyboardInterrupt:
            print("\n[client] Disconnected.")
            break
        except Exception as exc:
            print(f"[client] Unexpected loop error ({exc}). Restarting in 2s...")
            time.sleep(2.0)


if __name__ == "__main__":
    main()
