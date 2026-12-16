"""Star OS - thương hiệu riêng của bản fork danglong9999/javis-os.

Module riêng (không có ở repo gốc) để việc đồng bộ bản mới từ blogminhquy/javis-os không bị xung đột:
main.py chỉ gọi `apply_html()` đúng một chỗ. Tên đổi được bằng biến môi trường STAR_BRAND_NAME /
STAR_BRAND_SHORT; để trống thì dùng "Star OS" / "Star".
"""
from __future__ import annotations

import json
import os
import zlib
from pathlib import Path

NAME = (os.getenv("STAR_BRAND_NAME") or "Star OS").strip()
SHORT = (os.getenv("STAR_BRAND_SHORT") or "Star").strip()

_JS = Path(__file__).resolve().parent.parent / "dashboard" / "star-brand.js"


def _swap(s: str) -> str:
    return (s.replace("Javis OS", NAME).replace("JAVIS OS", NAME.upper())
             .replace("Javis", SHORT).replace("JAVIS", SHORT.upper()))


_JS_UPD = _JS.parent / "star-update.js"  # nút "Cập nhật phiên bản mới" (server/star_update.py)
_JS_MKT = _JS.parent / "star-marketing.js"  # trang Phòng Marketing (server/star_marketing.py)


def _js_version(p: Path = _JS) -> str:
    try:
        return f"{zlib.crc32(p.read_bytes()):08x}"
    except OSError:
        return "0"


def apply_html(html: str) -> str:
    """Đổi tên trong <head> (tiêu đề tab, tên ứng dụng khi cài lên màn hình chính) và nạp star-brand.js."""
    head_end = html.find("</head>")
    if head_end < 0:
        return html
    head = html[:head_end]
    # Chỉ đổi trong <title> và các thẻ meta tên ứng dụng, không đụng script/JSON nhúng trong <head>.
    for tag in ("<title>Javis OS</title>",):
        head = head.replace(tag, f"<title>{NAME}</title>")
    head = head.replace('content="Javis OS"', f'content="{NAME}"').replace('content="Javis"', f'content="{SHORT}"')
    cfg = json.dumps({"name": NAME, "short": SHORT}, ensure_ascii=False).replace("</", "<\\/")
    # Star palette (Settings > General > Colour): injected here instead of editing index.html, so an upstream
    # style.css version bump no longer conflicts with the fork on every merge.
    inject = ('<link rel="stylesheet" href="/static/star-palette.css?v=1">\n'
              '<script>try{var sp=localStorage.getItem("javis.palette");if(sp)document.documentElement.setAttribute("data-palette",sp)}catch(e){}</script>\n'
              f"<script>window.STAR_BRAND={cfg};</script>\n"
              '<script src="/static/star-palette.js?v=1" defer></script>\n'
              f'<script src="/static/star-brand.js?v={_js_version()}" defer></script>\n'
              f'<script src="/static/star-update.js?v={_js_version(_JS_UPD)}" defer></script>\n'
              f'<script src="/static/star-marketing.js?v={_js_version(_JS_MKT)}" defer></script>\n')
    return head + inject + html[head_end:]

