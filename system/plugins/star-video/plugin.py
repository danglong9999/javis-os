"""Star OS (fork) - plugin "Tạo video AI": Kling, Seedance (BytePlus ModelArk), Google (Gemini Omni Flash).

Google đã tắt Veo trên Gemini API (veo-3.x preview tắt 22/10/2026); dịch vụ thay thế trên cùng API key là Gemini Omni
Flash (Interactions API), nên mục "Google" dùng mô hình đó.

Vì sao là plugin riêng chứ không dùng kết nối "API tuỳ chỉnh": tạo video là việc chạy nền (gửi yêu cầu, chờ vài phút,
tải tệp mp4 về), còn công cụ API chung chỉ gửi/nhận chữ. Kling lại không dùng khoá cố định mà ký mã JWT sống 30 phút từ
cặp Access Key / Secret Key.

- Khoá API: chủ dán ở trang riêng /ext/star-video/ (cần đăng nhập dashboard). Lưu MÃ HOÁ (secrets_store) trong
  <state>/star-video/config.json. Mô hình không bao giờ thấy khoá: không có trong mô tả tool, không có trong kết quả.
- Việc tạo: <state>/star-video/jobs.json. `star_video_create` gửi yêu cầu rồi chờ tối đa ~4 phút; chưa xong thì trả mã
  việc để gọi `star_video_status` chờ tiếp. Xong thì tải mp4 vào attachments/ của brain đang làm việc.
- Chỉ gọi đúng máy chủ của từng dịch vụ; tệp tải về phải là video và dưới trần dung lượng.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

import image_gen
import secrets_store

_LOCK = threading.Lock()
_WAIT_S = 240          # mỗi lần gọi tool chờ tối đa chừng này rồi trả mã việc
_POLL_S = 8
_MAX_VIDEO = 300 * 1024 * 1024
_MAX_PROMPT = 2500

PROVIDERS = {
    "kling": {"name": "Kling AI", "fields": ["api_key", "access_key", "secret_key", "base_url", "model"],
              "default_model": "kling-4.0-flash"},
    "seedance": {"name": "Seedance (BytePlus ModelArk)", "fields": ["api_key", "base_url", "model"],
                 "default_model": "dreamina-seedance-2-0-fast-260128"},
    "google": {"name": "Google Gemini Omni (thay Veo)", "fields": ["api_key", "model"],
               "default_model": "gemini-omni-1.2-flash"},
    "heygen": {"name": "HeyGen (người dẫn nói)", "fields": ["api_key", "avatar_id", "voice_id"], "default_model": "avatar_iv"},
    "elevenlabs": {"name": "ElevenLabs (lồng tiếng Việt)", "fields": ["api_key", "voice_id", "model"], "default_model": "eleven_v3"},
}
GEN = ("kling", "seedance", "google")       # dịch vụ tạo video từ mô tả (star_video_create)
_SECRET_FIELDS = {"access_key", "secret_key", "api_key"}
_DEFAULT_BASE = {"kling": "https://api-singapore.klingai.com",
                 "seedance": "https://ark.ap-southeast.bytepluses.com/api/v3",
                 "google": "https://generativelanguage.googleapis.com/v1beta",
                 "heygen": "https://api.heygen.com", "elevenlabs": "https://api.elevenlabs.io"}
# Máy chủ được phép cho từng dịch vụ: base_url chủ nhập phải nằm trong danh sách này, để khoá không đi nơi khác.
_ALLOWED_HOSTS = {"kling": ("klingai.com",), "seedance": ("bytepluses.com", "volces.com"),
                  "google": ("googleapis.com",), "heygen": ("heygen.com",), "elevenlabs": ("elevenlabs.io",)}
_ASPECTS = ("9:16", "16:9", "1:1", "4:5")


# ---------------------------------------------------------------- lưu trữ
def _dir(ctx) -> Path:
    d = Path(getattr(ctx, "state_dir", None) or "/data/state") / "star-video"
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
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def _config(ctx) -> dict:
    raw = _read(_dir(ctx) / "config.json", {})
    out = {}
    for prov, spec in PROVIDERS.items():
        c = raw.get(prov) or {}
        out[prov] = {f: (secrets_store.decrypt(c.get(f, "")) if f in _SECRET_FIELDS else str(c.get(f) or ""))
                     for f in spec["fields"]}
    out["default"] = str(raw.get("default") or "")
    return out


def _ready(cfg: dict, prov: str) -> bool:
    c = cfg.get(prov) or {}
    if prov == "kling":
        return bool(c.get("api_key") or (c.get("access_key") and c.get("secret_key")))
    return bool(c.get("api_key"))


def _base(cfg: dict, prov: str) -> str:
    b = (cfg.get(prov) or {}).get("base_url") or _DEFAULT_BASE[prov]
    return b.rstrip("/")


def _host_ok(prov: str, url: str) -> bool:
    try:
        u = urlparse(url)
    except ValueError:
        return False
    h = (u.hostname or "").lower()
    return u.scheme == "https" and any(h == a or h.endswith("." + a) for a in _ALLOWED_HOSTS[prov])


def _jobs(ctx) -> dict:
    return _read(_dir(ctx) / "jobs.json", {})


def _save_job(ctx, job: dict) -> None:
    with _LOCK:
        jobs = _jobs(ctx)
        jobs[job["id"]] = job
        if len(jobs) > 300:   # giữ 300 việc gần nhất
            for k in sorted(jobs, key=lambda k: jobs[k].get("created", 0))[:-300]:
                jobs.pop(k, None)
        _write(_dir(ctx) / "jobs.json", jobs)


def _client() -> httpx.AsyncClient:
    # Mạng VPS tới vài dịch vụ nước ngoài chập chờn: ép IPv4, thử lại khi lỗi kết nối (chưa gửi gì nên an toàn).
    return httpx.AsyncClient(timeout=httpx.Timeout(60, connect=20),
                             transport=httpx.AsyncHTTPTransport(retries=3, local_address="0.0.0.0"))


def _scrub(text: str, cfg: dict) -> str:
    s = str(text or "")
    for prov in PROVIDERS:
        for f in _SECRET_FIELDS:
            v = (cfg.get(prov) or {}).get(f)
            if v and len(v) > 4:
                s = s.replace(v, "***")
    return s[:600]


# ---------------------------------------------------------------- tải video về brain
async def _download(ctx_vault: str | None, url: str, headers: dict, prov: str, job_id: str) -> str:
    if not _host_ok_download(prov, url):
        raise RuntimeError("Địa chỉ video không thuộc máy chủ của dịch vụ, không tải.")
    vault = image_gen._resolve_vault(ctx_vault).resolve()
    d = image_gen._attachments_dir(vault)
    name = f"star-video-{time.strftime('%Y%m%d-%H%M%S')}-{prov}-{job_id[-6:]}.mp4"
    dest = d / name
    tmp = dest.with_suffix(".part")
    size = 0
    async with _client() as c:
        async with c.stream("GET", url, headers=headers or {}, follow_redirects=True) as r:
            if r.status_code >= 400:
                raise RuntimeError(f"Tải video lỗi HTTP {r.status_code}")
            ctype = r.headers.get("content-type", "")
            if ctype and not (ctype.startswith("video/") or "octet-stream" in ctype):
                raise RuntimeError(f"Tệp trả về không phải video ({ctype})")
            with open(tmp, "wb") as f:
                async for chunk in r.aiter_bytes(1 << 16):
                    size += len(chunk)
                    if size > _MAX_VIDEO:
                        raise RuntimeError("Video quá lớn (trên 300MB)")
                    f.write(chunk)
    if size < 1000:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("Tệp video tải về rỗng")
    os.replace(tmp, dest)
    return str(dest.relative_to(vault))


def _host_ok_download(prov: str, url: str) -> bool:
    """Video của Kling / Seedance nằm trên CDN riêng (không phải máy chủ API), nên chỉ đòi https và không trỏ vào mạng
    nội bộ. Veo thì tải qua chính Gemini API (cần khoá) nên phải đúng googleapis.com."""
    try:
        u = urlparse(url)
    except ValueError:
        return False
    if u.scheme != "https" or not u.hostname:
        return False
    if prov == "google":
        return _host_ok("google", url)
    h = u.hostname.lower()
    return not (h in ("localhost",) or h.endswith(".local") or re.match(r"^(10|127|169\.254|172\.(1[6-9]|2\d|3[01])|192\.168)\.", h))


# ---------------------------------------------------------------- công cụ cho mô hình
def _pick(cfg: dict, want: str) -> str | None:
    want = (want or "").strip().lower()
    if want in GEN:
        return want if _ready(cfg, want) else None
    if cfg.get("default") in GEN and _ready(cfg, cfg["default"]):
        return cfg["default"]
    return next((p for p in GEN if _ready(cfg, p)), None)


def _not_ready_msg() -> str:
    return ("Chưa có dịch vụ video nào được cài khoá. Chủ vào Plugin > \"Tạo video AI\" > Mở trang để dán khoá Kling, "
            "Seedance hoặc Google. KHÔNG tự xin khoá trong chat.")


async def _run_until(ctx, cfg: dict, job: dict, vault_root: str | None) -> dict:
    """Hỏi trạng thái tới khi xong hoặc hết _WAIT_S. Xong thì tải video về brain."""
    prov = job["provider"]
    t_end = time.monotonic() + _WAIT_S
    while True:
        try:
            st = await ADAPTERS[prov]["poll"](cfg, job)
        except httpx.HTTPError as e:
            st = {"state": "running", "warn": f"lỗi mạng khi hỏi trạng thái: {type(e).__name__}"}
        if st["state"] == "failed":
            job.update(status="failed", error=_scrub(st.get("error") or "dịch vụ báo lỗi", cfg), updated=int(time.time()))
            _save_job(ctx, job)
            return job
        if st["state"] == "done":
            try:
                if st.get("file"):
                    rel = _adopt_file(vault_root, st["file"], prov, job["id"])
                else:
                    rel = await _download(vault_root, st["url"], st.get("headers") or {}, prov, job["id"])
                await _fit_aspect(vault_root, rel, job["aspect"])
            except Exception as e:  # noqa: BLE001
                job.update(status="failed", error=_scrub(f"tạo xong nhưng tải video về lỗi: {e}", cfg), updated=int(time.time()))
                _save_job(ctx, job)
                return job
            job.update(status="done", path=rel, updated=int(time.time()))
            _save_job(ctx, job)
            return job
        if time.monotonic() > t_end:
            job.update(status="running", updated=int(time.time()))
            _save_job(ctx, job)
            return job
        await asyncio.sleep(_POLL_S)


def _report(job: dict) -> str:
    if job.get("status") == "done":
        dur = f", {job['duration']} giây" if job.get("duration") else ""
        return (f"Video đã tạo xong ({PROVIDERS[job['provider']]['name']}, khổ {job.get('aspect')}{dur}), "
                f"lưu tại {job['path']}. Ghi đúng đường dẫn này trong câu trả lời để trang hiện video. "
                f"Video tạo bằng AI: khi đăng phải gắn nhãn \"Video tạo bằng AI\".")
    if job.get("status") == "failed":
        return f"ERROR: {PROVIDERS[job['provider']]['name']} không tạo được video (mã việc {job['id']}): {job.get('error')}"
    return (f"Video đang được {PROVIDERS[job['provider']]['name']} dựng (mã việc {job['id']}). "
            f"Gọi star_video_status với job_id=\"{job['id']}\" để chờ tiếp, đừng tạo lại (tạo lại là tốn tiền lần nữa).")


def register(ctx):
    def _check():
        return None if any(_ready(_config(ctx), p) for p in GEN) else _not_ready_msg()

    def _providers(args, cctx):
        cfg = _config(ctx)
        rows = []
        for p in GEN:
            spec = PROVIDERS[p]
            rows.append({"provider": p, "name": spec["name"], "ready": _ready(cfg, p),
                         "model": (cfg[p].get("model") or spec["default_model"]) if _ready(cfg, p) else None,
                         "aspects": list(_ASPECTS), "native_aspects": list(ADAPTERS[p]["native"]),
                         "durations": list(ADAPTERS[p]["durations"])})
        return {"default": _pick(cfg, ""), "providers": rows,
                "heygen_ready": _ready(cfg, "heygen"), "elevenlabs_ready": _ready(cfg, "elevenlabs"),
                "note": ("Chỉ dùng dịch vụ ready=true. Khổ ngoài native_aspects thì Star tạo khổ gần nhất rồi tự cắt giữa khung. "
                         "Khoá do chủ dán ở trang plugin, không hỏi khoá trong chat.")}

    async def _create(args, cctx):
        args = args or {}
        cfg = _config(ctx)
        prov = _pick(cfg, str(args.get("provider") or ""))
        if not prov:
            want = str(args.get("provider") or "").strip()
            return ("ERROR: " + (f"Dịch vụ '{want}' chưa được cài khoá. " if want else "") + _not_ready_msg())
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return "ERROR: thiếu 'prompt' (mô tả video: cảnh, chuyển động, góc máy, ánh sáng, không khí)."
        prompt = prompt[:_MAX_PROMPT]
        ad = ADAPTERS[prov]
        aspect = str(args.get("aspect_ratio") or "9:16").strip()
        if aspect not in _ASPECTS:
            return f"ERROR: khổ '{aspect}' không hợp lệ; chọn một trong {', '.join(_ASPECTS)}."
        try:
            dur = int(args.get("duration") or ad["durations"][0])
        except (TypeError, ValueError):
            dur = ad["durations"][0]
        if dur not in ad["durations"]:
            dur = min(ad["durations"], key=lambda x: abs(x - dur))
        img = None
        ipath = str(args.get("image") or "").strip()
        if ipath:
            ref = image_gen.read_reference_image(ipath, vault_root=cctx.vault_root)
            if not ref.get("ok"):
                return "ERROR: " + str(ref.get("error"))
            mime, b64 = ref["data_url"][5:].split(";base64,", 1)
            img = {"mime": mime, "b64": b64, "path": ipath}
        job = {"id": "vid_" + secrets.token_hex(6), "provider": prov, "model": cfg[prov].get("model") or PROVIDERS[prov]["default_model"],
               "prompt": prompt, "aspect": aspect, "ask_aspect": _nearest(aspect, ad["native"]), "duration": dur, "image": ipath or None,
               "status": "submitting", "created": int(time.time())}
        try:
            job["remote_id"] = await ad["submit"](cfg, job, img, str(args.get("negative_prompt") or "")[:500])
        except Exception as e:  # noqa: BLE001
            return "ERROR: " + _scrub(f"{PROVIDERS[prov]['name']} từ chối yêu cầu: {e}", cfg)
        job["status"] = "running"
        _save_job(ctx, job)
        job = await _run_until(ctx, cfg, job, cctx.vault_root)
        return _report(job)

    async def _status(args, cctx):
        jid = str((args or {}).get("job_id") or "").strip()
        job = _jobs(ctx).get(jid)
        if not job:
            return f"ERROR: không thấy việc '{jid}'."
        if job.get("status") in ("done", "failed"):
            return _report(job)
        job = await _run_until(ctx, _config(ctx), job, cctx.vault_root)
        return _report(job)

    ctx.register_tool(
        name="star_video_providers", min_mode="readonly", handler=_providers,
        description=("Xem dịch vụ tạo video AI nào đã sẵn sàng (Kling, Seedance, Google), mô hình, khổ và độ dài làm được. "
                     "Gọi trước star_video_create khi chưa biết dùng dịch vụ nào."),
        schema={"type": "object", "properties": {}},
    )
    ctx.register_tool(
        name="star_video_create", min_mode="safe", handler=_create, check_fn=_check,
        description=("TẠO VIDEO AI ngắn (có chuyển động thật) bằng Kling, Seedance hoặc Google Gemini Omni. TỐN TIỀN của chủ mỗi "
                     "lần gọi: chỉ gọi khi việc được giao cần video, mỗi cảnh gọi MỘT lần, không thử đi thử lại. "
                     "Tham số: prompt (mô tả cảnh bằng tiếng Anh càng tốt: chủ thể, hành động, góc máy, ánh sáng), "
                     "provider (kling|seedance|google, bỏ trống = dịch vụ mặc định chủ chọn), aspect_ratio (9:16|16:9|1:1|4:5), "
                     "duration (giây), image (ảnh đầu trong brain để dựng chuyển động từ ảnh, tuỳ chọn), negative_prompt. "
                     "Chờ tối đa ~4 phút; chưa xong thì trả mã việc để gọi star_video_status. Xong trả đường dẫn mp4 trong "
                     "attachments/."),
        schema={"type": "object", "properties": {
            "prompt": {"type": "string", "description": "Mô tả video: chủ thể, hành động, chuyển động máy quay, ánh sáng, phong cách"},
            "provider": {"type": "string", "enum": ["kling", "seedance", "google"], "description": "Bỏ trống để dùng dịch vụ mặc định"},
            "aspect_ratio": {"type": "string", "enum": list(_ASPECTS), "description": "Khổ video, mặc định 9:16"},
            "duration": {"type": "integer", "description": "Độ dài giây, thường 5-10"},
            "image": {"type": "string", "description": "Đường dẫn ảnh đầu trong brain (vd attachments/abc.png) - dựng video từ ảnh"},
            "negative_prompt": {"type": "string", "description": "Thứ không muốn xuất hiện (tuỳ chọn)"}},
            "required": ["prompt"]},
    )
    ctx.register_tool(
        name="star_video_status", min_mode="readonly", handler=_status,
        description=("Chờ tiếp / xem kết quả một video đang tạo bằng star_video_create (job_id dạng vid_...). Chờ tối đa "
                     "~4 phút mỗi lần gọi; xong thì trả đường dẫn mp4. Dùng thay cho việc tạo lại."),
        schema={"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
    )

    def _h_page(request, c=None):
        return _page(ctx, request)

    async def _h_save(request, c=None):
        return await _save_page(ctx, request)

    def _h_status(request, c=None):
        return _status_json(ctx)

    ctx.register_http("", _h_page, methods=("GET",))
    ctx.register_http("save", _h_save, methods=("POST",))
    ctx.register_http("status", _h_status, methods=("GET",))

    async def _h_avatars(request, c=None):
        return await _browse(ctx, "avatars", request.query_params.get("src") or "heygen")

    async def _h_voices(request, c=None):
        return await _browse(ctx, "voices", request.query_params.get("src") or "elevenlabs")

    ctx.register_http("avatars", _h_avatars, methods=("GET",))
    ctx.register_http("voices", _h_voices, methods=("GET",))
    _register_av(ctx)


# ---------------------------------------------------------------- trang cài khoá (/ext/star-video/)
_LABEL = {"access_key": "Access Key (kiểu cũ, tuỳ chọn)", "secret_key": "Secret Key (kiểu cũ, tuỳ chọn)", "api_key": "API key", "base_url": "Địa chỉ API (tuỳ chọn)",
          "model": "Mô hình (tuỳ chọn)", "avatar_id": "Avatar mặc định (avatar_id)", "voice_id": "Giọng mặc định (voice_id)"}
_HELP = {
    "kling": "Tạo API key ở trang nhà phát triển của Kling AI (kling.ai, mục API keys); tài khoản API nạp tiền riêng với gói thành viên. Có sẵn cặp Access Key / Secret Key kiểu cũ thì dán cặp đó thay cho API key (dùng mô hình kling-v2-6).",
    "seedance": "Tạo API key ở BytePlus ModelArk (console.byteplus.com > ModelArk > API Keys) và kích hoạt mô hình Seedance trong mục quản lý mô hình. Seedance 2.x từ chối ảnh khuôn mặt người thật làm ảnh đầu.",
    "heygen": "Video có người dẫn (avatar) nói theo kịch bản, khớp khẩu hình. Tạo API key ở HeyGen (app.heygen.com > Settings > API); API tính tiền riêng bằng ví nạp trước, không cần gói HeyGen. Có ElevenLabs thì Star lồng giọng ElevenLabs cho avatar (giọng tiếng Việt tốt hơn). Khổ: 9:16, 16:9, 1:1, 4:5. Chỉ dùng avatar có sẵn của HeyGen hoặc avatar của chính người đã đồng ý.",
    "elevenlabs": "Giọng đọc tiếng Việt cho video (kèm phụ đề .srt). Tạo API key ở elevenlabs.io > Developers > API Keys. Gói miễn phí không được dùng thương mại: cần gói Starter trở lên. Mô hình mặc định eleven_v3 (eleven_flash_v2_5 rẻ hơn một nửa); eleven_multilingual_v2 KHÔNG đọc tiếng Việt.",
    "google": "Google đã tắt Veo trên Gemini API; mục này dùng mô hình thay thế Gemini Omni Flash với cùng API key. Tạo key ở Google AI Studio (aistudio.google.com > Get API key), dự án phải bật thanh toán. Chỉ làm khổ 16:9 và 9:16; khổ khác Star tự cắt.",
}


def _status_json(ctx) -> dict:
    cfg = _config(ctx)
    return {"ok": True, "default": _pick(cfg, ""),
            "providers": [{"provider": p, "name": PROVIDERS[p]["name"], "ready": _ready(cfg, p), "aspects": list(_ASPECTS),
                           "native": list(ADAPTERS[p]["native"])} for p in GEN],
            "heygen": {"ready": _ready(cfg, "heygen"), "avatar": bool(cfg["heygen"].get("avatar_id"))},
            "elevenlabs": {"ready": _ready(cfg, "elevenlabs")}}


def _mask(v: str) -> str:
    return ("đã lưu, kết thúc bằng …" + v[-4:]) if v else "chưa có"


def _page(ctx, request, msg: str = ""):
    from starlette.responses import HTMLResponse
    cfg = _config(ctx)
    jobs = sorted(_jobs(ctx).values(), key=lambda j: j.get("created", 0), reverse=True)[:15]
    blocks = []
    for p, spec in PROVIDERS.items():
        rows = []
        for f in spec["fields"]:
            v = cfg[p].get(f, "")
            if f in _SECRET_FIELDS:
                rows.append(f'<label>{_LABEL[f]} <small>({html.escape(_mask(v))})</small>'
                            f'<input name="{p}.{f}" type="password" autocomplete="off" placeholder="Dán để thay, để trống là giữ nguyên"></label>')
            else:
                ph = _DEFAULT_BASE[p] if f == "base_url" else ("" if f in ("avatar_id", "voice_id") else spec["default_model"])
                pick = (f' <a href="#" class="browse" data-kind="{"avatars" if f == "avatar_id" else "voices"}" data-src="{p}" data-target="{p}.{f}">Chọn từ danh sách</a>'
                        if f in ("avatar_id", "voice_id") else "")
                rows.append(f'<label>{_LABEL[f]}{pick}<input name="{p}.{f}" id="{p}.{f}" value="{html.escape(v)}" placeholder="{html.escape(ph)}"></label>')
        ready = _ready(cfg, p)
        extra = (f' Khổ dịch vụ làm thẳng: {", ".join(ADAPTERS[p]["native"])} (khổ khác Star tạo khổ gần nhất rồi cắt); độ dài: '
                 f'{", ".join(str(x) for x in ADAPTERS[p]["durations"])} giây.') if p in GEN else ""
        blocks.append(
            f'<section><h2>{html.escape(spec["name"])} <span class="{"ok" if ready else "no"}">{"Sẵn sàng" if ready else "Chưa có khoá"}</span></h2>'
            f'<p class="help">{html.escape(_HELP[p])}{extra}</p>{"".join(rows)}<div class="pick" id="pick-{p}"></div>'
            f'<label class="chk"><input type="checkbox" name="{p}.clear" value="1"> Xoá khoá của dịch vụ này</label></section>')
    opts = "".join(f'<option value="{p}"{" selected" if cfg.get("default") == p else ""}>{html.escape(s["name"])}</option>'
                   for p, s in PROVIDERS.items() if p in GEN)
    jrows = "".join(
        f'<tr><td>{time.strftime("%d/%m %H:%M", time.localtime(j.get("created", 0)))}</td><td>{html.escape(PROVIDERS.get(j.get("provider"), {}).get("name", ""))}</td>'
        f'<td>{html.escape(j.get("aspect") or "")}{(" · " + str(j.get("duration")) + "s") if j.get("duration") else ""}</td><td>{html.escape({"done": "Xong", "failed": "Lỗi", "running": "Đang dựng"}.get(j.get("status"), j.get("status") or ""))}</td>'
        f'<td>{html.escape(j.get("path") or j.get("error") or "")}</td></tr>' for j in jobs) or '<tr><td colspan="5">Chưa có video nào.</td></tr>'
    body = f"""<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tạo video AI · Star OS</title><style>
:root{{color-scheme:light dark;--bg:#0f1117;--card:#171a22;--line:#2a2f3a;--text:#e8eaf0;--muted:#9aa3b2;--acc:#ff7a1a;--ok:#2e9d5b;--no:#c77700}}
@media (prefers-color-scheme:light){{:root{{--bg:#f6f7f9;--card:#fff;--line:#e2e5ea;--text:#1b1e24;--muted:#5d6675}}}}
body{{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
main{{max-width:860px;margin:0 auto;padding:24px 16px 60px}}h1{{font-size:22px;margin:0 0 4px}}.lead{{color:var(--muted);margin:0 0 18px}}
section{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px;margin:0 0 14px}}
h2{{font-size:16px;margin:0 0 6px;display:flex;gap:8px;align-items:center}}h2 span{{font-size:11.5px;padding:2px 9px;border-radius:999px;color:#fff}}
.ok{{background:var(--ok)}}.no{{background:var(--no)}}.help{{color:var(--muted);margin:0 0 10px;font-size:13px}}
label{{display:flex;flex-direction:column;gap:4px;margin:8px 0;font-size:13px}}label small{{color:var(--muted)}}
input:not([type=checkbox]),select{{padding:9px 11px;border-radius:9px;border:1px solid var(--line);background:var(--bg);color:var(--text);font:inherit}}
.chk{{flex-direction:row;align-items:center;gap:6px;color:var(--muted)}}
button{{padding:10px 18px;border:0;border-radius:10px;background:var(--acc);color:#fff;font:inherit;font-weight:600;cursor:pointer}}
.msg{{padding:10px 12px;border-radius:10px;background:var(--card);border:1px solid var(--ok);margin-bottom:14px}}
table{{width:100%;border-collapse:collapse;font-size:12.5px}}a.browse{{font-size:12px;color:var(--acc)}}
.pick{{display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:8px;margin:6px 0}}.pick:empty{{display:none}}
.pick div{{border:1px solid var(--line);border-radius:10px;padding:6px;cursor:pointer;font-size:12px}}.pick div:hover{{border-color:var(--acc)}}
.pick img{{width:100%;aspect-ratio:1;object-fit:cover;border-radius:8px}}.pick audio{{width:100%;height:28px}}.pick small{{color:var(--muted);display:block}}td{{border-top:1px solid var(--line);padding:6px 4px;vertical-align:top;word-break:break-word}}
</style></head><body><main><h1>Tạo video AI</h1>
<p class="lead">Dán khoá API của dịch vụ bạn dùng. Khoá được lưu mã hoá trên máy chủ Star, các cộng sự AI không nhìn thấy khoá. Mỗi video tạo ra trừ tiền vào tài khoản của bạn ở dịch vụ đó.</p>
{f'<div class="msg">{html.escape(msg)}</div>' if msg else ''}
<form method="post" action="save">
<section><h2>Dịch vụ mặc định</h2><p class="help">Dùng khi cộng sự không chỉ định dịch vụ. Dịch vụ chưa có khoá sẽ bị bỏ qua.</p>
<select name="default"><option value="">Tự chọn dịch vụ đầu tiên đã có khoá</option>{opts}</select></section>
{''.join(blocks)}<button type="submit">Lưu</button></form>
<section style="margin-top:18px"><h2>Video gần đây</h2><table>{jrows}</table></section></main>
<script>
document.querySelectorAll("a.browse").forEach(function (a) {{
  a.onclick = function (e) {{
    e.preventDefault();
    var box = document.getElementById("pick-" + a.dataset.src); box.textContent = "Đang tải danh sách… (cần lưu API key trước)";
    fetch(a.dataset.kind + "?src=" + a.dataset.src, {{ credentials: "include" }}).then(function (r) {{ return r.json(); }}).then(function (d) {{
      box.innerHTML = "";
      if (!d.ok) {{ box.textContent = d.error || "Không tải được"; return; }}
      if (!d.items.length) {{ box.textContent = "Không có mục nào."; return; }}
      d.items.forEach(function (it) {{
        var c = document.createElement("div");
        if (it.image) {{ var im = document.createElement("img"); im.src = it.image; im.loading = "lazy"; c.appendChild(im); }}
        var b = document.createElement("b"); b.textContent = it.name; c.appendChild(b);
        var s = document.createElement("small"); s.textContent = it.note || ""; c.appendChild(s);
        if (it.audio) {{ var au = document.createElement("audio"); au.controls = true; au.preload = "none"; au.src = it.audio; c.appendChild(au); }}
        c.onclick = function (ev) {{ if (ev.target.tagName === "AUDIO") return; document.getElementById(a.dataset.target).value = it.id; box.innerHTML = ""; }};
        box.appendChild(c);
      }});
    }}).catch(function () {{ box.textContent = "Không tải được danh sách"; }});
  }};
}});
</script></body></html>"""
    return HTMLResponse(body)


async def _save_page(ctx, request):
    form = await request.form()
    with _LOCK:
        raw = _read(_dir(ctx) / "config.json", {})
        for p, spec in PROVIDERS.items():
            c = dict(raw.get(p) or {})
            if form.get(f"{p}.clear"):
                c = {}
            else:
                for f in spec["fields"]:
                    v = str(form.get(f"{p}.{f}") or "").strip()
                    if f in _SECRET_FIELDS:
                        if v:
                            c[f] = secrets_store.encrypt(v)
                    elif f == "base_url":
                        if v and not _host_ok(p, v):
                            return _page(ctx, request, f"Địa chỉ API của {spec['name']} không hợp lệ (chỉ nhận https trên máy chủ của dịch vụ). Chưa lưu gì.")
                        c[f] = v
                    else:
                        c[f] = v[:80]
            raw[p] = c
        d = str(form.get("default") or "")
        raw["default"] = d if d in GEN else ""
        _write(_dir(ctx) / "config.json", raw)
    return _page(ctx, request, "Đã lưu.")


# ---------------------------------------------------------------- khổ video
def _ratio(a: str) -> float:
    w, h = a.split(":")
    return float(w) / float(h)


def _nearest(aspect: str, native) -> str:
    if aspect in native:
        return aspect
    return min(native, key=lambda n: abs(_ratio(n) - _ratio(aspect)))


def _adopt_file(vault_root, src: str, prov: str, job_id: str) -> str:
    vault = image_gen._resolve_vault(vault_root).resolve()
    d = image_gen._attachments_dir(vault)
    dest = d / f"star-video-{time.strftime('%Y%m%d-%H%M%S')}-{prov}-{job_id[-6:]}.mp4"
    os.replace(src, dest)
    return str(dest.relative_to(vault))


async def _fit_aspect(vault_root, rel: str, aspect: str) -> None:
    """Dịch vụ không làm thẳng khổ chủ chọn (vd 4:5) thì video ra khổ gần nhất: cắt giữa khung cho đúng khổ bằng ffmpeg.
    Lệch dưới 2% thì để nguyên."""
    vault = image_gen._resolve_vault(vault_root).resolve()
    src = vault / rel
    pr = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(src),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await pr.communicate()
    try:
        w, h = (int(x) for x in out.decode().strip().split("x")[:2])
    except ValueError:
        return
    want = _ratio(aspect)
    if abs(w / h - want) / want < 0.02:
        return
    if w / h > want:
        cw, ch = int(h * want) // 2 * 2, h // 2 * 2
    else:
        cw, ch = w // 2 * 2, int(w / want) // 2 * 2
    tmp = src.with_name(src.stem + ".crop.mp4")
    pr = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-v", "error", "-i", str(src), "-vf", f"crop={cw}:{ch}", "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "20", "-c:a", "copy", str(tmp), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, err = await pr.communicate()
    if pr.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise RuntimeError("cắt khổ video lỗi: " + err.decode(errors="ignore")[-200:])
    os.replace(tmp, src)


def _err_text(r: httpx.Response) -> str:
    try:
        d = r.json()
    except ValueError:
        return f"HTTP {r.status_code}: {r.text[:200]}"
    if isinstance(d, list) and d and isinstance(d[0], dict):
        d = d[0]
    e = (d.get("error") or d.get("detail")) if isinstance(d, dict) else None
    if isinstance(e, dict):
        return f"HTTP {r.status_code}: {e.get('message') or e.get('code') or e}"
    if isinstance(d, dict) and (d.get("message") or d.get("msg")):
        return f"HTTP {r.status_code}: {d.get('message') or d.get('msg')}"
    return f"HTTP {r.status_code}: {str(d)[:200]}"


# ---------------------------------------------------------------- Kling
def _kling_jwt(ak: str, sk: str) -> str:
    def b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    now = int(time.time())
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64(json.dumps({"iss": ak, "exp": now + 1800, "nbf": now - 5}, separators=(",", ":")).encode())
    sig = b64(hmac.new(sk.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


def _kling_auth(c: dict) -> dict:
    tok = c.get("api_key") or _kling_jwt(c.get("access_key", ""), c.get("secret_key", ""))
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


def _kling_legacy(c: dict, model: str) -> bool:
    """Kiểu cũ (/v1/videos/..., model trong model_name): khi chỉ có cặp Access/Secret Key, hoặc chủ chọn mô hình kling-v..."""
    return model.startswith("kling-v") or not c.get("api_key")


async def _kling_submit(cfg, job, img, neg):
    c = cfg["kling"]
    base = _base(cfg, "kling")
    model = job["model"]
    if not c.get("api_key") and not model.startswith("kling-v"):
        model = "kling-v2-6"                          # cặp Access/Secret Key chỉ dùng được API kiểu cũ
    job["model"] = model
    if _kling_legacy(c, model):
        kind = "image2video" if img else "text2video"
        body = {"model_name": model, "prompt": job["prompt"], "mode": "std", "duration": str(job["duration"])}
        if neg:
            body["negative_prompt"] = neg
        if img:
            body["image"] = img["b64"]               # Kling kiểu cũ: base64 trần, không tiền tố data:
        else:
            job["ask_aspect"] = _nearest(job["aspect"], ("9:16", "16:9", "1:1"))   # kiểu cũ không có 3:4
            body["aspect_ratio"] = job["ask_aspect"]
        url = f"{base}/v1/videos/{kind}"
    else:
        kind = "new"
        if img:
            body = {"contents": [{"type": "prompt", "text": job["prompt"]},
                                 {"type": "first_frame", "url": img["b64"], "id": "frame_1"}],
                    "settings": {"duration": job["duration"]}}
            url = f"{base}/image-to-video/{model}"
        else:
            body = {"prompt": job["prompt"], "settings": {"aspect_ratio": job["ask_aspect"], "duration": job["duration"]}}
            url = f"{base}/text-to-video/{model}"
        body["options"] = {"watermark_info": {"enabled": False}}
    async with _client() as cl:
        r = await cl.post(url, headers=_kling_auth(c), json=body)
    d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code >= 400 or d.get("code", 0) != 0:
        raise RuntimeError(_err_text(r))
    tid = (d.get("data") or {}).get("task_id") or (d.get("data") or {}).get("id")
    if not tid:
        raise RuntimeError("Kling không trả mã việc")
    return f"{kind}:{tid}"


async def _kling_poll(cfg, job):
    c = cfg["kling"]
    base = _base(cfg, "kling")
    kind, tid = job["remote_id"].split(":", 1)
    async with _client() as cl:
        if kind == "new":
            r = await cl.get(f"{base}/tasks", params={"task_ids": tid}, headers=_kling_auth(c))
        else:
            r = await cl.get(f"{base}/v1/videos/{kind}/{tid}", headers=_kling_auth(c))
    if r.status_code >= 400:
        return {"state": "running"} if r.status_code >= 500 else {"state": "failed", "error": _err_text(r)}
    d = r.json().get("data")
    if isinstance(d, list):
        d = d[0] if d else {}
    elif isinstance(d, dict) and isinstance(d.get("tasks"), list):
        d = d["tasks"][0] if d["tasks"] else {}
    d = d or {}
    st = str(d.get("status") or d.get("task_status") or "")
    if st in ("succeeded", "succeed"):
        if kind == "new":
            vids = [o for o in (d.get("outputs") or []) if o.get("type") == "video" and o.get("url")]
            url = vids[0]["url"] if vids else ""
        else:
            vids = ((d.get("task_result") or {}).get("videos") or [])
            url = vids[0].get("url", "") if vids else ""
        return {"state": "done", "url": url} if url else {"state": "failed", "error": "Kling báo xong nhưng không có địa chỉ video"}
    if st == "failed":
        return {"state": "failed", "error": d.get("message") or d.get("task_status_msg") or "Kling báo lỗi"}
    return {"state": "running"}


# ---------------------------------------------------------------- Seedance (BytePlus ModelArk)
async def _seed_submit(cfg, job, img, neg):
    c = cfg["seedance"]
    content = [{"type": "text", "text": job["prompt"] + (f" Avoid: {neg}" if neg else "")}]
    if img:
        content.append({"type": "image_url", "image_url": {"url": f"data:{img['mime']};base64,{img['b64']}"}, "role": "first_frame"})
    body = {"model": job["model"], "content": content, "ratio": job["ask_aspect"], "duration": job["duration"],
            "resolution": "720p", "watermark": False}
    async with _client() as cl:
        r = await cl.post(f"{_base(cfg, 'seedance')}/contents/generations/tasks",
                          headers={"Authorization": f"Bearer {c['api_key']}", "Content-Type": "application/json"}, json=body)
    if r.status_code >= 400:
        raise RuntimeError(_err_text(r))
    tid = r.json().get("id")
    if not tid:
        raise RuntimeError("Seedance không trả mã việc")
    return tid


async def _seed_poll(cfg, job):
    c = cfg["seedance"]
    async with _client() as cl:
        r = await cl.get(f"{_base(cfg, 'seedance')}/contents/generations/tasks/{job['remote_id']}",
                         headers={"Authorization": f"Bearer {c['api_key']}"})
    if r.status_code >= 400:
        return {"state": "running"} if r.status_code >= 500 else {"state": "failed", "error": _err_text(r)}
    d = r.json()
    st = d.get("status")
    if st == "succeeded":
        url = (d.get("content") or {}).get("video_url")
        return {"state": "done", "url": url} if url else {"state": "failed", "error": "Seedance báo xong nhưng không có video"}
    if st in ("failed", "expired", "cancelled"):
        e = d.get("error") or {}
        return {"state": "failed", "error": (e.get("message") if isinstance(e, dict) else str(e)) or f"Seedance: {st}"}
    return {"state": "running"}


# ---------------------------------------------------------------- Google Gemini Omni Flash (Interactions API)
# Yêu cầu tạo giữ kết nối tới khi video xong (tài liệu không có chế độ chạy nền), nên gửi trong một tác vụ nền của máy
# chủ; tác vụ ghi kết quả vào sổ việc, `poll` chỉ đọc sổ. Máy chủ khởi động lại giữa chừng thì việc đó báo lỗi.
_G_TASKS: dict = {}


async def _google_submit(cfg, job, img, neg):
    c = cfg["google"]
    base = _base(cfg, "google")
    if img:
        inp = [{"type": "image", "data": img["b64"], "mime_type": img["mime"]}, {"type": "text", "text": job["prompt"]}]
    else:
        inp = job["prompt"]
    body = {"model": job["model"], "input": inp,
            "response_format": {"type": "video", "delivery": "uri", "aspect_ratio": job["ask_aspect"],
                                "resolution": "720p", "duration": f"{job['duration']}s"}}
    hdr = {"x-goog-api-key": c["api_key"], "Content-Type": "application/json"}
    rid = "g_" + secrets.token_hex(6)
    _G_TASKS[rid] = {"state": "running"}

    async def run():
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(900, connect=20),
                                         transport=httpx.AsyncHTTPTransport(retries=3, local_address="0.0.0.0")) as cl:
                r = await cl.post(f"{base}/interactions", headers=hdr, json=body)
                if r.status_code >= 400:
                    _G_TASKS[rid] = {"state": "failed", "error": _err_text(r)}
                    return
                d = r.json()
                part = None
                for s in d.get("steps") or []:
                    if s.get("type") == "model_output":
                        for p in s.get("content") or []:
                            if p.get("uri") or p.get("data"):
                                part = p
                                break
                if not part and isinstance(d.get("output_video"), dict):
                    part = d["output_video"]
                if not part:
                    _G_TASKS[rid] = {"state": "failed", "error": "Google không trả video: " + str(d.get("status") or "")[:80]}
                    return
                if part.get("data"):
                    f = Path(_G_TMP) / f"{rid}.mp4"
                    f.write_bytes(base64.b64decode(part["data"]))
                    _G_TASKS[rid] = {"state": "done", "file": str(f)}
                    return
                uri = part["uri"]
                m = re.search(r"files/([^/:?]+)", uri)
                for _ in range(90):            # tệp lớn: chờ tệp ACTIVE rồi tải bằng khoá
                    if not m:
                        break
                    fr = await cl.get(f"{base}/files/{m.group(1)}", headers={"x-goog-api-key": c["api_key"]})
                    stt = (fr.json() or {}).get("state") if fr.status_code < 400 else None
                    if stt == "ACTIVE":
                        break
                    if stt == "FAILED":
                        _G_TASKS[rid] = {"state": "failed", "error": "Google báo tạo video lỗi"}
                        return
                    await asyncio.sleep(5)
                dl = f"{base}/files/{m.group(1)}:download?alt=media" if m else uri
                _G_TASKS[rid] = {"state": "done", "url": dl, "headers": {"x-goog-api-key": c["api_key"]}}
        except Exception as e:  # noqa: BLE001
            _G_TASKS[rid] = {"state": "failed", "error": f"{type(e).__name__}: {e}"}

    asyncio.get_running_loop().create_task(run())
    return rid


async def _google_poll(cfg, job):
    st = _G_TASKS.get(job["remote_id"])
    if st is None:
        return {"state": "failed", "error": "Star đã khởi động lại khi Google đang dựng video, cần tạo lại"}
    return st


_G_TMP = "/tmp"

ADAPTERS = {
    "kling": {"submit": _kling_submit, "poll": _kling_poll, "native": ("9:16", "16:9", "1:1", "3:4"), "durations": (5, 10)},
    "seedance": {"submit": _seed_submit, "poll": _seed_poll, "native": ("9:16", "16:9", "1:1", "3:4"), "durations": (5, 10)},
    "google": {"submit": _google_submit, "poll": _google_poll, "native": ("9:16", "16:9"), "durations": (6, 8, 10)},
}


# ---------------------------------------------------------------- ElevenLabs: giọng đọc tiếng Việt
_VI_MODELS = {"eleven_v3": 5000, "eleven_flash_v2_5": 40000, "eleven_v4": 100000, "eleven_v4_turbo": 40000}


def _el_hdr(cfg) -> dict:
    return {"xi-api-key": cfg["elevenlabs"]["api_key"]}


async def _el_voice_id(ctx, cfg, want: str) -> str:
    """Giọng chọn từ thư viện chung (shared:<chủ>:<id>) phải thêm vào tài khoản trước; thêm một lần rồi nhớ id mới."""
    v = (want or cfg["elevenlabs"].get("voice_id") or "").strip()
    if not v:
        raise RuntimeError("Chưa chọn giọng ElevenLabs: chủ vào trang Tạo video AI > ElevenLabs > Chọn từ danh sách.")
    if not v.startswith("shared:"):
        return v
    _, owner, vid = v.split(":", 2)
    async with _client() as cl:
        r = await cl.post(f"{_base(cfg, 'elevenlabs')}/v1/voices/add/{owner}/{vid}", headers=_el_hdr(cfg),
                          json={"new_name": f"Star {vid[:8]}"})
    if r.status_code >= 400:
        raise RuntimeError("Không thêm được giọng từ thư viện: " + _err_text(r))
    new = r.json().get("voice_id") or vid
    if not want:   # giọng mặc định: ghi id mới để lần sau khỏi thêm lại
        with _LOCK:
            raw = _read(_dir(ctx) / "config.json", {})
            raw.setdefault("elevenlabs", {})["voice_id"] = new
            _write(_dir(ctx) / "config.json", raw)
    return new


def _srt(al: dict) -> str:
    """Phụ đề .srt từ mốc thời gian từng ký tự: gom từ thành câu ngắn (≤ 42 ký tự, ≤ 3,5 giây, ngắt ở dấu câu)."""
    chars = al.get("characters") or []
    st = al.get("character_start_times_seconds") or []
    en = al.get("character_end_times_seconds") or []
    words, cur, t0, t1 = [], "", None, None
    for i, ch in enumerate(chars):
        if ch.isspace():
            if cur:
                words.append((cur, t0, t1))
            cur, t0 = "", None
            continue
        if t0 is None:
            t0 = st[i] if i < len(st) else 0
        t1 = en[i] if i < len(en) else t0
        cur += ch
    if cur:
        words.append((cur, t0, t1))

    def ts(x):
        x = max(0.0, float(x or 0))
        h, rem = divmod(int(x * 1000), 3600000)
        m, rem = divmod(rem, 60000)
        s, ms = divmod(rem, 1000)
        return f"{h:02}:{m:02}:{s:02},{ms:03}"
    cues, line, c0, c1 = [], [], None, None
    for w, a, b in words:
        if line and (len(" ".join(line + [w])) > 42 or (b - c0) > 3.5):
            cues.append((c0, c1, " ".join(line)))
            line, c0 = [], None
        if c0 is None:
            c0 = a
        line.append(w)
        c1 = b
        if w[-1] in ".!?…":
            cues.append((c0, c1, " ".join(line)))
            line, c0 = [], None
    if line:
        cues.append((c0, c1, " ".join(line)))
    return "\n".join(f"{i}\n{ts(a)} --> {ts(b)}\n{txt}\n" for i, (a, b, txt) in enumerate(cues, 1))


async def _el_tts(ctx, cfg, vault_root, text: str, voice: str = "", speed: float | None = None) -> dict:
    model = cfg["elevenlabs"].get("model") or PROVIDERS["elevenlabs"]["default_model"]
    lim = _VI_MODELS.get(model, 5000)
    if model == "eleven_multilingual_v2":
        raise RuntimeError("Mô hình eleven_multilingual_v2 không đọc tiếng Việt: đổi sang eleven_v3 hoặc eleven_flash_v2_5 ở trang Tạo video AI.")
    if len(text) > lim:
        raise RuntimeError(f"Lời đọc dài {len(text)} ký tự, quá giới hạn {lim} của mô hình {model}: chia nhỏ rồi gọi nhiều lần.")
    vid = await _el_voice_id(ctx, cfg, voice)
    body = {"text": text, "model_id": model, "language_code": "vi"}
    if speed:
        body["voice_settings"] = {"speed": max(0.7, min(1.2, float(speed)))}
    async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=20),
                                 transport=httpx.AsyncHTTPTransport(retries=3, local_address="0.0.0.0")) as cl:
        r = await cl.post(f"{_base(cfg, 'elevenlabs')}/v1/text-to-speech/{vid}/with-timestamps",
                          params={"output_format": "mp3_44100_128"}, headers=_el_hdr(cfg), json=body)
    if r.status_code >= 400:
        raise RuntimeError("ElevenLabs từ chối: " + _err_text(r))
    d = r.json()
    audio = base64.b64decode(d.get("audio_base64") or "")
    if len(audio) < 500:
        raise RuntimeError("ElevenLabs trả âm thanh rỗng")
    vault = image_gen._resolve_vault(vault_root).resolve()
    adir = image_gen._attachments_dir(vault)
    stem = f"star-voice-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    (adir / f"{stem}.mp3").write_bytes(audio)
    srt = _srt(d.get("alignment") or d.get("normalized_alignment") or {})
    if srt:
        (adir / f"{stem}.srt").write_text(srt, encoding="utf-8")
    al = d.get("alignment") or {}
    dur = (al.get("character_end_times_seconds") or [0])[-1] if al.get("character_end_times_seconds") else None
    mp3 = str((adir / f"{stem}.mp3").relative_to(vault))
    return {"mp3": mp3, "srt": str((adir / f"{stem}.srt").relative_to(vault)) if srt else "", "seconds": dur, "model": model}


# ---------------------------------------------------------------- HeyGen: video người dẫn (API v3)
def _hg_hdr(cfg, extra: dict | None = None) -> dict:
    h = {"x-api-key": cfg["heygen"]["api_key"]}
    h.update(extra or {})
    return h


async def _hg_submit(cfg, job, img, neg):
    c = cfg["heygen"]
    base = _base(cfg, "heygen")
    body = {"type": "avatar", "avatar_id": job["avatar_id"], "aspect_ratio": job["ask_aspect"], "resolution": "1080p",
            "title": job["prompt"][:80]}
    if job.get("captions"):
        body["caption"] = {"file_format": "srt", "style": "default"}
    async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=20),
                                 transport=httpx.AsyncHTTPTransport(retries=3, local_address="0.0.0.0")) as cl:
        if job.get("audio_abs"):
            with open(job["audio_abs"], "rb") as f:
                up = await cl.post(f"{base}/v3/assets", headers=_hg_hdr(cfg),
                                   files={"file": (os.path.basename(job["audio_abs"]), f, "audio/mpeg")})
            if up.status_code >= 400:
                raise RuntimeError("tải giọng đọc lên HeyGen lỗi: " + _err_text(up))
            aid = (up.json().get("data") or {}).get("asset_id")
            if not aid:
                raise RuntimeError("HeyGen không trả mã tệp giọng đọc")
            body["audio_asset_id"] = aid
        else:
            body["script"] = job["prompt"]
            body["voice_id"] = job["voice_id"]
        r = await cl.post(f"{base}/v3/videos", headers=_hg_hdr(cfg, {"Idempotency-Key": job["id"]}), json=body)
    if r.status_code >= 400:
        raise RuntimeError(_err_text(r))
    vid = (r.json().get("data") or {}).get("video_id")
    if not vid:
        raise RuntimeError("HeyGen không trả mã video")
    return vid


async def _hg_poll(cfg, job):
    async with _client() as cl:
        r = await cl.get(f"{_base(cfg, 'heygen')}/v3/videos/{job['remote_id']}", headers=_hg_hdr(cfg))
    if r.status_code >= 400:
        return {"state": "running"} if r.status_code in (409, 429) or r.status_code >= 500 else {"state": "failed", "error": _err_text(r)}
    d = r.json().get("data") or {}
    st = d.get("status")
    if st == "completed":
        url = (d.get("captioned_video_url") if job.get("captions") else None) or d.get("video_url")
        return {"state": "done", "url": url} if url else {"state": "failed", "error": "HeyGen báo xong nhưng không có video"}
    if st == "failed":
        return {"state": "failed", "error": d.get("failure_message") or d.get("failure_code") or "HeyGen báo lỗi"}
    return {"state": "running"}


ADAPTERS["heygen"] = {"submit": _hg_submit, "poll": _hg_poll, "native": ("9:16", "16:9", "1:1", "4:5"), "durations": ()}


# ---------------------------------------------------------------- duyệt avatar / giọng cho trang cài khoá
async def _browse(ctx, kind: str, src: str) -> dict:
    cfg = _config(ctx)
    if src not in ("heygen", "elevenlabs") or not _ready(cfg, src):
        return {"ok": False, "error": "Hãy dán và lưu API key của dịch vụ này trước."}
    items = []
    try:
        async with _client() as cl:
            if src == "heygen" and kind == "avatars":
                for own in ("private", "public"):
                    r = await cl.get(f"{_base(cfg, 'heygen')}/v3/avatars/looks", headers=_hg_hdr(cfg),
                                     params={"ownership": own, "limit": 50})
                    if r.status_code >= 400:
                        return {"ok": False, "error": _scrub(_err_text(r), cfg)}
                    for a in (r.json().get("data") or []):
                        items.append({"id": a.get("id"), "name": a.get("name") or a.get("id"), "image": a.get("preview_image_url"),
                                      "note": ("của bạn · " if own == "private" else "") + " ".join(x for x in (a.get("gender"), a.get("preferred_orientation")) if x)})
            elif src == "heygen":
                r = await cl.get(f"{_base(cfg, 'heygen')}/v3/models/audio/voices", headers=_hg_hdr(cfg),
                                 params={"type": "public", "language": "vi", "limit": 50})
                if r.status_code >= 400:
                    return {"ok": False, "error": _scrub(_err_text(r), cfg)}
                for v in (r.json().get("data") or []):
                    items.append({"id": v.get("voice_id"), "name": v.get("name"), "audio": v.get("preview_audio_url"),
                                  "note": " · ".join(x for x in (v.get("language"), v.get("gender")) if x)})
            else:
                r = await cl.get(f"{_base(cfg, 'elevenlabs')}/v2/voices", headers=_el_hdr(cfg), params={"page_size": 100})
                if r.status_code >= 400:
                    return {"ok": False, "error": _scrub(_err_text(r), cfg)}
                for v in (r.json().get("voices") or []):
                    langs = [x.get("language") for x in (v.get("verified_languages") or [])]
                    items.append({"id": v.get("voice_id"), "name": v.get("name"), "audio": v.get("preview_url"),
                                  "note": "của bạn" + (" · có tiếng Việt" if "vi" in langs else "")})
                r = await cl.get(f"{_base(cfg, 'elevenlabs')}/v1/shared-voices", headers=_el_hdr(cfg),
                                 params={"language": "vi", "page_size": 60, "sort": "trending"})
                if r.status_code < 400:
                    for v in (r.json().get("voices") or []):
                        items.append({"id": f"shared:{v.get('public_owner_id')}:{v.get('voice_id')}", "name": v.get("name"),
                                      "audio": v.get("preview_url"),
                                      "note": "thư viện · " + " ".join(x for x in (v.get("gender"), v.get("age"), v.get("accent")) if x)})
    except httpx.HTTPError as e:
        return {"ok": False, "error": f"Lỗi mạng: {type(e).__name__}"}
    return {"ok": True, "items": items[:120]}


# ---------------------------------------------------------------- công cụ giọng đọc + người dẫn
def _register_av(ctx):
    def _el_check():
        return None if _ready(_config(ctx), "elevenlabs") else (
            "Chưa cài khoá ElevenLabs. Chủ vào Plugin > Tạo video AI > Mở trang để dán khoá và chọn giọng.")

    def _hg_check():
        return None if _ready(_config(ctx), "heygen") else (
            "Chưa cài khoá HeyGen. Chủ vào Plugin > Tạo video AI > Mở trang để dán khoá và chọn avatar.")

    async def _voice(args, cctx):
        args = args or {}
        cfg = _config(ctx)
        text = str(args.get("text") or "").strip()
        if not text:
            return "ERROR: thiếu 'text' (lời đọc tiếng Việt)."
        try:
            res = await _el_tts(ctx, cfg, cctx.vault_root, text, str(args.get("voice_id") or ""), args.get("speed"))
        except Exception as e:  # noqa: BLE001
            return "ERROR: " + _scrub(str(e), cfg)
        sec = f", dài khoảng {res['seconds']:.1f} giây" if res.get("seconds") else ""
        return (f"Đã tạo giọng đọc (ElevenLabs {res['model']}{sec}): {res['mp3']}"
                + (f"; phụ đề: {res['srt']}" if res["srt"] else "")
                + ". Dùng tệp mp3 này làm tiếng cho video (ghép bằng ffmpeg hoặc truyền vào star_avatar_video_create).")

    async def _avatar(args, cctx):
        args = args or {}
        cfg = _config(ctx)
        if not _ready(cfg, "heygen"):
            return "ERROR: " + _hg_check()
        avatar = str(args.get("avatar_id") or cfg["heygen"].get("avatar_id") or "").strip()
        if not avatar:
            return "ERROR: chưa chọn avatar HeyGen: chủ vào trang Tạo video AI > HeyGen > Chọn từ danh sách."
        aspect = str(args.get("aspect_ratio") or "9:16")
        if aspect not in _ASPECTS:
            return f"ERROR: khổ '{aspect}' không hợp lệ; chọn một trong {', '.join(_ASPECTS)}."
        script = str(args.get("script") or "").strip()[:5000]
        audio = str(args.get("audio") or "").strip()
        vault = image_gen._resolve_vault(cctx.vault_root).resolve()
        abs_audio = ""
        made = ""
        if not audio and script and _ready(cfg, "elevenlabs") and not args.get("heygen_voice"):
            try:   # giọng tiếng Việt của ElevenLabs tốt hơn: đọc trước rồi đưa cho avatar nói theo
                res = await _el_tts(ctx, cfg, cctx.vault_root, script, "", args.get("speed"))
                audio, made = res["mp3"], res["mp3"]
            except Exception as e:  # noqa: BLE001
                return "ERROR: " + _scrub(f"tạo giọng ElevenLabs lỗi: {e}", cfg)
        if audio:
            pa = (vault / audio).resolve()
            try:
                pa.relative_to(vault)
            except ValueError:
                return "ERROR: tệp giọng đọc phải nằm trong brain."
            if not pa.is_file() or pa.suffix.lower() not in (".mp3", ".wav", ".m4a"):
                return f"ERROR: không thấy tệp âm thanh '{audio}' (mp3/wav/m4a) trong brain."
            abs_audio = str(pa)
        elif not script:
            return "ERROR: cần 'script' (lời người dẫn nói) hoặc 'audio' (tệp giọng đọc trong brain)."
        voice = str(args.get("voice_id") or cfg["heygen"].get("voice_id") or "").strip()
        if not abs_audio and not voice:
            return "ERROR: chưa có giọng HeyGen: chủ chọn giọng mặc định ở trang Tạo video AI, hoặc cài ElevenLabs để lồng giọng."
        job = {"id": "vid_" + secrets.token_hex(6), "provider": "heygen", "model": "avatar", "prompt": script or os.path.basename(audio),
               "aspect": aspect, "ask_aspect": _nearest(aspect, ADAPTERS["heygen"]["native"]), "duration": None,
               "avatar_id": avatar, "voice_id": voice, "audio_abs": abs_audio, "captions": bool(args.get("captions")),
               "status": "submitting", "created": int(time.time())}
        try:
            job["remote_id"] = await _hg_submit(cfg, job, None, "")
        except Exception as e:  # noqa: BLE001
            return "ERROR: " + _scrub(f"HeyGen từ chối yêu cầu: {e}", cfg)
        job["status"] = "running"
        _save_job(ctx, job)
        job = await _run_until(ctx, cfg, job, cctx.vault_root)
        return (f"(Giọng đọc ElevenLabs: {made}) " if made else "") + _report(job)

    ctx.register_tool(
        name="star_voice_create", min_mode="safe", handler=_voice, check_fn=_el_check,
        description=("TẠO GIỌNG ĐỌC TIẾNG VIỆT (mp3 + phụ đề .srt) bằng ElevenLabs với giọng chủ đã chọn. Tốn tiền theo số ký tự: "
                     "chỉ đọc lời đã duyệt, đọc một lần. Tham số: text (lời đọc, viết số và từ viết tắt thành chữ cho dễ đọc), "
                     "voice_id (bỏ trống = giọng mặc định), speed (0.7-1.2). Trả đường dẫn mp3 / srt trong attachments/."),
        schema={"type": "object", "properties": {
            "text": {"type": "string", "description": "Lời đọc tiếng Việt"},
            "voice_id": {"type": "string", "description": "Bỏ trống để dùng giọng mặc định chủ đã chọn"},
            "speed": {"type": "number", "description": "Tốc độ 0.7-1.2, mặc định 1.0"}},
            "required": ["text"]},
    )
    ctx.register_tool(
        name="star_avatar_video_create", min_mode="safe", handler=_avatar, check_fn=_hg_check,
        description=("TẠO VIDEO NGƯỜI DẪN (avatar HeyGen nói theo kịch bản, khớp khẩu hình). TỐN TIỀN theo giây video: một video "
                     "một lần gọi, không tạo lại khi đã có kết quả. Tham số: script (lời người dẫn tiếng Việt, tối đa 5000 ký tự; "
                     "có ElevenLabs thì Star tự đọc bằng giọng ElevenLabs rồi cho avatar nói theo), hoặc audio (tệp giọng đọc mp3 "
                     "trong brain), aspect_ratio (9:16|16:9|1:1|4:5), captions (true = chèn phụ đề), avatar_id / voice_id (bỏ trống "
                     "= mặc định chủ chọn). Chờ tối đa ~4 phút; chưa xong thì trả mã việc để gọi star_video_status."),
        schema={"type": "object", "properties": {
            "script": {"type": "string", "description": "Lời người dẫn nói (tiếng Việt)"},
            "audio": {"type": "string", "description": "Tệp giọng đọc có sẵn trong brain (vd attachments/star-voice-....mp3)"},
            "aspect_ratio": {"type": "string", "enum": list(_ASPECTS)},
            "captions": {"type": "boolean", "description": "Chèn phụ đề vào video"},
            "avatar_id": {"type": "string"}, "voice_id": {"type": "string"},
            "heygen_voice": {"type": "boolean", "description": "true = dùng giọng HeyGen thay vì ElevenLabs"},
            "speed": {"type": "number"}}},
    )
