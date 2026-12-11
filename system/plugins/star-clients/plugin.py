"""Star OS - Khách hàng (đa khách): một đội cộng sự làm cho nhiều khách hàng.

Plugin riêng của bản fork (không có ở repo gốc), không sửa file nào của bản gốc để tránh xung đột khi cập nhật.

- Hồ sơ khách (state/star-clients/clients.json): thương hiệu, ngành, giới thiệu, sản phẩm / chương trình, khách mục
  tiêu, giọng văn, điều cấm, hashtag, liên hệ, NGUỒN DỮ LIỆU (nơi cộng sự lấy số liệu thật), thư mục tài liệu tư vấn,
  tài khoản kênh (Fanpage, Zalo...) thuộc khách, tài khoản quảng cáo, nơi nhận khách tiềm năng, chỉ tiêu tháng.
  Mỗi lần lưu, Star viết lại `khach-hang/<slug>/ho-so.md` trong Brain Default để cộng sự và bot đọc được như tài liệu.
- Sổ khách tiềm năng chung (state/star-clients/leads.json), tách theo khách, lọc trùng theo số điện thoại trong từng
  khách, có trạng thái chăm sóc. Khách nào dùng phần mềm riêng (vd Slink) thì cộng sự vẫn đẩy sang đó và ghi mã vào đây
  để báo cáo chung.
- Trang /ext/star-clients/ (cần đăng nhập dashboard): quản lý hồ sơ, sổ khách tiềm năng, báo cáo, xuất CSV.
- Không xoá cứng: khách ngừng làm thì "Lưu trữ" (ẩn khỏi danh sách, dữ liệu còn nguyên).
"""
from __future__ import annotations

import csv
import html
import io
import json
import os
import re
import secrets
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

_LOCK = threading.Lock()
_VN = timezone(timedelta(hours=7))
BRAIN_DIR = Path(os.getenv("STAR_CLIENTS_BRAIN") or "/brains/Brain Default")
KB_ROOT = "khach-hang"

STATUSES = [
    ("moi", "Mới", "#2563eb"),
    ("da_lien_he", "Đã liên hệ", "#7c3aed"),
    ("hen_gap", "Hẹn gặp / hẹn tư vấn", "#c77700"),
    ("nop_ho_so", "Nộp hồ sơ", "#0d9488"),
    ("thanh_cong", "Nhập học / chốt", "#2e9d5b"),
    ("khong_phu_hop", "Không phù hợp", "#6b7280"),
    ("tu_choi", "Khách từ chối", "#9ca3af"),
]
_ST = {k: (n, c) for k, n, c in STATUSES}
LEAD_DESTS = {"star": "Chỉ sổ khách tiềm năng của Star",
              "slink": "Phần mềm Điều hành Slink (MCP) + ghi sổ Star"}

# Ô chữ của hồ sơ: (khoá, nhãn, gợi ý, số dòng, độ dài tối đa)
TEXT_FIELDS = [
    ("nganh", "Ngành / lĩnh vực", "VD: Du học & xuất khẩu lao động; Trung tâm tiếng Anh; Nha khoa", 1, 200),
    ("mo_ta", "Giới thiệu ngắn", "Khách là ai, làm gì, ở đâu, điểm mạnh thật (2-4 câu)", 3, 1500),
    ("san_pham", "Sản phẩm / chương trình đang bán hoặc tuyển sinh", "Mỗi dòng một chương trình. Chỉ ghi điều chắc chắn.", 5, 4000),
    ("doi_tuong", "Khách mục tiêu", "Tuổi, khu vực, nhu cầu, nỗi lo chính", 3, 1500),
    ("giong_van", "Giọng văn / xưng hô", "VD: thân thiện, xưng 'Slink' gọi 'bạn'; câu ngắn; không viết hoa cả câu", 2, 800),
    ("cam", "Điều cấm riêng của khách", "Từ ngữ, lời hứa, đối thủ, chủ đề không được nói", 3, 1500),
    ("hashtag", "Hashtag", "#TenKhach #ChuongTrinh", 1, 300),
    ("lien_he", "Liên hệ ghi cuối bài", "Hotline, website, địa chỉ (đúng như khách cung cấp)", 2, 600),
    ("nguon_du_lieu", "Nguồn dữ liệu thật", "Cộng sự lấy số liệu ở đâu: tài liệu tư vấn, phần mềm, link web... Không có thì chỉ dùng tài liệu tư vấn", 3, 1500),
    ("ghi_chu", "Ghi chú nội bộ", "Người phụ trách bên khách, hợp đồng, lưu ý (cộng sự cũng đọc)", 3, 1500),
]


# ---------------------------------------------------------------- lưu trữ

def _dir(ctx) -> Path:
    d = Path(getattr(ctx, "state_dir", None) or "/data/state") / "star-clients"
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


def _clients(ctx) -> list:
    return _read(_dir(ctx) / "clients.json", [])


def _leads(ctx) -> list:
    return _read(_dir(ctx) / "leads.json", [])


def _now() -> int:
    return int(time.time())


def _clip(v, n: int) -> str:
    return str(v if v is not None else "").strip()[:n]


def _slugify(s: str) -> str:
    s = unicodedata.normalize("NFD", s or "").replace("đ", "d").replace("Đ", "D")
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn").lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:40] or "khach"


def _fold(s: str) -> str:
    return _slugify(s).replace("-", " ")


def channel_labels() -> dict:
    """id tài khoản kênh -> {label, channel} (Fanpage Messenger và các kênh lưu ở channel_accounts.json)."""
    d = _read(Path("/data/state/channel_accounts.json"), {})
    items = d.get("accounts", d) if isinstance(d, dict) else d
    if isinstance(items, dict):
        items = [dict(v, id=k) for k, v in items.items() if isinstance(v, dict)]
    out = {}
    for a in items or []:
        if isinstance(a, dict) and a.get("id"):
            out[str(a["id"])] = {"label": str(a.get("label") or a.get("name") or a["id"]), "channel": str(a.get("channel") or "")}
    # Zalo cá nhân và các kênh khác nằm trong hộp thư (customer_conversations.sqlite3): lấy tên hiển thị.
    try:
        import sqlite3
        con = sqlite3.connect("file:/data/state/customer_conversations.sqlite3?mode=ro", uri=True, timeout=3)
        for ch, ext, name in con.execute("select channel, external_account_id, display_name from channel_accounts"):
            if ext and str(ext) not in out:
                out[str(ext)] = {"label": str(name or ext), "channel": str(ch or "")}
        con.close()
    except Exception:  # noqa: BLE001
        pass
    return out


def find_client(ctx, ref: str = "", account: str = "") -> dict | None:
    items = _clients(ctx)
    ref = (ref or "").strip()
    if ref:
        for c in items:
            if ref in (c.get("id"), c.get("slug")):
                return c
        f = _fold(ref)
        for c in items:
            if _fold(c.get("name", "")) == f:
                return c
        for c in items:
            if f and f in _fold(c.get("name", "")):
                return c
    account = (account or "").strip()
    if account:
        labels = channel_labels()
        fa = _fold(account)
        for c in items:
            for a in c.get("accounts") or []:
                lab = (labels.get(a) or {}).get("label", "")
                if account == a or (fa and fa == _fold(lab)):
                    return c
    return None


def kb_dir(c: dict) -> str:
    return (c.get("tai_lieu") or f"{KB_ROOT}/{c.get('slug')}/tu-van").strip("/")


def brief(c: dict, labels: dict | None = None) -> str:
    """Khối HỒ SƠ KHÁCH HÀNG đưa vào việc của cộng sự."""
    labels = labels if labels is not None else channel_labels()
    accs = [(labels.get(a) or {}).get("label") or a for a in c.get("accounts") or []]
    L = [f"KHÁCH HÀNG: {c.get('name')} (mã {c.get('id')}, thư mục khach-hang/{c.get('slug')}/)"]
    for k, lab, _h, _r, _n in TEXT_FIELDS:
        v = re.sub(r"\s*\n\s*", "; ", (c.get(k) or "").strip())
        if v and k != "ghi_chu":
            L.append(f"- {lab}: {v}")
    if accs:
        L.append("- Kênh của khách: " + "; ".join(accs))
    if c.get("ad_account"):
        L.append("- Tài khoản quảng cáo: " + c["ad_account"])
    L.append("- Tài liệu tư vấn: thư mục " + kb_dir(c) + "/ trong bộ não (đọc trước khi viết / trả lời)")
    L.append("- Khách tiềm năng: " + LEAD_DESTS.get((c.get("lead") or {}).get("dest") or "star", ""))
    k = c.get("kpi") or {}
    if any(k.values()):
        L.append("- Chỉ tiêu tháng: " + ", ".join(x for x in [
            f"{k['leads']} khách tiềm năng" if k.get("leads") else "",
            f"giá mỗi khách ≤ {k['cpl']:,} đ" if k.get("cpl") else "",
            f"{k['chot']} hồ sơ / chốt" if k.get("chot") else ""] if x))
    L.append("Chỉ dùng thông tin của ĐÚNG khách này; không lẫn tên, số liệu, chương trình, hashtag của khách khác. "
             "Thông tin không có trong hồ sơ / tài liệu / nguồn dữ liệu thì ghi 'Liên hệ để được tư vấn', không đoán.")
    return "\n".join(L)


def write_profile_md(c: dict) -> str:
    """Viết khach-hang/<slug>/ho-so.md và tạo sẵn thư mục tài liệu tư vấn. Trả về đường dẫn tương đối."""
    base = BRAIN_DIR / KB_ROOT / c["slug"]
    try:
        base.mkdir(parents=True, exist_ok=True)
        kb = BRAIN_DIR / kb_dir(c)
        kb.mkdir(parents=True, exist_ok=True)
        readme = kb / "README.md"
        if kb_dir(c).startswith(KB_ROOT + "/") and not readme.exists():
            readme.write_text(f"# Tài liệu tư vấn - {c['name']}\n\nĐặt ở thư mục này các tệp .md: chương trình, học phí / chi phí, "
                              "điều kiện, lịch khai giảng / tuyển, câu hỏi thường gặp. Bot và cộng sự chỉ trả lời theo các tệp này.\n",
                              encoding="utf-8")
        md = ["---", f"name: Hồ sơ khách hàng {c['name']}", f"client_id: {c['id']}",
              f"updated: {datetime.now(_VN).strftime('%Y-%m-%d %H:%M')}", "---", "",
              f"# Hồ sơ khách hàng: {c['name']}", "",
              "> Tệp này do trang Khách hàng của Star viết lại mỗi lần lưu. Sửa ở trang /ext/star-clients/, không sửa tay ở đây.", "",
              brief(c)]
        if (c.get("ghi_chu") or "").strip():
            md += ["", "## Ghi chú nội bộ", c["ghi_chu"].strip()]
        (base / "ho-so.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    except OSError as e:
        return f"(chưa viết được hồ sơ vào bộ não: {e})"
    return f"{KB_ROOT}/{c['slug']}/ho-so.md"


def _int(v) -> int:
    try:
        return max(0, int(float(str(v).replace(",", "").replace(".", "").strip() or 0)))
    except ValueError:
        return 0


def save_client(ctx, b: dict) -> tuple[dict | None, str]:
    name = _clip(b.get("name"), 120)
    if not name:
        return None, "Chưa nhập tên khách hàng"
    accounts = b.get("accounts") or []
    if isinstance(accounts, str):
        accounts = [accounts]
    extra = re.split(r"[\s,;]+", _clip(b.get("accounts_extra"), 2000))
    accounts = [a for a in dict.fromkeys([_clip(a, 80) for a in list(accounts) + extra]) if a]
    dest = _clip(b.get("lead_dest"), 20)
    with _LOCK:
        items = _clients(ctx)
        cid = _clip(b.get("id"), 40)
        c = next((x for x in items if x.get("id") == cid), None) if cid else None
        if c is None:
            slug = _slugify(_clip(b.get("slug"), 40) or name)
            base, i = slug, 2
            while any(x.get("slug") == slug for x in items):
                slug, i = f"{base}-{i}", i + 1
            c = {"id": "cl_" + secrets.token_hex(4), "slug": slug, "created": _now(), "active": True}
            items.append(c)
        # Một tài khoản kênh chỉ thuộc một khách: gỡ khỏi khách khác.
        taken = []
        for x in items:
            if x is not c and x.get("accounts"):
                keep = [a for a in x["accounts"] if a not in accounts]
                if len(keep) != len(x["accounts"]):
                    taken.append(x.get("name"))
                    x["accounts"] = keep
        c["name"] = name
        for k, _lab, _h, _r, n in TEXT_FIELDS:
            if k in b:
                c[k] = _clip(b.get(k), n)
        if "tai_lieu" in b:
            c["tai_lieu"] = re.sub(r"[^\w\-./ ]", "", _clip(b.get("tai_lieu"), 200)).strip("/").replace("..", "")
        c["accounts"] = accounts
        c["ad_account"] = _clip(b.get("ad_account"), 40)
        c["lead"] = {"dest": dest if dest in LEAD_DESTS else "star", "owner_id": _clip(b.get("lead_owner"), 20),
                     "zalo_chi_bot": str(b.get("zalo_chi_bot") or "") in ("1", "on", "true", "True")}
        c["kpi"] = {"leads": _int(b.get("kpi_leads")), "cpl": _int(b.get("kpi_cpl")), "chot": _int(b.get("kpi_chot"))}
        c["updated"] = _now()
        _write(_dir(ctx) / "clients.json", items)
    path = write_profile_md(c)
    note = f"Đã lưu. Hồ sơ cho cộng sự: {path}."
    if taken:
        note += " Đã gỡ tài khoản kênh trùng khỏi: " + ", ".join(t for t in taken if t) + "."
    return c, note


def set_active(ctx, cid: str, active: bool) -> bool:
    with _LOCK:
        items = _clients(ctx)
        c = next((x for x in items if x.get("id") == cid), None)
        if not c:
            return False
        c["active"] = active
        c["updated"] = _now()
        _write(_dir(ctx) / "clients.json", items)
    return True


# ---------------------------------------------------------------- khách tiềm năng

def norm_phone(p: str) -> str:
    d = re.sub(r"\D", "", p or "")
    if d.startswith("84") and len(d) >= 11:
        d = "0" + d[2:]
    return d


def add_lead(ctx, a: dict) -> dict:
    c = find_client(ctx, a.get("client", ""), a.get("account", ""))
    if not c:
        return {"ok": False, "error": "Không xác định được khách hàng (truyền client = mã / tên khách, hoặc account = tài khoản kênh)."}
    phone = norm_phone(a.get("phone", ""))
    if not re.fullmatch(r"0\d{9,10}", phone):
        return {"ok": False, "error": "Số điện thoại không hợp lệ: " + _clip(a.get("phone"), 30)}
    t = _now()
    with _LOCK:
        items = _leads(ctx)
        old = next((x for x in items if x.get("client") == c["id"] and x.get("phone") == phone), None)
        if old:
            msg = _clip(a.get("need") or a.get("note"), 500)
            old.setdefault("history", []).append({"t": t, "event": "nhan_lai", "note": msg})
            if a.get("ext_id") and not old.get("ext_id"):
                old["ext_id"] = _clip(a.get("ext_id"), 40)
            old["updated"] = t
            _write(_dir(ctx) / "leads.json", items)
            return {"ok": True, "duplicate": True, "lead": _pub(old), "client": c["name"],
                    "note": "Khách đã có trong sổ của khách hàng này: đã ghi 'nhắn lại', không tạo mới."}
        lead = {"id": "ld_" + secrets.token_hex(5), "client": c["id"], "full_name": _clip(a.get("full_name"), 80),
                "phone": phone, "need": _clip(a.get("need"), 800), "program": _clip(a.get("program"), 120),
                "province": _clip(a.get("province"), 60), "birth_year": _clip(a.get("birth_year"), 4),
                "source": _clip(a.get("source"), 40) or "Khác", "channel": _clip(a.get("channel"), 40),
                "account": _clip(a.get("account"), 120), "chat_ref": _clip(a.get("chat_ref"), 160),
                "evidence": _clip(a.get("evidence"), 500), "ext_id": _clip(a.get("ext_id"), 40),
                "status": "moi", "note": _clip(a.get("note"), 800), "created": t, "updated": t,
                "history": [{"t": t, "event": "tao", "status": "moi"}]}
        items.append(lead)
        _write(_dir(ctx) / "leads.json", items)
    return {"ok": True, "duplicate": False, "lead": _pub(lead), "client": c["name"],
            "lead_dest": (c.get("lead") or {}).get("dest", "star")}


def update_lead(ctx, lid: str, status: str = "", note: str = "", ext_id: str = "") -> dict:
    with _LOCK:
        items = _leads(ctx)
        x = next((l for l in items if l.get("id") == lid), None)
        if not x:
            return {"ok": False, "error": "Không tìm thấy khách tiềm năng " + lid}
        ev = {"t": _now(), "event": "cap_nhat"}
        if status:
            if status not in _ST:
                return {"ok": False, "error": "Trạng thái không hợp lệ. Dùng: " + ", ".join(_ST)}
            x["status"] = ev["status"] = status
        if note:
            x["note"] = (x.get("note", "") + ("\n" if x.get("note") else "") + datetime.now(_VN).strftime("%d/%m ") + _clip(note, 500))[-3000:]
            ev["note"] = _clip(note, 500)
        if ext_id:
            x["ext_id"] = _clip(ext_id, 40)
        x["updated"] = ev["t"]
        x.setdefault("history", []).append(ev)
        _write(_dir(ctx) / "leads.json", items)
    return {"ok": True, "lead": _pub(x)}


def _pub(l: dict, full_phone: bool = True) -> dict:
    o = {k: v for k, v in l.items() if k != "history"}
    if not full_phone:
        o["phone"] = "…" + (l.get("phone") or "")[-3:]
    o["status_name"] = _ST.get(l.get("status"), ("", ""))[0]
    return o


def list_leads(ctx, client: str = "", status: str = "", days: int = 0, q: str = "") -> list:
    items = _leads(ctx)
    if client:
        c = find_client(ctx, client)
        items = [l for l in items if c and l.get("client") == c["id"]]
    if status:
        items = [l for l in items if l.get("status") == status]
    if days:
        since = _now() - days * 86400
        items = [l for l in items if (l.get("created") or 0) >= since]
    if q:
        fq = _fold(q)
        items = [l for l in items if fq in _fold(" ".join(str(l.get(k, "")) for k in ("full_name", "phone", "need", "program", "province")))]
    return sorted(items, key=lambda l: l.get("created") or 0, reverse=True)


def stats(ctx) -> list:
    """Mỗi khách: số khách tiềm năng 7 / 30 ngày, tháng này, theo trạng thái, theo nguồn, so chỉ tiêu."""
    now = datetime.now(_VN)
    m0 = int(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    t = _now()
    leads = _leads(ctx)
    out = []
    for c in _clients(ctx):
        mine = [l for l in leads if l.get("client") == c["id"]]
        month = [l for l in mine if (l.get("created") or 0) >= m0]
        by_st = {}
        for l in mine:
            by_st[l.get("status")] = by_st.get(l.get("status"), 0) + 1
        by_src = {}
        for l in month:
            by_src[l.get("source") or "Khác"] = by_src.get(l.get("source") or "Khác", 0) + 1
        stale = [l for l in mine if l.get("status") == "moi" and t - (l.get("created") or t) > 86400]
        out.append({"id": c["id"], "name": c["name"], "active": c.get("active", True),
                    "d7": sum(1 for l in mine if (l.get("created") or 0) >= t - 7 * 86400),
                    "d30": sum(1 for l in mine if (l.get("created") or 0) >= t - 30 * 86400),
                    "month": len(month), "month_chot": sum(1 for l in month if l.get("status") in ("nop_ho_so", "thanh_cong")),
                    "by_status": by_st, "by_source": by_src, "stale_24h": len(stale), "kpi": c.get("kpi") or {}})
    return out


# ---------------------------------------------------------------- bộ phận (Team của Star)
# Năm bộ phận của Phòng Truyền thông & Tuyển sinh, dùng CHUNG cho mọi khách hàng: thêm khách mới chỉ cần thêm hồ sơ,
# không phải tạo lại bộ phận. Mỗi bộ phận là một Team gốc của Star (chat nhóm, trưởng nhóm, hàng việc), tạo qua
# team_api.current().create với client_req_id cố định nên tạo lại nhiều lần không sinh nhóm trùng.
DEPT_PREFIX = "TT&TS · "
DEPARTMENTS = [
    {"key": "ke-hoach", "name": "Kế hoạch & Thương hiệu", "leader": "fp-truong-phong", "members": ["fp-truong-phong", "mk-y-tuong"],
     "what": "Kế hoạch tháng / tuần cho từng khách, thông điệp chủ đạo, ý tưởng chiến dịch, soát và duyệt nội dung trước khi đăng.",
     "person": "Trưởng phòng"},
    {"key": "noi-dung", "name": "Sản xuất nội dung", "leader": "fp-bien-tap", "members": ["fp-bien-tap", "fp-thiet-ke", "fp-dung-video", "fp-lich-dang"],
     "what": "Viết bài, ảnh, video ngắn có nhãn AI, lịch đăng trên Fanpage của đúng khách.", "person": "Biên tập viên"},
    {"key": "quang-cao", "name": "Quảng cáo & Số liệu", "leader": "fp-quang-cao", "members": ["fp-quang-cao", "fp-phan-tich"],
     "what": "Chiến dịch quảng cáo (luôn nháp tạm dừng, chủ duyệt mới chạy), đọc số, báo cáo chi phí mỗi khách tiềm năng, đề xuất tối ưu.",
     "person": "Người chạy quảng cáo"},
    {"key": "tu-van", "name": "Tư vấn trực tuyến", "leader": "fp-cham-soc-khach", "members": ["fp-cham-soc-khach", "zl-cham-soc-khach", "fp-chuyen-lead"],
     "what": "Bot trực Messenger / Zalo theo tài liệu của từng khách, chuyển câu khó cho người, ghi khách tiềm năng vào đúng sổ khách.",
     "person": "Tư vấn viên trực ca"},
    {"key": "cham-soc", "name": "Chăm sóc & Chốt hồ sơ", "leader": "cs-cham-soc-ho-so", "members": ["cs-cham-soc-ho-so", "fp-phan-tich"],
     "what": "Danh sách gọi mỗi ngày, kịch bản gọi theo hồ sơ khách, cập nhật trạng thái đến khi nộp hồ sơ / nhập học, báo cáo chuyển đổi.",
     "person": "Tư vấn viên tuyển sinh"},
]


def _dept_desc(d: dict) -> str:
    return (f"Bộ phận {d['name']} của Phòng Truyền thông & Tuyển sinh, làm cho MỌI khách hàng trong trang Khách hàng "
            f"(/ext/star-clients/). Việc: {d['what']} Người phụ trách: {d['person']}. Mỗi việc giao cho nhóm phải ghi tên khách hàng; "
            "thành viên xác định khách và đọc hồ sơ bằng star_client_get theo skill Làm việc đa khách hàng, không lẫn thông tin giữa các khách.")


def _dept_state(ctx) -> dict:
    return _read(_dir(ctx) / "departments.json", {})


def setup_departments(ctx) -> dict:
    """Tạo các bộ phận còn thiếu (Team gốc của Star). Trả {key: {ok, team_id | error}}."""
    import team_api
    ops = team_api.current()
    if ops is None:
        return {"_": {"ok": False, "error": "Chức năng Team của Star chưa sẵn sàng, thử lại sau ít phút."}}
    root = ops.root("brain")
    have = set(ops.slugs(root))
    st = _dept_state(ctx)
    for d in DEPARTMENTS:
        members = [m for m in d["members"] if m in have]
        if d["leader"] not in have:
            st[d["key"]] = {"ok": False, "error": "Thiếu trợ lý trưởng nhóm " + d["leader"], "t": _now()}
            continue
        try:
            got = ops.create("brain", root, DEPT_PREFIX + d["name"], members, d["leader"], _dept_desc(d), "star-dept-" + d["key"])
            st[d["key"]] = {"ok": True, "team_id": got["team"].get("team_id"), "duplicate": bool(got.get("duplicate")),
                            "members": members, "t": _now()}
        except Exception as e:  # noqa: BLE001
            st[d["key"]] = {"ok": False, "error": f"{type(e).__name__}: {getattr(e, 'vi', '') or e}"[:300], "t": _now()}
    _write(_dir(ctx) / "departments.json", st)
    return st


def remove_departments(ctx) -> dict:
    """Bỏ các Team bộ phận do trang này tạo (chủ quyết định 2026-12-12: 5 bộ phận nay là 5 tab của Phòng Truyền thông &
    Tuyển sinh). Lưu trữ rồi xoá hẳn nhóm và phiên chat của nhóm; trợ lý giữ nguyên."""
    import team_api
    ops = team_api.current()
    if ops is None:
        return {"_": {"ok": False, "error": "Chức năng Team của Star chưa sẵn sàng."}}
    root = ops.root("brain")
    st = _dept_state(ctx)
    for k, v in list(st.items()):
        tid = (v or {}).get("team_id")
        if not tid or v.get("removed"):
            continue
        try:
            try:
                ops.update(root, tid, status="archived")
            except Exception:  # noqa: BLE001 - đã lưu trữ sẵn
                pass
            ops.delete(root, tid)
            st[k] = dict(v, removed=True, t=_now())
        except Exception as e:  # noqa: BLE001
            st[k] = dict(v, remove_error=f"{type(e).__name__}: {e}"[:300], t=_now())
    _write(_dir(ctx) / "departments.json", st)
    return st


def _dept_request_watch(ctx):
    """Yêu cầu tạo bộ phận để lại bằng tệp (khi chưa ai đăng nhập): xử lý khi Team của Star đã sẵn sàng."""
    req = _dir(ctx) / "setup-departments.request"
    rm = _dir(ctx) / "remove-departments.request"
    for _ in range(120):
        if not req.exists() and not rm.exists():
            return
        try:
            import team_api
            if team_api.current() is not None:
                time.sleep(5)
                if rm.exists():
                    remove_departments(ctx)
                    rm.unlink(missing_ok=True)
                if req.exists():
                    setup_departments(ctx)
                    req.unlink(missing_ok=True)
                return
        except Exception as e:  # noqa: BLE001
            print(f"[star-clients] departments: {e}")
        time.sleep(5)


def _dept_html(ctx) -> str:
    e = html.escape
    tabs = {"ke-hoach": "Kế hoạch & Thương hiệu", "noi-dung": "Sản xuất nội dung", "quang-cao": "Quảng cáo & Số liệu",
            "tu-van": "Tư vấn trực tuyến", "cham-soc": "Chăm sóc & Chốt hồ sơ"}
    rows = []
    for i, d in enumerate(DEPARTMENTS, 1):
        rows.append(f'<tr><td><b>{i}. {e(d["name"])}</b><br><small>Người phụ trách: {e(d["person"])}</small></td><td>{e(d["what"])}</td>'
                    f'<td><small>{e(", ".join(d["members"]))}</small></td><td>Tab <b>{e(tabs.get(d["key"], d["name"]))}</b></td></tr>')
    return f"""<section><h2>5 bộ phận của Phòng Truyền thông &amp; Tuyển sinh</h2>
<p class="mut">Mỗi bộ phận là một tab trong trang <a href="/#p=marketing" target="_top"><b>Phòng Truyền thông &amp; Tuyển sinh</b></a> của Star, dùng CHUNG cho mọi khách hàng.
Thêm khách mới chỉ cần thêm hồ sơ ở mục Khách hàng, không phải tạo lại bộ phận. Chọn khách hàng ở đầu trang để lọc mọi tab theo khách đó.</p>
<table><tr><th>Bộ phận</th><th>Việc</th><th>Trợ lý</th><th>Làm ở đâu</th></tr>{"".join(rows)}</table></section>
<section><h2>Quy trình</h2><ol>
<li><b>Thứ Hai</b> - tab Kế hoạch &amp; Thương hiệu: nhập ý tưởng, nhận ý tưởng / kế hoạch / thông điệp; việc định kỳ tự làm bản nháp kế hoạch tuần cho từng khách; trưởng phòng chốt.</li>
<li><b>Sản xuất nội dung</b>: mỗi bài là một yêu cầu ở tab Sản xuất nội dung, chọn khách hàng, đi qua Tiếp nhận → Ý tưởng → Viết bài → Ảnh/Video. Trưởng phòng bấm <b>Đăng thật</b>.</li>
<li><b>Quảng cáo &amp; Số liệu</b>: tạo quảng cáo dạng nháp tạm dừng trên tài khoản của đúng khách; chủ bấm <b>Duyệt</b> mới chạy.</li>
<li><b>Tư vấn trực tuyến</b>: xem tin nhắn từng Fanpage / Zalo ở tab Tư vấn trực tuyến, chọn AI trả lời hay bạn trả lời; bot trả lời 24/7 theo tài liệu từng khách; câu khó người trả lời trong 15 phút giờ hành chính; khách tiềm năng tự vào sổ của khách (30 phút/lần).</li>
<li><b>Chăm sóc &amp; Chốt hồ sơ</b>: tab Chăm sóc &amp; Chốt hồ sơ; mỗi sáng có danh sách gọi; gọi lần đầu trong 24 giờ; cập nhật trạng thái ở mục Khách tiềm năng.</li>
<li><b>Thứ Sáu</b> - báo cáo tuần theo từng khách (việc định kỳ), quyết định bài / quảng cáo tuần sau.</li></ol></section>"""


# ---------------------------------------------------------------- công cụ cho cộng sự

def _ok(d):
    return d


def _check():
    return True


async def t_list(args, cctx):
    ctx = _CTX["ctx"]
    labels = channel_labels()
    return {"ok": True, "clients": [
        {"id": c["id"], "name": c["name"], "slug": c.get("slug"), "nganh": c.get("nganh", ""), "active": c.get("active", True),
         "kenh": [(labels.get(a) or {}).get("label") or a for a in c.get("accounts") or []],
         "lead_dest": (c.get("lead") or {}).get("dest", "star")}
        for c in _clients(ctx) if c.get("active", True) or args.get("all")]}


async def t_get(args, cctx):
    ctx = _CTX["ctx"]
    c = find_client(ctx, str(args.get("client") or ""), str(args.get("account") or ""))
    if not c:
        return {"ok": False, "error": "Không tìm thấy khách hàng. Tài khoản kênh này chưa gắn với khách nào: báo chủ vào trang "
                                      "Khách hàng (/ext/star-clients/) để gắn. Không tự đoán khách."}
    labels = channel_labels()
    return {"ok": True, "client": {**{k: v for k, v in c.items()},
                                   "kenh": [{"id": a, **(labels.get(a) or {"label": a})} for a in c.get("accounts") or []]},
            "brief": brief(c, labels), "ho_so": f"{KB_ROOT}/{c['slug']}/ho-so.md", "tai_lieu_tu_van": kb_dir(c) + "/"}


async def t_lead_add(args, cctx):
    return add_lead(_CTX["ctx"], args or {})


async def t_lead_list(args, cctx):
    ctx = _CTX["ctx"]
    try:
        days = int(args.get("days") or 0)
        lim = min(200, int(args.get("limit") or 50))
    except ValueError:
        days, lim = 0, 50
    rows = list_leads(ctx, str(args.get("client") or ""), str(args.get("status") or ""), days, str(args.get("q") or ""))
    names = {c["id"]: c["name"] for c in _clients(ctx)}
    return {"ok": True, "total": len(rows), "leads": [dict(_pub(l), client_name=names.get(l.get("client"), "")) for l in rows[:lim]]}


async def t_lead_update(args, cctx):
    return update_lead(_CTX["ctx"], str(args.get("id") or ""), str(args.get("status") or ""),
                       str(args.get("note") or ""), str(args.get("ext_id") or ""))


_CTX = {"ctx": None}


def register(ctx):
    _CTX["ctx"] = ctx
    st = ", ".join(f"{k} ({n})" for k, n, _c in STATUSES)
    ctx.register_tool(
        name="star_client_list", min_mode="safe", check_fn=_check, handler=t_list,
        description="Liệt kê khách hàng (đa khách) đang phục vụ: mã, tên, ngành, kênh (Fanpage / Zalo) thuộc khách, nơi nhận khách tiềm năng.",
        schema={"type": "object", "properties": {"all": {"type": "boolean", "description": "Gồm cả khách đã lưu trữ"}}})
    ctx.register_tool(
        name="star_client_get", min_mode="safe", check_fn=_check, handler=t_get,
        description=("Đọc HỒ SƠ một khách hàng trước khi viết nội dung, trả lời khách, chạy quảng cáo hay báo cáo cho khách đó: "
                     "giới thiệu, sản phẩm / chương trình, khách mục tiêu, giọng văn, điều cấm, hashtag, liên hệ, nguồn dữ liệu, "
                     "thư mục tài liệu tư vấn, kênh, tài khoản quảng cáo, nơi nhận khách tiềm năng, chỉ tiêu. Tìm theo client "
                     "(mã / tên) hoặc account (mã tài khoản kênh hoặc tên Fanpage đang trò chuyện)."),
        schema={"type": "object", "properties": {"client": {"type": "string"}, "account": {"type": "string"}}})
    ctx.register_tool(
        name="star_lead_add", min_mode="safe", check_fn=_check, handler=t_lead_add,
        description=("Ghi một khách tiềm năng vào sổ của ĐÚNG khách hàng (lọc trùng theo số điện thoại trong khách đó; trùng thì "
                     "ghi 'nhắn lại'). Chỉ ghi khi khách tự nhắn số điện thoại và có nhu cầu. evidence = câu khách nhắn khi gửi số "
                     "(nguyên văn). ext_id = mã bên phần mềm của khách (vd mã KH Slink) nếu đã đẩy sang."),
        schema={"type": "object", "properties": {
            "client": {"type": "string", "description": "Mã / tên khách hàng (hoặc bỏ trống và truyền account)"},
            "account": {"type": "string", "description": "Mã tài khoản kênh / tên Fanpage nơi khách nhắn"},
            "full_name": {"type": "string"}, "phone": {"type": "string"}, "need": {"type": "string", "description": "Nhu cầu, câu hỏi chính"},
            "program": {"type": "string"}, "province": {"type": "string"}, "birth_year": {"type": "string"},
            "source": {"type": "string", "description": "Facebook, Instagram, Zalo, TikTok, Website, Sự kiện, Giới thiệu..."},
            "channel": {"type": "string"}, "chat_ref": {"type": "string", "description": "<kênh>:<conversation_id>"},
            "evidence": {"type": "string"}, "ext_id": {"type": "string"}, "note": {"type": "string"}},
            "required": ["phone"]})
    ctx.register_tool(
        name="star_lead_list", min_mode="safe", check_fn=_check, handler=t_lead_list,
        description=f"Liệt kê khách tiềm năng, lọc theo khách hàng, trạng thái, số ngày gần đây, từ khoá. Trạng thái: {st}.",
        schema={"type": "object", "properties": {"client": {"type": "string"}, "status": {"type": "string"},
                                                 "days": {"type": "integer"}, "q": {"type": "string"},
                                                 "limit": {"type": "integer", "description": "mặc định 50, tối đa 200"}}})
    ctx.register_tool(
        name="star_lead_update", min_mode="safe", check_fn=_check, handler=t_lead_update,
        description=f"Cập nhật trạng thái chăm sóc / ghi chú / mã phần mềm ngoài của một khách tiềm năng. Trạng thái: {st}.",
        schema={"type": "object", "properties": {"id": {"type": "string"}, "status": {"type": "string"},
                                                 "note": {"type": "string"}, "ext_id": {"type": "string"}},
                "required": ["id"]})

    async def h_page(request, c=None):
        return _page(ctx, request)

    async def h_list(request, c=None):
        labels = channel_labels()
        allc = request.query_params.get("all") == "1"
        return {"ok": True, "clients": [
            {"id": x["id"], "name": x["name"], "slug": x.get("slug"), "active": x.get("active", True),
             "accounts": [{"id": a, **(labels.get(a) or {"label": a})} for a in x.get("accounts") or []],
             "ad_account": x.get("ad_account", ""), "brief": brief(x, labels)}
            for x in _clients(ctx) if allc or x.get("active", True)]}

    async def h_save(request, c=None):
        b = await _form(request)
        cl, msg = save_client(ctx, b)
        return _redirect(f"./?id={cl['id']}&msg=" if cl else "./?new=1&msg=", msg)

    async def h_archive(request, c=None):
        b = await _form(request)
        on = str(b.get("active") or "") == "1"
        set_active(ctx, str(b.get("id") or ""), on)
        return _redirect("./?msg=", "Đã mở lại khách hàng." if on else "Đã lưu trữ khách hàng (dữ liệu còn nguyên).")

    async def h_leads(request, c=None):
        q = request.query_params
        rows = list_leads(ctx, q.get("client", ""), q.get("status", ""), int(q.get("days") or 0) if (q.get("days") or "").isdigit() else 0, q.get("q", ""))
        return {"ok": True, "leads": [_pub(l) for l in rows[:500]]}

    async def h_lead(request, c=None):
        b = await _form(request)
        if b.get("action") == "add":
            r = add_lead(ctx, dict(b, source=b.get("source") or "Nhập tay"))
        else:
            r = update_lead(ctx, str(b.get("id") or ""), str(b.get("status") or ""), str(b.get("note") or ""), str(b.get("ext_id") or ""))
        if "json" in (request.headers.get("accept") or ""):
            return r
        back = "./?tab=leads" + (f"&client={html.escape(str(b.get('client') or ''))}" if b.get("client") else "")
        return _redirect(back + "&msg=", ("Đã lưu." if r.get("ok") else r.get("error", "Lỗi")) + (" " + r.get("note", "") if r.get("note") else ""))

    async def h_csv(request, c=None):
        from starlette.responses import Response
        q = request.query_params
        names = {x["id"]: x["name"] for x in _clients(ctx)}
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Ngày", "Khách hàng", "Họ tên", "Điện thoại", "Năm sinh", "Tỉnh", "Chương trình", "Nhu cầu", "Nguồn",
                    "Kênh / Fanpage", "Trạng thái", "Mã phần mềm ngoài", "Ghi chú"])
        for l in list_leads(ctx, q.get("client", ""), q.get("status", "")):
            w.writerow([datetime.fromtimestamp(l.get("created") or 0, _VN).strftime("%Y-%m-%d %H:%M"), names.get(l.get("client"), ""),
                        l.get("full_name", ""), l.get("phone", ""), l.get("birth_year", ""), l.get("province", ""),
                        l.get("program", ""), l.get("need", ""), l.get("source", ""), l.get("account", ""),
                        _ST.get(l.get("status"), ("", ""))[0], l.get("ext_id", ""), l.get("note", "")])
        return Response("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": "attachment; filename=khach-tiem-nang.csv"})

    async def h_stats(request, c=None):
        return {"ok": True, "clients": stats(ctx)}

    ctx.register_http("", h_page, methods=("GET",))
    ctx.register_http("list", h_list, methods=("GET",))
    ctx.register_http("save", h_save, methods=("POST",))
    ctx.register_http("archive", h_archive, methods=("POST",))
    ctx.register_http("leads", h_leads, methods=("GET",))
    ctx.register_http("lead", h_lead, methods=("POST",))
    ctx.register_http("leads.csv", h_csv, methods=("GET",))
    ctx.register_http("stats", h_stats, methods=("GET",))

    async def h_dept_setup(request, c=None):
        import asyncio
        st = await asyncio.to_thread(setup_departments, ctx)
        bad = [k for k, v in st.items() if not v.get("ok")]
        return _redirect("../?tab=dept&msg=", "Có bộ phận chưa tạo được, xem cột Trạng thái." if bad else "Đã có đủ 5 bộ phận.")

    ctx.register_http("departments/setup", h_dept_setup, methods=("POST",))
    if (_dir(ctx) / "setup-departments.request").exists() or (_dir(ctx) / "remove-departments.request").exists():
        threading.Thread(target=_dept_request_watch, args=(ctx,), daemon=True).start()


async def _form(request) -> dict:
    try:
        if "json" in (request.headers.get("content-type") or ""):
            return await request.json()
        f = await request.form()
        out = {}
        for k in f.keys():
            vals = f.getlist(k)
            out[k] = vals if k == "accounts" else vals[-1]
        return out
    except Exception:  # noqa: BLE001
        return {}


def _redirect(url: str, msg: str):
    from urllib.parse import quote
    from starlette.responses import RedirectResponse
    return RedirectResponse(url + quote(msg or ""), status_code=303)


# ---------------------------------------------------------------- trang quản lý

_CSS = """
:root{color-scheme:light dark;--bg:#0f1117;--card:#171a22;--line:#2a2f3a;--text:#e8eaf0;--muted:#9aa3b2;--acc:#ff7a1a}
@media (prefers-color-scheme:light){:root{--bg:#f6f7f9;--card:#fff;--line:#e2e5ea;--text:#1b1e24;--muted:#5d6675}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:22px 16px 60px}h1{font-size:22px;margin:0 0 4px}.lead{color:var(--muted);margin:0 0 14px}
nav{display:flex;gap:6px;margin:0 0 14px;flex-wrap:wrap}nav a{padding:7px 14px;border-radius:999px;border:1px solid var(--line);color:var(--text);text-decoration:none}
nav a.on{background:var(--acc);border-color:var(--acc);color:#fff}
section{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px;margin:0 0 14px;overflow-x:auto}
h2{font-size:16px;margin:0 0 10px}h3{font-size:14px;margin:14px 0 6px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:10px}
.cl{display:block;border:1px solid var(--line);border-radius:12px;padding:12px;color:var(--text);text-decoration:none}.cl:hover{border-color:var(--acc)}
.cl b{font-size:15px}.cl small{display:block;color:var(--muted)}.num{display:flex;gap:12px;margin-top:6px;font-size:12.5px;color:var(--muted)}.num b{font-size:14px;color:var(--text)}
label{display:flex;flex-direction:column;gap:4px;margin:0 0 10px;font-size:12.5px;color:var(--muted)}
input,select,textarea{padding:8px 10px;border-radius:9px;border:1px solid var(--line);background:var(--bg);color:var(--text);font:inherit;width:100%}
textarea{resize:vertical}.row{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:0 12px}
.chk{display:flex;flex-direction:row;align-items:center;gap:8px;color:var(--text);margin:0 0 6px}.chk input{width:auto}
.acc{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:2px 12px}
button,.btn{display:inline-block;padding:8px 16px;border-radius:9px;border:0;background:var(--acc);color:#fff;font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
.sec{background:transparent;color:var(--text);border:1px solid var(--line)}
table{width:100%;border-collapse:collapse}th{text-align:left;font-size:12px;color:var(--muted);font-weight:600;padding:6px}td{border-top:1px solid var(--line);padding:8px 6px;vertical-align:top}
small,.mut{color:var(--muted)}.st{display:inline-block;color:#fff;font-size:11.5px;padding:2px 8px;border-radius:999px;white-space:nowrap}
.msg{padding:8px 12px;border-radius:9px;background:rgba(255,122,26,.14);margin:0 0 12px}.warn{color:#e0a100}
.bar{height:6px;border-radius:9px;background:var(--line);overflow:hidden;margin-top:4px}.bar i{display:block;height:100%;background:var(--acc)}
.filters{display:flex;gap:8px;flex-wrap:wrap;align-items:flex-end}.filters label{margin:0;min-width:160px}
td select{width:auto;padding:4px 6px}
"""


def _shell(title: str, body: str, tab: str) -> str:
    tabs = [("clients", "Khách hàng", "./"), ("leads", "Khách tiềm năng", "./?tab=leads"), ("report", "Báo cáo", "./?tab=report"),
            ("dept", "Bộ phận & quy trình", "./?tab=dept")]
    nav = "".join(f'<a class="{"on" if k == tab else ""}" href="{u}">{n}</a>' for k, n, u in tabs)
    return (f'<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{html.escape(title)} · Star OS</title><style>{_CSS}</style></head><body><main><h1>Khách hàng</h1>'
            f'<p class="lead">Một đội cộng sự làm cho nhiều khách. Mỗi khách một hồ sơ: Phòng Truyền thông & Tuyển sinh, bot trực tin nhắn và việc định kỳ đọc hồ sơ này để làm đúng khách.</p>'
            f'<nav>{nav}</nav>{body}</main></body></html>')


def _page(ctx, request):
    from starlette.responses import HTMLResponse
    q = request.query_params
    msg = q.get("msg", "")
    tab = q.get("tab", "clients")
    m = f'<p class="msg">{html.escape(msg)}</p>' if msg else ""
    if tab == "leads":
        return HTMLResponse(_shell("Khách tiềm năng", m + _leads_html(ctx, q), "leads"))
    if tab == "dept":
        return HTMLResponse(_shell("Bộ phận", m + _dept_html(ctx), "dept"))
    if tab == "report":
        return HTMLResponse(_shell("Báo cáo", m + _report_html(ctx), "report"))
    if q.get("id") or q.get("new"):
        return HTMLResponse(_shell("Hồ sơ khách", m + _form_html(ctx, q.get("id", "")), "clients"))
    return HTMLResponse(_shell("Khách hàng", m + _clients_html(ctx, q.get("archived") == "1"), "clients"))


def _clients_html(ctx, archived: bool) -> str:
    e = html.escape
    st = {s["id"]: s for s in stats(ctx)}
    cards = []
    items = [c for c in _clients(ctx) if bool(c.get("active", True)) != archived]
    for c in items:
        s = st.get(c["id"], {})
        k = (c.get("kpi") or {}).get("leads") or 0
        pct = min(100, round(100 * s.get("month", 0) / k)) if k else 0
        cards.append(f'<a class="cl" href="./?id={e(c["id"])}"><b>{e(c["name"])}</b><small>{e(c.get("nganh") or "")}</small>'
                     f'<div class="num"><span><b>{s.get("d7", 0)}</b> khách 7 ngày</span><span><b>{s.get("month", 0)}</b>{"/" + str(k) if k else ""} tháng này</span>'
                     f'<span><b>{len(c.get("accounts") or [])}</b> kênh</span></div>'
                     + (f'<div class="bar"><i style="width:{pct}%"></i></div>' if k else "")
                     + (f'<small class="warn">{s["stale_24h"]} khách mới quá 24 giờ chưa liên hệ</small>' if s.get("stale_24h") else "")
                     + "</a>")
    other = ('<a href="./">Xem khách đang làm</a>' if archived else '<a href="./?archived=1">Xem khách đã lưu trữ</a>')
    labels = channel_labels()
    used = {a for c in _clients(ctx) for a in c.get("accounts") or []}
    free = [v["label"] for a, v in labels.items() if a not in used]
    warn = (f'<p class="warn">Kênh chưa gắn khách nào ({len(free)}): {e(", ".join(free))}. Bot và việc định kỳ sẽ không biết các kênh này của ai.</p>'
            if free and not archived else "")
    return (f'<section><h2>{"Khách đã lưu trữ" if archived else "Khách đang làm"} ({len(items)})</h2>{warn}'
            f'<div class="grid">{"".join(cards) or "<p class=mut>Chưa có khách nào.</p>"}</div>'
            f'<p style="margin-top:14px"><a class="btn" href="./?new=1">+ Thêm khách hàng</a> &nbsp; <small>{other}</small></p></section>')


def _form_html(ctx, cid: str) -> str:
    e = html.escape
    c = next((x for x in _clients(ctx) if x.get("id") == cid), None) or {}
    labels = channel_labels()
    owner = {a: x["name"] for x in _clients(ctx) if x.get("id") != c.get("id") for a in x.get("accounts") or []}
    mine = c.get("accounts") or []
    accs = []
    for a, v in labels.items():
        note = f' <small>(đang thuộc {e(owner[a])})</small>' if a in owner else ""
        accs.append(f'<label class="chk"><input type="checkbox" name="accounts" value="{e(a)}"{" checked" if a in mine else ""}> '
                    f'{e(v["label"])} <small>{e(v["channel"])}</small>{note}</label>')
    extra = " ".join(a for a in mine if a not in labels)
    f = []
    for k, lab, hint, rows, n in TEXT_FIELDS:
        v = e(c.get(k) or "")
        f.append(f'<label>{lab}<textarea name="{k}" rows="{rows}" maxlength="{n}" placeholder="{e(hint)}">{v}</textarea></label>' if rows > 1
                 else f'<label>{lab}<input name="{k}" maxlength="{n}" value="{v}" placeholder="{e(hint)}"></label>')
    lead = c.get("lead") or {}
    kpi = c.get("kpi") or {}
    dest = "".join(f'<option value="{k}"{" selected" if lead.get("dest", "star") == k else ""}>{e(n)}</option>' for k, n in LEAD_DESTS.items())
    arch = ""
    if c:
        on = c.get("active", True)
        arch = (f'<form method="post" action="archive" style="display:inline"><input type="hidden" name="id" value="{e(c["id"])}">'
                f'<input type="hidden" name="active" value="{"0" if on else "1"}"><button class="sec">{"Lưu trữ khách này" if on else "Mở lại khách này"}</button></form>')
    kb = kb_dir(c) if c else f"{KB_ROOT}/<tên-khách>/tu-van"
    return f"""<section><h2>{e(c.get("name") or "Thêm khách hàng")}</h2>
<form method="post" action="save"><input type="hidden" name="id" value="{e(c.get("id") or "")}">
<div class="row"><label>Tên khách hàng / thương hiệu<input name="name" required maxlength="120" value="{e(c.get("name") or "")}"></label>
<label>Thư mục tài liệu tư vấn trong bộ não<input name="tai_lieu" maxlength="200" value="{e(c.get("tai_lieu") or "")}" placeholder="{e(kb)}"></label></div>
{"".join(f)}
<h3>Kênh của khách (Fanpage, Zalo...)</h3><p class="mut">Một kênh chỉ thuộc một khách. Bot trả lời và việc đồng bộ khách tiềm năng dựa vào đây để biết tin nhắn là của khách nào.</p>
<div class="acc">{"".join(accs) or "<p class=mut>Chưa kết nối kênh nào.</p>"}</div>
<label>Mã tài khoản khác (Zalo, Instagram..., cách nhau dấu cách)<input name="accounts_extra" value="{e(extra)}"></label>
<div class="row"><label>Tài khoản quảng cáo Meta<input name="ad_account" maxlength="40" value="{e(c.get("ad_account") or "")}" placeholder="act_..."></label>
<label>Khách tiềm năng đưa về<select name="lead_dest">{dest}</select></label>
<label>Người phụ trách bên phần mềm (owner_id)<input name="lead_owner" maxlength="20" value="{e(lead.get("owner_id") or "")}"></label></div>
<label class="chk"><input type="checkbox" name="zalo_chi_bot" value="1"{" checked" if lead.get("zalo_chi_bot") else ""}> Zalo là nick cá nhân: chỉ lấy khách từ hội thoại bot đã trả lời</label>
<h3>Chỉ tiêu tháng</h3><div class="row">
<label>Khách tiềm năng / tháng<input name="kpi_leads" type="number" min="0" value="{kpi.get("leads") or ""}"></label>
<label>Giá tối đa mỗi khách (đ)<input name="kpi_cpl" type="number" min="0" step="1000" value="{kpi.get("cpl") or ""}"></label>
<label>Hồ sơ / chốt mỗi tháng<input name="kpi_chot" type="number" min="0" value="{kpi.get("chot") or ""}"></label></div>
<p><button>Lưu hồ sơ</button> <a class="btn sec" href="./">Quay lại</a></p></form>
{arch}
{f'<p class="mut">Cộng sự đọc hồ sơ ở <b>{KB_ROOT}/{e(c["slug"])}/ho-so.md</b>; tài liệu tư vấn đặt ở <b>{e(kb)}/</b>. <a href="./?tab=leads&client={e(c["id"])}">Xem khách tiềm năng của khách này</a></p>' if c else ""}
</section>"""


def _leads_html(ctx, q) -> str:
    e = html.escape
    clients = _clients(ctx)
    names = {c["id"]: c["name"] for c in clients}
    cid = q.get("client", "")
    status = q.get("status", "")
    rows = list_leads(ctx, cid, status, 0, q.get("q", ""))
    copt = '<option value="">Tất cả khách hàng</option>' + "".join(
        f'<option value="{e(c["id"])}"{" selected" if c["id"] == cid else ""}>{e(c["name"])}</option>' for c in clients if c.get("active", True))
    sopt = '<option value="">Mọi trạng thái</option>' + "".join(
        f'<option value="{k}"{" selected" if k == status else ""}>{n}</option>' for k, n, _c in STATUSES)
    tr = []
    for l in rows[:300]:
        n, col = _ST.get(l.get("status"), ("?", "#6b7280"))
        sel = "".join(f'<option value="{k}"{" selected" if k == l.get("status") else ""}>{nn}</option>' for k, nn, _c in STATUSES)
        tr.append(f'<tr><td><small>{datetime.fromtimestamp(l.get("created") or 0, _VN).strftime("%d/%m %H:%M")}</small></td>'
                  f'<td>{e(names.get(l.get("client"), "?"))}</td><td><b>{e(l.get("full_name") or "(chưa có tên)")}</b><br>{e(l.get("phone", ""))}'
                  f'{"<br><small>" + e(l.get("province")) + "</small>" if l.get("province") else ""}</td>'
                  f'<td>{e(l.get("program") or "")}<br><small>{e((l.get("need") or "")[:160])}</small></td>'
                  f'<td><small>{e(l.get("source") or "")}<br>{e(l.get("account") or "")}{"<br>Mã: " + e(l["ext_id"]) if l.get("ext_id") else ""}</small></td>'
                  f'<td><form method="post" action="lead"><input type="hidden" name="id" value="{e(l["id"])}"><input type="hidden" name="client" value="{e(cid)}">'
                  f'<select name="status" onchange="this.form.submit()">{sel}</select></form>'
                  f'<span class="st" style="background:{col};margin-top:4px">{e(n)}</span>'
                  f'{"<br><small>" + e(l["note"][-140:]) + "</small>" if l.get("note") else ""}</td></tr>')
    ccopt = "".join(f'<option value="{e(c["id"])}"{" selected" if c["id"] == cid else ""}>{e(c["name"])}</option>' for c in clients if c.get("active", True))
    return f"""<section><h2>Khách tiềm năng ({len(rows)})</h2>
<form class="filters" method="get"><input type="hidden" name="tab" value="leads">
<label>Khách hàng<select name="client">{copt}</select></label><label>Trạng thái<select name="status">{sopt}</select></label>
<label>Tìm<input name="q" value="{e(q.get("q", ""))}" placeholder="tên, số, chương trình"></label><button>Lọc</button>
<a class="btn sec" href="leads.csv?client={e(cid)}&status={e(status)}">Tải CSV</a></form>
<table style="margin-top:12px"><tr><th>Ngày</th><th>Khách hàng</th><th>Người</th><th>Nhu cầu</th><th>Nguồn</th><th>Trạng thái</th></tr>
{"".join(tr) or '<tr><td colspan=6 class=mut>Chưa có khách tiềm năng.</td></tr>'}</table></section>
<section><h2>Thêm tay (khách gọi điện, đến sự kiện...)</h2><form method="post" action="lead"><input type="hidden" name="action" value="add">
<div class="row"><label>Khách hàng<select name="client" required>{ccopt}</select></label><label>Họ tên<input name="full_name"></label>
<label>Điện thoại<input name="phone" required></label><label>Nguồn<input name="source" placeholder="Gọi điện, Sự kiện, Giới thiệu..."></label></div>
<div class="row"><label>Chương trình<input name="program"></label><label>Tỉnh<input name="province"></label></div>
<label>Nhu cầu / ghi chú<textarea name="need" rows="2"></textarea></label><button>Thêm</button></form></section>"""


def _report_html(ctx) -> str:
    e = html.escape
    rows = []
    for s in stats(ctx):
        if not s["active"]:
            continue
        k = s["kpi"] or {}
        bys = ", ".join(f"{e(_ST.get(x, (x, ''))[0])}: {n}" for x, n in s["by_status"].items())
        src = ", ".join(f"{e(x)}: {n}" for x, n in sorted(s["by_source"].items(), key=lambda z: -z[1]))
        rows.append(f'<tr><td><b>{e(s["name"])}</b></td><td>{s["d7"]}</td><td>{s["month"]}{" / " + str(k["leads"]) if k.get("leads") else ""}</td>'
                    f'<td>{s["month_chot"]}{" / " + str(k["chot"]) if k.get("chot") else ""}</td>'
                    f'<td>{"<span class=warn>" + str(s["stale_24h"]) + "</span>" if s["stale_24h"] else "0"}</td>'
                    f'<td><small>{src or "-"}</small></td><td><small>{bys or "-"}</small></td></tr>')
    return (f'<section><h2>Tổng hợp theo khách hàng</h2><p class="mut">Tháng này tính từ ngày 1 (giờ Việt Nam). "Quá 24 giờ" = khách mới chưa ai liên hệ sau 24 giờ. '
            f'Chi phí quảng cáo xem ở Phòng Truyền thông & Tuyển sinh / trang Quảng cáo.</p>'
            f'<table><tr><th>Khách hàng</th><th>7 ngày</th><th>Tháng này / chỉ tiêu</th><th>Hồ sơ, chốt / chỉ tiêu</th><th>Quá 24 giờ</th><th>Nguồn (tháng)</th><th>Theo trạng thái (tất cả)</th></tr>'
            f'{"".join(rows) or "<tr><td colspan=7 class=mut>Chưa có khách hàng.</td></tr>"}</table></section>')
