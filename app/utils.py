from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException, Request, WebSocket

from app.config import DEVICE_ID_RE


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def is_loopback(host: str | None) -> bool:
    return host in ("127.0.0.1", "::1", "localhost")


def extract_ip(client_host: str | None, x_forwarded_for: str | None) -> str:
    if x_forwarded_for and is_loopback(client_host):
        return x_forwarded_for.split(",")[0].strip()[:64]
    return (client_host or "unknown")[:64]


def is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    client_host = request.client.host if request.client else None
    proto = request.headers.get("x-forwarded-proto", "").lower()
    return is_loopback(client_host) and proto == "https"


def restrict_file_permissions(path: Path) -> None:
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def sanitize_text(val: Any, fallback: str, max_len: int = 128) -> str:
    text = str(val if val is not None else "").replace("\x00", "").strip()
    return text[:max_len] if text else fallback


def validate_device_id(device_id: str) -> str:
    if not DEVICE_ID_RE.fullmatch(device_id):
        raise HTTPException(status_code=400, detail="Invalid device_id format")
    return device_id


def validate_upload_filename(filename: str) -> str:
    fname = filename.strip()
    if (
        not fname
        or fname in (".", "..")
        or "/" in fname
        or "\\" in fname
        or "\x00" in fname
    ):
        raise HTTPException(status_code=400, detail="Invalid filename")
    return fname


def is_valid_ws_origin(ws: WebSocket) -> bool:
    origin = ws.headers.get("origin")
    host = ws.headers.get("host")
    if not origin or not host:
        return False
    parsed = urlparse(origin)
    return parsed.netloc.lower() == host.lower()
