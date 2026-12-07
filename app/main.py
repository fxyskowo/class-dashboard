"""入口：初始化数据库 → 启动 FastAPI → 启动 WebView2 窗口并置底。"""
from __future__ import annotations

import ctypes
import logging
import os
import socket
import sys
import threading
import time
from pathlib import Path

import webview

from .config import DATA_DIR

DATA_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(Path(DATA_DIR) / "app.log", encoding="utf-8"),
    ],
)

from .config import config
from .db.database import init_db
from .api.server import app as fastapi_app
from .processing import pipeline
from . import qq_forward
from .scheduler.archive import start_scheduler
from .sources.qq import qq_source
from .sources.qqbot import qqbot_source
from .sources.watcher import folder_watcher
try:
    from .sources.zhxy import zhxy_source
except ImportError:  # 智慧校园模块不随公开源码提供
    zhxy_source = None
from .autostart import sync as sync_autostart
from .windows.controller import (
    WindowApi,
    dock,
    hide_from_taskbar,
    keep_position,
    keep_taskbar_hidden,
    layout_bounds,
    start_keep_above,
)

TITLE = "班级桌面看板"

_mutex_handle = None


def _acquire_single_instance() -> bool:
    """用命名互斥锁保证单实例。返回 True 表示本进程是唯一实例。"""
    global _mutex_handle
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.GetLastError.restype = ctypes.c_uint32
    _mutex_handle = kernel32.CreateMutexW(None, 0, "ClassDashboard_SingleInstance")
    return kernel32.GetLastError() != 183  # 183 = ERROR_ALREADY_EXISTS


DEFAULT_SERVER = {"host": "0.0.0.0", "port": 8765}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _server_addr() -> tuple[str, int]:
    """读取配置里的监听地址；默认绑 0.0.0.0:8765 供局域网设备访问。"""
    srv = config.get("server") or {}
    host = str(srv.get("host") or DEFAULT_SERVER["host"])
    try:
        port = int(srv.get("port") or DEFAULT_SERVER["port"])
    except (TypeError, ValueError):
        port = DEFAULT_SERVER["port"]
    return host, port


def _port_available(host: str, port: int) -> bool:
    s = socket.socket()
    try:
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _start_server(host: str, port: int) -> None:
    import uvicorn

    cfg = uvicorn.Config(fastapi_app, host=host, port=port, log_level="warning")
    uvicorn.Server(cfg).run()


def _wait_ready(port: int, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            s = socket.create_connection(("127.0.0.1", port), 0.5)
            s.close()
            return True
        except OSError:
            time.sleep(0.1)
    return False


def _window_geometry() -> tuple[int, int, int, int]:
    """从配置读取窗口几何：有命名布局则按布局计算，否则用存储坐标，未配置则右半屏。"""
    win = config.get("window") or {}
    layout = win.get("layout") or ""
    if layout:
        return layout_bounds(layout)
    x, y, w, h = win.get("x"), win.get("y"), win.get("w"), win.get("h")
    if x is None or y is None or w is None or h is None:
        x, y, w, h = layout_bounds("right_half")
    return int(x), int(y), int(w), int(h)


def main() -> None:
    # 打包后的 exe 也能抓取调试：班级桌面看板.exe --zhxy-probe
    if "--zhxy-probe" in sys.argv:
        try:
            from .sources.zhxy_probe import run as run_zhxy_probe
        except ImportError:
            raise SystemExit("智慧校园探针未包含在此源码发行版中")
        raise SystemExit(run_zhxy_probe())
    if not _acquire_single_instance():
        logging.info("看板已在运行，本进程退出")
        return

    # WebView2 默认拦截无用户手势的自动播放；响铃由前端 <audio> 播放，需要放开
    os.environ.setdefault(
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
        "--autoplay-policy=no-user-gesture-required",
    )

    config.load()
    init_db()

    # 开机自启动：按配置对齐注册表（默认开启）
    sync_autostart(bool(config.get("autostart", True)))

    # 后台处理管线（OCR/AI/文件解析/关联）
    pipeline.start_worker()
    pipeline.initial_scan()

    # 收到文档自动转发到 QQ 群（替代 WebDAV 转存）
    qq_forward.start_forwarder()

    # QQ 消息源（NapCat/OneBot，未配置或未启用时自动跳过）
    qq_source.start()
    # 官方 QQ 机器人（开放平台，OneBot 失效时的降级接收）
    qqbot_source.start()

    # 手动拷贝文件目录监控 + 每日归档/清空通知
    folder_watcher.start()
    start_scheduler()

    # 智慧校园（智慧一中）消息源（已登录设备上复用会话 token）
    if zhxy_source is not None:
        zhxy_source.start()

    host, port = _server_addr()
    if not _port_available(host, port):
        fallback = _free_port()
        logging.warning("监听 %s:%s 不可用，改用随机端口 %s", host, port, fallback)
        port = fallback
    logging.info("看板服务监听 http://%s:%s/（局域网远程页 /m）", host, port)
    threading.Thread(target=_start_server, args=(host, port), daemon=True).start()
    if not _wait_ready(port):
        raise RuntimeError("本地服务启动失败")

    x, y, w, h = _window_geometry()
    webview.create_window(
        TITLE,
        # 加时间戳强制每次启动重新拉取 HTML，避免 WebView2 缓存旧页面
        url=f"http://127.0.0.1:{port}/?t={int(time.time())}",
        width=w,
        height=h,
        x=x,
        y=y,
        frameless=True,
        resizable=False,
        easy_drag=False,
        background_color="#000000",
        js_api=WindowApi(),
    )

    def on_ready() -> None:
        dock(TITLE, x, y, w, h)
        # 启动后几秒内反复重申位置，抵消 pywebview 稍后重置导致的整体上移
        keep_position(TITLE, x, y, w, h)
        # 不显示在任务栏（桌面挂件式）
        hide_from_taskbar(TITLE)
        # 打包后窗口创建慢，pywebview 可能在之后重置样式，循环加固
        keep_taskbar_hidden()
        # 保持在智慧校园上层，但不全局置顶（不影响操作其他应用）
        start_keep_above(TITLE, ["智慧一中", "智慧校园"])

    # start 会阻塞；func 在窗口创建后执行，用于精确落位 + 层级守护。
    # private_mode=False + 固定 storage_path：localStorage 持久化（顶部卡片高度、token、AI 会话）
    webview.start(
        func=on_ready,
        private_mode=False,
        storage_path=str(DATA_DIR / "webview"),
    )


if __name__ == "__main__":
    main()
