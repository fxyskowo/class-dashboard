"use strict";

// ---------- 状态 ----------
const state = {
  meta: { categories: {}, read_state_colors: {} },
  subjects: [],
  notices: [],
  attachments: [],
  showOriginal: {},     // 记录哪些通知当前显示原文（持久化 toggle 状态）
  showImage: {},        // 记录哪些图片已展开缩略图（持久化 toggle 状态）
  showSideImgs: {},     // 看板侧栏：通知 id → 图片缩略图是否展开（默认折叠，避免进场批量加载旧图）
  showCleared: false,   // 是否显示已清除
  cleared: [],          // 已清除通知（按需加载，避免主列表卡顿）
  searchQuery: "",      // 当前搜索词（非空时列表显示搜索结果）
  searchResults: [],
  unlocked: false,      // 窗口是否解锁（默认锁定）
  identities: [],       // 发送账号身份 [{sender_id,name,role,subject}]
  senders: [],          // 已知发送账号 [{sender_id,sender_name}]
  boardMode: false,     // 是否处于全屏看板模式
  boardWindowed: false, // 看板窗口化（占工作区、露出任务栏）
  boardItems: [],       // 画布便签列表
  boardPan: { x: 0, y: 0 },  // 画布平移偏移（会话内，不持久化）
  boardOrig: {},        // 看板便签 id → 是否显示原文（独立于主列表 toggle）
  imgDims: {},          // 附件 id → {w,h} 图片原始像素尺寸（用于锁比例）
  dragging: false,      // 是否正在拖拽/缩放（暂停画布刷新）
  classisland: null,    // ClassIsland 当前时间点状态（专注模式/当前课程）
};

const $ = (sel) => document.querySelector(sel);
const pv = window.pywebview && window.pywebview.api;

// ---------- 工具 ----------
function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getMonth() + 1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
function catColor(category) { return state.meta.categories[category] || "#8a94a6"; }
function hexToRgba(hex, alpha) {
  const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || "").trim());
  if (!m) return `rgba(35,44,61,${alpha})`;
  const n = parseInt(m[1], 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${alpha})`;
}
function applyTheme(theme) {
  if (!theme) return;
  const root = document.documentElement.style;
  root.setProperty("--app-bg-top", theme.bg_top || "#1c2434");
  root.setProperty("--app-bg-bottom", theme.bg_bottom || "#0b0f16");
  root.setProperty("--panel", hexToRgba(theme.card_bg || "#232c3d", 0.85));
  root.setProperty("--text", theme.text || "#f2f4f7");
  root.setProperty("--text-dim", theme.text_dim || "#c3cbd6");
  root.setProperty("--accent", theme.accent || "#4d8bff");
  root.setProperty("--ui-scale", String(theme.font_scale || 1));
  const emphasis = theme.emphasis_bg || "#e5484d";
  const unread = theme.unread_bg || emphasis;
  const pinned = theme.pinned_bg || emphasis;
  root.setProperty("--unread-bg", hexToRgba(unread, 0.24));
  root.setProperty("--unread-border", hexToRgba(unread, 0.5));
  root.setProperty("--pinned-bg", hexToRgba(pinned, 0.32));
  root.setProperty("--pinned-border", hexToRgba(pinned, 0.78));
  root.setProperty("--summon-bg", hexToRgba(theme.summon_bg || "#8a5cf6", 0.26));
  root.setProperty("--zhxy-bg", hexToRgba(theme.zhxy_bg || "#7c5cff", 0.26));
}
function noticeSortKey(n) {
  if (n.sort_order !== null && n.sort_order !== undefined) return n.sort_order;
  return -(new Date(n.received_at || 0).getTime() / 1000);
}
function hasRealText(n) {
  const t = (n.original_text || "").trim();
  return !!t && !/^\[(群文件|图片|文件|图片\/文件消息)[^\]]*\]\s*.*$/.test(t);
}
function escapeHtml(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}
// 按 highlight_spans（字符偏移）高亮原文中的喊人片段
function highlightHtml(text, spans) {
  const s = String(text ?? "");
  if (!Array.isArray(spans) || !spans.length) return escapeHtml(s);
  const parts = [];
  let pos = 0;
  for (const span of spans) {
    if (!Array.isArray(span) || span.length < 2) continue;
    const start = Math.max(pos, Math.min(Number(span[0]), s.length));
    const end = Math.max(start, Math.min(Number(span[1]), s.length));
    if (!(end > start)) continue;
    if (start > pos) parts.push(escapeHtml(s.slice(pos, start)));
    parts.push(`<mark class="summon">${escapeHtml(s.slice(start, end))}</mark>`);
    pos = end;
  }
  if (pos < s.length) parts.push(escapeHtml(s.slice(pos)));
  return parts.join("");
}
// ---------- 登录（仅开启远程访问验证时生效） ----------
function authToken() {
  try { return localStorage.getItem("dashboard_token") || ""; } catch (e) { return ""; }
}
function setAuthToken(t) {
  try {
    if (t) localStorage.setItem("dashboard_token", t);
    else localStorage.removeItem("dashboard_token");
  } catch (e) {}
}
function showLogin() {
  const modal = $("#login-modal");
  if (!modal.hidden) return;
  $("#login-user").value = "";
  $("#login-pass").value = "";
  $("#login-error").textContent = "";
  modal.hidden = false;
  setTimeout(() => $("#login-user").focus(), 50);
}
async function submitLogin() {
  const body = { username: $("#login-user").value.trim(), password: $("#login-pass").value };
  try {
    const r = await api("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    setAuthToken(r.token || "");
    $("#login-modal").hidden = true;
    await loadAll();
  } catch (e) {
    $("#login-error").textContent = "登录失败：" + e.message;
  }
}
async function checkAuth() {
  try {
    const s = await api("/api/auth/status");
    if (s.enabled && !s.authenticated) showLogin();
  } catch (e) { /* 未启用验证或服务异常，忽略 */ }
}

async function api(path, options = {}) {
  const opts = { ...options };
  const headers = new Headers(opts.headers || {});
  const token = authToken();
  if (token && !headers.has("Authorization")) headers.set("Authorization", `Bearer ${token}`);
  opts.headers = headers;
  const res = await fetch(path, opts);
  if (res.status === 401) {
    if (!path.startsWith("/api/auth/login")) showLogin();
    const err = await res.text().catch(() => "");
    throw new Error(`401 ${err}`);
  }
  if (!res.ok) { const err = await res.text().catch(() => ""); throw new Error(`${res.status} ${err}`); }
  return res.json();
}

// ---------- 数据加载 ----------
async function loadAll() {
  try {
    const [notices, attachments, meta, subjects, classisland] = await Promise.all([
      api("/api/notices"),
      api("/api/attachments?unlinked_only=true"),
      api("/api/meta"),
      api("/api/subjects"),
      api("/api/classisland/status").catch(() => null),
    ]);
    state.notices = notices;
    state.attachments = attachments;
    state.meta = meta;
    state.subjects = subjects;
    state.classisland = classisland || null;
    const versionEl = $("#about-version");
    if (versionEl) versionEl.textContent = meta.version || "—";
    applyTheme(meta.theme);
    applyFocusBar();
    // 主列表默认不含已清除；仅在「已清除」视图打开时按需拉取
    if (state.showCleared) await loadCleared();
    render();
    if (state.boardMode && !state.dragging) renderBoardSidebar();
  } catch (e) { console.error("加载失败", e); }
}

async function loadCleared() {
  try { state.cleared = await api("/api/notices?state=cleared"); }
  catch (e) { console.error("加载已清除失败", e); }
}

// ---------- 搜索 ----------
let searchSeq = 0;

function setSearchStatus(text) {
  const el = $("#search-status");
  if (el) el.textContent = text;
}

async function runSearch() {
  const q = $("#search-input").value.trim();
  state.searchQuery = q;
  $("#btn-search").classList.toggle("active", !!q);
  if (!q) { state.searchResults = []; setSearchStatus(""); render(); return; }
  const seq = ++searchSeq;
  setSearchStatus("搜索中…");
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 30000);
  try {
    const res = await api(`/api/notices/search?q=${encodeURIComponent(q)}`, { signal: ctrl.signal });
    if (seq !== searchSeq) return;
    state.searchResults = res;
    setSearchStatus(res.length ? `找到 ${res.length} 条` : "无结果");
    if (res.length) closeSearchModal();  // 有结果时收起弹窗，直接看列表
  } catch (e) {
    if (seq !== searchSeq) return;
    state.searchResults = [];
    setSearchStatus(e.name === "AbortError" ? "搜索超时" : "搜索失败");
  } finally {
    clearTimeout(timer);
    if (seq === searchSeq) render();
  }
}

function clearSearch() {
  searchSeq++;
  state.searchQuery = "";
  state.searchResults = [];
  const input = $("#search-input");
  if (input) input.value = "";
  const btn = $("#btn-search");
  if (btn) btn.classList.remove("active");
  setSearchStatus("");
  render();
}

function openSearchModal() {
  const m = $("#search-modal");
  if (!m) return;
  m.hidden = false;
  const input = $("#search-input");
  if (input) setTimeout(() => input.focus(), 50);
}

function closeSearchModal() {
  const m = $("#search-modal");
  if (m) m.hidden = true;
}

// ---------- 渲染 ----------
function render() { if (!state.boardMode) renderBoard(); }

// 课堂专注模式：上课期间只展示与本课学科相关的通知。
// 非本课学科的通知（别的学科、智慧校园通知、班级公告、喊人通知、其他无学科通知）一律隐藏。
// 当前课程没有可识别学科（自习/周测/班会等）时不过滤，避免整块看板被清空。
function focusFiltered(list) {
  const cl = state.classisland;
  const active = cl && (cl.mute_active !== undefined ? !!cl.mute_active : !!cl.focus_active);
  if (!active) return list;
  const allowed = new Set(
    (cl.allowed_subjects || []).map((s) => String(s).trim()).filter(Boolean)
  );
  if (!allowed.size) return list;
  return list.filter((n) => {
    const name = (n.subject_name || "").trim();
    if (name && allowed.has(name)) return true;
    const ss = (n.sender_subject || "").trim();
    return !!ss && allowed.has(ss);
  });
}

function visibleNotices() {
  if (state.searchQuery.trim()) return state.searchResults;
  return focusFiltered(state.showCleared ? state.cleared : state.notices);
}

function groupBySubject(list) {
  const order = new Map(state.subjects.map((s, i) => [s.id, i]));
  const groups = new Map();
  for (const n of list) {
    const key = n.subject_id === null ? "unassigned" : n.subject_id;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(n);
  }
  const sorted = [...groups.entries()].sort((a, b) => {
    if (a[0] === "unassigned") return 1;
    if (b[0] === "unassigned") return -1;
    return (order.get(a[0]) ?? 999) - (order.get(b[0]) ?? 999);
  });
  return sorted.map(([key, arr]) => {
    arr.sort((x, y) => {
      const ur = (n) => (n.read_state === "unread" ? 0 : 1);
      return ur(x) - ur(y) || new Date(y.received_at) - new Date(x.received_at);
    });
    const subj = state.subjects.find((s) => s.id === key) || null;
    return { subject: subj, notices: arr };
  });
}

function renderBoard() {
  if (dragState) return;  // 拖拽中重建列表会拆掉被捕获的元素，等下一次轮询再渲染
  const board = $("#board");
  const list = visibleNotices();
  const searching = !!state.searchQuery.trim();
  const unlinked = searching ? [] : state.attachments.filter((a) => a.notice_id === null);

  let html = "";
  if (!state.showCleared && !searching && unlinked.length > 0) {
    html += `<div class="attach-row"><span style="font-size:13px;color:var(--text-dim);">未关联文件：</span>`;
    for (const a of unlinked) {
      html += `<span class="attach-chip" data-open="${a.id}" data-drag-att="${a.id}">${aicon("attach")} ${escapeHtml(a.file_name)}</span>
               <button class="mini-btn" data-link="${a.id}">关联</button>
               <button class="mini-btn danger" data-delete="${a.id}">清除</button>`;
    }
    html += `</div>`;
  }

  if (list.length === 0 && unlinked.length === 0) {
    const raw = state.showCleared ? state.cleared : state.notices;
    const focusHidden = !searching && (raw || []).length > 0;
    board.innerHTML = searching
      ? `<div class="empty-state">没有找到与「${escapeHtml(state.searchQuery.trim())}」相关的通知</div>`
      : focusHidden
        ? `<div class="empty-state">专注中：已隐藏与本课学科无关的通知</div>`
        : `<div class="empty-state">还没有通知，点底部「＋ 添加通知」粘贴一条吧</div>`;
    return;
  }

  // 置顶最上；其余按 sort_order 升序（默认 = 接收时间新→老），支持拖拽手动调整
  const sorted = [...list].sort(
    (a, b) => (isPinned(b) ? 1 : 0) - (isPinned(a) ? 1 : 0) || noticeSortKey(a) - noticeSortKey(b)
  );
  for (const n of sorted) html += cardHtml(n);
  board.innerHTML = html;

  board.querySelectorAll("[data-open]").forEach((el) => el.addEventListener("click", () => openAttachment(Number(el.dataset.open))));
  board.querySelectorAll("[data-link]").forEach((el) => el.addEventListener("click", () => openLinkModal(Number(el.dataset.link))));
  board.querySelectorAll("[data-delete]").forEach((el) => el.addEventListener("click", () => deleteAttachment(Number(el.dataset.delete))));
  board.querySelectorAll("[data-detach]").forEach((el) => el.addEventListener("click", () => detachFile(Number(el.dataset.detach))));
  board.querySelectorAll("[data-img-toggle]").forEach((el) => el.addEventListener("click", () => {
    const id = Number(el.dataset.imgToggle);
    state.showImage[id] = !state.showImage[id];
    const item = el.closest(".img-item");
    if (item) {
      const thumb = item.querySelector(".img-thumb");
      if (thumb) thumb.hidden = !state.showImage[id];
    }
  }));
  board.querySelectorAll("[data-img-open]").forEach((el) => el.addEventListener("dblclick", () => openAttachment(Number(el.dataset.imgOpen))));
  board.querySelectorAll("[data-confirm]").forEach((el) => el.addEventListener("click", () => {
    delete state.showOriginal[Number(el.dataset.confirm)];
    patchNotice(Number(el.dataset.confirm), { read_state: "confirmed" });
  }));
  board.querySelectorAll("[data-confirm-reply]").forEach((el) => el.addEventListener("click", () => {
    const id = Number(el.dataset.confirmReply);
    delete state.showOriginal[id];
    patchNotice(id, { read_state: "confirmed", auto_reply: true });
  }));
  board.querySelectorAll("[data-pin]").forEach((el) => el.addEventListener("click", () => {
    const id = Number(el.dataset.pin);
    const n = state.notices.find((x) => x.id === id);
    patchNotice(id, { pinned: !(n && n.pinned) });
  }));
  board.querySelectorAll("[data-clear]").forEach((el) => el.addEventListener("click", () => patchNotice(Number(el.dataset.clear), { read_state: "cleared" })));
  board.querySelectorAll("[data-restore]").forEach((el) => el.addEventListener("click", () => patchNotice(Number(el.dataset.restore), { read_state: "confirmed" })));
  board.querySelectorAll("[data-view]").forEach((el) => el.addEventListener("click", () => toggleOriginal(Number(el.dataset.view))));
  board.querySelectorAll("[data-edit]").forEach((el) => el.addEventListener("click", () => openEdit(Number(el.dataset.edit))));
  board.querySelectorAll("[data-detail]").forEach((el) => el.addEventListener("click", () => openDetailWindow(Number(el.dataset.detail))));
  board.querySelectorAll("[data-unmerge]").forEach((el) => el.addEventListener("click", () => unmergeNotice(Number(el.dataset.unmerge))));
  board.querySelectorAll("[data-split]").forEach((el) => el.addEventListener("click", () => splitGroup(Number(el.dataset.split))));
  board.querySelectorAll("[data-popup]").forEach((el) => el.addEventListener("click", () => openDetailWindow(Number(el.dataset.popup))));
  bindDragMount(board);
}

// ---------- 拖拽（Pointer Events：鼠标与手指共用） ----------
let dragState = null;            // { kind, id, sourceEl, pointerId, active, current, ghost }
let suppressClickUntil = 0;      // 拖拽结束后的误触点击抑制截止时间
const DRAG_START_PX = 8;         // 移动超过该距离才开始拖
const DRAG_LONG_PRESS_MS = 450;  // 触摸长按该时长才开始拖（附件 chip）

function findNoticeById(id) {
  return state.notices.find((x) => x.id === id)
    || state.searchResults.find((x) => x.id === id)
    || state.cleared.find((x) => x.id === id)
    || null;
}

function dragGhostLabel(kind, id) {
  if (kind === "att") {
    const a = state.attachments.find((x) => x.id === id);
    return `${aicon("attach")} ${escapeHtml(a ? a.file_name : "文件")}`;
  }
  const n = findNoticeById(id);
  const text = n ? ((n.summary || n.original_text || "").trim().slice(0, 24) || `通知 #${id}`) : `通知 #${id}`;
  return (kind === "sort" ? "≡ " : "⠿ ") + escapeHtml(text);
}

function beginDrag(kind, id, sourceEl, ev) {
  const ghost = document.createElement("div");
  ghost.className = "drag-ghost";
  ghost.innerHTML = dragGhostLabel(kind, id);
  ghost.hidden = true;
  document.body.appendChild(ghost);
  dragState = { kind, id, sourceEl, pointerId: ev.pointerId, active: false, current: null, ghost };
  try { sourceEl.setPointerCapture(ev.pointerId); } catch (e) {}
}

function activateDrag(x, y) {
  if (!dragState || dragState.active) return;
  dragState.active = true;
  dragState.sourceEl.classList.add("dragging");
  document.body.classList.add("dragging-active");
  if (dragState.ghost) {
    dragState.ghost.hidden = false;
    dragState.ghost.style.left = x + "px";
    dragState.ghost.style.top = y + "px";
  }
}

function moveGhost(x, y) {
  if (!dragState || !dragState.ghost) return;
  dragState.ghost.style.left = x + "px";
  dragState.ghost.style.top = y + "px";
}

function hoverCard(card) {
  if (!dragState || dragState.current === card) return;
  if (dragState.current) dragState.current.classList.remove("drag-over");
  dragState.current = card;
  if (card) card.classList.add("drag-over");
}

async function finishDrag(drop) {
  const st = dragState;
  if (!st) return;
  dragState = null;
  try { st.sourceEl.releasePointerCapture(st.pointerId); } catch (e) {}
  st.sourceEl.classList.remove("dragging");
  document.body.classList.remove("dragging-active");
  if (st.ghost) st.ghost.remove();
  const card = st.current;
  if (card) card.classList.remove("drag-over");
  if (!drop || !st.active || !card) return;
  const targetId = Number(card.dataset.id);
  if (!targetId || targetId === st.id) return;
  try {
    if (st.kind === "sort") {
      await reorderNotice(st.id, targetId);
    } else if (st.kind === "notice") {
      await api(`/api/notices/${st.id}/merge-into/${targetId}`, { method: "POST" });
      await loadAll();
    } else {
      await api(`/api/attachments/${st.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ notice_id: targetId }),
      });
      await loadAll();
    }
  } catch (e) {
    const label = st.kind === "sort" ? "排序" : st.kind === "notice" ? "合并" : "挂载";
    alert(label + "失败：" + e.message);
  }
}

function bindDragMount(board) {
  board.querySelectorAll("[data-drag-att], [data-drag-notice], [data-sort-notice]").forEach((el) => {
    const kind = el.hasAttribute("data-drag-att") ? "att"
      : el.hasAttribute("data-drag-notice") ? "notice" : "sort";
    const id = Number(el.dataset.dragAtt || el.dataset.dragNotice || el.dataset.sortNotice);
    // 附件 chip 同时是点击目标：需要区分「拖拽」与「点开文件」
    const needsDisambiguation = kind === "att";
    let pending = null;

    const clearPending = () => {
      if (pending && pending.timer) clearTimeout(pending.timer);
      pending = null;
    };

    el.addEventListener("pointerdown", (e) => {
      if (e.pointerType === "mouse" && e.button !== 0) return;
      if (dragState) return;
      beginDrag(kind, id, el, e);
      pending = { startX: e.clientX, startY: e.clientY, pointerId: e.pointerId, timer: null };
      if (needsDisambiguation) {
        pending.timer = setTimeout(() => {
          if (dragState && !dragState.active) activateDrag(e.clientX, e.clientY);
        }, DRAG_LONG_PRESS_MS);
      }
    });

    el.addEventListener("pointermove", (e) => {
      if (!dragState || dragState.pointerId !== e.pointerId || !pending) return;
      if (!dragState.active) {
        const dx = e.clientX - pending.startX;
        const dy = e.clientY - pending.startY;
        if (Math.hypot(dx, dy) < DRAG_START_PX) return;
        if (pending.timer) { clearTimeout(pending.timer); pending.timer = null; }
        activateDrag(e.clientX, e.clientY);
      }
      moveGhost(e.clientX, e.clientY);
      const hit = document.elementFromPoint(e.clientX, e.clientY);
      const card = hit ? hit.closest(".card[data-id]") : null;
      hoverCard(card);
      if (dragState.active) e.preventDefault();
    });

    const end = (e, drop) => {
      if (!dragState || dragState.pointerId !== e.pointerId || !pending) return;
      clearPending();
      // 只有真正进入拖拽才吞掉随后的 click，普通轻点附件仍要能打开文件
      if (dragState.active) suppressClickUntil = performance.now() + 400;
      finishDrag(drop);
    };

    el.addEventListener("pointerup", (e) => end(e, true));
    el.addEventListener("pointercancel", (e) => end(e, false));
    el.addEventListener("lostpointercapture", (e) => {
      if (!dragState || dragState.pointerId !== e.pointerId) return;
      clearPending();
      finishDrag(false);
    });
  });
}

async function reorderNotice(srcId, targetId) {
  // 主列表当前顺序（置顶在前，其余按 sort_order）
  const visible = state.notices.filter((n) => n.read_state !== "cleared");
  visible.sort(
    (a, b) => (isPinned(b) ? 1 : 0) - (isPinned(a) ? 1 : 0) || noticeSortKey(a) - noticeSortKey(b)
  );
  const srcIdx = visible.findIndex((n) => n.id === srcId);
  if (srcIdx < 0) return;
  const [moved] = visible.splice(srcIdx, 1);
  const tIdx = visible.findIndex((n) => n.id === targetId);
  if (tIdx < 0) return;
  visible.splice(tIdx, 0, moved);
  // 取新位置前后邻居的中点作为排序键；新消息仍按时间插入到正确相对位置
  const prev = visible[tIdx - 1];
  const next = visible[tIdx + 1];
  let val;
  if (prev && next) val = (noticeSortKey(prev) + noticeSortKey(next)) / 2;
  else if (next) val = noticeSortKey(next) - 1;
  else if (prev) val = noticeSortKey(prev) + 1;
  else return;
  await patchNotice(srcId, { sort_order: val });
}

function fileItemHtml(a) {
  const link = `<span class="file-link" data-open="${a.id}" data-drag-att="${a.id}">${aicon("attach")} ${escapeHtml(a.file_name)}</span>`;
  return `<span class="file-item">${link}</span>`;
}

const IMAGE_EXT = new Set(["jpg", "jpeg", "png", "gif", "webp", "bmp"]);
function isImage(a) {
  if (a.mime && a.mime.startsWith("image/")) return true;
  return IMAGE_EXT.has((a.file_type || "").toLowerCase());
}

function imageItemHtml(a) {
  const expanded = !!state.showImage[a.id];
  return `
    <div class="img-item">
      <button class="mini-btn img-toggle" data-img-toggle="${a.id}" data-drag-att="${a.id}">${aicon("image")} 图片</button>
      <div class="img-thumb" ${expanded ? "" : "hidden"}>
        <img src="/api/attachments/${a.id}/file" loading="lazy" decoding="async" data-img-open="${a.id}" data-drag-att="${a.id}" draggable="false" title="拖拽到通知可挂载，双击打开原图" alt="${escapeHtml(a.file_name || '图片')}" />
      </div>
    </div>`;
}

function attachmentsHtml(list) {
  if (!list || !list.length) return "";
  const imgs = list.filter(isImage);
  const files = list.filter((a) => !isImage(a));
  let html = "";
  if (imgs.length) html += imgs.map(imageItemHtml).join("");
  if (files.length) html += files.map(fileItemHtml).join("");
  return html;
}

// 已清除的通知一律不按置顶处理（历史置顶数据也不再生效）
function isPinned(n) {
  return !!n.pinned && n.read_state !== "cleared";
}

// 卡片小图标按钮（置顶 / 清除 / 原文 / 编辑）
const ICONS = {
  pin: "M16 12V4h1V2H7v2h1v8l-2 2v2h5.2v6h1.6v-6H18v-2l-2-2h-2z",
  trash: "M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z",
  doc: "M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V5c0-1.1-.9-2-2-2zm-5 14H7v-2h7v2zm3-4H7v-2h10v2zm0-4H7V7h10v2z",
  edit: "M3 17.25V21h3.75L17.81 9.94l-3.75-3.75L3 17.25zM20.71 7.04a1 1 0 0 0 0-1.41l-2.34-2.34a1 1 0 0 0-1.41 0l-1.83 1.83 3.75 3.75 1.83-1.83z",
  unmerge: "M12.5 8c-2.65 0-5.05.99-6.9 2.6L2 7v9h9l-3.62-3.62c1.39-1.16 3.16-1.88 5.12-1.88 3.54 0 6.55 2.31 7.6 5.5l2.37-.78C21.08 11.03 17.15 8 12.5 8z",
  split: "M14 4l2.29 2.29-2.88 2.88 1.42 1.42 2.88-2.88L20 10V4zm-4 0H4v6l2.29-2.29 4.71 4.7V20h2v-8.41l-5.29-5.3z",
  popout: "M19 19H5V5h7V3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7h-2v7zM14 3v2h3.59l-9.83 9.83 1.41 1.41L19 6.41V10h2V3h-7z",
  style: "M12 3a9 9 0 0 0 0 18c.83 0 1.5-.67 1.5-1.5 0-.39-.15-.74-.39-1.01-.23-.26-.38-.61-.38-.99 0-.83.67-1.5 1.5-1.5H16a5 5 0 0 0 5-5c0-4.42-4.03-8-9-8zm-5.5 9a1.5 1.5 0 1 1 0-3 1.5 1.5 0 0 1 0 3zm3-4a1.5 1.5 0 1 1 0-3 1.5 1.5 0 0 1 0 3zm5 0a1.5 1.5 0 1 1 0-3 1.5 1.5 0 0 1 0 3zm3 4a1.5 1.5 0 1 1 0-3 1.5 1.5 0 0 1 0 3z",
  crop: "M17 15h2V7c0-1.1-.9-2-2-2H9v2h8v8zM7 17V1H5v4H1v2h4v10c0 1.1.9 2 2 2h10v4h2v-4h4v-2H7z",
  link: "M3.9 12c0-1.71 1.39-3.1 3.1-3.1h4V7H7a5 5 0 0 0 0 10h4v-1.9H7c-1.71 0-3.1-1.39-3.1-3.1zM8 13h8v-2H8v2zm9-6h-4v1.9h4c1.71 0 3.1 1.39 3.1 3.1s-1.39 3.1-3.1 3.1h-4V17h4a5 5 0 0 0 0-10z",
  attach: "M16.5 6v11.5c0 2.21-1.79 4-4 4s-4-1.79-4-4V5c0-1.38 1.12-2.5 2.5-2.5s2.5 1.12 2.5 2.5v10.5c0 .55-.45 1-1 1s-1-.45-1-1V6H10v9.5c0 1.38 1.12 2.5 2.5 2.5s2.5-1.12 2.5-2.5V5c0-2.21-1.79-4-4-4S7 2.79 7 5v12.5c0 3.04 2.46 5.5 5.5 5.5s5.5-2.46 5.5-5.5V6h-1.5z",
  image: "M21 19V5c0-1.1-.9-2-2-2H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2zM8.5 13.5l2.5 3.01L14.5 12l4.5 6H5l3.5-4.5z",
  expand: "M21 11V3h-8l3.29 3.29-10 10L3 13v8h8l-3.29-3.29 10-10z",
  collapse: "M22 3.41 16.71 8.7 20 12h-8V4l3.29 3.29L20.59 2 22 3.41zM3.41 22l5.29-5.29L12 20v-8H4l3.29 3.29L2 20.59 3.41 22z",
  check: "M9 16.17 4.83 12l-1.42 1.41L9 19 21 7l-1.41-1.41z",
  reply: "M10 9V5l-7 7 7 7v-4.1c5 0 8.5 1.6 11 5.1-1-5-4-10-11-11z",
};

// 附件图标（回形针 / 图片）：随字号缩放，不改变原有图标占位尺寸
function aicon(kind) {
  const d = ICONS[kind === "image" ? "image" : "attach"];
  return `<svg class="aicon" viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="${d}"/></svg>`;
}

function iconBtn(attr, id, icon, title, extra = "") {
  return `<button class="icon-btn${extra}" data-${attr}="${id}" title="${title}">` +
    `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="${ICONS[icon]}"/></svg></button>`;
}

function miniBtnIcon(name) {
  return `<svg class="mini-btn-ico" viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="${ICONS[name]}"/></svg>`;
}

function confirmButtonsHtml(n) {
  if (n.read_state !== "unread" && !n.modified) return "";
  // 智慧校园无回复通道，只保留下方「收到」；群消息未 @ 时也不提供「回复」按钮
  const canReply = n.source !== "zhxy" && (n.source !== "qq" || !n.group_id || n.mentioned);
  const reply = canReply
    ? `<button class="mini-btn confirm-reply" data-confirm-reply="${n.id}">${miniBtnIcon("reply")}收到并回复</button>`
    : "";
  return `<button class="mini-btn confirm" data-confirm="${n.id}">${miniBtnIcon("check")}收到</button>${reply}`;
}

function fileNoticeCardHtml(n) {
  const color = n.subject_color || catColor(n.category);
  const cls = [
    n.read_state === "unread" ? "unread" : n.read_state === "cleared" ? "cleared" : "",
    isPinned(n) ? "pinned" : "",
    n.category === "喊人通知" ? "summon" : "",
    n.source === "zhxy" ? "zhxy" : "",
  ].filter(Boolean).join(" ");
  const attsHtml = attachmentsHtml(n.attachments || []);
  const subjWatermark = n.subject_name && n.subject_name !== "未分类"
    ? `<span class="card-wm subj" style="color:${n.subject_color || color}">${escapeHtml(n.subject_name)}</span>`
    : "";
  let more = "";
  more += iconBtn("popup", n.id, "popout", "在独立窗口打开");
  if (n.merge_count > 0) more += iconBtn("unmerge", n.id, "unmerge", "撤销合并");
  if (n.merged_group) more += iconBtn("split", n.id, "split", "拆分 AI 合并组");
  more += iconBtn("pin", n.id, "pin", isPinned(n) ? "取消置顶" : "置顶提醒", isPinned(n) ? " active" : "");
  if (n.read_state === "unread" || n.read_state === "confirmed") more += iconBtn("clear", n.id, "trash", "清除", " danger");
  if (n.read_state === "cleared") more += `<button class="mini-btn" data-restore="${n.id}">↺ 恢复</button>`;
  more += iconBtn("edit", n.id, "edit", "编辑");
  const senderLabel = n.sender_display_name || n.sender_name;
  const sender = senderLabel ? `<span class="card-sender">${escapeHtml(senderLabel)}</span>` : "";
  const pinBadge = isPinned(n) ? `<span class="badge-pin">📌 置顶</span>` : "";
  const confirmBtns = confirmButtonsHtml(n);
  return `
  <div class="card file-card ${cls}" style="--cat-color:${color}" data-id="${n.id}">
    <div class="card-wm-row">${subjWatermark}</div>
    <div class="card-inner">
      ${attsHtml}
      <div class="card-meta-row">
        ${sender}
        <span class="card-time">${fmtTime(n.received_at)}</span>
        ${pinBadge}
        <span class="sort-grip" data-sort-notice="${n.id}" title="拖拽调整顺序">≡</span>
        <span class="meta-spacer"></span>
        ${more}
      </div>
      ${confirmBtns ? `<div class="card-actions card-actions-row">${confirmBtns}</div>` : ""}
    </div>
  </div>`;
}

function cardHtml(n) {
  if (!hasRealText(n) && n.attachments && n.attachments.length > 0) {
    return fileNoticeCardHtml(n);
  }
  const color = catColor(n.category);
  const cls = [
    n.read_state === "unread" ? "unread" : n.read_state === "cleared" ? "cleared" : "",
    isPinned(n) ? "pinned" : "",
    n.category === "喊人通知" ? "summon" : "",
    n.source === "zhxy" ? "zhxy" : "",
  ].filter(Boolean).join(" ");
  const realText = hasRealText(n);
  // 未读或无法概括（无摘要）时直接展示原文
  const defaultShowOrig = !n.summary || n.read_state === "unread";
  const showOrig = realText
    ? (state.showOriginal[n.id] !== undefined ? state.showOriginal[n.id] : defaultShowOrig)
    : false;
  const stateBadge = n.read_state === "unread" ? `<span class="badge-state">未读</span>` : "";
  const modBadge = n.modified ? `<span class="badge-mod">已修改</span>` : "";
  // 智慧校园：注释通知部门与通知人
  const zxLabel = n.source === "zhxy"
    ? [n.zhxy_dept, n.zhxy_notifier].filter(Boolean).join("·")
    : "";
  const zxBadge = zxLabel
    ? `<span class="badge-note" title="通知部门·通知人">${escapeHtml(zxLabel)}</span>`
    : "";
  const summaryHtml = n.summary
    ? `<div class="card-summary" data-summary ${showOrig ? "hidden" : ""}>${escapeHtml(n.summary)}</div>`
    : "";
  const originalHtml = realText && n.original_text
    ? `<div class="card-summary card-original" data-original ${showOrig ? "" : "hidden"}>${escapeHtml(n.original_text)}</div>`
    : "";

  const confirmBtns = confirmButtonsHtml(n);

  let more = "";
  more += iconBtn("popup", n.id, "popout", "在独立窗口打开");
  if (n.merge_count > 0) more += iconBtn("unmerge", n.id, "unmerge", "撤销合并");
  if (n.merged_group) more += iconBtn("split", n.id, "split", "拆分 AI 合并组");
  more += iconBtn("pin", n.id, "pin", isPinned(n) ? "取消置顶" : "置顶提醒", isPinned(n) ? " active" : "");
  if (n.read_state === "unread" || n.read_state === "confirmed") more += iconBtn("clear", n.id, "trash", "清除", " danger");
  if (n.read_state === "cleared") more += `<button class="mini-btn" data-restore="${n.id}">↺ 恢复</button>`;
  if (realText && n.summary) more += iconBtn("view", n.id, "doc", showOrig ? "查看总结" : "查看原文");
  more += iconBtn("edit", n.id, "edit", "编辑");

  const senderLabel = n.sender_display_name || n.sender_name;
  const sender = senderLabel ? `<span class="card-sender">${escapeHtml(senderLabel)}</span>` : "";
  const pinBadge = isPinned(n) ? `<span class="badge-pin">📌 置顶</span>` : "";
  const attsHtml = attachmentsHtml(n.attachments);
  // 智慧校园：不显示类别，背景改用通知部门名
  const isZhxy = n.source === "zhxy";
  const wmMain = isZhxy ? "" : `<span class="card-wm">${escapeHtml(n.category)}</span>`;
  const wmSubj = isZhxy
    ? (n.zhxy_dept ? `<span class="card-wm subj">${escapeHtml(n.zhxy_dept)}</span>` : "")
    : (n.subject_name && n.subject_name !== "未分类"
      ? `<span class="card-wm subj" style="color:${n.subject_color || color}">${escapeHtml(n.subject_name)}</span>`
      : "");

  return `
  <div class="card ${cls}" style="--cat-color:${color}" data-id="${n.id}">
    <div class="card-wm-row">${wmMain}${wmSubj}</div>
    <div class="card-inner">
      ${summaryHtml}
      ${originalHtml}
      ${attsHtml}
      <div class="card-meta-row">
        <span class="card-time">${fmtTime(n.received_at)}</span>
        ${sender}${stateBadge}${pinBadge}${modBadge}${zxBadge}
        <span class="sort-grip" data-sort-notice="${n.id}" title="拖拽调整顺序">≡</span>
        <span class="merge-grip" data-drag-notice="${n.id}" title="拖到另一条通知上合并">⠿</span>
        <span class="meta-spacer"></span>
        ${more}
      </div>
      ${confirmBtns ? `<div class="card-actions card-actions-row">${confirmBtns}</div>` : ""}
    </div>
  </div>`;
}

function groupFilesBySubject(files) {
  const order = new Map(state.subjects.map((s, i) => [s.id, i]));
  const groups = new Map();
  for (const a of files) {
    const key = a.subject_id === null ? "unassigned" : a.subject_id;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(a);
  }
  const sorted = [...groups.entries()].sort((a, b) => {
    if (a[0] === "unassigned") return 1;
    if (b[0] === "unassigned") return -1;
    return (order.get(a[0]) ?? 999) - (order.get(b[0]) ?? 999);
  });
  return sorted.map(([key, arr]) => {
    arr.sort((x, y) => new Date(y.created_at) - new Date(x.created_at));
    const subj = state.subjects.find((s) => s.id === key) || null;
    return { subject: subj, files: arr };
  });
}

function fileCardHtml(a) {
  const color = a.subject_color || "#8a94a6";
  const subj = a.subject_name || "未分类";
  return `
  <div class="card file-card" style="--cat-color:${color}">
    <div class="card-watermark">${escapeHtml(subj)}</div>
    <div class="card-inner">
      <div class="card-title">${aicon("attach")} ${escapeHtml(a.file_name)}</div>
      <div class="card-meta-row">
        <button class="mini-btn" data-open="${a.id}">打开文件</button>
      </div>
    </div>
  </div>`;
}

function toggleOriginal(id) {
  state.showOriginal[id] = !state.showOriginal[id];
  const card = document.querySelector(`.card[data-id="${id}"]`);
  if (!card) return;
  const summary = card.querySelector("[data-summary]");
  const original = card.querySelector("[data-original]");
  const viewBtn = card.querySelector("[data-view]");
  if (!summary || !original) return;
  const showOriginal = !!state.showOriginal[id];
  original.hidden = !showOriginal;
  summary.hidden = showOriginal;
  // 图标按钮：只更新提示文字，不覆盖 SVG
  if (viewBtn) viewBtn.title = showOriginal ? "查看总结" : "查看原文";
}

// ---------- 远程指令：手机 / AI 直接操作主屏看板 ----------
async function remoteShowOriginal(id, show) {
  let n = findNoticeById(id);
  if (!n) {
    await loadAll();
    n = findNoticeById(id);
  }
  if (!n) return;
  const def = !n.summary || n.read_state === "unread";
  const cur = state.showOriginal[id] !== undefined ? state.showOriginal[id] : def;
  state.showOriginal[id] = show === null || show === undefined ? !cur : !!show;
  renderBoard();
  const card = document.querySelector(`.card[data-id="${id}"]`);
  if (card) card.scrollIntoView({ behavior: "smooth", block: "center" });
}

let uiCursor = null;
async function pollUiEvents() {
  try {
    const r = await api(`/api/ui/events?after=${uiCursor == null ? 0 : uiCursor}`);
    if (uiCursor == null) {
      uiCursor = r.last;   // 首次只对齐游标，不重放换设备前留下的旧指令
      return;
    }
    for (const ev of r.events || []) {
      try {
        if (ev.type === "show_original") await remoteShowOriginal(Number(ev.notice_id), ev.show);
        else if (ev.type === "open_detail") openDetailWindow(Number(ev.notice_id));
      } catch (e) { /* 单条失败不影响后续 */ }
    }
    uiCursor = r.last;
  } catch (e) { /* 服务未就绪时忽略 */ }
}

// ---------- ClassIsland：专注模式 ----------

function applyFocusBar() {
  const status = $("#focus-status");
  const btn = $("#btn-focus-off");
  const manualBtn = $("#btn-focus-manual");
  const cl = state.classisland || {};
  const active = cl.mute_active !== undefined ? !!cl.mute_active : !!cl.focus_active;
  const manual = !!cl.manual_focus;
  const otherColor = catColor("其他");  // 颜色对齐「其他」类目（默认 #8a94a6）
  if (status) {
    status.hidden = !active;
    if (active) {
      const scene = manual ? "手动专注" : (cl.is_noon_break ? "午休" : "课堂");
      const subs = (cl.allowed_subjects || []).map((s) => String(s).trim()).filter(Boolean);
      status.textContent = `${scene}静音中 · QQ 请勿打扰` +
        (subs.length ? `（仅显示 ${subs.join("/")} 相关通知）` : "（看板展示全部通知）");
      status.style.color = otherColor;
    }
  }
  if (btn) {
    btn.hidden = !active || manual;  // 手动专注时用下方按钮退出
  }
  if (manualBtn) {
    manualBtn.hidden = active && !manual;  // 自动专注（课堂/午休）时不显示，避免与退出按钮重复
    manualBtn.textContent = manual ? "退出手动专注（静音）" : "手动开启专注（静音）";
  }
}

// 顶部固定卡片：拖动底部手柄调整占位高度，存 localStorage，滚动时始终置顶。
function bindTopCardResize() {
  const card = $("#top-reserve");
  const handle = $("#top-reserve-resize");
  if (!card || !handle) return;
  const KEY = "topCardHeight";
  const saved = Number(localStorage.getItem(KEY));
  if (saved > 0) document.documentElement.style.setProperty("--top-card-h", saved + "px");
  let startY = 0, startH = 0, dragH = 0, dragging = false;
  handle.addEventListener("pointerdown", (e) => {
    dragging = true;
    startY = e.clientY;
    startH = card.getBoundingClientRect().height;
    handle.setPointerCapture(e.pointerId);
    e.preventDefault();
  });
  handle.addEventListener("pointermove", (e) => {
    if (!dragging) return;
    dragH = Math.max(42, Math.round(startH + (e.clientY - startY)));
    document.documentElement.style.setProperty("--top-card-h", dragH + "px");
  });
  const stop = () => {
    if (!dragging) return;
    dragging = false;
    if (dragH) localStorage.setItem(KEY, String(dragH));
  };
  handle.addEventListener("pointerup", stop);
  handle.addEventListener("pointercancel", stop);
}

async function closeFocus() {
  try {
    state.classisland = await api("/api/classisland/focus/override", { method: "POST" });
    applyFocusBar();
    render();
  } catch (e) { /* 本地服务未就绪时忽略 */ }
}

async function toggleManualFocus() {
  const cl = state.classisland || {};
  try {
    state.classisland = await api("/api/classisland/focus/manual", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: !cl.manual_focus }),
    });
    applyFocusBar();
    render();
  } catch (e) { /* 本地服务未就绪时忽略 */ }
}

// 测试响铃：用设置里填的音效（留空=默认 QQ 提示音）立即播放一次。
// 默认响铃走 WebView2 播放，绕开 winsound 在部分声卡上「调用成功但无声」的问题
const RING_AUDIO_URL = "/static/sounds/qq_msg.wav?v=2";
let ringAudioEl = null;
function playRingLocal() {
  try {
    if (!ringAudioEl) {
      ringAudioEl = new Audio(RING_AUDIO_URL);
      ringAudioEl.preload = "auto";
    }
    ringAudioEl.currentTime = 0;
    ringAudioEl.volume = 1;
    const p = ringAudioEl.play();
    if (p && p.catch) p.catch((e) => console.warn("响铃播放被拦截", e));
    return true;
  } catch (e) {
    console.warn("响铃播放失败", e);
    return false;
  }
}

async function testRingSound() {
  const out = $("#ring-test-result");
  const btn = $("#btn-ring-test");
  const input = $("#set-classisland-ring-sound");
  if (btn) btn.disabled = true;
  try {
    if (input && input.value.trim()) {
      // 自定义 wav 在本地磁盘，交给后端播放
      const r = await api("/api/sound/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: input.value.trim() }),
      });
      if (out) out.textContent = r.exists ? "已播放（后端）" : "文件不存在";
    } else {
      const ok = playRingLocal();
      if (out) out.textContent = ok ? "已播放" : "播放失败";
    }
  } catch (e) {
    if (out) out.textContent = "测试失败：" + e.message;
  } finally {
    setTimeout(() => { if (btn) btn.disabled = false; }, 2200);
  }
}

// 测试插件推送：模拟插件 POST /api/classisland/state，用 POST 返回的 status 验证是否生效。
// 用返回结果而非再读一次 /status，避免插件真实推送在中间把测试状态覆盖掉。
// 注入的测试状态 120 秒后失效；插件在线时会在 5 秒内用真实状态覆盖。
async function testClassIslandPush() {
  const out = $("#classisland-test-result");
  const btn = $("#btn-classisland-test");
  if (!out || !btn) return;
  out.textContent = "测试中…";
  btn.disabled = true;
  try {
    const d = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    const key = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}:32400`;
    const st = await api("/api/classisland/state", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        on_class: true, time_type: 0, subject_name: "测试课程", teacher_name: "测试老师",
        time_point_start: 32400, time_point_end: 34200, time_point_key: key, plan_name: "测试课表",
      }),
    });
    if (st.source === "plugin" && st.on_class) {
      out.textContent = `✓ 推送正常：source=${st.source}，当前课程=${st.subject_name}`;
    } else if (st.enabled === false) {
      out.textContent = "推送入口未启用：请先开启上方「课表接入」，再测试。";
    } else {
      out.textContent = `已接收但未生效：source=${st.source}，on_class=${st.on_class}`;
    }
  } catch (e) {
    out.textContent = "✗ 测试失败：" + e.message;
  } finally {
    btn.disabled = false;
  }
}

// ---------- 操作 ----------
async function patchNotice(id, body) {
  try {
    await api(`/api/notices/${id}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    await loadAll();
  } catch (e) { alert("操作失败：" + e.message); }
}

async function unmergeNotice(id) {
  try {
    await api(`/api/notices/${id}/unmerge`, { method: "POST" });
    if (detailState.id === id) detailState.detail = await api(`/api/notices/${id}`);
    await loadAll();
  } catch (e) { alert("撤销合并失败：" + e.message); }
}

async function splitGroup(id) {
  try {
    const r = await api(`/api/notices/${id}/split-group`, { method: "POST" });
    if (r.count === 0) alert(r.note || "未拆分：AI 不可用或不是合并组");
    else if (r.count === 1) alert("AI 未能拆出多条，已保留为一条；可稍后重试");
    if (detailState.id === id) detailState.detail = await api(`/api/notices/${id}`);
    await loadAll();
  } catch (e) { alert("拆分失败：" + e.message); }
}

async function addNotice() {
  const text = $("#compose-text").value.trim();
  if (!text) return;
  try {
    await api("/api/notices", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }) });
    $("#compose-text").value = "";
    await loadAll();
  } catch (e) { alert("添加失败：" + e.message); }
}

async function addFiles(fileList) {
  for (const file of fileList) {
    const fd = new FormData();
    fd.append("file", file);
    try { await api("/api/attachments", { method: "POST", body: fd }); }
    catch (e) { alert(`上传 ${file.name} 失败：` + e.message); }
  }
  await loadAll();
}

let _toastTimer = null;

function toast(msg, ms = 1800) {
  let el = document.getElementById("app-toast");
  if (!el) {
    el = document.createElement("div");
    el.id = "app-toast";
    el.style.cssText = "position:fixed;left:50%;bottom:56px;transform:translateX(-50%);" +
      "z-index:2147483647;padding:8px 16px;border-radius:8px;background:rgba(0,0,0,0.78);" +
      "color:#fff;font-size:14px;pointer-events:none;opacity:0;transition:opacity 0.15s;";
    document.body.appendChild(el);
  }
  el.textContent = msg;
  el.style.opacity = "1";
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => { el.style.opacity = "0"; }, ms);
}

function openAttachment(id) {
  toast("正在打开文件…");
  api(`/api/attachments/${id}/open`, { method: "POST" })
    .then((r) => toast("已打开：" + String(r.path || "").split(/[\\/]/).pop()))
    .catch((e) => toast("打开失败：" + e.message, 5000));
}

function openLink(url) {
  if (!url) return;
  toast("正在打开链接…");
  api("/api/links/open", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url }),
  }).then(() => toast("已交给浏览器打开"))
    .catch((e) => toast("打开失败：" + e.message, 5000));
}

async function detachFile(id) {
  try {
    await api(`/api/attachments/${id}/detach`, { method: "POST" });
    await loadAll();
  } catch (e) { alert("移除文件失败：" + e.message); }
}

async function deleteAttachment(id) {
  if (!confirm("确定删除该文件？删除后不可恢复。")) return;
  try {
    await api(`/api/attachments/${id}`, { method: "DELETE" });
    await loadAll();
  } catch (e) { alert("删除失败：" + e.message); }
}

// ---------- 弹窗 ----------
function openModal(title, bodyHtml, footHtml) {
  $("#modal-title").textContent = title;
  $("#modal-body").innerHTML = bodyHtml;
  $("#modal-foot").innerHTML = footHtml || "";
  $("#modal").hidden = false;
}
function closeModal() { $("#modal").hidden = true; }

async function openOriginal(id) {
  let detail;
  try { detail = await api(`/api/notices/${id}`); } catch (e) { alert("加载失败：" + e.message); return; }
  let html = `<pre>${escapeHtml(detail.original_text || "（无原文）")}</pre>`;
  if (detail.attachments && detail.attachments.length) {
    html += `<div style="margin-top:12px;border-top:1px solid var(--border);padding-top:10px;">`;
    for (const a of detail.attachments) {
      html += `<div style="margin-bottom:12px;">
        <div style="font-size:14px;font-weight:600;">${aicon("attach")} ${escapeHtml(a.file_name)}</div>`;
      if (a.ocr_text) html += `<pre style="margin-top:6px;font-size:13px;color:var(--text-dim);max-height:160px;overflow-y:auto;background:#f6f7f9;padding:8px;border-radius:8px;">${escapeHtml(a.ocr_text)}</pre>`;
      html += `<button class="mini-btn" style="margin-top:6px;" data-open-att="${a.id}">打开文件</button></div>`;
    }
    html += `</div>`;
  }
  openModal(`原文 · ${detail.category}`, html, `<button class="btn btn-primary" id="m-close">关闭</button>`);
  $("#m-close").addEventListener("click", closeModal);
  document.querySelectorAll("[data-open-att]").forEach((el) => el.addEventListener("click", () => openAttachment(Number(el.dataset.openAtt))));
}

function openEdit(id, after) {
  const n = state.notices.find((x) => x.id === id);
  if (!n) return;
  const subjectsOpt = state.subjects.map((s) => `<option value="${s.id}" ${s.id === n.subject_id ? "selected" : ""}>${s.name}</option>`).join("");
  const catsOpt = Object.keys(state.meta.categories).map((c) => `<option value="${c}" ${c === n.category ? "selected" : ""}>${c}</option>`).join("");
  openModal(
    "编辑通知",
    `<div class="form-row">
       <div class="form-field"><label>分类</label><select id="e-category">${catsOpt}</select></div>
       <div class="form-field"><label>学科</label><select id="e-subject"><option value="">未分类</option>${subjectsOpt}</select></div>
     </div>
     <div class="form-field"><label>摘要</label><textarea id="e-summary" rows="3" placeholder="摘要">${escapeHtml(n.summary || "")}</textarea></div>
     <div class="form-field"><label>原文</label><textarea id="e-original" rows="4" placeholder="原文">${escapeHtml(n.original_text || "")}</textarea></div>`,
    `<button class="btn btn-ghost" id="e-cancel">取消</button><button class="btn btn-primary" id="e-save">保存</button>`
  );
  $("#e-cancel").addEventListener("click", closeModal);
  $("#e-save").addEventListener("click", async () => {
    await patchNotice(id, {
      category: $("#e-category").value,
      subject_id: $("#e-subject").value ? Number($("#e-subject").value) : null,
      summary: $("#e-summary").value,
      original_text: $("#e-original").value,
    });
    closeModal();
    if (typeof after === "function") after();
  });
}

function openLinkModal(attachmentId) {
  let curNoticeId = null;
  for (const n of state.notices) {
    if ((n.attachments || []).some((a) => a.id === attachmentId)) { curNoticeId = n.id; break; }
  }
  const list = state.notices
    .filter((n) => n.read_state !== "cleared" && n.id !== curNoticeId)
    .slice(0, 50).map((n) =>
    `<label style="display:block;padding:6px 8px;border:1px solid var(--border);border-radius:8px;margin-bottom:6px;cursor:pointer;">
       <input type="radio" name="link-notice" value="${n.id}" />
       <span style="font-size:13px;">[${n.category}] ${escapeHtml((n.summary || n.original_text || "").slice(0, 40))}</span></label>`
  ).join("");
  openModal("挂载到通知", `<div style="max-height:300px;overflow-y:auto;">${list || "暂无通知"}</div>`,
    `<button class="btn btn-ghost" id="l-cancel">取消</button><button class="btn btn-primary" id="l-save">挂载</button>`);
  $("#l-cancel").addEventListener("click", closeModal);
  $("#l-save").addEventListener("click", async () => {
    const sel = document.querySelector('input[name="link-notice"]:checked');
    if (!sel) return alert("请选择一条通知");
    await api(`/api/attachments/${attachmentId}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ notice_id: Number(sel.value) }) });
    closeModal();
    await loadAll();
  });
}

// ---------- 通知阅读浮层（可拖拽/缩放） ----------
let detailState = { id: null, detail: null, showOriginal: false };

async function openDetailWindow(id) {
  // 优先独立系统窗口：可拖到看板窗口之外；无 GUI 时后端返回 inline
  try {
    const r = await api(`/api/notices/${id}/popup`, { method: "POST" });
    if (r.mode === "window") return;
  } catch (e) { /* 退回应用内浮层 */ }
  try {
    const detail = await api(`/api/notices/${id}`);
    detailState = { id, detail, showOriginal: !detail.summary };
    renderDetailWindow();
    const win = $("#detail-window");
    win.hidden = false;
    if (!win.dataset.placed) {
      win.dataset.placed = "1";
      const w = Math.min(760, window.innerWidth * 0.92);
      win.style.width = w + "px";
      win.style.height = Math.min(window.innerHeight * 0.8, 720) + "px";
      win.style.left = Math.max(0, (window.innerWidth - w) / 2) + "px";
      win.style.top = Math.max(0, (window.innerHeight - parseFloat(win.style.height)) / 2) + "px";
    }
    fitDetailWindow();
  } catch (e) { alert("加载失败：" + e.message); }
}

function fitDetailWindow() {
  const win = $("#detail-window");
  const body = $("#dw-body");
  const maxH = window.innerHeight * 0.92;
  const needed = Math.min(maxH, body.scrollHeight + 108);
  if (needed > (win.offsetHeight || 0) - 2) win.style.height = Math.ceil(needed) + "px";
  clampDetailToViewport();
}

// 浮层始终限制在看板窗口（视口）内：尺寸不超出，位置不越界
function clampDetailToViewport() {
  const win = $("#detail-window");
  if (win.hidden) return;
  const vw = window.innerWidth, vh = window.innerHeight;
  if (win.offsetWidth > vw) win.style.width = vw + "px";
  if (win.offsetHeight > vh) win.style.height = vh + "px";
  const maxLeft = Math.max(0, vw - win.offsetWidth);
  const maxTop = Math.max(0, vh - win.offsetHeight);
  const left = Math.min(maxLeft, Math.max(0, parseFloat(win.style.left) || 0));
  const top = Math.min(maxTop, Math.max(0, parseFloat(win.style.top) || 0));
  win.style.left = left + "px";
  win.style.top = top + "px";
}

function renderDetailWindow() {
  const n = detailState.detail;
  if (!n) return;
  const color = n.subject_color || catColor(n.category);
  const isZhxy = n.source === "zhxy";
  const wm = isZhxy ? (n.zhxy_dept || "") : (n.subject_name || "");
  const sender = n.sender_display_name || n.sender_name || "";
  const zx = isZhxy ? [n.zhxy_dept, n.zhxy_notifier].filter(Boolean).join("·") : "";
  const showOrig = detailState.showOriginal || !n.summary;
  const textHtml = showOrig
    ? escapeHtml(n.original_text || "")
    : escapeHtml(n.summary);
  const atts = (n.attachments || []).map((a) => {
    if (isImage(a)) {
      return `<div class="dw-img-item">
        <img class="dw-img" src="/api/attachments/${a.id}/file" alt="${escapeHtml(a.file_name || "")}" />
        <div class="dw-img-resize" data-dw-img-resize title="拖拽调整图片大小"></div>
      </div>`;
    }
    return `<div class="dw-file">
      <span class="file-link" data-open="${a.id}">${aicon("attach")} ${escapeHtml(a.file_name)}</span>
    </div>`;
  }).join("");
  const titleType = isZhxy ? "智慧校园通知" : (n.category || "通知");
  const titleSub = isZhxy
    ? (n.zhxy_dept || "")
    : (n.subject_name && n.subject_name !== "未分类" ? n.subject_name : "");
  $("#dw-title").textContent = titleSub ? `${titleType} · ${titleSub}` : titleType;
  $("#dw-body").innerHTML = `
    ${wm ? `<div class="dw-wm" style="color:${color}">${escapeHtml(wm)}</div>` : ""}
    <div class="dw-text">${textHtml}</div>
    ${atts ? `<div class="dw-atts">${atts}</div>` : ""}
    <div class="dw-meta">
      <span>${fmtTime(n.received_at)}</span>
      ${sender ? `<span>${escapeHtml(sender)}</span>` : ""}
      ${isPinned(n) ? `<span class="badge-pin">📌 置顶</span>` : ""}
      ${zx ? `<span class="badge-note">${escapeHtml(zx)}</span>` : ""}
    </div>`;
  const toggle = $("#dw-toggle");
  const canToggle = !!(n.summary && n.original_text && n.original_text.trim() && n.summary !== n.original_text);
  toggle.hidden = !canToggle;
  toggle.textContent = showOrig ? "摘要" : "原文";
  bindDetailInteractions();
}

function bindDetailInteractions() {
  document.querySelectorAll("#dw-body [data-open]").forEach((el) =>
    el.addEventListener("click", () => openAttachment(Number(el.dataset.open))));
  document.querySelectorAll("#dw-body [data-dw-img-resize]").forEach((handle) => {
    handle.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault(); e.stopPropagation();
      const img = handle.parentElement.querySelector(".dw-img");
      if (!img) return;
      const startX = e.clientX;
      const startW = img.getBoundingClientRect().width;
      handle.setPointerCapture(e.pointerId);
      const onMove = (ev) => {
        const maxW = Math.max(80, $("#dw-body").clientWidth - 36);
        const w = Math.max(80, Math.min(maxW, startW + ev.clientX - startX));
        img.style.width = w + "px";
        img.style.maxWidth = "none";
        img.style.height = "auto";
      };
      const onUp = () => {
        handle.releasePointerCapture(e.pointerId);
        handle.removeEventListener("pointermove", onMove);
        handle.removeEventListener("pointerup", onUp);
      };
      handle.addEventListener("pointermove", onMove);
      handle.addEventListener("pointerup", onUp);
    });
  });
}

function bindDetailDrag() {
  const win = $("#detail-window");
  const head = $("#dw-head");
  head.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 || e.target.closest("button")) return;
    e.preventDefault();
    const startX = e.clientX, startY = e.clientY;
    const left = win.getBoundingClientRect().left;
    const top = win.getBoundingClientRect().top;
    head.setPointerCapture(e.pointerId);
    const onMove = (ev) => {
      const nx = Math.max(0, Math.min(window.innerWidth - win.offsetWidth, left + ev.clientX - startX));
      const ny = Math.max(0, Math.min(window.innerHeight - win.offsetHeight, top + ev.clientY - startY));
      win.style.left = nx + "px";
      win.style.top = ny + "px";
    };
    const onUp = () => {
      head.releasePointerCapture(e.pointerId);
      head.removeEventListener("pointermove", onMove);
      head.removeEventListener("pointerup", onUp);
    };
    head.addEventListener("pointermove", onMove);
    head.addEventListener("pointerup", onUp);
  });
  window.addEventListener("resize", clampDetailToViewport);
}

function bindDetailResize() {
  const win = $("#detail-window");
  const handle = $("#dw-resize");
  handle.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault(); e.stopPropagation();
    const startX = e.clientX, startY = e.clientY;
    const startW = win.offsetWidth, startH = win.offsetHeight;
    handle.setPointerCapture(e.pointerId);
    const onMove = (ev) => {
      const maxW = Math.max(360, window.innerWidth - win.offsetLeft);
      const maxH = Math.max(240, window.innerHeight - win.offsetTop);
      win.style.width = Math.min(maxW, Math.max(360, startW + ev.clientX - startX)) + "px";
      win.style.height = Math.min(maxH, Math.max(240, startH + ev.clientY - startY)) + "px";
    };
    const onUp = () => {
      handle.releasePointerCapture(e.pointerId);
      handle.removeEventListener("pointermove", onMove);
      handle.removeEventListener("pointerup", onUp);
    };
    handle.addEventListener("pointermove", onMove);
    handle.addEventListener("pointerup", onUp);
  });
}

// ---------- AI 指令（自然语言 → 自动执行看板操作） ----------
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
  const box = $("#ai-result");
  box.hidden = true;
  box.textContent = "";
  $("#ai-text").value = "";
  $("#ai-text").focus();
}
function openAI() {
  $("#ai-text").value = "";
  const box = $("#ai-result");
  box.hidden = true;
  box.textContent = "";
  $("#ai-modal").hidden = false;
  setTimeout(() => $("#ai-text").focus(), 50);
}
function closeAI() { $("#ai-modal").hidden = true; }

async function runAICommand() {
  const text = $("#ai-text").value.trim();
  if (!text) return;
  const btn = $("#ai-run");
  const box = $("#ai-result");
  btn.disabled = true;
  box.hidden = false;
  box.textContent = "思考中…";
  try {
    const r = await api("/api/ai/command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, session_id: aiSessionId() || null }),
    });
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

// ---------- 更新 ----------
async function checkForUpdates() {
  const btn = $("#btn-check-update");
  const box = $("#update-notes");
  btn.disabled = true;
  box.textContent = "正在检查…";
  try {
    const r = await api("/api/update/check?force=1");
    if (!r.configured) {
      box.textContent = "此版本未配置发布仓库，无法检查更新。";
      return;
    }
    if (r.error) {
      box.textContent = "检查失败：" + r.error;
      return;
    }
    if (!r.available) {
      box.textContent = `已是最新版本（${r.current}）。`;
      return;
    }
    const size = r.asset_size ? ` · ${(r.asset_size / 1048576).toFixed(1)} MB` : "";
    const notes = (r.notes || "（无更新说明）").slice(0, 4000);
    box.innerHTML = `发现新版本 <b>${escapeHtml(r.latest)}</b>（当前 ${escapeHtml(r.current)}）${size}\n${escapeHtml(notes)}`;
    const install = document.createElement("button");
    install.className = "btn btn-primary";
    install.type = "button";
    install.textContent = `下载并安装 ${r.latest}`;
    install.addEventListener("click", () => installUpdate(r.latest, install, box));
    box.appendChild(document.createElement("br"));
    box.appendChild(install);
  } catch (e) {
    box.textContent = "检查失败：" + e.message;
  } finally {
    btn.disabled = false;
  }
}

async function installUpdate(version, btn, box) {
  if (!confirm(`下载并安装 ${version}？程序会退出并自动重启。`)) return;
  btn.disabled = true;
  box.textContent = `正在下载 ${version}，请勿关闭程序…`;
  try {
    const r = await api("/api/update/install", { method: "POST" });
    box.textContent = r.ok ? "下载完成，正在退出并安装…" : "安装失败：" + (r.error || "");
    if (r.ok) $("#settings-modal").hidden = true;
  } catch (e) {
    box.textContent = "安装失败：" + e.message;
    btn.disabled = false;
  }
}

// ---------- 设置 ----------
async function openSettings() {
  try {
    const s = await api("/api/settings/secrets");
    $("#set-deepseek").placeholder = s.deepseek_api_key ? "（已设置，留空则不修改）" : "（未设置）";
    $("#set-qq-token").placeholder = s.qq_access_token ? "（已设置，留空则不修改）" : "（未设置）";
  } catch (e) {}
  $("#set-deepseek").value = "";
  $("#set-qq-token").value = "";
  try {
    const l = await api("/api/window/layout");
    if (l.layout) $("#set-layout").value = l.layout;
  } catch (e) {}
  try {
    const lb = await api("/api/settings/llonebot");
    $("#set-qq-auto-reconnect").checked = lb.auto_reconnect !== false;
  } catch (e) {}
  try {
    const d = await api("/api/settings/desktop");
    $("#set-wallpaper-bg").checked = d.wallpaper_bg !== false;
  } catch (e) {}
  try {
    const g = await api("/api/settings/qqgroup");
    $("#set-qq-groups").value = (g.group_whitelist || []).join(", ");
    state.qqGroupNames = g.group_names || {};
    $("#qq-group-known").innerHTML = "";
    $("#qq-group-list-result").textContent = "";
  } catch (e) {}
  try {
    const f = await api("/api/settings/qqforward");
    $("#set-qqforward-enabled").checked = !!f.enabled;
    $("#set-qqforward-senders").value = (f.source_sender_ids || []).join(", ");
    $("#set-qqforward-target").value = f.target_group_id || "";
  } catch (e) {}
  try {
    const b = await api("/api/settings/qqbot");
    $("#set-qqbot-enabled").checked = !!b.enabled;
    $("#set-qqbot-appid").value = b.app_id || "";
    $("#set-qqbot-fallback").checked = b.fallback_only !== false;
    $("#set-qqbot-secret").value = "";
    $("#set-qqbot-secret").placeholder = b.secret_set ? "（已设置，留空则不修改）" : "（未设置）";
  } catch (e) {}
  try {
    const ar = await api("/api/settings/archive");
    $("#set-file-root").value = ar.file_root || "";
    $("#set-archive-time").value = ar.archive_time || "22:00";
    $("#set-archive-enabled").checked = !!ar.enabled;
  } catch (e) {}
  try {
    const z = await api("/api/settings/zhxy");
    $("#set-zhxy-enabled").checked = !!z.enabled;
    $("#set-zhxy-api").value = z.api_base || "";
    $("#set-zhxy-mac").value = z.mac || "";
    $("#set-zhxy-interval").value = z.poll_interval || 30;
  } catch (e) {}
  try {
    const ci = await api("/api/settings/classisland");
    $("#set-classisland-enabled").checked = !!ci.enabled;
    $("#set-classisland-focus").checked = !!ci.focus_enabled;
    $("#set-classisland-mute-reply").value = ci.mute_auto_reply_text || "";
    $("#set-classisland-mute-trigger").value = ci.mute_trigger_text || "";
    $("#set-classisland-ring-reply").value = ci.ring_reply_text || "";
    $("#set-classisland-ring-sound").value = ci.ring_sound_path || "";
    $("#classisland-test-result").textContent = "";
  } catch (e) {}
  try {
    const au = await api("/api/settings/autostart");
    $("#btn-autostart").textContent = au.enabled ? "关闭开机自启动" : "开启开机自启动";
  } catch (e) {}
  try {
    const a = await api("/api/settings/auth");
    $("#set-auth-enabled").checked = !!a.enabled;
    $("#set-auth-user").value = a.username || "";
    $("#set-auth-pass").value = "";
    $("#set-auth-pass").placeholder = a.password_set ? "已设置，留空不修改" : "设置密码";
  } catch (e) {}
  try { renderThemeSettings(await api("/api/settings/theme")); } catch (e) {}
  await loadIdentities();
  $("#settings-modal").hidden = false;
}
function closeSettings() { $("#settings-modal").hidden = true; }

const THEME_PRESETS = {
  dark: {
    bg_top: "#1c2434", bg_bottom: "#0b0f16", card_bg: "#232c3d",
    text: "#f2f4f7", text_dim: "#ccd4de", accent: "#4d8bff",
    unread_bg: "#e5484d", pinned_bg: "#e5484d",
    summon_bg: "#8a5cf6", zhxy_bg: "#7c5cff",
  },
  // 亮色默认：当前保存的配色方案
  light: {
    bg_top: "#eef1f5", bg_bottom: "#dde3ea", card_bg: "#ffffff",
    text: "#161a20", text_dim: "#4a5563", accent: "#2563eb",
    unread_bg: "#d9b120", pinned_bg: "#d92d20",
    summon_bg: "#5fc4f7", zhxy_bg: "#9175ff",
  },
  contrast: {
    bg_top: "#000000", bg_bottom: "#05070a", card_bg: "#101418",
    text: "#ffffff", text_dim: "#d7dee8", accent: "#4da3ff",
    unread_bg: "#ff3b3b", pinned_bg: "#ff3b3b",
    summon_bg: "#a78bfa", zhxy_bg: "#9b87ff",
  },
};

function applyPreset(name) {
  const p = THEME_PRESETS[name];
  if (!p) return;
  $("#theme-bg-top").value = p.bg_top;
  $("#theme-bg-bottom").value = p.bg_bottom;
  $("#theme-card-bg").value = p.card_bg;
  $("#theme-text").value = p.text;
  $("#theme-text-dim").value = p.text_dim;
  $("#theme-accent").value = p.accent;
  $("#theme-unread-bg").value = p.unread_bg;
  $("#theme-pinned-bg").value = p.pinned_bg;
  $("#theme-summon-bg").value = p.summon_bg;
  $("#theme-zhxy-bg").value = p.zhxy_bg;
  previewTheme();
}

function renderThemeSettings(theme) {
  const t = theme || {};
  $("#theme-bg-top").value = t.bg_top || "#1c2434";
  $("#theme-bg-bottom").value = t.bg_bottom || "#0b0f16";
  $("#theme-card-bg").value = t.card_bg || "#232c3d";
  $("#theme-text").value = t.text || "#f2f4f7";
  $("#theme-text-dim").value = t.text_dim || "#ccd4de";
  $("#theme-accent").value = t.accent || "#4d8bff";
  $("#theme-unread-bg").value = t.unread_bg || t.emphasis_bg || "#e5484d";
  $("#theme-pinned-bg").value = t.pinned_bg || t.emphasis_bg || "#e5484d";
  $("#theme-summon-bg").value = t.summon_bg || "#8a5cf6";
  $("#theme-zhxy-bg").value = t.zhxy_bg || "#7c5cff";
  const fsSel = $("#theme-font-scale");
  if (fsSel) fsSel.value = String(Number(t.font_scale) || 1);

  const catColors = state.meta.categories || {};
  $("#theme-cat-list").innerHTML = Object.keys(catColors).map((name) =>
    `<label class="color-field">${escapeHtml(name)}<input type="color" data-cat="${escapeHtml(name)}" value="${escapeHtml(catColors[name])}" /></label>`
  ).join("");
  const subjColors = t.subject_colors || {};
  $("#theme-subj-list").innerHTML = state.subjects.map((s) =>
    `<label class="color-field">${escapeHtml(s.name)}<input type="color" data-subj="${escapeHtml(s.name)}" value="${escapeHtml(subjColors[s.name] || s.color)}" /></label>`
  ).join("");
  document.querySelectorAll("#settings-modal input[type=color]").forEach((inp) =>
    inp.addEventListener("input", previewTheme));
}

function previewTheme() {
  applyTheme({
    bg_top: $("#theme-bg-top").value,
    bg_bottom: $("#theme-bg-bottom").value,
    card_bg: $("#theme-card-bg").value,
    text: $("#theme-text").value,
    text_dim: $("#theme-text-dim").value,
    accent: $("#theme-accent").value,
    unread_bg: $("#theme-unread-bg").value,
    pinned_bg: $("#theme-pinned-bg").value,
    summon_bg: $("#theme-summon-bg").value,
    zhxy_bg: $("#theme-zhxy-bg").value,
    font_scale: Number($("#theme-font-scale").value) || 1,
  });
  document.querySelectorAll("#theme-cat-list input[data-cat]").forEach((inp) => {
    state.meta.categories[inp.dataset.cat] = inp.value;
  });
  document.querySelectorAll("#theme-subj-list input[data-subj]").forEach((inp) => {
    const s = state.subjects.find((x) => x.name === inp.dataset.subj);
    if (s) s.color = inp.value;
    for (const n of state.notices) {
      if (n.subject_name === inp.dataset.subj) n.subject_color = inp.value;
    }
  });
  render();
}
async function saveSettings() {
  const dk = $("#set-deepseek").value.trim();
  try {
    if (dk) await api("/api/settings/secrets", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name: "deepseek_api_key", value: dk }) });
    const qqToken = $("#set-qq-token").value.trim();
    if (qqToken) await api("/api/settings/secrets", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name: "qq_access_token", value: qqToken }) });
    await api("/api/settings/archive", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        file_root: $("#set-file-root").value.trim(),
        archive_time: $("#set-archive-time").value.trim() || "22:00",
        enabled: $("#set-archive-enabled").checked,
      }),
    });
    await api("/api/settings/llonebot", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auto_reconnect: $("#set-qq-auto-reconnect").checked }),
    });
    await api("/api/settings/desktop", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ wallpaper_bg: $("#set-wallpaper-bg").checked }),
    });
    await refreshWallpaper();
    const typedGroups = $("#set-qq-groups").value.split(/[\s,，;；]+/).filter(Boolean);
    const pickedGroups = [...document.querySelectorAll("#qq-group-known .qq-group-pick:checked")].map((x) => x.value);
    const qqWhitelist = [...new Set([...typedGroups, ...pickedGroups])]
      .map((v) => Number(v)).filter((n) => Number.isFinite(n) && n > 0);
    const qqGroupNames = { ...(state.qqGroupNames || {}) };
    document.querySelectorAll("#qq-group-known .qq-group-pick").forEach((x) => {
      if (qqWhitelist.includes(Number(x.value)) && x.dataset.name) qqGroupNames[x.value] = x.dataset.name;
    });
    await api("/api/settings/qqgroup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ group_whitelist: qqWhitelist, group_names: qqGroupNames }),
    });
    await api("/api/settings/qqforward", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled: $("#set-qqforward-enabled").checked,
        source_sender_ids: $("#set-qqforward-senders").value.split(/[\s,，;；]+/).filter(Boolean),
        target_group_id: Number($("#set-qqforward-target").value.trim()) || null,
      }),
    });
    const qqbotSecret = $("#set-qqbot-secret").value.trim();
    if (qqbotSecret) {
      await api("/api/settings/secrets", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: "qqbot_secret", value: qqbotSecret }),
      });
    }
    await api("/api/settings/qqbot", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled: $("#set-qqbot-enabled").checked,
        app_id: $("#set-qqbot-appid").value.trim(),
        fallback_only: $("#set-qqbot-fallback").checked,
      }),
    });
    const zhxyBody = {
      enabled: $("#set-zhxy-enabled").checked,
      api_base: $("#set-zhxy-api").value.trim(),
      mac: $("#set-zhxy-mac").value.trim(),
      poll_interval: Number($("#set-zhxy-interval").value) || 30,
    };
    await api("/api/settings/zhxy", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(zhxyBody),
    });
    await api("/api/settings/classisland", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled: $("#set-classisland-enabled").checked,
        focus_enabled: $("#set-classisland-focus").checked,
        mute_auto_reply_text: $("#set-classisland-mute-reply").value.trim(),
        mute_trigger_text: $("#set-classisland-mute-trigger").value.trim(),
        ring_reply_text: $("#set-classisland-ring-reply").value.trim(),
        ring_sound_path: $("#set-classisland-ring-sound").value.trim(),
      }),
    });
    const collectColor = (sel, attr) => Object.fromEntries(
      [...document.querySelectorAll(sel)].map((inp) => [inp.dataset[attr], inp.value])
    );
    await api("/api/settings/theme", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        bg_top: $("#theme-bg-top").value,
        bg_bottom: $("#theme-bg-bottom").value,
        card_bg: $("#theme-card-bg").value,
        text: $("#theme-text").value,
        text_dim: $("#theme-text-dim").value,
        accent: $("#theme-accent").value,
        unread_bg: $("#theme-unread-bg").value,
        pinned_bg: $("#theme-pinned-bg").value,
        summon_bg: $("#theme-summon-bg").value,
        zhxy_bg: $("#theme-zhxy-bg").value,
        font_scale: Number($("#theme-font-scale").value) || 1,
        categories: collectColor("#theme-cat-list input[data-cat]", "cat"),
        subject_colors: collectColor("#theme-subj-list input[data-subj]", "subj"),
      }),
    });
    // 鉴权放最后：本请求生效后其余接口就可能 401，避免打开验证后同一次保存的后续请求失败
    const authPayload = {
      enabled: $("#set-auth-enabled").checked,
      username: $("#set-auth-user").value.trim(),
    };
    const newPassword = $("#set-auth-pass").value;
    if (newPassword) authPayload.password = newPassword;
    await api("/api/settings/auth", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(authPayload),
    });
    closeSettings();
    if (dk) { try { await api("/api/reprocess", { method: "POST" }); } catch (e) {} }
    await loadAll();
  } catch (e) { alert("保存失败：" + e.message); }
}

async function runArchiveNow() {
  if (!confirm("将立即清空所有通知（智慧校园长期通知除外），不会移动文件。确定？")) return;
  try {
    const r = await api("/api/archive/run", { method: "POST" });
    alert(`已清空 ${r.cleared} 条通知（文件归档由外部工具负责）。`);
    await loadAll();
  } catch (e) { alert("清空失败：" + e.message); }
}

async function classifyNow() {
  try {
    const r = await api("/api/classify", { method: "POST" });
    alert(`已按学科分类 ${r.classified} 个文件。`);
    await loadAll();
  } catch (e) { alert("分类失败：" + e.message); }
}

// ---------- 账号身份 ----------
async function loadIdentities() {
  try {
    const [idents, senders] = await Promise.all([
      api("/api/settings/identities"),
      api("/api/settings/senders"),
    ]);
    state.identities = idents;
    state.senders = senders;
    renderIdentityList();
  } catch (e) { console.error("加载账号身份失败", e); }
}
function senderName(id) {
  const s = state.senders.find((x) => String(x.sender_id) === String(id));
  return s && s.sender_name ? s.sender_name : "";
}
function renderIdentityList() {
  const dl = $("#known-senders");
  if (dl) dl.innerHTML = state.senders
    .map((s) => `<option value="${escapeHtml(s.sender_id)}">${escapeHtml(s.sender_name || s.sender_id)}</option>`).join("");
  const subjSel = $("#ident-subject");
  if (subjSel) {
    const cur = subjSel.value;
    subjSel.innerHTML = `<option value="">无学科</option>` + state.subjects
      .filter((s) => s.name !== "其他")
      .map((s) => `<option value="${escapeHtml(s.name)}">${escapeHtml(s.name)}</option>`).join("");
    subjSel.value = cur;
  }

  const list = $("#identity-list");
  if (!list) return;
  if (!state.identities.length) {
    list.innerHTML = `<div class="identity-empty">尚未配置账号身份</div>`;
    return;
  }
  list.innerHTML = state.identities.map((it) => {
    const nm = it.name || senderName(it.sender_id) || it.sender_id;
    const tags = [];
    if (it.subject) tags.push(`学科教师·${it.subject}`);
    if (it.is_head) tags.push("班主任");
    const label = tags.join(" + ") || "未指定";
    return `<div class="identity-item">
      <span class="identity-who">${escapeHtml(nm)}<span class="identity-id">${escapeHtml(it.sender_id)}</span></span>
      <span class="identity-role">${escapeHtml(label)}</span>
      <button class="mini-btn danger" data-del-ident="${escapeHtml(it.sender_id)}">删除</button>
    </div>`;
  }).join("");
  list.querySelectorAll("[data-del-ident]").forEach((el) =>
    el.addEventListener("click", () => deleteIdentity(el.dataset.delIdent)));
}
async function addIdentity() {
  const id = $("#ident-id").value.trim();
  if (!id) return alert("请填写 QQ 账号 ID");
  const name = $("#ident-name").value.trim();
  const subject = $("#ident-subject").value;
  const is_head = $("#ident-head").checked;
  if (!subject && !is_head) return alert("请选择学科或勾选班主任");
  try {
    const r = await api("/api/settings/identities", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sender_id: id, name: name || senderName(id), subject: subject || null, is_head }),
    });
    state.identities = r.identities;
    $("#ident-id").value = "";
    $("#ident-name").value = "";
    $("#ident-head").checked = false;
    renderIdentityList();
    await loadAll();
  } catch (e) { alert("添加失败：" + e.message); }
}
async function deleteIdentity(id) {
  try {
    const r = await api(`/api/settings/identities/${encodeURIComponent(id)}`, { method: "DELETE" });
    state.identities = r.identities;
    renderIdentityList();
  } catch (e) { alert("删除失败：" + e.message); }
}

// ---------- 全屏看板（画布便签墙） ----------
const BOARD_KIND_COLORS = { notice: "#2f6fed", text: "#8a5cf6", image: "#1fa873", file: "#e8832f", link: "#4d8bff" };
function boardColor(b) {
  if (b.kind === "notice") return b.subject_color || BOARD_KIND_COLORS.notice;
  return BOARD_KIND_COLORS[b.kind] || "#8a94a6";
}

function boardItemStyle(b) {
  let s = `left:${b.x}px;top:${b.y}px;width:${b.w}px;height:${b.h}px;z-index:${b.z};--cat-color:${boardColor(b)};--bi-fs:${b.font_size || 28}px`;
  if (b.bg_color) s += `;--bi-bg:${b.bg_color}`;
  if (b.text_color) s += `;--bi-fg:${b.text_color}`;
  if (b.highlight_color) s += `;--hl-color:${b.highlight_color}`;
  return s;
}

function biIcon(attr, id, icon, title) {
  return `<button class="bi-icon" data-${attr}="${id}" title="${title}"><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="${ICONS[icon]}"/></svg></button>`;
}

// 依 data-crop（归一化 l,t,r,b）把图片子矩形拉伸铺满容器；整图时用 cover 不拉伸
function applyCrop(imgEl) {
  if (!imgEl) return;
  const body = imgEl.parentElement;
  if (!body) return;
  const [l, t, r, b] = String(imgEl.dataset.crop || "0,0,1,1").split(",").map(Number);
  const cw = body.clientWidth, ch = body.clientHeight;
  if (!cw || !ch) return;
  const full = l <= 0.0001 && t <= 0.0001 && r >= 0.9999 && b >= 0.9999;
  imgEl.style.position = "absolute";
  if (full) {
    imgEl.style.width = "";
    imgEl.style.height = "";
    imgEl.style.left = "0";
    imgEl.style.top = "0";
    imgEl.style.objectFit = "cover";
    imgEl.style.objectPosition = "50% 50%";
    return;
  }
  const w = Math.max(1e-4, r - l), h = Math.max(1e-4, b - t);
  imgEl.style.objectFit = "fill";
  imgEl.style.width = (cw / w) + "px";
  imgEl.style.height = (ch / h) + "px";
  imgEl.style.left = (-(l * cw / w)) + "px";
  imgEl.style.top = (-(t * ch / h)) + "px";
}

// 图片卡应有的宽高比：裁切区域比例 × 原图像素比。盒子比例与之相等时 applyCrop 不变形。
function imageAspect(b) {
  const d = state.imgDims[b.attachment_id];
  if (!d || !d.w || !d.h) return b.h ? b.w / b.h : 1;
  const l = b.crop_l ?? 0, t = b.crop_t ?? 0, r = b.crop_r ?? 1, bb = b.crop_b ?? 1;
  const cw = Math.max(1e-4, r - l), ch = Math.max(1e-4, bb - t);
  return (cw * d.w) / (ch * d.h);
}

// 图片按原始比例回正：保留宽度，按比例算高度；比例已一致则不动
function snapImageItem(b, imgEl) {
  if (!imgEl || !imgEl.naturalWidth || !imgEl.naturalHeight) return;
  state.imgDims[b.attachment_id] = { w: imgEl.naturalWidth, h: imgEl.naturalHeight };
  const aspect = imageAspect(b);
  if (Math.abs(b.w / b.h - aspect) <= 0.02) return;
  b.h = Math.round(b.w / aspect);
  const el = imgEl.closest(".board-item");
  if (el) el.style.height = b.h + "px";
  applyCrop(imgEl);
  saveBoardItem(b.id, { h: b.h });
}

function applyPan() {
  const inner = $("#canvas-inner");
  if (inner) inner.style.transform = `translate(${state.boardPan.x}px, ${state.boardPan.y}px)`;
}

function syncWindowBtn() {
  const btn = $("#bc-window");
  if (!btn) return;
  // 窗口化时显示「进入全屏」（双箭头向外），全屏时显示「退出全屏」（双箭头向中心）
  const icon = state.boardWindowed ? "expand" : "collapse";
  btn.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="${ICONS[icon]}"/></svg>`;
  btn.title = state.boardWindowed ? "进入全屏（铺满显示器）" : "退出全屏（窗口化，留出任务栏）";
}

async function enterBoard() {
  state.boardMode = true;
  state.boardPan = { x: 0, y: 0 };
  applyPan();
  try { await api("/api/window/fullscreen", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ fullscreen: true, windowed: state.boardWindowed }) }); } catch (e) {}
  syncWindowBtn();
  $("#board").hidden = true;
  $("#compose").hidden = true;
  $(".control-bar").style.display = "none";
  $("#board-canvas").hidden = false;
  $("#board-side").classList.remove("collapsed");
  $("#side-collapse").textContent = "›";
  boardSig = null; // 重新进入看板必须重建一次画布
  await loadAll();
  await loadBoard();
  renderBoardSidebar();
}

async function exitBoard() {
  state.boardMode = false;
  state.dragging = false;
  try { await api("/api/window/fullscreen", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ fullscreen: false }) }); } catch (e) {}
  $("#board-canvas").hidden = true;
  $("#board").hidden = false;
  $(".control-bar").style.display = "";
  await loadAll();
}

// 画布数据签名：轮询回来的数据没变就不重建 DOM，避免图片反复重载/重排
let boardSig = null;

async function loadBoard() {
  try {
    const items = await api("/api/board");
    const sig = JSON.stringify(items);
    if (sig === boardSig) return;
    boardSig = sig;
    state.boardItems = items;
    renderBoardCanvas();
  } catch (e) { console.error("加载看板失败", e); }
}

function boardItemHtml(b) {
  const style = boardItemStyle(b);
  const del = biIcon("del", b.id, "trash", "删除（通知放回列表）");
  const styleBtn = biIcon("bstyle", b.id, "style", "修改样式");
  const toolbar = (...btns) => `<div class="bi-toolbar">${btns.join("")}</div>`;

  if (b.kind === "image") {
    const crop = biIcon("bcrop", b.id, "crop", "裁切");
    const ocr = `<button class="bi-icon" data-ocr="${b.attachment_id}" title="OCR 识别文字">OCR</button>`;
    const cl = b.crop_l ?? 0, ct = b.crop_t ?? 0, cr = b.crop_r ?? 1, cb = b.crop_b ?? 1;
    return `<div class="board-item image" data-id="${b.id}" data-att="${b.attachment_id}" style="${style}">
      <div class="bi-body bi-img-body"><img class="bi-img" src="/api/attachments/${b.attachment_id}/file" decoding="async" draggable="false" alt="${escapeHtml(b.file_name || '')}" data-crop="${cl},${ct},${cr},${cb}" /></div>
      ${toolbar(crop, ocr, del)}
      <div class="resize-handle" data-resize="${b.id}"></div>
    </div>`;
  }

  if (b.kind === "file") {
    return `<div class="board-item file" data-id="${b.id}" style="${style}">
      <div class="bi-body bi-file-body"><span class="bi-file" data-open="${b.attachment_id}">${aicon("attach")} ${escapeHtml(b.file_name || "文件")}</span></div>
      ${toolbar(del)}
      <div class="resize-handle" data-resize="${b.id}"></div>
    </div>`;
  }

  if (b.kind === "link") {
    return `<div class="board-item link" data-id="${b.id}" style="${style}">
      <div class="bi-body"><div class="bi-text bi-link" data-open-link="${b.id}" style="font-size:${b.font_size || 28}px">🔗 <span>${escapeHtml(b.text || "")}</span></div></div>
      ${toolbar(styleBtn, del)}
      <div class="resize-handle" data-resize="${b.id}"></div>
    </div>`;
  }

  // notice / text
  const editable = b.kind === "text";
  const showOrig = b.kind === "notice" && !!state.boardOrig[b.id];
  const text = b.kind === "text"
    ? (b.text || "")
    : (showOrig ? (b.original_text || "") : (b.summary || b.original_text || ""));
  const bodyHtml = editable ? escapeHtml(text) : highlightHtml(text, b.highlight_spans || []);
  let filesHtml = "";
  if (b.kind === "notice" && b.files && b.files.length) {
    filesHtml = `<div class="bi-files">` + b.files.map((f) =>
      `<span class="bi-file" data-open="${f.id}">${aicon("attach")} ${escapeHtml(f.file_name)}</span>`).join("") + `</div>`;
  }
  const editBtn = b.kind === "notice" ? biIcon("bedit", b.id, "edit", "修改通知内容") : "";
  const viewBtn = (b.kind === "notice" && b.summary)
    ? biIcon("bview", b.id, "doc", showOrig ? "返回概括" : "展示原文")
    : "";
  const noticeAttr = b.kind === "notice" ? ` data-notice="${b.notice_id}"` : "";
  let titleHtml = "";
  if (b.kind === "notice") {
    const subj = b.subject_name && b.subject_name !== "未分类"
      ? `<span class="bi-subj">${escapeHtml(b.subject_name)}</span>` : "";
    titleHtml = `<div class="bi-title"><span class="bi-cat">${escapeHtml(b.category || "")}</span>${subj}</div>`;
  } else if (b.kind === "text") {
    // 文本卡正文是 contenteditable，拖动改用标题栏把手
    titleHtml = `<div class="bi-title bi-drag-bar" title="拖动卡片">⠿ 文本</div>`;
  }
  return `<div class="board-item ${b.kind}" data-id="${b.id}"${noticeAttr} style="${style}">
    <div class="bi-body">
      ${titleHtml}
      <div class="bi-text" ${editable ? 'contenteditable="true"' : ""} style="font-size:${b.font_size || 28}px">${bodyHtml}</div>
      ${filesHtml}
    </div>
    ${toolbar(editBtn, styleBtn, viewBtn, del)}
    <div class="resize-handle" data-resize="${b.id}"></div>
  </div>`;
}

function renderBoardCanvas() {
  const c = $("#canvas-inner");
  c.innerHTML = state.boardItems.map(boardItemHtml).join("");
  c.querySelectorAll(".bi-img").forEach((img) => {
    const el = img.closest(".board-item");
    const b = el ? state.boardItems.find((x) => x.id === Number(el.dataset.id)) : null;
    const run = () => {
      if (b && b.kind === "image") snapImageItem(b, img);
      applyCrop(img);
    };
    if (img.complete) run(); else img.addEventListener("load", run, { once: true });
  });
  c.querySelectorAll(".board-item").forEach((el) => {
    const id = Number(el.dataset.id);
    const b = state.boardItems.find((x) => x.id === id);
    if (!b) return;
    bindBoardDrag(el, id);
    bindBoardResize(el, id);
    if (b.kind === "text") bindTextEdit(el, id);
  });
  const bind = (sel, fn) => c.querySelectorAll(sel).forEach((el) =>
    el.addEventListener("click", (e) => { e.stopPropagation(); fn(el); }));
  bind("[data-del]", (el) => deleteBoardItem(Number(el.dataset.del)));
  bind("[data-bstyle]", (el) => openBoardStyle(Number(el.dataset.bstyle)));
  bind("[data-bedit]", (el) => {
    const it = state.boardItems.find((x) => x.id === Number(el.dataset.bedit));
    if (it) openEdit(it.notice_id, loadBoard);
  });
  bind("[data-bview]", (el) => toggleBoardOrig(Number(el.dataset.bview)));
  bind("[data-bcrop]", (el) => openImageCrop(Number(el.dataset.bcrop)));
  bind("[data-ocr]", (el) => ocrImage(Number(el.closest(".board-item").dataset.id), Number(el.dataset.ocr)));
  bind("[data-open]", (el) => openAttachment(Number(el.dataset.open)));
  bind("[data-open-link]", (el) => {
    const it = state.boardItems.find((x) => x.id === Number(el.dataset.openLink));
    if (it && it.text) openLink(it.text);
  });
}

function bringToFront(id) {
  const maxZ = state.boardItems.reduce((m, b) => Math.max(m, b.z || 0), 0) + 1;
  const item = state.boardItems.find((b) => b.id === id);
  if (item) item.z = maxZ;
  const el = $("#canvas-inner").querySelector(`.board-item[data-id="${id}"]`);
  if (el) el.style.zIndex = maxZ;
  saveBoardItem(id, { z: maxZ });
}

function saveBoardItem(id, body) {
  api(`/api/board/items/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  }).catch((e) => console.error("保存便签失败", e));
}

function hitBoardItem(cx, cy, excludeId) {
  let hit = null;
  for (const b of state.boardItems) {
    if (b.id === excludeId) continue;
    if (cx >= b.x && cx <= b.x + b.w && cy >= b.y && cy <= b.y + b.h) {
      if (!hit || (b.z || 0) > (hit.z || 0)) hit = b;
    }
  }
  return hit;
}

// 通知拖入画布的默认尺寸：宽≈画布半宽，高随内容估算
function noticeCardSize(noticeId) {
  const n = (state.notices || []).find((x) => x.id === noticeId);
  const dispText = n ? (n.summary || n.original_text || "") : "";
  const c = $("#canvas");
  const cw = c.clientWidth, ch = c.clientHeight;
  const w = Math.max(280, Math.round(cw / 2));
  const fs = 28;
  const charsPerLine = Math.max(10, Math.floor((w - 28) / fs));
  const lines = Math.max(1, Math.ceil(dispText.length / charsPerLine));
  const h = Math.min(Math.max(160, Math.round(lines * fs * 1.5 + 92)), Math.max(160, ch - 40));
  return { w, h };
}

// 可并入/挂载的源→目标：通知/文本/链接/文件 → 通知（图片不参与）
function mergeTargetFor(srcKind, target) {
  if (!target) return null;
  if (srcKind === "notice" || srcKind === "text" || srcKind === "link" || srcKind === "file") {
    return target.kind === "notice" ? target : null;
  }
  return null;
}

// 指针须落在目标卡中央 50%×50% 的小落区内才确认合并
function inMergeZone(target, cx, cy) {
  if (!target) return false;
  return cx >= target.x + target.w * 0.25 && cx <= target.x + target.w * 0.75
      && cy >= target.y + target.h * 0.25 && cy <= target.y + target.h * 0.75;
}

let mergeHoverEl = null;
let mergeZoneEl = null;
// 小落区浮层画在所有卡片之上（拖动中的卡片可能盖住目标卡中央）
function showMergeZone(target) {
  if (!target) { if (mergeZoneEl) mergeZoneEl.hidden = true; return; }
  if (!mergeZoneEl) {
    mergeZoneEl = document.createElement("div");
    mergeZoneEl.id = "merge-zone-overlay";
    document.body.appendChild(mergeZoneEl);
  }
  const r = $("#canvas").getBoundingClientRect();
  mergeZoneEl.style.left = (r.left + state.boardPan.x + target.x + target.w * 0.25) + "px";
  mergeZoneEl.style.top = (r.top + state.boardPan.y + target.y + target.h * 0.25) + "px";
  mergeZoneEl.style.width = (target.w * 0.5) + "px";
  mergeZoneEl.style.height = (target.h * 0.5) + "px";
  mergeZoneEl.hidden = false;
}
function setMergeHover(el, target) {
  if (mergeHoverEl !== el) {
    if (mergeHoverEl) mergeHoverEl.classList.remove("merge-target");
    mergeHoverEl = el;
    if (el) el.classList.add("merge-target");
  }
  showMergeZone(el ? target : null);
}
function clearMergeHover() { setMergeHover(null, null); }

async function boardMerge(src, target) {
  try {
    await api(`/api/notices/${src.notice_id}/merge-into/${target.notice_id}`, { method: "POST" });
    await loadAll();
    await loadBoard();
    renderBoardSidebar();
  } catch (e) { alert("合并失败：" + e.message); }
}

async function boardMergeCard(item, target) {
  try {
    await api(`/api/board/items/${item.id}/merge-into/${target.notice_id}`, { method: "POST" });
    await loadAll();
    await loadBoard();
    renderBoardSidebar();
  } catch (e) { alert("合并失败：" + e.message); }
}

async function boardMountFile(item, target) {
  try {
    await api(`/api/board/items/${item.id}/mount-into/${target.notice_id}`, { method: "POST" });
    await loadAll();
    await loadBoard();
    renderBoardSidebar();
  } catch (e) { alert("挂载失败：" + e.message); }
}

function bindBoardDrag(itemEl, id) {
  itemEl.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    if (e.target.closest("button, .bi-icon, .resize-handle, [contenteditable='true']")) return;
    e.preventDefault();
    // 指针捕获会把后续 click 重定向到整卡，内层链接/附件 chip 的 click 收不到；
    // 记下落点，未拖动时自行分发打开。
    const downTarget = e.target;
    const orig = state.boardItems.find((b) => b.id === id);
    if (!orig) return;
    const startX = e.clientX, startY = e.clientY;
    let moved = false;
    bringToFront(id);
    state.dragging = true;
    itemEl.setPointerCapture(e.pointerId);
    const onMove = (ev) => {
      if (Math.abs(ev.clientX - startX) + Math.abs(ev.clientY - startY) > 3) moved = true;
      itemEl.style.left = (orig.x + (ev.clientX - startX)) + "px";
      itemEl.style.top = (orig.y + (ev.clientY - startY)) + "px";
      if (!moved) return;
      const rect = $("#canvas").getBoundingClientRect();
      const cx = ev.clientX - rect.left - state.boardPan.x;
      const cy = ev.clientY - rect.top - state.boardPan.y;
      const t = mergeTargetFor(orig.kind, hitBoardItem(cx, cy, id));
      setMergeHover(t ? $("#canvas-inner").querySelector(`.board-item[data-id="${t.id}"]`) : null, t);
    };
    const onUp = async (ev) => {
      try { itemEl.releasePointerCapture(e.pointerId); } catch (err) {}
      itemEl.removeEventListener("pointermove", onMove);
      itemEl.removeEventListener("pointerup", onUp);
      state.dragging = false;
      clearMergeHover();
      const nx = Math.max(0, orig.x + (ev.clientX - startX));
      const ny = Math.max(0, orig.y + (ev.clientY - startY));
      orig.x = nx; orig.y = ny;
      if (!moved) {
        itemEl.style.left = orig.x + "px"; itemEl.style.top = orig.y + "px";
        const linkEl = downTarget.closest("[data-open-link]");
        const attEl = downTarget.closest("[data-open]");
        const navBtn = downTarget.closest("button, .bi-icon, .resize-handle");
        if (!navBtn) {
          if (linkEl) {
            const it = state.boardItems.find((x) => x.id === Number(linkEl.dataset.openLink));
            if (it && it.text) { suppressClickUntil = performance.now() + 200; openLink(it.text); }
          } else if (attEl) {
            suppressClickUntil = performance.now() + 200;
            openAttachment(Number(attEl.dataset.open));
          }
        }
        return;
      }
      suppressClickUntil = performance.now() + 400; // 拖完别误触链接/附件
      // 拖到另一张通知卡中央小落区才合并：通知→通知；文本/链接→通知
      const rect = $("#canvas").getBoundingClientRect();
      const cx = ev.clientX - rect.left - state.boardPan.x;
      const cy = ev.clientY - rect.top - state.boardPan.y;
      const target = mergeTargetFor(orig.kind, hitBoardItem(cx, cy, id));
      if (target && inMergeZone(target, cx, cy)) {
        if (orig.kind === "notice") { await boardMerge(orig, target); return; }
        if (orig.kind === "text" || orig.kind === "link") { await boardMergeCard(orig, target); return; }
        if (orig.kind === "file") { await boardMountFile(orig, target); return; }
      }
      saveBoardItem(id, { x: nx, y: ny });
    };
    itemEl.addEventListener("pointermove", onMove);
    itemEl.addEventListener("pointerup", onUp);
  });
}

function bindBoardResize(itemEl, id) {
  const handle = itemEl.querySelector(".resize-handle");
  if (!handle) return;
  handle.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.stopPropagation();
    e.preventDefault();
    const orig = state.boardItems.find((b) => b.id === id);
    if (!orig) return;
    const startX = e.clientX, startY = e.clientY;
    const aspect = orig.kind === "image" ? imageAspect(orig) : 0;
    // 图片卡锁比例：宽为准算高，最小高不足时反推宽
    const sizeAt = (dx) => {
      if (!aspect) return null;
      let nw = Math.max(120, orig.w + dx);
      let nh = nw / aspect;
      if (nh < 80) { nh = 80; nw = nh * aspect; }
      return { w: nw, h: nh };
    };
    bringToFront(id);
    state.dragging = true;
    handle.setPointerCapture(e.pointerId);
    const onMove = (ev) => {
      const locked = sizeAt(ev.clientX - startX);
      const nw = locked ? locked.w : Math.max(120, orig.w + (ev.clientX - startX));
      const nh = locked ? locked.h : Math.max(80, orig.h + (ev.clientY - startY));
      itemEl.style.width = nw + "px";
      itemEl.style.height = nh + "px";
      const img = itemEl.querySelector(".bi-img");
      if (img) applyCrop(img);
    };
    const onUp = (ev) => {
      handle.releasePointerCapture(e.pointerId);
      handle.removeEventListener("pointermove", onMove);
      handle.removeEventListener("pointerup", onUp);
      state.dragging = false;
      const locked = sizeAt(ev.clientX - startX);
      const nw = locked ? locked.w : Math.max(120, orig.w + (ev.clientX - startX));
      const nh = locked ? locked.h : Math.max(80, orig.h + (ev.clientY - startY));
      orig.w = nw; orig.h = nh;
      saveBoardItem(id, { w: nw, h: nh });
    };
    handle.addEventListener("pointermove", onMove);
    handle.addEventListener("pointerup", onUp);
  });
}

function bindTextEdit(itemEl, id) {
  const txt = itemEl.querySelector(".bi-text");
  if (!txt) return;
  txt.addEventListener("blur", () => {
    const val = txt.innerText;
    const item = state.boardItems.find((b) => b.id === id);
    if (item) item.text = val;
    saveBoardItem(id, { text: val });
  });
}

function fallbackCopy(text) {
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand("copy"); } catch (e) {}
  ta.remove();
}

function copyToClipboard(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).catch(() => fallbackCopy(text));
  } else fallbackCopy(text);
}

// OCR：先弹「识别中」，再把结果放进可编辑弹窗（复制 / 编辑 / 添加为卡片）
async function ocrImage(itemId, attachmentId) {
  openModal("文字识别", `<div id="ocr-status">识别中…</div>`,
    `<button class="btn btn-ghost" id="ocr-close">关闭</button>`);
  $("#ocr-close").addEventListener("click", closeModal);
  let text = "";
  try {
    const r = await api(`/api/attachments/${attachmentId}/ocr`, { method: "POST" });
    if (!r.ok) throw new Error(r.note || r.text || "识别失败");
    text = r.text || "";
  } catch (e) {
    const st = $("#ocr-status");
    if (st) st.innerHTML = `<div style="color:var(--red);">识别失败：${escapeHtml(e.message)}</div>`;
    return;
  }
  if (!text.trim()) {
    const st = $("#ocr-status");
    if (st) st.textContent = "未识别到文字";
    return;
  }
  openModal("文字识别",
    `<textarea id="ocr-text" style="width:100%;min-height:220px;resize:vertical;padding:10px;border:1px solid var(--border);border-radius:8px;background:transparent;color:var(--text);font:inherit;"></textarea>`,
    `<button class="btn btn-ghost" id="ocr-copy">复制</button>
     <button class="btn btn-primary" id="ocr-card">添加为卡片</button>
     <button class="btn btn-ghost" id="ocr-close2">关闭</button>`);
  $("#ocr-text").value = text;
  $("#ocr-copy").addEventListener("click", () => copyToClipboard($("#ocr-text").value));
  $("#ocr-card").addEventListener("click", async () => {
    const val = $("#ocr-text").value;
    if (!val.trim()) return;
    const item = state.boardItems.find((b) => b.id === itemId);
    const x = item ? item.x + 24 : 60;
    const y = item ? item.y + 24 : 60;
    closeModal();
    try {
      await api("/api/board/items", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind: "text", text: val, x, y }),
      });
      await loadBoard();
    } catch (e) { alert("添加失败：" + e.message); }
  });
  $("#ocr-close2").addEventListener("click", closeModal);
}

async function deleteBoardItem(id) {
  try {
    await api(`/api/board/items/${id}`, { method: "DELETE" });
    state.boardItems = state.boardItems.filter((b) => b.id !== id);
    const el = $("#canvas-inner").querySelector(`.board-item[data-id="${id}"]`);
    if (el) el.remove();
    renderBoardSidebar();
  } catch (e) { alert("删除失败：" + e.message); }
}

function canvasCenter() {
  const c = $("#canvas");
  return {
    x: Math.max(0, c.clientWidth / 2 - state.boardPan.x - 160),
    y: Math.max(0, c.clientHeight / 2 - state.boardPan.y - 90),
  };
}

async function addBoardText() {
  const pos = canvasCenter();
  try {
    const r = await api("/api/board/items", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind: "text", text: "", x: pos.x, y: pos.y }),
    });
    await loadBoard();
    renderBoardSidebar();
    const el = $("#canvas-inner").querySelector(`.board-item[data-id="${r.id}"] .bi-text`);
    if (el) el.focus();
  } catch (e) { alert("新增失败：" + e.message); }
}

// 「文件」按钮：选本机文件（同「图片」按钮），上传为附件并生成文件卡（可再拖到通知挂载）
async function addBoardFileInput(fileList) {
  const pos = canvasCenter();
  let n = 0;
  for (const file of fileList) {
    const fd = new FormData();
    fd.append("file", file);
    try {
      const a = await api("/api/attachments", { method: "POST", body: fd });
      await api("/api/board/items", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind: "file", attachment_id: a.id, x: pos.x + n * 30, y: pos.y + n * 30 }),
      });
      n++;
    } catch (e) { alert("上传 " + file.name + " 失败：" + e.message); }
  }
  await loadBoard();
  renderBoardSidebar();
}

async function addBoardImage(fileList) {
  const pos = canvasCenter();
  let n = 0;
  for (const file of fileList) {
    const fd = new FormData();
    fd.append("file", file);
    try {
      const a = await api("/api/attachments", { method: "POST", body: fd });
      await api("/api/board/items", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind: "image", attachment_id: a.id, x: pos.x + n * 30, y: pos.y + n * 30 }),
      });
      n++;
    } catch (e) { alert("上传 " + file.name + " 失败：" + e.message); }
  }
  await loadBoard();
  renderBoardSidebar();
}

function toggleBoardOrig(itemId) {
  state.boardOrig[itemId] = !state.boardOrig[itemId];
  renderBoardCanvas();
}

function openBoardStyle(itemId) {
  const it = state.boardItems.find((b) => b.id === itemId);
  if (!it) return;
  const curText = it.kind === "text"
    ? (it.text || "")
    : (state.boardOrig[itemId] ? (it.original_text || "") : (it.summary || it.original_text || ""));
  let spans = (it.highlight_spans || []).slice();
  const theme = state.meta.theme || {};
  // 默认取主题卡片背景/文字色；用户未改则保持 null（跟随主题）
  const bg = it.bg_color || theme.card_bg || "#232c3d";
  const fg = it.text_color || theme.text || "#f2f4f7";
  const fs = it.font_size || 28;
  const hl = it.highlight_color || "#7c3aed";
  openModal("修改样式",
    `<div class="form-row">
       <div class="form-field"><label>背景色</label><input type="color" id="bs-bg" value="${bg}" /></div>
       <div class="form-field"><label>字号</label><input type="number" id="bs-fs" min="12" max="96" value="${fs}" /></div>
       <div class="form-field"><label>字体色</label><input type="color" id="bs-fg" value="${fg}" /></div>
       <div class="form-field"><label>高亮色</label><input type="color" id="bs-hl" value="${hl}" /></div>
     </div>
     <div class="field-label" style="margin-top:10px;">框选文字高亮</div>
     <p class="identity-hint">在下方文字中选中一段，点「高亮选区」。</p>
     <pre id="bs-text" style="--hl-color:${hl};white-space:pre-wrap;user-select:text;max-height:160px;overflow:auto;padding:8px;border:1px solid var(--border);border-radius:8px;">${highlightHtml(curText, spans)}</pre>
     <div style="display:flex;gap:8px;margin-top:8px;align-items:center;">
       <button class="btn btn-sm btn-ghost" id="bs-mark">高亮选区</button>
       <button class="btn btn-sm btn-ghost" id="bs-clearhl">取消高亮</button>
       <span id="bs-hl-info" style="font-size:12px;color:var(--text-dim);"></span>
     </div>`,
    `<button class="btn btn-ghost" id="bs-cancel">取消</button><button class="btn btn-primary" id="bs-save">保存</button>`
  );
  const info = () => { $("#bs-hl-info").textContent = spans.length ? `已高亮 ${spans.length} 段` : ""; };
  info();
  const dirty = { bg: false, fg: false, hl: false };
  $("#bs-bg").addEventListener("input", () => { dirty.bg = true; });
  $("#bs-fg").addEventListener("input", () => { dirty.fg = true; });
  $("#bs-hl").addEventListener("input", () => {
    dirty.hl = true;
    const pre = $("#bs-text");
    if (pre) pre.style.setProperty("--hl-color", $("#bs-hl").value); // 即时预览
  });
  // 按钮 mousedown 会抢焦点并清掉 <pre> 内的选区：先 preventDefault 并在 mousedown 时快照范围
  let selRange = null;
  $("#bs-mark").addEventListener("mousedown", (e) => {
    e.preventDefault();
    const sel = window.getSelection();
    if (sel && sel.rangeCount > 0) selRange = sel.getRangeAt(0).cloneRange();
  });
  $("#bs-mark").addEventListener("click", () => {
    const pre = $("#bs-text");
    const range = selRange;
    if (!range || !pre.contains(range.startContainer)) { alert("请先在文字中选中一段"); return; }
    const preRange = document.createRange();
    preRange.selectNodeContents(pre);
    preRange.setEnd(range.startContainer, range.startOffset);
    const start = preRange.toString().length;
    const end = start + range.toString().length;
    if (end > start) {
      spans.push([start, end]);
      spans.sort((a, b) => a[0] - b[0]);
      info();
      pre.innerHTML = highlightHtml(curText, spans); // 即时显示高亮
    }
    selRange = null;
  });
  $("#bs-clearhl").addEventListener("click", () => {
    spans = [];
    info();
    $("#bs-text").innerHTML = escapeHtml(curText);
  });
  $("#bs-cancel").addEventListener("click", closeModal);
  $("#bs-save").addEventListener("click", async () => {
    const body = { font_size: Number($("#bs-fs").value) || 28, highlight_spans: spans };
    if (dirty.bg) body.bg_color = $("#bs-bg").value;  // 只有改过才写入，否则跟随主题
    if (dirty.fg) body.text_color = $("#bs-fg").value;
    if (dirty.hl) body.highlight_color = $("#bs-hl").value;
    closeModal();
    try {
      await api(`/api/board/items/${itemId}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      await loadBoard();
    } catch (e) { alert("保存样式失败：" + e.message); }
  });
}

function openImageCrop(itemId) {
  const it = state.boardItems.find((b) => b.id === itemId);
  if (!it || it.kind !== "image") return;
  const crop = { l: it.crop_l ?? 0, t: it.crop_t ?? 0, r: it.crop_r ?? 1, b: it.crop_b ?? 1 };
  const src = `/api/attachments/${it.attachment_id}/file`;
  openModal("裁切图片（拖拽四角）",
    `<div class="crop-stage" id="crop-stage">
       <img id="crop-img" src="${src}" draggable="false" alt="" />
       <div class="crop-rect" id="crop-rect">
         <span class="crop-handle" data-corner="lt"></span>
         <span class="crop-handle" data-corner="rt"></span>
         <span class="crop-handle" data-corner="rb"></span>
         <span class="crop-handle" data-corner="lb"></span>
       </div>
     </div>
     <div class="field-label" style="margin-top:10px;">预览</div>
     <div class="crop-preview"><img id="crop-prev-img" src="${src}" draggable="false" alt="" /></div>`,
    `<button class="btn btn-ghost" id="crop-reset">复原</button><span style="flex:1"></span>
     <button class="btn btn-ghost" id="crop-cancel">取消</button><button class="btn btn-primary" id="crop-save">保存</button>`
  );
  const stage = $("#crop-stage");
  const rectEl = $("#crop-rect");
  const img = $("#crop-img");
  const prevWrap = document.querySelector(".crop-preview");
  const prevImg = $("#crop-prev-img");

  const render = () => {
    const W = stage.clientWidth, H = stage.clientHeight;
    if (!W || !H) return;
    const w = Math.max(0.02, crop.r - crop.l), h = Math.max(0.02, crop.b - crop.t);
    rectEl.style.left = (crop.l * W) + "px";
    rectEl.style.top = (crop.t * H) + "px";
    rectEl.style.width = (w * W) + "px";
    rectEl.style.height = (h * H) + "px";
    // 预览：裁切子矩形拉伸铺满预览框（与卡片渲染同口径）
    const pw = prevWrap.clientWidth || 220, ph = prevWrap.clientHeight || 150;
    prevImg.style.objectFit = "fill";
    prevImg.style.width = (pw / w) + "px";
    prevImg.style.height = (ph / h) + "px";
    prevImg.style.left = (-(crop.l * pw / w)) + "px";
    prevImg.style.top = (-(crop.t * ph / h)) + "px";
  };

  rectEl.querySelectorAll(".crop-handle").forEach((hEl) => {
    hEl.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      const corner = hEl.dataset.corner;
      const box = stage.getBoundingClientRect();
      const W = stage.clientWidth, H = stage.clientHeight;
      hEl.setPointerCapture(e.pointerId);
      const onMove = (ev) => {
        const nx = Math.min(1, Math.max(0, (ev.clientX - box.left) / W));
        const ny = Math.min(1, Math.max(0, (ev.clientY - box.top) / H));
        if (corner === "lt" || corner === "lb") crop.l = Math.min(nx, crop.r - 0.02);
        else crop.r = Math.max(nx, crop.l + 0.02);
        if (corner === "lt" || corner === "rt") crop.t = Math.min(ny, crop.b - 0.02);
        else crop.b = Math.max(ny, crop.t + 0.02);
        render();
      };
      const onUp = () => {
        hEl.removeEventListener("pointermove", onMove);
        hEl.removeEventListener("pointerup", onUp);
      };
      hEl.addEventListener("pointermove", onMove);
      hEl.addEventListener("pointerup", onUp);
    });
  });

  if (img.complete) requestAnimationFrame(render);
  else img.addEventListener("load", () => requestAnimationFrame(render), { once: true });

  $("#crop-reset").addEventListener("click", () => { crop.l = 0; crop.t = 0; crop.r = 1; crop.b = 1; render(); });
  $("#crop-cancel").addEventListener("click", closeModal);
  $("#crop-save").addEventListener("click", async () => {
    // 裁切后按新裁切区域比例回正卡片高度（保留宽度），避免拉伸
    const ac = imageAspect({ attachment_id: it.attachment_id, crop_l: crop.l, crop_t: crop.t, crop_r: crop.r, crop_b: crop.b, w: it.w, h: it.h });
    const body = { crop_l: crop.l, crop_t: crop.t, crop_r: crop.r, crop_b: crop.b, h: Math.max(80, Math.round(it.w / ac)) };
    closeModal();
    try {
      await api(`/api/board/items/${itemId}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      await loadBoard();
    } catch (e) { alert("裁切失败：" + e.message); }
  });
}

function sideCardHtml(n) {
  const color = n.subject_color || catColor(n.category);
  const cls = n.read_state === "unread" ? "unread" : "";
  const showOrig = !n.summary || n.read_state === "unread";
  const text = showOrig ? (n.original_text || "") : (n.summary || n.original_text || "");
  const imgs = (n.attachments || []).filter(isImage);
  // 默认折叠：只显示「图片 N」按钮，点开才插入 <img>，避免进入看板时批量拉取历史图片
  const imgsOpen = !!state.showSideImgs[n.id];
  const imgHtml = imgs.length
    ? (imgsOpen
      ? `<div class="side-imgs">` + imgs.map((a) =>
          `<div class="side-thumb" data-drag-board="image" data-att="${a.id}" title="拖到画布放入"><img src="/api/attachments/${a.id}/file" loading="lazy" decoding="async" draggable="false" alt="${escapeHtml(a.file_name || '')}" /></div>`).join("") + `</div>
        <button class="mini-btn side-img-toggle" data-side-img-toggle="${n.id}">收起图片</button>`
      : `<button class="mini-btn side-img-toggle" data-side-img-toggle="${n.id}">${aicon("image")} 图片 ${imgs.length}</button>`)
    : "";
  return `<div class="side-card ${cls}" data-drag-board="notice" data-id="${n.id}" style="--cat-color:${color}">
    <div class="side-card-head"><span class="side-cat">${escapeHtml(n.category)}</span><span class="side-time">${fmtTime(n.received_at)}</span></div>
    <div class="side-card-text">${escapeHtml(text)}</div>
    ${imgHtml}
  </div>`;
}

function renderBoardSidebar() {
  const list = $("#side-list");
  if (!list) return;
  const placedNotice = new Set(state.boardItems.filter((b) => b.kind === "notice").map((b) => b.notice_id));
  let html = "";

  // 原图始终保留在列表里（即使已拖入/裁切），可再次拖入
  const unlinked = state.attachments || [];
  if (unlinked.length) {
    html += `<div class="side-group">未关联附件</div><div class="side-atts">`;
    // 未关联图片同样不预加载预览图：显示文件名条，拖到画布后再加载
    html += unlinked.map((a) =>
      `<div class="side-chip" data-drag-board="${isImage(a) ? "image" : "file"}" data-att="${a.id}" title="拖到画布放入">${aicon(isImage(a) ? "image" : "attach")} ${escapeHtml(a.file_name || '')}</div>`
    ).join("");
    html += `</div>`;
  }

  const pending = focusFiltered((state.notices || []).filter((n) => !placedNotice.has(n.id)));
  const unread = pending.filter((n) => n.read_state === "unread");
  const confirmed = pending.filter((n) => n.read_state !== "unread");
  const group = (title, items) => items.length
    ? `<div class="side-group">${title} · ${items.length}</div>` + items.map(sideCardHtml).join("")
    : "";
  html += group("未读", unread);
  html += group("已确认", confirmed);
  if (!html) html = `<div class="side-empty">暂无通知</div>`;
  const scrollTop = list.scrollTop;
  list.innerHTML = html;
  list.scrollTop = scrollTop;
}

function bindSideDrag(container) {
  container.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    if (e.target.closest("[data-side-img-toggle]")) return; // 折叠按钮不触发拖动
    const src = e.target.closest("[data-drag-board]");
    if (!src || !container.contains(src)) return;
    e.preventDefault();
    const kind = src.dataset.dragBoard; // notice / image / file
    const id = Number(kind === "notice" ? src.dataset.id : src.dataset.att);
    const ghost = document.createElement("div");
    ghost.className = "drag-ghost";
    ghost.innerHTML = kind === "notice" ? "⠿ 拖到画布" : `${aicon("image")} 拖到画布`;
    ghost.hidden = true;
    document.body.appendChild(ghost);
    const startX = e.clientX, startY = e.clientY;
    let active = false;
    try { src.setPointerCapture(e.pointerId); } catch (err) {}
    const onMove = (ev) => {
      if (!active && Math.abs(ev.clientX - startX) + Math.abs(ev.clientY - startY) > 8) {
        active = true;
        state.dragging = true;
        ghost.hidden = false;
        src.classList.add("dragging");
      }
      if (active) {
        ghost.style.left = ev.clientX + "px"; ghost.style.top = ev.clientY + "px";
        const rect = $("#canvas").getBoundingClientRect();
        if (ev.clientX >= rect.left && ev.clientX <= rect.right && ev.clientY >= rect.top && ev.clientY <= rect.bottom) {
          const cx = ev.clientX - rect.left - state.boardPan.x;
          const cy = ev.clientY - rect.top - state.boardPan.y;
          const t = mergeTargetFor(kind, hitBoardItem(cx, cy, -1));
          const el = t ? $("#canvas-inner").querySelector(`.board-item[data-id="${t.id}"]`) : null;
          setMergeHover(el, t);
        } else {
          setMergeHover(null, null);
        }
      }
    };
    const onUp = async (ev) => {
      try { src.releasePointerCapture(e.pointerId); } catch (err) {}
      src.removeEventListener("pointermove", onMove);
      src.removeEventListener("pointerup", onUp);
      src.classList.remove("dragging");
      ghost.remove();
      state.dragging = false;
      clearMergeHover();
      if (!active) return;
      const rect = $("#canvas").getBoundingClientRect();
      if (ev.clientX < rect.left || ev.clientX > rect.right || ev.clientY < rect.top || ev.clientY > rect.bottom) return;
      const cx = ev.clientX - rect.left - state.boardPan.x;
      const cy = ev.clientY - rect.top - state.boardPan.y;
      const target = mergeTargetFor(kind, hitBoardItem(cx, cy, -1));
      const c = $("#canvas");
      try {
        // 拖到通知中央小落区：通知→合并；文件→挂载到通知；图片不参与合并/挂载
        if (target && inMergeZone(target, cx, cy)) {
          if (kind === "notice") {
            await api(`/api/notices/${id}/merge-into/${target.notice_id}`, { method: "POST" });
            await loadAll(); await loadBoard(); renderBoardSidebar();
            return;
          }
          if (kind === "file") {
            await api(`/api/attachments/${id}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ notice_id: target.notice_id }) });
            await loadAll(); await loadBoard(); renderBoardSidebar();
            return;
          }
        }
        if (kind === "notice") {
          const { w, h } = noticeCardSize(id);
          const x = Math.min(Math.max(0, cx - 20), Math.max(0, c.clientWidth - w));
          const y = Math.min(Math.max(0, cy - 20), Math.max(0, c.clientHeight - h));
          await api("/api/board/items", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ kind: "notice", notice_id: id, x, y, w, h }),
          });
        } else {
          const x = Math.max(0, cx - 20);
          const y = Math.max(0, cy - 20);
          await api("/api/board/items", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ kind: kind === "file" ? "file" : "image", attachment_id: id, x, y }),
          });
        }
        await loadBoard();
        renderBoardSidebar();
      } catch (err) { alert("放入看板失败：" + err.message); }
    };
    src.addEventListener("pointermove", onMove);
    src.addEventListener("pointerup", onUp);
  });
}

function bindCanvasPan() {
  const c = $("#canvas");
  c.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    if (e.target.closest(".board-item, .side-collapse-float")) return;
    e.preventDefault();
    const sx = e.clientX, sy = e.clientY;
    const ox = state.boardPan.x, oy = state.boardPan.y;
    c.classList.add("panning");
    c.setPointerCapture(e.pointerId);
    const onMove = (ev) => {
      state.boardPan.x = ox + (ev.clientX - sx);
      state.boardPan.y = oy + (ev.clientY - sy);
      applyPan();
    };
    const onUp = (ev) => {
      try { c.releasePointerCapture(e.pointerId); } catch (err) {}
      c.classList.remove("panning");
      c.removeEventListener("pointermove", onMove);
      c.removeEventListener("pointerup", onUp);
    };
    c.addEventListener("pointermove", onMove);
    c.addEventListener("pointerup", onUp);
  });
}

function toggleSideCollapsed() {
  const side = $("#board-side");
  side.classList.toggle("collapsed");
  $("#side-collapse").textContent = side.classList.contains("collapsed") ? "‹" : "›";
}

// ---------- 初始化 ----------
function bindStatic() {
  $("#btn-add").addEventListener("click", addNotice);
  $("#compose-text").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) addNotice(); });
  $("#btn-toggle-compose").addEventListener("click", () => {
    const body = $("#compose");
    body.hidden = !body.hidden;
    $("#btn-toggle-compose").textContent = body.hidden ? "＋ 添加通知" : "收起";
  });
  $("#btn-add-file").addEventListener("click", () => $("#file-input").click());
  $("#file-input").addEventListener("change", (e) => addFiles(e.target.files));

  $("#modal-close").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target === $("#modal")) closeModal(); });

  // 通知阅读浮层
  $("#dw-close").addEventListener("click", () => { $("#detail-window").hidden = true; });
  $("#dw-toggle").addEventListener("click", () => {
    detailState.showOriginal = !detailState.showOriginal;
    renderDetailWindow();
  });
  bindDetailDrag();
  bindDetailResize();
  document.querySelectorAll("#settings-modal [data-preset]").forEach((el) =>
    el.addEventListener("click", () => applyPreset(el.dataset.preset)));

  // 登录弹窗（仅开启远程访问验证时出现）
  $("#login-submit").addEventListener("click", submitLogin);
  $("#login-pass").addEventListener("keydown", (e) => { if (e.key === "Enter") submitLogin(); });
  $("#login-user").addEventListener("keydown", (e) => { if (e.key === "Enter") $("#login-pass").focus(); });

  // AI 指令
  $("#btn-ai").addEventListener("click", openAI);
  $("#ai-close").addEventListener("click", closeAI);
  $("#ai-cancel").addEventListener("click", closeAI);
  $("#ai-new").addEventListener("click", newAISession);
  $("#ai-run").addEventListener("click", runAICommand);
  $("#ai-modal").addEventListener("click", (e) => { if (e.target === $("#ai-modal")) closeAI(); });
  $("#ai-text").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) runAICommand();
  });

  // ClassIsland：本节课关闭专注 / 手动专注
  $("#btn-focus-off").addEventListener("click", closeFocus);
  $("#btn-focus-manual").addEventListener("click", toggleManualFocus);
  bindTopCardResize();
  $("#btn-classisland-test").addEventListener("click", testClassIslandPush);
  $("#btn-ring-test").addEventListener("click", testRingSound);
  $("#btn-qq-group-list").addEventListener("click", async () => {
    const btn = $("#btn-qq-group-list");
    const result = $("#qq-group-list-result");
    btn.disabled = true;
    result.textContent = "获取中…";
    try {
      const rows = await api("/api/qq/groups", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      const typed = new Set($("#set-qq-groups").value.split(/[\s,，;；]+/).filter(Boolean));
      $("#qq-group-known").innerHTML = (rows || []).map((g) =>
        `<label class="ident-head" style="height:32px;"><input type="checkbox" class="qq-group-pick" value="${g.group_id}" data-name="${escapeHtml(g.group_name || "")}" ${typed.has(String(g.group_id)) ? "checked" : ""} /> ${escapeHtml(g.group_name || "未命名群")}（${g.group_id}）</label>`
      ).join("") || `<span class="identity-hint">没有获取到群（LLOneBot 未连接？）</span>`;
      result.textContent = `共 ${(rows || []).length} 个群`;
    } catch (e) {
      result.textContent = "获取失败：" + e.message;
    } finally {
      btn.disabled = false;
    }
  });

  // 底部控制栏
  $("#btn-settings").addEventListener("click", openSettings);
  for (const id of ["#conn-alert", "#conn-alert-board"]) {
    const icon = $(id);
    if (icon) icon.addEventListener("click", openSettings);
  }
  $("#settings-close").addEventListener("click", closeSettings);
  $("#settings-cancel").addEventListener("click", closeSettings);
  $("#settings-save").addEventListener("click", saveSettings);
  document.querySelectorAll("#settings-tabs .settings-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll("#settings-tabs .settings-tab").forEach((t) => {
        t.classList.toggle("active", t === tab);
      });
      document.querySelectorAll("#settings-modal .settings-panel").forEach((p) => {
        p.hidden = p.dataset.tabPanel !== tab.dataset.tab;
      });
      const body = document.querySelector("#settings-modal .modal-body");
      if (body) body.scrollTop = 0;
    });
  });
  $("#settings-modal").addEventListener("click", (e) => { if (e.target === $("#settings-modal")) closeSettings(); });
  $("#ident-add").addEventListener("click", addIdentity);
  $("#btn-archive-run").addEventListener("click", runArchiveNow);
  $("#btn-classify").addEventListener("click", classifyNow);
  $("#btn-check-update").addEventListener("click", checkForUpdates);
  $("#btn-autostart").addEventListener("click", async () => {
    const btn = $("#btn-autostart");
    const enabling = btn.textContent === "开启开机自启动";
    try {
      const r = await api("/api/settings/autostart", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: enabling }),
      });
      btn.textContent = r.enabled ? "关闭开机自启动" : "开启开机自启动";
    } catch (e) { alert("设置开机自启动失败：" + e.message); }
  });
  $("#set-layout").addEventListener("change", async (e) => {
    try {
      await api("/api/window/layout", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ layout: e.target.value }) });
      await refreshWallpaper();
    } catch (err) {}
  });

  $("#btn-cleared").addEventListener("click", async () => {
    state.showCleared = !state.showCleared;
    $("#btn-cleared").classList.toggle("active", state.showCleared);
    if (state.showCleared) await loadCleared();
    render();
  });

  // 过往通知搜索：底部按钮打开弹窗，回车或点「搜索」触发（避免每次按键都调用模型）
  $("#btn-search").addEventListener("click", openSearchModal);
  $("#search-run").addEventListener("click", runSearch);
  $("#search-clear").addEventListener("click", clearSearch);
  $("#search-close").addEventListener("click", closeSearchModal);
  $("#search-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter") runSearch();
    else if (e.key === "Escape") { e.stopPropagation(); closeSearchModal(); }
  });
  $("#search-input").addEventListener("input", (e) => {
    if (!e.target.value.trim() && state.searchQuery) clearSearch();
  });

  $("#btn-fullscreen").addEventListener("click", () => { if (state.boardMode) exitBoard(); else enterBoard(); });

  // 画布看板（右侧可折叠列表 + 画布平移）
  $("#bc-exit").addEventListener("click", exitBoard);
  $("#bc-window").addEventListener("click", async () => {
    state.boardWindowed = !state.boardWindowed;
    syncWindowBtn();
    try {
      await api("/api/window/fullscreen", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ fullscreen: true, windowed: state.boardWindowed }),
      });
    } catch (e) { /* 保持当前状态 */ }
  });
  $("#side-collapse").addEventListener("click", toggleSideCollapsed);
  $("#bc-add-text").addEventListener("click", addBoardText);
  $("#bc-add-link").addEventListener("click", () => $("#bc-file-input").click());
  $("#bc-file-input").addEventListener("change", (e) => { addBoardFileInput(e.target.files); e.target.value = ""; });
  $("#bc-add-image").addEventListener("click", () => $("#bc-image-input").click());
  $("#bc-image-input").addEventListener("change", (e) => { addBoardImage(e.target.files); e.target.value = ""; });
  bindSideDrag($("#side-list"));
  // 侧栏「图片 N」折叠开关：展开后才渲染缩略图并加载图片
  $("#side-list").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-side-img-toggle]");
    if (!btn) return;
    const id = Number(btn.dataset.sideImgToggle);
    state.showSideImgs[id] = !state.showSideImgs[id];
    renderBoardSidebar();
  });
  bindCanvasPan();
  window.addEventListener("resize", () => {
    document.querySelectorAll("#canvas-inner .bi-img").forEach(applyCrop);
  });

  // 拖拽/长按结束后浏览器会补发 click（会误开附件），捕获阶段吞掉
  document.addEventListener("click", (e) => {
    if (performance.now() < suppressClickUntil) {
      e.preventDefault();
      e.stopPropagation();
    }
  }, true);
  // 触摸长按不弹系统菜单，交给拖拽
  document.addEventListener("contextmenu", (e) => {
    const t = e.target.closest && e.target.closest("[data-drag-att], [data-drag-notice], .sort-grip");
    if (t) e.preventDefault();
  });

  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (!$("#ai-modal").hidden) { closeAI(); return; }
    if (!$("#search-modal").hidden) { closeSearchModal(); return; }
    const dw = $("#detail-window");
    if (dw && !dw.hidden) { dw.hidden = true; return; }
    if (state.boardMode) exitBoard();
  });

  $("#btn-quit").addEventListener("click", () => api("/api/app/quit", { method: "POST" }).catch(() => {}));
}

let ringSeqSeen = null;
// ---------- 桌面壁纸半透明背景 ----------
let wallpaperImage = "";
function hideWallpaper() {
  const layer = $("#wallpaper-layer");
  const shade = $("#wallpaper-shade");
  if (layer) layer.hidden = true;
  if (shade) shade.hidden = true;
  document.body.classList.remove("wallpaper-on");
}
async function refreshWallpaper() {
  try {
    const r = await api("/api/desktop/background");
    if (!r || !r.image) throw new Error("no wallpaper");
    const layer = $("#wallpaper-layer");
    if (!layer) return;
    if (r.image !== wallpaperImage) {
      wallpaperImage = r.image;
      layer.style.backgroundImage = `url("${r.image}")`;
    }
    layer.hidden = false;
    $("#wallpaper-shade").hidden = false;
    document.body.classList.add("wallpaper-on");
  } catch (e) {
    // 无壁纸（纯色桌面）或接口不可用时退回原主题渐变
    hideWallpaper();
  }
}

async function refreshConn() {
  try {
    const s = await api("/api/status");
    // 「立即通知」：后端序号变大就本机播放提示音
    if (typeof s.ring_seq === "number") {
      if (ringSeqSeen === null) ringSeqSeen = s.ring_seq;
      else if (s.ring_seq > ringSeqSeen) { ringSeqSeen = s.ring_seq; playRingLocal(); }
    }
    const el = $("#conn-status");
    if (!el) return;
    if (s.qq_enabled === false) { el.textContent = "● QQ 已关闭"; el.className = "conn-status off"; }
    else if (s.qq_connected) { el.textContent = "● 已连接"; el.className = "conn-status on"; }
    else { el.textContent = "● 未连接"; el.className = "conn-status warn"; }
    // 自动重连停止（关闭开关或连续 3 次失败）时，顶部显示 ⚠ 图标
    const stopped = s.qq_enabled !== false && !!s.qq_reconnect_stopped;
    const title = stopped
      ? `QQ 自动重连已停止（${s.qq_auto_reconnect ? `连续失败 ${s.qq_reconnect_attempts || 3} 次` : "自动重连已关闭"}），点击打开设置`
      : "QQ 自动重连已停止";
    for (const id of ["#conn-alert", "#conn-alert-board"]) {
      const icon = $(id);
      if (!icon) continue;
      icon.hidden = !stopped;
      icon.title = title;
    }
  } catch (e) { /* 本地服务未就绪时忽略 */ }
}

async function init() {
  bindStatic();
  await checkAuth();
  await loadAll();
  setInterval(loadAll, 3000);
  pollUiEvents();
  setInterval(pollUiEvents, 1000);
  refreshConn();
  setInterval(refreshConn, 2000);
  refreshWallpaper();
  // 壁纸或窗口位置变化后同步取样；定时刷新兜底
  setInterval(refreshWallpaper, 60000);
  // 画布看板独立刷新（仅在看板模式下，且不在拖拽/编辑时）
  setInterval(() => {
    const editing = document.activeElement && document.activeElement.closest &&
      document.activeElement.closest("#canvas [contenteditable]");
    if (state.boardMode && !state.dragging && !editing) loadBoard();
  }, 5000);
}

init();
