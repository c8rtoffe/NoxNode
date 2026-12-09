from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import HTTPException, WebSocket

from app.config import (
    CHECKIN_STALE_SEC,
    DEVICE_ID_RE,
    DEVICES_FILE,
    LIVE_SESSION_IDLE_SEC,
    LIVE_WAKE_WAIT_SEC,
    MAX_DEVICES,
    MAX_METADATA_BYTES,
    MAX_QUEUED_TASKS,
)
from app.models import DeviceInfo
from app.utils import restrict_file_permissions, sanitize_text, utc_now_iso


class DeviceRegistry:
    """Tracks connected and recently disconnected devices and notifies dashboards."""

    def __init__(self, storage_path: Path = DEVICES_FILE) -> None:
        self.storage_path = storage_path
        self.devices: dict[str, DeviceInfo] = {}
        self.device_sockets: dict[str, WebSocket] = {}
        self.dashboard_sockets: set[WebSocket] = set()
        self.pending_requests: dict[str, tuple[str, asyncio.Future[dict[str, Any]]]] = {}
        self.queued_tasks: dict[str, list[dict[str, Any]]] = {}
        self.last_checkin: dict[str, float] = {}
        self.live_until: dict[str, float] = {}
        self.sleep_sockets: set[WebSocket] = set()
        self.device_live_events: dict[str, asyncio.Event] = {}
        self.server_started_at: float = time.time()
        self._last_hb_save: float = 0.0
        self._lock = asyncio.Lock()
        self._load()

    def _load(self) -> None:
        if not self.storage_path.exists():
            return
        try:
            raw = json.loads(self.storage_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, list):
            return
        for item in raw[:MAX_DEVICES]:
            if not isinstance(item, dict):
                continue
            did = str(item.get("device_id") or "").strip()
            if not DEVICE_ID_RE.fullmatch(did):
                continue
            raw_ping = item.get("last_ping_ms")
            try:
                last_ping = float(raw_ping) if raw_ping is not None else None
            except (TypeError, ValueError):
                last_ping = None
            self.devices[did] = DeviceInfo(
                device_id=did,
                name=sanitize_text(item.get("name"), "Unknown Device"),
                os_name=sanitize_text(item.get("os_name"), "Unknown OS"),
                arch=sanitize_text(item.get("arch"), "Unknown", 64),
                python_version=sanitize_text(item.get("python_version"), "", 32),
                local_ip=sanitize_text(item.get("local_ip"), "unknown", 64),
                remote_ip=sanitize_text(item.get("remote_ip"), "unknown", 64),
                status="offline",
                connected_at=sanitize_text(item.get("connected_at"), utc_now_iso(), 64),
                last_seen=sanitize_text(item.get("last_seen"), utc_now_iso(), 64),
                last_ping_ms=last_ping,
                metadata=dict(item.get("metadata") or {}) if isinstance(item.get("metadata"), dict) else {},
            )

    def _save(self) -> None:
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            data = [asdict(d) for d in self.devices.values()]
            tmp_path = self.storage_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp_path, self.storage_path)
            restrict_file_permissions(self.storage_path)
        except OSError as exc:
            print(f"[warn] Failed to save {self.storage_path.name}: {exc}")

    def _fail_device_requests(self, device_id: str, reason: str) -> None:
        for _, (owner_id, fut) in list(self.pending_requests.items()):
            if owner_id == device_id and not fut.done():
                fut.set_exception(ConnectionError(reason))

    def _sanitize_metadata(self, raw_meta: Any) -> dict[str, Any]:
        if not isinstance(raw_meta, dict):
            return {}
        try:
            encoded = json.dumps(raw_meta)
        except (TypeError, ValueError):
            return {}
        if len(encoded) > MAX_METADATA_BYTES:
            return {}
        return dict(raw_meta)

    def snapshot(self) -> dict[str, Any]:
        devices_values = list(self.devices.values())
        devices_list = sorted(
            (asdict(d) for d in devices_values),
            key=lambda d: (d["status"] != "online", d["name"].lower(), d["device_id"]),
        )
        online_count = sum(1 for d in devices_values if d.status == "online")
        return {
            "type": "snapshot",
            "server_uptime_sec": int(time.time() - self.server_started_at),
            "total": len(devices_values),
            "online": online_count,
            "offline": len(devices_values) - online_count,
            "devices": devices_list,
        }

    async def broadcast_dashboard(self) -> None:
        if not self.dashboard_sockets:
            return
        payload = json.dumps(self.snapshot())
        sockets = list(self.dashboard_sockets)

        async def _send_one(ws: WebSocket) -> WebSocket | None:
            try:
                await asyncio.wait_for(ws.send_text(payload), timeout=5.0)
                return None
            except Exception:
                return ws

        results = await asyncio.gather(*(_send_one(ws) for ws in sockets))
        for ws in results:
            if ws is not None:
                self.dashboard_sockets.discard(ws)

    async def register_device(
        self,
        ws: WebSocket,
        info: dict[str, Any],
        remote_ip: str,
    ) -> str:
        raw_id = str(info.get("device_id") or "").strip()
        if not raw_id:
            raw_id = f"device-{uuid.uuid4().hex[:12]}"
        if not DEVICE_ID_RE.fullmatch(raw_id):
            raise ValueError("Invalid device_id")

        now = utc_now_iso()
        metadata = self._sanitize_metadata(info.get("metadata"))
        old_ws: WebSocket | None = None

        async with self._lock:
            if raw_id not in self.devices and len(self.devices) >= MAX_DEVICES:
                raise ValueError("Maximum device limit reached")
            existing = self.devices.get(raw_id)
            prev_ws = self.device_sockets.get(raw_id)
            if prev_ws is not None and prev_ws is not ws:
                old_ws = prev_ws
            connected_at = existing.connected_at if existing and existing.status == "online" else now
            self.devices[raw_id] = DeviceInfo(
                device_id=raw_id,
                name=sanitize_text(info.get("name"), "Unknown Device"),
                os_name=sanitize_text(info.get("os"), "Unknown OS"),
                arch=sanitize_text(info.get("arch"), "Unknown", 64),
                python_version=sanitize_text(info.get("python_version"), "", 32),
                local_ip=sanitize_text(info.get("local_ip"), "unknown", 64),
                remote_ip=remote_ip,
                status="online",
                connected_at=connected_at,
                last_seen=now,
                last_ping_ms=existing.last_ping_ms if existing else None,
                metadata=metadata,
            )
            self.device_sockets[raw_id] = ws
            self.last_checkin[raw_id] = time.monotonic()
            self.live_until[raw_id] = max(
                self.live_until.get(raw_id, 0.0),
                time.monotonic() + LIVE_SESSION_IDLE_SEC,
            )
            ev = self.device_live_events.setdefault(raw_id, asyncio.Event())
            ev.set()
            self._save()

        if old_ws is not None:
            try:
                await old_ws.close(code=1000)
            except Exception:
                pass

        await self.broadcast_dashboard()
        return raw_id

    async def update_heartbeat(
        self,
        device_id: str,
        metadata: dict[str, Any] | None = None,
        ping_ms: float | None = None,
    ) -> None:
        clean_meta = self._sanitize_metadata(metadata) if metadata is not None else None
        async with self._lock:
            device = self.devices.get(device_id)
            if not device:
                return
            changed = device.status != "online"
            device.status = "online"
            device.last_seen = utc_now_iso()
            if clean_meta:
                raw_local_ip = clean_meta.pop("local_ip", None)
                if raw_local_ip:
                    new_ip = sanitize_text(raw_local_ip, device.local_ip, 64)
                    if new_ip != device.local_ip:
                        device.local_ip = new_ip
                        changed = True
                for k, v in clean_meta.items():
                    if device.metadata.get(k) != v:
                        device.metadata[k] = v
                        changed = True
            if ping_ms is not None:
                rounded = round(ping_ms, 1)
                if device.last_ping_ms != rounded:
                    device.last_ping_ms = rounded
                    changed = True
            now_mono = time.monotonic()
            self.last_checkin[device_id] = now_mono
            if changed or (now_mono - self._last_hb_save) >= 30.0:
                self._save()
                self._last_hb_save = now_mono
        await self.broadcast_dashboard()

    async def mark_offline(self, device_id: str, ws: WebSocket, keep_checkin_online: bool = False) -> None:
        went_offline = False
        async with self._lock:
            is_sleep = ws in self.sleep_sockets
            self.sleep_sockets.discard(ws)
            current_ws = self.device_sockets.get(device_id)
            if current_ws is ws:
                self.device_sockets.pop(device_id, None)
                ev = self.device_live_events.get(device_id)
                if ev:
                    ev.clear()
                if is_sleep or keep_checkin_online:
                    self.last_checkin[device_id] = time.monotonic()
                    if device_id in self.devices:
                        self.devices[device_id].last_seen = utc_now_iso()
                        self._save()
                else:
                    if device_id in self.devices:
                        self.devices[device_id].status = "offline"
                        self.devices[device_id].last_seen = utc_now_iso()
                        self._save()
                    self.queued_tasks.pop(device_id, None)
                    self._fail_device_requests(device_id, "Device disconnected")
                    went_offline = True
        if went_offline:
            await self.broadcast_dashboard()

    async def checkin_device(
        self,
        info: dict[str, Any],
        remote_ip: str,
    ) -> tuple[str, list[dict[str, Any]], bool]:
        raw_id = str(info.get("device_id") or "").strip()
        if not raw_id:
            raw_id = f"device-{uuid.uuid4().hex[:12]}"
        if not DEVICE_ID_RE.fullmatch(raw_id):
            raise ValueError("Invalid device_id")

        now = utc_now_iso()
        now_mono = time.monotonic()
        metadata = self._sanitize_metadata(info.get("metadata"))
        changed = False

        async with self._lock:
            if raw_id not in self.devices and len(self.devices) >= MAX_DEVICES:
                raise ValueError("Maximum device limit reached")
            existing = self.devices.get(raw_id)
            new_name = sanitize_text(info.get("name"), "Unknown Device")
            new_os = sanitize_text(info.get("os"), "Unknown OS")
            new_arch = sanitize_text(info.get("arch"), "Unknown", 64)
            new_py = sanitize_text(info.get("python_version"), "", 32)
            new_local_ip = sanitize_text(info.get("local_ip"), "unknown", 64)
            if existing is None:
                self.devices[raw_id] = DeviceInfo(
                    device_id=raw_id,
                    name=new_name,
                    os_name=new_os,
                    arch=new_arch,
                    python_version=new_py,
                    local_ip=new_local_ip,
                    remote_ip=remote_ip,
                    status="online",
                    connected_at=now,
                    last_seen=now,
                    last_ping_ms=None,
                    metadata=metadata,
                )
                changed = True
            else:
                if existing.status != "online":
                    existing.status = "online"
                    existing.connected_at = now
                    changed = True
                if existing.name != new_name:
                    existing.name = new_name
                    changed = True
                if existing.os_name != new_os:
                    existing.os_name = new_os
                    changed = True
                if existing.arch != new_arch:
                    existing.arch = new_arch
                    changed = True
                if existing.python_version != new_py:
                    existing.python_version = new_py
                    changed = True
                if existing.local_ip != new_local_ip:
                    existing.local_ip = new_local_ip
                    changed = True
                if existing.remote_ip != remote_ip:
                    existing.remote_ip = remote_ip
                    changed = True
                for k, v in metadata.items():
                    if existing.metadata.get(k) != v:
                        existing.metadata[k] = v
                        changed = True
                existing.last_seen = now

            self.last_checkin[raw_id] = now_mono
            if changed or (now_mono - self._last_hb_save) >= 30.0:
                self._save()
                self._last_hb_save = now_mono

            tasks = self.queued_tasks.pop(raw_id, [])
            connect_live = (
                now_mono < self.live_until.get(raw_id, 0.0)
                and raw_id not in self.device_sockets
            )

        if changed:
            await self.broadcast_dashboard()
        return raw_id, tasks, connect_live

    def request_live_session(self, device_id: str, ttl_sec: float = LIVE_SESSION_IDLE_SEC) -> None:
        self.live_until[device_id] = max(self.live_until.get(device_id, 0.0), time.monotonic() + ttl_sec)

    def is_live_requested(self, device_id: str) -> bool:
        return time.monotonic() < self.live_until.get(device_id, 0.0)

    def has_pending_requests(self, device_id: str) -> bool:
        return any(owner_id == device_id for owner_id, _ in self.pending_requests.values())

    async def reap_stale_devices(self) -> None:
        now_mono = time.monotonic()
        stale_ids: list[str] = []
        async with self._lock:
            for did, dev in self.devices.items():
                if dev.status != "online" or did in self.device_sockets:
                    continue
                last = self.last_checkin.get(did, 0.0)
                if (now_mono - last) > CHECKIN_STALE_SEC:
                    dev.status = "offline"
                    self.queued_tasks.pop(did, None)
                    stale_ids.append(did)
            if stale_ids:
                self._save()
        if stale_ids:
            for did in stale_ids:
                self._fail_device_requests(did, "Device check-in timed out")
            await self.broadcast_dashboard()

    async def ping_device(self, device_id: str) -> bool:
        self.request_live_session(device_id)
        ws = self.device_sockets.get(device_id)
        if ws:
            try:
                await ws.send_text(json.dumps({"type": "ping", "sent_at": time.time()}))
                return True
            except Exception:
                await self.mark_offline(device_id, ws)
                return False
        dev = self.devices.get(device_id)
        if not dev or dev.status != "online":
            return False
        queue = self.queued_tasks.setdefault(device_id, [])
        if len(queue) < MAX_QUEUED_TASKS:
            queue.append({"type": "ping", "sent_at": time.time(), "request_id": uuid.uuid4().hex})
        return True

    async def delete_device(self, device_id: str) -> bool:
        async with self._lock:
            ws = self.device_sockets.pop(device_id, None)
            self.queued_tasks.pop(device_id, None)
            self.live_until.pop(device_id, None)
            self.last_checkin.pop(device_id, None)
            self.device_live_events.pop(device_id, None)
            removed = self.devices.pop(device_id, None) is not None
            if removed:
                self._save()
            self._fail_device_requests(device_id, "Device deleted")
        if ws is not None:
            try:
                await ws.close(code=1000)
            except Exception:
                pass
        if removed:
            await self.broadcast_dashboard()
        return removed

    async def send_device_request(
        self,
        device_id: str,
        payload: dict[str, Any],
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        self.request_live_session(device_id)
        ws = self.device_sockets.get(device_id)
        req_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()

        if not ws:
            dev = self.devices.get(device_id)
            if not dev or dev.status != "online":
                raise HTTPException(status_code=404, detail="Device is not connected")

            msg_type = payload.get("type")
            wait_sec = max(timeout, LIVE_WAKE_WAIT_SEC)
            if msg_type in ("list_dir", "open_file", "delete_path", "upload_file", "download_file"):
                queue = self.queued_tasks.setdefault(device_id, [])
                if len(queue) >= MAX_QUEUED_TASKS:
                    raise HTTPException(status_code=429, detail="Device task queue is full")
                self.pending_requests[req_id] = (device_id, fut)
                queue.append({**payload, "request_id": req_id})
                try:
                    return await asyncio.wait_for(fut, timeout=wait_sec)
                except asyncio.TimeoutError as exc:
                    raise HTTPException(status_code=504, detail="Device check-in timed out") from exc
                except ConnectionError as exc:
                    raise HTTPException(status_code=502, detail=str(exc)) from exc
                finally:
                    self.pending_requests.pop(req_id, None)
                    q = self.queued_tasks.get(device_id)
                    if q:
                        self.queued_tasks[device_id] = [t for t in q if t.get("request_id") != req_id]
            else:
                ev = self.device_live_events.setdefault(device_id, asyncio.Event())
                try:
                    await asyncio.wait_for(ev.wait(), timeout=wait_sec)
                except asyncio.TimeoutError as exc:
                    raise HTTPException(status_code=504, detail="Device did not wake up in time") from exc
                ws = self.device_sockets.get(device_id)
                if not ws:
                    raise HTTPException(status_code=404, detail="Device is not connected")
                fut = loop.create_future()

        self.pending_requests[req_id] = (device_id, fut)
        try:
            try:
                await ws.send_text(json.dumps({**payload, "request_id": req_id}))
            except Exception as exc:
                await self.mark_offline(device_id, ws)
                raise HTTPException(status_code=502, detail="Failed to communicate with device") from exc
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise HTTPException(status_code=504, detail="Device timed out") from exc
        except ConnectionError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except HTTPException:
            raise
        finally:
            self.pending_requests.pop(req_id, None)

    def resolve_request(self, device_id: str, req_id: str | None, payload: dict[str, Any]) -> None:
        if not req_id:
            return
        entry = self.pending_requests.get(req_id)
        if entry:
            owner_id, fut = entry
            if owner_id == device_id and not fut.done():
                fut.set_result(payload)


registry = DeviceRegistry()
