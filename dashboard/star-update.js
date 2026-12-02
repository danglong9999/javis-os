/* Star OS (fork): nút "Cập nhật phiên bản mới" cạnh nút "Kiểm tra lại" ở Cài đặt > Cập nhật.
   Gọi POST /star/update (server/star_update.py); máy chủ chạy javis-star-update rồi build lại Star OS. */
(function () {
  "use strict";
  var POLL_MS = 5000, LABEL = "Cập nhật phiên bản mới";
  var polling = false;

  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; }
  function fmt(ts) { try { return new Date(ts * 1000).toLocaleString("vi-VN"); } catch (e) { return ""; } }
  function getStatus() {
    return fetch("/star/update/status", { credentials: "include", cache: "no-store" }).then(function (r) { return r.ok ? r.json() : null; });
  }

  function setMsg(card, text) {
    var m = card.querySelector("#starUpdMsg");
    if (!m) {
      m = el("div", "gcard-meta"); m.id = "starUpdMsg"; m.style.marginTop = "8px";
      var row = card.querySelector(".js-actions");
      if (row) row.after(m); else card.appendChild(m);
    }
    m.textContent = text;
  }

  function show(card, st) {
    var btn = card.querySelector("#starUpdBtn");
    var busy = st.state === "queued" || st.state === "running";
    if (btn) { btn.disabled = busy; btn.textContent = busy ? "Đang cập nhật…" : LABEL; }
    if (st.state === "queued") setMsg(card, "Đã gửi yêu cầu, máy chủ sẽ bắt đầu trong giây lát…");
    else if (st.state === "running") setMsg(card, "Đang tải bản mới và dựng lại Star OS (thường 2-4 phút). Trang sẽ mất kết nối một lúc rồi tự tải lại.");
    else if (st.state === "done") setMsg(card, "Lần cập nhật gần nhất (" + fmt(st.finished) + "): " + (st.message || "xong") + ".");
    else if (st.state === "failed") setMsg(card, "Lần cập nhật gần nhất (" + fmt(st.finished) + ") LỖI: " + (st.message || "xem nhật ký máy chủ") + ". Star OS vẫn chạy bản cũ.");
  }

  function poll(card, startVersion, startedAt) {
    if (polling) return;
    polling = true;
    var tick = function () {
      getStatus().then(function (st) {
        if (!document.body.contains(card)) { polling = false; return; }
        if (!st) { setTimeout(tick, POLL_MS); return; }
        show(card, st);
        if ((st.state === "done" || st.state === "failed") && st.finished && st.finished >= startedAt) {
          polling = false;
          if (st.state === "done" && st.version && startVersion && st.version !== startVersion) setTimeout(function () { location.reload(); }, 1500);
          return;
        }
        setTimeout(tick, POLL_MS);
      }).catch(function () { setMsg(card, "Star OS đang khởi động lại với bản mới…"); setTimeout(tick, POLL_MS); });
    };
    tick();
  }

  function start(card) {
    if (!window.confirm("Cập nhật Star OS lên phiên bản mới nhất?\n\nMáy chủ sẽ lấy bản mới của Javis, giữ thương hiệu và chỉnh sửa Star, rồi dựng lại. Star OS (kể cả bot Fanpage) mất kết nối khoảng 1-3 phút. Nếu bản mới xung đột với chỉnh sửa Star, máy chủ giữ nguyên bản đang chạy.")) return;
    var t0 = Math.floor(Date.now() / 1000) - 5;
    getStatus().catch(function () { return null; }).then(function (before) {
      return fetch("/star/update", { method: "POST", credentials: "include", headers: { "Content-Type": "application/json" }, body: "{}" })
        .then(function (r) { return r.json(); })
        .then(function (st) {
          if (!st.ok) { setMsg(card, st.error || "Không gửi được yêu cầu cập nhật."); return; }
          show(card, st);
          poll(card, (before && before.version) || st.version, t0);
        });
    }).catch(function () { setMsg(card, "Không gửi được yêu cầu cập nhật. Thử lại sau."); });
  }

  function attach() {
    var check = document.getElementById("updVerCheck");
    if (!check || document.getElementById("starUpdBtn")) return;
    var card = check.closest(".upd-card") || check.parentElement;
    var btn = el("button", "gcard-btn", LABEL);
    btn.id = "starUpdBtn"; btn.type = "button";
    btn.onclick = function () { start(card); };
    check.after(btn);
    getStatus().then(function (st) {
      if (!st) return;
      show(card, st);
      if (st.state === "queued" || st.state === "running") poll(card, st.version, 0);
    }).catch(function () {});
  }

  new MutationObserver(attach).observe(document.documentElement, { childList: true, subtree: true });
  if (document.readyState !== "loading") attach(); else document.addEventListener("DOMContentLoaded", attach);
})();
