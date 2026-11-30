/* star-brand.js - Star OS: hiện thương hiệu "Star OS" thay cho "Javis OS" trên toàn giao diện.
   Tệp riêng của bản fork (danglong9999/javis-os), không có ở repo gốc, nên không xung đột khi đồng bộ.
   Chỉ đổi CHỮ HIỂN THỊ (text, title, placeholder, aria-label, alt, tiêu đề tab); không đụng mã, đường dẫn,
   giá trị ô nhập, khối code hay nội dung người dùng tự gõ. */
(function () {
  "use strict";
  var NAME = (window.STAR_BRAND && window.STAR_BRAND.name) || "Star OS";
  var SHORT = (window.STAR_BRAND && window.STAR_BRAND.short) || "Star";
  var RE = /Javis OS|JAVIS OS|Javis|JAVIS/g;
  var MAP = { "Javis OS": NAME, "JAVIS OS": NAME.toUpperCase(), "Javis": SHORT, "JAVIS": SHORT.toUpperCase() };
  var ATTRS = ["title", "placeholder", "aria-label", "alt", "data-tip", "data-title"];
  // Không đổi chữ bên trong những vùng này: code, ô soạn thảo, và nội dung tin nhắn / tệp của người dùng.
  var SKIP = "script,style,pre,code,textarea,input,select,[contenteditable=''],[contenteditable='true']," +
             ".md-body .user,.msg-user,.user-msg,[data-role='user'],.cm-editor,.xterm,.term,[data-no-brand]";

  function swap(s) { return s.replace(RE, function (m) { return MAP[m]; }); }
  function skipped(el) {
    try { return !!(el && el.closest && el.closest(SKIP)); } catch (e) { return false; }
  }
  function fixText(node) {
    var v = node.nodeValue;
    if (v && RE.test(v) && !skipped(node.parentElement)) node.nodeValue = swap(v);
    RE.lastIndex = 0;
  }
  function fixEl(el) {
    if (skipped(el)) return;
    for (var i = 0; i < ATTRS.length; i++) {
      var a = el.getAttribute && el.getAttribute(ATTRS[i]);
      if (a && a.indexOf("avis") >= 0 || a && a.indexOf("AVIS") >= 0) {
        var n = swap(a);
        if (n !== a) el.setAttribute(ATTRS[i], n);
      }
    }
  }
  function walk(root) {
    if (!root) return;
    if (root.nodeType === 3) { fixText(root); return; }
    if (root.nodeType !== 1 && root.nodeType !== 9 && root.nodeType !== 11) return;
    if (root.nodeType === 1) { if (skipped(root)) return; fixEl(root); }
    var tw = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, null);
    var n;
    while ((n = tw.nextNode())) {
      if (n.nodeType === 3) fixText(n); else fixEl(n);
    }
  }
  function fixTitle() {
    if (document.title && /Javis|JAVIS/.test(document.title)) document.title = swap(document.title);
  }

  var pending = [];
  var scheduled = false;
  function flush() {
    scheduled = false;
    var list = pending; pending = [];
    for (var i = 0; i < list.length; i++) {
      var m = list[i];
      if (m.type === "characterData") fixText(m.target);
      else if (m.type === "attributes") fixEl(m.target);
      else for (var j = 0; j < m.addedNodes.length; j++) walk(m.addedNodes[j]);
    }
    fixTitle();
  }
  function start() {
    walk(document.body);
    fixTitle();
    new MutationObserver(function (muts) {
      for (var i = 0; i < muts.length; i++) pending.push(muts[i]);
      if (!scheduled) { scheduled = true; (window.requestAnimationFrame || setTimeout)(flush); }
    }).observe(document.documentElement, {
      childList: true, subtree: true, characterData: true,
      attributes: true, attributeFilter: ATTRS
    });
    var t = document.querySelector("title");
    if (t) new MutationObserver(fixTitle).observe(t, { childList: true, characterData: true, subtree: true });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
