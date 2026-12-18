"""Star OS - Trang cá nhân Facebook: soạn bài cho dòng thời gian cá nhân của chủ, nhắc đến giờ đăng.

Facebook không cho phần mềm bên ngoài đăng lên trang cá nhân (đã đóng từ 2018). Nên ở đây:
- "Đăng nhập Facebook" là Facebook Login trên app Meta của chủ. App loại Doanh nghiệp không nhận lời xin chỉ có
  public_profile ("cần ít nhất một quyền được hỗ trợ"), nên xin pages_show_list (app đã dùng cho Fanpage): Star chỉ đọc tên, mã và ảnh
  đại diện một lần rồi BỎ mã truy cập. Không có quyền đăng, không lưu mật khẩu / cookie.
- Star lên ý tưởng, viết bài theo giọng chủ (model việc nền, thư mục trống, không công cụ), tạo ảnh (công cụ
  javis_generate_image) và video (star_video_create, tốn tiền của chủ), lên lịch.
- Đến giờ Star nhắc chủ (chuông, Telegram, điện thoại). Chủ bấm Đăng: trang sao chép chữ, đưa ảnh / video
  (tải về hoặc chia sẻ sang app Facebook trên điện thoại), mở Facebook; chủ TỰ bấm Đăng trên Facebook.

Đường (đều cần đăng nhập Star): "" trang, fb-callback, avatar, api/*.
"""
from __future__ import annotations

import asyncio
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
from urllib.parse import urlencode

SLUG = "star-fbcanhan"
_CTX: dict = {}
# Lõi nạp plugin một lần cho mỗi (brain, phạm vi), nên module này có thể có vài bản cùng lúc. Thứ phải là MỘT
# trong cả tiến trình (luồng nhắc đăng, phiên đăng nhập) để trong một module dùng chung.
import types as _types  # noqa: E402
_RT = sys.modules.setdefault("_star_fbcanhan_rt", _types.ModuleType("_star_fbcanhan_rt"))
if not hasattr(_RT, "states"):
    _RT.states, _RT.tasks, _RT.thread, _RT.lock = {}, set(), None, threading.Lock()
_TASKS: set = _RT.tasks
_STATES: dict = _RT.states          # state đăng nhập -> ts
_LOCK = _RT.lock
BUSY_TTL = {"ideas": 600, "write": 600, "image": 900, "video": 1800}
DEFAULT_APP_ID = "1972462120424071"
DEFAULT_DOCS = ["fanpage/tu-van/chuong-trinh-slink.md", "fanpage/tu-van/don-hang-dang-tuyen.md"]
MAX_POSTS = 300
_PATH_RE = re.compile(r"attachments/[^\s)\]\"'`<>]+?\.(?:png|jpe?g|webp|mp4|mov)", re.I)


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


def _vn(ts=None, fmt: str = "%H:%M %d/%m") -> str:
    """Giờ Việt Nam (máy chủ chạy giờ UTC)."""
    from datetime import datetime, timedelta, timezone  # noqa: PLC0415
    return datetime.fromtimestamp(int(ts if ts is not None else time.time()), timezone(timedelta(hours=7))).strftime(fmt)


def _clip(v, n: int) -> str:
    return str(v or "").strip()[:n]


def _settings() -> dict:
    s = _read("settings.json", {})
    s.setdefault("app_id", DEFAULT_APP_ID)
    s.setdefault("voice", "")
    s.setdefault("audience", "")
    s.setdefault("signature", "")
    s.setdefault("docs", list(DEFAULT_DOCS))
    return s


def _posts() -> list:
    return _read("posts.json", [])


def _save_posts(items: list) -> None:
    _write("posts.json", items)


def _patch_post(pid: str, **kw) -> dict | None:
    with _LOCK:
        items = _posts()
        p = next((x for x in items if x.get("id") == pid), None)
        if p is None:
            return None
        p.update(kw)
        p["updated"] = int(time.time())
        _save_posts(items)
        return p


def _vault() -> Path:
    v = getattr(_CTX.get("ctx"), "vault_root", None) or "/brains/Brain Default"
    return Path(v)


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
        b = json.loads(raw.decode("utf-8") or "{}")
        return b if isinstance(b, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _base(request) -> str:
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "star.slink.vn"
    return "https://" + host.split(",")[0].strip()


def _spawn(coro) -> None:
    t = asyncio.get_running_loop().create_task(coro)
    _TASKS.add(t)
    t.add_done_callback(_TASKS.discard)


# ---------------------------------------------------------------- model
_SYS = ("Bạn là trợ lý viết bài cho trang Facebook CÁ NHÂN của chủ (không phải Fanpage). Viết tiếng Việt tự nhiên như "
        "chính chủ kể, ngôi thứ nhất, gần gũi, có cảm xúc thật; không giọng quảng cáo, không hô hào, không hứa hẹn. "
        "Chỉ dùng số liệu, điều kiện, chi phí, chương trình có trong TÀI LIỆU được đưa; không có thì nói chung chung và "
        "mời nhắn tin riêng, TUYỆT ĐỐI không bịa. Không nhắc tới AI hay Star. Chỉ trả về đúng thứ được yêu cầu.")


async def _ask(prompt: str, system: str = _SYS) -> str:
    m = sys.modules.get("main")
    if m is not None and hasattr(m, "_reply_policy_sandbox_engine") and hasattr(m, "_aux_swap"):
        cli = m._reply_policy_sandbox_engine(system, "star-fbcanhan", cwd_name="fbcanhan_cwd")
        base = cli
        try:
            cli = m.aux_engine.strip_tools(m._aux_swap(cli, mode="suggest", tag="star-fbcanhan"), base)
        except Exception:  # noqa: BLE001
            cli = base
        if not cli.is_available():
            raise RuntimeError("Model việc nền chưa sẵn sàng (xem trang Models của Star)")
        final = ""
        async for ev in cli.query(prompt):
            if ev.get("type") == "final":
                final = ev.get("content", "") or ""
            elif ev.get("type") == "error":
                raise RuntimeError(str(ev.get("content") or "lỗi model")[:200])
        return final.strip()
    import chatbot_reply_policy  # noqa: PLC0415
    fn = chatbot_reply_policy.ask_fn()
    if fn is None:
        raise RuntimeError("Model việc nền chưa sẵn sàng")
    return (await fn(system + "\n\n" + prompt, "star-fbcanhan")).strip()


def _docs_text(s: dict) -> str:
    out, total = [], 0
    root = _vault().resolve()
    for rel in (s.get("docs") or [])[:8]:
        p = (root / str(rel)).resolve()
        if root not in p.parents or not p.is_file():
            continue
        try:
            t = p.read_text(encoding="utf-8")[:7000]
        except OSError:
            continue
        if total + len(t) > 16000:
            t = t[: max(0, 16000 - total)]
        out.append(f"--- {rel} ---\n{t}")
        total += len(t)
        if total >= 16000:
            break
    return "\n\n".join(out)


def _who(s: dict) -> str:
    prof = _read("profile.json", {})
    lines = []
    if prof.get("name"):
        lines.append(f"Tên chủ trang: {prof['name']}")
    if s.get("voice"):
        lines.append("Về chủ trang và giọng văn: " + s["voice"])
    if s.get("audience"):
        lines.append("Người đọc chính: " + s["audience"])
    return "\n".join(lines) or "Chủ trang làm tư vấn du học / việc làm nước ngoài."


def _strip(t: str) -> str:
    t = (t or "").strip()
    t = re.sub(r"^```[a-z]*\n|\n```$", "", t).strip()
    # Facebook không hiểu markdown: bỏ **đậm**, __đậm__, tiêu đề #, gạch đầu dòng "* ".
    t = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), t)
    t = re.sub(r"(?m)^#{1,6}\s+", "", t)
    t = re.sub(r"(?m)^\*\s+", "• ", t)
    if len(t) > 2 and t[0] in "\"“'" and t[-1] in "\"”'":
        t = t[1:-1].strip()
    return t


# ---------------------------------------------------------------- việc nền
async def _job_ideas(topic: str, n: int) -> None:
    s = _settings()
    prompt = (f"{_who(s)}\n\nTÀI LIỆU (chương trình / đơn đang tuyển, chỉ dùng thông tin ở đây):\n{_docs_text(s)}\n\n"
              f"Hôm nay: {_vn(None, '%d/%m/%Y')}.\nChủ đề / mục tiêu chủ muốn: {topic or '(tự chọn theo đơn đang tuyển và mùa trong năm)'}\n\n"
              f"Đề xuất {n} ý tưởng bài đăng trang cá nhân KHÁC NHAU (kể chuyện học viên, chia sẻ kinh nghiệm, hỏi đáp hay gặp, "
              "hậu trường công việc, thông tin đơn đang tuyển kể theo kiểu cá nhân...). Trả về DUY NHẤT một mảng JSON, mỗi phần tử "
              '{"title": "tên ngắn", "angle": "góc kể 1-2 câu", "hook": "câu mở đầu gợi ý"}.')
    try:
        raw = await _ask(prompt)
        m = re.search(r"\[.*\]", raw, re.S)
        arr = json.loads(m.group(0)) if m else []
        now = int(time.time())
        new = [{"id": "i_" + secrets.token_hex(4), "title": _clip(x.get("title"), 120), "angle": _clip(x.get("angle"), 400),
                "hook": _clip(x.get("hook"), 300), "topic": _clip(topic, 200), "created": now}
               for x in arr if isinstance(x, dict) and x.get("title")][:n]
        if not new:
            raise RuntimeError("Model không trả về ý tưởng nào, thử lại")
        with _LOCK:
            ideas = new + _read("ideas.json", [])
            _write("ideas.json", ideas[:120])
        _set_busy(ideas="")
    except Exception as e:  # noqa: BLE001
        _set_busy(ideas="", ideas_err=str(e)[:300])


def _set_busy(**kw) -> None:
    with _LOCK:
        b = _read("busy.json", {})
        b.update(kw)
        _write("busy.json", b)


async def _job_write(pid: str, instruction: str) -> None:
    s = _settings()
    p = next((x for x in _posts() if x.get("id") == pid), None)
    if not p:
        return
    cur = p.get("text") or ""
    task = (f"Ý TƯỞNG: {p.get('title')}\n{p.get('angle') or ''}\nCâu mở gợi ý: {p.get('hook') or ''}\n" if not cur else
            f"BÀI HIỆN TẠI:\n{cur}\n\nViết lại bài trên theo yêu cầu dưới (giữ ý chính nếu không bảo khác).\n")
    prompt = (f"{_who(s)}\n\nTÀI LIỆU (chỉ dùng thông tin ở đây):\n{_docs_text(s)}\n\n{task}"
              f"YÊU CẦU CỦA CHỦ: {instruction or 'viết một bài trang cá nhân hoàn chỉnh'}\n\n"
              "Viết bài 80-250 chữ (trừ khi chủ dặn khác), xuống dòng thoáng, tối đa 3 emoji, tối đa 3 hashtag ở cuối nếu hợp. "
              + (f"Cuối bài có thể thêm dòng liên hệ: {s['signature']}. " if s.get("signature") else "")
              + "Chỉ trả về đúng nội dung bài để dán lên Facebook, không lời dẫn.")
    try:
        text = _strip(await _ask(prompt))
        if not text:
            raise RuntimeError("Model trả về rỗng, thử lại")
        _patch_post(pid, text=text[:8000], busy="", err="")
    except Exception as e:  # noqa: BLE001
        _patch_post(pid, busy="", err="Viết bài lỗi: " + str(e)[:250])


def _paths(txt: str) -> list:
    seen = []
    for m in _PATH_RE.findall(txt or ""):
        if m not in seen:
            seen.append(m)
    return seen


async def _job_media(pid: str, kind: str, provider: str, size: str, note: str) -> None:
    # Trang plugin mặc định chỉ đọc. Việc này do CHỦ bấm trên trang đã đăng nhập, nên chạy ở mức "safe" plugin đã khai
    # (vẫn qua cổng quyền, giới hạn và nhật ký của Star), chỉ trong task này.
    import plugin_tool_calls  # noqa: PLC0415
    tok = plugin_tool_calls.bind("auto", "safe")
    try:
        await _job_media_run(pid, kind, provider, size, note)
    finally:
        plugin_tool_calls.reset(tok)


async def _job_media_run(pid: str, kind: str, provider: str, size: str, note: str) -> None:
    ctx = _CTX["ctx"]
    p = next((x for x in _posts() if x.get("id") == pid), None)
    if not p:
        return
    try:
        if kind == "image":
            q = await _ask("Viết MỘT prompt tiếng Anh (tối đa 70 từ) để tạo ẢNH CHỤP chân thực minh hoạ bài Facebook dưới. "
                           "Bối cảnh người Việt / nơi làm việc, học tập phù hợp; không chữ, không logo, không cờ. "
                           f"{('Ghi chú của chủ: ' + note) if note else ''}\nChỉ trả về prompt.\n\nBÀI:\n{p.get('text') or p.get('title')}",
                           system="Bạn viết prompt tạo ảnh. Chỉ trả về prompt.")
            out = await ctx.call_tool("javis_generate_image", {"prompt": _strip(q), "aspect_ratio": size if size in ("square", "portrait", "landscape") else "portrait", "quality": "medium"})
            files = [x for x in _paths(out) if not x.lower().endswith((".mp4", ".mov"))]
        else:
            q = await _ask("Viết MỘT prompt tiếng Anh (tối đa 60 từ) cho video AI ngắn 5 giây minh hoạ bài Facebook dưới: chủ thể, "
                           "hành động, chuyển động máy quay, ánh sáng. Bối cảnh người Việt; không chữ, không logo. "
                           f"{('Ghi chú của chủ: ' + note) if note else ''}\nChỉ trả về prompt.\n\nBÀI:\n{p.get('text') or p.get('title')}",
                           system="Bạn viết prompt tạo video. Chỉ trả về prompt.")
            args = {"prompt": _strip(q), "aspect_ratio": size if size in ("9:16", "4:5", "1:1", "16:9") else "4:5", "duration": 5}
            if provider in ("kling", "seedance", "google"):
                args["provider"] = provider
            out = await ctx.call_tool("star_video_create", args)
            for _ in range(4):
                if _paths(out) or out.startswith("ERROR"):
                    break
                m = re.search(r"vid_[A-Za-z0-9_-]+", out)
                if not m:
                    break
                out = await ctx.call_tool("star_video_status", {"job_id": m.group(0)})
            files = [x for x in _paths(out) if x.lower().endswith((".mp4", ".mov"))]
        if not files:
            raise RuntimeError(_explain(out))
        with _LOCK:
            items = _posts()
            cur = next((x for x in items if x.get("id") == pid), None)
            if cur is not None:
                cur.setdefault("media", []).extend({"kind": kind, "path": f} for f in files[:4])
                cur.update(busy="", err="", updated=int(time.time()))
                _save_posts(items)
    except Exception as e:  # noqa: BLE001
        _patch_post(pid, busy="", err=("Tạo ảnh" if kind == "image" else "Tạo video") + " lỗi: " + str(e)[:280])


def _explain(out: str) -> str:
    o = out or ""
    if "usage_limit_reached" in o or "ChatGPT 429" in o:
        m = re.search(r'"resets_at":\s*(\d+)', o)
        when = _vn(int(m.group(1))) if m else "vài giờ nữa"
        return f"Gói ChatGPT đã hết lượt tạo ảnh, mở lại lúc {when}. Trong lúc chờ, bạn có thể tự thêm ảnh khi đăng."
    if re.search(r"chưa (có|nhập|dán).{0,20}(khoá|key)|api_key|not configured|chưa sẵn sàng", o, re.I):
        return "Dịch vụ tạo video chưa có khoá API. Vào trang Tạo video AI của Star (/ext/star-video/) dán khoá Kling, Seedance hoặc Google rồi thử lại."
    return re.sub(r"\s+", " ", o or "không có kết quả")[:300]


# ---------------------------------------------------------------- nhắc đăng
def _remind_loop(gen: str) -> None:
    while getattr(_RT, "gen", "") == gen:
        try:
            _remind_once()
        except Exception:  # noqa: BLE001
            pass
        for _ in range(30):
            if getattr(_RT, "gen", "") != gen:
                return
            time.sleep(1)


def _remind_once() -> None:
    m = sys.modules.get("main")
    loop = getattr(m, "_MAIN_LOOP", [None])[0] if m else None
    if loop is None or not hasattr(m, "_notify_owner"):
        return
    now = int(time.time())
    due = []
    with _LOCK:
        items = _posts()
        for p in items:
            if p.get("when") and p.get("status") != "posted" and not p.get("reminded") and p["when"] <= now:
                p["reminded"] = now
                due.append(dict(p))
        if due:
            _save_posts(items)
    base = _settings().get("base") or "https://star.slink.vn"
    for p in due:
        late = now - int(p["when"]) > 1800
        text = ("⏰ " + ("Đã quá giờ" if late else "Đến giờ") + f" đăng bài lên trang cá nhân Facebook: «{p.get('title') or 'Bài viết'}» "
                f"({_vn(p['when'])}).\n"
                f"Mở bài, bấm Đăng để sao chép chữ, lấy ảnh / video và mở Facebook: {base}/ext/{SLUG}/#p={p['id']}")
        coro = m._notify_owner("", text, kind="answer", label="Trang cá nhân", source=SLUG,
                               title="Đến giờ đăng bài trang cá nhân", dedup=f"{SLUG}:{p['id']}:{p['when']}")
        try:
            asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=60)
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- công khai ra trang
def _stale(kind: str, since) -> bool:
    return int(time.time()) - int(since or 0) > BUSY_TTL.get(kind, 900)


def _pub_post(p: dict) -> dict:
    if p.get("busy") and _stale(p["busy"], p.get("busy_at")):
        p = dict(p, busy="", err=p.get("err") or "Việc trước không xong (có thể Star vừa khởi động lại), bấm lại nhé")
    return {k: p.get(k) for k in ("id", "title", "angle", "hook", "text", "media", "when", "status", "busy", "err",
                                   "reminded", "posted_at", "created", "updated")}


def _state() -> dict:
    s = _settings()
    prof = _read("profile.json", {})
    posts = sorted(_posts(), key=lambda p: (p.get("status") == "posted", p.get("when") or 9e12, -(p.get("created") or 0)))
    return {"ok": True, "now": int(time.time()),
            "settings": {k: s.get(k) for k in ("app_id", "voice", "audience", "signature", "docs")},
            "has_secret": bool(s.get("app_secret")),
            "profile": {k: prof.get(k) for k in ("name", "fb_id", "linked_at", "has_avatar")} if prof else None,
            "ideas": _read("ideas.json", [])[:60], "posts": [_pub_post(p) for p in posts],
            "busy": _busy()}


def _busy() -> dict:
    b = _read("busy.json", {})
    if b.get("ideas") and _stale("ideas", b["ideas"]):
        b["ideas"], b["ideas_err"] = "", "Lần nghĩ ý tưởng trước không xong, bấm lại nhé"
    return b


def register(ctx):
    _CTX["ctx"] = ctx
    gen = secrets.token_hex(6)
    from starlette.responses import FileResponse, HTMLResponse, Response  # noqa: PLC0415
    here = Path(__file__).resolve().parent

    def _html(name: str):
        r = HTMLResponse((here / name).read_text(encoding="utf-8"))
        r.headers["Cache-Control"] = "no-store"
        r.headers["X-Frame-Options"] = "SAMEORIGIN"
        return r

    def o_page(request, c=None):
        base = _base(request)
        s = _settings()
        if s.get("base") != base:
            with _LOCK:
                s2 = _read("settings.json", {})
                s2["base"] = base
                _write("settings.json", s2)
        return _html("page.html")

    def o_state(request, c=None):
        d = _state()
        d["redirect_uri"] = _base(request) + f"/ext/{SLUG}/fb-callback"
        return _json(d)

    async def o_settings(request, c=None):
        b = await _body(request)
        with _LOCK:
            s = _read("settings.json", {})
            for k, n in (("voice", 3000), ("audience", 600), ("signature", 300)):
                if k in b:
                    s[k] = _clip(b.get(k), n)
            if "app_id" in b:
                a = re.sub(r"\D", "", str(b.get("app_id") or ""))[:20]
                s["app_id"] = a or DEFAULT_APP_ID
            if "app_secret" in b:
                sec = _clip(b.get("app_secret"), 64)
                if sec and not re.fullmatch(r"[0-9a-f]{32}", sec):
                    return _json({"ok": False, "error": "App Secret phải là 32 ký tự 0-9 a-f"}, 400)
                if sec:
                    s["app_secret"] = sec
                elif b.get("clear_secret"):
                    s.pop("app_secret", None)
            if "docs" in b and isinstance(b.get("docs"), list):
                s["docs"] = [_clip(x, 200) for x in b["docs"] if _clip(x, 200) and ".." not in str(x)][:8]
            _write("settings.json", s)
            try:
                os.chmod(_dir() / "settings.json", 0o600)
            except OSError:
                pass
        return _json({"ok": True})

    # ---- đăng nhập Facebook (chỉ lấy tên + ảnh) ----
    def o_fb_start(request, c=None):
        s = _settings()
        now = time.time()
        for k in [k for k, v in _STATES.items() if now - v > 900]:
            _STATES.pop(k, None)
        st = secrets.token_urlsafe(24)
        _STATES[st] = now
        try:
            from messenger_bot import GRAPH_VERSION  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            GRAPH_VERSION = "v23.0"
        q = {"client_id": s["app_id"], "redirect_uri": _base(request) + f"/ext/{SLUG}/fb-callback", "state": st,
             "response_type": "token", "scope": "pages_show_list"}
        return _json({"ok": True, "url": f"https://www.facebook.com/{GRAPH_VERSION}/dialog/oauth?" + urlencode(q)})

    def o_fb_callback(request, c=None):
        return _html("callback.html")

    async def o_fb_finish(request, c=None):
        b = await _body(request)
        st, tok = _clip(b.get("state"), 80), _clip(b.get("token"), 600)
        if not st or _STATES.pop(st, None) is None:
            return _json({"ok": False, "error": "Phiên đăng nhập đã hết hạn, bấm Đăng nhập Facebook lại"}, 400)
        if not tok:
            return _json({"ok": False, "error": _clip(b.get("error"), 300) or "Facebook không trả mã đăng nhập"}, 400)
        import httpx  # noqa: PLC0415
        s = _settings()
        params = {"fields": "id,name,picture.width(240).height(240)", "access_token": tok}
        if s.get("app_secret"):
            params["appsecret_proof"] = hmac.new(s["app_secret"].encode(), tok.encode(), hashlib.sha256).hexdigest()
        try:
            async with httpx.AsyncClient(timeout=20) as cl:
                r = await cl.get("https://graph.facebook.com/v23.0/me", params=params)
                d = r.json()
                if "error" in d:
                    msg = str((d.get("error") or {}).get("message") or "lỗi Facebook")
                    if "appsecret_proof" in msg:
                        msg = "App Meta đang bật “Require App Secret”: dán App Secret vào ô bên dưới rồi đăng nhập lại."
                    return _json({"ok": False, "error": msg[:300]}, 400)
                prof = {"fb_id": _clip(d.get("id"), 40), "name": _clip(d.get("name"), 120), "linked_at": int(time.time()),
                        "has_avatar": False}
                pic = (((d.get("picture") or {}).get("data") or {}).get("url")) or ""
                if pic.startswith("https://"):
                    pr = await cl.get(pic, follow_redirects=True)
                    if pr.status_code == 200 and pr.content[:3] in (b"\xff\xd8\xff", b"\x89PN") and len(pr.content) < 2_000_000:
                        (_dir() / "avatar.img").write_bytes(pr.content)
                        prof["has_avatar"] = True
        except Exception as e:  # noqa: BLE001
            return _json({"ok": False, "error": "Không gọi được Facebook: " + str(e)[:200]}, 502)
        # Mã truy cập không được lưu: chỉ dùng một lần ở trên.
        _write("profile.json", prof)
        return _json({"ok": True, "profile": prof})

    async def o_fb_unlink(request, c=None):
        for n in ("profile.json", "avatar.img"):
            try:
                (_dir() / n).unlink()
            except OSError:
                pass
        return _json({"ok": True})

    def o_avatar(request, c=None):
        p = _dir() / "avatar.img"
        if not p.is_file():
            return Response(status_code=404)
        raw = p.read_bytes()
        return Response(raw, media_type="image/png" if raw[:3] == b"\x89PN" else "image/jpeg",
                        headers={"Cache-Control": "private, max-age=300"})

    # ---- ý tưởng ----
    async def o_ideas(request, c=None):
        b = await _body(request)
        if _busy().get("ideas"):
            return _json({"ok": False, "error": "Đang nghĩ ý tưởng, chờ chút"}, 409)
        try:
            n = min(max(int(b.get("n") or 6), 1), 12)
        except (TypeError, ValueError):
            n = 6
        _set_busy(ideas=int(time.time()), ideas_err="")
        _spawn(_job_ideas(_clip(b.get("topic"), 500), n))
        return _json({"ok": True})

    async def o_idea_del(request, c=None):
        b = await _body(request)
        iid = _clip(b.get("id"), 20)
        with _LOCK:
            _write("ideas.json", [x for x in _read("ideas.json", []) if x.get("id") != iid])
        return _json({"ok": True})

    # ---- bài ----
    async def o_post_new(request, c=None):
        b = await _body(request)
        idea = next((x for x in _read("ideas.json", []) if x.get("id") == _clip(b.get("idea"), 20)), None)
        title = _clip(b.get("title"), 120) or (idea or {}).get("title") or ""
        text = _clip(b.get("text"), 8000)
        own = bool(b.get("self"))
        if not title and not text:
            return _json({"ok": False, "error": "Nhập chủ đề bài hoặc chọn một ý tưởng"}, 400)
        now = int(time.time())
        p = {"id": "p_" + secrets.token_hex(5), "title": title or text.splitlines()[0][:80],
             "angle": (idea or {}).get("angle") or _clip(b.get("instruction"), 400), "hook": (idea or {}).get("hook") or "",
             "text": text, "media": [], "when": 0, "status": "draft", "busy": "" if (text or own) else "write", "busy_at": now, "err": "",
             "created": now, "updated": now}
        with _LOCK:
            items = _posts()
            if len([x for x in items if x.get("status") != "posted"]) >= MAX_POSTS:
                return _json({"ok": False, "error": "Quá nhiều bài chưa đăng, xoá bớt"}, 400)
            items.append(p)
            _save_posts(items)
            if idea:
                ideas = _read("ideas.json", [])
                for x in ideas:
                    if x.get("id") == idea["id"]:
                        x["used"] = p["id"]
                _write("ideas.json", ideas)
        if not text and not own:
            _spawn(_job_write(p["id"], _clip(b.get("instruction"), 1000)))
        return _json({"ok": True, "post": _pub_post(p)})

    async def o_post_write(request, c=None):
        b = await _body(request)
        pid = _clip(b.get("id"), 20)
        p = next((x for x in _posts() if x.get("id") == pid), None)
        if not p:
            return _json({"ok": False, "error": "Không thấy bài"}, 404)
        if p.get("busy") and not _stale(p["busy"], p.get("busy_at")):
            return _json({"ok": False, "error": "Bài đang được xử lý, chờ chút"}, 409)
        _patch_post(pid, busy="write", busy_at=int(time.time()), err="")
        _spawn(_job_write(pid, _clip(b.get("instruction"), 1000)))
        return _json({"ok": True})

    async def o_post_save(request, c=None):
        b = await _body(request)
        pid = _clip(b.get("id"), 20)
        kw = {}
        if "title" in b:
            kw["title"] = _clip(b.get("title"), 120)
        if "text" in b:
            kw["text"] = _clip(b.get("text"), 8000)
            kw["err"] = ""
        if "when" in b:
            try:
                w = int(b.get("when") or 0)
            except (TypeError, ValueError):
                w = 0
            kw["when"] = w if w > 0 else 0
            kw["reminded"] = 0
        if "status" in b and b.get("status") in ("draft", "ready", "posted"):
            kw["status"] = b["status"]
            kw["posted_at"] = int(time.time()) if b["status"] == "posted" else 0
        p = _patch_post(pid, **kw)
        if not p:
            return _json({"ok": False, "error": "Không thấy bài"}, 404)
        return _json({"ok": True, "post": _pub_post(p)})

    async def o_post_del(request, c=None):
        b = await _body(request)
        pid = _clip(b.get("id"), 20)
        with _LOCK:
            _save_posts([x for x in _posts() if x.get("id") != pid])
        return _json({"ok": True})

    async def o_media(request, c=None):
        b = await _body(request)
        pid = _clip(b.get("id"), 20)
        kind = "video" if b.get("kind") == "video" else "image"
        p = next((x for x in _posts() if x.get("id") == pid), None)
        if not p:
            return _json({"ok": False, "error": "Không thấy bài"}, 404)
        if p.get("busy") and not _stale(p["busy"], p.get("busy_at")):
            return _json({"ok": False, "error": "Bài đang được xử lý, chờ chút"}, 409)
        if not (p.get("text") or "").strip():
            return _json({"ok": False, "error": "Bài chưa có nội dung"}, 400)
        _patch_post(pid, busy=kind, busy_at=int(time.time()), err="")
        _spawn(_job_media(pid, kind, _clip(b.get("provider"), 20), _clip(b.get("size"), 12), _clip(b.get("note"), 400)))
        return _json({"ok": True})

    async def o_media_del(request, c=None):
        b = await _body(request)
        pid, path = _clip(b.get("id"), 20), _clip(b.get("path"), 300)
        with _LOCK:
            items = _posts()
            p = next((x for x in items if x.get("id") == pid), None)
            if p is not None:
                p["media"] = [m for m in (p.get("media") or []) if m.get("path") != path]
                _save_posts(items)
        return _json({"ok": True})

    for path, h, mt in (("", o_page, ("GET",)), ("api/state", o_state, ("GET",)), ("api/settings", o_settings, ("POST",)),
                        ("api/fb-start", o_fb_start, ("POST",)), ("fb-callback", o_fb_callback, ("GET",)),
                        ("api/fb-finish", o_fb_finish, ("POST",)), ("api/fb-unlink", o_fb_unlink, ("POST",)),
                        ("avatar", o_avatar, ("GET",)), ("api/ideas", o_ideas, ("POST",)), ("api/idea-del", o_idea_del, ("POST",)),
                        ("api/post-new", o_post_new, ("POST",)), ("api/post-write", o_post_write, ("POST",)),
                        ("api/post-save", o_post_save, ("POST",)), ("api/post-del", o_post_del, ("POST",)),
                        ("api/media", o_media, ("POST",)), ("api/media-del", o_media_del, ("POST",))):
        ctx.register_http(path, h, methods=mt)

    # Một luồng nhắc cho cả tiến trình; bản module nạp sau tiếp quản (luồng cũ thấy gen đổi thì dừng).
    _RT.gen = gen
    th = threading.Thread(target=_remind_loop, args=(gen,), name="star-fbcanhan-remind", daemon=True)
    th.start()
    _RT.thread = th
