from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from app.auth import auth, require_auth
from app.config import (
    DEVICE_IDLE_TIMEOUT_SEC,
    MAX_DASHBOARDS,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SEC,
    STATIC_DIR,
    TRANSFER_CHUNK_SIZE,
)
from app.models import (
    FileUploadChunkRequest,
    FileUploadIdRequest,
    FileUploadRequest,
    FileUploadStartRequest,
    LoginRequest,
)
from app.registry import registry
from app.utils import (
    extract_ip,
    is_https_request,
    is_valid_ws_origin,
    validate_device_id,
    validate_upload_filename,
)

router = APIRouter()


def _serve_protected_page(request: Request, filename: str, missing_msg: str) -> Response:
    if not auth.verify_session_token(request.cookies.get(SESSION_COOKIE_NAME)):
        return RedirectResponse(url="/login", status_code=302)
    page_path = STATIC_DIR / filename
    if not page_path.exists():
        return HTMLResponse(f"<h1>{missing_msg}</h1>", status_code=500)
    return HTMLResponse(page_path.read_text(encoding="utf-8"))


async def _run_file_op(
    device_id: str,
    payload: dict[str, Any],
    default_error: str,
    timeout: float = 15.0,
) -> dict[str, Any]:
    validate_device_id(device_id)
    result = await registry.send_device_request(device_id, payload, timeout=timeout)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error") or default_error)
    return result


async def _handle_device_result_payload(device_id: str, data: dict[str, Any]) -> None:
    msg_type = data.get("type")
    if msg_type == "pong":
        sent_at = data.get("sent_at")
        ping_ms: float | None = None
        if sent_at is not None:
            try:
                ping_ms = max(0.0, (time.time() - float(sent_at)) * 1000.0)
            except (TypeError, ValueError):
                ping_ms = None
        await registry.update_heartbeat(device_id, ping_ms=ping_ms)
    elif msg_type in ("dir_list", "file_op_result"):
        registry.resolve_request(device_id, data.get("request_id"), data)


@router.get("/favicon.svg")
async def favicon_svg() -> Response:
    fav_path = STATIC_DIR / "favicon.svg"
    if not fav_path.exists():
        raise HTTPException(status_code=404, detail="Favicon not found")
    return Response(content=fav_path.read_bytes(), media_type="image/svg+xml")


@router.get("/favicon.ico")
async def favicon_ico() -> RedirectResponse:
    return RedirectResponse(url="/favicon.svg", status_code=302)


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request) -> Response:
    if auth.verify_session_token(request.cookies.get(SESSION_COOKIE_NAME)):
        return RedirectResponse(url="/", status_code=302)
    login_path = STATIC_DIR / "login.html"
    if not login_path.exists():
        return HTMLResponse("<h1>Login UI not found</h1>", status_code=500)
    return HTMLResponse(login_path.read_text(encoding="utf-8"))


@router.post("/api/login")
async def login(request: Request, body: LoginRequest) -> JSONResponse:
    client_host = request.client.host if request.client else None
    ip = extract_ip(client_host, request.headers.get("x-forwarded-for"))
    if auth.is_rate_limited(ip):
        raise HTTPException(status_code=429, detail="Too many login attempts. Try again later.")

    if not auth.verify_password(body.password):
        auth.record_failure(ip)
        raise HTTPException(status_code=401, detail="Invalid password")

    auth.clear_failures(ip)
    token = auth.create_session_token()
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SEC,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
    )
    return resp


@router.post("/api/logout")
async def logout(request: Request) -> JSONResponse:
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
    )
    return resp


@router.get("/", response_class=HTMLResponse)
async def dashboard_page(request: Request) -> Response:
    return _serve_protected_page(request, "index.html", "Dashboard UI not found")


@router.get("/device", response_class=HTMLResponse)
async def device_page(request: Request) -> Response:
    return _serve_protected_page(request, "device.html", "Device page not found")


@router.get("/api/devices", dependencies=[Depends(require_auth)])
async def get_devices() -> dict[str, Any]:
    return registry.snapshot()


@router.post("/api/devices/{device_id}/ping", dependencies=[Depends(require_auth)])
async def ping_device(device_id: str) -> dict[str, Any]:
    validate_device_id(device_id)
    ok = await registry.ping_device(device_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Device is not connected")
    return {"ok": True, "device_id": device_id}


@router.delete("/api/devices/{device_id}", dependencies=[Depends(require_auth)])
async def delete_device(device_id: str) -> dict[str, Any]:
    validate_device_id(device_id)
    removed = await registry.delete_device(device_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Device not found")
    return {"ok": True, "device_id": device_id}


@router.get("/api/devices/{device_id}/files", dependencies=[Depends(require_auth)])
async def list_device_files(device_id: str, path: str = "") -> dict[str, Any]:
    validate_device_id(device_id)
    return await registry.send_device_request(
        device_id,
        {"type": "list_dir", "path": path},
        timeout=15.0,
    )


@router.post("/api/devices/{device_id}/files/upload", dependencies=[Depends(require_auth)])
async def upload_device_file(device_id: str, body: FileUploadRequest) -> dict[str, Any]:
    fname = validate_upload_filename(body.filename)
    try:
        base64.b64decode(body.content_b64, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 content") from exc

    return await _run_file_op(
        device_id,
        {
            "type": "upload_file",
            "dir_path": body.path,
            "filename": fname,
            "content_b64": body.content_b64,
        },
        "Upload failed",
        timeout=30.0,
    )


@router.post("/api/devices/{device_id}/files/upload-start", dependencies=[Depends(require_auth)])
async def upload_device_file_start(device_id: str, body: FileUploadStartRequest) -> dict[str, Any]:
    fname = validate_upload_filename(body.filename)
    return await _run_file_op(
        device_id,
        {
            "type": "upload_start",
            "dir_path": body.path,
            "filename": fname,
        },
        "Upload start failed",
        timeout=15.0,
    )


@router.post("/api/devices/{device_id}/files/upload-chunk", dependencies=[Depends(require_auth)])
async def upload_device_file_chunk(device_id: str, body: FileUploadChunkRequest) -> dict[str, Any]:
    try:
        base64.b64decode(body.chunk_b64, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 chunk") from exc
    return await _run_file_op(
        device_id,
        {
            "type": "upload_chunk",
            "upload_id": body.upload_id,
            "chunk_b64": body.chunk_b64,
        },
        "Chunk upload failed",
        timeout=30.0,
    )


@router.post("/api/devices/{device_id}/files/upload-finish", dependencies=[Depends(require_auth)])
async def upload_device_file_finish(device_id: str, body: FileUploadIdRequest) -> dict[str, Any]:
    return await _run_file_op(
        device_id,
        {"type": "upload_finish", "upload_id": body.upload_id},
        "Upload finish failed",
        timeout=15.0,
    )


@router.post("/api/devices/{device_id}/files/upload-abort", dependencies=[Depends(require_auth)])
async def upload_device_file_abort(device_id: str, body: FileUploadIdRequest) -> dict[str, Any]:
    validate_device_id(device_id)
    try:
        return await registry.send_device_request(
            device_id,
            {"type": "upload_abort", "upload_id": body.upload_id},
            timeout=10.0,
        )
    except HTTPException:
        return {"ok": True}


@router.delete("/api/devices/{device_id}/files", dependencies=[Depends(require_auth)])
async def delete_device_file(device_id: str, path: str) -> dict[str, Any]:
    return await _run_file_op(device_id, {"type": "delete_path", "path": path}, "Delete failed")


@router.post("/api/devices/{device_id}/files/open", dependencies=[Depends(require_auth)])
async def open_device_file(device_id: str, path: str) -> dict[str, Any]:
    return await _run_file_op(device_id, {"type": "open_file", "path": path}, "Open failed")


@router.get("/api/devices/{device_id}/files/download", dependencies=[Depends(require_auth)])
async def download_device_file(device_id: str, path: str) -> Response:
    result = await _run_file_op(
        device_id,
        {"type": "download_start", "path": path},
        "Download failed",
        timeout=15.0,
    )

    download_id = str(result.get("download_id") or "")
    if not download_id:
        raise HTTPException(status_code=502, detail="Invalid download session from device")

    raw_name = os.path.basename(str(result.get("filename") or "download"))
    safe_name = raw_name.replace("\r", "").replace("\n", "").replace('"', "") or "download"
    ascii_name = safe_name.encode("ascii", "ignore").decode("ascii").strip() or "download"
    encoded_name = quote(safe_name)
    headers = {
        "Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded_name}',
        "X-Content-Type-Options": "nosniff",
    }
    file_size = result.get("size")
    if isinstance(file_size, int) and file_size >= 0:
        headers["Content-Length"] = str(file_size)

    async def stream_chunks():
        closed_by_eof = False
        try:
            while True:
                chunk_res = await registry.send_device_request(
                    device_id,
                    {
                        "type": "download_chunk",
                        "download_id": download_id,
                        "size": TRANSFER_CHUNK_SIZE,
                    },
                    timeout=30.0,
                )
                if not chunk_res.get("ok"):
                    raise RuntimeError(chunk_res.get("error") or "Chunk download failed")
                chunk_b64 = str(chunk_res.get("chunk_b64") or "")
                if chunk_b64:
                    yield base64.b64decode(chunk_b64, validate=True)
                if chunk_res.get("eof"):
                    closed_by_eof = True
                    break
        finally:
            if not closed_by_eof:
                try:
                    await registry.send_device_request(
                        device_id,
                        {"type": "download_close", "download_id": download_id},
                        timeout=5.0,
                    )
                except Exception:
                    pass

    return StreamingResponse(
        stream_chunks(),
        media_type="application/octet-stream",
        headers=headers,
    )


@router.websocket("/ws/dashboard")
async def dashboard_ws(ws: WebSocket) -> None:
    if not auth.verify_session_token(ws.cookies.get(SESSION_COOKIE_NAME)) or not is_valid_ws_origin(ws):
        await ws.close(code=1008)
        return
    if len(registry.dashboard_sockets) >= MAX_DASHBOARDS:
        await ws.close(code=1013)
        return

    await ws.accept()
    registry.dashboard_sockets.add(ws)
    try:
        await ws.send_text(json.dumps(registry.snapshot()))
        while True:
            try:
                await asyncio.wait_for(ws.receive_text(), timeout=2.0)
            except asyncio.TimeoutError:
                await asyncio.wait_for(ws.send_text(json.dumps(registry.snapshot())), timeout=5.0)
    except (WebSocketDisconnect, asyncio.TimeoutError, RuntimeError, OSError):
        pass
    finally:
        registry.dashboard_sockets.discard(ws)


@router.post("/api/device/checkin")
async def device_checkin(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object")

    client_host = request.client.host if request.client else None
    remote_ip = extract_ip(client_host, request.headers.get("x-forwarded-for"))
    try:
        device_id, tasks, connect_live = await registry.checkin_device(body, remote_ip)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return JSONResponse(
        {
            "ok": True,
            "device_id": device_id,
            "tasks": tasks,
            "connect_live": connect_live,
        }
    )


@router.post("/api/device/task-result")
async def device_task_result(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object")

    device_id = validate_device_id(str(body.get("device_id") or "").strip())
    await _handle_device_result_payload(device_id, body)
    return JSONResponse({"ok": True})


@router.websocket("/ws/device")
async def device_ws(ws: WebSocket) -> None:
    await ws.accept()
    client_host = ws.client.host if ws.client else None
    remote_ip = extract_ip(client_host, ws.headers.get("x-forwarded-for"))
    device_id: str | None = None
    try:
        raw = await asyncio.wait_for(ws.receive_text(), timeout=15.0)
        msg = json.loads(raw)
        if not isinstance(msg, dict) or msg.get("type") != "register":
            await ws.send_text(json.dumps({"type": "error", "message": "Expected register"}))
            await ws.close(code=1008)
            return

        try:
            device_id = await registry.register_device(ws, msg, remote_ip)
        except ValueError as exc:
            await ws.send_text(json.dumps({"type": "error", "message": str(exc)}))
            await ws.close(code=1008)
            return

        await ws.send_text(json.dumps({"type": "registered", "device_id": device_id}))
        last_rx = time.monotonic()

        while True:
            try:
                raw = await asyncio.wait_for(ws.receive_text(), timeout=15.0)
            except asyncio.TimeoutError:
                if not registry.is_live_requested(device_id) and not registry.has_pending_requests(device_id):
                    await ws.send_text(json.dumps({"type": "sleep"}))
                    registry.sleep_sockets.add(ws)
                    break
                if (time.monotonic() - last_rx) >= DEVICE_IDLE_TIMEOUT_SEC:
                    break
                continue

            last_rx = time.monotonic()
            data = json.loads(raw)
            if not isinstance(data, dict):
                continue

            msg_type = data.get("type")
            if msg_type == "heartbeat":
                await registry.update_heartbeat(device_id, metadata=data.get("metadata"))
                if not registry.is_live_requested(device_id) and not registry.has_pending_requests(device_id):
                    await ws.send_text(json.dumps({"type": "sleep"}))
                    registry.sleep_sockets.add(ws)
                    break
                await ws.send_text(json.dumps({"type": "heartbeat_ack"}))
            else:
                await _handle_device_result_payload(device_id, data)
    except (WebSocketDisconnect, asyncio.TimeoutError, json.JSONDecodeError, RuntimeError, ValueError, OSError):
        pass
    finally:
        if device_id:
            await registry.mark_offline(device_id, ws)
