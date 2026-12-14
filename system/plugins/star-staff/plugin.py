"""Star OS - Cổng Nhân viên: nhân viên chăm sóc khách đăng nhập riêng, chỉ thấy tin nhắn / Lead của kênh được giao.

Plugin riêng của bản fork, không sửa file nào của bản gốc (đăng nhập của chủ giữ nguyên).

- Tài khoản nhân viên (state/star-staff/staff.json): tên, tên đăng nhập, mật khẩu băm PBKDF2 (cùng hàm băm của Star),
  các tài khoản kênh (Fanpage / Zalo) được giao, quyền Lead, khoá / mở.
- Cổng /ext/star-staff/nv (public ở hàng rào đăng nhập của Star, nên MỌI đường /nv/* tự kiểm phiên nhân viên):
  cookie `star_staff` HttpOnly + Secure + SameSite=Lax (POST còn qua hàng rào Origin của Star), chỉ gửi cho /ext/star-staff/nv; phiên lưu dạng băm SHA-256;
  khoá 15 phút sau 5 lần sai. Mỗi thao tác trên một hội thoại kiểm hội thoại đó thuộc kênh được giao.
- Việc thật gọi thẳng các hàm của Hộp thư Star (cùng tiến trình) nên nhân viên có đúng các tính năng của chủ: trả lời
  (tin ghi tên nhân viên), gửi file, ghi chú, thẻ, AI gợi ý, AI / tôi trả lời, đã xong...
- Phân công (assign.json): hội thoại -> nhân viên. Nhật ký thao tác (log.jsonl) để chủ xem năng suất từng người.
- Trang quản lý của chủ (cần đăng nhập Star): /ext/star-staff/staff, /save, /delete, /assignments, /assign, /olist.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path

_LOCK = threading.Lock()
_CTX: dict = {}
COOKIE = "star_staff"
NV_PATH = "/ext/star-staff/nv"
SESSION_TTL = 7 * 86400
MAX_FAIL, LOCK_SEC = 5, 15 * 60
_FAILS: dict = {}           # (ip|user) -> [count, first_ts]
_ROUTES: dict = {}          # (method, path) -> endpoint của app Star


# ---------------------------------------------------------------- lưu trữ
def _dir() -> Path:
    d = Path(getattr(_CTX.get("ctx"), "state_dir", None) or "/data/state") / "star-staff"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read(name: str, default):
    try:
        return json.loads((_dir() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(name: str, data) -> None:
    p = _dir() / name
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _staff() -> list:
    d = _read("staff.json", [])
    return d if isinstance(d, list) else []


def _clip(v, n: int) -> str:
    return str(v or "").strip()[:n]


def _log(staff: dict, action: str, **kw) -> None:
    try:
        rec = {"t": int(time.time()), "staff": staff.get("id"), "action": action}
        rec.update({k: v for k, v in kw.items() if v not in (None, "")})
        with open(_dir() / "log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _hash(pw: str, salt: str = "") -> tuple:
    try:
        import config as cfgmod  # noqa: PLC0415
        return cfgmod.hash_password(pw, salt or None)
    except Exception:  # noqa: BLE001
        salt = salt or secrets.token_hex(16)
        return hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("utf-8"), 120_000).hex(), salt


# Quyền thêm, chủ tích cho từng người. Vai trò "Quản lý" = gợi ý tích sẵn tất cả; quyền thật là danh sách đã tích.
PERMS = [
    ("lead", "Xem, tạo, cập nhật Lead"),
    ("assign", "Giao hội thoại cho người khác"),
    ("tpl", "Thêm, sửa mẫu tin nhắn"),
    ("bulk", "Gửi hàng loạt"),
    ("bot", "Bật / tắt bot AI của kênh được giao"),
    ("team", "Quản lý nhân viên trong kênh của mình (thêm, sửa, khoá, xem năng suất)"),
]
_PKEYS = [k for k, _ in PERMS]
ROLES = {"nhanvien": "Nhân viên", "quanly": "Quản lý"}


def _perms(s: dict) -> list:
    if isinstance(s.get("perms"), list):
        return [k for k in s["perms"] if k in _PKEYS]
    return ["lead"] if s.get("lead", True) else []     # tài khoản tạo trước khi có ô quyền


def _can(s: dict, p: str) -> bool:
    return p in _perms(s)


def _pub(s: dict) -> dict:
    d = {k: s.get(k) for k in ("id", "name", "username", "accounts", "active", "created", "last_seen", "created_by")}
    d.update(role=s.get("role") or "nhanvien", perms=_perms(s), lead="lead" in _perms(s))
    return d


# ---------------------------------------------------------------- phiên nhân viên
def _sessions() -> dict:
    d = _read("sessions.json", {})
    return d if isinstance(d, dict) else {}


def _tok_hash(tok: str) -> str:
    return hashlib.sha256(tok.encode("utf-8")).hexdigest()


def _new_session(sid: str) -> str:
    tok = secrets.token_urlsafe(32)
    now = int(time.time())
    with _LOCK:
        ss = {k: v for k, v in _sessions().items() if v.get("exp", 0) > now}
        ss[_tok_hash(tok)] = {"sid": sid, "exp": now + SESSION_TTL}
        _write("sessions.json", ss)
    return tok


def _drop_sessions(sid: str = "", tok: str = "") -> None:
    with _LOCK:
        ss = _sessions()
        if tok:
            ss.pop(_tok_hash(tok), None)
        if sid:
            ss = {k: v for k, v in ss.items() if v.get("sid") != sid}
        _write("sessions.json", ss)


def _me(request) -> dict | None:
    tok = request.cookies.get(COOKIE, "")
    if not tok or len(tok) > 100:
        return None
    s = _sessions().get(_tok_hash(tok))
    if not s or s.get("exp", 0) < time.time():
        return None
    st = next((x for x in _staff() if x.get("id") == s.get("sid")), None)
    if not st or not st.get("active", True):
        return None
    now = int(time.time())
    if now - int(st.get("last_seen") or 0) > 120:
        with _LOCK:
            items = _staff()
            for x in items:
                if x.get("id") == st["id"]:
                    x["last_seen"] = now
            _write("staff.json", items)
    return st


def _ip(request) -> str:
    try:
        import security_log  # noqa: PLC0415
        return security_log.client_ip(request)
    except Exception:  # noqa: BLE001
        return request.client.host if request.client else "?"


def _locked(key: str) -> bool:
    f = _FAILS.get(key)
    return bool(f and f[0] >= MAX_FAIL and time.time() - f[1] < LOCK_SEC)


def _fail(key: str) -> None:
    f = _FAILS.get(key)
    if not f or time.time() - f[1] > LOCK_SEC:
        f = [0, time.time()]
    f[0] += 1
    _FAILS[key] = f


# ---------------------------------------------------------------- gọi Hộp thư của Star (cùng tiến trình)
def _app():
    m = sys.modules.get("main")
    return getattr(m, "app", None)


def _endpoint(method: str, path: str):
    k = (method, path)
    if k not in _ROUTES:
        app = _app()
        for r in getattr(app, "routes", []) or []:
            if getattr(r, "path", None) == path and method in (getattr(r, "methods", None) or ()):
                _ROUTES[k] = r.endpoint
                break
    return _ROUTES.get(k)


async def _call(method: str, path: str, **kw):
    fn = _endpoint(method, path)
    if not fn:
        return {"ok": False, "error": "Star chưa sẵn sàng, thử lại sau."}
    r = fn(**kw)
    if hasattr(r, "__await__"):
        r = await r
    body = getattr(r, "body", None)
    if body is not None and not isinstance(r, dict):
        try:
            return json.loads(body)
        except ValueError:
            return {"ok": False, "error": "Lỗi máy chủ"}
    return r


async def _accounts() -> list:
    try:
        import star_marketing  # noqa: PLC0415
        d = await star_marketing.mk_inbox_accounts()
        return d.get("accounts") or []
    except Exception:  # noqa: BLE001
        return []


async def _my_accounts(st: dict) -> list:
    allowed = set(st.get("accounts") or [])
    return [a for a in await _accounts() if a.get("key") in allowed]


def _conv(cid) -> dict | None:
    try:
        import conversations  # noqa: PLC0415
        return conversations.chi_tiet(int(cid))
    except Exception:  # noqa: BLE001
        return None


def _conv_ok(st: dict, cid) -> dict | None:
    c = _conv(cid)
    if c and str(c.get("channel_account_id") or "") in set(st.get("accounts") or []):
        return c
    return None


def _assign() -> dict:
    d = _read("assign.json", {})
    return d if isinstance(d, dict) else {}


def _set_assign(cid: int, sid: str) -> None:
    with _LOCK:
        a = _assign()
        if sid:
            a[str(cid)] = sid
        else:
            a.pop(str(cid), None)
        _write("assign.json", a)


def _names() -> dict:
    return {s["id"]: s.get("name") or s.get("username") for s in _staff()}


# ---------------------------------------------------------------- danh sách hội thoại (dùng chung chủ / nhân viên)
_LIST_ARGS = ("channel", "bot_id", "account_id", "q", "mode", "status", "chat_type", "sort", "who", "tags_any",
              "tags_none", "last_by", "brain", "kind", "network")


async def _list(q, keys: list, me_id: str = "") -> dict:
    """GET /conversations với account_ids ép trong `keys`; `assign` = mine | none | <staff id> lọc theo phân công."""
    want = [k for k in str(q.get("account_ids") or "").split(",") if k in keys] or keys
    if not want:
        return {"ok": True, "items": [], "total": 0}
    assign = str(q.get("assign") or "")
    limit = max(1, min(int(q.get("limit") or 60) if str(q.get("limit") or "").isdigit() else 60, 500))
    kw = {k: str(q.get(k) or "") for k in _LIST_ARGS}
    for k in ("tag", "has_contact", "pinned", "has_phone", "brief", "offset"):
        v = str(q.get(k) or "0")
        kw[k] = int(v) if v.isdigit() else 0
    kw.update(account_ids=",".join(want), account_id="", brain="", channels=0, date_from=str(q.get("from") or ""), date_to=str(q.get("to") or ""),
              limit=500 if assign else limit)
    d = await _call("GET", "/conversations", **kw)
    if not isinstance(d, dict):
        return {"ok": False, "items": []}
    amap, names = _assign(), _names()
    items = d.get("items") or []
    if assign:
        target = me_id if assign == "mine" else ("" if assign == "none" else assign)
        items = [c for c in items if amap.get(str(c.get("id")), "") == target]
        d["total"] = len(items)
        items = items[:limit]
    for c in items:
        sid = amap.get(str(c.get("id")), "")
        c["assignee"], c["assignee_name"] = sid, names.get(sid, "")
    d["items"] = items
    for k in ("channels", "accounts", "bots"):
        d.pop(k, None)
    return d


# ---------------------------------------------------------------- Lead (dùng plugin star-clients đã nạp)
def _clients_mod():
    for k, m in list(sys.modules.items()):
        if k.startswith("javis_plugin_") and k.endswith("star_clients") and hasattr(m, "add_lead"):
            return m
    return None


async def _my_clients(st: dict) -> set:
    return {a.get("client") for a in await _my_accounts(st) if a.get("client")}


# ---------------------------------------------------------------- trang cổng nhân viên
def _page(st: dict | None, msg: str = "") -> str:
    import html as H  # noqa: PLC0415
    head = ('<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex"><title>Star · Nhân viên</title>'
            '<link rel="stylesheet" href="/static/fonts/fonts.css?v=1"><link rel="stylesheet" href="/static/style.css?v=186">'
            '<link rel="stylesheet" href="/static/star-palette.css?v=1">'
            '<script>try{var t=localStorage.getItem("javis.theme");if(t==="light")document.documentElement.setAttribute("data-theme","light");'
            'var p=localStorage.getItem("javis.palette");if(p)document.documentElement.setAttribute("data-palette",p)}catch(e){}</script>'
            '<style>body{margin:0;background:var(--bg);color:var(--text);font-family:var(--font-sans,system-ui,sans-serif)}'
            '.nv-top{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 16px;border-bottom:1px solid var(--border);background:var(--bg2)}'
            '.nv-top b{font-size:16px}.nv-top span{color:var(--text2);font-size:13.5px}.nv-top form{margin:0}'
            '.nv-top button,.nv-login button{padding:8px 14px;border-radius:10px;border:1px solid var(--border);background:var(--bg2);color:var(--text);font:inherit;cursor:pointer}'
            '.nv-main{padding:14px 16px}.nv-login{max-width:360px;margin:12vh auto;padding:26px;border-radius:18px;border:1px solid var(--border);background:var(--bg2);display:flex;flex-direction:column;gap:12px}'
            '.nv-login h1{margin:0;font-size:22px}.nv-login p{margin:0;color:var(--text2);font-size:13.5px}.nv-login label{display:flex;flex-direction:column;gap:4px;font-size:13px;color:var(--text2)}'
            '.nv-login input{padding:10px 12px;border-radius:10px;border:1px solid var(--border);background:var(--bg);color:var(--text);font:inherit;font-size:15px}'
            '.nv-login button{background:var(--accent-solid,var(--accent));color:var(--on-accent,#fff);border:0;font-weight:700;padding:11px}'
            '.nv-err{padding:8px 12px;border-radius:10px;background:color-mix(in srgb,#e5484d 14%,transparent);color:#c8303a;font-size:13.5px}</style></head><body>')
    if not st:
        err = f'<div class="nv-err">{H.escape(msg)}</div>' if msg else ""
        return head + ('<form class="nv-login" method="post" action="' + NV_PATH + '/login"><h1>Star · Nhân viên</h1>'
                       '<p>Đăng nhập để trả lời khách và chăm sóc Lead của kênh được giao.</p>' + err +
                       '<label>Tên đăng nhập<input name="username" autocomplete="username" required autofocus></label>'
                       '<label>Mật khẩu<input name="password" type="password" autocomplete="current-password" required></label>'
                       '<button type="submit">Đăng nhập</button></form></body></html>')
    me = {"id": st["id"], "name": st.get("name") or st.get("username"), "lead": _can(st, "lead"), "perms": _perms(st),
          "role": st.get("role") or "nhanvien",
          "base": NV_PATH + "/api/"}
    return head + ('<header class="nv-top"><div><b>Star · Nhân viên</b> <span>' + H.escape(me["name"]) + '</span></div>'
                   '<form method="post" action="' + NV_PATH + '/logout"><button type="submit">Đăng xuất</button></form></header>'
                   '<main class="nv-main"><div id="root"></div></main>'
                   '<script>window.STAR_STAFF=' + json.dumps(me, ensure_ascii=False).replace("</", "<\\/") + ';</script>'
                   '<script src="/static/vendor/lucide-icons.js?v=20"></script><script src="/static/icons.js?v=3"></script>'
                   '<script src="/static/ht-media.js?v=4"></script><script src="/static/star-marketing.js?v=' + str(int(time.time()) // 3600) + '"></script>'
                   '<script>window.t=window.t||function(k){return k};localStorage.setItem("mktTab",localStorage.getItem("nvTab")||"tuvan");'
                   'window.StarMarketing.render(document.getElementById("root"));</script></body></html>')


def _html(s: str, status: int = 200):
    from starlette.responses import HTMLResponse  # noqa: PLC0415
    r = HTMLResponse(s, status_code=status)
    r.headers["Cache-Control"] = "no-store"
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["Referrer-Policy"] = "same-origin"
    return r


def _json(d, status: int = 200):
    from starlette.responses import JSONResponse  # noqa: PLC0415
    r = JSONResponse(d, status_code=status)
    r.headers["Cache-Control"] = "no-store"
    return r


def _deny():
    return _json({"ok": False, "error": "Phiên đăng nhập đã hết, tải lại trang để đăng nhập.", "auth_required": True}, 401)


async def _form(request) -> dict:
    try:
        if "json" in (request.headers.get("content-type") or ""):
            b = await request.json()
            return b if isinstance(b, dict) else {}
        f = await request.form()
        return {k: (f.getlist(k) if k == "accounts" else f.get(k)) for k in f.keys()}
    except Exception:  # noqa: BLE001
        return {}


def _secure(request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "") == "https"


def _lst(v) -> list:
    return [str(x) for x in (v if isinstance(v, list) else ([v] if v not in (None, "") else [])) if str(x)]


def _save(b: dict, actor: dict | None) -> dict:
    """Thêm / sửa một tài khoản. actor=None là chủ (được hết). actor là quản lý: chỉ sửa nhân viên thường trong
    kênh của mình, chỉ giao kênh của mình, chỉ cho quyền mình đang có (trừ quyền quản lý nhân viên)."""
    sid = _clip(b.get("id"), 20)
    name = _clip(b.get("name"), 60)
    user = _clip(b.get("username"), 40).lower()
    pw = str(b.get("password") or "").strip()
    accs = _lst(b.get("accounts"))[:100]
    if "perms" in b:
        perms = [k for k in _lst(b.get("perms")) if k in _PKEYS]
    else:
        perms = ["lead"] if str(b.get("lead") or "1") in ("1", "true", "True") else []
    role = str(b.get("role") or "nhanvien")
    role = role if role in ROLES else "nhanvien"
    if actor is not None:
        role = "nhanvien"
        own = set(actor.get("accounts") or [])
        if not set(accs) <= own:
            return {"ok": False, "error": "Chỉ giao được các kênh bạn đang phụ trách."}
        allowed = set(_perms(actor)) - {"team"}
        if not set(perms) <= allowed:
            return {"ok": False, "error": "Chỉ cho được những quyền bạn đang có (trừ quyền quản lý nhân viên)."}
    if not re.fullmatch(r"[a-z0-9._-]{3,40}", user or ""):
        return {"ok": False, "error": "Tên đăng nhập 3-40 ký tự: chữ thường không dấu, số, dấu chấm, gạch."}
    if not name:
        return {"ok": False, "error": "Chưa nhập tên."}
    if pw and len(pw) < 8:
        return {"ok": False, "error": "Mật khẩu cần ít nhất 8 ký tự."}
    with _LOCK:
        items = _staff()
        if any(x.get("username") == user and x.get("id") != sid for x in items):
            return {"ok": False, "error": "Tên đăng nhập này đã có người dùng."}
        st = next((x for x in items if x.get("id") == sid), None) if sid else None
        if sid and st is None:
            return {"ok": False, "error": "Không còn tài khoản này."}
        if st is not None and actor is not None:
            mgr = {"id": actor["id"], "accounts": actor.get("accounts") or []}
            if st["id"] == actor["id"] or (st.get("role") or "nhanvien") != "nhanvien" or not (
                    set(st.get("accounts") or []) <= set(mgr["accounts"]) and (st.get("accounts") or st.get("created_by") == actor["id"])):
                return {"ok": False, "error": "Bạn không quản lý tài khoản này."}
        if st is None:
            if len(pw) < 8:
                return {"ok": False, "error": "Mật khẩu cần ít nhất 8 ký tự."}
            st = {"id": "nv_" + secrets.token_hex(4), "created": int(time.time()), "active": True,
                  "created_by": actor["id"] if actor else "owner"}
            items.append(st)
        if pw:
            st["pw_hash"], st["salt"] = _hash(pw)
        was_active = st.get("active", True)
        old = (sorted(_perms(st)), sorted(st.get("accounts") or []), st.get("role"))
        st.update(name=name, username=user, accounts=accs, perms=perms, role=role)
        st.pop("lead", None)
        if "active" in b:
            st["active"] = str(b.get("active")) in ("1", "true", "True")
        _write("staff.json", items)
    if pw or (was_active and not st.get("active", True)):
        _drop_sessions(sid=st["id"])     # đổi mật khẩu / khoá thì đăng xuất mọi thiết bị của người đó
    return {"ok": True, "staff": _pub(st), "changed": old != (sorted(perms), sorted(accs), role)}


# ---------------------------------------------------------------- đăng ký
def register(ctx):
    _CTX["ctx"] = ctx
    from starlette.responses import RedirectResponse  # noqa: PLC0415

    # ---- cổng nhân viên (public ở hàng rào của Star, tự kiểm phiên) ----
    async def nv_page(request, c=None):
        return _html(_page(_me(request)))

    async def nv_login(request, c=None):
        b = await _form(request)
        user = _clip(b.get("username"), 60).lower()
        pw = str(b.get("password") or "")
        ip = _ip(request)
        if _locked("ip:" + ip) or _locked("u:" + user):
            return _html(_page(None, "Sai quá nhiều lần. Thử lại sau 15 phút."), 429)
        st = next((x for x in _staff() if x.get("username") == user), None)
        good = False
        if st and st.get("active", True) and st.get("pw_hash"):
            h, _s = _hash(pw.strip(), st.get("salt") or "")
            good = hmac.compare_digest(h, st["pw_hash"])
        else:
            _hash(pw or "x")   # tốn công như ca đúng, để không đoán được tên đăng nhập qua thời gian trả lời
        if not good:
            _fail("ip:" + ip)
            _fail("u:" + user)
            return _html(_page(None, "Sai tên đăng nhập hoặc mật khẩu, hoặc tài khoản đang bị khoá."), 401)
        _FAILS.pop("u:" + user, None)
        tok = _new_session(st["id"])
        _log(st, "login", ip=ip)
        r = RedirectResponse(NV_PATH, status_code=303)
        r.set_cookie(COOKIE, tok, max_age=SESSION_TTL, path=NV_PATH, httponly=True, secure=_secure(request), samesite="lax")
        return r

    async def nv_logout(request, c=None):
        _drop_sessions(tok=request.cookies.get(COOKIE, ""))
        r = RedirectResponse(NV_PATH, status_code=303)
        r.delete_cookie(COOKIE, path=NV_PATH)
        return r

    async def nv_accounts(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        return _json({"ok": True, "accounts": await _my_accounts(st)})

    async def nv_clients(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        mine = await _my_clients(st)
        try:
            cl = json.loads((Path(getattr(ctx, "state_dir", "/data/state")) / "star-clients" / "clients.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cl = []
        return _json({"ok": True, "clients": [{"id": x.get("id"), "name": x.get("name"), "accounts": []} for x in cl if x.get("id") in mine]})

    async def nv_list(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        return _json(await _list(request.query_params, [a["key"] for a in await _my_accounts(st)], st["id"]))

    async def nv_messages(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        q = request.query_params
        cv = _conv_ok(st, q.get("id") or 0)
        if not cv:
            return _json({"ok": False, "error": "Không có quyền xem hội thoại này"}, 403)
        d = await _call("GET", "/conversations/{conv_id}/messages", conv_id=int(cv["id"]),
                        limit=min(int(q.get("limit") or 80) if str(q.get("limit") or "").isdigit() else 80, 200),
                        before=0, after=0, read=1 if q.get("read") == "1" else 0)
        if isinstance(d, dict) and d.get("conversation"):
            sid = _assign().get(str(cv["id"]), "")
            d["conversation"]["assignee"], d["conversation"]["assignee_name"] = sid, _names().get(sid, "")
        return _json(d)

    async def nv_tags(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        if request.method == "POST":
            b = await _form(request)
            d = await _call("POST", "/conversations/tags", name=_clip(b.get("name"), 40), color=_clip(b.get("color"), 20))
            return _json(d)
        return _json(await _call("GET", "/conversations/tags"))

    async def nv_templates(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        import star_marketing  # noqa: PLC0415
        if request.method != "POST":
            return _json(await star_marketing.mk_templates())
        if not _can(st, "tpl"):
            return _json({"ok": False, "error": "Tài khoản này không được sửa mẫu tin."}, 403)
        b = await _form(request)
        ok_cl = await _my_clients(st) | {""}
        if str(b.get("client") or "") not in ok_cl:
            return _json({"ok": False, "error": "Chỉ lưu mẫu cho khách hàng của kênh bạn được giao (hoặc dùng chung)."}, 403)
        tid = str(b.get("id") or "")
        if tid:
            cur = next((x for x in ((await star_marketing.mk_templates()).get("templates") or []) if x.get("id") == tid), None)
            if not cur or str(cur.get("client") or "") not in ok_cl:
                return _json({"ok": False, "error": "Không có quyền với mẫu này."}, 403)

        class _Req:   # mk_template_save chỉ đọc await request.json()
            async def json(self):
                return b
        r = await star_marketing.mk_template_save(_Req())
        if isinstance(r, dict) and r.get("ok"):
            _log(st, "tpl_delete" if b.get("delete") else "tpl_save", tpl=tid or (r.get("template") or {}).get("id"))
        return _json(r) if isinstance(r, dict) else r

    def _peers(st: dict) -> list:
        """Người có chung ít nhất một kênh với `st` (để giao việc / xem tên người phụ trách)."""
        mine = set(st.get("accounts") or [])
        return [s for s in _staff() if s["id"] == st["id"] or mine & set(s.get("accounts") or [])]

    async def nv_assignments(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        return _json({"ok": True, "staff": [{"id": s["id"], "name": s.get("name") or s.get("username"), "active": s.get("active", True)} for s in _peers(st)]})

    # ---- bot AI của kênh được giao (quyền "bot") ----
    def _bot_keys(b: dict) -> list:
        out = []
        for a in b.get("accounts") or []:
            if isinstance(a, dict):
                out.append(f"{a.get('channel')}:{a.get('id')}")
            else:
                out.append(str(a))
        return out

    async def nv_bots(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        if not _can(st, "bot"):
            return _json({"ok": False, "error": "Tài khoản này không quản lý bot."}, 403)
        mine = set(st.get("accounts") or [])
        d = await _call("GET", "/chatbots", brain="")
        bots = d.get("bots") if isinstance(d, dict) else d
        out = []
        for b in bots or []:
            keys = _bot_keys(b)
            if not mine & set(keys):
                continue
            lo = b.get("loi_luot")
            out.append({"id": b.get("id"), "name": b.get("name"), "enabled": bool(b.get("enabled")), "accounts": keys,
                        "agent_name": b.get("agent_name") or "", "muc_quyen": b.get("muc_quyen") or "",
                        "loi_luot": (str(lo.get("loi") or lo.get("error") or "") if isinstance(lo, dict) else str(lo or ""))[:200] or None,
                        "can": set(keys) <= mine})
        return _json({"ok": True, "bots": out})

    async def nv_bot(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        if not _can(st, "bot"):
            return _json({"ok": False, "error": "Tài khoản này không quản lý bot."}, 403)
        b = await _form(request)
        bid = _clip(b.get("id"), 40)
        d = await _call("GET", "/chatbots", brain="")
        bots = d.get("bots") if isinstance(d, dict) else d
        bot = next((x for x in bots or [] if x.get("id") == bid), None)
        if not bot or not set(_bot_keys(bot)) <= set(st.get("accounts") or []):
            return _json({"ok": False, "error": "Bot này trực cả kênh bạn không được giao, nhờ chủ bật / tắt."}, 403)
        on = "0" if str(b.get("on")) in ("0", "false") else "1"
        r = await _call("POST", "/chatbots/{bot_id}/enable", bot_id=bid, on=on)
        if isinstance(r, dict) and r.get("ok"):
            _log(st, "bot_on" if on == "1" else "bot_off", bot=bid)
        return _json(r)

    # ---- quản lý nhân viên (quyền "team") ----
    def _manages(mgr: dict, s: dict) -> bool:
        if s["id"] == mgr["id"] or (s.get("role") or "nhanvien") != "nhanvien":
            return False
        accs = set(s.get("accounts") or [])
        return accs <= set(mgr.get("accounts") or []) and (bool(accs) or s.get("created_by") == mgr["id"])

    async def nv_team(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        if not _can(st, "team"):
            return _json({"ok": False, "error": "Tài khoản này không quản lý nhân viên."}, 403)
        mine = [s for s in _staff() if _manages(st, s)]
        ids = {s["id"] for s in mine}
        stt = _stats7()
        return _json({"ok": True, "staff": [_pub(s) for s in mine], "portal": NV_PATH, "perm_list": PERMS, "manager": True,
                      "stats": {"week": {k: v for k, v in stt["week"].items() if k in ids},
                                "assigned": {k: v for k, v in stt["assigned"].items() if k in ids}}})

    async def nv_team_save(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        if not _can(st, "team"):
            return _json({"ok": False, "error": "Tài khoản này không quản lý nhân viên."}, 403)
        b = await _form(request)
        r = _save(b, st)
        if r.get("ok"):
            _log(st, "team_save", target=r["staff"]["id"])
        return _json(r, 200 if r.get("ok") else 400)

    async def nv_act(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        b = await _form(request)
        cv = _conv_ok(st, b.get("id") or 0)
        if not cv:
            return _json({"ok": False, "error": "Không có quyền với hội thoại này"}, 403)
        cid, a = int(cv["id"]), str(b.get("action") or "")
        if a == "reply":
            from routes import conversations as rc  # noqa: PLC0415
            r = await rc.owner_reply(cid, str(b.get("text") or ""), sender_name=st.get("name") or st.get("username"))
            if r.get("ok"):
                _log(st, "reply", conv=cid)
                if not _assign().get(str(cid)):
                    _set_assign(cid, st["id"])      # trả lời cuộc chưa ai nhận thì tự nhận
            return _json(r, 200 if r.get("ok") else 400)
        if a == "send-file":
            f = b.get("file")
            if not hasattr(f, "read"):
                return _json({"ok": False, "error": "Thiếu file"}, 400)
            d = await _call("POST", "/conversations/{conv_id}/send-file", conv_id=cid, file=f, text=str(b.get("text") or ""))
            if d.get("ok"):
                _log(st, "file", conv=cid)
            return _json(d)
        if a == "assign":
            to = str(b.get("to") or "")
            cur = _assign().get(str(cid), "")
            if _can(st, "assign"):
                acc = str(cv.get("channel_account_id") or "")
                tgt = next((s for s in _staff() if s["id"] == to), None) if to else None
                if to and (not tgt or not tgt.get("active", True) or acc not in (tgt.get("accounts") or [])):
                    return _json({"ok": False, "error": "Người này không được giao kênh của hội thoại."}, 403)
            else:
                if to not in ("", st["id"]):
                    return _json({"ok": False, "error": "Tài khoản này không được giao hội thoại cho người khác."}, 403)
                if cur and cur != st["id"]:
                    return _json({"ok": False, "error": "Hội thoại đang do người khác phụ trách."}, 403)
            _set_assign(cid, to)
            _log(st, "assign", conv=cid, to=to)
            return _json({"ok": True, "assignee": to})
        simple = {
            "note": ("/conversations/{conv_id}/note", {"note": _clip(b.get("note"), 4000)}),
            "contact": ("/conversations/{conv_id}/contact", {"field": _clip(b.get("field"), 10), "value": _clip(b.get("value"), 120)}),
            "tags": ("/conversations/{conv_id}/tags", {"tag_id": int(b.get("tag_id") or 0), "on": _clip(b.get("on"), 2)}),
            "pin": ("/conversations/{conv_id}/pin", {"pinned": _clip(b.get("pinned"), 2)}),
            "hide": ("/conversations/{conv_id}/hide", {"hidden": _clip(b.get("hidden"), 2)}),
            "mode": ("/conversations/{conv_id}/mode", {"mode": _clip(b.get("mode"), 10)}),
            "ai": ("/conversations/{conv_id}/ai", {"on": _clip(b.get("on"), 2)}),
            "unread": ("/conversations/{conv_id}/unread", {}),
            "ai-reply": ("/conversations/{conv_id}/ai-reply", {"mode": "draft", "instruction": _clip(b.get("instruction"), 2000),
                                                               "stream": "", "private_to": ""}),
        }
        if a not in simple:
            return _json({"ok": False, "error": "Thao tác không hợp lệ"}, 400)
        if a == "mode" and simple[a][1]["mode"] not in ("ai", "human"):
            return _json({"ok": False, "error": "Chế độ không hợp lệ"}, 400)
        path, kw = simple[a]
        d = await _call("POST", path, conv_id=cid, **kw)
        if isinstance(d, dict) and d.get("ok") is not False and a in ("note", "contact", "hide", "mode"):
            _log(st, a, conv=cid)
        return _json(d)

    async def nv_leads(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        m = _clients_mod()
        if not m or not _can(st, "lead"):
            return _json({"ok": True, "leads": []})
        mine = await _my_clients(st)
        q = request.query_params
        cl = q.get("client", "")
        rows = [l for l in m.list_leads(ctx, cl if cl in mine else "", q.get("status", ""), 0, q.get("q", "")) if l.get("client") in mine]
        return _json({"ok": True, "leads": [m._pub(l) for l in rows[:500]]})

    async def nv_stats(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        m = _clients_mod()
        mine = await _my_clients(st)
        return _json({"ok": True, "clients": [x for x in (m.stats(ctx) if m else []) if x.get("id") in mine]})

    async def nv_lead(request, c=None):
        st = _me(request)
        if not st:
            return _deny()
        if not _can(st, "lead"):
            return _json({"ok": False, "error": "Tài khoản này không được sửa Lead."}, 403)
        m = _clients_mod()
        if not m:
            return _json({"ok": False, "error": "Sổ Lead chưa sẵn sàng."}, 503)
        b = await _form(request)
        mine = await _my_clients(st)
        who = st.get("name") or st.get("username")
        if b.get("action") == "add":
            accs = {a["raw"]: a for a in await _my_accounts(st)}
            client = str(b.get("client") or "")
            if not client and b.get("account") in accs:
                client = accs[b["account"]].get("client") or ""
            if client not in mine:
                return _json({"ok": False, "error": "Chỉ tạo Lead cho khách hàng của kênh bạn được giao."}, 403)
            a = {k: str(b.get(k) or "") for k in ("full_name", "phone", "need", "program", "channel", "chat_ref", "province", "birth_year")}
            a.update(client=client, account=str(b.get("account") or "") if b.get("account") in accs else "",
                     source=_clip(b.get("source"), 40) or "Nhân viên", note=("NV " + who + ": " + _clip(b.get("note"), 600)).strip(": "))
            r = m.add_lead(ctx, a)
            if r.get("ok"):
                _log(st, "lead_add", lead=(r.get("lead") or {}).get("id"))
            return _json(r)
        lid = str(b.get("id") or "")
        cur = next((l for l in m.list_leads(ctx, "", "", 0, "") if l.get("id") == lid), None)
        if not cur or cur.get("client") not in mine:
            return _json({"ok": False, "error": "Không có quyền với Lead này."}, 403)
        note = _clip(b.get("note"), 800)
        r = m.update_lead(ctx, lid, str(b.get("status") or ""), ("NV " + who + ": " + note) if note else "", "")
        if r.get("ok"):
            _log(st, "lead_update", lead=lid, status=str(b.get("status") or ""))
        return _json(r)

    P = dict(public=True)
    ctx.register_http("nv", nv_page, methods=("GET",), **P)
    ctx.register_http("nv/login", nv_login, methods=("POST",), **P)
    ctx.register_http("nv/logout", nv_logout, methods=("POST",), **P)
    ctx.register_http("nv/api/accounts", nv_accounts, methods=("GET",), **P)
    ctx.register_http("nv/api/clients", nv_clients, methods=("GET",), **P)
    ctx.register_http("nv/api/list", nv_list, methods=("GET",), **P)
    ctx.register_http("nv/api/messages", nv_messages, methods=("GET",), **P)
    ctx.register_http("nv/api/tags", nv_tags, methods=("GET", "POST"), **P)
    ctx.register_http("nv/api/templates", nv_templates, methods=("GET", "POST"), **P)
    ctx.register_http("nv/api/bots", nv_bots, methods=("GET",), **P)
    ctx.register_http("nv/api/bot", nv_bot, methods=("POST",), **P)
    ctx.register_http("nv/api/team", nv_team, methods=("GET",), **P)
    ctx.register_http("nv/api/team-save", nv_team_save, methods=("POST",), **P)
    ctx.register_http("nv/api/staff", nv_assignments, methods=("GET",), **P)
    ctx.register_http("nv/api/act", nv_act, methods=("POST",), **P)
    ctx.register_http("nv/api/leads", nv_leads, methods=("GET",), **P)
    ctx.register_http("nv/api/stats", nv_stats, methods=("GET",), **P)
    ctx.register_http("nv/api/lead", nv_lead, methods=("POST",), **P)

    # ---- trang quản lý của chủ (cần đăng nhập Star) ----
    def _stats7() -> dict:
        out, since = {}, time.time() - 7 * 86400
        try:
            with open(_dir() / "log.jsonl", encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("t", 0) < since:
                        continue
                    o = out.setdefault(r.get("staff"), {"reply": 0, "lead_add": 0, "lead_update": 0, "convs": set()})
                    if r.get("action") in ("reply", "file"):
                        o["reply"] += 1
                        o["convs"].add(r.get("conv"))
                    elif r.get("action") in ("lead_add", "lead_update"):
                        o[r["action"]] += 1
        except OSError:
            pass
        amap = _assign()
        for sid, o in out.items():
            o["convs"] = len(o["convs"])
        counts = {}
        for v in amap.values():
            counts[v] = counts.get(v, 0) + 1
        return {"week": out, "assigned": counts}

    async def o_staff(request, c=None):
        return {"ok": True, "staff": [_pub(s) for s in _staff()], "stats": _stats7(), "portal": NV_PATH, "perm_list": PERMS}

    async def o_save(request, c=None):
        return _save(await _form(request), None)

    async def o_delete(request, c=None):
        b = await _form(request)
        sid = _clip(b.get("id"), 20)
        with _LOCK:
            items = [x for x in _staff() if x.get("id") != sid]
            _write("staff.json", items)
            a = {k: v for k, v in _assign().items() if v != sid}
            _write("assign.json", a)
        _drop_sessions(sid=sid)
        return {"ok": True}

    async def o_assignments(request, c=None):
        return {"ok": True, "assign": _assign(), "staff": [{"id": s["id"], "name": s.get("name") or s.get("username"), "active": s.get("active", True)} for s in _staff()]}

    async def o_assign(request, c=None):
        b = await _form(request)
        cid = int(b.get("id") or 0)
        to = _clip(b.get("to"), 20)
        if not _conv(cid):
            return {"ok": False, "error": "Không có hội thoại này"}
        if to and to not in _names():
            return {"ok": False, "error": "Không có nhân viên này"}
        _set_assign(cid, to)
        return {"ok": True, "assignee": to}

    async def o_list(request, c=None):
        keys = [a["key"] for a in await _accounts()]
        return await _list(request.query_params, keys, "")

    ctx.register_http("staff", o_staff, methods=("GET",))
    ctx.register_http("save", o_save, methods=("POST",))
    ctx.register_http("delete", o_delete, methods=("POST",))
    ctx.register_http("assignments", o_assignments, methods=("GET",))
    ctx.register_http("assign", o_assign, methods=("POST",))
    ctx.register_http("olist", o_list, methods=("GET",))
