(function () {
  const $ = (id) => document.getElementById(id);
  function send(path, body) {
    return new Promise((res) => chrome.runtime.sendMessage({ type: "star", path, body }, (d) => res(d || { ok: false, error: "Không gọi được tiện ích" })));
  }
  function showPair(msg) {
    $("pair").style.display = "block"; $("info").style.display = "none";
    $("err").textContent = msg || ""; $("code").focus();
  }
  function showInfo(n) {
    $("pair").style.display = "none"; $("info").style.display = "block";
    $("nName").textContent = n.name || "";
    $("nBot").textContent = n.bot_name || "(chưa gắn bot)";
    $("nState").innerHTML = n.bot_ready ? '<span class="ok">sẵn sàng</span>' : '<span class="no">chưa sẵn sàng</span>';
    $("nProb").textContent = n.bot_ready ? "" : (n.bot_problem || "Chủ cần gắn bot cho nick này trong Star.");
  }
  chrome.storage.local.get(["token", "nick", "hidden"], async (d) => {
    $("show").checked = !d.hidden;
    if (!d.token) return showPair();
    if (d.nick) showInfo(d.nick);
    const r = await send("me");
    if (r.ok) showInfo(r.nick); else if (r.auth_required) showPair(r.error); else if (!d.nick) showPair(r.error);
  });
  $("show").addEventListener("change", () => chrome.storage.local.set({ hidden: !$("show").checked }));
  $("re").addEventListener("click", () => showPair());
  $("code").addEventListener("keydown", (e) => { if (e.key === "Enter") $("go").click(); });
  $("go").addEventListener("click", async () => {
    const code = $("code").value.trim();
    if (!code) return;
    $("go").disabled = true; $("err").textContent = "";
    const r = await send("pair", { code });
    $("go").disabled = false;
    if (r.ok) { $("code").value = ""; showInfo(r.nick); } else $("err").textContent = r.error || "Không ghép được";
  });
})();
