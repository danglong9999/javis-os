"""Star OS - Phòng Truyền thông & Tuyển sinh, trước là Phòng Marketing (bản fork danglong9999/javis-os).

Module riêng (không có ở repo gốc), main.py chỉ thêm hai dòng để việc đồng bộ bản gốc ít xung đột.

Lưu các YÊU CẦU marketing của chủ và tiến độ từng khâu, theo hai nhánh: Nội dung & đăng bài, Tạo và tối ưu quảng cáo. Việc thật (viết bài, tạo ảnh...) do các
cộng sự làm qua nút Giao việc có sẵn của Javis (POST /agents/{slug}/jobs): trang dashboard/star-marketing.js giao
việc, theo dõi việc Kanban rồi ghi kết quả về đây. Module này chỉ giữ sổ, không tự gọi mô hình hay ra ngoài.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()

_DIR = Path(os.getenv("STAR_MARKETING_DIR") or "/data/state/star-marketing")
_FILE = _DIR / "requests.json"
_LOCK = threading.Lock()

# Hai nhánh, mỗi nhánh một chuỗi khâu theo thứ tự. `agents`: cộng sự phụ trách (khâu Ảnh/Video có hai người). Khoá khâu
# không trùng giữa hai nhánh. Chạy quảng cáo, trả lời khách, chuyển data về Slink: chủ tự làm / đã có việc định kỳ, nên
# không còn là khâu ở đây.
FLOWS = [
    {"key": "noi_dung", "name": "Nội dung & đăng bài", "icon": "pen-line",
     "desc": "Ý tưởng, bài viết, ảnh / video, rồi đăng lên Fanpage, TikTok theo lịch chọn khi tạo yêu cầu",
     "stages": [
         {"key": "tiep_nhan", "name": "Tiếp nhận yêu cầu", "icon": "inbox", "agents": ["fp-truong-phong"]},
         {"key": "y_tuong", "name": "Lên ý tưởng", "icon": "lightbulb", "agents": ["mk-y-tuong"]},
         {"key": "viet_bai", "name": "Viết bài", "icon": "pen-line", "agents": ["fp-bien-tap"]},
         {"key": "anh_video", "name": "Tạo ảnh / video", "icon": "image", "agents": ["fp-thiet-ke", "fp-dung-video"]},
     ]},
    {"key": "quang_cao", "name": "Tạo và tối ưu quảng cáo", "icon": "chart-column",
     "desc": "Tạo quảng cáo Facebook (bản nháp tạm dừng, bạn duyệt mới chạy), theo dõi số liệu, phân tích, đề xuất tối ưu",
     "stages": [
         {"key": "tao_qc", "name": "Tạo quảng cáo", "icon": "plus", "agents": ["fp-quang-cao"]},
         {"key": "theo_doi", "name": "Theo dõi số liệu", "icon": "database", "agents": ["fp-phan-tich"]},
         {"key": "phan_tich", "name": "Phân tích hiệu quả", "icon": "chart-column", "agents": ["fp-phan-tich"]},
         {"key": "toi_uu", "name": "Đề xuất tối ưu", "icon": "lightbulb", "agents": ["fp-quang-cao"]},
     ]},
]
_FLOW = {f["key"]: f for f in FLOWS}


def _flow_keys(flow: str) -> list:
    return [s["key"] for s in (_FLOW.get(flow) or _FLOW["noi_dung"])["stages"]]


# Đăng bài không còn là một khâu trong chuỗi: lịch đăng chọn ngay khi tạo yêu cầu (`schedule`), đăng thật chỉ khi chủ
# bấm nút sau khâu cuối. Sổ vẫn ghi việc đăng như một khâu ẩn "dang_bai" để theo dõi việc Kanban như các khâu khác.
_POST_KEY = {"noi_dung": "dang_bai"}
_SCHED_MODES = {"now", "daily", "weekly", "monthly"}


def _valid_keys(flow: str) -> list:
    return _flow_keys(flow) + ([_POST_KEY[flow]] if flow in _POST_KEY else [])


# Định dạng nội dung: chỉ ảnh HOẶC chỉ video (không cả hai). Khâu Tạo ảnh / video giao đúng một cộng sự theo lựa chọn.
_VIDEO_SIZES = {"9:16", "1:1", "4:5", "16:9"}


def _clean_media(m) -> dict:
    m = m if isinstance(m, dict) else {}
    if m.get("kind") == "video":
        size = str(m.get("size") or "9:16")
        prov = str(m.get("provider") or "")
        return {"kind": "video", "size": size if size in _VIDEO_SIZES else "9:16",
                "provider": prov if prov in ("kling", "seedance", "google", "heygen") else "",
                "voice": bool(m.get("voice")) and prov != "heygen"}
    return {"kind": "image"}


_ADS_GOALS = {"tin_nhan", "truy_cap", "tuong_tac", "nhan_dien"}


def _clean_ads(a) -> dict | None:
    """Thông số tạo quảng cáo chủ chọn ở cửa sổ tiếp nhận (nhánh quảng cáo). Tiền theo đơn vị của tài khoản (VND)."""
    if not isinstance(a, dict):
        return None
    try:
        budget = max(0, min(10**9, int(float(a.get("daily_budget") or 0))))
    except (TypeError, ValueError):
        budget = 0
    day = lambda v: v if isinstance(v, str) and len(v) == 10 and v[4] == "-" and v[7] == "-" else ""  # noqa: E731
    goal = str(a.get("goal") or "")
    posts = []
    for x in (a.get("posts") or [])[:5]:
        if isinstance(x, dict) and re.fullmatch(r"\d{5,}_\d{5,}", str(x.get("id") or "")):
            posts.append({"id": str(x["id"]), "page": _clip(x.get("page"), 120), "permalink": _clip(x.get("permalink"), 300),
                          "text": _clip(x.get("text"), 200), "picture": _clip(x.get("picture"), 1000),
                          "kind": _clip(x.get("kind"), 10), "created": _clip(x.get("created"), 30)})
    return {"goal": goal if goal in _ADS_GOALS else "tin_nhan", "daily_budget": budget,
            "start": day(a.get("start")), "end": day(a.get("end")), "employment": bool(a.get("employment")),
            "source": "post" if posts else "new", "posts": posts, "from_request": _clip(a.get("from_request"), 40)}


def _clean_schedule(s) -> dict | None:
    if not isinstance(s, dict) or s.get("mode") not in _SCHED_MODES:
        return None
    out = {"mode": s["mode"]}
    if s["mode"] == "now":
        return out
    out["time"] = _clip(s.get("time"), 5) or "08:00"
    out["start"] = _clip(s.get("start"), 10)
    out["end"] = _clip(s.get("end"), 10)
    if s["mode"] == "weekly":
        days = sorted({int(d) for d in (s.get("weekdays") or []) if str(d).isdigit() and 1 <= int(d) <= 7})
        out["weekdays"] = days or [1]
    if s["mode"] == "monthly":
        try:
            md = int(s.get("monthday") or 1)
        except (TypeError, ValueError):
            md = 1
        out["monthday"] = min(max(md, 1), 28)
    return out
# idle: chưa làm | running: cộng sự đang làm | review: có kết quả, chờ chủ duyệt | needs_you: việc dừng, cần chủ
# done: đã duyệt | skipped: bỏ qua khâu này
_STATUS = {"idle", "running", "review", "needs_you", "done", "skipped"}
_MAX_TEXT = 40000
_MAX_REQ = 300


def _load() -> list:
    try:
        d = json.loads(_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except (OSError, ValueError):
        return []


def _save(items: list) -> None:
    _DIR.mkdir(parents=True, exist_ok=True)
    tmp = _FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, _FILE)


def _blank_stage() -> dict:
    return {"status": "idle", "jobs": [], "result": "", "note": "", "updated": None}


def _clip(v, n: int) -> str:
    return str(v or "").strip()[:n]


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = {}
    return b if isinstance(b, dict) else {}


def _err(msg: str, code: int = 400):
    return JSONResponse({"ok": False, "error": msg}, status_code=code)


@router.get("/star/marketing/state")
async def mk_state():
    with _LOCK:
        items = _load()
    items.sort(key=lambda r: r.get("created") or 0, reverse=True)
    for r in items:
        r.setdefault("flow", "noi_dung")
    return {"ok": True, "flows": FLOWS, "requests": [r for r in items if not r.get("archived")]}


def _authed_connections() -> set:
    """Id các kết nối OAuth đã đăng nhập (có mã truy cập)."""
    try:
        import oauth_mcp  # noqa: PLC0415  nạp lười như các module fork khác
        return {k for k, v in (oauth_mcp._load() or {}).items() if v.get("access_token")}
    except Exception:  # noqa: BLE001
        return set()


@router.get("/star/marketing/channels")
async def mk_channels():
    """Kênh để chủ chọn khi tạo yêu cầu: Fanpage (kênh Messenger đã nối), TikTok, và nơi đọc quảng cáo (Meta Ads,
    TikTok Ads). `connected` = đã đăng nhập tài khoản; chưa thì giao diện hiện mờ, mời sang trang Kết nối."""
    out = {"content": [], "ads": []}
    try:
        import channel_accounts  # noqa: PLC0415
        accs = channel_accounts.list_accounts() if hasattr(channel_accounts, "list_accounts") else []
    except Exception:  # noqa: BLE001
        accs = []
    for a in accs or []:
        if (a.get("channel") or "") == "messenger" and a.get("label"):
            out["content"].append({"type": "fanpage", "label": a["label"], "connected": True,
                                   "state": a.get("state") or ""})
    authed = _authed_connections()
    try:
        import mcp_store  # noqa: PLC0415
        conns = mcp_store.list_connections() or []
    except Exception:  # noqa: BLE001
        conns = []
    kinds = {"tiktok-social": ("content", "tiktok"), "tiktok-ads": ("ads", "tiktok_ads"),
             "meta-ads-graph": ("ads", "meta_ads")}
    for c in conns:
        k = kinds.get(c.get("connector_id") or "")
        if not k:
            continue
        out[k[0]].append({"type": k[1], "label": c.get("label") or c.get("name") or k[1],
                          "connected": bool(c.get("enabled", True)) and c.get("id") in authed})
    return {"ok": True, **out}


@router.post("/star/marketing/requests")
async def mk_create(request: Request):
    b = await _body(request)
    text = _clip(b.get("text"), 8000)
    if not text:
        return _err("Chưa nhập yêu cầu")
    flow = str(b.get("flow") or "noi_dung")
    if flow not in _FLOW:
        return _err("Nhánh không hợp lệ")
    chans = []
    for c in (b.get("channels") or [])[:30]:
        if isinstance(c, dict) and _clip(c.get("label"), 120):
            chans.append({"type": _clip(c.get("type"), 20), "label": _clip(c.get("label"), 120)})
    now = int(time.time())
    req = {
        "flow": flow,
        "client": _clip(b.get("client"), 40),
        "channels": chans,
        "period": _clip(b.get("period"), 80),
        "schedule": _clean_schedule(b.get("schedule")) if flow in _POST_KEY else None,
        "media": _clean_media(b.get("media")) if flow == "noi_dung" else None,
        "ads": _clean_ads(b.get("ads")) if flow == "quang_cao" else None,
        "id": "mk_" + secrets.token_hex(5),
        "title": _clip(b.get("title"), 120) or text.splitlines()[0][:80],
        "text": text,
        "pages": [_clip(p, 120) for p in (b.get("pages") or []) if _clip(p, 120)][:20],
        "deadline": _clip(b.get("deadline"), 40),
        "budget": _clip(b.get("budget"), 80),
        "auto": bool(b.get("auto")),
        "created": now,
        "updated": now,
        "stages": {k: _blank_stage() for k in _flow_keys(flow)},
    }
    with _LOCK:
        items = _load()
        items.append(req)
        live = [r for r in items if not r.get("archived")]
        if len(live) > _MAX_REQ:
            return _err("Quá nhiều yêu cầu đang mở, hãy lưu trữ bớt")
        _save(items)
    return {"ok": True, "request": req}


@router.post("/star/marketing/requests/{rid}/stage")
async def mk_stage(rid: str, request: Request):
    """Cập nhật MỘT khâu: {key, status?, result?, note?, job?: {slug, task_id}, reset_jobs?}."""
    b = await _body(request)
    key = str(b.get("key") or "")
    with _LOCK:
        items = _load()
        req = next((r for r in items if r.get("id") == rid), None)
        if not req:
            return _err("Không tìm thấy yêu cầu", 404)
        if key not in _valid_keys(req.get("flow") or "noi_dung"):
            return _err("Khâu không hợp lệ")
        st = req.setdefault("stages", {}).setdefault(key, _blank_stage())
        # So-và-đổi: nhiều trang Phòng Marketing có thể cùng mở (máy tính, điện thoại) và cùng theo dõi việc. Trang
        # gửi `expect` = trạng thái nó đang thấy; lệch thì không ghi, để chỉ MỘT trang chuyển khâu hay giao việc.
        if "status" in b and "expect" not in b:
            # Trang bản cũ (chưa có so-và-đổi) còn mở ở đâu đó: từ chối để nó không ghi đè, chủ tải lại trang là xong.
            return _err("Trang Phòng Marketing này là bản cũ, hãy tải lại trang", 409)
        if "expect" in b and st.get("status") != b.get("expect"):
            return JSONResponse({"ok": False, "conflict": True, "error": "Khâu đã được cập nhật ở nơi khác",
                                 "request": req}, status_code=409)
        if "status" in b:
            if b["status"] not in _STATUS:
                return _err("Trạng thái không hợp lệ")
            st["status"] = b["status"]
        if "result" in b:
            st["result"] = _clip(b.get("result"), _MAX_TEXT)
        if "note" in b:
            st["note"] = _clip(b.get("note"), 4000)
        if b.get("reset_jobs"):
            st["jobs"] = []
        job = b.get("job")
        if isinstance(job, dict) and job.get("task_id"):
            j = {"slug": _clip(job.get("slug"), 80), "task_id": _clip(job.get("task_id"), 80),
                 "kind": _clip(job.get("kind"), 20) or "run", "at": int(time.time())}
            st.setdefault("jobs", []).append(j)
            st["jobs"] = st["jobs"][-12:]
        st["updated"] = int(time.time())
        req["updated"] = st["updated"]
        _save(items)
    return {"ok": True, "request": req}


@router.post("/star/marketing/requests/{rid}/edit")
async def mk_edit(rid: str, request: Request):
    b = await _body(request)
    with _LOCK:
        items = _load()
        req = next((r for r in items if r.get("id") == rid), None)
        if not req:
            return _err("Không tìm thấy yêu cầu", 404)
        for k, n in (("title", 120), ("text", 8000), ("deadline", 40), ("budget", 80), ("period", 80)):
            if k in b:
                req[k] = _clip(b.get(k), n)
        if "auto" in b:
            req["auto"] = bool(b.get("auto"))
        if "client" in b:
            req["client"] = _clip(b.get("client"), 40)
        if "schedule" in b and (req.get("flow") or "noi_dung") in _POST_KEY:
            req["schedule"] = _clean_schedule(b.get("schedule"))
        if "ads" in b and req.get("flow") == "quang_cao":
            req["ads"] = _clean_ads(b.get("ads"))
        if "archived" in b:
            req["archived"] = bool(b.get("archived"))
        req["updated"] = int(time.time())
        _save(items)
    return {"ok": True, "request": req}


# ---------------------------------------------------------------- Phòng Truyền thông & Tuyển sinh: tab mới (2026-12-12)
_IDEAS = _DIR / "ideas.json"
_IDEA_KINDS = {"y_tuong", "ke_hoach", "thuong_hieu"}
_IDEA_STATUS = {"running", "done", "error"}
_MAX_IDEAS = 400


def _ideas_load() -> list:
    try:
        return json.loads(_IDEAS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _ideas_save(items: list) -> None:
    _DIR.mkdir(parents=True, exist_ok=True)
    tmp = _IDEAS.with_suffix(".tmp")
    tmp.write_text(json.dumps(items[-_MAX_IDEAS:], ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, _IDEAS)


@router.get("/star/marketing/ideas")
async def mk_ideas():
    with _LOCK:
        items = [x for x in _ideas_load() if not x.get("archived")]
    items.sort(key=lambda x: x.get("created") or 0, reverse=True)
    return {"ok": True, "ideas": items}


@router.post("/star/marketing/ideas")
async def mk_idea_create(request: Request):
    b = await _body(request)
    text = _clip(b.get("text"), 6000)
    if not text:
        return _err("Chưa nhập ý tưởng")
    kind = str(b.get("kind") or "y_tuong")
    now = int(time.time())
    it = {"id": "id_" + secrets.token_hex(5), "kind": kind if kind in _IDEA_KINDS else "y_tuong", "client": _clip(b.get("client"), 40),
          "text": text, "status": "running", "task_id": "", "result": "", "error": "", "created": now, "updated": now}
    with _LOCK:
        items = _ideas_load()
        items.append(it)
        _ideas_save(items)
    return {"ok": True, "idea": it}


@router.post("/star/marketing/ideas/{iid}")
async def mk_idea_update(iid: str, request: Request):
    b = await _body(request)
    with _LOCK:
        items = _ideas_load()
        it = next((x for x in items if x.get("id") == iid), None)
        if not it:
            return _err("Không tìm thấy ý tưởng", 404)
        if b.get("status") in _IDEA_STATUS:
            it["status"] = b["status"]
        for k, n in (("task_id", 80), ("result", _MAX_TEXT), ("error", 1000)):
            if k in b:
                it[k] = _clip(b.get(k), n)
        if "archived" in b:
            it["archived"] = bool(b.get("archived"))
        it["updated"] = int(time.time())
        _ideas_save(items)
    return {"ok": True, "idea": it}


def _read_json(p: str, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


@router.get("/star/marketing/inbox-accounts")
async def mk_inbox_accounts():
    """Fanpage / Zalo có thể xem tin trong tab Tư vấn trực tuyến: key = mã tài khoản kênh của Hộp thư
    (<kênh>:<mã>), nhãn, bot đang trực, khách hàng sở hữu (plugin star-clients)."""
    import sqlite3
    labels = {}
    d = _read_json("/data/state/channel_accounts.json", {})
    for a in (d.get("accounts") if isinstance(d, dict) else d) or []:
        if isinstance(a, dict) and a.get("id"):
            labels[str(a["id"])] = (str(a.get("channel") or ""), str(a.get("label") or a["id"]))
    bots = _read_json("/data/state/chatbots.json", {})
    bots = bots if isinstance(bots, list) else (bots.get("bots") if isinstance(bots, dict) else []) or []
    bot_of = {}
    for bt in bots if isinstance(bots, list) else []:
        if isinstance(bt, dict) and bt.get("enabled"):
            for a in bt.get("accounts") or []:
                bot_of.setdefault(str(a), str(bt.get("id") or ""))
    out = {}
    for raw, (ch, lab) in labels.items():
        if ch in ("messenger", "zalo_personal", "zalo", "instagram", "telegram"):
            out[f"{ch}:{raw}"] = {"key": f"{ch}:{raw}", "raw": raw, "channel": ch, "label": lab, "bot_id": bot_of.get(raw, "")}
    try:
        con = sqlite3.connect("file:/data/state/customer_conversations.sqlite3?mode=ro", uri=True, timeout=3)
        for key, ch, ext, name, bot in con.execute("select id, channel, external_account_id, display_name, bot_id from channel_accounts"):
            o = out.setdefault(key, {"key": key, "raw": ext, "channel": ch, "label": name or ext, "bot_id": ""})
            o["bot_id"] = o["bot_id"] or (bot or "") or bot_of.get(str(ext), "")
            if ch != "messenger" and name:
                o["label"] = name
        con.close()
    except Exception:  # noqa: BLE001 - chưa có hộp thư thì chỉ còn danh sách từ channel_accounts.json
        pass
    clients = _read_json("/data/state/star-clients/clients.json", [])
    owner = {}
    for c in clients:
        if c.get("active", True):
            for a in c.get("accounts") or []:
                owner[str(a)] = (c.get("id"), c.get("name"))
    items = []
    for o in out.values():
        cid, cname = owner.get(o["raw"], ("", ""))
        o["client"], o["client_name"] = cid or "", cname or ""
        items.append(o)
    order = {"messenger": 0, "instagram": 1, "zalo_personal": 2, "zalo": 3}
    items.sort(key=lambda x: (order.get(x["channel"], 9), x["client_name"] or "~", x["label"]))
    return {"ok": True, "accounts": items}


# ---- Mẫu tin nhắn (tab Mẫu tin nhắn; gõ "/" trong ô trả lời Hội thoại để chèn). {ten} = tên khách. ----
_TPL = _DIR / "templates.json"
_MAX_TPL = 300
_TPL_SEED = [
    {"short": "chao", "title": "Chào khách mới", "text": "Dạ em chào {ten} ạ! Em có thể hỗ trợ anh/chị thông tin gì ạ?"},
    {"short": "sdt", "title": "Xin số điện thoại", "text": "Dạ {ten} cho em xin số điện thoại để bên em gọi tư vấn kỹ hơn cho mình nhé ạ."},
    {"short": "camon", "title": "Cảm ơn", "text": "Dạ em cảm ơn {ten} đã quan tâm ạ. Cần thêm thông tin gì anh/chị cứ nhắn em nhé!"},
]


def _tpl_load() -> list:
    try:
        d = json.loads(_TPL.read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except FileNotFoundError:
        now = int(time.time())
        return [dict(t, id="tp_" + secrets.token_hex(4), client="", created=now, updated=now) for t in _TPL_SEED]
    except (OSError, ValueError):
        return []


def _tpl_save(items: list) -> None:
    _DIR.mkdir(parents=True, exist_ok=True)
    tmp = _TPL.with_suffix(".tmp")
    tmp.write_text(json.dumps(items[:_MAX_TPL], ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, _TPL)


@router.get("/star/marketing/templates")
async def mk_templates():
    with _LOCK:
        return {"ok": True, "templates": _tpl_load()}


@router.post("/star/marketing/templates")
async def mk_template_save(request: Request):
    """Thêm (không có id) / sửa (có id) / xoá (delete=true) một mẫu tin."""
    b = await _body(request)
    tid = _clip(b.get("id"), 20)
    now = int(time.time())
    with _LOCK:
        items = _tpl_load()
        if b.get("delete"):
            items = [x for x in items if x.get("id") != tid]
            _tpl_save(items)
            return {"ok": True, "templates": items}
        text = _clip(b.get("text"), 2000)
        if not text:
            return _err("Mẫu tin đang trống")
        short = re.sub(r"[^0-9a-z_-]", "", _clip(b.get("short"), 30).lower())
        it = next((x for x in items if x.get("id") == tid), None) if tid else None
        if it is None:
            if len(items) >= _MAX_TPL:
                return _err(f"Tối đa {_MAX_TPL} mẫu")
            it = {"id": "tp_" + secrets.token_hex(4), "created": now}
            items.insert(0, it)
        it.update({"short": short, "title": _clip(b.get("title"), 80) or text[:40], "text": text,
                   "client": _clip(b.get("client"), 40), "updated": now})
        _tpl_save(items)
    return {"ok": True, "template": it, "templates": items}
