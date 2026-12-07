"""远程 UI 指令队列：手机 / AI → 桌面主屏看板。

桌面端（WebView）轮询 GET /api/ui/events 消费事件并作用到主屏；
内存态，重启清空，超过 TTL 的旧事件自动丢弃，避免换设备后重放。
"""
from __future__ import annotations

import threading
import time
from typing import Any

MAX_EVENTS = 50
TTL_SECONDS = 60.0

_lock = threading.Lock()
_events: list[dict[str, Any]] = []
_seq = 0


def push(kind: str, **payload: Any) -> dict[str, Any]:
    """写入一条 UI 指令，返回事件本身。"""
    global _seq
    with _lock:
        _seq += 1
        ev = {"id": _seq, "type": kind, "ts": time.time(), **payload}
        _events.append(ev)
        del _events[:-MAX_EVENTS]
        return ev


def poll(after: int = 0) -> dict[str, Any]:
    """取出 id > after 且未过期的事件；同时返回当前最大 id 作为游标。"""
    cutoff = time.time() - TTL_SECONDS
    with _lock:
        fresh = [e for e in _events if e["id"] > after and e["ts"] >= cutoff]
        if any(e["ts"] < cutoff for e in _events):
            _events[:] = [e for e in _events if e["ts"] >= cutoff]
        return {"events": fresh, "last": _seq}
