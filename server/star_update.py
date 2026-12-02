"""Star OS - nút "Cập nhật phiên bản mới" trên trang Cài đặt > Cập nhật (bản fork danglong9999/javis-os).

Module riêng (không có ở repo gốc), main.py chỉ thêm hai dòng để việc đồng bộ bản gốc ít xung đột.

Container không tự build lại chính nó được, nên nút chỉ ĐẶT YÊU CẦU: ghi tệp <state>/star-update/request.
Trên máy chủ, systemd (star-update.path) thấy tệp đó thì chạy /usr/local/bin/javis-star-update
(gộp bản gốc vào fork, giữ thương hiệu Star, build lại) và ghi kết quả vào <state>/star-update/status.json.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import JSONResponse

router = APIRouter()

_DIR = Path(os.getenv("STAR_UPDATE_DIR") or "/data/state/star-update")
_REQ = _DIR / "request"
_STATUS = _DIR / "status.json"
_VERSION = Path(__file__).resolve().parent.parent / "VERSION"


def _read_status() -> dict:
    try:
        st = json.loads(_STATUS.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        st = {}
    if _REQ.exists() and st.get("state") != "running":
        st = {**st, "state": "queued"}
    st.setdefault("state", "idle")
    try:
        st["version"] = _VERSION.read_text(encoding="utf-8").strip()
    except OSError:
        st["version"] = ""
    return st


@router.get("/star/update/status")
async def star_update_status():
    return _read_status()


@router.post("/star/update")
async def star_update_start():
    st = _read_status()
    if st["state"] in ("queued", "running"):
        return {"ok": True, "already": True, **st}
    try:
        _DIR.mkdir(parents=True, exist_ok=True)
        _REQ.write_text(str(int(time.time())), encoding="utf-8")
    except OSError as e:
        return JSONResponse({"ok": False, "error": f"Không đặt được yêu cầu cập nhật: {e}"}, status_code=500)
    return {"ok": True, **_read_status()}
