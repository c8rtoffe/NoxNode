from __future__ import annotations

import os


def start_ngrok_tunnel(port: int) -> str:
    """Open an ngrok tunnel via pyngrok."""
    try:
        from pyngrok import ngrok  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "pyngrok is required to run in ngrok-only mode. Install it with: pip install pyngrok"
        ) from exc

    token = os.getenv("NGROK_AUTHTOKEN", "").strip()
    if token:
        try:
            ngrok.set_auth_token(token)
        except Exception as exc:
            if "already set" not in str(exc).lower():
                raise
    tunnel = ngrok.connect(addr=port, proto="http")
    return tunnel.public_url


def stop_ngrok_tunnels() -> None:
    """Cleanly terminate any active pyngrok process on shutdown."""
    try:
        from pyngrok import ngrok  # type: ignore

        ngrok.kill()
    except Exception:
        pass
