"use strict";

// 手机 / 平板远程操作页：只调用 /api/*，不依赖桌面端。
const $ = (sel) => document.querySelector(sel);

const state = {
  notices: [],
  showCleared: false,
  meta: { categories: {} },
  subjects: [],
  selected: new Set(),
  editingId: null,
  busy: false,
};

// ---------- 网络 ----------
function token() {
  try { return localStorage.getItem("dashboard_token") || ""; } catch (e) { return ""; }
}
function setToken(t) {
  try {
    if (t) localStorage.setItem("dashboard_token", t);
    else localStorage.removeItem("dashboard_token");
  } catch (e) {}
}

function showLogin() {
  $("#login-sheet").hidden = false;
}

async function api(path, options = {}) {
  const opts = { ...options };
  const headers = new Headers(opts.headers || {});
  const tk = token();
  if (tk && !headers.has("Authorization")) headers.set("Authorization", `Bearer ${tk}`);
  opts.headers = headers;
  const res = await fetch(path, opts);
  if (res.status === 401) {
    if (!path.startsWith("/api/auth/login")) showLogin();
    throw new Error("401 未登录");
  }
  if (!res.ok) {
    const err = await res.text().catch(() => "");
    throw new Error(`${res.status} ${err}`);
  }
  return res.json();
}
const post = (path, body) => api(path, {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body || {}),
});
const patch = (path, body) => api(path, {
  method: "PATCH",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body || {}),
});

function setStatus(text, isError) {
  const el = $("#statusbar");
  el.textContent = text || "";
  el.style.color = isError ? "#ff9a9a" : "";
}

// ---------- 加载 ----------
async function loadAll() {
  if (state.busy) return;
  const sheetOpen = !$("#add-sheet").hidden || !$("#edit-sheet").hidden || !$("#ai-sheet").hidden;
  if (sheetOpen && state.notices.length) return;  // 弹层打开时不打断
  try {
    const url = state.showCleared ? "/api/notices?state=cleared" : "/api/notices";
    const [notices, meta, subjects] = await Promise.all([
      api(url),
      api("/api/meta"),
      api("/api/subjects"),
    ]);
    state.notices = notices;
    state.meta = meta;
    state.subjects = subjects;
    // 已选但已不存在的通知要清理
    const ids = new Set(notices.map((n) => n.id));
    for (const id of [...state.selected]) if (!ids.has(id)) state.selected.delete(id);
    render();
    setStatus(`${notices.length} 条通知 · ${new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}`);
  } catch (e) {
    setStatus("加载失败：" + e.message, true);
  }
}

// ---------- 渲染 ----------
function esc(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}
function catColor(cat) {
  return (state.meta.categories || {})[cat] || "#8a94a6";
}
function sortNotices(list) {
  return [...list].sort((a, b) => {
    const pa = a.pinned ? 1 : 0, pb = b.pinned ? 1 : 0;
    if (pa !== pb) return pb - pa;
    const sa = a.sort_order ?? -(new Date(a.received_at || 0).getTime() / 1000);
    const sb = b.sort_order ?? -(new Date(b.received_at || 0).getTime() / 1000);
    return sa - sb;
  });
}
function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getMonth() + 1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function cardHtml(n) {
  const color = catColor(n.category);
  const sel = state.selected.has(n.id);
  const badges = [
    `<span class="badge" style="background:${esc(color)}">${esc(n.category)}</span>`,
    n.subject_name ? `<span class="badge subj">${esc(n.subject_name)}</span>` : "",
    n.pinned ? `<span class="badge pin">置顶</span>` : "",
    n.merged_group ? `<span class="badge merged">AI 合并组</span>` : "",
  ].join("");

  const files = (n.attachments || []).map((a) =>
    `<a href="/api/attachments/${a.id}/file" target="_blank" rel="noopener">📎 ${esc(a.file_name || "文件")}</a>`
  ).join("");

  const acts = [];
  acts.push(`<button class="tbtn sm" data-act="toggle" data-id="${n.id}">主屏原文</button>`);
  acts.push(`<button class="tbtn sm" data-act="popup" data-id="${n.id}">单开窗口</button>`);
  if (n.read_state === "unread") {
    acts.push(`<button class="tbtn sm good" data-act="confirm" data-id="${n.id}">收到</button>`);
    acts.push(`<button class="tbtn sm" data-act="confirm-reply" data-id="${n.id}">收到并回复</button>`);
  }
  if (n.read_state === "cleared") {
    acts.push(`<button class="tbtn sm" data-act="restore" data-id="${n.id}">恢复</button>`);
  } else {
    acts.push(`<button class="tbtn sm" data-act="pin" data-id="${n.id}">${n.pinned ? "取消置顶" : "置顶"}</button>`);
    acts.push(`<button class="tbtn sm danger" data-act="clear" data-id="${n.id}">清除</button>`);
  }
  acts.push(`<button class="tbtn sm" data-act="edit" data-id="${n.id}">编辑</button>`);
  acts.push(`<button class="tbtn sm ${sel ? "primary" : ""}" data-act="select" data-id="${n.id}">${sel ? "已选择" : "选择合并"}</button>`);
  if (n.merged_group) {
    acts.push(`<button class="tbtn sm" data-act="split" data-id="${n.id}">拆分</button>`);
  }
  if (n.merge_count > 0) {
    acts.push(`<button class="tbtn sm" data-act="unmerge" data-id="${n.id}">撤销合并</button>`);
  }

  return `<article class="card ${n.read_state === "unread" ? "unread" : ""} ${n.pinned ? "pinned" : ""} ${n.read_state === "cleared" ? "cleared" : ""} ${sel ? "selected" : ""}" style="--cat:${esc(color)}" data-id="${n.id}">
    <div class="card-head">
      ${badges}
      <span class="card-time">${esc(fmtTime(n.received_at))}</span>
    </div>
    <div class="summary">${esc(n.summary || n.original_text || "（无内容）")}</div>
    ${files ? `<div class="files">${files}</div>` : ""}
    <div class="actions">${acts.join("")}</div>
  </article>`;
}

function render() {
  const list = $("#list");
  const sorted = sortNotices(state.notices);
  list.innerHTML = sorted.length
    ? sorted.map(cardHtml).join("")
    : `<div class="empty">${state.showCleared ? "没有已清除的通知" : "还没有通知"}</div>`;

  const bar = $("#merge-bar");
  bar.hidden = state.selected.size === 0;
  if (!bar.hidden) $("#merge-info").textContent = `已选 ${state.selected.size} 条`;
  $("#merge-run").disabled = state.selected.size < 2;
  $("#btn-cleared").textContent = state.showCleared ? "返回看板" : "已清除";
}

// ---------- 操作 ----------
async function act(id, name) {
  const n = state.notices.find((x) => x.id === id);
  if (!n) return;

  // 只操作桌面主屏，不改数据，也不刷新本地列表
  if (name === "toggle") {
    try {
      await post("/api/ui/show-original", { notice_id: id, show: null });
      setStatus("已切换主屏原文显示");
    } catch (e) { alert("操作失败：" + e.message); }
    return;
  }
  if (name === "popup") {
    try {
      const r = await post(`/api/notices/${id}/popup`);
      setStatus(r && r.mode === "window" ? "已在主屏打开独立窗口" : "主屏已打开详情浮层");
    } catch (e) { alert("操作失败：" + e.message); }
    return;
  }

  try {
    if (name === "select") {
      if (state.selected.has(id)) state.selected.delete(id);
      else state.selected.add(id);
      render();
      return;
    }
    state.busy = true;
    if (name === "confirm") {
      await patch(`/api/notices/${id}`, { read_state: "confirmed" });
    } else if (name === "confirm-reply") {
      await patch(`/api/notices/${id}`, { read_state: "confirmed", auto_reply: true });
    } else if (name === "clear") {
      await patch(`/api/notices/${id}`, { read_state: "cleared" });
    } else if (name === "restore") {
      await patch(`/api/notices/${id}`, { read_state: "confirmed" });
    } else if (name === "pin") {
      await patch(`/api/notices/${id}`, { pinned: !n.pinned });
    } else if (name === "edit") {
      openEditor(n);
      state.busy = false;
      return;
    } else if (name === "split") {
      const r = await post(`/api/notices/${id}/split-group`);
      if (r.count === 0) alert(r.note || "未拆分");
      else if (r.count === 1) alert("AI 未能拆出多条，已保留为一条");
    } else if (name === "unmerge") {
      await post(`/api/notices/${id}/unmerge`);
    }
    state.selected.delete(id);
  } catch (e) {
    alert("操作失败：" + e.message);
  } finally {
    state.busy = false;
    await loadAll();
  }
}

async function mergeSelected() {
  const ids = [...state.selected];
  if (ids.length < 2) return;
  const target = ids[0];
  if (!confirm(`把其余 ${ids.length - 1} 条合并进第一条？合并后可用「撤销合并」还原。`)) return;
  try {
    state.busy = true;
    for (const sid of ids.slice(1)) {
      await post(`/api/notices/${sid}/merge-into/${target}`);
    }
    state.selected.clear();
    setStatus("已合并");
  } catch (e) {
    alert("合并失败：" + e.message);
  } finally {
    state.busy = false;
    await loadAll();
  }
}

// ---------- 编辑 ----------
function openEditor(n) {
  state.editingId = n.id;
  $("#ed-summary").value = n.summary || "";
  $("#ed-original").value = n.original_text || "";
  const cats = Object.keys(state.meta.categories || {});
  $("#ed-category").innerHTML = cats
    .map((c) => `<option value="${esc(c)}"${c === n.category ? " selected" : ""}>${esc(c)}</option>`)
    .join("");
  $("#ed-subject").innerHTML = `<option value="">（无学科）</option>` + state.subjects
    .map((s) => `<option value="${s.id}"${s.id === n.subject_id ? " selected" : ""}>${esc(s.name)}</option>`)
    .join("");
  $("#edit-sheet").hidden = false;
}

async function saveEditor() {
  const id = state.editingId;
  if (!id) return;
  const body = {
    summary: $("#ed-summary").value,
    original_text: $("#ed-original").value,
    category: $("#ed-category").value,
  };
  const sid = $("#ed-subject").value;
  if (sid) body.subject_id = Number(sid);  // 空值不提交（后端 null 视为“不修改”）
  try {
    state.busy = true;
    await patch(`/api/notices/${id}`, body);
    $("#edit-sheet").hidden = true;
    setStatus("已保存");
  } catch (e) {
    alert("保存失败：" + e.message);
  } finally {
    state.busy = false;
    await loadAll();
  }
}

async function addNotice() {
  const text = $("#add-text").value.trim();
  if (!text) return;
  try {
    state.busy = true;
    await post("/api/notices", { text });
    $("#add-text").value = "";
    $("#add-sheet").hidden = true;
    setStatus("已添加");
  } catch (e) {
    alert("添加失败：" + e.message);
  } finally {
    state.busy = false;
    await loadAll();
  }
}

// ---------- AI 指令 ----------
const AI_SESSION_KEY = "ai_session";
function aiSessionId() {
  try { return localStorage.getItem(AI_SESSION_KEY) || ""; } catch (e) { return ""; }
}
function setAiSessionId(id) {
  try {
    if (id) localStorage.setItem(AI_SESSION_KEY, id);
    else localStorage.removeItem(AI_SESSION_KEY);
  } catch (e) {}
}
function newAISession() {
  setAiSessionId("");
  $("#ai-text").value = "";
  const box = $("#ai-result");
  box.hidden = true;
  box.textContent = "";
  $("#ai-text").focus();
}

async function runAI() {
  const text = $("#ai-text").value.trim();
  if (!text) return;
  const btn = $("#ai-run");
  const box = $("#ai-result");
  btn.disabled = true;
  box.hidden = false;
  box.textContent = "思考中…";
  try {
    const r = await post("/api/ai/command", { text, session_id: aiSessionId() || null });
    if (r.session_id) setAiSessionId(r.session_id);
    const actions = (r.actions || []).map((a) => `· ${a}`).join("\n");
    box.textContent = (r.reply || "已完成") + (actions ? "\n\n" + actions : "");
    if (r.ok !== false) await loadAll();
  } catch (e) {
    box.textContent = "执行失败：" + e.message;
  } finally {
    btn.disabled = false;
  }
}

// ---------- 登录 ----------
async function submitLogin() {
  try {
    const r = await post("/api/auth/login", {
      username: $("#login-user").value.trim(),
      password: $("#login-pass").value,
    });
    setToken(r.token || "");
    $("#login-sheet").hidden = true;
    await loadAll();
  } catch (e) {
    $("#login-error").textContent = "登录失败：" + e.message;
  }
}

async function checkAuth() {
  try {
    const s = await api("/api/auth/status");
    if (s.enabled && !s.authenticated) showLogin();
  } catch (e) { /* 忽略 */ }
}

// ---------- 绑定 ----------
function bind() {
  $("#list").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-act]");
    if (!btn) return;
    act(Number(btn.dataset.id), btn.dataset.act);
  });

  $("#btn-refresh").addEventListener("click", loadAll);
  $("#btn-cleared").addEventListener("click", async () => {
    state.showCleared = !state.showCleared;
    state.selected.clear();
    await loadAll();
  });
  $("#btn-add").addEventListener("click", () => { $("#add-text").value = ""; $("#add-sheet").hidden = false; });
  $("#add-cancel").addEventListener("click", () => { $("#add-sheet").hidden = true; });
  $("#add-save").addEventListener("click", addNotice);

  $("#ed-cancel").addEventListener("click", () => { $("#edit-sheet").hidden = true; });
  $("#ed-save").addEventListener("click", saveEditor);

  $("#merge-run").addEventListener("click", mergeSelected);
  $("#merge-cancel").addEventListener("click", () => { state.selected.clear(); render(); });

  $("#btn-ai").addEventListener("click", () => {
    $("#ai-result").hidden = true;
    $("#ai-result").textContent = "";
    $("#ai-sheet").hidden = false;
  });
  $("#ai-cancel").addEventListener("click", () => { $("#ai-sheet").hidden = true; });
  $("#ai-new").addEventListener("click", newAISession);
  $("#ai-run").addEventListener("click", runAI);

  $("#login-submit").addEventListener("click", submitLogin);
  $("#login-pass").addEventListener("keydown", (e) => { if (e.key === "Enter") submitLogin(); });

  // 点遮罩关闭弹层
  document.querySelectorAll(".sheet-wrap").forEach((wrap) => {
    wrap.addEventListener("click", (e) => {
      if (e.target === wrap && wrap.id !== "login-sheet") wrap.hidden = true;
    });
  });
}

async function init() {
  bind();
  await checkAuth();
  await loadAll();
  setInterval(loadAll, 5000);
}

init();
