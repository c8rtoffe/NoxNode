from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field

from app.config import MAX_CHUNK_B64_LEN, MAX_UPLOAD_B64_LEN
from app.utils import utc_now_iso


@dataclass
class DeviceInfo:
    device_id: str
    name: str
    os_name: str
    arch: str
    python_version: str
    local_ip: str
    remote_ip: str
    status: str = "online"
    connected_at: str = field(default_factory=utc_now_iso)
    last_seen: str = field(default_factory=utc_now_iso)
    last_ping_ms: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class LoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class FileUploadRequest(BaseModel):
    path: str = Field(max_length=1024)
    filename: str = Field(min_length=1, max_length=255)
    content_b64: str = Field(max_length=MAX_UPLOAD_B64_LEN)


class FileUploadStartRequest(BaseModel):
    path: str = Field(max_length=1024)
    filename: str = Field(min_length=1, max_length=255)


class FileUploadChunkRequest(BaseModel):
    upload_id: str = Field(min_length=1, max_length=128)
    chunk_b64: str = Field(min_length=1, max_length=MAX_CHUNK_B64_LEN)


class FileUploadIdRequest(BaseModel):
    upload_id: str = Field(min_length=1, max_length=128)
