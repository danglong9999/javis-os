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
}
_SECRET_FIELDS = {"access_key", "secret_key", "api_key"}
_DEFAULT_BASE = {"kling": "https://api-singapore.klingai.com",
                 "seedance": "https://ark.ap-southeast.bytepluses.com/api/v3",
                 "google": "https://generativelanguage.googleapis.com/v1beta"}
# Máy chủ được phép cho từng dịch vụ: base_url chủ nhập phải nằm trong danh sách này, để khoá không đi nơi khác.
_ALLOWED_HOSTS = {"kling": ("klingai.com",), "seedance": ("bytepluses.com", "volces.com"),
                  "google": ("googleapis.com",)}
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
    if want in PROVIDERS:
        return want if _ready(cfg, want) else None
    if cfg.get("default") in PROVIDERS and _ready(cfg, cfg["default"]):
        return cfg["default"]
    return next((p for p in PROVIDERS if _ready(cfg, p)), None)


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
        return (f"Video đã tạo xong ({PROVIDERS[job['provider']]['name']}, khổ {job.get('aspect')}, {job.get('duration')} giây), "
                f"lưu tại {job['path']}. Ghi đúng đường dẫn này trong câu trả lời để trang hiện video. "
                f"Video tạo bằng AI: khi đăng phải gắn nhãn \"Video tạo bằng AI\".")
    if job.get("status") == "failed":
        return f"ERROR: {PROVIDERS[job['provider']]['name']} không tạo được video (mã việc {job['id']}): {job.get('error')}"
    return (f"Video đang được {PROVIDERS[job['provider']]['name']} dựng (mã việc {job['id']}). "
            f"Gọi star_video_status với job_id=\"{job['id']}\" để chờ tiếp, đừng tạo lại (tạo lại là tốn tiền lần nữa).")


def register(ctx):
    def _check():
        return None if any(_ready(_config(ctx), p) for p in PROVIDERS) else _not_ready_msg()

    def _providers(args, cctx):
        cfg = _config(ctx)
        rows = []
        for p, spec in PROVIDERS.items():
            rows.append({"provider": p, "name": spec["name"], "ready": _ready(cfg, p),
                         "model": (cfg[p].get("model") or spec["default_model"]) if _ready(cfg, p) else None,
                         "aspects": list(_ASPECTS), "native_aspects": list(ADAPTERS[p]["native"]),
                         "durations": list(ADAPTERS[p]["durations"])})
        return {"default": _pick(cfg, ""), "providers": rows,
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


# ---------------------------------------------------------------- trang cài khoá (/ext/star-video/)
_LABEL = {"access_key": "Access Key (kiểu cũ, tuỳ chọn)", "secret_key": "Secret Key (kiểu cũ, tuỳ chọn)", "api_key": "API key", "base_url": "Địa chỉ API (tuỳ chọn)",
          "model": "Mô hình (tuỳ chọn)"}
_HELP = {
    "kling": "Tạo API key ở trang nhà phát triển của Kling AI (kling.ai, mục API keys); tài khoản API nạp tiền riêng với gói thành viên. Có sẵn cặp Access Key / Secret Key kiểu cũ thì dán cặp đó thay cho API key (dùng mô hình kling-v2-6).",
    "seedance": "Tạo API key ở BytePlus ModelArk (console.byteplus.com > ModelArk > API Keys) và kích hoạt mô hình Seedance trong mục quản lý mô hình. Seedance 2.x từ chối ảnh khuôn mặt người thật làm ảnh đầu.",
    "google": "Google đã tắt Veo trên Gemini API; mục này dùng mô hình thay thế Gemini Omni Flash với cùng API key. Tạo key ở Google AI Studio (aistudio.google.com > Get API key), dự án phải bật thanh toán. Chỉ làm khổ 16:9 và 9:16; khổ khác Star tự cắt.",
}


def _status_json(ctx) -> dict:
    cfg = _config(ctx)
    return {"ok": True, "default": _pick(cfg, ""),
            "providers": [{"provider": p, "name": s["name"], "ready": _ready(cfg, p), "aspects": list(_ASPECTS), "native": list(ADAPTERS[p]["native"])}
                          for p, s in PROVIDERS.items()]}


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
                ph = _DEFAULT_BASE[p] if f == "base_url" else spec["default_model"]
                rows.append(f'<label>{_LABEL[f]}<input name="{p}.{f}" value="{html.escape(v)}" placeholder="{html.escape(ph)}"></label>')
        ready = _ready(cfg, p)
        blocks.append(
            f'<section><h2>{html.escape(spec["name"])} <span class="{"ok" if ready else "no"}">{"Sẵn sàng" if ready else "Chưa có khoá"}</span></h2>'
            f'<p class="help">{html.escape(_HELP[p])} Khổ dịch vụ làm thẳng: {", ".join(ADAPTERS[p]["native"])} (khổ khác Star tạo khổ gần nhất rồi cắt); độ dài: '
            f'{", ".join(str(x) for x in ADAPTERS[p]["durations"])} giây.</p>{"".join(rows)}'
            f'<label class="chk"><input type="checkbox" name="{p}.clear" value="1"> Xoá khoá của dịch vụ này</label></section>')
    opts = "".join(f'<option value="{p}"{" selected" if cfg.get("default") == p else ""}>{html.escape(s["name"])}</option>'
                   for p, s in PROVIDERS.items())
    jrows = "".join(
        f'<tr><td>{time.strftime("%d/%m %H:%M", time.localtime(j.get("created", 0)))}</td><td>{html.escape(PROVIDERS.get(j.get("provider"), {}).get("name", ""))}</td>'
        f'<td>{html.escape(j.get("aspect") or "")} · {j.get("duration")}s</td><td>{html.escape({"done": "Xong", "failed": "Lỗi", "running": "Đang dựng"}.get(j.get("status"), j.get("status") or ""))}</td>'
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
table{{width:100%;border-collapse:collapse;font-size:12.5px}}td{{border-top:1px solid var(--line);padding:6px 4px;vertical-align:top;word-break:break-word}}
</style></head><body><main><h1>Tạo video AI</h1>
<p class="lead">Dán khoá API của dịch vụ bạn dùng. Khoá được lưu mã hoá trên máy chủ Star, các cộng sự AI không nhìn thấy khoá. Mỗi video tạo ra trừ tiền vào tài khoản của bạn ở dịch vụ đó.</p>
{f'<div class="msg">{html.escape(msg)}</div>' if msg else ''}
<form method="post" action="save">
<section><h2>Dịch vụ mặc định</h2><p class="help">Dùng khi cộng sự không chỉ định dịch vụ. Dịch vụ chưa có khoá sẽ bị bỏ qua.</p>
<select name="default"><option value="">Tự chọn dịch vụ đầu tiên đã có khoá</option>{opts}</select></section>
{''.join(blocks)}<button type="submit">Lưu</button></form>
<section style="margin-top:18px"><h2>Video gần đây</h2><table>{jrows}</table></section></main></body></html>"""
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
        raw["default"] = d if d in PROVIDERS else ""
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
    e = d.get("error") if isinstance(d, dict) else None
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
