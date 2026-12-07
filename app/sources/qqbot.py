"""QQ 官方机器人（开放平台）降级接收。

定位：OneBot（LLOneBot）失效时的备选通道，只接收 @ 机器人的群消息和私聊文字。
官方协议能力受限：读不到群内他人消息、发不了文件、用 openid 而非 QQ 号。

协议要点：
- AppID + Secret 换 access_token（约 2 小时有效，过期前自动刷新）。
- WebSocket 网关：op 10 hello（含心跳间隔）→ 发 op 2 identify（token 前缀 "QQBot "）。
- 心跳 op 1，回执 op 11；op 0 为事件分派。
- 关注的事件：GROUP_AT_MESSAGE_CREATE / C2C_MESSAGE_CREATE。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time

from .. import secrets
from ..config import get_qqbot
from ..db.database import SessionLocal
from ..processing import pipeline

log = logging.getLogger("qqbot")

TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
GATEWAY_URL = "https://api.sgroup.qq.com/gateway"
DEFAULT_WS = "wss://api.sgroup.qq.com/websocket"
# GROUP_AND_C2C_EVENT：群 @ 消息 + 私聊消息
INTENT_GROUP_C2C = 1 << 25

# 官方消息 content 里可能残留的 @ 标记
_AT_TAG = re.compile(r"<@!?\w+>")


class QqBotSource:
    def __init__(self) -> None:
        cfg = get_qqbot()
        self.enabled: bool = cfg["enabled"]
        self.app_id: str = cfg["app_id"]
        self.fallback_only: bool = cfg["fallback_only"]
        self.secret: str = secrets.get("qqbot_secret") or ""
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws = None
        self.connected: bool = False
        self.bot_id: str | None = None
        self._token: str = ""
        self._token_expiry: float = 0.0
        self._seq: int | None = None
        self._seen: set[str] = set()  # 事件去重（官方侧重推）

    # ---------- 生命周期 ----------
    def start(self) -> None:
        self.reload_settings()

    def reload_settings(self) -> None:
        """保存设置后应用：缺配置不连；关闭时断开；重新开启时补线程。"""
        cfg = get_qqbot()
        new_secret = secrets.get("qqbot_secret") or ""
        if cfg["app_id"] != self.app_id or new_secret != self.secret:
            self._token = ""
            self._token_expiry = 0.0
        self.enabled = cfg["enabled"]
        self.app_id = cfg["app_id"]
        self.fallback_only = cfg["fallback_only"]
        self.secret = new_secret
        if not self.enabled:
            self._close_ws()
            return
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, daemon=True, name="qqbot-source")
            self._thread.start()

    def _close_ws(self) -> None:
        ws, loop = self._ws, self._loop
        if ws is not None and loop is not None and loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(ws.close(), loop)
            except Exception:  # noqa: BLE001
                pass
        self.connected = False

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._connect_loop())
        finally:
            self._loop.close()
            self._loop = None

    async def _connect_loop(self) -> None:
        import websockets

        backoff = 2.0
        while True:
            if not (self.enabled and self.app_id and self.secret):
                self.connected = False
                await asyncio.sleep(30)
                continue
            try:
                token = await asyncio.to_thread(self._fetch_token)
                if not token:
                    raise RuntimeError("获取 access_token 失败")
                url = await asyncio.to_thread(self._fetch_gateway, token) or DEFAULT_WS
                async with websockets.connect(url, ping_interval=20, proxy=None) as ws:
                    self._ws = ws
                    self._seq = None
                    heartbeat = await self._handshake(ws, token)
                    log.info("QQ 官方机器人已连接 %s", url)
                    hb_task = asyncio.create_task(self._heartbeat(ws, heartbeat))
                    try:
                        async for raw in ws:
                            self._on_payload(raw)
                    finally:
                        hb_task.cancel()
                    self.connected = False
                backoff = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.connected = False
                log.warning("QQ 官方机器人未连接（%s），%.0f 秒后重试", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    # ---------- 鉴权 / 网关 ----------
    def _fetch_token(self) -> str:
        """换取 access_token，缓存到过期前 60 秒。"""
        if self._token and time.time() < self._token_expiry - 60:
            return self._token
        import httpx

        try:
            resp = httpx.post(
                TOKEN_URL,
                json={"appId": self.app_id, "clientSecret": self.secret},
                timeout=15, trust_env=False,
            )
            data = resp.json()
            token = data.get("access_token") or ""
            ttl = int(data.get("expires_in") or 7200)
            if token:
                self._token = token
                self._token_expiry = time.time() + ttl
            return token
        except Exception:  # noqa: BLE001
            log.exception("获取 QQ 官方机器人 access_token 异常")
            return ""

    def _fetch_gateway(self, token: str) -> str:
        import httpx

        try:
            resp = httpx.get(
                GATEWAY_URL,
                headers={"Authorization": f"QQBot {token}"},
                timeout=15, trust_env=False,
            )
            return (resp.json() or {}).get("url") or DEFAULT_WS
        except Exception:  # noqa: BLE001
            log.warning("获取网关地址失败，使用默认地址")
            return DEFAULT_WS

    async def _handshake(self, ws, token: str) -> float:
        """等待 hello → 发 identify；返回心跳间隔秒数。"""
        hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
        if hello.get("op") != 10:
            raise RuntimeError(f"网关首包非 hello：{hello.get('op')}")
        interval_ms = int((hello.get("d") or {}).get("heartbeat_interval") or 30000)
        await ws.send(json.dumps({
            "op": 2,
            "d": {
                "token": f"QQBot {token}",
                "intents": INTENT_GROUP_C2C,
                "shard": [0, 1],
            },
        }))
        self.connected = True
        return max(5.0, interval_ms / 1000)

    async def _heartbeat(self, ws, interval: float) -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                await ws.send(json.dumps({"op": 1, "d": self._seq}))
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            log.debug("官方机器人心跳结束", exc_info=True)

    # ---------- 事件 ----------
    def _on_payload(self, raw) -> None:
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return
        op = payload.get("op")
        if op == 11:
            return
        if payload.get("s") is not None:
            self._seq = payload.get("s")
        if op != 0:
            return
        t = payload.get("t")
        d = payload.get("d") or {}
        try:
            if t == "READY":
                self.bot_id = str(((d.get("user") or {}).get("id")) or "")
            elif t == "GROUP_AT_MESSAGE_CREATE":
                self._on_group_at(d)
            elif t == "C2C_MESSAGE_CREATE":
                self._on_c2c(d)
        except Exception:  # noqa: BLE001
            log.exception("处理 QQ 官方机器人事件失败")

    def _fallback_ok(self) -> bool:
        """fallback_only 时，OneBot 已连接就不处理，避免重复上板。"""
        if not self.fallback_only:
            return True
        try:
            from .qq import qq_source

            return not qq_source.connected
        except Exception:  # noqa: BLE001
            return True

    def _on_group_at(self, d: dict) -> None:
        msg_id = str(d.get("id") or "")
        if not msg_id or not self._dedupe(msg_id):
            return
        if not self._fallback_ok():
            return
        text = _clean(d.get("content"))
        if not text:
            return
        author = d.get("author") or {}
        person = (author.get("nickname") or author.get("username")
                  or author.get("member_openid") or "群成员")
        group_openid = str(d.get("group_openid") or "")
        group_label = f"官方群·{group_openid[-6:]}" if group_openid else "官方群"
        self._store_notice(msg_id, f"{person}：{text}", group_label)

    def _on_c2c(self, d: dict) -> None:
        msg_id = str(d.get("id") or "")
        if not msg_id or not self._dedupe(msg_id):
            return
        if not self._fallback_ok():
            return
        text = _clean(d.get("content"))
        if not text:
            return
        author = d.get("author") or {}
        person = (author.get("username") or author.get("user_openid") or "QQ 用户")
        self._store_notice(msg_id, text, person)

    def _dedupe(self, msg_id: str) -> bool:
        if msg_id in self._seen:
            return False
        self._seen.add(msg_id)
        if len(self._seen) > 2000:
            self._seen = set(list(self._seen)[-1000:])
        return True

    def _store_notice(self, msg_id: str, text: str, sender_name: str) -> None:
        """写入通知；无 QQ 号/openid 回复能力，sender_id 留空（不会触发自动回复）。"""
        from .qq import _get_or_merge_notice

        with SessionLocal() as session:
            n = _get_or_merge_notice(
                session, None, sender_name, None, f"qqbot:{msg_id}", text,
                merge_recent=False,
            )
            notice_id = n.id
        pipeline.enqueue_notice(notice_id)
        log.info("官方机器人收到消息：%s → %s", sender_name, text[:40])


def _clean(content) -> str:
    text = _AT_TAG.sub("", str(content or ""))
    return " ".join(text.split())


qqbot_source = QqBotSource()
