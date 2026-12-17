// Star - Trợ lý nick Facebook: nói chuyện với Star thay cho trang Facebook (khoá của nick không bao giờ vào trang).
importScripts("config.js");

const BASE = (self.STAR_BASE || "https://star.slink.vn").replace(/\/+$/, "");
const API = BASE + "/ext/star-fbnick/x/";

async function token() {
  const d = await chrome.storage.local.get("token");
  return d.token || "";
}

async function call(path, body) {
  const tok = await token();
  if (!tok && path !== "pair") return { ok: false, error: "Tiện ích chưa ghép với Star. Bấm biểu tượng Star trên thanh Chrome để nhập mã ghép.", auth_required: true };
  const opt = { method: body ? "POST" : "GET", headers: {}, credentials: "omit", cache: "no-store" };
  if (tok) opt.headers.Authorization = "Bearer " + tok;
  if (body) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  let r;
  try {
    r = await fetch(API + path, opt);
  } catch (e) {
    return { ok: false, error: "Không kết nối được Star (" + BASE + "). Kiểm tra mạng." };
  }
  let d;
  try { d = await r.json(); } catch (e) { d = { ok: false, error: "Star trả lỗi " + r.status }; }
  if (r.status === 401 && d.auth_required && path !== "pair") {
    await chrome.storage.local.remove(["token", "nick"]);
  }
  if (d.ok && d.nick) await chrome.storage.local.set({ nick: d.nick });
  return d;
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (!msg || msg.type !== "star") return false;
  const allowed = ["me", "suggest", "posts", "log", "pair"];
  if (!allowed.includes(msg.path)) { reply({ ok: false, error: "bad path" }); return false; }
  // Ghép chỉ từ cửa sổ của tiện ích (popup), không từ trang Facebook.
  if (msg.path === "pair" && sender.tab) { reply({ ok: false, error: "not allowed" }); return false; }
  (async () => {
    const d = await call(msg.path, msg.body || null);
    if (msg.path === "pair" && d.ok && d.token) {
      await chrome.storage.local.set({ token: d.token, nick: d.nick });
      delete d.token;
    }
    reply(d);
  })();
  return true;
});
