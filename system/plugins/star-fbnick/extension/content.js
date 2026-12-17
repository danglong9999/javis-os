// Star - Trợ lý nick Facebook (content script).
// Chỉ làm 3 việc: hiện nút Star cạnh ô bạn đang gõ, đọc đoạn chữ bạn đang xem (bài / bình luận cạnh ô, hoặc đoạn bạn
// bôi đen) để làm ngữ cảnh, và chèn chữ bạn đã duyệt vào ô. KHÔNG bấm Gửi / Đăng, KHÔNG nhấn Enter, KHÔNG cuộn trang,
// KHÔNG mở trang khác, KHÔNG đọc cookie.
(function () {
  "use strict";
  if (window.__starFbnick) return;
  window.__starFbnick = true;

  let hidden = false, box = null, kind = "comment", selText = "", hideTimer = 0, panelOpen = false, busy = false;
  chrome.storage.local.get(["hidden"], (d) => { hidden = !!d.hidden; });
  chrome.storage.onChanged.addListener((ch) => { if (ch.hidden) { hidden = !!ch.hidden.newValue; if (hidden) hideAll(); } });

  function send(path, body) {
    return new Promise((res) => {
      try {
        chrome.runtime.sendMessage({ type: "star", path, body }, (d) => res(d || { ok: false, error: "Tiện ích vừa được cập nhật, tải lại trang Facebook." }));
      } catch (e) { res({ ok: false, error: "Tiện ích vừa được cập nhật, tải lại trang Facebook." }); }
    });
  }

  // ---------------------------------------------------------------- giao diện (Shadow DOM, không lẫn CSS của Facebook)
  const host = document.createElement("div");
  host.style.cssText = "position:fixed;left:0;top:0;width:0;height:0;z-index:2147483646";
  const root = host.attachShadow({ mode: "closed" });
  root.innerHTML = `<style>
  :host{all:initial}
  *{box-sizing:border-box;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
  .fab{position:fixed;display:none;align-items:center;gap:5px;height:28px;padding:0 10px 0 7px;border-radius:999px;border:0;
    background:#ff7a3c;color:#fff;font-size:12.5px;font-weight:700;cursor:pointer;box-shadow:0 2px 8px rgba(0,0,0,.25)}
  .fab:hover{background:#f0682a}
  .pn{position:fixed;right:16px;bottom:16px;width:380px;max-width:calc(100vw - 24px);max-height:calc(100vh - 32px);display:none;flex-direction:column;
    background:#fff;color:#111827;border-radius:14px;box-shadow:0 12px 40px rgba(0,0,0,.28);overflow:hidden;font-size:13.5px;line-height:1.45}
  .hd{display:flex;align-items:center;gap:8px;padding:10px 12px;background:#fff7f2;border-bottom:1px solid #fde3d4}
  .hd b{flex:1;font-size:14px}.hd small{color:#6b7280;font-weight:400}
  .x{border:0;background:none;font-size:20px;line-height:1;cursor:pointer;color:#6b7280}
  .tabs{display:flex;gap:4px;padding:8px 10px 0;flex-wrap:wrap}
  .tab{border:1px solid #e5e7eb;background:#fff;border-radius:999px;padding:3px 10px;font-size:12.5px;font-weight:600;cursor:pointer;color:#374151}
  .tab.on{background:#111827;color:#fff;border-color:#111827}
  .bd{padding:10px 12px;overflow:auto;display:flex;flex-direction:column;gap:8px}
  label{font-size:12px;font-weight:700;color:#6b7280;display:flex;justify-content:space-between;align-items:center}
  textarea,input{width:100%;font:inherit;font-size:13px;border:1px solid #d1d5db;border-radius:9px;padding:7px 9px;color:#111827;background:#fff}
  textarea{resize:vertical}
  .ctx{min-height:70px;max-height:160px;background:#f9fafb}
  .out{min-height:110px}
  .row{display:flex;gap:6px;flex-wrap:wrap}
  .btn{border:1px solid #d1d5db;background:#fff;border-radius:9px;padding:6px 11px;font:inherit;font-size:13px;font-weight:600;cursor:pointer;color:#111827}
  .btn.pri{background:#ff7a3c;border-color:#ff7a3c;color:#fff}.btn:disabled{opacity:.55;cursor:default}
  .m{color:#6b7280;font-size:12px}.err{color:#b91c1c;font-size:12.5px}
  .lib{display:flex;flex-direction:column;gap:6px}
  .it{border:1px solid #e5e7eb;border-radius:10px;padding:8px}
  .it b{display:block;font-size:13px}.it p{margin:4px 0 6px;color:#6b7280;font-size:12.5px;max-height:3em;overflow:hidden;white-space:pre-wrap}
  .lnk{border:0;background:none;color:#2563eb;font-size:12px;cursor:pointer;padding:0}
  </style>
  <button class="fab" id="fab" title="Nhờ Star gợi ý">★ Star</button>
  <div class="pn" id="pn">
    <div class="hd"><b>★ Star <small id="who"></small></b><button class="x" id="close" title="Đóng">×</button></div>
    <div class="tabs" id="tabs">
      <button class="tab" data-k="reply">Trả lời bình luận</button>
      <button class="tab" data-k="comment">Bình luận bài</button>
      <button class="tab" data-k="post">Soạn bài</button>
      <button class="tab" data-k="lib">Bài mẫu</button>
    </div>
    <div class="bd" id="main">
      <label><span id="ctxLbl">Nội dung Star dựa vào</span><button class="lnk" id="reread">Đọc lại từ trang</button></label>
      <textarea class="ctx" id="ctx" placeholder="Bài / bình luận cần trả lời. Mẹo: bôi đen đoạn chữ trên Facebook rồi bấm nút Star."></textarea>
      <input id="ins" placeholder="Yêu cầu thêm (không bắt buộc), VD: mời inbox, nhắc học phí 2 đợt">
      <div class="row"><button class="btn pri" id="go">✨ Gợi ý</button></div>
      <div class="err" id="err"></div>
      <label id="outLbl" style="display:none">Gợi ý của Star (sửa được)</label>
      <textarea class="out" id="out" style="display:none"></textarea>
      <div class="row" id="acts" style="display:none">
        <button class="btn pri" id="ins2">Chèn vào ô</button><button class="btn" id="copy">Sao chép</button><button class="btn" id="again">Viết lại</button>
      </div>
      <div class="m" id="note" style="display:none">Đã chèn. Đọc lại rồi tự bấm Gửi / Đăng trên Facebook.</div>
    </div>
    <div class="bd" id="libv" style="display:none"><div class="lib" id="lib"><div class="m">Đang tải…</div></div></div>
  </div>`;
  (document.body || document.documentElement).appendChild(host);
  const $ = (id) => root.getElementById(id);
  const fab = $("fab"), pn = $("pn");

  // ---------------------------------------------------------------- tìm ô đang gõ
  function editableOf(el) {
    if (!el || !el.closest) return null;
    const b = el.closest('[contenteditable="true"]');
    if (!b || host.contains(b)) return null;
    const r = b.getBoundingClientRect();
    if (r.width < 120 || r.height < 14) return null;
    return b;
  }
  function labelOf(b) {
    let s = (b.getAttribute("aria-label") || "") + " " + (b.getAttribute("aria-placeholder") || "");
    const ph = b.querySelector("[data-placeholder]") || (b.parentElement && b.parentElement.querySelector('[aria-hidden="true"]'));
    if (ph) s += " " + (ph.getAttribute("data-placeholder") || ph.textContent || "");
    return s.toLowerCase();
  }
  function guessKind(b) {
    const l = labelOf(b);
    if (/trả lời|phản hồi|reply/.test(l)) return "reply";
    if (/bình luận|comment|viết câu/.test(l)) return "comment";
    if (/nghĩ gì|viết gì|what's on your mind|write something|tạo bài|create post|tạo bài viết công khai/.test(l)) return "post";
    return b.closest('[role="dialog"]') && !b.closest('[role="article"]') ? "post" : "comment";
  }
  function place() {
    if (!box || !box.isConnected || hidden) { fab.style.display = "none"; return; }
    const r = box.getBoundingClientRect();
    if (r.bottom < 0 || r.top > innerHeight) { fab.style.display = "none"; return; }
    fab.style.display = "inline-flex";
    fab.style.top = Math.max(4, r.top - 32) + "px";
    fab.style.left = Math.min(innerWidth - 90, Math.max(4, r.right - 82)) + "px";
  }
  function hideAll() { fab.style.display = "none"; }
  let raf = 0;
  const replace = () => { if (!raf) raf = requestAnimationFrame(() => { raf = 0; place(); }); };
  addEventListener("scroll", replace, true);
  addEventListener("resize", replace);
  document.addEventListener("focusin", (e) => {
    if (e.composedPath && e.composedPath().includes(host)) return;
    const b = editableOf(e.target);
    if (b) { clearTimeout(hideTimer); box = b; place(); }
  }, true);
  document.addEventListener("focusout", () => {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => { const a = document.activeElement; if (!editableOf(a) && !panelOpen) hideAll(); }, 1500);
  }, true);
  // Giữ đoạn bôi đen trước khi bấm nút (bấm nút có thể làm mất vùng chọn).
  fab.addEventListener("mousedown", (e) => {
    e.preventDefault();
    const s = String(getSelection() || "").trim();
    selText = s.length >= 8 ? s.slice(0, 6000) : "";
  });

  // ---------------------------------------------------------------- đọc ngữ cảnh quanh ô
  function txt(el, n) { return el ? String(el.innerText || "").replace(/\n{3,}/g, "\n\n").trim().slice(0, n || 3000) : ""; }
  const CMT = /^(bình luận|phản hồi|trả lời|comment|reply)/i;
  function articles(scope) { return Array.from(scope.querySelectorAll('[role="article"]')); }
  function before(a, b) { return !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING); }
  function nearestComment(b) {
    // Bình luận gần nhất ĐỨNG TRƯỚC ô trả lời, tìm dần ra ngoài.
    let el = b;
    for (let i = 0; i < 10 && el; i++, el = el.parentElement) {
      const list = articles(el).filter((a) => CMT.test(a.getAttribute("aria-label") || "") && (a.contains(b) || before(a, b)));
      if (list.length) return list[list.length - 1];
    }
    const own = b.closest('[role="article"]');
    return own && CMT.test(own.getAttribute("aria-label") || "") ? own : null;
  }
  function postOf(b) {
    let el = b.closest('[role="article"]');
    while (el && CMT.test(el.getAttribute("aria-label") || "")) el = el.parentElement && el.parentElement.closest('[role="article"]');
    if (!el) el = b.closest('[role="dialog"]');
    if (!el) return "";
    const msg = el.querySelector('[data-ad-comet-preview="message"],[data-ad-preview="message"]');
    return txt(msg || el, 2500);
  }
  function authorOf(c) {
    const l = (c && c.getAttribute("aria-label")) || "";
    const m = l.match(/(?:của|by)\s+(.+?)(?:\s+(?:vào|lúc|\d)|$)/i);
    return m ? m[1].trim().slice(0, 80) : "";
  }
  function groupName() {
    const h = document.querySelector('[role="main"] h1, h1');
    return h && /\/groups\//.test(location.pathname) ? txt(h, 120) : "";
  }
  let author = "", thread = "";
  function readContext() {
    author = ""; thread = "";
    if (selText) { $("ctx").value = selText; $("ctxLbl").textContent = "Đoạn bạn bôi đen"; return; }
    if (!box) { $("ctx").value = ""; return; }
    const post = postOf(box);
    if (kind === "reply") {
      const c = nearestComment(box);
      author = authorOf(c);
      const ct = txt(c, 1500);
      $("ctx").value = (post ? "BÀI VIẾT:\n" + post + "\n\n" : "") + "BÌNH LUẬN CẦN TRẢ LỜI" + (author ? " (của " + author + ")" : "") + ":\n" + ct;
      thread = post.slice(0, 200) + "|" + ct.slice(0, 100);
      $("ctxLbl").textContent = "Bài và bình luận Star dựa vào";
    } else if (kind === "comment") {
      $("ctx").value = post ? "BÀI VIẾT:\n" + post : "";
      thread = post.slice(0, 300);
      $("ctxLbl").textContent = "Bài viết Star dựa vào";
    } else {
      const g = groupName();
      $("ctx").value = (g ? "Đăng vào nhóm: " + g + "\n" : "") + txt(box, 3000);
      $("ctxLbl").textContent = "Ghi chú / bản nháp (không bắt buộc)";
    }
  }

  // ---------------------------------------------------------------- bảng gợi ý
  function setTab(k) {
    kind = k;
    root.querySelectorAll(".tab").forEach((t) => t.classList.toggle("on", t.getAttribute("data-k") === k));
    $("main").style.display = k === "lib" ? "none" : "flex";
    $("libv").style.display = k === "lib" ? "flex" : "none";
    $("ins").placeholder = k === "post" ? "Chủ đề bài, VD: khai giảng lớp tiếng Đức tháng 1, học phí trả góp"
      : "Yêu cầu thêm (không bắt buộc), VD: mời inbox, nhắc học phí 2 đợt";
    $("ctx").placeholder = k === "post" ? "Bản nháp hoặc ghi chú (không bắt buộc)"
      : k === "comment" ? "Nội dung bài viết. Mẹo: bôi đen bài trên Facebook rồi bấm nút Star."
      : "Bài / bình luận cần trả lời. Mẹo: bôi đen đoạn chữ trên Facebook rồi bấm nút Star.";
    if (k === "lib") loadLib(); else readContext();
  }
  function resetOut() {
    $("err").textContent = ""; $("out").style.display = "none"; $("outLbl").style.display = "none";
    $("acts").style.display = "none"; $("note").style.display = "none";
  }
  async function open() {
    panelOpen = true; pn.style.display = "flex"; resetOut();
    const k = box ? guessKind(box) : "comment";
    setTab(k);
    const st = await new Promise((r) => chrome.storage.local.get(["nick"], r));
    $("who").textContent = st.nick ? "· " + (st.nick.name || "") + (st.nick.bot_name ? " · bot " + st.nick.bot_name : "") : "· chưa ghép";
  }
  function close() { panelOpen = false; pn.style.display = "none"; selText = ""; }
  fab.addEventListener("click", open);
  $("close").addEventListener("click", close);
  $("reread").addEventListener("click", () => { selText = ""; readContext(); });
  $("tabs").addEventListener("click", (e) => { const t = e.target.closest(".tab"); if (t) { resetOut(); setTab(t.getAttribute("data-k")); } });

  async function ask(k, context, instruction) {
    if (busy) return;
    busy = true; $("go").disabled = true; $("again").disabled = true; $("err").textContent = ""; $("go").textContent = "Star đang soạn…";
    const fbName = (document.querySelector('[aria-label="Trang cá nhân của bạn"], [aria-label="Your profile"]') || {}).textContent || "";
    const r = await send("suggest", { kind: k, context, instruction, author, thread: thread || context.slice(0, 300), fb_name: fbName.trim().slice(0, 80) });
    busy = false; $("go").disabled = false; $("again").disabled = false; $("go").textContent = "✨ Gợi ý";
    if (!r.ok) { $("err").textContent = r.error || "Star chưa trả lời được."; return; }
    $("out").value = r.text; $("out").style.display = "block"; $("outLbl").style.display = "flex"; $("acts").style.display = "flex"; $("note").style.display = "none";
  }
  $("go").addEventListener("click", () => ask(kind, $("ctx").value.trim(), $("ins").value.trim()));
  $("again").addEventListener("click", () => ask("rewrite", $("out").value.trim(), $("ins").value.trim() || "viết khác đi, tự nhiên hơn"));

  function insert(text) {
    if (!box || !box.isConnected) { $("err").textContent = "Ô gõ đã đóng. Bấm lại vào ô trên Facebook rồi chèn."; return false; }
    box.focus();
    const sel = getSelection();
    const rg = document.createRange();
    rg.selectNodeContents(box); rg.collapse(false);
    sel.removeAllRanges(); sel.addRange(rg);
    let ok = false;
    try { ok = document.execCommand("insertText", false, text); } catch (e) { ok = false; }
    if (!ok) {
      try {
        const dt = new DataTransfer(); dt.setData("text/plain", text);
        box.dispatchEvent(new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true }));
        ok = true;
      } catch (e) { ok = false; }
    }
    if (!ok) { $("err").textContent = "Không chèn được, dùng Sao chép rồi dán (Ctrl/Cmd + V)."; return false; }
    send("log", { action: "insert", kind, chars: text.length, where: location.pathname.slice(0, 120) });
    return true;
  }
  $("ins2").addEventListener("click", () => { if (insert($("out").value)) { $("note").style.display = "block"; } });
  $("copy").addEventListener("click", async () => {
    try { await navigator.clipboard.writeText($("out").value); $("note").textContent = "Đã sao chép. Dán vào ô rồi tự bấm Gửi / Đăng."; $("note").style.display = "block"; send("log", { action: "copy", kind, chars: $("out").value.length }); }
    catch (e) { $("out").select(); }
  });

  // ---------------------------------------------------------------- bài mẫu
  function esc(s) { return String(s || "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }
  let posts = [];
  async function loadLib() {
    const r = await send("posts");
    if (!r.ok) { $("lib").innerHTML = '<div class="err">' + esc(r.error || "Không tải được") + "</div>"; return; }
    posts = r.posts || [];
    $("lib").innerHTML = posts.length ? posts.map((p, i) => '<div class="it"><b>' + esc(p.title) + "</b><p>" + esc(p.text) + '</p><div class="row"><button class="btn pri" data-pi="' + i + '">Chèn vào ô</button><button class="btn" data-pr="' + i + '">Nhờ bot viết lại</button></div></div>').join("")
      : '<div class="m">Chưa có bài mẫu. Thêm trong Star &gt; Nick Facebook &gt; Bài mẫu.</div>';
  }
  $("lib").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    const i = b.getAttribute("data-pi"), j = b.getAttribute("data-pr");
    if (i != null) { kind = "post"; if (insert(posts[+i].text)) { b.textContent = "Đã chèn ✓"; } }
    if (j != null) {
      const g = groupName();
      setTab("post"); resetOut();
      $("ctx").value = posts[+j].text;
      $("ins").value = g ? "viết lại cho hợp thành viên nhóm " + g : "";
      ask("rewrite", posts[+j].text, $("ins").value);
    }
  });
})();
