"""Star OS - Tạo và tối ưu quảng cáo Meta (Facebook / Instagram) qua Marketing API.

Plugin riêng của bản fork (không có ở repo gốc). Dùng CHUNG đăng nhập của kết nối "meta-ads-graph" (thẻ Meta Ads ở
trang Kết nối), nhưng xin thêm quyền ghi `ads_management` + quyền Fanpage cho quảng cáo.

Chốt an toàn (vì đây là tiền thật của chủ):
- Cộng sự CHỈ tạo được bản nháp: chiến dịch, nhóm quảng cáo, quảng cáo đều ở trạng thái TẠM DỪNG (PAUSED), chưa tiêu
  đồng nào. Cộng sự sửa / bỏ được bản nháp do Star tạo khi nó chưa từng chạy.
- Bật chạy, tạm dừng, chạy lại, đổi ngân sách: cộng sự chỉ ĐỀ XUẤT (star_ads_propose). Đề xuất chỉ thực hiện khi chủ bấm
  "Duyệt" trên trang /ext/star-ads/ hoặc trong Phòng Marketing (cần đăng nhập dashboard; mô hình không gọi được).
- Trần ngân sách do chủ đặt: mỗi nhóm quảng cáo / ngày và tổng mỗi ngày của các nhóm Star đang chạy. Vượt trần thì từ
  chối ngay lúc tạo nháp, lúc đề xuất và lúc duyệt.
- Sổ ghi mọi việc (ledger.json, proposals.json trong state/star-ads).
"""
from __future__ import annotations

import base64
import html
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

GRAPH = "https://graph.facebook.com/v25.0"
CONNECTOR_ID = "meta-ads-graph"
NEED_SCOPES = ["ads_read", "business_management", "ads_management", "pages_show_list", "pages_read_engagement",
               "pages_manage_ads"]
_LOCK = threading.Lock()
_VN = timezone(timedelta(hours=7))
# Tiền tệ không có đơn vị lẻ trên Meta (số tiền gửi API = số tiền thật). Còn lại nhân 100.
_OFFSET1 = {"VND", "JPY", "KRW", "CLP", "COP", "CRC", "HUF", "ISK", "IDR", "PYG", "TWD"}
_SPECIAL = {"EMPLOYMENT", "HOUSING", "FINANCIAL_PRODUCTS_SERVICES", "ISSUES_ELECTIONS_POLITICS"}

# Mục tiêu dựng sẵn: tránh để mô hình tự ghép tổ hợp objective / optimization_goal mà Meta từ chối.
GOALS = {
    "tin_nhan": {"name": "Tin nhắn Messenger", "objective": "OUTCOME_ENGAGEMENT", "opt": "CONVERSATIONS",
                 "dest": "MESSENGER", "need": "image"},
    "truy_cap": {"name": "Lượt truy cập trang web", "objective": "OUTCOME_TRAFFIC", "opt": "LINK_CLICKS",
                 "dest": "WEBSITE", "need": "image+link"},
    "tuong_tac": {"name": "Tương tác bài viết có sẵn", "objective": "OUTCOME_ENGAGEMENT", "opt": "POST_ENGAGEMENT",
                  "dest": "ON_POST", "need": "post"},
    "nhan_dien": {"name": "Nhận diện / tiếp cận", "objective": "OUTCOME_AWARENESS", "opt": "REACH",
                  "dest": None, "need": "image"},
}
ACTIONS = {"activate": "Bật chạy chiến dịch Star tạo", "pause": "Tạm dừng", "resume": "Chạy lại",
           "budget": "Đổi ngân sách / ngày"}


# ---------------------------------------------------------------- lưu trữ
def _dir(ctx) -> Path:
    d = Path(getattr(ctx, "state_dir", None) or "/data/state") / "star-ads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(p: Path, data) -> None:
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _config(ctx) -> dict:
    c = _read(_dir(ctx) / "config.json", {})
    return {"cap_adset": float(c.get("cap_adset") or 300000), "cap_total": float(c.get("cap_total") or 1000000),
            "currency_hint": str(c.get("currency_hint") or "VND")}


def _ledger(ctx) -> dict:
    return _read(_dir(ctx) / "ledger.json", {})


def _proposals(ctx) -> list:
    return _read(_dir(ctx) / "proposals.json", [])


def _now() -> int:
    return int(time.time())


# ---------------------------------------------------------------- quyền đăng nhập
def ensure_scopes() -> str:
    """Thêm quyền ghi vào thẻ Meta Ads (gói javis.meta-ads-graph cài trong state). Gói cập nhật có thể ghi đè tệp,
    nên mỗi lần Star khởi động plugin vá lại (không đổi gì nếu đã đủ)."""
    p = Path(os.getenv("JAVIS_STATE_DIR") or "/data/state") / "packs" / "javis.meta-ads-graph" / "connectors" / "meta-ads-graph.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "không thấy thẻ Meta Ads"
    auth = d.setdefault("auth", {})
    have = [str(s) for s in (auth.get("scopes") or [])]
    miss = [s for s in NEED_SCOPES if s not in have]
    if not miss:
        return "đủ quyền"
    auth["scopes"] = have + miss
    d["description"] = ("Đọc và (qua plugin Tạo & tối ưu quảng cáo của Star) tạo chiến dịch ở trạng thái tạm dừng. Bật chạy, "
                        "đổi ngân sách chỉ khi chủ bấm duyệt. Dùng app Meta của chính bạn (App ID, App Secret).")
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return "đã thêm " + ", ".join(miss)


def _connected_id():
    try:
        import mcp_store
        import oauth_mcp
    except Exception:
        return None
    for c in mcp_store.list_connections():
        if (c.get("connector_id") == CONNECTOR_ID and c.get("enabled", True)
                and oauth_mcp.status(c["id"]).get("connected")):
            return c["id"]
    return None


def _check():
    if not _connected_id():
        return ("Chưa kết nối Meta Ads. Vào trang Kết nối > Meta Ads (Facebook & Instagram) để đăng nhập, rồi gọi lại.")
    return None


async def _token():
    import oauth_mcp
    cid = _connected_id()
    if not cid:
        return None
    hdr = await oauth_mcp.auth_headers(cid)
    return (hdr.get("Authorization", "") or "").replace("Bearer ", "").strip() or None


def _client():
    import httpx
    # VPS tới Facebook chập chờn: đi IPv4, thử NỐI lại 3 lần (chỉ lỗi nối, không gửi lại yêu cầu đã tới nơi).
    return httpx.AsyncClient(timeout=45, transport=httpx.AsyncHTTPTransport(retries=3, local_address="0.0.0.0"))


def _errmsg(d) -> str | None:
    if isinstance(d, dict) and d.get("error"):
        e = d["error"]
        if isinstance(e, dict):
            m = e.get("error_user_msg") or e.get("message") or str(e)
            t = e.get("error_user_title")
            return (t + ": " if t else "") + str(m)
        return str(e)
    return None


async def _get(path, params, token):
    import httpx
    try:
        async with _client() as c:
            for lan in range(2):
                try:
                    r = await c.get(f"{GRAPH}/{str(path).lstrip('/')}", params={**(params or {}), "access_token": token})
                    break
                except httpx.ReadTimeout:
                    if lan:
                        raise
        try:
            return r.json()
        except ValueError:
            return {"error": {"message": f"HTTP {r.status_code}"}}
    except Exception as e:  # noqa: BLE001
        return {"error": {"message": f"{type(e).__name__}: {e}"}}


async def _post(path, data, token):
    body = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v))
            for k, v in (data or {}).items() if v is not None}
    body["access_token"] = token
    try:
        async with _client() as c:
            r = await c.post(f"{GRAPH}/{str(path).lstrip('/')}", data=body)
        try:
            return r.json()
        except ValueError:
            return {"error": {"message": f"HTTP {r.status_code}"}}
    except Exception as e:  # noqa: BLE001
        # Hết giờ đọc với lệnh ghi: KHÔNG gửi lại (có thể đã tạo rồi). Báo để kiểm tra trên Trình quản lý quảng cáo.
        return {"error": {"message": f"{type(e).__name__}: {e} (không rõ Meta đã nhận chưa: kiểm tra trước khi làm lại)"}}


async def _account(args, token):
    aid = str((args or {}).get("account_id") or "").strip().replace("act_", "")
    if not aid:
        d = await _get("me/adaccounts", {"fields": "account_id", "limit": 1}, token)
        if _errmsg(d):
            return None, None, _errmsg(d)
        data = (d or {}).get("data") or []
        if not data:
            return None, None, "Không thấy tài khoản quảng cáo nào"
        aid = data[0].get("account_id") or ""
    d = await _get(f"act_{aid}", {"fields": "currency,name,account_status"}, token)
    if _errmsg(d):
        return None, None, _errmsg(d)
    return f"act_{aid}", d, None


def _minor(amount: float, cur: str) -> int:
    return int(round(amount)) if cur.upper() in _OFFSET1 else int(round(amount * 100))


def _major(minor, cur: str) -> float:
    try:
        v = float(minor)
    except (TypeError, ValueError):
        return 0.0
    return v if cur.upper() in _OFFSET1 else v / 100


def _money(v: float, cur: str) -> str:
    return f"{v:,.0f}".replace(",", ".") + " " + cur


def _active_total(ctx, exclude: str = "") -> float:
    """Tổng ngân sách / ngày (đơn vị tiền chính) của các nhóm quảng cáo Star đang cho chạy."""
    tot = 0.0
    for o in _ledger(ctx).values():
        if o.get("kind") == "adset" and o.get("star_state") == "active" and o.get("id") != exclude:
            tot += float(o.get("daily_budget") or 0)
    return tot


def _note(ctx, obj: dict) -> None:
    with _LOCK:
        led = _ledger(ctx)
        cur = led.get(obj["id"], {})
        cur.update(obj)
        led[obj["id"]] = cur
        _write(_dir(ctx) / "ledger.json", led)


def _pid() -> str:
    return "dx_" + secrets.token_hex(5)


def _add_proposal(ctx, p: dict) -> dict:
    p = {"id": _pid(), "status": "pending", "created": _now(), **p}
    with _LOCK:
        items = _proposals(ctx)
        # Một đối tượng chỉ giữ MỘT đề xuất đang chờ: đề xuất mới thay đề xuất cũ.
        for x in items:
            if x.get("status") == "pending" and x.get("object_id") == p.get("object_id"):
                x["status"] = "replaced"
                x["closed"] = _now()
        items.append(p)
        _write(_dir(ctx) / "proposals.json", items[-400:])
    return p


# ---------------------------------------------------------------- công cụ cho cộng sự
async def t_pages(args, cctx):
    token = await _token()
    if not token:
        return "ERROR: " + (_check() or "")
    d = await _get("me/accounts", {"fields": "id,name", "limit": 100}, token)
    if _errmsg(d):
        return "ERROR: " + _errmsg(d) + " (cần quyền pages_show_list: đăng nhập lại thẻ Meta Ads)"
    return json.dumps([{"id": x.get("id"), "name": x.get("name")} for x in d.get("data") or []], ensure_ascii=False)


async def t_interests(args, cctx):
    token = await _token()
    if not token:
        return "ERROR: " + (_check() or "")
    q = str((args or {}).get("q") or "").strip()
    if not q:
        return "ERROR: thiếu q"
    d = await _get("search", {"type": "adinterest", "q": q, "limit": 12, "locale": "vi_VN"}, token)
    if _errmsg(d):
        return "ERROR: " + _errmsg(d)
    return json.dumps([{"id": x.get("id"), "name": x.get("name"), "audience_size": x.get("audience_size_upper_bound")}
                       for x in d.get("data") or []], ensure_ascii=False)


async def _resolve_page(page: str, token: str):
    page = str(page or "").strip()
    if re.fullmatch(r"\d{5,}", page):
        return page, None
    d = await _get("me/accounts", {"fields": "id,name", "limit": 100}, token)
    if _errmsg(d):
        return None, _errmsg(d)
    data = d.get("data") or []
    low = page.lower()
    hit = [x for x in data if (x.get("name") or "").lower() == low] or [x for x in data if low and low in (x.get("name") or "").lower()]
    if len(hit) != 1:
        return None, ("Không xác định được Fanpage '" + page + "'. Các trang có: " + ", ".join(x.get("name", "") for x in data[:30]))
    return hit[0]["id"], None


# ---------------------------------------------------------------- bài có sẵn trên Fanpage
_POST_FIELDS = ("id,message,created_time,full_picture,permalink_url,status_type,is_eligible_for_promotion,"
                "attachments{media_type,type,url,unshimmed_url,target{id}},"
                "reactions.summary(true).limit(0),comments.summary(true).limit(0),shares")


async def _page_token(page_id: str, token: str):
    """Đọc bài Fanpage cần mã truy cập của TRANG (lấy từ mã người dùng, có quyền pages_read_engagement)."""
    d = await _get(page_id, {"fields": "access_token,name"}, token)
    if _errmsg(d):
        return None, None, _errmsg(d)
    if not d.get("access_token"):
        return None, None, "Tài khoản Meta đang đăng nhập không quản lý Fanpage này"
    return d["access_token"], d.get("name", ""), None


def _post_kind(p: dict) -> str:
    att = ((p.get("attachments") or {}).get("data") or [{}])[0]
    mt = str(att.get("media_type") or "").lower()
    ty = str(att.get("type") or "").lower()
    if mt == "video" or "video" in ty:
        return "video"
    if ty in ("share", "link") or mt == "link":
        return "link"
    if mt in ("photo", "album") or ty.startswith("photo") or ty == "album":
        return "photo"
    return "text" if not p.get("full_picture") else "photo"


def _post_row(p: dict, page_id: str = "", page_name: str = "") -> dict:
    att = ((p.get("attachments") or {}).get("data") or [{}])[0]
    return {"id": p.get("id"), "page_id": page_id or str(p.get("id", "")).split("_")[0], "page": page_name,
            "created": p.get("created_time"), "message": str(p.get("message") or "")[:600],
            "picture": p.get("full_picture") or "", "permalink": p.get("permalink_url") or "", "kind": _post_kind(p),
            "link": (att.get("unshimmed_url") or att.get("url") or "") if _post_kind(p) == "link" else "",
            "video_id": ((att.get("target") or {}).get("id") or "") if _post_kind(p) == "video" else "",
            "reactions": ((p.get("reactions") or {}).get("summary") or {}).get("total_count", 0),
            "comments": ((p.get("comments") or {}).get("summary") or {}).get("total_count", 0),
            "shares": (p.get("shares") or {}).get("count", 0),
            "eligible": p.get("is_eligible_for_promotion") is not False}


async def page_posts(page: str, token: str, limit: int = 15):
    page_id, err = await _resolve_page(page, token)
    if err:
        return None, err
    ptok, pname, err = await _page_token(page_id, token)
    if err:
        return None, err
    d = await _get(f"{page_id}/posts", {"fields": _POST_FIELDS, "limit": max(1, min(50, int(limit or 15)))}, ptok)
    if _errmsg(d):
        return None, _errmsg(d) + " (cần quyền pages_read_engagement: Kết nối lại thẻ Meta Ads)"
    return [_post_row(p, page_id, pname) for p in d.get("data") or []], None


def _post_ref(s: str):
    """Từ mã hoặc link bài, trả (mã_trang hoặc '', mã_bài hoặc '', link pfbid hoặc '')."""
    s = str(s or "").strip()
    if re.fullmatch(r"\d{5,}_\d{5,}", s):
        a, b = s.split("_", 1)
        return a, b, ""
    if re.fullmatch(r"\d{5,}", s):
        return "", s, ""
    m = re.search(r"story_fbid=(\d+).*?[?&]id=(\d+)", s) or re.search(r"[?&]id=(\d+).*?story_fbid=(\d+)", s)
    if m:
        a, b = (m.group(2), m.group(1)) if "story_fbid=" in s.split("id=")[0] else (m.group(1), m.group(2))
        return a, b, ""
    m = re.search(r"/(?:posts|videos|reel|photos(?:/[^/]+)?)/(\d{5,})", s) or re.search(r"[?&]fbid=(\d{5,})", s)
    if m:
        return "", m.group(1), ""
    if "pfbid" in s or "facebook.com" in s or "fb.watch" in s:
        return "", "", s
    return "", "", ""


async def resolve_post(ref: str, page_id: str, token: str):
    """Trả (dữ liệu bài, lỗi). Nhận mã bài, pageid_postid hoặc link bài Facebook (cả link pfbid)."""
    pg, pid, link = _post_ref(ref)
    page_id = pg or page_id
    ptok, pname, err = await _page_token(page_id, token)
    if err:
        return None, err
    if pid:
        d = await _get(f"{page_id}_{pid}", {"fields": _POST_FIELDS}, ptok)
        if not _errmsg(d):
            return _post_row(d, page_id, pname), None
        # Link ảnh / video: mã trong link là mã ảnh / video, không phải mã bài. Tìm trong bài gần đây.
        link = link or str(ref)
    if not link:
        return None, f"Không hiểu mã / link bài '{ref}'"
    d = await _get(f"{page_id}/posts", {"fields": _POST_FIELDS, "limit": 100}, ptok)
    if _errmsg(d):
        return None, _errmsg(d)
    key = re.sub(r"[?#].*$", "", link).rstrip("/").split("/")[-1]
    for p in d.get("data") or []:
        row = _post_row(p, page_id, pname)
        if key and (key in (row["permalink"] or "") or key == row["video_id"] or key == str(row["id"]).split("_")[-1]):
            return row, None
    return None, (f"Không tìm thấy bài '{ref}' trong 100 bài gần nhất của Fanpage {pname}. Lấy mã bài bằng "
                  "star_ads_page_posts hoặc nhờ chủ chọn bài ở Phòng Marketing.")


async def t_page_posts(args, cctx):
    token = await _token()
    if not token:
        return "ERROR: " + (_check() or "")
    a = args or {}
    rows, err = await page_posts(a.get("page"), token, a.get("limit") or 15)
    if err:
        return "ERROR: " + err
    return json.dumps(rows, ensure_ascii=False)


def _targeting(t: dict, special: list) -> dict:
    t = t if isinstance(t, dict) else {}
    countries = [str(c).upper()[:2] for c in (t.get("countries") or ["VN"]) if str(c).strip()][:10] or ["VN"]
    out = {"geo_locations": {"countries": countries}}
    if special:
        # Quảng cáo hạng mục đặc biệt (tuyển dụng...): Meta không cho giới hạn tuổi / giới tính.
        out["age_min"], out["age_max"] = 18, 65
    else:
        try:
            out["age_min"] = max(18, min(65, int(t.get("age_min") or 18)))
            out["age_max"] = max(out["age_min"], min(65, int(t.get("age_max") or 65)))
        except (TypeError, ValueError):
            out["age_min"], out["age_max"] = 18, 65
        g = str(t.get("genders") or "all").lower()
        if g in ("male", "nam"):
            out["genders"] = [1]
        elif g in ("female", "nu", "nữ"):
            out["genders"] = [2]
    ints = []
    for x in (t.get("interests") or [])[:25]:
        if isinstance(x, dict) and str(x.get("id") or "").isdigit():
            ints.append({"id": str(x["id"]), "name": str(x.get("name") or "")[:80]})
        elif str(x).isdigit():
            ints.append({"id": str(x)})
    if ints:
        out["flexible_spec"] = [{"interests": ints}]
    out["targeting_automation"] = {"advantage_audience": 1 if t.get("advantage_audience") else 0}
    return out


def _iso(day: str, end: bool = False) -> str | None:
    day = str(day or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return None
    return f"{day}T{'23:59:00' if end else '00:00:00'}+0700"


async def t_create(args, cctx):
    """Tạo MỘT chiến dịch + MỘT nhóm quảng cáo + 1-5 quảng cáo, tất cả TẠM DỪNG. Tạo xong tự ghi đề xuất 'Bật chạy'."""
    ctx = _CTX["ctx"]
    token = await _token()
    if not token:
        return "ERROR: " + (_check() or "")
    a = args or {}
    goal = str(a.get("goal") or "").strip()
    if goal not in GOALS:
        return "ERROR: goal phải là một trong " + ", ".join(GOALS)
    G = GOALS[goal]
    name = str(a.get("name") or "").strip()[:150]
    if not name:
        return "ERROR: thiếu name (tên chiến dịch)"
    try:
        budget = float(a.get("daily_budget") or 0)
    except (TypeError, ValueError):
        budget = 0
    cfg = _config(ctx)
    if budget <= 0:
        return "ERROR: thiếu daily_budget (ngân sách mỗi ngày, đơn vị tiền chính của tài khoản, vd 200000 VND)"
    if budget > cfg["cap_adset"]:
        return (f"ERROR: ngân sách {budget:,.0f}/ngày vượt trần chủ đặt cho mỗi nhóm quảng cáo ({cfg['cap_adset']:,.0f}). "
                "Giảm ngân sách hoặc nhờ chủ nâng trần ở trang Tạo & tối ưu quảng cáo.")
    if _active_total(ctx) + budget > cfg["cap_total"]:
        return (f"ERROR: tổng ngân sách các nhóm Star đang chạy cộng thêm nhóm này vượt trần tổng mỗi ngày "
                f"({cfg['cap_total']:,.0f}). Đề xuất tạm dừng nhóm khác trước hoặc nhờ chủ nâng trần.")
    ads = [x for x in (a.get("ads") or []) if isinstance(x, dict)][:5]
    if not ads:
        return "ERROR: thiếu ads (1-5 mẫu quảng cáo)"
    special = [s for s in (a.get("special_ad_categories") or []) if s in _SPECIAL]
    act, acc, err = await _account(a, token)
    if err:
        return "ERROR: " + err
    cur = str(acc.get("currency") or "VND")
    page_id, err = await _resolve_page(a.get("page"), token)
    if err:
        return "ERROR: " + err
    start = _iso(a.get("start_date")) or (datetime.now(_VN) + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:00+0700")
    end = _iso(a.get("end_date"), end=True)
    rid = str(a.get("request_id") or "")[:40]
    # Kiểm mẫu quảng cáo trước khi tạo gì trên Meta.
    posts = {}
    for i, ad in enumerate(ads, 1):
        pref = str(ad.get("post_id") or "").strip()
        if G["need"] == "post" and not pref:
            return f"ERROR: mẫu {i}: mục tiêu tương tác cần post_id của bài Fanpage có sẵn"
        if pref:
            # Bài có sẵn: đọc bài trước, kiểm Meta có cho quảng cáo bài này không.
            row, err = await resolve_post(pref, page_id, token)
            if err:
                return f"ERROR: mẫu {i}: {err}"
            if not row["eligible"]:
                return f"ERROR: mẫu {i}: Meta không cho quảng cáo bài {row['id']} (bài đã chia sẻ lại, đã ẩn, hoặc vi phạm chính sách)"
            if row["page_id"] != page_id:
                return f"ERROR: mẫu {i}: bài {row['id']} không thuộc Fanpage chạy quảng cáo ({page_id})"
            if goal == "truy_cap" and row["kind"] != "link" and not str(ad.get("link") or "").startswith("https://"):
                return (f"ERROR: mẫu {i}: bài {row['id']} không có đường dẫn web; mục tiêu truy cập cần thêm link https:// "
                        "(Star chép nội dung + ảnh của bài sang mẫu mới gắn link này)")
            posts[i] = row
            continue
        if G["need"] != "post" and not (str(ad.get("image") or "").strip() and str(ad.get("message") or "").strip()):
            return f"ERROR: mẫu {i}: cần image (đường dẫn ảnh trong brain) và message (nội dung quảng cáo), hoặc post_id của bài có sẵn"
        if G["need"] == "image+link" and not str(ad.get("link") or "").startswith("https://"):
            return f"ERROR: mẫu {i}: mục tiêu truy cập cần link https://"
    made, log = [], []

    def fail(step, d):
        left = (" Đã tạo (đang TẠM DỪNG, chưa tiêu tiền): " + ", ".join(made)) if made else ""
        return f"ERROR: {step}: {_errmsg(d)}.{left} Sửa lỗi rồi gọi lại; bản nháp lỗi bỏ bằng star_ads_discard."

    camp = {"name": name, "objective": G["objective"], "status": "PAUSED", "special_ad_categories": special,
            "buying_type": "AUCTION", "is_adset_budget_sharing_enabled": "false"}
    if special:
        camp["special_ad_category_country"] = _targeting(a.get("targeting"), special)["geo_locations"]["countries"]
    d = await _post(f"{act}/campaigns", camp, token)
    if _errmsg(d):
        return fail("tạo chiến dịch", d)
    cid = d["id"]
    made.append("chiến dịch " + cid)
    _note(ctx, {"id": cid, "kind": "campaign", "name": name, "account": act, "currency": cur, "goal": goal,
                "request_id": rid, "star_state": "draft", "created": _now(), "children": []})
    aset = {"name": name + " - nhóm 1", "campaign_id": cid, "daily_budget": _minor(budget, cur), "billing_event": "IMPRESSIONS",
            "optimization_goal": G["opt"], "bid_strategy": "LOWEST_COST_WITHOUT_CAP", "status": "PAUSED",
            "targeting": _targeting(a.get("targeting"), special), "start_time": start}
    if end:
        aset["end_time"] = end
    if G["dest"]:
        aset["destination_type"] = G["dest"]
    if goal == "tin_nhan":
        aset["promoted_object"] = {"page_id": page_id}
    d = await _post(f"{act}/adsets", aset, token)
    if _errmsg(d):
        return fail("tạo nhóm quảng cáo", d)
    sid = d["id"]
    made.append("nhóm " + sid)
    _note(ctx, {"id": sid, "kind": "adset", "name": aset["name"], "account": act, "currency": cur, "campaign": cid,
                "daily_budget": budget, "request_id": rid, "star_state": "draft", "created": _now()})
    children = [sid]
    import image_gen
    for i, ad in enumerate(ads, 1):
        aname = str(ad.get("name") or f"{name} - mẫu {i}")[:150]
        how = ""
        row = posts.get(i)
        if row and (goal in ("tuong_tac", "nhan_dien") or (goal == "truy_cap" and row["kind"] == "link")):
            # Chạy thẳng bài gốc: giữ nguyên lượt thích, bình luận, chia sẻ của bài.
            spec = {"name": aname, "object_story_id": row["id"]}
            how = f" · chạy thẳng bài {row['id']}"
        elif row:
            # Meta không nhận bài có sẵn cho quảng cáo nhắn tin (và bài không có link cho mục tiêu truy cập): chép nội dung,
            # ảnh / video của bài sang mẫu mới. Lượt tương tác cũ của bài không đi theo.
            msg = str(ad.get("message") or row["message"] or "")[:2000]
            if goal == "tin_nhan":
                cta = {"type": "MESSAGE_PAGE", "value": {"app_destination": "MESSENGER"}}
            else:
                cta = {"type": "LEARN_MORE", "value": {"link": str(ad["link"])}}
            if row["kind"] == "video" and row["video_id"]:
                vd = {"video_id": row["video_id"], "message": msg, "call_to_action": cta}
                if row["picture"]:
                    vd["image_url"] = row["picture"]
                if ad.get("headline"):
                    vd["title"] = str(ad["headline"])[:200]
                spec = {"name": aname, "object_story_spec": {"page_id": page_id, "video_data": vd}}
            else:
                ld = {"message": msg, "call_to_action": cta,
                      "link": "https://fb.com/messenger_doc/" if goal == "tin_nhan" else str(ad["link"])}
                if row["picture"]:
                    ld["picture"] = row["picture"]
                if ad.get("headline"):
                    ld["name"] = str(ad["headline"])[:200]
                spec = {"name": aname, "object_story_spec": {"page_id": page_id, "link_data": ld}}
            how = f" · chép nội dung + {'video' if row['kind'] == 'video' else 'ảnh'} của bài {row['id']} (lượt tương tác cũ không đi theo)"
        else:
            ref = image_gen.read_reference_image(str(ad["image"]).strip(), vault_root=getattr(cctx, "vault_root", None))
            if not ref.get("ok"):
                return fail(f"mẫu {i}", {"error": {"message": str(ref.get("error"))}})
            b64 = ref["data_url"].split(";base64,", 1)[1]
            d = await _post(f"{act}/adimages", {"bytes": b64}, token)
            if _errmsg(d):
                return fail(f"tải ảnh mẫu {i}", d)
            ih = next(iter((d.get("images") or {}).values()), {}).get("hash")
            if not ih:
                return fail(f"tải ảnh mẫu {i}", {"error": {"message": "Meta không trả mã ảnh"}})
            link_data = {"message": str(ad["message"])[:2000], "image_hash": ih}
            if ad.get("headline"):
                link_data["name"] = str(ad["headline"])[:200]
            if goal == "tin_nhan":
                link_data["link"] = "https://fb.com/messenger_doc/"
                link_data["call_to_action"] = {"type": "MESSAGE_PAGE", "value": {"app_destination": "MESSENGER"}}
            elif goal == "truy_cap":
                link_data["link"] = str(ad["link"])
                link_data["call_to_action"] = {"type": "LEARN_MORE", "value": {"link": str(ad["link"])}}
            else:
                link_data["link"] = str(ad.get("link") or f"https://www.facebook.com/{page_id}")
            spec = {"name": aname, "object_story_spec": {"page_id": page_id, "link_data": link_data}}
        d = await _post(f"{act}/adcreatives", spec, token)
        if _errmsg(d):
            return fail(f"tạo nội dung mẫu {i}", d)
        crid = d["id"]
        d = await _post(f"{act}/ads", {"name": aname, "adset_id": sid, "creative": {"creative_id": crid}, "status": "PAUSED"}, token)
        if _errmsg(d):
            return fail(f"tạo quảng cáo mẫu {i}", d)
        made.append("quảng cáo " + d["id"])
        children.append(d["id"])
        _note(ctx, {"id": d["id"], "kind": "ad", "name": aname, "account": act, "campaign": cid, "adset": sid,
                    "creative": crid, "post": (row or {}).get("id", ""), "request_id": rid, "star_state": "draft",
                    "created": _now()})
        log.append(f"- Mẫu {i}: {aname} (quảng cáo {d['id']}){how}")
    _note(ctx, {"id": cid, "children": children})
    p = _add_proposal(ctx, {"action": "activate", "object_id": cid, "object_name": name, "account": act, "request_id": rid,
                            "daily_budget": budget, "currency": cur,
                            "reason": "Chạy chiến dịch vừa tạo: " + G["name"] + ", " + _money(budget, cur) + "/ngày"})
    return ("ĐÃ TẠO BẢN NHÁP (TẠM DỪNG, chưa tiêu tiền) trên tài khoản " + act + f" ({acc.get('name', '')}):\n"
            f"- Chiến dịch {cid}: {name} | mục tiêu {G['name']}\n- Nhóm quảng cáo {sid}: {_money(budget, cur)}/ngày, "
            f"bắt đầu {start[:10]}{', kết thúc ' + end[:10] if end else ', không đặt ngày kết thúc'}\n" + "\n".join(log) +
            f"\nĐã ghi đề xuất {p['id']} 'Bật chạy': chủ bấm Duyệt thì quảng cáo mới chạy. Xem trước trên Trình quản lý quảng cáo: "
            f"https://adsmanager.facebook.com/adsmanager/manage/campaigns?act={act[4:]}&selected_campaign_ids={cid}")


async def _object(oid: str, token: str):
    return await _get(oid, {"fields": "id,name,status,effective_status,daily_budget,lifetime_budget,account_id,campaign_id,adset_id"}, token)


def _kind(o: dict) -> str:
    if o.get("adset_id"):
        return "ad"
    if o.get("campaign_id"):
        return "adset"
    return "campaign"


async def t_propose(args, cctx):
    ctx = _CTX["ctx"]
    token = await _token()
    if not token:
        return "ERROR: " + (_check() or "")
    items = [x for x in ((args or {}).get("items") or []) if isinstance(x, dict)][:15]
    if not items:
        return "ERROR: thiếu items"
    rid = str((args or {}).get("request_id") or "")[:40]
    cfg = _config(ctx)
    led = _ledger(ctx)
    out = []
    for x in items:
        act = str(x.get("action") or "")
        oid = str(x.get("object_id") or "").strip()
        reason = str(x.get("reason") or "").strip()[:600]
        if act not in ACTIONS or not re.fullmatch(r"\d{5,}", oid):
            out.append(f"- {oid or '?'}: bỏ qua (action phải là {', '.join(ACTIONS)}; object_id là số)")
            continue
        if not reason:
            out.append(f"- {oid}: bỏ qua (thiếu reason kèm số liệu)")
            continue
        o = await _object(oid, token)
        if _errmsg(o):
            out.append(f"- {oid}: không đọc được ({_errmsg(o)})")
            continue
        kind = _kind(o)
        p = {"action": act, "object_id": oid, "object_name": o.get("name", ""), "object_kind": kind,
             "account": "act_" + str(o.get("account_id") or ""), "request_id": rid, "reason": reason,
             "from_status": o.get("effective_status") or o.get("status")}
        if act == "activate":
            if (led.get(oid) or {}).get("kind") != "campaign":
                out.append(f"- {oid}: 'activate' chỉ dùng cho chiến dịch do Star tạo; chiến dịch khác dùng 'resume'")
                continue
        if act == "budget":
            if kind == "ad":
                out.append(f"- {oid}: quảng cáo không có ngân sách riêng; đề xuất ở nhóm quảng cáo hoặc chiến dịch")
                continue
            if not o.get("daily_budget"):
                out.append(f"- {oid}: không dùng ngân sách ngày (có thể là ngân sách trọn đời hoặc ngân sách ở cấp khác)")
                continue
            acc = await _get(p["account"], {"fields": "currency"}, token)
            cur = str((acc or {}).get("currency") or "VND")
            try:
                new = float(x.get("new_daily_budget") or 0)
            except (TypeError, ValueError):
                new = 0
            if new <= 0:
                out.append(f"- {oid}: thiếu new_daily_budget")
                continue
            if new > cfg["cap_adset"] and kind == "adset":
                out.append(f"- {oid}: {new:,.0f}/ngày vượt trần mỗi nhóm ({cfg['cap_adset']:,.0f})")
                continue
            p.update({"currency": cur, "old_daily_budget": _major(o.get("daily_budget"), cur), "new_daily_budget": new})
        pr = _add_proposal(ctx, p)
        out.append(f"- {pr['id']}: {ACTIONS[act]} {kind} {oid} ({o.get('name', '')})" +
                   (f" {p['old_daily_budget']:,.0f} → {p['new_daily_budget']:,.0f} {p['currency']}/ngày" if act == "budget" else ""))
    return "ĐỀ XUẤT ĐÃ GHI (chờ chủ duyệt, CHƯA thay đổi gì trên Meta):\n" + "\n".join(out)


async def t_discard(args, cctx):
    """Lưu trữ (ARCHIVED) bản nháp Star tạo và CHƯA TỪNG chạy. Không đụng chiến dịch khác."""
    ctx = _CTX["ctx"]
    token = await _token()
    if not token:
        return "ERROR: " + (_check() or "")
    cid = str((args or {}).get("campaign_id") or "").strip()
    o = _ledger(ctx).get(cid) or {}
    if o.get("kind") != "campaign":
        return "ERROR: chỉ bỏ được chiến dịch do Star tạo (campaign_id trong kết quả star_ads_create)"
    if o.get("star_state") != "draft":
        return "ERROR: chiến dịch này đã từng chạy, không bỏ bằng công cụ; đề xuất 'pause' thay vào đó"
    d = await _post(cid, {"status": "ARCHIVED"}, token)
    if _errmsg(d):
        return "ERROR: " + _errmsg(d)
    _note(ctx, {"id": cid, "star_state": "discarded"})
    with _LOCK:
        items = _proposals(ctx)
        for x in items:
            if x.get("status") == "pending" and x.get("object_id") == cid:
                x["status"], x["closed"] = "replaced", _now()
        _write(_dir(ctx) / "proposals.json", items)
    return f"Đã lưu trữ bản nháp chiến dịch {cid}."


async def t_list(args, cctx):
    ctx = _CTX["ctx"]
    rid = str((args or {}).get("request_id") or "")
    ps = [p for p in _proposals(ctx) if not rid or p.get("request_id") == rid][-30:]
    led = [o for o in _ledger(ctx).values() if o.get("kind") == "campaign" and (not rid or o.get("request_id") == rid)]
    return json.dumps({"campaigns_star_created": led, "proposals": ps}, ensure_ascii=False, default=str)


# ---------------------------------------------------------------- thực hiện đề xuất (chỉ qua nút của chủ)
async def apply_proposal(ctx, pid: str) -> dict:
    token = await _token()
    if not token:
        return {"ok": False, "error": _check() or "chưa kết nối"}
    with _LOCK:
        items = _proposals(ctx)
        p = next((x for x in items if x.get("id") == pid), None)
        if not p or p.get("status") != "pending":
            return {"ok": False, "error": "Đề xuất không còn chờ duyệt"}
        p["status"] = "applying"
        _write(_dir(ctx) / "proposals.json", items)
    cfg = _config(ctx)
    led = _ledger(ctx)
    oid, act = p["object_id"], p["action"]
    done, err = [], None
    try:
        if act == "activate":
            c = led.get(oid) or {}
            sets = [x for x in c.get("children", []) if (led.get(x) or {}).get("kind") == "adset"]
            add = sum(float((led.get(s) or {}).get("daily_budget") or 0) for s in sets)
            if _active_total(ctx) + add > cfg["cap_total"]:
                raise RuntimeError(f"vượt trần tổng mỗi ngày ({cfg['cap_total']:,.0f}): tạm dừng nhóm khác hoặc nâng trần")
            # Con trước, chiến dịch sau: chiến dịch bật cuối cùng nên lỗi giữa chừng thì chưa có gì chạy.
            for x in [y for y in c.get("children", []) if y not in sets] + sets + [oid]:
                d = await _post(x, {"status": "ACTIVE"}, token)
                if _errmsg(d):
                    raise RuntimeError(f"{x}: {_errmsg(d)}")
                done.append(x)
            for x in sets + [oid] + c.get("children", []):
                _note(ctx, {"id": x, "star_state": "active"})
        elif act in ("pause", "resume"):
            if act == "resume" and (led.get(oid) or {}).get("kind") == "adset":
                b = float((led.get(oid) or {}).get("daily_budget") or 0)
                if _active_total(ctx, exclude=oid) + b > cfg["cap_total"]:
                    raise RuntimeError(f"vượt trần tổng mỗi ngày ({cfg['cap_total']:,.0f})")
            d = await _post(oid, {"status": "PAUSED" if act == "pause" else "ACTIVE"}, token)
            if _errmsg(d):
                raise RuntimeError(_errmsg(d))
            done.append(oid)
            if oid in led:
                _note(ctx, {"id": oid, "star_state": "paused" if act == "pause" else "active"})
        elif act == "budget":
            new, cur = float(p["new_daily_budget"]), p.get("currency") or "VND"
            if p.get("object_kind") == "adset" and new > cfg["cap_adset"]:
                raise RuntimeError(f"vượt trần mỗi nhóm ({cfg['cap_adset']:,.0f})")
            if (led.get(oid) or {}).get("star_state") == "active":
                if _active_total(ctx, exclude=oid) + new > cfg["cap_total"]:
                    raise RuntimeError(f"vượt trần tổng mỗi ngày ({cfg['cap_total']:,.0f})")
            d = await _post(oid, {"daily_budget": _minor(new, cur)}, token)
            if _errmsg(d):
                raise RuntimeError(_errmsg(d))
            done.append(oid)
            if oid in led:
                _note(ctx, {"id": oid, "daily_budget": new})
    except Exception as e:  # noqa: BLE001
        err = str(e)[:500]
    with _LOCK:
        items = _proposals(ctx)
        p = next((x for x in items if x.get("id") == pid), p)
        p["status"] = "failed" if err else "applied"
        p["closed"] = _now()
        p["result"] = ("Lỗi: " + err + ((" (đã đổi: " + ", ".join(done) + ")") if done else "")) if err else "Xong: " + ", ".join(done)
        _write(_dir(ctx) / "proposals.json", items)
    return {"ok": not err, "proposal": p, "error": err}


def reject_proposal(ctx, pid: str) -> dict:
    with _LOCK:
        items = _proposals(ctx)
        p = next((x for x in items if x.get("id") == pid), None)
        if not p or p.get("status") != "pending":
            return {"ok": False, "error": "Đề xuất không còn chờ duyệt"}
        p["status"], p["closed"] = "rejected", _now()
        _write(_dir(ctx) / "proposals.json", items)
    return {"ok": True, "proposal": p}


async def perms() -> dict:
    token = await _token()
    if not token:
        return {"connected": False, "granted": [], "missing": NEED_SCOPES}
    d = await _get("me/permissions", {}, token)
    granted = [x.get("permission") for x in (d.get("data") or []) if x.get("status") == "granted"] if isinstance(d, dict) else []
    return {"connected": True, "granted": granted, "missing": [s for s in NEED_SCOPES if s not in granted],
            "error": _errmsg(d)}


_CTX = {"ctx": None}


def register(ctx):
    _CTX["ctx"] = ctx
    try:
        ensure_scopes()
    except Exception:  # noqa: BLE001
        pass
    ctx.register_tool(
        name="star_ads_pages", min_mode="safe", check_fn=_check, handler=t_pages,
        description="Liệt kê Fanpage (id, tên) mà tài khoản Meta Ads dùng được để chạy quảng cáo.",
        schema={"type": "object", "properties": {}})
    ctx.register_tool(
        name="star_ads_page_posts", min_mode="safe", check_fn=_check, handler=t_page_posts,
        description=("Liệt kê bài mới nhất của một Fanpage để chạy quảng cáo bài có sẵn: mã bài (dùng làm post_id), ngày đăng, "
                     "nội dung, ảnh, link bài, loại (photo/video/link/text), lượt cảm xúc / bình luận / chia sẻ, eligible "
                     "(Meta có cho quảng cáo không)."),
        schema={"type": "object", "properties": {"page": {"type": "string", "description": "Fanpage: id hoặc tên"},
                                                 "limit": {"type": "integer", "description": "Số bài, mặc định 15, tối đa 50"}},
                "required": ["page"]})
    ctx.register_tool(
        name="star_ads_find_interests", min_mode="safe", check_fn=_check, handler=t_interests,
        description="Tìm sở thích nhắm mục tiêu của Meta theo từ khoá (trả id, tên, quy mô) để đưa vào targeting.interests.",
        schema={"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]})
    ctx.register_tool(
        name="star_ads_create", min_mode="safe", check_fn=_check, handler=t_create,
        description=("Tạo BẢN NHÁP quảng cáo Meta: 1 chiến dịch + 1 nhóm quảng cáo + 1-5 mẫu quảng cáo, TẤT CẢ Ở TRẠNG THÁI TẠM "
                     "DỪNG (không tiêu tiền). Tạo xong tự ghi đề xuất 'Bật chạy' chờ CHỦ duyệt; cộng sự không tự bật được. "
                     "goal: tin_nhan (quảng cáo nhắn tin Messenger), truy_cap (web, cần link), tuong_tac (đẩy bài Fanpage có "
                     "sẵn, bắt buộc post_id), nhan_dien (tiếp cận). Mỗi mẫu là MẪU MỚI (image + message) HOẶC BÀI CÓ SẴN "
                     "(post_id = mã hoặc link bài của chính Fanpage chạy quảng cáo). Bài có sẵn: tương tác, nhận diện và "
                     "truy cập (bài có link) chạy thẳng bài gốc, giữ lượt tương tác; tin nhắn và truy cập (bài không link, "
                     "phải kèm link) thì Star chép nội dung + ảnh / video của bài sang mẫu mới vì Meta không nhận bài gốc. "
                     "daily_budget theo đơn vị tiền chính của tài khoản (VND). Ngân sách vượt trần chủ đặt sẽ bị từ chối. "
                     "Quảng cáo tuyển dụng / việc làm: đặt special_ad_categories=[\"EMPLOYMENT\"] (Meta khi đó bỏ giới hạn "
                     "tuổi, giới tính). Gọi MỘT lần cho mỗi chiến dịch; lỗi thì đọc thông báo, sửa, không gọi lặp mù."),
        schema={"type": "object", "properties": {
            "request_id": {"type": "string", "description": "Mã yêu cầu Phòng Marketing (mk_...) để chủ thấy ở đúng yêu cầu"},
            "account_id": {"type": "string", "description": "act_<id>; bỏ trống = tài khoản đầu tiên"},
            "name": {"type": "string", "description": "Tên chiến dịch"},
            "goal": {"type": "string", "enum": list(GOALS)},
            "daily_budget": {"type": "number", "description": "Ngân sách mỗi ngày của nhóm quảng cáo, vd 200000"},
            "start_date": {"type": "string", "description": "YYYY-MM-DD (giờ VN); bỏ trống = ngay khi được bật"},
            "end_date": {"type": "string", "description": "YYYY-MM-DD; nên đặt để quảng cáo tự dừng"},
            "page": {"type": "string", "description": "Fanpage chạy quảng cáo: id hoặc đúng tên"},
            "special_ad_categories": {"type": "array", "items": {"type": "string", "enum": sorted(_SPECIAL)}},
            "targeting": {"type": "object", "properties": {
                "countries": {"type": "array", "items": {"type": "string"}, "description": "Mã nước, mặc định [\"VN\"]"},
                "age_min": {"type": "integer"}, "age_max": {"type": "integer"},
                "genders": {"type": "string", "enum": ["all", "male", "female"]},
                "interests": {"type": "array", "items": {"type": "object"}, "description": "[{id, name}] từ star_ads_find_interests"},
                "advantage_audience": {"type": "boolean", "description": "Cho Meta tự mở rộng đối tượng"}}},
            "ads": {"type": "array", "items": {"type": "object", "properties": {
                "name": {"type": "string"}, "message": {"type": "string", "description": "Nội dung chính (văn bản quảng cáo)"},
                "headline": {"type": "string"}, "image": {"type": "string", "description": "Đường dẫn ảnh trong brain, vd attachments/abc.png"},
                "link": {"type": "string"}, "post_id": {"type": "string", "description": "Mã bài (pageid_postid từ star_ads_page_posts) hoặc link bài Fanpage có sẵn"}}}}},
            "required": ["name", "goal", "daily_budget", "page", "ads"]})
    ctx.register_tool(
        name="star_ads_propose", min_mode="safe", check_fn=_check, handler=t_propose,
        description=("GHI ĐỀ XUẤT thay đổi quảng cáo để CHỦ duyệt (không thay đổi gì trên Meta). action: activate (bật chiến "
                     "dịch Star tạo), pause, resume, budget (đổi ngân sách / ngày của nhóm quảng cáo hoặc chiến dịch, kèm "
                     "new_daily_budget). Mỗi mục bắt buộc có reason nêu số liệu làm căn cứ."),
        schema={"type": "object", "properties": {
            "request_id": {"type": "string"},
            "items": {"type": "array", "items": {"type": "object", "properties": {
                "action": {"type": "string", "enum": list(ACTIONS)}, "object_id": {"type": "string"},
                "new_daily_budget": {"type": "number"}, "reason": {"type": "string"}},
                "required": ["action", "object_id", "reason"]}}},
            "required": ["items"]})
    ctx.register_tool(
        name="star_ads_discard", min_mode="safe", check_fn=_check, handler=t_discard,
        description="Bỏ (lưu trữ) một bản nháp chiến dịch do Star tạo và CHƯA TỪNG chạy, vd khi chủ yêu cầu làm lại.",
        schema={"type": "object", "properties": {"campaign_id": {"type": "string"}}, "required": ["campaign_id"]})
    ctx.register_tool(
        name="star_ads_list", min_mode="readonly", handler=t_list,
        description="Xem các chiến dịch Star đã tạo và các đề xuất (chờ duyệt / đã làm / bị từ chối), lọc theo request_id.",
        schema={"type": "object", "properties": {"request_id": {"type": "string"}}})

    async def h_page(request, c=None):
        return await _page(ctx, request)

    async def h_save(request, c=None):
        form = await request.form()
        try:
            a, t = float(form.get("cap_adset") or 0), float(form.get("cap_total") or 0)
        except (TypeError, ValueError):
            a = t = 0
        if a <= 0 or t <= 0 or a > t:
            return await _page(ctx, request, "Trần không hợp lệ: số dương, trần mỗi nhóm không lớn hơn trần tổng. Chưa lưu.")
        with _LOCK:
            raw = _read(_dir(ctx) / "config.json", {})
            raw.update({"cap_adset": a, "cap_total": t})
            _write(_dir(ctx) / "config.json", raw)
        return await _page(ctx, request, "Đã lưu trần ngân sách.")

    def h_list(request, c=None):
        rid = request.query_params.get("request") or ""
        ps = [p for p in _proposals(ctx) if not rid or p.get("request_id") == rid]
        return {"ok": True, "proposals": ps[-60:], "caps": _config(ctx), "active_total": _active_total(ctx),
                "connected": bool(_connected_id())}

    async def h_posts(request, c=None):
        # Ô chọn bài có sẵn ở Phòng Marketing: không có page thì trả danh sách Fanpage, có page thì trả bài mới nhất.
        token = await _token()
        if not token:
            return {"ok": False, "error": _check()}
        page = request.query_params.get("page") or ""
        if not page:
            d = await _get("me/accounts", {"fields": "id,name,picture{url}", "limit": 100}, token)
            if _errmsg(d):
                return {"ok": False, "error": _errmsg(d)}
            return {"ok": True, "pages": [{"id": x.get("id"), "name": x.get("name"),
                                           "picture": ((x.get("picture") or {}).get("data") or {}).get("url", "")}
                                          for x in d.get("data") or []]}
        ref = request.query_params.get("ref") or ""
        if ref:
            pid, err = await _resolve_page(page, token)
            row, err = (None, err) if err else await resolve_post(ref, pid, token)
            return {"ok": not err, "error": err, "posts": [row] if row else []}
        try:
            lim = int(request.query_params.get("limit") or 20)
        except ValueError:
            lim = 20
        rows, err = await page_posts(page, token, lim)
        return {"ok": not err, "error": err, "posts": rows or []}

    async def h_apply(request, c=None):
        b = await _form_or_json(request)
        return await apply_proposal(ctx, str(b.get("id") or ""))

    async def h_reject(request, c=None):
        b = await _form_or_json(request)
        return reject_proposal(ctx, str(b.get("id") or ""))

    ctx.register_http("", h_page, methods=("GET",))
    ctx.register_http("save", h_save, methods=("POST",))
    ctx.register_http("proposals", h_list, methods=("GET",))
    ctx.register_http("posts", h_posts, methods=("GET",))
    ctx.register_http("apply", h_apply, methods=("POST",))
    ctx.register_http("reject", h_reject, methods=("POST",))


async def _form_or_json(request) -> dict:
    try:
        if "json" in (request.headers.get("content-type") or ""):
            return await request.json()
        return dict(await request.form())
    except Exception:  # noqa: BLE001
        return {}


_ST = {"pending": ("Chờ duyệt", "#c77700"), "applied": ("Đã làm", "#2e9d5b"), "failed": ("Lỗi", "#c0392b"),
       "rejected": ("Đã từ chối", "#6b7280"), "replaced": ("Đã thay", "#6b7280"), "applying": ("Đang làm", "#2563eb")}


async def _page(ctx, request, msg: str = ""):
    from starlette.responses import HTMLResponse
    e = html.escape
    cfg = _config(ctx)
    pm = await perms()
    if not pm["connected"]:
        perm = '<p class="bad">Chưa đăng nhập Meta Ads. Vào <b>Kết nối</b> &gt; thẻ Meta Ads để đăng nhập.</p>'
    elif pm["missing"]:
        perm = ('<p class="bad">Còn thiếu quyền: <b>' + e(", ".join(pm["missing"])) + '</b>. Thêm các quyền này vào app Meta '
                '(developers.facebook.com &gt; app &gt; Trường hợp sử dụng &gt; Tạo &amp; quản lý quảng cáo bằng Marketing API, '
                'và Quản lý mọi thứ trên Trang), rồi vào <b>Kết nối</b> &gt; thẻ Meta Ads &gt; <b>Kết nối lại</b> và chấp nhận '
                'toàn bộ quyền. Chưa đủ quyền thì Star chỉ đọc được số liệu.</p>')
    else:
        perm = '<p class="ok">Đã đủ quyền tạo và chỉnh quảng cáo.</p>'
    rows = []
    for p in reversed(_proposals(ctx)[-80:]):
        lab, col = _ST.get(p.get("status"), (p.get("status"), "#6b7280"))
        what = ACTIONS.get(p.get("action"), p.get("action"))
        if p.get("action") == "budget":
            what += f": {p.get('old_daily_budget', 0):,.0f} → {p.get('new_daily_budget', 0):,.0f} {p.get('currency', '')}"
        btn = (f'<button data-a="apply" data-id="{e(p["id"])}">Duyệt</button> <button class="sec" data-a="reject" data-id="{e(p["id"])}">Từ chối</button>'
               if p.get("status") == "pending" else e(p.get("result") or ""))
        rows.append(f'<tr><td><span class="st" style="background:{col}">{e(lab)}</span></td><td><b>{e(what)}</b><br>'
                    f'{e(p.get("object_name") or "")} <small>({e(p.get("object_id") or "")})</small><br><small>{e(p.get("reason") or "")}</small>'
                    f'</td><td><small>{e(p.get("request_id") or "")}</small></td><td>{btn}</td></tr>')
    camps = [o for o in _ledger(ctx).values() if o.get("kind") == "campaign"]
    crow = "".join(f'<tr><td>{e(o.get("name", ""))}<br><small>{e(o["id"])}</small></td><td>{e(GOALS.get(o.get("goal"), {}).get("name", ""))}</td>'
                   f'<td>{e({"draft": "Nháp (tạm dừng)", "active": "Đang chạy", "paused": "Tạm dừng", "discarded": "Đã bỏ"}.get(o.get("star_state"), ""))}</td>'
                   f'<td><small>{e(o.get("request_id") or "")}</small></td></tr>' for o in reversed(camps[-40:]))
    body = f"""<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tạo &amp; tối ưu quảng cáo · Star OS</title><style>
:root{{color-scheme:light dark;--bg:#0f1117;--card:#171a22;--line:#2a2f3a;--text:#e8eaf0;--muted:#9aa3b2;--acc:#ff7a1a}}
@media (prefers-color-scheme:light){{:root{{--bg:#f6f7f9;--card:#fff;--line:#e2e5ea;--text:#1b1e24;--muted:#5d6675}}}}
body{{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
main{{max-width:960px;margin:0 auto;padding:24px 16px 60px}}h1{{font-size:22px;margin:0 0 4px}}.lead{{color:var(--muted);margin:0 0 18px}}
section{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px;margin:0 0 14px;overflow-x:auto}}h2{{font-size:16px;margin:0 0 8px}}
label{{display:inline-flex;flex-direction:column;gap:4px;margin:0 12px 8px 0;font-size:12.5px;color:var(--muted)}}
input{{padding:8px 10px;border-radius:9px;border:1px solid var(--line);background:var(--bg);color:var(--text);font:inherit;width:180px}}
button{{padding:7px 14px;border-radius:9px;border:0;background:var(--acc);color:#fff;font:inherit;font-weight:600;cursor:pointer}}button.sec{{background:transparent;color:var(--text);border:1px solid var(--line)}}
table{{width:100%;border-collapse:collapse}}td{{border-top:1px solid var(--line);padding:9px 6px;vertical-align:top}}small{{color:var(--muted)}}
.st{{display:inline-block;color:#fff;font-size:11.5px;padding:2px 8px;border-radius:999px;white-space:nowrap}}.bad{{color:#e0a100}}.ok{{color:#2e9d5b}}.msg{{padding:8px 12px;border-radius:9px;background:rgba(255,122,26,.12)}}
</style></head><body><main><h1>Tạo &amp; tối ưu quảng cáo</h1>
<p class="lead">Cộng sự chỉ tạo bản nháp TẠM DỪNG và ghi đề xuất. Bật chạy, tạm dừng, đổi ngân sách chỉ thực hiện khi bạn bấm <b>Duyệt</b> ở đây hoặc trong Phòng Marketing.</p>
{f'<p class="msg">{e(msg)}</p>' if msg else ''}
<section><h2>Quyền Meta</h2>{perm}</section>
<section><h2>Trần ngân sách</h2><form method="post" action="save">
<label>Tối đa mỗi nhóm quảng cáo / ngày<input name="cap_adset" type="number" min="1" step="1000" value="{cfg['cap_adset']:.0f}"></label>
<label>Tối đa tổng mỗi ngày (các nhóm Star đang chạy)<input name="cap_total" type="number" min="1" step="1000" value="{cfg['cap_total']:.0f}"></label>
<button>Lưu</button></form><small>Theo đơn vị tiền của tài khoản quảng cáo (VND). Hiện các nhóm Star đang chạy tổng {_active_total(ctx):,.0f}/ngày. Chiến dịch bạn tự tạo trên Trình quản lý không tính vào trần tổng.</small></section>
<section><h2>Đề xuất</h2><table>{''.join(rows) or '<tr><td>Chưa có đề xuất nào.</td></tr>'}</table></section>
<section><h2>Chiến dịch Star đã tạo</h2><table>{crow or '<tr><td>Chưa có.</td></tr>'}</table></section>
</main><script>
document.querySelectorAll("button[data-a]").forEach(function(b){{b.onclick=function(){{
  if(b.dataset.a==="apply"&&!window.confirm("Thực hiện đề xuất này trên tài khoản quảng cáo thật?"))return;
  b.disabled=true;var fd=new FormData();fd.append("id",b.dataset.id);
  fetch(b.dataset.a,{{method:"POST",body:fd,credentials:"same-origin"}}).then(function(r){{return r.json()}}).then(function(d){{
    if(!d.ok)alert(d.error||"Lỗi");location.reload();}}).catch(function(){{alert("Lỗi mạng");location.reload();}});
}};}});
</script></body></html>"""
    return HTMLResponse(body)
