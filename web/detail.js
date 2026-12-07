/* 独立详情窗口：/detail?id=通知ID
 * 单个系统窗口内展示一条通知，默认摘要、可切原文；图片缩略图可拖拽调大小。
 */
const IMAGE_EXT = new Set(["png", "jpg", "jpeg", "gif", "bmp", "webp", "heic"]);

const state = { detail: null, showOriginal: false, meta: { categories: {} } };

function $(sel) { return document.querySelector(sel); }

function escapeHtml(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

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

// 与看板同一套主题变量，保证配色一致
function applyTheme(theme) {
  if (!theme) return;
  const root = document.documentElement.style;
  root.setProperty("--app-bg-top", theme.bg_top || "#1c2434");
  root.setProperty("--app-bg-bottom", theme.bg_bottom || "#0b0f16");
  // 整窗即卡片：不透明，避免透出看板背景
  root.setProperty("--panel", theme.card_bg || "#232c3d");
  root.setProperty("--text", theme.text || "#f2f4f7");
  root.setProperty("--text-dim", theme.text_dim || "#ccd4de");
  root.setProperty("--accent", theme.accent || "#4d8bff");
  root.setProperty("--ui-scale", String(theme.font_scale || 1));
}

function isImage(a) {
  if (a.mime && a.mime.startsWith("image/")) return true;
  return IMAGE_EXT.has(String(a.file_type || "").toLowerCase());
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

async function api(path, options = {}) {
  const res = await fetch(path, options);
  if (!res.ok) {
    const err = await res.text().catch(() => "");
    throw new Error(`${res.status} ${err}`);
  }
  return res.json();
}

function noticeId() {
  return Number(new URLSearchParams(location.search).get("id") || 0);
}

async function loadMeta() {
  try {
    state.meta = await api("/api/meta");
    applyTheme(state.meta.theme);
  } catch (e) { /* 用默认色 */ }
}

function titleParts(n) {
  const isZhxy = n.source === "zhxy";
  return {
    type: isZhxy ? "智慧校园通知" : (n.category || "通知"),
    sub: isZhxy
      ? (n.zhxy_dept || "")
      : (n.subject_name && n.subject_name !== "未分类" ? n.subject_name : ""),
  };
}

function titleOf(n) {
  const t = titleParts(n);
  return t.sub ? `${t.type} · ${t.sub}` : t.type;
}

function render() {
  const n = state.detail;
  if (!n) return;
  const isZhxy = n.source === "zhxy";
  const color = n.subject_color || catColor(n.category);
  const sender = n.sender_display_name || n.sender_name || "";
  const zx = isZhxy ? [n.zhxy_dept, n.zhxy_notifier].filter(Boolean).join("·") : "";
  const showOrig = state.showOriginal || !n.summary;
  const textHtml = showOrig
    ? highlightHtml(n.original_text || "", n.highlight_spans)
    : escapeHtml(n.summary);

  const atts = (n.attachments || []).map((a) => {
    if (isImage(a)) {
      return `<div class="dw-img-item">
        <img class="dw-img" src="/api/attachments/${a.id}/file" alt="${escapeHtml(a.file_name || "")}" />
        <div class="dw-img-resize" data-dw-img-resize title="拖拽调整图片大小"></div>
      </div>`;
    }
    return `<div class="dw-file">
      <span class="file-link" data-open="${a.id}">📎 ${escapeHtml(a.file_name)}</span>
      ${a.ai_summary ? `<span class="file-summary">${escapeHtml(a.ai_summary)}</span>` : ""}
    </div>`;
  }).join("");

  const t = titleParts(n);
  const wmText = isZhxy ? (n.zhxy_dept || "") : (n.subject_name && n.subject_name !== "未分类" ? n.subject_name : n.category);
  document.title = `${titleOf(n)} · 通知详情`;
  document.querySelector(".dw-page").style.setProperty("--cat-color", color);
  $("#dw-title").innerHTML = t.sub
    ? `${escapeHtml(t.type)} <span class="t-sub">· ${escapeHtml(t.sub)}</span>`
    : escapeHtml(t.type);
  $("#dw-body").innerHTML = `
    ${wmText ? `<div class="dw-wm">${escapeHtml(wmText)}</div>` : ""}
    <div class="dw-text">${textHtml}</div>
    ${atts ? `<div class="dw-atts">${atts}</div>` : ""}
    <div class="dw-meta">
      <span>${fmtTime(n.received_at)}</span>
      ${sender ? `<span>${escapeHtml(sender)}</span>` : ""}
      ${n.pinned && n.read_state !== "cleared" ? `<span class="badge-pin">📌 置顶</span>` : ""}
      ${zx ? `<span class="badge-note">${escapeHtml(zx)}</span>` : ""}
    </div>`;

  const toggle = $("#dw-toggle");
  const canToggle = !!(n.summary && n.original_text && n.original_text.trim() && n.summary !== n.original_text);
  toggle.hidden = !canToggle;
  toggle.textContent = showOrig ? "摘要" : "原文";
  bindInteractions();
}

function bindInteractions() {
  document.querySelectorAll("[data-open]").forEach((el) =>
    el.addEventListener("click", () =>
      fetch(`/api/attachments/${el.dataset.open}/open`, { method: "POST" })));
  document.querySelectorAll("[data-dw-img-resize]").forEach((handle) => {
    handle.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      const img = handle.parentElement.querySelector(".dw-img");
      if (!img) return;
      const startX = e.clientX;
      const startW = img.getBoundingClientRect().width;
      handle.setPointerCapture(e.pointerId);
      const onMove = (ev) => {
        const maxW = Math.max(80, $("#dw-body").clientWidth - 48);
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

async function load() {
  await loadMeta();
  const id = noticeId();
  if (!id) {
    $("#dw-body").innerHTML = `<div class="dw-empty">缺少通知 ID</div>`;
    return;
  }
  try {
    state.detail = await api(`/api/notices/${id}`);
    state.showOriginal = !state.detail.summary;
    render();
  } catch (e) {
    $("#dw-body").innerHTML = `<div class="dw-empty">加载失败：${escapeHtml(e.message)}</div>`;
  }
}

// 无系统边框：按钮上不触发拖动
for (const el of ["#dw-toggle", "#dw-close"]) {
  $(el).addEventListener("mousedown", (e) => e.stopPropagation());
}

$("#dw-toggle").addEventListener("click", () => {
  state.showOriginal = !state.showOriginal;
  render();
});

$("#dw-close").addEventListener("click", () => {
  const api = window.pywebview && window.pywebview.api;
  if (api && api.close) api.close().catch(() => window.close());
  else window.close();
});

// 标题栏拖动窗口（自建：内置拖拽会调用 pywebview Window.move，
// 本应用的 SetWindowPos argtypes 令其抛错）
$("#dw-head").addEventListener("pointerdown", (e) => {
  if (e.button !== 0 || e.target.closest("button")) return;
  const api = window.pywebview && window.pywebview.api;
  if (!api || !api.move) return;
  e.preventDefault();
  const head = $("#dw-head");
  const startX = e.screenX, startY = e.screenY;
  const winX = window.screenX, winY = window.screenY;
  let nx = winX, ny = winY, raf = 0;
  const apply = () => { raf = 0; api.move(nx, ny); };
  const onMove = (ev) => {
    nx = winX + ev.screenX - startX;
    ny = winY + ev.screenY - startY;
    if (!raf) raf = requestAnimationFrame(apply);
  };
  const onUp = () => {
    head.releasePointerCapture(e.pointerId);
    head.removeEventListener("pointermove", onMove);
    head.removeEventListener("pointerup", onUp);
    if (raf) { cancelAnimationFrame(raf); raf = 0; }
    api.move(nx, ny);
  };
  head.setPointerCapture(e.pointerId);
  head.addEventListener("pointermove", onMove);
  head.addEventListener("pointerup", onUp);
});

// 右下角拖拽调整窗口大小（无系统边框，走 pywebview 原生 resize）
$("#dw-resize").addEventListener("pointerdown", (e) => {
  if (e.button !== 0) return;
  const api = window.pywebview && window.pywebview.api;
  if (!api || !api.resize) return;
  e.preventDefault();
  const handle = $("#dw-resize");
  const startX = e.screenX, startY = e.screenY;
  const startW = window.outerWidth, startH = window.outerHeight;
  let w = startW, h = startH, raf = 0;
  const apply = () => { raf = 0; api.resize(w, h); };
  const onMove = (ev) => {
    w = Math.max(360, startW + ev.screenX - startX);
    h = Math.max(240, startH + ev.screenY - startY);
    if (!raf) raf = requestAnimationFrame(apply);
  };
  const onUp = () => {
    handle.releasePointerCapture(e.pointerId);
    handle.removeEventListener("pointermove", onMove);
    handle.removeEventListener("pointerup", onUp);
    if (raf) { cancelAnimationFrame(raf); raf = 0; }
    api.resize(w, h);
  };
  handle.setPointerCapture(e.pointerId);
  handle.addEventListener("pointermove", onMove);
  handle.addEventListener("pointerup", onUp);
});

load();
