"""Star OS - Nick Facebook cá nhân: tiện ích Chrome gợi ý câu chữ cho nhiều nick Facebook cá nhân, mỗi nick một bot Star.

Cách chạy (mỗi nick một hồ sơ Chrome riêng, người dùng tự đăng nhập Facebook trong hồ sơ đó):
- Chủ thêm nick ở /ext/star-fbnick/ và chọn bot trả lời cho nick qua một tài khoản kênh "API nội bộ" của Star
  (bot ở mức Chỉ đọc / Đọc tài liệu). Bộ não, tài liệu, giọng nói là của bot đó, nên các nick không lẫn kiến thức.
- Chủ bấm "Mã ghép" (8 ký tự, 15 phút). Trong hồ sơ Chrome của nick, tiện ích nhập mã -> nhận khoá riêng của nick
  (lưu băm SHA-256 ở đây). Ghép lại thì khoá cũ hết hiệu lực.
- Trên Facebook, tiện ích hiện nút Star cạnh ô đang gõ. Người dùng bấm -> Star soạn gợi ý bằng bot của nick ->
  người dùng đọc, sửa, bấm "Chèn vào ô" rồi TỰ bấm Gửi / Đăng của Facebook.

Không làm (cố ý): tự đăng, tự bấm, tự cuộn, quét bài / trang cá nhân, đọc cookie / mật khẩu, nghỉ giả người thật.
Tiện ích chỉ đọc đoạn chữ người dùng đang xem (bài + bình luận cạnh ô gõ, hoặc đoạn họ bôi đen) để làm ngữ cảnh,
và họ thấy, sửa được đoạn đó trước khi gửi cho Star.

Đường:
- Chủ (cần đăng nhập Star): "" trang quản lý, api/state, api/nick, api/nick-del, api/pair-code, api/unpair,
  api/post, api/post-del, extension.zip.
- Tiện ích (public + no_cookie, xác thực bằng khoá Bearer của nick): x/pair, x/me, x/suggest, x/posts, x/log.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sys
import threading
import time
import zipfile
from pathlib import Path

SLUG = "star-fbnick"
_LOCK = threading.Lock()
_CTX: dict = {}
CODE_TTL = 15 * 60
PAIR_FAIL_MAX, PAIR_LOCK = 8, 15 * 60
NICK_PER_HOUR = 120
_FAILS: dict = {}           # ip -> [count, first_ts]
_HITS: dict = {}            # nick id -> [ts...]
KINDS = ("reply", "comment", "post", "rewrite")
_CODE_ALPHA = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


# ---------------------------------------------------------------- lưu trữ
def _dir() -> Path:
    d = Path(getattr(_CTX.get("ctx"), "state_dir", None) or "/data/state") / SLUG
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read(name: str, default):
    try:
        v = json.loads((_dir() / name).read_text(encoding="utf-8"))
        return v if isinstance(v, type(default)) else default
    except (OSError, ValueError):
        return default


def _write(name: str, data) -> None:
    p = _dir() / name
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _clip(v, n: int) -> str:
    return str(v or "").strip()[:n]


def _sha(s: str) -> str:
    return hashlib.sha256(str(s).encode("utf-8")).hexdigest()


def _nicks() -> list:
    return _read("nicks.json", [])


def _posts() -> list:
    return _read("posts.json", [])


def _log(nick_id: str, action: str, **kw) -> None:
    try:
        rec = {"t": int(time.time()), "nick": nick_id, "action": action}
        rec.update({k: v for k, v in kw.items() if v not in (None, "")})
        with open(_dir() / "log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _recent_log(n: int = 80) -> list:
    try:
        lines = (_dir() / "log.jsonl").read_text(encoding="utf-8").splitlines()[-n:]
    except OSError:
        return []
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out


def _pub(n: dict) -> dict:
    d = {k: n.get(k) for k in ("id", "name", "api_account", "active", "created", "last_seen", "fb_name", "paired_at",
                                "note")}
    d["paired"] = bool(n.get("token_hash"))
    return d


# ---------------------------------------------------------------- tài khoản API nội bộ + bot của nó
def _api_accounts() -> list:
    out = []
    try:
        import channel_accounts  # noqa: PLC0415
        import chatbot_store  # noqa: PLC0415
        import channels.api as api  # noqa: PLC0415
        for a in channel_accounts.list_accounts("api"):
            bots = chatbot_store.bots_using_account(a.get("id") or "")
            b = next((x for x in bots if x.get("enabled")), bots[0] if bots else None)
            out.append({"id": a.get("id"), "label": a.get("label") or a.get("id"),
                        "bot_id": (b or {}).get("id") or "", "bot_name": (b or {}).get("name") or "",
                        "bot_on": bool(b and b.get("enabled")),
                        "problem": api.ceiling_problem(b) if b else "Chưa gắn bot nào vào tài khoản này"})
    except Exception as e:  # noqa: BLE001
        print(f"[{SLUG}] đọc tài khoản API lỗi: {type(e).__name__}: {e}", file=sys.stderr)
    return out


def _account_info(acc_id: str) -> dict:
    return next((a for a in _api_accounts() if a["id"] == acc_id), {})


# ---------------------------------------------------------------- khoá của tiện ích
def _bearer(request) -> str:
    h = request.headers.get("authorization", "")
    return h[7:].strip() if h[:7].lower() == "bearer " else ""


def _nick_of(request):
    tok = _bearer(request)
    if not tok.startswith("fbn_"):
        return None
    want = _sha(tok)
    for n in _nicks():
        th = n.get("token_hash") or ""
        if th and hmac.compare_digest(th, want):
            return n if n.get("active", True) else None
    return None


def _touch(nick_id: str, **kw) -> None:
    with _LOCK:
        items = _nicks()
        for x in items:
            if x.get("id") == nick_id:
                x["last_seen"] = int(time.time())
                for k, v in kw.items():
                    if v:
                        x[k] = v
        _write("nicks.json", items)


def _ip(request) -> str:
    try:
        import security_log  # noqa: PLC0415
        return security_log.client_ip(request)
    except Exception:  # noqa: BLE001
        return request.client.host if request.client else "?"


def _rate_ok(nick_id: str) -> bool:
    now = time.time()
    h = [t for t in _HITS.get(nick_id, []) if now - t < 3600]
    if len(h) >= NICK_PER_HOUR:
        _HITS[nick_id] = h
        return False
    h.append(now)
    _HITS[nick_id] = h
    return True


# ---------------------------------------------------------------- lời nhờ bot
def _prompt(kind: str, nick: dict, author: str, instruction: str) -> str:
    who = nick.get("fb_name") or nick.get("name") or "chủ nick"
    extra = f"\nYêu cầu thêm của chủ nick: {instruction}" if instruction else ""
    tail = ("\nChỉ trả về đúng nội dung để dán vào Facebook, không giải thích, không đặt trong ngoặc kép, "
            "không ký tên, không dùng markdown.")
    if kind == "reply":
        return (f"Bạn đang giúp {who} trả lời một bình luận trên Facebook bằng nick cá nhân của họ (xưng hô và giọng "
                f"của bạn như thường lệ). Viết MỘT câu trả lời ngắn (1-3 câu), tự nhiên, đúng trọng tâm, cho bình luận "
                f"của {author or 'người bình luận'} trong phần dữ liệu đính kèm. Không bịa thông tin ngoài tài liệu; "
                f"chưa chắc thì mời họ nhắn tin riêng." + extra + tail)
    if kind == "comment":
        return (f"Bạn đang giúp {who} viết MỘT bình luận dưới bài viết Facebook trong phần dữ liệu đính kèm, bằng nick "
                f"cá nhân. Bình luận phải liên quan thật tới nội dung bài, có ích cho người đọc, 1-3 câu, không chèn "
                f"link, không quảng cáo lộ liễu." + extra + tail)
    if kind == "post":
        return (f"Bạn đang giúp {who} soạn một bài đăng Facebook bằng nick cá nhân."
                f"{' Chủ đề / ý chính: ' + instruction if instruction else ' Chủ đề: theo dữ liệu đính kèm.'} "
                f"Viết tự nhiên như người thật kể, có mở bài thu hút, nội dung chính xác theo tài liệu, câu kêu gọi "
                f"nhẹ nhàng ở cuối. Dùng xuống dòng cho dễ đọc." + tail)
    return (f"Viết lại đoạn chữ trong phần dữ liệu đính kèm cho {who} đăng / gửi trên Facebook bằng nick cá nhân, "
            f"giữ ý chính, rõ ràng và tự nhiên hơn." + extra + tail)


async def _ask_bot(nick: dict, kind: str, context: str, author: str, instruction: str, thread: str) -> dict:
    acc_id = nick.get("api_account") or ""
    if not acc_id:
        return {"ok": False, "error": "Nick này chưa được gắn bot. Vào Star > Nick Facebook để chọn bot."}
    try:
        import channel_accounts  # noqa: PLC0415
        import channels.api as api  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"Star thiếu kênh API nội bộ ({type(e).__name__})."}
    acc = channel_accounts.get_account(acc_id)
    if not acc or acc.get("channel") != "api":
        return {"ok": False, "error": "Tài khoản API của nick không còn. Chọn lại bot cho nick trong Star."}
    conv = "fbnick-" + _clip(nick.get("id"), 20) + "-" + _sha(thread or secrets.token_hex(4))[:12]
    body = {
        "message_id": "fbn_" + secrets.token_hex(10),
        "conversation_id": conv,
        "user": {"id": _clip(nick.get("id"), 60), "name": _clip(author or nick.get("name"), 80)},
        "text": _prompt(kind, nick, author, instruction)[: api.TEXT_MAX],
        "context": _clip(context, api.CONTEXT_MAX),
    }
    status, out = await api.handle_http("", "127.0.0.1", {}, json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                        account=acc)
    out = out if isinstance(out, dict) else {}
    if status != 200 or not out.get("ok"):
        return {"ok": False, "error": out.get("error") or f"Bot chưa trả lời được (mã {status})."}
    text = str(out.get("reply") or "").strip()
    if not text:
        return {"ok": False, "error": "Bot chọn không trả lời nội dung này. Thử thêm yêu cầu cụ thể hơn."}
    text = re.sub(r"^\s*[\"“](.*)[\"”]\s*$", r"\1", text, flags=re.S)
    return {"ok": True, "text": text[:6000]}


# ---------------------------------------------------------------- HTTP helpers
def _json(d, status: int = 200):
    from starlette.responses import JSONResponse  # noqa: PLC0415
    r = JSONResponse(d, status_code=status)
    r.headers["Cache-Control"] = "no-store"
    return r


async def _body(request) -> dict:
    try:
        raw = await request.body()
        if len(raw) > 64_000:
            return {}
        if "json" in (request.headers.get("content-type") or ""):
            b = json.loads(raw.decode("utf-8") or "{}")
            return b if isinstance(b, dict) else {}
        f = await request.form()
        return {k: f.get(k) for k in f.keys()}
    except Exception:  # noqa: BLE001
        return {}


def _ext_dir() -> Path:
    return Path(__file__).resolve().parent / "extension"


def _extension_zip(base: str) -> bytes:
    """Gói tiện ích, với địa chỉ Star của chủ ghi sẵn (config.js + quyền mạng chỉ tới đúng địa chỉ đó)."""
    buf = io.BytesIO()
    src = _ext_dir()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(src.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(src).as_posix()
            data = p.read_bytes()
            if rel == "manifest.json":
                m = json.loads(data.decode("utf-8"))
                m["host_permissions"] = [base + "/*"] + [h for h in m.get("host_permissions", [])
                                                         if "facebook.com" in h]
                data = json.dumps(m, ensure_ascii=False, indent=2).encode("utf-8")
            elif rel == "config.js":
                data = ("self.STAR_BASE = " + json.dumps(base) + ";\n").encode("utf-8")
            z.writestr("star-fbnick/" + rel, data)
    return buf.getvalue()


def _base_of(request) -> str:
    host = request.headers.get("host", "")
    if not re.match(r"^[A-Za-z0-9.-]+(:\d+)?$", host):
        host = "star.slink.vn"
    scheme = "https" if (request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
                         or not host.startswith(("localhost", "127."))) else "http"
    return f"{scheme}://{host}"


# ---------------------------------------------------------------- đăng ký
def register(ctx):
    _CTX["ctx"] = ctx
    from starlette.responses import HTMLResponse, Response  # noqa: PLC0415

    # ---- chủ ----
    def o_page(request, c=None):
        r = HTMLResponse((Path(__file__).resolve().parent / "page.html").read_text(encoding="utf-8"))
        r.headers["Cache-Control"] = "no-store"
        r.headers["X-Frame-Options"] = "SAMEORIGIN"
        return r

    def o_state(request, c=None):
        return _json({"ok": True, "nicks": [_pub(n) for n in _nicks()], "accounts": _api_accounts(),
                      "posts": _posts(), "log": _recent_log(), "per_hour": NICK_PER_HOUR})

    async def o_nick(request, c=None):
        b = await _body(request)
        nid = _clip(b.get("id"), 20)
        name = _clip(b.get("name"), 60)
        acc = _clip(b.get("api_account"), 64)
        if not name:
            return _json({"ok": False, "error": "Nhập tên nick"}, 400)
        if acc and not any(a["id"] == acc for a in _api_accounts()):
            return _json({"ok": False, "error": "Tài khoản API không tồn tại"}, 400)
        with _LOCK:
            items = _nicks()
            cur = next((x for x in items if x.get("id") == nid), None) if nid else None
            if nid and not cur:
                return _json({"ok": False, "error": "Không thấy nick"}, 404)
            if not cur:
                if len(items) >= 50:
                    return _json({"ok": False, "error": "Tối đa 50 nick"}, 400)
                cur = {"id": "n_" + secrets.token_hex(5), "created": int(time.time()), "active": True}
                items.append(cur)
            cur.update(name=name, api_account=acc, note=_clip(b.get("note"), 200))
            if "active" in b:
                cur["active"] = str(b.get("active")).lower() in ("1", "true", "on")
            _write("nicks.json", items)
        return _json({"ok": True, "nick": _pub(cur)})

    async def o_nick_del(request, c=None):
        b = await _body(request)
        nid = _clip(b.get("id"), 20)
        with _LOCK:
            items = [x for x in _nicks() if x.get("id") != nid]
            _write("nicks.json", items)
            codes = {k: v for k, v in _read("codes.json", {}).items() if v.get("nick") != nid}
            _write("codes.json", codes)
        return _json({"ok": True})

    async def o_pair_code(request, c=None):
        b = await _body(request)
        nid = _clip(b.get("id"), 20)
        if not any(x.get("id") == nid for x in _nicks()):
            return _json({"ok": False, "error": "Không thấy nick"}, 404)
        code = "".join(secrets.choice(_CODE_ALPHA) for _ in range(8))
        now = int(time.time())
        with _LOCK:
            codes = {k: v for k, v in _read("codes.json", {}).items() if v.get("exp", 0) > now and v.get("nick") != nid}
            codes[_sha(code)] = {"nick": nid, "exp": now + CODE_TTL}
            _write("codes.json", codes)
        return _json({"ok": True, "code": code[:4] + "-" + code[4:], "exp": now + CODE_TTL})

    async def o_unpair(request, c=None):
        b = await _body(request)
        nid = _clip(b.get("id"), 20)
        with _LOCK:
            items = _nicks()
            for x in items:
                if x.get("id") == nid:
                    x.pop("token_hash", None)
                    x["paired_at"] = 0
            _write("nicks.json", items)
        _log(nid, "unpair")
        return _json({"ok": True})

    async def o_post(request, c=None):
        b = await _body(request)
        pid = _clip(b.get("id"), 20)
        title = _clip(b.get("title"), 120)
        text = _clip(b.get("text"), 6000)
        if not text:
            return _json({"ok": False, "error": "Nhập nội dung bài"}, 400)
        with _LOCK:
            items = _posts()
            cur = next((x for x in items if x.get("id") == pid), None) if pid else None
            if not cur:
                if len(items) >= 300:
                    return _json({"ok": False, "error": "Tối đa 300 bài mẫu"}, 400)
                cur = {"id": "p_" + secrets.token_hex(5), "created": int(time.time())}
                items.insert(0, cur)
            cur.update(title=title or text.split("\n")[0][:80], text=text, updated=int(time.time()))
            _write("posts.json", items)
        return _json({"ok": True, "post": cur})

    async def o_post_del(request, c=None):
        b = await _body(request)
        pid = _clip(b.get("id"), 20)
        with _LOCK:
            _write("posts.json", [x for x in _posts() if x.get("id") != pid])
        return _json({"ok": True})

    def o_zip(request, c=None):
        data = _extension_zip(_base_of(request))
        return Response(data, media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="star-fbnick-extension.zip"', "Cache-Control": "no-store"})

    ctx.register_http("", o_page, methods=("GET",))
    ctx.register_http("api/state", o_state, methods=("GET",))
    ctx.register_http("api/nick", o_nick, methods=("POST",))
    ctx.register_http("api/nick-del", o_nick_del, methods=("POST",))
    ctx.register_http("api/pair-code", o_pair_code, methods=("POST",))
    ctx.register_http("api/unpair", o_unpair, methods=("POST",))
    ctx.register_http("api/post", o_post, methods=("POST",))
    ctx.register_http("api/post-del", o_post_del, methods=("POST",))
    ctx.register_http("extension.zip", o_zip, methods=("GET",))

    # ---- tiện ích (public + no_cookie: lõi gỡ cookie, xác thực chỉ bằng khoá Bearer của nick) ----
    P = {"public": True, "no_cookie": True}

    def _who(n: dict) -> dict:
        info = _account_info(n.get("api_account") or "")
        return {"id": n.get("id"), "name": n.get("name"), "bot_name": info.get("bot_name") or "",
                "bot_ready": bool(info.get("bot_on") and not info.get("problem")),
                "bot_problem": "" if not info else (info.get("problem") or ("" if info.get("bot_on") else "Bot đang tắt"))}

    async def x_pair(request, c=None):
        ip = _ip(request)
        f = _FAILS.get(ip)
        if f and f[0] >= PAIR_FAIL_MAX and time.time() - f[1] < PAIR_LOCK:
            return _json({"ok": False, "error": "Sai mã quá nhiều lần, thử lại sau 15 phút."}, 429)
        b = await _body(request)
        code = re.sub(r"[^A-Z0-9]", "", str(b.get("code") or "").upper())
        now = int(time.time())
        with _LOCK:
            codes = _read("codes.json", {})
            rec = codes.pop(_sha(code), None) if len(code) == 8 else None
            if not rec or rec.get("exp", 0) < now:
                if not f or time.time() - f[1] >= PAIR_LOCK:
                    _FAILS[ip] = [1, time.time()]
                else:
                    f[0] += 1
                return _json({"ok": False, "error": "Mã ghép sai hoặc đã hết hạn. Tạo mã mới trong Star."}, 401)
            _write("codes.json", codes)
            tok = "fbn_" + secrets.token_urlsafe(32)
            items = _nicks()
            n = next((x for x in items if x.get("id") == rec["nick"]), None)
            if not n:
                return _json({"ok": False, "error": "Nick đã bị xoá trong Star."}, 404)
            n["token_hash"] = _sha(tok)
            n["paired_at"] = now
            n["last_seen"] = now
            fb = _clip(b.get("fb_name"), 80)
            if fb:
                n["fb_name"] = fb
            _write("nicks.json", items)
        _FAILS.pop(ip, None)
        _log(n["id"], "pair")
        return _json({"ok": True, "token": tok, "nick": _who(n)})

    def x_me(request, c=None):
        n = _nick_of(request)
        if not n:
            return _json({"ok": False, "error": "Tiện ích chưa ghép hoặc đã bị huỷ ghép.", "auth_required": True}, 401)
        _touch(n["id"])
        return _json({"ok": True, "nick": _who(n)})

    async def x_suggest(request, c=None):
        n = _nick_of(request)
        if not n:
            return _json({"ok": False, "error": "Tiện ích chưa ghép hoặc đã bị huỷ ghép.", "auth_required": True}, 401)
        if not _rate_ok(n["id"]):
            return _json({"ok": False, "error": f"Nick đã nhờ quá {NICK_PER_HOUR} lần trong giờ này."}, 429)
        b = await _body(request)
        kind = str(b.get("kind") or "")
        if kind not in KINDS:
            return _json({"ok": False, "error": "Loại gợi ý không hợp lệ"}, 400)
        context = _clip(b.get("context"), 8000)
        instruction = _clip(b.get("instruction"), 500)
        author = _clip(b.get("author"), 80)
        if kind in ("reply", "comment", "rewrite") and not context:
            return _json({"ok": False, "error": "Chưa có nội dung bài / bình luận để dựa vào."}, 400)
        if kind == "post" and not (instruction or context):
            return _json({"ok": False, "error": "Ghi chủ đề bài muốn soạn."}, 400)
        _touch(n["id"], fb_name=_clip(b.get("fb_name"), 80))
        r = await _ask_bot(n, kind, context, author, instruction, _clip(b.get("thread"), 300) or context[:300])
        _log(n["id"], "suggest", kind=kind, ok=r.get("ok"), chars=len(r.get("text") or ""),
             err=None if r.get("ok") else _clip(r.get("error"), 160))
        return _json(r, 200 if r.get("ok") else 502)

    def x_posts(request, c=None):
        n = _nick_of(request)
        if not n:
            return _json({"ok": False, "error": "Tiện ích chưa ghép.", "auth_required": True}, 401)
        return _json({"ok": True, "posts": [{"id": p.get("id"), "title": p.get("title"), "text": p.get("text")}
                                            for p in _posts()]})

    async def x_log(request, c=None):
        n = _nick_of(request)
        if not n:
            return _json({"ok": False, "auth_required": True}, 401)
        b = await _body(request)
        act = str(b.get("action") or "")
        if act not in ("insert", "copy"):
            return _json({"ok": False}, 400)
        _log(n["id"], act, kind=_clip(b.get("kind"), 16), chars=int(b.get("chars") or 0) if str(
            b.get("chars") or "0").isdigit() else 0, where=_clip(b.get("where"), 120))
        return _json({"ok": True})

    ctx.register_http("x/pair", x_pair, methods=("POST",), **P)
    ctx.register_http("x/me", x_me, methods=("GET",), **P)
    ctx.register_http("x/suggest", x_suggest, methods=("POST",), **P)
    ctx.register_http("x/posts", x_posts, methods=("GET",), **P)
    ctx.register_http("x/log", x_log, methods=("POST",), **P)
