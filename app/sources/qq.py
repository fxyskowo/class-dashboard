"""QQ 消息源：连接 NapCat / LLOneBot（OneBot v11 正向 WebSocket），只读订阅。

- 私聊消息全部读取；群聊消息仅读白名单内的群（留空=不读群）。
- 群消息按「群=一个联系人」展示：发送者处写群名，正文前缀真实发言人。
- 群消息仅在 @ 本账号时自动回复/响铃。
- 文本消息 → 通知；图片 → 下载并挂附件；群文件上传事件不处理。
- message_id 去重；断线指数退避重连。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import or_, select

from ..config import (
    ATTACHMENT_DIR,
    config,
    get_file_root,
    get_llonebot_settings,
    get_qq_group_settings,
    sender_subject_name,
)
from ..db.database import SessionLocal
from ..db.models import Attachment, Notice, QqMessage, SelfMessage, Subject
from ..processing import files as fileutil
from ..processing import pipeline
from .. import qq_forward
from .. import secrets

log = logging.getLogger("qq")

# 自动回复拟人化随机延迟（秒）：秒回太像机器人
_REPLY_DELAY_MIN = 0.8
_REPLY_DELAY_MAX = 2.4
_send_lock = threading.Lock()

DEFAULT_WS_URL = "ws://127.0.0.1:3001"
DEFAULT_HTTP_URL = "http://127.0.0.1:3000"

# 图片扩展名：重下载时用 get_image 而非 get_file
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}

# set_online_status 的 status 是数字（QQ 内部状态码），传字符串不生效
_ONLINE_STATUS_CODES = {
    "online": 11,
    "away": 31,
    "invisible": 41,
    "busy": 50,
    "qme": 60,
    "dnd": 70,
}


class QqSource:
    def __init__(self) -> None:
        cfg = config.get("qq") or {}
        self.ws_url: str = cfg.get("ws_url") or DEFAULT_WS_URL
        self.http_url: str = cfg.get("http_url") or DEFAULT_HTTP_URL
        self.group_whitelist: set[int] = {int(g) for g in (cfg.get("group_whitelist") or [])}
        self.enabled: bool = bool(cfg.get("enabled", True))
        self.access_token: str = secrets.get("qq_access_token") or ""
        self._thread: threading.Thread | None = None
        self._remark_cache: dict[str, str] = {}
        self._group_name_cache: dict[int, str] = {}
        self.self_id: str | None = None  # 本账号 QQ 号（来自事件 self_id），用于识别自发消息
        self.connected: bool = False  # 供前端连接状态指示
        self.bot_up: bool = False  # OneBot HTTP 服务可达（框架进程在线）
        self.logged_in: bool = False  # get_login_info 正常（QQ 已登录）
        self.auto_reconnect: bool = True  # 断线是否自动重连（设置可关闭）
        self.reconnect_stopped: bool = False  # 自动重连已停止（关闭或连续 3 次失败）
        self.reconnect_attempts: int = 0  # 当前连续失败次数
        self._last_restart_at: float = 0.0
        # 静音自动回复去重：每时段每发送者只回一次
        self._mute_replied: set[str] = set()

    # ---------- 启动 ----------
    def start(self) -> None:
        # config.load() 在模块 import 之后才执行，这里重新读取最新配置
        cfg = config.get("qq") or {}
        self.ws_url = cfg.get("ws_url") or DEFAULT_WS_URL
        self.http_url = cfg.get("http_url") or DEFAULT_HTTP_URL
        self.group_whitelist = {int(g) for g in (cfg.get("group_whitelist") or [])}
        self.enabled = bool(cfg.get("enabled", True))
        self.access_token = secrets.get("qq_access_token") or ""
        self.auto_reconnect = bool(get_llonebot_settings().get("auto_reconnect", True))
        self.reconnect_stopped = False
        self.reconnect_attempts = 0
        if not self.enabled:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="qq-source")
        self._thread.start()

    def reload_settings(self) -> None:
        """设置保存后应用 QQ 连接/群聊/自动重连开关；需要时重新拉起已停止的重连线程。"""
        cfg = config.get("qq") or {}
        self.ws_url = cfg.get("ws_url") or DEFAULT_WS_URL
        self.http_url = cfg.get("http_url") or DEFAULT_HTTP_URL
        self.group_whitelist = {int(g) for g in (cfg.get("group_whitelist") or [])}
        self.enabled = bool(cfg.get("enabled", True))
        self.access_token = secrets.get("qq_access_token") or ""
        self._group_name_cache.clear()
        self.auto_reconnect = bool(get_llonebot_settings().get("auto_reconnect", True))
        if not self.enabled or not self.auto_reconnect:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self.reconnect_stopped = False
        self.reconnect_attempts = 0
        self._thread = threading.Thread(target=self._run, daemon=True, name="qq-source")
        self._thread.start()

    def _run(self) -> None:
        asyncio.run(self._connect_loop())

    async def _connect_loop(self) -> None:
        import websockets  # 惰性导入

        max_attempts = 3  # 连续自动重连次数上限，超过即停止
        backoff = 1.0
        attempts = 0
        headers = {}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        while True:
            try:
                async with websockets.connect(self.ws_url, additional_headers=headers, ping_interval=20, proxy=None) as ws:
                    self.connected = True
                    self.bot_up = True
                    self.logged_in = True
                    backoff = 1.0
                    attempts = 0
                    self.reconnect_attempts = 0
                    self.reconnect_stopped = False
                    log.info("QQ 已连接 %s", self.ws_url)
                    async for raw in ws:
                        self._on_raw(raw)
            except Exception as e:  # noqa: BLE001
                self.connected = False
                if not self.auto_reconnect:
                    log.warning("QQ 未连接（%s），自动重连已关闭，停止重连", e)
                    self.reconnect_stopped = True
                    return
                attempts += 1
                self.reconnect_attempts = attempts
                if attempts >= max_attempts:
                    log.warning("QQ 连续 %d 次自动重连仍失败，停止重连", attempts)
                    self.reconnect_stopped = True
                    return
                log.warning("QQ 未连接（%s），将自动重连（%d/%d）", e, attempts, max_attempts)
                try:
                    await asyncio.to_thread(self._check_health_and_maybe_restart)
                except Exception:  # noqa: BLE001
                    log.exception("QQ 健康检查失败")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 5)

    def _check_health_and_maybe_restart(self) -> None:
        """断连后区分：框架进程掉线（HTTP 不可达）→ 视配置自动重启；QQ 掉线→仅记录。"""
        state, data = self._bot_health()
        self.bot_up = state == "up"
        self.logged_in = state == "up" and bool((data or {}).get("user_id"))
        if state != "down":
            if state == "nologin":
                log.warning("LLOneBot 在线但 QQ 未登录（可能已退出），请检查 QQ")
            return
        cfg = get_llonebot_settings()
        if not cfg.get("auto_restart"):
            return
        now = time.monotonic()
        interval = max(30, int(cfg.get("restart_min_interval") or 180))
        if now - self._last_restart_at < interval:
            return
        log.warning("LLOneBot 框架无响应，尝试自动重启")
        self.restart_llonebot()

    def _bot_health(self) -> tuple[str, dict | None]:
        """探测 OneBot 框架：down=HTTP 不可达；up=正常；nologin=可达但未登录。"""
        import httpx

        headers = {}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        try:
            resp = httpx.post(
                f"{self.http_url}/get_login_info", json={}, headers=headers,
                timeout=5, trust_env=False,
            )
        except Exception:  # noqa: BLE001
            return "down", None
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            return "nologin", None
        ok = data.get("status") == "ok" or data.get("retcode") == 0
        if ok:
            payload = data.get("data") if isinstance(data.get("data"), dict) else {}
            return "up", payload
        return "nologin", None

    def restart_llonebot(self) -> dict:
        """重启 LLOneBot 框架（LuckyLillia.exe）：先结束进程，再重新拉起。"""
        cfg = get_llonebot_settings()
        exe = cfg.get("exe_path") or ""
        if not exe or not Path(exe).is_file():
            log.warning("重启 LLOneBot 失败：exe 不存在 %s", exe)
            return {"ok": False, "detail": f"找不到 LLOneBot 程序：{exe}"}
        name = Path(exe).name
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", name], capture_output=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:  # noqa: BLE001
            log.exception("结束 LLOneBot 进程失败")
        time.sleep(2)
        creation = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        try:
            subprocess.Popen(
                [exe], cwd=str(Path(exe).parent), creationflags=creation, close_fds=True,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("启动 LLOneBot 失败")
            return {"ok": False, "detail": f"启动失败：{exc}"}
        self._last_restart_at = time.monotonic()
        log.info("已重启 LLOneBot：%s", exe)
        return {"ok": True, "detail": f"已重启 {name}"}

    # ---------- 事件分发 ----------
    def _on_raw(self, raw: str | bytes) -> None:
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return
        post_type = data.get("post_type")
        if data.get("self_id") is not None:
            self.self_id = str(data.get("self_id"))
        try:
            if post_type == "message":
                self._on_message(data)
            elif post_type == "message_sent":
                self._on_self_sent(data)
            elif post_type == "notice":
                self._on_notice(data)
            # 群文件上传（group_upload）不处理：以消息内的文件段为准
        except Exception:  # noqa: BLE001
            log.exception("处理 QQ 事件失败")

    def _allowed_group(self, group_id) -> bool:
        """群聊读取为显式开启：白名单为空时不读任何群（避免默认吞下所有群消息）。"""
        if not self.group_whitelist:
            return False
        try:
            return int(group_id) in self.group_whitelist
        except (TypeError, ValueError):
            return False

    def _is_bot_mentioned(self, segments: list) -> bool:
        """群消息是否 @ 了本账号。"""
        if not self.self_id:
            return False
        for seg in segments:
            if seg.get("type") != "at":
                continue
            qq = str((seg.get("data") or {}).get("qq") or "")
            if qq == self.self_id:
                return True
        return False

    def _resolve_group_name(self, group_id: int) -> str:
        """群名：配置映射优先，其次 get_group_info（缓存），兜底「群{id}」。"""
        name = (get_qq_group_settings().get("group_names") or {}).get(str(group_id), "").strip()
        if name:
            return name
        cached = self._group_name_cache.get(group_id)
        if cached:
            return cached
        info = self._onebot("get_group_info", {"group_id": int(group_id)})
        name = ""
        if isinstance(info, dict):
            name = (info.get("group_name") or "").strip()
        name = name or f"群{group_id}"
        self._group_name_cache[group_id] = name
        return name

    # ---------- 消息 ----------
    def _on_message(self, data: dict) -> None:
        msg_type = data.get("message_type")
        if msg_type == "group":
            try:
                group_id = int(data.get("group_id") or 0)
            except (TypeError, ValueError):
                return
            if not self._allowed_group(group_id):
                return
            is_group = True
        elif msg_type == "private":
            group_id = None  # 私聊：无群白名单过滤
            is_group = False
        else:
            return
        message_id = data.get("message_id")
        sender_id = str(data.get("user_id") or "")
        # 兜底：部分实现把自发消息也作为 message 事件回推（user_id == self_id）
        if self.self_id and sender_id == self.self_id:
            self._store_self_message(
                data.get("target_id"), group_id,
                _segments_text(data.get("message") or []),
                message_id, data.get("time"),
            )
            return
        sender_obj = data.get("sender") or {}
        nickname = sender_obj.get("nickname") or ""
        card = sender_obj.get("card") or ""
        segments = data.get("message") or []
        mentioned = self._is_bot_mentioned(segments) if is_group else True
        if is_group:
            # 群聊：发送者显示群名（群=一个联系人），真实发言人写进正文前缀，
            # 这样 AI 概括与原文都能区分多人。
            real_name = card or nickname or sender_id
            sender_name = self._resolve_group_name(group_id)
            notice_sender_id = None
        else:
            # 私聊备注优先：sender 里通常只有 nickname/card，remark 需回查 get_stranger_info
            remark = sender_obj.get("remark") or self._sender_remark(sender_id)
            real_name = remark or card or nickname
            sender_name = real_name
            notice_sender_id = sender_id
        text = _segments_text(segments)
        real_text = "".join(
            (s.get("data") or {}).get("text", "") for s in segments if s.get("type") == "text"
        ).strip()
        images = [s for s in segments if s.get("type") == "image"]
        files = [s for s in segments if s.get("type") == "file"]
        notice_text = f"{real_name}：{real_text}" if (is_group and real_text) else real_text

        # 静音触发词（如「立即通知」）只触发响铃，不建通知、不进看板；群里仅 @ 时生效
        if (real_text and not images and not files
                and (not is_group or mentioned) and self._mute_trigger_hit(real_text)):
            threading.Thread(
                target=self._maybe_focus_reply,
                args=(sender_id, group_id, real_text, message_id, mentioned),
                daemon=True, name="qq-ring",
            ).start()
            return

        # 纯文件消息（无补充文字）：以文件名作标题，学科按发送账号身份，不跑 AI 摘要
        if files and not real_text:
            title = files[0].get("data", {}).get("file") or files[0].get("data", {}).get("name") or "文件"
        else:
            title = ""

        # 文件/图片消息并入最近的同账号通知；文字消息仅并入最近的「仅文件」占位通知（文件在前、文字在后的场景）
        if real_text:
            merge_recent = True
            merge_file_only = True
        else:
            merge_recent = bool(files or images)
            merge_file_only = False
        dedupe = f"qq:{message_id}" if message_id is not None else None
        # 图片/文件消息给更宽窗口：图片通常是对前一条文字的附图（座位表、宿舍名单）
        with SessionLocal() as session:
            n = _get_or_merge_notice(
                session, notice_sender_id, sender_name, group_id, dedupe, notice_text, title,
                merge_recent=merge_recent, merge_file_only=merge_file_only,
                merge_window=90 if notice_text else 300,
                mentioned=mentioned,
            )
        # 保存消息快照：撤回事件不带正文，需据此定位并删除原文片段
        self._record_message(message_id, n.id, sender_id, group_id, notice_text)
        for seg in images:
            self._save_image(n.id, seg.get("data") or {})
        for seg in files:
            self._save_file_segment(n.id, seg.get("data") or {})

        if notice_text:
            pipeline.enqueue_notice(n.id)
        # 静音自动回复：文字/图片/文件消息都提示（触发词仅文字可命中）；群里仅 @ 时回复
        if real_text or images or files:
            self._maybe_focus_reply(sender_id, group_id, real_text, message_id, mentioned)

    def _mute_trigger_hit(self, text: str) -> bool:
        """静音中且文字含触发词（如「立即通知」）。触发词消息不进看板。"""
        try:
            from .classisland import classisland_source

            if not classisland_source.mute_state().get("mute_active"):
                return False
            cfg = classisland_source.settings()
        except Exception:  # noqa: BLE001
            return False

        trigger = (cfg.get("mute_trigger_text") or "").strip()
        return bool(trigger) and trigger in text

    def _maybe_focus_reply(self, sender_id: str, group_id: int | None,
                           text: str, message_id, mentioned: bool = True) -> None:
        """静音期间：非触发词→回静音提示（每时段每发送者一次）；触发词→立即响铃。

        群消息仅在 @ 本账号时才回复/响铃（mentioned=False 直接跳过）。
        """
        if group_id is not None and not mentioned:
            return
        try:
            from .classisland import classisland_source

            ms = classisland_source.mute_state()
            cfg = classisland_source.settings()
        except Exception:  # noqa: BLE001
            return
        if not ms.get("mute_active"):
            return
        trigger = (cfg.get("mute_trigger_text") or "").strip()
        if trigger and trigger in text:
            threading.Thread(
                target=classisland_source.trigger_ring,
                args=(sender_id, group_id, message_id),
                daemon=True, name="qq-ring",
            ).start()
            return
        # 当前课程对应学科的老师发消息：不自动回复（信息直达，无需提示）
        sender_subj = sender_subject_name(sender_id)
        if sender_subj and sender_subj in (ms.get("allowed_subjects") or []):
            return
        tp = ms.get("time_point_key") or ""
        if tp:
            # 只保留当前时段键，避免无限增长
            self._mute_replied = {k for k in self._mute_replied if k.endswith(":" + tp)}
        key = f"{sender_id}:{tp}"
        if key in self._mute_replied:
            return
        self._mute_replied.add(key)
        text_reply = cfg.get("mute_auto_reply_text") or ""
        if text_reply:
            threading.Thread(
                target=self.send_text,
                args=(sender_id, group_id, text_reply),
                kwargs={"at_user_id": str(sender_id) if group_id is not None else None},
                daemon=True, name="qq-mute-reply",
            ).start()

    def _on_notice(self, data: dict) -> None:
        """QQ 撤回事件：移除该消息的通知；已并入其他通知的，从原文删去对应文字后重新概括。"""
        if data.get("notice_type") not in ("friend_recall", "group_recall"):
            return
        message_id = data.get("message_id")
        if message_id is None:
            return
        pipeline.on_message_recalled(message_id)

    def _record_message(self, message_id, notice_id, sender_id, group_id, text: str) -> None:
        """记录私聊消息正文快照（按 message_id 去重），供撤回时从通知原文中精确删除。"""
        mid = str(message_id) if message_id is not None else None
        if not mid:
            return
        with SessionLocal() as session:
            rec = session.query(QqMessage).filter_by(message_id=mid).first()
            if rec is None:
                session.add(QqMessage(
                    message_id=mid,
                    notice_id=notice_id,
                    sender_id=sender_id,
                    group_id=int(group_id) if group_id is not None else None,
                    text=text or "",
                ))
            elif rec.notice_id != notice_id:
                rec.notice_id = notice_id
            session.commit()

    def _on_self_sent(self, data: dict) -> None:
        """本账号发出的消息（post_type=message_sent）：仅记录作上下文，不建通知。"""
        msg_type = data.get("message_type")
        if msg_type not in ("private", "group"):
            return
        self._store_self_message(
            data.get("target_id") or data.get("user_id"),
            data.get("group_id"),
            _segments_text(data.get("message") or []),
            data.get("message_id"),
            data.get("time"),
        )

    def _store_self_message(self, target_id, group_id, text: str, message_id, ts=None) -> None:
        """写入自发消息表（按 message_id 去重；自动回复「收到」不入库）。"""
        text = (text or "").strip()
        if not text or text == "收到":
            return
        created = datetime.now(timezone.utc)
        if isinstance(ts, (int, float)) and ts > 0:
            created = datetime.fromtimestamp(ts, tz=timezone.utc)
        sid = str(message_id) if message_id is not None else None
        with SessionLocal() as session:
            if sid and session.query(SelfMessage).filter_by(source_id=sid).first():
                return
            session.add(SelfMessage(
                source_id=sid,
                target_id=str(target_id) if target_id is not None else None,
                group_id=int(group_id) if group_id is not None else None,
                text=text,
                created_at=created,
            ))
            session.commit()

    def _on_group_upload(self, data: dict) -> None:
        group_id = int(data.get("group_id") or 0)
        if not self._allowed_group(group_id):
            return
        file_info = data.get("file") or {}
        name = file_info.get("name") or "群文件"
        file_id = file_info.get("id")
        busid = file_info.get("busid")
        sender_id = str(data.get("user_id") or "")
        sender_name = (data.get("sender") or {}).get("nickname") or ""
        dedupe = f"qq_upload:{group_id}:{file_id}" if file_id is not None else None

        with SessionLocal() as session:
            n = _get_or_merge_notice(
                session, sender_id, sender_name, group_id, dedupe, f"[群文件] {name}", name,
                merge_recent=True,
            )
        self._save_upload_file(n.id, name, file_id, busid)
        pipeline.enqueue_notice(n.id)

    # ---------- 附件下载 ----------
    def _save_image(self, notice_id: int, seg_data: dict) -> None:
        """下载消息中的图片段：get_image 回退直接下载 url。桌面已有同名文件则直接复用。"""
        name = seg_data.get("file") or "图片.jpg"
        if not Path(name).suffix:
            name += ".jpg"
        # 保留重下载元数据（图片文件名 / url），文件丢失时据此重新拉取
        file_id = str(seg_data.get("file") or "") or None
        url = seg_data.get("url")
        source_url = url if isinstance(url, str) and url.startswith("http") else None
        try:
            # 首选 get_image(file=文件名)：LLOneBot 按协议下载，最稳，返回 {file:本地路径, url, base64}
            res = self._onebot("get_image", {"file": seg_data.get("file") or name})
            data = _resolve_file_bytes(res, self.access_token)
            if not data and source_url:
                data = _http_get(source_url, self.access_token)
            if data:
                self._store_attachment(
                    notice_id, name, data, Path(name).suffix,
                    file_id=file_id, source_url=source_url,
                )
                return
            log.warning("图片下载失败: %s (url=%r)", name, seg_data.get("url"))
        except Exception:  # noqa: BLE001
            log.exception("下载图片失败: %s", name)
        # 下载失败：退回复用已有同名文件，保住附件关联
        existing = _existing_file(name)
        if existing is not None:
            self._store_attachment(
                notice_id, name, None, Path(name).suffix,
                stored_path=existing, file_id=file_id, source_url=source_url,
            )

    def _save_file_segment(self, notice_id: int, seg_data: dict) -> None:
        """懒下载：消息到达只登记文件元数据，点击超链接时才获取文件。

        一律登记为 pending，等用户点开时由 resolve_pending_file 下载并覆盖同名文件；
        同一条通知已有同名附件（消息重推）则跳过。
        """
        name = seg_data.get("file") or seg_data.get("name") or "文件"
        file_id = seg_data.get("file_id")
        url = seg_data.get("url")
        path = seg_data.get("path")
        file_size = _int_or_none(seg_data.get("file_size") or seg_data.get("size"))
        safe_name = _safe_file_name(name)
        ext = (Path(safe_name).suffix or "").lower()
        with SessionLocal() as session:
            # 消息重推：同一条通知已有同名附件则跳过
            if session.query(Attachment).filter_by(
                notice_id=notice_id, file_name=safe_name
            ).first():
                return
            a = Attachment(
                notice_id=notice_id,
                source="qq",
                file_path="",
                file_name=safe_name,
                file_hash=None,
                file_type=ext.lstrip(".") or None,
                source_url=url if isinstance(url, str) and url else None,
                source_path=path if isinstance(path, str) and path else None,
                file_id=str(file_id) if file_id not in (None, "") else None,
                file_size=file_size,
                pending=True,
            )
            session.add(a)
            session.commit()
            session.refresh(a)
            pipeline.enqueue_attachment(a.id)
            qq_forward.enqueue_forward(a.id)  # 懒下载文档：转发时再取字节

    def resolve_pending_file(self, session, a: Attachment) -> Path | None:
        """点开/取文件时解析附件路径（懒下载 + 丢失后重新下载）。

        1) 已落盘且存在：直接用；
        2) pending，或非 pending 但磁盘文件已丢失：按 file_id / url / path 取字节，
           覆盖同名文件（桌面或已归档子目录），防止文件被改动后仍复用旧内容。
        成功返回路径并更新附件记录（调用方 commit）；失败返回 None。
        """
        if not a.pending:
            p = Path(a.file_path) if a.file_path else None
            if p is not None and p.is_file():
                return p
            # 文件已丢失：无任何取文件元数据则无计可施（手动/监控目录附件无远程来源）
            if not (a.file_id or a.source_url or a.source_path):
                return None
        data = self._fetch_attachment_bytes(a)
        if not data:
            log.warning("获取文件失败，无可用来源: %s", a.file_name)
            return None
        root = Path(get_file_root())
        safe = _safe_file_name(a.file_name or "文件")
        # 同名文件（桌面或已归档子目录）→ 覆盖替换
        target = _existing_file(safe) or (root / safe)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except OSError:
            log.exception("保存下载文件失败: %s", target)
            return None
        self._adopt_file(a, target)
        return target

    def _fetch_attachment_bytes(self, a: Attachment) -> bytes | None:
        """按附件元数据取字节：图片走 get_image，文件走 get_file；再回退 url / 本地路径。"""
        data: bytes | None = None
        is_img = Path(a.file_name or "").suffix.lower() in _IMAGE_SUFFIXES
        if a.file_id:
            try:
                if is_img:
                    res = self._onebot("get_image", {"file": a.file_id})
                else:
                    res = self._onebot("get_file", {"file_id": a.file_id})
                data = _resolve_file_bytes(res, self.access_token)
            except Exception:  # noqa: BLE001
                log.exception("重新获取附件失败: %s", a.file_name)
        if not data and a.source_url and a.source_url.startswith("http"):
            data = _http_get(a.source_url, self.access_token)
        if not data and a.source_path:
            p = Path(a.source_path)
            if p.is_file():
                try:
                    data = p.read_bytes()
                except OSError:
                    data = None
        return data

    @staticmethod
    def _adopt_file(a: Attachment, path: Path) -> None:
        """把已确定的磁盘文件回填到附件记录（调用方负责 commit）。"""
        try:
            a.file_path = str(path)
            a.file_hash = _file_sha256(path)
            a.file_size = path.stat().st_size
            a.pending = False
        except OSError:
            log.exception("读取文件失败: %s", path)

    def _save_upload_file(self, notice_id: int, name: str, file_id, busid) -> None:
        existing = _existing_file(name)
        if existing is not None:
            self._store_attachment(notice_id, name, None, Path(name).suffix, stored_path=existing)
            return
        try:
            res = self._onebot("get_file", {"file_id": file_id, "busid": busid})
            data = _resolve_file_bytes(res, self.access_token)
            if data:
                self._store_attachment(notice_id, name, data, Path(name).suffix)
            else:
                log.warning("get_file(群文件) 未解析出文件字节: %r", res)
        except Exception:  # noqa: BLE001
            log.exception("下载群文件失败")

    def _store_attachment(
        self,
        notice_id: int,
        name: str,
        data: bytes | None,
        suffix: str,
        stored_path: Path | None = None,
        file_id: str | None = None,
        source_url: str | None = None,
        source_path: str | None = None,
    ) -> None:
        """附件登记：默认按原文件名保存到文件根目录（默认桌面）。

        同名文件（桌面或已归档子目录）会被覆盖替换，防止文件被改动后仍复用旧内容；
        stored_path 给定时直接复用，不再写入；写入失败时回退到附件目录的哈希文件名。
        """
        safe_name = _safe_file_name(name)
        if stored_path is None:
            if not data:
                return
            data_hash = hashlib.sha256(data).hexdigest()
            # 同名文件（桌面或已归档子目录）→ 覆盖替换
            target = _existing_file(safe_name) or (Path(get_file_root()) / safe_name)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                stored_path = target
                file_hash = data_hash
            except OSError:
                log.exception("保存到文件根目录失败: %s", target)
                ext = (Path(safe_name).suffix or suffix or "").lower()
                file_hash = data_hash
                stored = ATTACHMENT_DIR / f"{file_hash[:16]}{ext}"
                if not stored.exists():
                    stored.write_bytes(data)
                stored_path = stored
        else:
            try:
                file_hash = _file_sha256(stored_path)
            except OSError:
                log.exception("读取已有同名文件失败: %s", stored_path)
                return
        ext = (Path(safe_name).suffix or suffix or "").lower()
        try:
            file_size = stored_path.stat().st_size
        except OSError:
            file_size = None
        with SessionLocal() as session:
            if session.query(Attachment).filter_by(notice_id=notice_id, file_hash=file_hash).first():
                return  # 同一条通知已挂该文件（消息重推），跳过
            a = Attachment(
                notice_id=notice_id,
                source="qq",
                file_path=str(stored_path),
                file_name=safe_name,
                file_hash=file_hash,
                file_type=ext.lstrip(".") or None,
                file_size=file_size,
                file_id=file_id,
                source_url=source_url,
                source_path=source_path,
            )
            session.add(a)
            session.commit()
            pipeline.enqueue_attachment(a.id)
            # 只转存文档，图片不转存
            if (Path(safe_name).suffix or suffix or "").lower() not in _IMAGE_SUFFIXES:
                qq_forward.enqueue_forward(a.id)

    def _sender_remark(self, sender_id: str) -> str:
        """查询发送者的 QQ 备注（get_stranger_info 的 remark 字段），带缓存。"""
        if sender_id in self._remark_cache:
            return self._remark_cache[sender_id]
        remark = ""
        try:
            info = self._onebot("get_stranger_info", {"user_id": int(sender_id)})
            if isinstance(info, dict):
                remark = (info.get("remark") or "").strip()
        except Exception:  # noqa: BLE001
            remark = ""
        self._remark_cache[sender_id] = remark
        return remark

    def _onebot(self, action: str, params: dict):
        import httpx

        headers = {}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        try:
            resp = httpx.post(f"{self.http_url}/{action}", json=params, headers=headers, timeout=60, trust_env=False)
            data = resp.json()
            if data.get("status") == "ok" or data.get("retcode") == 0:
                return data.get("data")
            return None
        except Exception:  # noqa: BLE001
            return None

    def send_text(self, target_id, group_id: int | None, text: str,
                  quote_message_id=None, at_user_id=None) -> bool:
        """向 QQ 发送文本；quote_message_id 非空时引用回复，at_user_id 非空时群内 @ 某人。"""
        if not text:
            return False
        target = str(target_id) if target_id is not None else ""
        if not target and not group_id:
            return False
        prefix = f"[CQ:reply,id={quote_message_id}]" if quote_message_id else ""
        if group_id and at_user_id:
            prefix += f"[CQ:at,qq={at_user_id}] "
        message = prefix + text

        def _send() -> None:
            # 锁内等待，保证先发起的回复先送达；延迟不阻塞调用方
            with _send_lock:
                time.sleep(random.uniform(_REPLY_DELAY_MIN, _REPLY_DELAY_MAX))
                try:
                    if group_id:
                        self._onebot("send_group_msg", {"group_id": int(group_id), "message": message})
                    else:
                        self._onebot("send_private_msg", {"user_id": int(target), "message": message})
                except Exception:  # noqa: BLE001
                    log.exception("发送 QQ 消息失败")

        threading.Thread(target=_send, name="qq-reply", daemon=True).start()
        return True

    def upload_group_file(self, group_id: int, path, name: str) -> bool:
        """上传本地文件到群文件（OneBot upload_group_file）。

        不能用 _onebot：该动作成功时 data 可能为 null，无法与失败区分。
        """
        import httpx

        headers = {"Authorization": f"Bearer {self.access_token}"} if self.access_token else {}
        try:
            resp = httpx.post(
                f"{self.http_url}/upload_group_file",
                json={"group_id": int(group_id), "file": str(path), "name": name},
                headers=headers, timeout=300, trust_env=False,
            )
            data = resp.json()
            ok = bool(data.get("status") == "ok" or data.get("retcode") == 0)
            if not ok:
                log.warning("upload_group_file 失败: %s", resp.text[:200])
            return ok
        except Exception:  # noqa: BLE001
            log.exception("upload_group_file 请求异常")
            return False

    def latest_message_id(self, notice_id: int) -> str | None:
        """通知对应最近一条 QQ 消息的 message_id（用于引用回复）。"""
        with SessionLocal() as session:
            row = session.scalars(
                select(QqMessage).where(QqMessage.notice_id == notice_id)
                .order_by(QqMessage.id.desc()).limit(1)
            ).first()
            return row.message_id if row else None

    def latest_sender_id(self, notice_id: int) -> str | None:
        """通知对应最近一条群消息的真实发送者 user_id（用于群内 @ 回复）。"""
        with SessionLocal() as session:
            row = session.scalars(
                select(QqMessage)
                .where(QqMessage.notice_id == notice_id, QqMessage.sender_id.is_not(None))
                .order_by(QqMessage.id.desc()).limit(1)
            ).first()
            return row.sender_id if row else None

    def _reply_target(self, notice_id: int):
        """解析回复目标：私聊返回 (sender_id, None)；群聊仅在 @ 过时返回 (真实发送者, group_id)。"""
        with SessionLocal() as session:
            n = session.get(Notice, notice_id)
            if not n or n.source != "qq":
                return None
            if n.group_id is not None:
                if not n.mentioned:
                    return None  # 群里未 @ 本账号：不回复
                sender_id = self.latest_sender_id(notice_id)
                if not sender_id:
                    return None
                return sender_id, int(n.group_id)
            if not n.sender_id:
                return None
            return n.sender_id, None

    def reply_received(self, notice_id: int) -> None:
        """确认收到后，以引用消息形式回复发送者「收到」。"""
        target = self._reply_target(notice_id)
        if not target:
            return
        sender_id, group_id = target
        quote = self.latest_message_id(notice_id)
        self.send_text(sender_id, group_id, "收到", quote_message_id=quote,
                       at_user_id=sender_id if group_id else None)

    def qq_reply_text(self, notice_id: int, text: str) -> bool:
        """引用回复指定通知的发送者，内容自定义（供 AI 指令使用）。"""
        target = self._reply_target(notice_id)
        if not target:
            return False
        sender_id, group_id = target
        quote = self.latest_message_id(notice_id)
        return self.send_text(sender_id, group_id, text, quote_message_id=quote,
                              at_user_id=sender_id if group_id else None)

    def set_online_status(self, status: str) -> bool:
        """设置 QQ 在线状态。status 取值：online / away / invisible / busy / qme / dnd。

        OneBot11 的 status 是数字（QQ 内部状态码）：11 在线、31 离开、41 隐身、
        50 忙碌、60 Q我吧、70 请勿打扰。传字符串会被拒绝。
        LLOneBot 还强制要求 ext_status / battery_status（无扩展状态传 0 / -1）。
        """
        import httpx

        code = _ONLINE_STATUS_CODES.get(status)
        if code is None:
            return False
        headers = {"Authorization": f"Bearer {self.access_token}"} if self.access_token else {}
        payload = {"status": code, "ext_status": 0, "battery_status": -1}
        try:
            resp = httpx.post(
                f"{self.http_url}/set_online_status", json=payload,
                headers=headers, timeout=5, trust_env=False,
            )
            data = resp.json()
            ok = bool(data.get("status") == "ok" or data.get("retcode") == 0)
            if not ok:
                log.warning("设置 QQ 在线状态失败：status=%s resp=%s", status, resp.text[:200])
            return ok
        except Exception as exc:  # noqa: BLE001
            log.warning("设置 QQ 在线状态失败：status=%s err=%s", status, exc)
            return False


# ---------- 工具 ----------

def _short(s) -> str:
    return str(s)[:16]


def _http_get(url: str, token: str) -> bytes | None:
    import httpx

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        resp = httpx.get(url, headers=headers, timeout=60, follow_redirects=True, trust_env=False)
        resp.raise_for_status()
        return resp.content
    except Exception:  # noqa: BLE001
        return None


def _resolve_file_bytes(res, token: str) -> bytes | None:
    """从 get_file 返回中取文件字节：本地路径 / 下载 URL / base64。"""
    if isinstance(res, str):
        if res.startswith("http"):
            return _http_get(res, token)
        p = Path(res)
        return p.read_bytes() if p.exists() else None
    if not isinstance(res, dict):
        return None
    for key in ("file", "url"):
        v = res.get(key)
        if isinstance(v, str) and v:
            if v.startswith("http"):
                data = _http_get(v, token)
                if data:
                    return data
            else:
                p = Path(v)
                if p.exists():
                    return p.read_bytes()
    b64 = res.get("base64")
    if b64:
        try:
            import base64

            return base64.b64decode(b64)
        except Exception:  # noqa: BLE001
            return None
    return None


def _safe_file_name(name: str, fallback: str = "文件") -> str:
    """取纯文件名并替换 Windows 非法字符，防止消息文件名带路径。"""
    n = Path(str(name or "")).name.strip()
    for ch in '<>:"/\\|?*':
        n = n.replace(ch, "_")
    n = n.rstrip(". ")
    return n or fallback


def _existing_file(name: str) -> Path | None:
    """文件根目录下是否已有同名文件：先查根目录，再递归查（已归档到学科子目录）。"""
    safe = _safe_file_name(name)
    root = Path(get_file_root())
    p = root / safe
    if p.is_file():
        return p
    return fileutil.locate_attachment_file(root, safe)


def _int_or_none(value) -> int | None:
    """消息里的文件大小字段可能缺失/为字符串，统一成正整数或 None。"""
    try:
        n = int(value)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def _size_matches(path: Path, expected: int | None) -> bool:
    """文件大小是否与期望一致；期望未知视为匹配（退化为仅按文件名）。"""
    if expected is None:
        return True
    try:
        return path.stat().st_size == expected
    except OSError:
        return False


def _unique_target(root: Path, target: Path) -> Path:
    """目标已存在时追加 (1)/(2)，避免覆盖同名不同内容的文件。"""
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    i = 1
    while True:
        cand = root / f"{stem} ({i}){suffix}"
        if not cand.exists():
            return cand
        i += 1


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _segments_text(segments: list) -> str:
    parts: list[str] = []
    for seg in segments:
        t = seg.get("type")
        d = seg.get("data") or {}
        if t == "text":
            parts.append(d.get("text", ""))
        elif t == "image":
            parts.append("[图片]")
        elif t == "file":
            parts.append(f"[文件:{d.get('file') or d.get('name') or '文件'}]")
        elif t == "at":
            parts.append("@某人")
    return "".join(parts)


def _apply_sender_identity(session, n: Notice, sender_id: str | None) -> None:
    """按发送账号身份预置学科（学科教师）。班主任为复合身份，不强制学科。"""
    if not sender_id or n.subject_id is not None:
        return
    subj = sender_subject_name(sender_id)
    if not subj:
        return
    sid = session.scalar(select(Subject.id).where(Subject.name == subj))
    if sid is not None:
        n.subject_id = sid


def _get_or_merge_notice(
    session,
    sender_id: str,
    sender_name: str,
    group_id: int | None,
    dedupe_key: str | None,
    text: str,
    title: str = "",
    merge_recent: bool = False,
    merge_file_only: bool = False,
    merge_window: int = 90,
    mentioned: bool = True,
) -> Notice:
    """按消息去重；merge_recent 时并入最近未处理通知（群按 group_id，私聊按 sender_id）。

    merge_file_only 时仅并入「仅文件」占位通知（文件在前、文字在后的场景）。
    merge_window 为并入窗口秒数；mentioned 表示群消息是否 @ 了本账号。
    """
    if dedupe_key:
        existing = session.query(Notice).filter_by(dedupe_key=dedupe_key).first()
        if existing:
            if mentioned:
                existing.mentioned = True
            _apply_sender_identity(session, existing, sender_id)
            session.commit()
            session.refresh(existing)
            return existing
    if merge_recent and (sender_id or group_id is not None):
        window = datetime.now(timezone.utc) - timedelta(seconds=merge_window)
        q = session.query(Notice).filter(
            Notice.source == "qq",
            Notice.read_state.in_(["unread", "confirmed"]),
            Notice.received_at >= window,
        )
        # 群消息按群合并（群=一个联系人），私聊按发送者合并
        if group_id is not None and not sender_id:
            q = q.filter(Notice.group_id == int(group_id))
        else:
            q = q.filter(Notice.sender_id == sender_id)
        if merge_file_only:
            q = q.filter(or_(
                Notice.original_text.is_(None),
                Notice.original_text == "",
                Notice.original_text.like("[%"),
            ))
        target = q.order_by(Notice.received_at.desc()).first()
        if target:
            if text:
                # 文字并入「仅文件」占位通知：写入正文、清除文件名标题，交 AI 重新摘要/命名
                target.original_text = text.strip()
                target.content_hash = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()
                target.title = ""
                target.summary = None
            # 文件并入：只刷新时间，不改正文/摘要/标题
            target.received_at = datetime.now(timezone.utc)
            # 已确认/已清除的通知又有新消息：重新置为未读，让「收到」按钮出现。
            if target.read_state == "confirmed":
                target.read_state = "unread"
            if mentioned:
                target.mentioned = True
            _apply_sender_identity(session, target, sender_id)
            session.commit()
            session.refresh(target)
            return target
    n = Notice(
        source="qq",
        source_id=dedupe_key or None,
        dedupe_key=dedupe_key,
        sender_id=sender_id or None,
        sender_name=sender_name or None,
        group_id=group_id or None,
        mentioned=bool(mentioned),
        category="其他",
        title=title,
        original_text=text,
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        read_state="unread",
        received_at=datetime.now(timezone.utc),
    )
    session.add(n)
    _apply_sender_identity(session, n, sender_id)
    session.commit()
    session.refresh(n)
    return n


qq_source = QqSource()
