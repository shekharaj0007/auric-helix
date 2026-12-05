from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

BRIDGE_URL = "http://127.0.0.1:8766"
# Render injects FORGEMILL_URL at boot. Do not let the dashboard overwrite that
# with localhost from config.yaml.
_BOOT_MILL = (os.environ.get("FORGEMILL_URL") or "").strip()


def _loopback(url: str) -> bool:
    u = (url or "").lower()
    return "127.0.0.1" in u or "localhost" in u or "0.0.0.0" in u


def mill_base() -> str:
    raw = (os.environ.get("FORGEMILL_URL") or os.environ.get("BRIDGE_URL") or "").strip()
    if not raw or _loopback(raw):
        if _BOOT_MILL and not _loopback(_BOOT_MILL):
            raw = _BOOT_MILL
        else:
            raw = BRIDGE_URL
    return raw.rstrip("/")


def _on_cloud() -> bool:
    return bool(os.environ.get("AURICHELIX_CLOUD") or os.environ.get("RENDER"))


def _timeout(seconds: float) -> float:
    return max(seconds, 12.0) if _on_cloud() else seconds


def bridge_status(timeout_s: float = 0.45) -> dict:
    try:
        req = urllib.request.Request(
            mill_base() + "/bridge/status",
            headers={"Accept": "application/json", "User-Agent": "oracleix-monitor"},
        )
        with urllib.request.urlopen(req, timeout=_timeout(timeout_s)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        data["ok"] = True
        return data
    except Exception:
        return {
            "ok": False,
            "running": False,
            "status": "offline",
            "detail": f"Bridge offline at {mill_base()}",
        }


def bridge_event(cmd: str, status: str = "", **extra) -> None:
    payload = json.dumps({"cmd": cmd, "status": status, **extra}).encode("utf-8")
    req = urllib.request.Request(
        mill_base() + "/bridge/event",
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "oracleix-monitor"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_timeout(2.0)) as resp:
            resp.read()
    except urllib.error.URLError:
        return
