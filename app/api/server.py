"""FastAPI 服务：看板数据接口。

本地单用户应用，默认监听 0.0.0.0 供局域网设备访问。前端通过轮询获取最新数据。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from ..config import (
    ATTACHMENT_DIR,
    BASE_DIR,
    CATEGORIES,
    DEFAULT_THEME,
    READ_STATE_COLORS,
    config,
    effective_categories,
    get_account_identities,
    get_archive_enabled,
    get_archive_time,
    get_file_root,
    get_llonebot_settings,
    get_qq_forward,
    get_qq_group_settings,
    get_qqbot,
    get_theme,
    get_wallpaper_bg,
    sender_display_name,
    sender_is_head,
    sender_subject_name,
    set_account_identities,
    set_llonebot_settings,
    set_qq_forward,
    set_qq_group_settings,
    set_qqbot,
    set_theme,
)
from ..db.database import get_session
from ..db.models import ArchiveItem, Attachment, AuthToken, BoardItem, Notice, Subject
from ..processing import ai as ai_service
from ..processing import files as fileutil
from ..processing import pipeline
from ..scheduler.archive import run_archive_and_cleanup
from ..windows.controller import (
    apply_window,
    drop_topmost_for_external,
    find_window,
    layout_bounds,
    open_detail_window,
)

WEB_DIR = BASE_DIR / "web"

# 鉴权：token 存 SQLite（仅哈希），桌面重启后远程端不用重新登录。
TOKEN_DAYS = 30
_TOKEN_CACHE: dict[str, float] = {}
_LOGIN_FAILURES: dict[str, list[float]] = {}
_LOGIN_MAX_FAILURES = 5
_LOGIN_WINDOW_SECONDS = 60
_PBKDF2_ROUNDS = 200_000
_LOCAL_ONLY_PATHS = {
    "/api/classisland/state",
    "/api/classisland/pull",
    "/api/classisland/unread",
    "/api/classisland/ring",
    "/api/classisland/ring/ack",
    "/api/classisland/swap/pending",
    "/api/classisland/swap/ack",
}


def _request_token(request: Request) -> str:
    """从 Authorization: Bearer 或登录 cookie 取 token。"""
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.cookies.get("dashboard_token") or ""


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _token_valid(token: str) -> bool:
    """校验 token：先查内存缓存，未命中再查库；过期即删除。"""
    if not token:
        return False
    h = _token_hash(token)
    now = time.time()
    exp = _TOKEN_CACHE.get(h)
    if exp is not None:
        if exp > now:
            return True
        _TOKEN_CACHE.pop(h, None)
    try:
        with get_session() as session:
            row = session.scalar(select(AuthToken).where(AuthToken.token_hash == h))
            if row is None:
                return False
            expires = row.expires_at
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if expires.timestamp() <= now:
                session.delete(row)
                session.commit()
                return False
            _TOKEN_CACHE[h] = expires.timestamp()
            return True
    except Exception:  # noqa: BLE001
        return False


def _issue_token(username: str) -> str:
    token = os.urandom(32).hex()
    now = datetime.now(timezone.utc)
    expires = now + timedelta(days=TOKEN_DAYS)
    with get_session() as session:
        session.query(AuthToken).filter(AuthToken.expires_at < now.replace(tzinfo=None)).delete()
        session.add(AuthToken(
            token_hash=_token_hash(token),
            username=username,
            created_at=now.replace(tzinfo=None),
            expires_at=expires.replace(tzinfo=None),
        ))
        session.commit()
    _TOKEN_CACHE[_token_hash(token)] = expires.timestamp()
    return token


def _revoke_token(token: str) -> None:
    if not token:
        return
    h = _token_hash(token)
    _TOKEN_CACHE.pop(h, None)
    with get_session() as session:
        session.query(AuthToken).filter(AuthToken.token_hash == h).delete()
        session.commit()


def _revoke_all_tokens() -> None:
    _TOKEN_CACHE.clear()
    with get_session() as session:
        session.query(AuthToken).delete()
        session.commit()


def _password_hash(password: str, salt_b64: str | None = None) -> tuple[str, str]:
    salt = base64.b64decode(salt_b64) if salt_b64 else os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ROUNDS)
    return base64.b64encode(salt).decode(), base64.b64encode(digest).decode()


def _password_matches(password: str, auth_cfg: dict) -> bool:
    stored = str(auth_cfg.get("password_hash") or "")
    salt = str(auth_cfg.get("password_salt") or "")
    if stored and salt:
        try:
            _, calc = _password_hash(password, salt)
            return hmac.compare_digest(calc, stored)
        except (ValueError, TypeError):
            return False
    legacy = str(auth_cfg.get("password") or "")
    return bool(legacy) and hmac.compare_digest(password.encode(), legacy.encode())


def _upgrade_legacy_password(auth_cfg: dict) -> None:
    """旧配置里的明文密码登录成功后自动换成 PBKDF2。"""
    if auth_cfg.get("password") and not auth_cfg.get("password_hash"):
        salt, digest = _password_hash(str(auth_cfg["password"]))
        auth_cfg["password_salt"] = salt
        auth_cfg["password_hash"] = digest
        auth_cfg.pop("password", None)
        config.set("auth", auth_cfg)
        config.save()


def _client_ip(request: Request) -> str:
    forwarded = (request.headers.get("cf-connecting-ip") or "").strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


def _login_limited(ip: str) -> bool:
    now = time.monotonic()
    recent = [t for t in _LOGIN_FAILURES.get(ip, []) if now - t < _LOGIN_WINDOW_SECONDS]
    _LOGIN_FAILURES[ip] = recent
    return len(recent) >= _LOGIN_MAX_FAILURES


def _record_login_failure(ip: str) -> None:
    _LOGIN_FAILURES.setdefault(ip, []).append(time.monotonic())


def _auth_enabled() -> bool:
    return bool((config.get("auth") or {}).get("enabled"))


# ---------- 序列化 ----------

def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    # SQLite 不存时区，读回为 naive；入库时一律为 UTC，故按 UTC 解释，避免再被 astimezone 当作本地时间错移 8 小时
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


_IMAGE_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
}


def _guess_mime(path: str) -> str:
    ext = Path(path).suffix.lower()
    return _IMAGE_MIME.get(ext, "application/octet-stream")


_IMAGE_EXTS = {ext.lstrip(".") for ext in _IMAGE_MIME}


def _is_image_attachment(a: Attachment) -> bool:
    """判断附件是否为图片（优先 mime，其次扩展名）。"""
    if a.mime and a.mime.startswith("image/"):
        return True
    return (a.file_type or "").lower() in _IMAGE_EXTS


def _image_pixel_size(path: Path) -> tuple[int, int] | None:
    """读取图片像素尺寸；失败（非图片/文件缺失）返回 None。"""
    try:
        from PIL import Image

        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:  # noqa: BLE001
        return None


def _resolve_attachment_path(session, a: Attachment) -> Path | None:
    """解析附件的磁盘路径：懒下载 → 现存 file_path → 按文件名在文件根目录重定位。

    归档/外部移动后 file_path 会过期；命中重定位结果时回写数据库，后续直接可用。
    """
    if a.pending:
        from ..sources.qq import qq_source

        resolved = qq_source.resolve_pending_file(session, a)
        if resolved is None:
            return None
        session.commit()  # 懒下载回填 file_path/pending，调用方负责提交
        return Path(resolved)
    if a.file_path:
        p = Path(a.file_path)
        if p.is_file():
            return p
    located = fileutil.locate_attachment_file(
        get_file_root(), a.file_name or "", a.file_size, a.file_hash
    )
    if located is not None:
        a.file_path = str(located)
        a.archived = True
        session.commit()
        return located
    # 彻底找不到：QQ 附件保留 file_id / source_url / source_path 时尝试重新下载
    if a.source == "qq":
        from ..sources.qq import qq_source

        resolved = qq_source.resolve_pending_file(session, a)
        if resolved is not None:
            session.commit()
            return Path(resolved)
    return None


def _json_list(raw: str | None) -> list:
    if not raw:
        return []
    try:
        v = json.loads(raw)
        return v if isinstance(v, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def _subject_color(n: Notice) -> str | None:
    """学科色：数据库值 + 主题覆盖。"""
    if n.subject is None:
        return None
    overrides = (get_theme().get("subject_colors") or {})
    return overrides.get(n.subject.name) or n.subject.color


def notice_dict(n: Notice) -> dict[str, Any]:
    subject_name = n.subject.name if n.subject else None
    subject_color = _subject_color(n)
    # 智慧校园的非学科通知：用原通知部门名称展示
    if n.source == "zhxy" and subject_name in (None, "其他") and n.zhxy_dept:
        subject_name = n.zhxy_dept
        subject_color = CATEGORIES.get("智慧校园通知") or subject_color
    return {
        "id": n.id,
        "source": n.source,
        "sender_name": n.sender_name,
        "sender_display_name": (sender_display_name(n.sender_id) or n.sender_name) if n.sender_id else n.sender_name,
        "group_id": n.group_id,
        "mentioned": bool(n.mentioned),
        # 课堂专注模式：发送者学科 / 是否班主任（按学科匹配当前课程）
        "sender_subject": sender_subject_name(n.sender_id) if n.sender_id else None,
        "sender_is_head": sender_is_head(n.sender_id) if n.sender_id else False,
        "category": "智慧校园通知" if n.source == "zhxy" else n.category,
        "subject_id": n.subject_id,
        "subject_name": subject_name,
        "subject_color": subject_color,
        "summary": n.summary,
        "original_text": n.original_text,
        "read_state": n.read_state,
        # 已清除的通知不按置顶处理
        "pinned": bool(n.pinned) and n.read_state != "cleared",
        "modified": n.modified,
        "priority": n.priority,
        "due_at": _iso(n.due_at),
        "confidence": n.confidence,
        "merged_group": bool(n.merged_group),
        "merge_count": len(_json_list(n.merge_parts_json)),
        "highlight_spans": _json_list(n.highlight_spans_json),
        "zhxy_dept": n.zhxy_dept,
        "zhxy_notifier": n.zhxy_notifier,
        "expire_at": _iso(n.expire_at),
        "sort_order": n.sort_order,
        "received_at": _iso(n.received_at),
        "created_at": _iso(n.created_at),
        "updated_at": _iso(n.updated_at),
        "attachments": [{"id": a.id, "file_name": a.file_name, "file_type": a.file_type, "mime": a.mime, "ai_summary": a.ai_summary} for a in n.attachments],
        "attachment_count": len(n.attachments),
    }


def attachment_dict(a: Attachment) -> dict[str, Any]:
    return {
        "id": a.id,
        "notice_id": a.notice_id,
        "source": a.source,
        "file_name": a.file_name,
        "file_path": a.file_path,
        "file_type": a.file_type,
        "mime": a.mime,
        "ocr_text": a.content_text,
        "ai_summary": a.ai_summary,
        "subject_id": a.subject_id,
        "subject_name": a.subject.name if a.subject else None,
        "subject_color": a.subject.color if a.subject else None,
        "is_answer": a.is_answer,
        "keywords": a.keywords,
        "confidence": a.confidence,
        "archived": a.archived,
        "file_size": a.file_size,
        "pending": bool(a.pending),
        "created_at": _iso(a.created_at),
    }


def board_item_dict(session, bi: BoardItem) -> dict[str, Any]:
    """序列化一条画布便签（需在 session 上下文中调用，可惰性加载关联）。"""
    d: dict[str, Any] = {
        "id": bi.id, "kind": bi.kind,
        "x": bi.x, "y": bi.y, "w": bi.w, "h": bi.h,
        "font_size": bi.font_size, "z": bi.z,
        "bg_color": bi.bg_color,
        "text_color": bi.text_color,
        "highlight_color": bi.highlight_color,
        "highlight_spans": _json_list(bi.highlight_spans_json),
    }
    if bi.kind == "notice":
        n = session.get(Notice, bi.notice_id) if bi.notice_id else None
        if n:
            d.update({
                "notice_id": n.id,
                "summary": n.summary,
                "original_text": n.original_text,
                "subject_color": _subject_color(n),
                "subject_name": n.subject.name if n.subject else None,
                "category": n.category,
                "pinned": n.pinned,
                "priority": n.priority,
                "received_at": _iso(n.received_at),
                "files": [{"id": a.id, "file_name": a.file_name, "file_type": a.file_type}
                          for a in n.attachments if not _is_image_attachment(a)],
            })
    elif bi.kind in ("image", "file"):
        a = session.get(Attachment, bi.attachment_id) if bi.attachment_id else None
        if a:
            d.update({"attachment_id": a.id, "file_name": a.file_name})
        if bi.kind == "image":
            d.update({"crop_l": bi.crop_l, "crop_t": bi.crop_t,
                      "crop_r": bi.crop_r, "crop_b": bi.crop_b})
    else:  # text / link（link 的 URL 存 text）
        d["text"] = bi.text
    return d


def _image_card_dims(session, a: Attachment, w: float = 320.0) -> tuple[float, float]:
    """图片卡默认尺寸：宽固定，高按原图比例一次算好（避免加载后再回正）。"""
    resolved = _resolve_attachment_path(session, a)
    size = _image_pixel_size(resolved) if resolved else None
    h = round(w * size[1] / size[0], 2) if size and size[0] else 240.0
    return float(w), max(40.0, h)


def _split_notice_images(session, bi: BoardItem) -> bool:
    """把通知卡附带的图片拆成独立图片卡，挂在通知卡上方。

    已有同附件的图片卡则跳过（不重复拆）。顶部放不下时图片从 0 开始，
    通知卡顺延到图片下方。返回是否新建了图片卡。
    """
    if bi.kind != "notice" or not bi.notice_id:
        return False
    n = session.get(Notice, bi.notice_id)
    if not n:
        return False
    imgs = [a for a in n.attachments if _is_image_attachment(a)]
    if not imgs:
        return False
    existing = {v for v in session.scalars(
        select(BoardItem.attachment_id).where(BoardItem.kind == "image")
    ) if v is not None}
    imgs = [a for a in imgs if a.id not in existing]
    if not imgs:
        return False

    specs = [(a, *_image_card_dims(session, a)) for a in imgs]
    gap = 8.0
    total = sum(h for _, _, h in specs) + gap * (len(specs) - 1)
    y = bi.y - gap - total
    if y < 0:
        y = 0.0
        bi.y = total + gap  # 图片贴顶，通知卡挪到图片下方
    z = max([bi.z or 0] + [v for v in session.scalars(select(BoardItem.z)) if v is not None])
    for a, w, h in specs:
        z += 1
        session.add(BoardItem(kind="image", attachment_id=a.id, x=bi.x, y=y,
                              w=w, h=h, font_size=bi.font_size or 28, z=z))
        y += h + gap
    return True


# ---------- Schema ----------

class NoticeCreate(BaseModel):
    text: str
    category: str | None = None
    subject_id: int | None = None


class NoticeUpdate(BaseModel):
    read_state: str | None = None
    category: str | None = None
    subject_id: int | None = None
    summary: str | None = None
    original_text: str | None = None
    priority: str | None = None
    pinned: bool | None = None
    auto_reply: bool | None = None
    sort_order: float | None = None


class AttachmentLink(BaseModel):
    notice_id: int | None = None
    subject_id: int | None = None
    is_answer: bool | None = None


class SecretSet(BaseModel):
    name: str
    value: str | None = None


class IdentitySet(BaseModel):
    sender_id: str
    name: str | None = None
    subject: str | None = None
    is_head: bool = False


class LayoutSet(BaseModel):
    layout: str


class WindowFullscreen(BaseModel):
    fullscreen: bool
    windowed: bool = False


class ArchiveSet(BaseModel):
    file_root: str | None = None
    archive_time: str | None = None
    enabled: bool | None = None


class DesktopSet(BaseModel):
    wallpaper_bg: bool | None = None


class LlonebotSet(BaseModel):
    auto_reconnect: bool | None = None
    auto_restart: bool | None = None
    restart_min_interval: int | None = None
    exe_path: str | None = None


class QqGroupSet(BaseModel):
    group_whitelist: list[int | str] | None = None
    group_names: dict[str, str] | None = None


class QqForwardSet(BaseModel):
    enabled: bool | None = None
    source_sender_ids: list[str] | None = None
    target_group_id: int | None = None


class QqbotSet(BaseModel):
    enabled: bool | None = None
    app_id: str | None = None
    fallback_only: bool | None = None


class ThemeSet(BaseModel):
    bg_top: str | None = None
    bg_bottom: str | None = None
    card_bg: str | None = None
    text: str | None = None
    text_dim: str | None = None
    accent: str | None = None
    emphasis_bg: str | None = None
    unread_bg: str | None = None
    pinned_bg: str | None = None
    summon_bg: str | None = None
    zhxy_bg: str | None = None
    font_scale: float | None = None
    categories: dict[str, str] | None = None
    subject_colors: dict[str, str] | None = None


class ZhxySet(BaseModel):
    enabled: bool | None = None
    api_base: str | None = None
    mac: str | None = None
    poll_interval: int | None = None


class ClassIslandSet(BaseModel):
    enabled: bool | None = None
    data_dir: str | None = None
    profile: str | None = None
    focus_enabled: bool | None = None
    focus_qq_dnd: bool | None = None
    focus_subject_aliases: dict[str, str] | None = None
    noon_break_markers: list[str] | None = None
    mute_auto_reply_text: str | None = None
    mute_trigger_text: str | None = None
    ring_reply_text: str | None = None
    ring_sound_path: str | None = None


class ClassIslandManualFocusIn(BaseModel):
    enabled: bool


class ClassIslandStateIn(BaseModel):
    """ClassIsland 插件推送的实时课表状态（本机回环调用）。"""

    on_class: bool = False
    time_type: int | None = None
    subject_name: str | None = None
    teacher_name: str | None = None
    allowed_subjects: list[str] | None = None
    time_point_start: int | None = None
    time_point_end: int | None = None
    time_point_key: str | None = None
    plan_name: str | None = None
    break_name: str | None = None
    classes: list[dict] | None = None
    demo_hold_minutes: float | None = None


class ClassIslandSwapIn(BaseModel):
    """远程换课：把第 i 节与第 j 节互换（0 起的当天课程序号）。"""

    i: int
    j: int


class ClassIslandSetSubjectIn(BaseModel):
    """远程临时调课：把第 i 节（0 起的当天课程序号）临时改为指定学科 subject。"""

    i: int
    subject: str


class QqSetStatus(BaseModel):
    """安卓/远程切换 QQ 在线状态：dnd=请勿打扰，online=恢复在线。"""

    status: str


class AutostartSet(BaseModel):
    enabled: bool | None = None


class AuthSet(BaseModel):
    enabled: bool | None = None
    username: str | None = None
    password: str | None = None


class AuthLogin(BaseModel):
    username: str = ""
    password: str = ""


class AICommand(BaseModel):
    text: str = ""
    session_id: str | None = None  # 同一会话内保持上下文


class UIShowOriginal(BaseModel):
    notice_id: int
    show: bool | None = None  # None = 由桌面端切换


class BoardItemCreate(BaseModel):
    kind: str = "text"  # text / link / notice / image / file
    text: str | None = None
    notice_id: int | None = None
    attachment_id: int | None = None
    x: float | None = None
    y: float | None = None
    w: float | None = None
    h: float | None = None
    font_size: int | None = None
    bg_color: str | None = None
    text_color: str | None = None


class BoardItemUpdate(BaseModel):
    x: float | None = None
    y: float | None = None
    w: float | None = None
    h: float | None = None
    font_size: int | None = None
    z: int | None = None
    text: str | None = None
    bg_color: str | None = None
    text_color: str | None = None
    highlight_color: str | None = None
    highlight_spans: list | None = None
    crop_x: float | None = None
    crop_y: float | None = None
    crop_scale: float | None = None
    crop_l: float | None = None
    crop_t: float | None = None
    crop_r: float | None = None
    crop_b: float | None = None


class BoardLayoutItem(BaseModel):
    id: int
    x: float
    y: float
    w: float
    h: float
    font_size: int


class BoardLayoutSet(BaseModel):
    items: list[BoardLayoutItem]


class LinkOpen(BaseModel):
    url: str


# ---------- App ----------

def create_app() -> FastAPI:
    app = FastAPI(title="班级桌面看板", docs_url=None, redoc_url=None)
    # 本地应用，不真正需要 CORS；但 WebView2 加载的源可能被当作跨源，放开本机
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def auth_guard(request: Request, call_next):
        """开启验证后拦截 /api/*；登录与状态接口始终放行。默认关闭时直接透传。"""
        path = request.url.path
        if not path.startswith("/api/") or request.method == "OPTIONS":
            return await call_next(request)
        # 课表推送只给本机插件/自动化用。经 Cloudflare 进来的请求带 CF-Connecting-IP，直接拒绝。
        if path in _LOCAL_ONLY_PATHS:
            if request.headers.get("cf-connecting-ip"):
                return JSONResponse({"detail": "仅限本机调用"}, status_code=403)
            return await call_next(request)
        # 登录/状态接口始终放行
        if path in ("/api/auth/login", "/api/auth/status"):
            return await call_next(request)
        if not _auth_enabled():
            return await call_next(request)
        if _token_valid(_request_token(request)):
            return await call_next(request)
        return JSONResponse({"detail": "未登录"}, status_code=401)

    # 前端静态资源（WebView2 通过 http://127.0.0.1:port/ 同源加载）
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/")
    def index() -> FileResponse:
        # 禁止缓存 HTML：否则 WebView2 持久化缓存会一直用旧页面（新按钮不出现）
        return FileResponse(
            WEB_DIR / "index.html", headers={"Cache-Control": "no-store"}
        )

    @app.get("/m")
    def mobile_index() -> FileResponse:
        """手机 / 平板远程操作页。"""
        return FileResponse(
            WEB_DIR / "mobile.html", headers={"Cache-Control": "no-store"}
        )

    @app.get("/api/meta")
    def meta() -> dict[str, Any]:
        from ..version import CURRENT_VERSION

        return {
            "categories": effective_categories(),
            "read_state_colors": READ_STATE_COLORS,
            "theme": {**DEFAULT_THEME, **get_theme()},
            "version": CURRENT_VERSION,
        }

    @app.get("/api/update/check")
    def update_check(force: int = 0) -> dict[str, Any]:
        from .. import update

        return update.check(force=bool(force))

    @app.post("/api/update/install")
    def update_install() -> dict[str, Any]:
        """下载并启动替换脚本，稍后退出程序。"""
        import threading
        import time as _time

        from .. import update

        result = update.install()
        if not result.get("ok"):
            raise HTTPException(status_code=400, detail=result.get("error") or "更新失败")

        def _do_quit() -> None:
            _time.sleep(0.8)
            os._exit(0)

        threading.Thread(target=_do_quit, daemon=True).start()
        return result

    @app.get("/api/ui/events")
    def ui_events_poll(after: int = 0) -> dict[str, Any]:
        """桌面端轮询：消费远程 UI 指令（显示原文 / 打开独立窗口）。"""
        from .. import ui_events

        return ui_events.poll(after)

    @app.post("/api/ui/show-original")
    def ui_show_original(payload: UIShowOriginal) -> dict[str, Any]:
        """让桌面主屏显示/隐藏某条通知的原文（手机或 AI 调用）。"""
        from .. import ui_events

        with get_session() as session:
            if session.get(Notice, payload.notice_id) is None:
                raise HTTPException(404, "通知不存在")
        ev = ui_events.push("show_original", notice_id=payload.notice_id, show=payload.show)
        return {"ok": True, "event": ev}

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        """QQ 连接状态（前端连接指示器轮询）。"""
        from ..sources.classisland import classisland_source
        from ..sources.qq import qq_source
        from ..sources.qqbot import qqbot_source

        return {
            "qq_enabled": qq_source.enabled,
            "qq_connected": qq_source.connected,
            "qq_bot_up": qq_source.bot_up,
            "qq_logged_in": qq_source.logged_in,
            "qq_auto_reconnect": qq_source.auto_reconnect,
            "qq_reconnect_stopped": qq_source.reconnect_stopped,
            "qq_reconnect_attempts": qq_source.reconnect_attempts,
            "qqbot_enabled": qqbot_source.enabled,
            "qqbot_connected": qqbot_source.connected,
            # 前端据此判断何时播放「立即通知」提示音
            "ring_seq": classisland_source.ring_seq,
        }

    @app.get("/api/window/layout")
    def get_window_layout() -> dict[str, Any]:
        """返回当前看板布局。"""
        win = dict(config.get("window") or {})
        return {"layout": win.get("layout") or "right_half"}

    @app.post("/api/window/layout")
    def set_window_layout(payload: LayoutSet) -> dict[str, Any]:
        """切换布局：重定位窗口并保存到配置。"""
        name = payload.layout
        if name not in ("right_half", "right_quarter"):
            raise HTTPException(400, "未知布局")
        x, y, w, h = layout_bounds(name)
        hwnd = find_window("班级桌面看板")
        if hwnd:
            apply_window(hwnd, x, y, w, h)
        win = dict(config.get("window") or {})
        win["layout"] = name
        win.update({"x": x, "y": y, "w": w, "h": h})
        config.set("window", win)
        config.save()
        return {"layout": name, "x": x, "y": y, "w": w, "h": h}

    @app.post("/api/window/fullscreen")
    def set_window_fullscreen(payload: WindowFullscreen) -> dict[str, Any]:
        """进入/退出全屏看板（服务端直接操作窗口，避免依赖不稳定的 JS 桥）。"""
        from ..windows.controller import set_fullscreen_state

        ok = set_fullscreen_state(bool(payload.fullscreen), bool(payload.windowed))
        return {"fullscreen": ok, "windowed": bool(payload.windowed)}

    @app.get("/api/settings/archive")
    def get_archive_settings() -> dict[str, Any]:
        """清理设置：文件保存路径、每日清空时间、开关。"""
        return {
            "file_root": get_file_root(),
            "archive_time": get_archive_time(),
            "enabled": get_archive_enabled(),
        }

    @app.post("/api/settings/archive")
    def set_archive_settings(payload: ArchiveSet) -> dict[str, Any]:
        """保存清理设置。"""
        if payload.file_root is not None:
            config.set("file_root", payload.file_root.strip() or "")
        if payload.archive_time is not None:
            config.set("archive_time", payload.archive_time.strip() or "22:00")
        if payload.enabled is not None:
            config.set("archive_enabled", bool(payload.enabled))
        config.save()
        return {
            "file_root": get_file_root(),
            "archive_time": get_archive_time(),
            "enabled": get_archive_enabled(),
        }

    @app.post("/api/archive/run")
    def run_archive_now() -> dict[str, Any]:
        """立即执行一次通知清空（用于测试/手动触发）。"""
        return run_archive_and_cleanup(dry_run=False)

    @app.post("/api/classify")
    def classify_all() -> dict[str, Any]:
        """手动触发：对所有尚未分类学科的文件按文件名用模型分类。"""
        return {"classified": pipeline.classify_unclassified()}

    @app.post("/api/app/quit")
    def quit_app() -> dict[str, Any]:
        """退出程序：延迟片刻后结束进程（窗口 + 单实例锁一并释放）。"""
        import threading
        import time as _time

        def _do_quit() -> None:
            _time.sleep(0.3)
            os._exit(0)

        threading.Thread(target=_do_quit, daemon=True).start()
        return {"ok": True}

    @app.get("/api/settings/theme")
    def get_theme_settings() -> dict[str, Any]:
        """外观主题：全局色 + 类别色/学科色覆盖。"""
        return {**DEFAULT_THEME, **get_theme()}

    @app.post("/api/settings/theme")
    def set_theme_settings(payload: ThemeSet) -> dict[str, Any]:
        """保存外观主题（颜色值必须为 #RRGGBB）。"""
        import re as _re

        hex_re = _re.compile(r"^#[0-9a-fA-F]{6}$")
        theme = get_theme()
        for field in ("bg_top", "bg_bottom", "card_bg", "text", "text_dim", "accent",
                      "emphasis_bg", "unread_bg", "pinned_bg", "summon_bg", "zhxy_bg"):
            value = getattr(payload, field)
            if value is None:
                continue
            value = value.strip()
            if value and not hex_re.match(value):
                raise HTTPException(400, f"颜色格式错误：{field}")
            if value:
                theme[field] = value
        if payload.font_scale is not None:
            theme["font_scale"] = max(0.85, min(1.4, float(payload.font_scale)))
        for group in ("categories", "subject_colors"):
            values = getattr(payload, group)
            if values is None:
                continue
            bucket = dict(theme.get(group) or {})
            for k, v in values.items():
                v = (v or "").strip()
                if v and hex_re.match(v):
                    bucket[str(k)] = v
            theme[group] = bucket
        set_theme(theme)
        return {**DEFAULT_THEME, **theme}

    @app.get("/api/settings/zhxy")
    def get_zhxy_settings() -> dict[str, Any]:
        z = dict(config.get("zhxy") or {})
        return {
            "enabled": bool(z.get("enabled")),
            "api_base": z.get("api_base") or "https://zhxy.example.com:9853",
            "mac": z.get("mac") or "",
            "poll_interval": int(z.get("poll_interval") or 30),
        }

    @app.post("/api/settings/zhxy")
    def set_zhxy_settings(payload: ZhxySet) -> dict[str, Any]:
        z = dict(config.get("zhxy") or {})
        if payload.enabled is not None:
            z["enabled"] = bool(payload.enabled)
        if payload.api_base is not None and payload.api_base.strip():
            z["api_base"] = payload.api_base.strip()
        if payload.mac is not None:
            z["mac"] = payload.mac.strip().upper()
        if payload.poll_interval is not None:
            z["poll_interval"] = max(5, int(payload.poll_interval))
        config.set("zhxy", z)
        config.save()
        return {"ok": True}

    # ---------- ClassIsland（课表接入：下课提醒 + 课堂专注） ----------
    @app.get("/api/settings/classisland")
    def get_classisland_settings() -> dict[str, Any]:
        from ..sources.classisland import classisland_source

        return classisland_source.settings()

    @app.post("/api/settings/classisland")
    def set_classisland_settings(payload: ClassIslandSet) -> dict[str, Any]:
        from ..sources.classisland import classisland_source

        return classisland_source.update_settings(payload.model_dump(exclude_none=True))

    @app.get("/api/classisland/status")
    def classisland_status() -> dict[str, Any]:
        """当前时间点状态（上课/下课、当前课程、专注是否生效），前端轮询驱动隐藏。"""
        from ..sources.classisland import classisland_source

        return classisland_source.status()

    @app.get("/api/classisland/pull")
    def classisland_pull() -> dict[str, Any]:
        """ClassIsland 插件「获取申请」：返回上次获取以来的未确认通知。"""
        from ..sources.classisland import classisland_source

        return classisland_source.pull()

    @app.get("/api/classisland/unread")
    def classisland_unread() -> dict[str, Any]:
        """未确认通知数，供插件角标组件轮询（不推进拉取游标）。"""
        from ..sources.classisland import classisland_source

        return classisland_source.unread_count()

    @app.post("/api/classisland/state")
    def classisland_state(payload: ClassIslandStateIn) -> dict[str, Any]:
        """ClassIsland 插件状态推送：时间点 / 课程 / 上课状态（优先于读档案）。"""
        from ..sources.classisland import classisland_source

        return classisland_source.ingest_state(payload.model_dump())

    @app.post("/api/classisland/focus/override")
    def classisland_focus_override() -> dict[str, Any]:
        """本节课关闭专注模式（到下一时间点自动恢复）。"""
        from ..sources.classisland import classisland_source

        return classisland_source.set_focus_override()

    @app.post("/api/classisland/focus/manual")
    def classisland_focus_manual(payload: ClassIslandManualFocusIn) -> dict[str, Any]:
        """手动开启/退出专注（不看课表强制静音，不筛选学科）。"""
        from ..sources.classisland import classisland_source

        return classisland_source.set_manual_focus(payload.enabled)

    @app.get("/api/classisland/classes")
    def classisland_classes() -> dict[str, Any]:
        """当天课程列表（远程换课选择用）。"""
        from ..sources.classisland import classisland_source

        return classisland_source.classes_today()

    @app.get("/api/classisland/subjects")
    def classisland_subjects() -> dict[str, Any]:
        """ClassIsland 完整学科名列表（远程临时调课选学科用）。"""
        from ..sources.classisland import classisland_source

        return {"subjects": classisland_source.subject_names()}

    @app.get("/api/cloud-upload")
    def cloud_upload_get() -> dict[str, Any]:
        """云盘转存配置（密码脱敏）。"""
        from ..config import get_cloud_upload

        cfg = get_cloud_upload()
        if cfg.get("password"):
            cfg["password"] = "******"
        return cfg

    @app.put("/api/cloud-upload")
    def cloud_upload_put(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """更新云盘转存配置；worker 每条任务实时读配置，改完即生效（无需重启）。"""
        from ..config import get_cloud_upload, set_cloud_upload

        body = dict(payload or {})
        if body.get("password") == "******":
            body.pop("password", None)  # 前端回传脱敏值：保留原密码
        cfg = get_cloud_upload()
        for k in ("enabled", "url", "username", "password", "remote_dir", "timeout"):
            if k in body:
                cfg[k] = body[k]
        set_cloud_upload(cfg)
        out = dict(cfg)
        if out.get("password"):
            out["password"] = "******"
        return out

    @app.get("/api/cloud-upload/test")
    def cloud_upload_test() -> dict[str, Any]:
        """测试 WebDAV 连通性/认证（PROPFIND Depth:0），返回状态码。"""
        from ..config import get_cloud_upload

        cfg = get_cloud_upload()
        url = (cfg.get("url") or "").strip()
        if not url:
            return {"ok": False, "error": "未配置 WebDAV 地址"}
        try:
            import httpx

            user = (cfg.get("username") or "").strip()
            auth = (user, cfg.get("password") or "") if user else None
            r = httpx.request(
                "PROPFIND", url, auth=auth, headers={"Depth": "0"},
                timeout=float(cfg.get("timeout") or 30),
            )
            return {"ok": r.status_code in (200, 207), "status": r.status_code}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    @app.post("/api/classisland/swap")
    def classisland_swap(payload: ClassIslandSwapIn) -> dict[str, Any]:
        """远程换课：排队指令，由 ClassIsland 插件在下一轮询执行并回写结果。"""
        from ..sources.classisland import classisland_source

        return classisland_source.queue_swap(payload.i, payload.j)

    @app.post("/api/classisland/set-subject")
    def classisland_set_subject(payload: ClassIslandSetSubjectIn) -> dict[str, Any]:
        """远程临时调课：排队指令，由 ClassIsland 插件在下一轮询执行并回写结果。"""
        from ..sources.classisland import classisland_source

        return classisland_source.queue_set_subject(payload.i, payload.subject)

    @app.get("/api/classisland/swap/result")
    def classisland_swap_result() -> dict[str, Any]:
        """最近一次换课的执行结果（安卓端轮询）。"""
        from ..sources.classisland import classisland_source

        return classisland_source.swap_result()

    @app.get("/api/classisland/swap/pending")
    def classisland_swap_pending() -> dict[str, Any]:
        """ClassIsland 插件轮询待执行的换课指令（本机回环）。"""
        from ..sources.classisland import classisland_source

        return classisland_source.swap_pending()

    @app.post("/api/classisland/swap/ack")
    def classisland_swap_ack(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """插件回报换课执行结果（本机回环）。"""
        from ..sources.classisland import classisland_source

        body = payload or {}
        return classisland_source.swap_ack(
            body.get("swap_id"), bool(body.get("ok")), str(body.get("message") or "")
        )

    @app.post("/api/classisland/demo/notify")
    def classisland_demo_notify(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """演示：立即让 ClassIsland 展示指定（默认全部未确认）通知。"""
        from ..sources.classisland import classisland_source

        ids = (payload or {}).get("notice_ids")
        ids = [int(i) for i in ids] if isinstance(ids, list) and ids else None
        return classisland_source.show_notices(ids)

    @app.get("/api/classisland/ring")
    def classisland_ring() -> dict[str, Any]:
        """ClassIsland 插件轮询「立即通知」响铃请求。"""
        from ..sources.classisland import classisland_source

        return classisland_source.ring_pending()

    @app.post("/api/classisland/ring/ack")
    def classisland_ring_ack(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """插件已展示响铃通知，确认消费。"""
        from ..sources.classisland import classisland_source

        return classisland_source.ring_ack((payload or {}).get("ring_id"))

    @app.post("/api/sound/test")
    def sound_test(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """测试响铃：播放默认 QQ 提示音或指定 wav。"""
        from ..sound import DEFAULT_RING_FILE, play_ring

        raw = str((payload or {}).get("path") or "").strip()
        target = Path(raw) if raw else DEFAULT_RING_FILE
        play_ring(str(target) if target.is_file() else None)
        return {"ok": True, "file": str(target), "exists": target.is_file()}

    # ---------- QQ 框架运维（远程重启 / QQ 状态切换） ----------
    @app.get("/api/settings/llonebot")
    def get_llonebot_settings_api() -> dict[str, Any]:
        """LLOneBot 运维设置（含断线自动重连开关）。"""
        return get_llonebot_settings()

    @app.post("/api/settings/llonebot")
    def set_llonebot_settings_api(payload: LlonebotSet) -> dict[str, Any]:
        """保存 LLOneBot 运维设置，并立即应用自动重连开关。"""
        from ..sources.qq import qq_source

        result = set_llonebot_settings(payload.model_dump(exclude_none=True))
        qq_source.reload_settings()
        return result

    @app.get("/api/settings/desktop")
    def get_desktop_settings() -> dict[str, Any]:
        """桌面外观设置：是否提取壁纸作为半透明背景。"""
        return {"wallpaper_bg": get_wallpaper_bg()}

    @app.post("/api/settings/desktop")
    def set_desktop_settings(payload: DesktopSet) -> dict[str, Any]:
        """保存桌面外观设置。"""
        if payload.wallpaper_bg is not None:
            config.set("wallpaper_bg", bool(payload.wallpaper_bg))
            config.save()
        return {"wallpaper_bg": get_wallpaper_bg()}

    @app.get("/api/desktop/background")
    def desktop_background() -> dict[str, Any]:
        """当前窗口区域对应的桌面壁纸（data URL），前端用于模拟半透明背景。"""
        from ..windows.controller import find_window
        from ..windows.wallpaper import capture_window_background

        if not get_wallpaper_bg():
            raise HTTPException(404, "壁纸背景已关闭")
        data = capture_window_background(find_window("班级桌面看板"))
        if not data:
            raise HTTPException(404, "无法读取桌面壁纸")
        return {
            "image": "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
        }

    # ---------- QQ 群聊读取 / 文件转发 / 官方机器人 ----------
    @app.get("/api/settings/qqgroup")
    def get_qqgroup_settings_api() -> dict[str, Any]:
        """群聊读取设置：白名单群号 + 群名映射。"""
        return get_qq_group_settings()

    @app.post("/api/settings/qqgroup")
    def set_qqgroup_settings_api(payload: QqGroupSet) -> dict[str, Any]:
        """保存群聊读取设置，立即应用（清群名缓存）。"""
        from ..sources.qq import qq_source

        result = set_qq_group_settings(payload.model_dump(exclude_unset=True, exclude_none=True))
        qq_source.reload_settings()
        return result

    @app.post("/api/qq/groups")
    def qq_group_list() -> list[dict[str, Any]]:
        """从 OneBot 拉取已加入的群列表，供设置页回填。"""
        from ..sources.qq import qq_source

        rows = qq_source._onebot("get_group_list", {}) or []
        out: list[dict[str, Any]] = []
        for row in rows if isinstance(rows, list) else []:
            try:
                gid = int(row.get("group_id"))
            except (TypeError, ValueError, AttributeError):
                continue
            out.append({"group_id": gid, "group_name": (row.get("group_name") or "").strip()})
        return sorted(out, key=lambda x: x["group_id"])

    @app.get("/api/settings/qqforward")
    def get_qqforward_settings_api() -> dict[str, Any]:
        """文件转发到群设置。"""
        return get_qq_forward()

    @app.post("/api/settings/qqforward")
    def set_qqforward_settings_api(payload: QqForwardSet) -> dict[str, Any]:
        """保存文件转发到群设置。"""
        return set_qq_forward(payload.model_dump(exclude_unset=True))

    @app.get("/api/settings/qqbot")
    def get_qqbot_settings_api() -> dict[str, Any]:
        """官方 QQ 机器人（备选）设置；只回是否已存 Secret，不回明文。"""
        from .. import secrets

        return {**get_qqbot(), "secret_set": bool(secrets.get("qqbot_secret"))}

    @app.post("/api/settings/qqbot")
    def set_qqbot_settings_api(payload: QqbotSet) -> dict[str, Any]:
        """保存官方机器人设置并重载连接。"""
        from .. import secrets
        from ..sources.qqbot import qqbot_source

        result = set_qqbot(payload.model_dump(exclude_unset=True, exclude_none=True))
        qqbot_source.reload_settings()
        return {**result, "secret_set": bool(secrets.get("qqbot_secret"))}

    @app.post("/api/qq/restart")
    def qq_restart() -> dict[str, Any]:
        """重启 LLOneBot 框架进程（安卓远端一键操作）。"""
        from ..sources.qq import qq_source

        return qq_source.restart_llonebot()

    @app.post("/api/qq/set-status")
    def qq_set_status(payload: QqSetStatus) -> dict[str, Any]:
        """切换 QQ 在线状态：dnd（请勿打扰）/ online（恢复在线）。"""
        from ..sources.qq import qq_source

        status = (payload.status or "").strip().lower()
        if status not in ("dnd", "online"):
            raise HTTPException(400, "status 只能是 dnd 或 online")
        ok = qq_source.set_online_status(status)
        return {"ok": ok, "status": status}

    @app.get("/api/settings/autostart")
    def get_autostart() -> dict[str, Any]:
        from .. import autostart

        return {"enabled": autostart.is_enabled()}

    @app.post("/api/settings/autostart")
    def set_autostart(payload: AutostartSet) -> dict[str, Any]:
        from .. import autostart

        enabled = bool(payload.enabled)
        autostart.sync(enabled)
        config.set("autostart", enabled)
        config.save()
        return {"enabled": autostart.is_enabled()}

    @app.get("/api/auth/status")
    def auth_status(request: Request) -> dict[str, Any]:
        """是否启用验证 + 当前请求是否已登录（登录页据此决定是否要弹框）。"""
        enabled = _auth_enabled()
        return {
            "enabled": enabled,
            "authenticated": (not enabled) or _token_valid(_request_token(request)),
        }

    @app.post("/api/auth/login")
    def auth_login(payload: AuthLogin, response: Response, request: Request) -> dict[str, Any]:
        a = dict(config.get("auth") or {})
        if not a.get("enabled"):
            return {"ok": True, "token": "", "note": "未启用验证"}
        ip = _client_ip(request)
        if _login_limited(ip):
            raise HTTPException(429, "登录尝试过多，请 1 分钟后再试")
        user = str(a.get("username") or "")
        ok_user = bool(user) and hmac.compare_digest(
            payload.username.strip().encode(), user.encode()
        )
        ok_pwd = bool(user) and _password_matches(payload.password, a)
        if not (ok_user and ok_pwd):
            _record_login_failure(ip)
            raise HTTPException(401, "用户名或密码错误")
        _LOGIN_FAILURES.pop(ip, None)
        _upgrade_legacy_password(a)
        token = _issue_token(user)
        # 同时下发 HttpOnly cookie：<img src> 与附件下载链接无法自定义请求头，
        # 靠 cookie 才能同源带上身份。
        response.set_cookie(
            "dashboard_token", token, httponly=True, samesite="lax",
            max_age=TOKEN_DAYS * 24 * 3600,
        )
        return {"ok": True, "token": token}

    @app.post("/api/auth/logout")
    def auth_logout(request: Request, response: Response) -> dict[str, Any]:
        _revoke_token(_request_token(request))
        response.delete_cookie("dashboard_token")
        return {"ok": True}

    @app.get("/api/settings/auth")
    def get_auth_settings() -> dict[str, Any]:
        a = config.get("auth") or {}
        return {
            "enabled": bool(a.get("enabled")),
            "username": a.get("username") or "",
            "password_set": bool(a.get("password_hash") or a.get("password")),
        }

    @app.post("/api/settings/auth")
    def set_auth_settings(payload: AuthSet) -> dict[str, Any]:
        a = dict(config.get("auth") or {})
        changed = False
        if payload.username is not None:
            new_user = payload.username.strip()
            if new_user != (a.get("username") or ""):
                a["username"] = new_user
                changed = True
        if payload.password:
            salt, digest = _password_hash(payload.password)
            a["password_salt"] = salt
            a["password_hash"] = digest
            a.pop("password", None)
            changed = True
        if payload.enabled is not None:
            has_password = bool(a.get("password_hash") or a.get("password"))
            if payload.enabled and not (a.get("username") and has_password):
                raise HTTPException(400, "启用远程访问验证前，请先填写用户名和密码")
            a["enabled"] = bool(payload.enabled)
        config.set("auth", a)
        config.save()
        if changed or not a.get("enabled"):
            _revoke_all_tokens()  # 改密码/用户名或关闭验证后，旧 token 全部作废
        return {"ok": True, **get_auth_settings()}

    @app.get("/api/settings/secrets")
    def get_secrets_status() -> dict[str, bool]:
        from .. import secrets

        return {
            "deepseek_api_key": bool(secrets.get("deepseek_api_key")),
            "qq_access_token": bool(secrets.get("qq_access_token")),
            "qqbot_secret": bool(secrets.get("qqbot_secret")),
        }

    @app.post("/api/settings/secrets")
    def set_secret(payload: SecretSet) -> dict[str, Any]:
        from .. import secrets

        if payload.name not in ("deepseek_api_key", "qq_access_token", "qqbot_secret"):
            raise HTTPException(400, "未知的密钥名")
        value = (payload.value or "").strip()
        if value:
            secrets.set_secret(payload.name, value)
        else:
            secrets.delete(payload.name)
        return {"ok": True}

    @app.get("/api/settings/identities")
    def get_identities() -> list[dict[str, Any]]:
        return get_account_identities()

    @app.post("/api/settings/identities")
    def upsert_identity(payload: IdentitySet) -> dict[str, Any]:
        sender_id = str(payload.sender_id).strip()
        if not sender_id:
            raise HTTPException(400, "账号 ID 为空")
        subject = (payload.subject or "").strip()
        if not subject and not payload.is_head:
            raise HTTPException(400, "请指定学科或勾选班主任")
        idents = [i for i in get_account_identities() if str(i.get("sender_id")) != sender_id]
        idents.append(
            {
                "sender_id": sender_id,
                "name": (payload.name or "").strip(),
                "subject": subject or None,
                "is_head": bool(payload.is_head),
            }
        )
        set_account_identities(idents)
        # 立即把新身份套用到已有的 QQ 通知（纯文件消息等未分类项）
        pipeline.reapply_sender_identities()
        return {"ok": True, "identities": idents}

    @app.delete("/api/settings/identities/{sender_id}")
    def delete_identity(sender_id: str) -> dict[str, Any]:
        idents = [i for i in get_account_identities() if str(i.get("sender_id")) != sender_id]
        set_account_identities(idents)
        return {"ok": True, "identities": idents}

    @app.get("/api/settings/senders")
    def known_senders() -> list[dict[str, Any]]:
        """已发过消息的 QQ 账号（供身份配置下拉选择）。"""
        with get_session() as session:
            rows = session.execute(
                select(Notice.sender_id, Notice.sender_name).where(
                    Notice.source == "qq", Notice.sender_id.isnot(None)
                )
            ).all()
        seen: dict[str, str] = {}
        for sid, name in rows:
            if sid and sid not in seen:
                seen[sid] = name or ""
        return [{"sender_id": sid, "sender_name": name} for sid, name in seen.items()]

    @app.post("/api/ai/command")
    def ai_command(payload: AICommand) -> dict[str, Any]:
        """AI 一键处理：自然语言 → 工具调用 → 执行看板操作。"""
        from ..processing import agent

        try:
            return agent.run_command(payload.text, payload.session_id)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "reply": f"执行失败：{e}", "actions": []}

    @app.post("/api/ai/asr")
    async def ai_asr(file: UploadFile = File(...)) -> dict[str, Any]:
        """手表录音转文字：转发 DeepSeek ASR，密钥只留在桌面端。"""
        data = await file.read()
        if not data:
            raise HTTPException(400, "录音为空")
        if len(data) > 8 * 1024 * 1024:
            raise HTTPException(413, "录音超过 8 MiB")
        result = ai_service.transcribe_audio(data, file.filename or "voice.wav")
        if not result.get("ok"):
            raise HTTPException(502, result.get("error") or "语音识别失败")
        return result

    @app.post("/api/reprocess")
    def reprocess() -> dict[str, Any]:
        """重新入队未处理的记录（例如刚配置 AI key 后补跑摘要）。"""
        pipeline.initial_scan()
        return {"ok": True}

    @app.get("/api/subjects")
    def subjects() -> list[dict[str, Any]]:
        overrides = (get_theme().get("subject_colors") or {})
        with get_session() as session:
            rows = session.scalars(select(Subject).order_by(Subject.sort)).all()
            return [
                {
                    "id": s.id,
                    "name": s.name,
                    "color": overrides.get(s.name) or s.color,
                    "folder_name": s.folder_name,
                }
                for s in rows
            ]

    @app.get("/api/notices")
    def list_notices(state: str | None = None, subject_id: int | None = None) -> list[dict[str, Any]]:
        with get_session() as session:
            stmt = select(Notice).options(selectinload(Notice.attachments), selectinload(Notice.subject))
            if state:
                stmt = stmt.where(Notice.read_state == state)
            else:
                # 主列表不加载已清除通知（单独按需加载），避免堆积拖慢刷新
                stmt = stmt.where(Notice.read_state != "cleared")
            if subject_id:
                stmt = stmt.where(Notice.subject_id == subject_id)
            # 置顶最上；其余按 sort_order 升序（默认 -received_at，即新→老），手动拖拽后取相邻中点
            stmt = stmt.order_by(
                Notice.pinned.desc(),
                Notice.sort_order.asc().nullslast(),
                Notice.received_at.desc(),
            )
            rows = session.scalars(stmt).all()
            return [notice_dict(n) for n in rows]

    @app.get("/api/notices/search")
    def search_notices(q: str = "") -> list[dict[str, Any]]:
        """过往通知搜索（含已清除）：关键词精确匹配 + 近 7 天模型语义模糊搜索。"""
        q = (q or "").strip()
        if not q:
            return []
        from ..processing import ai

        with get_session() as session:
            like = f"%{q}%"
            kw = session.scalars(
                select(Notice)
                .options(selectinload(Notice.attachments), selectinload(Notice.subject))
                .where(or_(
                    Notice.title.ilike(like),
                    Notice.summary.ilike(like),
                    Notice.original_text.ilike(like),
                    Notice.sender_name.ilike(like),
                    Notice.zhxy_dept.ilike(like),
                    Notice.zhxy_notifier.ilike(like),
                ))
                .order_by(Notice.received_at.desc())
                .limit(200)
            ).all()
            kw_ids = {n.id for n in kw}
            # 近 7 天通知做语义模糊搜索；关键词已命中的不重复送模型
            cutoff = datetime.now(timezone.utc) - timedelta(days=7)
            recent = session.scalars(
                select(Notice)
                .options(selectinload(Notice.attachments), selectinload(Notice.subject))
                .where(Notice.received_at >= cutoff)
                .order_by(Notice.received_at.desc())
                .limit(200)
            ).all()
            pool = [n for n in recent if n.id not in kw_ids]
            # 搜索词含学科（如「英语作业」）时，语义搜索限定在该学科内，
            # 避免跨学科扩散（搜英语作业却命中数学作业）。
            subject_rows = session.scalars(select(Subject)).all()
            name_by_id = {s.id: s.name for s in subject_rows}
            q_subjects = {s.name for s in subject_rows if s.name in q}
            if q_subjects:
                allowed_ids = {s.id for s in subject_rows if s.name in q_subjects}
                real_ids = {s.id for s in subject_rows if s.name not in ("其他", "未分类")}

                def _in_scope(n: Notice) -> bool:
                    if n.subject_id in real_ids:
                        return n.subject_id in allowed_ids
                    blob = f"{n.title or ''}\n{n.summary or ''}\n{n.original_text or ''}"
                    return any(name in blob for name in q_subjects)

                pool = [n for n in pool if _in_scope(n)]
            pool = pool[:60]  # 控制模型输入长度与耗时
            hits: list[Notice] = []
            if pool and ai.is_available():
                texts = [
                    f"[{name_by_id.get(n.subject_id) or '未分类'}] {n.summary or n.original_text or ''}"
                    for n in pool
                ]
                for i in ai.search_notices(q, texts):
                    if 0 <= i < len(pool):
                        hits.append(pool[i])
            return [notice_dict(n) for n in (*kw, *hits)]

    @app.get("/api/notices/{notice_id}")
    def get_notice(notice_id: int) -> dict[str, Any]:
        with get_session() as session:
            n = session.scalar(
                select(Notice)
                .options(selectinload(Notice.attachments), selectinload(Notice.subject))
                .where(Notice.id == notice_id)
            )
            if not n:
                raise HTTPException(404, "通知不存在")
            d = notice_dict(n)
            # 按外键直查，避免关系缓存把其他通知的附件带进详情。
            atts = session.scalars(
                select(Attachment)
                .where(Attachment.notice_id == notice_id)
                .order_by(Attachment.id)
            ).all()
            d["attachments"] = [attachment_dict(a) for a in atts]
            return d

    @app.get("/detail")
    def detail_page() -> FileResponse:
        """独立详情窗口页面（?id=通知ID）。"""
        return FileResponse(
            WEB_DIR / "detail.html", headers={"Cache-Control": "no-store"}
        )

    @app.post("/api/notices/{notice_id}/popup")
    def popup_notice(notice_id: int, request: Request) -> dict[str, Any]:
        """在独立系统窗口打开通知详情；无 GUI 时返回 inline 让前端退回应用内浮层。"""
        with get_session() as session:
            if not session.get(Notice, notice_id):
                raise HTTPException(404, "通知不存在")
        url = f"{request.base_url}detail?id={notice_id}"
        if open_detail_window(url, anchor_title="班级桌面看板"):
            return {"mode": "window"}
        return {"mode": "inline"}

    @app.post("/api/notices")
    def create_notice(payload: NoticeCreate) -> dict[str, Any]:
        text = (payload.text or "").strip()
        if not text:
            raise HTTPException(400, "内容为空")
        with get_session() as session:
            n = Notice(
                source="manual",
                category=payload.category or "其他",
                subject_id=payload.subject_id,
                original_text=text,
                content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                read_state="unread",  # 与其它来源一致：需要确认收到
                received_at=datetime.now(timezone.utc),
            )
            session.add(n)
            session.commit()
            session.refresh(n)
            pipeline.enqueue_notice(n.id)
            return notice_dict(n)

    @app.patch("/api/notices/{notice_id}")
    def update_notice(notice_id: int, payload: NoticeUpdate) -> dict[str, Any]:
        with get_session() as session:
            n = session.get(Notice, notice_id)
            if not n:
                raise HTTPException(404, "通知不存在")
            prev_state = n.read_state
            sender_id, is_qq = n.sender_id, n.source == "qq"
            # 群消息 @ 过本账号时同样可以自动回复「收到」
            group_replyable = bool(is_qq and n.group_id is not None and n.mentioned)
            for field in ("read_state", "category", "subject_id", "summary", "original_text", "priority", "pinned", "sort_order"):
                value = getattr(payload, field)
                if value is not None:
                    setattr(n, field, value)
            # 记录人工编辑过的内容字段，AI 后续不覆盖这些字段
            content_fields = {"category", "subject_id", "summary", "original_text", "priority"}
            edited = {f for f in content_fields if getattr(payload, f) is not None}
            if edited:
                existing: set[str] = set()
                if n.manual_fields_json:
                    try:
                        existing = set(json.loads(n.manual_fields_json))
                    except (json.JSONDecodeError, TypeError):
                        existing = set()
                n.manual_fields_json = json.dumps(sorted(existing | edited), ensure_ascii=False)
            n.updated_at = datetime.now(timezone.utc)
            # 转入已清除时记录时间（定期归纳按此保留 7 天），并取消置顶
            if n.read_state == "cleared" and prev_state != "cleared":
                n.cleared_at = datetime.now(timezone.utc)
                n.pinned = False
                # 清除通知时一并删除附件记录（保留磁盘文件），避免残留为「未关联文件」
                pipeline.clear_notice_attachments(session, n)
            # 补充通知：确认收到后并入目标通知，并标记目标「已修改」
            merged_into_id: int | None = None
            if payload.read_state == "confirmed" and n.merge_target_id is not None:
                target = session.get(Notice, n.merge_target_id)
                if target is not None and target.id != n.id:
                    pipeline.merge_notice_into(session, n, target)
                    merged_into_id = target.id
            # 合并组确认收到后：按规则分割并重新概括
            if payload.read_state == "confirmed" and merged_into_id is None and n.merged_group:
                pipeline.split_and_resummarize(session, n)
            # 普通确认视为已阅，清除「已修改」标记
            if payload.read_state == "confirmed" and merged_into_id is None:
                n.modified = False
            session.commit()
            if merged_into_id is not None:
                return {"id": merged_into_id, "merged": True}
            session.refresh(n)
            confirmed_nid = n.id
            result = notice_dict(n)
        # 确认收到 + 明确要求回复 → 自动回复发送者「收到」（会话外触发，避免阻塞 DB 会话）
        if (
            payload.read_state == "confirmed"
            and prev_state != "confirmed"
            and is_qq
            and (sender_id or group_replyable)
            and payload.auto_reply is True
        ):
            from ..sources.qq import qq_source

            qq_source.reply_received(confirmed_nid)
        return result

    @app.post("/api/notices/{source_id}/merge-into/{target_id}")
    def merge_notice(source_id: int, target_id: int) -> dict[str, Any]:
        with get_session() as session:
            src = session.get(Notice, source_id)
            tgt = session.get(Notice, target_id)
            if not src or not tgt:
                raise HTTPException(404, "通知不存在")
            if src.id == tgt.id:
                raise HTTPException(400, "不能合并到自己")
            pipeline.merge_notice_into(session, src, tgt, modified=False, record_undo=True)
            session.commit()
            return {"id": tgt.id, "merged": True}

    @app.post("/api/notices/{notice_id}/unmerge")
    def unmerge_notice(notice_id: int) -> dict[str, Any]:
        """撤销最近一次手动拖拽合并：还原目标、重建被并入的通知。"""
        with get_session() as session:
            n = session.get(Notice, notice_id)
            if not n:
                raise HTTPException(404, "通知不存在")
            restored = pipeline.unmerge_notice(session, n)
            if restored is None:
                raise HTTPException(400, "该通知没有可撤销的手动合并")
            session.commit()
            return {"id": n.id, "restored_id": restored.id}

    @app.post("/api/notices/{notice_id}/split-group")
    def split_group(notice_id: int) -> dict[str, Any]:
        """手动拆分 AI 合并组：调用 AI 按规则分割并重新概括，返回结果通知 id 列表。"""
        from ..processing import ai

        with get_session() as session:
            n = session.get(Notice, notice_id)
            if not n:
                raise HTTPException(404, "通知不存在")
            if not n.merged_group:
                return {"id": n.id, "count": 0, "ids": [], "note": "不是合并组"}
            # 先确认 AI 可用：split_and_resummarize 会先清 merged_group，
            # 无 key 时调用会把标记清掉却不拆分，导致按钮消失。
            if not ai.is_available():
                return {"id": n.id, "count": 0, "ids": [], "note": "AI 不可用：请先在设置中配置 DeepSeek API Key"}
            extra_ids = pipeline.split_and_resummarize(session, n)
            session.commit()
            ids = [n.id, *extra_ids]
            return {"id": n.id, "count": len(ids), "ids": ids, "note": ""}

    @app.get("/api/attachments")
    def list_attachments(unlinked_only: bool = False) -> list[dict[str, Any]]:
        with get_session() as session:
            stmt = select(Attachment).options(selectinload(Attachment.subject)).order_by(Attachment.created_at.desc())
            if unlinked_only:
                # 未关联文件列表：不读取监控目录里自动拾取的文件（它们走分类→归档流程）
                stmt = stmt.where(Attachment.notice_id.is_(None), Attachment.source != "folder")
            rows = session.scalars(stmt).all()
            return [attachment_dict(a) for a in rows]

    @app.post("/api/attachments")
    async def upload_attachment(file: UploadFile = File(...)) -> dict[str, Any]:
        data = await file.read()
        if not data:
            raise HTTPException(400, "文件为空")
        name = file.filename or "unnamed"
        suffix = Path(name).suffix.lower()
        # 保存到设置里的「文件保存路径」（默认桌面），同名覆盖
        stored, file_hash = fileutil.save_attachment_to_root(data, name)
        with get_session() as session:
            a = Attachment(
                source="manual",
                file_path=str(stored),
                file_name=name,
                file_hash=file_hash,
                mime=file.content_type or None,
                file_type=suffix.lstrip(".") or None,
            )
            session.add(a)
            session.commit()
            session.refresh(a)
            pipeline.enqueue_attachment(a.id)
            return attachment_dict(a)

    @app.patch("/api/attachments/{attachment_id}")
    def update_attachment(attachment_id: int, payload: AttachmentLink) -> dict[str, Any]:
        with get_session() as session:
            a = session.get(Attachment, attachment_id)
            if not a:
                raise HTTPException(404, "附件不存在")
            old_notice_id = a.notice_id
            if payload.notice_id is not None:
                a.notice_id = payload.notice_id
            if payload.subject_id is not None:
                a.subject_id = payload.subject_id
            if payload.is_answer is not None:
                a.is_answer = payload.is_answer
            session.commit()
            # 挂载到别的通知后，若原通知成了空壳（无附件且无正文），删除
            if payload.notice_id is not None and old_notice_id is not None and old_notice_id != payload.notice_id:
                old = session.get(Notice, old_notice_id)
                if old and not old.attachments and not (old.original_text or "").strip():
                    session.delete(old)
                    session.commit()
            session.refresh(a)
            return attachment_dict(a)

    @app.post("/api/attachments/{attachment_id}/detach")
    def detach_attachment(attachment_id: int) -> dict[str, Any]:
        """把附件从当前通知移除（解除挂载），转为未关联文件；若原通知成了空壳则删除。"""
        with get_session() as session:
            a = session.get(Attachment, attachment_id)
            if not a:
                raise HTTPException(404, "附件不存在")
            old_notice_id = a.notice_id
            a.notice_id = None
            session.commit()
            if old_notice_id is not None:
                old = session.get(Notice, old_notice_id)
                if old and not old.attachments and not (old.original_text or "").strip():
                    session.delete(old)
                    session.commit()
            session.refresh(a)
            return attachment_dict(a)

    @app.delete("/api/attachments/{attachment_id}")
    def delete_attachment(attachment_id: int) -> dict[str, Any]:
        """删除附件（未关联文件「清除」）。删除记录；若文件位于附件目录且无其它记录引用则一并删除磁盘文件。"""
        with get_session() as session:
            a = session.get(Attachment, attachment_id)
            if not a:
                raise HTTPException(404, "附件不存在")
            path = a.file_path
            # 归档清单引用该附件时会触发外键约束，先解除引用
            for item in session.query(ArchiveItem).filter(ArchiveItem.attachment_id == attachment_id).all():
                item.attachment_id = None
            session.delete(a)
            session.commit()
            # 无其它附件引用同一文件时，清理附件目录下的磁盘文件
            if path and session.query(Attachment).filter(Attachment.file_path == path).count() == 0:
                p = Path(path)
                try:
                    if p.is_file() and p.is_relative_to(ATTACHMENT_DIR):
                        p.unlink()
                except OSError:
                    pass
        return {"id": attachment_id, "deleted": True}

    @app.get("/api/attachments/{attachment_id}/file")
    def attachment_file(attachment_id: int) -> FileResponse:
        """返回附件文件字节（图片缩略图 / 手机端链接）。懒下载附件在此时获取。"""
        with get_session() as session:
            a = session.get(Attachment, attachment_id)
            if not a:
                raise HTTPException(404, "附件不存在")
            resolved = _resolve_attachment_path(session, a)
            if resolved is None:
                if a.pending:
                    raise HTTPException(404, "文件尚未下载且无法获取")
                raise HTTPException(404, "文件已被移动或删除")
            path = str(resolved)
            mime = a.mime or _guess_mime(path)
        return FileResponse(path, media_type=mime)

    @app.post("/api/attachments/{attachment_id}/open")
    def open_attachment(attachment_id: int) -> dict[str, Any]:
        with get_session() as session:
            a = session.get(Attachment, attachment_id)
            if not a:
                raise HTTPException(404, "附件不存在")
            resolved = _resolve_attachment_path(session, a)
            if resolved is None:
                if a.pending:
                    raise HTTPException(404, "文件尚未下载且无法获取")
                raise HTTPException(404, "文件已被移动或删除")
            path = str(resolved)
        # 全屏看板置顶时会盖住外部应用，先降置顶再打开
        drop_topmost_for_external()
        os.startfile(path)  # noqa: S606 - 用户明确点击才打开
        return {"ok": True, "path": path}

    @app.post("/api/links/open")
    def open_link(payload: LinkOpen) -> dict[str, Any]:
        """用系统默认浏览器打开 URL 链接（全屏看板先降置顶，避免被盖住）。"""
        url = (payload.url or "").strip()
        if not url:
            raise HTTPException(400, "链接为空")
        scheme = url.split(":", 1)[0].lower() if ":" in url else ""
        if scheme not in ("http", "https"):
            raise HTTPException(400, "仅支持 http/https 链接")
        drop_topmost_for_external()
        webbrowser.open(url)
        return {"ok": True}

    @app.post("/api/attachments/{attachment_id}/summarize")
    def summarize_attachment(attachment_id: int) -> dict[str, Any]:
        """手动生成文件摘要（基于文件名+上下文，不读全文）。"""
        if not pipeline.summarize_attachment(attachment_id):
            raise HTTPException(502, "AI 不可用或调用失败")
        with get_session() as session:
            a = session.get(Attachment, attachment_id)
            if not a:
                raise HTTPException(404, "附件不存在")
            return attachment_dict(a)

    @app.post("/api/attachments/{attachment_id}/ocr")
    def ocr_attachment(attachment_id: int) -> dict[str, Any]:
        """对图片附件执行 OCR，整理文本后写入 content_text 并返回。"""
        from ..processing import ai, ocr

        with get_session() as session:
            a = session.get(Attachment, attachment_id)
            if not a:
                raise HTTPException(404, "附件不存在")
            resolved = _resolve_attachment_path(session, a)
            if resolved is None:
                raise HTTPException(404, "文件已被移动或删除")
            path = str(resolved)
        res = ocr.ocr_image(path)
        text = res.text
        if res.ok and text.strip():
            # 优先用 AI 整理（合并断行/补标点/纠错），无 key 时本地清理兜底
            text = ai.clean_ocr(text) or ocr.clean_ocr_text(text)
            with get_session() as session:
                a = session.get(Attachment, attachment_id)
                if a:
                    a.content_text = text
                    session.commit()
        return {"ok": res.ok, "text": text, "confidence": res.confidence, "note": res.note}

    # ---------- 画布看板 ----------

    @app.get("/api/board")
    def get_board() -> list[dict[str, Any]]:
        """返回已手动放置到画布的便签列表。

        不再自动补建：所有便签由用户从右侧列表拖入或手动添加。
        仅清理引用对象已消失的便签（通知/附件被删除后残留的引用）。
        """
        with get_session() as session:
            notice_ids = set(session.scalars(select(Notice.id)))
            att_ids = set(session.scalars(select(Attachment.id)))

            session.query(BoardItem).filter(
                BoardItem.kind == "notice",
                or_(BoardItem.notice_id.is_(None), BoardItem.notice_id.not_in(notice_ids)),
            ).delete(synchronize_session=False)
            session.query(BoardItem).filter(
                BoardItem.kind.in_(("image", "file")),
                or_(BoardItem.attachment_id.is_(None), BoardItem.attachment_id.not_in(att_ids)),
            ).delete(synchronize_session=False)
            session.commit()

            # 旧数据迁移：已放在画布上的通知卡，补拆一次图片（迁移后不再重复）
            split_any = False
            for bi in session.scalars(select(BoardItem).where(BoardItem.kind == "notice")).all():
                if bi.images_split:
                    continue
                _split_notice_images(session, bi)
                bi.images_split = True
                split_any = True
            if split_any:
                session.commit()

            items = session.scalars(select(BoardItem).order_by(BoardItem.z)).all()
            return [board_item_dict(session, bi) for bi in items]

    @app.post("/api/board/items")
    def create_board_item(payload: BoardItemCreate) -> dict[str, Any]:
        """手动新增便签：text / link / notice / image / file。"""
        kind = payload.kind
        if kind not in ("text", "link", "notice", "image", "file"):
            raise HTTPException(400, "kind 需为 text/link/notice/image/file")
        with get_session() as session:
            notice_id = payload.notice_id
            attachment_id = payload.attachment_id
            if kind == "notice":
                if not notice_id or not session.get(Notice, notice_id):
                    raise HTTPException(404, "通知不存在")
            elif kind == "link":
                if not (payload.text or "").strip():
                    raise HTTPException(400, "链接卡需要 URL")
            elif kind in ("image", "file"):
                if not attachment_id:
                    raise HTTPException(400, "图片/文件便签需要 attachment_id")
                a = session.get(Attachment, attachment_id)
                if not a:
                    raise HTTPException(404, "附件不存在")
                kind = "image" if _is_image_attachment(a) else "file"
            z = max((bi.z for bi in session.scalars(select(BoardItem))), default=0) + 1
            w = payload.w if payload.w is not None else 320.0
            h = payload.h if payload.h is not None else (240.0 if kind == "image" else 180.0)
            # 图片卡按原始比例一次性定高：首帧就是正确比例，避免图片加载后才“回正”
            # 导致画面下移/拉伸（前端 snapImageItem 只对旧数据兜底）。
            if kind == "image" and payload.h is None:
                _, h = _image_card_dims(session, a, w)
            bi = BoardItem(
                kind=kind,
                text=payload.text if kind in ("text", "link") else None,
                notice_id=notice_id if kind == "notice" else None,
                attachment_id=attachment_id if kind in ("image", "file") else None,
                x=payload.x if payload.x is not None else 40.0,
                y=payload.y if payload.y is not None else 40.0,
                w=w,
                h=h,
                font_size=payload.font_size if payload.font_size is not None else 28,
                bg_color=payload.bg_color,
                text_color=payload.text_color,
                z=z,
                images_split=(kind != "notice"),
            )
            session.add(bi)
            if kind == "notice":
                # 图片附件不并入通知卡：单独拆成图片卡挂在通知上方
                _split_notice_images(session, bi)
                bi.images_split = True
            session.commit()
            session.refresh(bi)
            return board_item_dict(session, bi)

    @app.patch("/api/board/items/{item_id}")
    def update_board_item(item_id: int, payload: BoardItemUpdate) -> dict[str, Any]:
        """更新便签的位置/尺寸/字号/层级/文本/样式/高亮/裁切。"""
        with get_session() as session:
            bi = session.get(BoardItem, item_id)
            if not bi:
                raise HTTPException(404, "便签不存在")
            for f in ("x", "y", "w", "h", "font_size", "z", "text",
                      "bg_color", "text_color", "highlight_color",
                      "crop_x", "crop_y", "crop_scale",
                      "crop_l", "crop_t", "crop_r", "crop_b"):
                v = getattr(payload, f)
                if v is not None:
                    setattr(bi, f, v)
            if payload.highlight_spans is not None:
                bi.highlight_spans_json = json.dumps(payload.highlight_spans, ensure_ascii=False)
            session.commit()
            session.refresh(bi)
            return board_item_dict(session, bi)

    @app.delete("/api/board/items/{item_id}")
    def delete_board_item(item_id: int) -> dict[str, Any]:
        """删除便签（仅删便签，不动关联的通知/附件）。通知便签删后该通知回到侧栏列表。"""
        with get_session() as session:
            bi = session.get(BoardItem, item_id)
            if not bi:
                raise HTTPException(404, "便签不存在")
            session.delete(bi)
            session.commit()
        return {"id": item_id, "deleted": True}

    @app.post("/api/board/items/{item_id}/merge-into/{notice_id}")
    def merge_board_item_into_notice(item_id: int, notice_id: int) -> dict[str, Any]:
        """把手动文本/链接卡并入一条通知（追加到原文），并入后删除该卡。"""
        with get_session() as session:
            bi = session.get(BoardItem, item_id)
            n = session.get(Notice, notice_id)
            if not bi or not n:
                raise HTTPException(404, "便签或通知不存在")
            if bi.kind not in ("text", "link"):
                raise HTTPException(400, "仅文本/链接卡可合并到通知")
            text = (bi.text or "").strip()
            if not text:
                raise HTTPException(400, "卡片无内容")
            prev = (n.original_text or "").rstrip()
            n.original_text = f"{prev}\n{text}" if prev else text
            n.content_hash = hashlib.sha256(n.original_text.encode("utf-8")).hexdigest()
            n.summary = None  # 追加后清摘要，直接展示全文
            n.modified = True
            if n.source == "qq":
                pipeline._set_highlight(n)
            session.delete(bi)
            session.commit()
            return {"id": n.id, "merged": True}

    @app.post("/api/board/items/{item_id}/mount-into/{notice_id}")
    def mount_board_item_into_notice(item_id: int, notice_id: int) -> dict[str, Any]:
        """把文件卡挂载到通知（附件归属该通知），挂载后删除该卡。"""
        with get_session() as session:
            bi = session.get(BoardItem, item_id)
            n = session.get(Notice, notice_id)
            if not bi or not n:
                raise HTTPException(404, "便签或通知不存在")
            if bi.kind != "file":
                raise HTTPException(400, "仅文件卡可挂载到通知")
            a = session.get(Attachment, bi.attachment_id) if bi.attachment_id else None
            if not a:
                raise HTTPException(404, "附件不存在")
            a.notice_id = notice_id
            session.delete(bi)
            session.commit()
            return {"id": n.id, "mounted": True}

    @app.post("/api/board/layout")
    def layout_board(payload: BoardLayoutSet) -> list[dict[str, Any]]:
        """一键排版：按前端算好的几何批量落库，返回全部便签。"""
        updates = {it.id: it for it in payload.items}
        with get_session() as session:
            items = session.scalars(select(BoardItem).where(BoardItem.id.in_(updates.keys()))).all()
            for bi in items:
                it = updates[bi.id]
                bi.x = it.x
                bi.y = it.y
                bi.w = it.w
                bi.h = it.h
                bi.font_size = it.font_size
            session.commit()
            all_items = session.scalars(select(BoardItem).order_by(BoardItem.z)).all()
            return [board_item_dict(session, bi) for bi in all_items]

    return app


app = create_app()
