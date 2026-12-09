from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections import defaultdict
from pathlib import Path

from fastapi import HTTPException, Request

from app.config import (
    AUTH_FILE,
    LOGIN_MAX_FAILURES,
    LOGIN_WINDOW_SEC,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SEC,
)
from app.utils import restrict_file_permissions


class AuthManager:
    """Manages dashboard password verification, signed sessions, and login rate limiting."""

    def __init__(self, auth_path: Path = AUTH_FILE) -> None:
        self.auth_path = auth_path
        self.secret_key, self.password = self._load_or_init()
        self._failures: dict[str, list[float]] = defaultdict(list)

    def _load_or_init(self) -> tuple[bytes, str]:
        secret_hex = ""
        stored_pw = ""
        dirty = not self.auth_path.exists()

        if self.auth_path.exists():
            try:
                data = json.loads(self.auth_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    secret_hex = str(data.get("secret") or "")
                    stored_pw = str(data.get("password") or "")
            except Exception:
                dirty = True

        if len(secret_hex) < 64 or not re.fullmatch(r"[0-9a-fA-F]{64,}", secret_hex):
            secret_hex = secrets.token_hex(32)
            dirty = True
        if not stored_pw:
            stored_pw = secrets.token_urlsafe(12)
            dirty = True

        if dirty:
            try:
                self.auth_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.auth_path.with_suffix(".json.tmp")
                tmp.write_text(
                    json.dumps({"secret": secret_hex, "password": stored_pw}, indent=2),
                    encoding="utf-8",
                )
                os.replace(tmp, self.auth_path)
                restrict_file_permissions(self.auth_path)
            except OSError:
                pass

        return bytes.fromhex(secret_hex), stored_pw

    def _prune_failures(self, ip: str, now: float) -> list[float]:
        if len(self._failures) > 1000:
            expired_ips = [
                k for k, times in self._failures.items()
                if not any(now - t < LOGIN_WINDOW_SEC for t in times)
            ]
            for k in expired_ips:
                self._failures.pop(k, None)
        recent = [t for t in self._failures.get(ip, []) if now - t < LOGIN_WINDOW_SEC]
        if recent:
            self._failures[ip] = recent
        else:
            self._failures.pop(ip, None)
        return recent

    def is_rate_limited(self, ip: str) -> bool:
        return len(self._prune_failures(ip, time.time())) >= LOGIN_MAX_FAILURES

    def record_failure(self, ip: str) -> None:
        now = time.time()
        recent = self._prune_failures(ip, now)
        recent.append(now)
        self._failures[ip] = recent

    def clear_failures(self, ip: str) -> None:
        self._failures.pop(ip, None)

    def verify_password(self, candidate: str) -> bool:
        a = hashlib.sha256(candidate.encode("utf-8")).digest()
        b = hashlib.sha256(self.password.encode("utf-8")).digest()
        return hmac.compare_digest(a, b)

    def create_session_token(self) -> str:
        exp = int(time.time()) + SESSION_TTL_SEC
        nonce = secrets.token_hex(12)
        payload = f"{exp}.{nonce}"
        sig = hmac.new(self.secret_key, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def verify_session_token(self, token: str | None) -> bool:
        if not token:
            return False
        parts = token.split(".")
        if len(parts) != 3:
            return False
        exp_str, nonce, sig = parts
        if not exp_str.isdigit() or not nonce:
            return False
        if int(exp_str) < int(time.time()):
            return False
        payload = f"{exp_str}.{nonce}"
        expected = hmac.new(self.secret_key, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)


auth = AuthManager()


def require_auth(request: Request) -> None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not auth.verify_session_token(token):
        raise HTTPException(status_code=401, detail="Authentication required")
