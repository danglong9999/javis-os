// Star OS: bảng màu chủ đạo. Lưu theo MÁY ở localStorage "javis.palette" (như tông sáng/tối),
// đặt data-palette trên <html>; CSS ở star-palette.css. Thẻ chọn được chèn ngay dưới thẻ
// "Tông màu" (#vpThemeBox) trong Cài đặt > Chung, không sửa console.js.
(function () {
  var KEY = "javis.palette";
  var PAL = [{"id": "", "name": "Cam Star (mặc định)", "c": ["#ff7a3c", "#0e0e16", "#fbf9f7"]}, {"id": "xanh", "name": "Xanh dương", "c": ["#156bf4", "#0b0e14", "#f6f8fb"]}, {"id": "bien", "name": "Xanh biển", "c": ["#18adf2", "#0b1114", "#f6f9fb"]}, {"id": "ngoc", "name": "Xanh ngọc", "c": ["#23e7d0", "#0c1312", "#f7fbfa"]}, {"id": "la", "name": "Xanh lá", "c": ["#2fda6e", "#0c130e", "#f7faf8"]}, {"id": "vang", "name": "Vàng hổ phách", "c": ["#f5a314", "#13100c", "#fbf9f7"]}, {"id": "do", "name": "Đỏ", "c": ["#e42525", "#130c0c", "#faf7f7"]}, {"id": "hong", "name": "Hồng", "c": ["#e72385", "#130c0f", "#faf7f9"]}, {"id": "tim", "name": "Tím", "c": ["#7423e7", "#0f0b14", "#f8f6fb"]}, {"id": "cham", "name": "Chàm", "c": ["#2326e7", "#0b0b14", "#f6f6fb"]}, {"id": "xam", "name": "Than chì", "c": ["#718198", "#0e0f11", "#f8f9f9"]}];
  var root = document.documentElement;
  function cur() { try { return localStorage.getItem(KEY) || ""; } catch (e) { return ""; } }
  function valid(id) { return PAL.some(function (p) { return p.id === id; }) ? id : ""; }
  function syncMeta() {
    var m = document.querySelector('meta[name="theme-color"]');
    if (!m) return;
    var bg = getComputedStyle(root).getPropertyValue("--bg2").trim();
    if (bg) m.setAttribute("content", bg);
  }
  function apply(id) {
    id = valid(id);
    if (id) root.setAttribute("data-palette", id); else root.removeAttribute("data-palette");
    syncMeta();
  }
  function set(id) {
    id = valid(id);
    try { if (id) localStorage.setItem(KEY, id); else localStorage.removeItem(KEY); } catch (e) {}
    apply(id);
    try { window.dispatchEvent(new CustomEvent("javis-theme-change", { detail: { light: root.getAttribute("data-theme") === "light" } })); } catch (e) {}
    render();
  }
  function esc(s) { return String(s).replace(/[&<>"]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; }); }
  function html() {
    var c = valid(cur());
    return '<div class="popover-label">Màu giao diện</div>' +
      '<div class="qs-hint" style="margin-top:4px">Chọn màu chủ đạo cho nút, viền và nền. Dùng được cả với tông Sáng lẫn Tối ở trên. Lưu riêng cho máy này.</div>' +
      '<div class="pal-grid" role="group" aria-label="Màu giao diện">' +
      PAL.map(function (p) {
        var on = p.id === c;
        return '<button type="button" class="pal-btn' + (on ? " sel" : "") + '" data-pal="' + esc(p.id) + '" aria-pressed="' + on + '">' +
          '<span class="pal-sw"><i style="background:' + p.c[0] + '"></i><i style="background:' + p.c[1] + '"></i><i style="background:' + p.c[2] + '"></i></span>' +
          '<span>' + esc(p.name) + '</span></button>';
      }).join("") + "</div>";
  }
  function render() {
    var box = document.getElementById("vpPaletteBox");
    if (!box) return;
    var h = html();
    if (box.dataset.h === h) return;
    box.dataset.h = h;
    box.innerHTML = h;
    box.querySelectorAll("[data-pal]").forEach(function (b) {
      b.onclick = function () { set(b.getAttribute("data-pal")); };
    });
  }
  function mount() {
    var tb = document.getElementById("vpThemeBox");
    if (!tb || document.getElementById("vpPaletteBox")) return;
    var box = document.createElement("div");
    box.className = "qs-block";
    box.id = "vpPaletteBox";
    box.style.marginTop = getComputedStyle(tb.parentNode).display.indexOf("flex") >= 0 || getComputedStyle(tb.parentNode).display.indexOf("grid") >= 0 ? "" : "12px";
    tb.parentNode.insertBefore(box, tb.nextSibling);
    render();
  }
  apply(cur());
  window.javisPalette = { list: PAL, current: cur, set: set };
  window.addEventListener("javis-theme-change", syncMeta);
  window.addEventListener("storage", function (e) { if (e.key === KEY) { apply(cur()); render(); } });
  function start() {
    syncMeta();
    mount();
    new MutationObserver(mount).observe(document.body, { childList: true, subtree: true });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();
