"""Win32 窗口控制：工作区计算、置底、置顶、无激活模式、JS 桥接。

用 ctypes 直接调 user32，避免引入 pywin32 依赖。
"""
from __future__ import annotations

import ctypes
import logging
import time
from ctypes import wintypes

import webview

log = logging.getLogger("window")

user32 = ctypes.windll.user32
dwmapi = ctypes.windll.dwmapi

# Windows 11 DWM 系统背景（毛玻璃/亚克力）
DWMWA_SYSTEMBACKDROP_TYPE = 38
DWMSBT_NONE = 1
DWMSBT_MICA = 2
DWMSBT_TRANSIENTWINDOW = 3  # Acrylic

# 声明函数签名，确保 HWND 按指针宽度传递。
# 否则 HWND_TOPMOST(-1) 会被当成 32 位整数，64 位下成了非法句柄，SetWindowPos 静默失败。
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, ctypes.c_uint,
]
user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowW.restype = wintypes.HWND
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
user32.ReleaseCapture.argtypes = []
user32.SendMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, ctypes.c_size_t, ctypes.c_size_t]
user32.SendMessageW.restype = ctypes.c_size_t
user32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD]
user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
user32.GetWindow.argtypes = [wintypes.HWND, ctypes.c_uint]
user32.GetWindow.restype = wintypes.HWND
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL

SPI_GETWORKAREA = 0x0030
HWND_BOTTOM = 1
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
HWND_TOP = 0

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010

GWL_EXSTYLE = -20
GWL_STYLE = -16
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOPMOST = 0x00000008
WS_THICKFRAME = 0x00040000
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002
WM_NCLBUTTONDOWN = 0x00A1
HTCAPTION = 2
SWP_FRAMECHANGED = 0x0020
GW_HWNDPREV = 3
SW_MINIMIZE = 6
SW_HIDE = 0
SW_SHOW = 5

# 是否处于全屏看板模式（模块级，供 zorder-keeper、WindowApi 与 API 路由共享）
_fullscreen = False
_fullscreen_saved_rect: tuple[int, int, int, int] | None = None
_board_windowed = False  # 看板窗口化：占工作区、露出任务栏


def get_work_area() -> tuple[int, int, int, int]:
    """返回主显示器工作区 (x, y, w, h)，已避开任务栏。"""
    rect = wintypes.RECT()
    user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def left_half_bounds() -> tuple[int, int, int, int]:
    x, y, w, h = get_work_area()
    return x, y, w // 2, h


def layout_bounds(name: str) -> tuple[int, int, int, int]:
    """返回命名布局的窗口几何 (x, y, w, h)。

    - right_quarter：右 1/4 屏。
    - right_half（默认）：右半屏。
    """
    x, y, w, h = get_work_area()
    right = x + w
    if name == "right_quarter":
        return right - w // 4, y, w // 4, h
    return right - w // 2, y, w // 2, h


def find_window(title: str) -> int:
    return int(user32.FindWindowW(None, title) or 0)


def set_bottom(hwnd: int) -> None:
    """把窗口放到普通窗口底部（置底）。"""
    user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)


def dock_window(hwnd: int, x: int, y: int, w: int, h: int) -> None:
    """精确落位 + 置底：设置位置、尺寸并放到普通窗口底部。"""
    user32.SetWindowPos(hwnd, HWND_BOTTOM, x, y, w, h, SWP_NOACTIVATE)


def apply_window(hwnd: int, x: int, y: int, w: int, h: int) -> None:
    """精确落位（不置顶：先去掉全局置顶，再放到普通窗口顶部）。"""
    user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
    user32.SetWindowPos(hwnd, HWND_TOP, x, y, w, h, SWP_NOACTIVATE)


def dock(title: str, x: int, y: int, w: int, h: int,
         attempts: int = 60, interval: float = 0.1) -> bool:
    """等待窗口出现后，精确落位（不置顶）。"""
    for _ in range(attempts):
        hwnd = find_window(title)
        if hwnd:
            apply_window(hwnd, x, y, w, h)
            return True
        time.sleep(interval)
    return False


def set_position(hwnd: int, x: int, y: int, w: int, h: int) -> None:
    """仅校正位置/尺寸，不改层级（避免反复把窗口提到前台）。"""
    user32.SetWindowPos(hwnd, 0, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)


def keep_position(title: str, x: int, y: int, w: int, h: int, seconds: float = 6.0) -> None:
    """启动后几秒内反复重申精确位置，覆盖 pywebview 之后可能重置窗口位置的情况。"""
    import threading

    def loop() -> None:
        deadline = time.time() + seconds
        while time.time() < deadline:
            # 已进全屏看板：别再把它改回半屏几何
            if not _fullscreen:
                hwnd = find_window(title)
                if hwnd:
                    try:
                        set_position(hwnd, x, y, w, h)
                    except Exception:  # noqa: BLE001
                        pass
            time.sleep(0.4)

    threading.Thread(target=loop, daemon=True, name="position-keeper").start()


def find_window_by_titles(titles: list[str]) -> int:
    """按多个候选标题查找窗口，返回第一个找到的句柄（找不到返回 0）。"""
    for t in titles:
        hwnd = find_window(t)
        if hwnd:
            return hwnd
    return 0


def start_keep_above(own_title: str, above_titles: list[str], interval: float = 1.0) -> None:
    """后台守护：让本窗口始终位于 above_titles 窗口之上，但不全局置顶。

    智慧校园被其他应用盖住时，本窗口也随之降到那些应用之下，用户仍可正常操作其他应用。
    """
    import threading

    def loop() -> None:
        while True:
            if _fullscreen:
                time.sleep(interval)
                continue
            try:
                mine = find_window(own_title)
                if mine and user32.IsIconic(mine):
                    time.sleep(interval)
                    continue
                above = find_window_by_titles(above_titles)
                if mine and above:
                    # 去掉全局置顶
                    user32.SetWindowPos(mine, HWND_NOTOPMOST, 0, 0, 0, 0,
                                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
                    # 找到 above 上方的窗口，把 mine 插到它下面（即 above 上面）
                    prev = user32.GetWindow(above, GW_HWNDPREV)
                    if prev:
                        user32.SetWindowPos(mine, prev, 0, 0, 0, 0,
                                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
                    else:
                        user32.SetWindowPos(mine, HWND_TOP, 0, 0, 0, 0,
                                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(interval)

    threading.Thread(target=loop, daemon=True, name="zorder-keeper").start()


def set_topmost(hwnd: int, on: bool) -> None:
    user32.SetWindowPos(hwnd, HWND_TOPMOST if on else HWND_NOTOPMOST,
                        0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)


def set_noactivate(hwnd: int, on: bool) -> None:
    """WS_EX_NOACTIVATE：窗口不抢焦点（pinned 挂件模式）。"""
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    if on:
        style |= WS_EX_NOACTIVATE
    else:
        style &= ~WS_EX_NOACTIVATE
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)


def pin_to_bottom(title: str, attempts: int = 60, interval: float = 0.1) -> bool:
    """等待窗口出现后置底。返回是否成功。"""
    for _ in range(attempts):
        hwnd = find_window(title)
        if hwnd:
            set_bottom(hwnd)
            return True
        time.sleep(interval)
    return False


def dock_left_half(title: str, attempts: int = 60, interval: float = 0.1) -> bool:
    """等待窗口出现后，精确落位到左半屏工作区并置底。返回是否成功。"""
    for _ in range(attempts):
        hwnd = find_window(title)
        if hwnd:
            x, y, w, h = left_half_bounds()
            dock_window(hwnd, x, y, w, h)
            return True
        time.sleep(interval)
    return False


def set_resizable(hwnd: int, resizable: bool) -> None:
    """开关可调大小（WS_THICKFRAME），并刷新窗口边框。"""
    style = user32.GetWindowLongW(hwnd, GWL_STYLE)
    if resizable:
        style |= WS_THICKFRAME
    else:
        style &= ~WS_THICKFRAME
    user32.SetWindowLongW(hwnd, GWL_STYLE, style)
    user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)


def apply_toolwindow(hwnd: int) -> None:
    """给窗口加 WS_EX_TOOLWINDOW、清 WS_EX_APPWINDOW 并刷新边框。幂等，可反复调用。"""
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    new = (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
    if new == style:
        return
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new)
    user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)


def refresh_taskbar(hwnd: int) -> None:
    """先隐藏再显示，强制任务栏重建该窗口的按钮。"""
    user32.ShowWindow(hwnd, SW_HIDE)
    user32.ShowWindow(hwnd, SW_SHOW)


def current_window_hwnd() -> int:
    """从 pywebview 取当前窗口真实 HWND（不依赖标题查找）。找不到返回 0。"""
    try:
        native = webview.windows[0].native
        return int(native.Handle.ToInt32())
    except Exception:  # noqa: BLE001
        return 0


def keep_taskbar_hidden(seconds: float = 8.0) -> None:
    """窗口创建后反复加固 TOOLWINDOW 样式，覆盖 pywebview 之后重置样式的窗口期。"""
    import threading

    def loop() -> None:
        deadline = time.time() + seconds
        hwnd = 0
        while time.time() < deadline:
            hwnd = current_window_hwnd()
            if hwnd:
                try:
                    apply_toolwindow(hwnd)
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(0.4)
        if hwnd:
            try:
                refresh_taskbar(hwnd)
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=loop, daemon=True, name="taskbar-hider").start()


def hide_from_taskbar(title: str, attempts: int = 60, interval: float = 0.1) -> bool:
    """给窗口加 WS_EX_TOOLWINDOW，让它不显示在任务栏与 Alt-Tab 中。返回是否成功。"""
    for _ in range(attempts):
        hwnd = find_window(title)
        if hwnd:
            apply_toolwindow(hwnd)
            refresh_taskbar(hwnd)
            return True
        time.sleep(interval)
    return False


def set_window_alpha(hwnd: int, alpha: int) -> None:
    """设置整个窗口的透明度（0-255，255=不透明）。alpha<255 时启用分层窗口玻璃效果。"""
    ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    if alpha >= 255:
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex & ~WS_EX_LAYERED)
        return
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_LAYERED)
    user32.SetLayeredWindowAttributes(hwnd, 0, alpha, LWA_ALPHA)


def apply_acrylic(hwnd: int) -> bool:
    """启用 Windows 11 DWM Acrylic 系统背景（毛玻璃）。失败返回 False。"""
    try:
        value = ctypes.c_int(DWMSBT_TRANSIENTWINDOW)
        hr = dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_SYSTEMBACKDROP_TYPE, ctypes.byref(value), ctypes.sizeof(value)
        )
        return hr == 0
    except Exception:  # noqa: BLE001
        return False


def get_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def _fullscreen_bounds(hwnd: int, work: bool = False) -> tuple[int, int, int, int]:
    """返回窗口所在显示器的边界。work=True 时用工作区（避开任务栏），否则用完整显示器区域。"""
    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HANDLE
    user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFO)]
    user32.GetMonitorInfoW.restype = wintypes.BOOL

    mon = user32.MonitorFromWindow(wintypes.HWND(hwnd), 2)  # MONITOR_DEFAULTTONEAREST
    if mon:
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if user32.GetMonitorInfoW(mon, ctypes.byref(mi)):
            r = mi.rcWork if work else mi.rcMonitor
            return r.left, r.top, r.right - r.left, r.bottom - r.top
    return get_work_area()


def set_fullscreen_state(on: bool, windowed: bool = False) -> bool:
    """进入/退出看板模式（全屏无边框或窗口化）。返回当前是否处于看板模式。

    - windowed=False：铺满显示器（含任务栏区域）。
    - windowed=True：只占工作区，留出底部任务栏。
    两种模式都不置顶，用户可正常切换到其它应用。
    """
    global _fullscreen, _fullscreen_saved_rect, _board_windowed
    title = webview.windows[0].title if webview.windows else "班级桌面看板"
    hwnd = find_window(title)
    if not hwnd:
        log.warning("看板切换失败：找不到窗口 %r", title)
        return False
    if on:
        # 总是重设几何：即便状态已进入，也修复被其它逻辑改小的窗口
        if not _fullscreen:
            _fullscreen_saved_rect = get_window_rect(hwnd)
            _fullscreen = True
        _board_windowed = bool(windowed)
        x, y, w, h = _fullscreen_bounds(hwnd, work=_board_windowed)
        # HWND_TOP 而非 HWND_TOPMOST：铺满但可被其它应用切换/覆盖
        user32.SetWindowPos(hwnd, HWND_TOP, x, y, w, h, SWP_NOACTIVATE)
        log.info("进入看板：hwnd=%s 窗口化=%s 几何=%s", hwnd, _board_windowed, (x, y, w, h))
    elif not on and _fullscreen:
        x, y, w, h = _fullscreen_saved_rect or layout_bounds("right_half")
        user32.SetWindowPos(hwnd, HWND_NOTOPMOST, x, y, w, h, SWP_NOACTIVATE)
        _fullscreen = False
        _fullscreen_saved_rect = None
        log.info("退出看板：恢复几何=%s", (x, y, w, h))
    return _fullscreen


def drop_topmost_for_external() -> None:
    """全屏看板打开外部文件/链接前，去掉置顶让外部应用显示在最前。

    保持 _fullscreen=True（几何不变），不自动恢复；用户点回看板时由系统原生提升到前台。
    """
    if not _fullscreen:
        return
    hwnd = current_window_hwnd() or find_window(
        webview.windows[0].title if webview.windows else "班级桌面看板"
    )
    if hwnd:
        set_topmost(hwnd, False)


_detail_window = None


class DetailApi:
    """独立详情窗口的 JS 接口：关闭、移动、拖拽右下角调整尺寸。"""

    def close(self) -> None:
        if _detail_window is not None:
            _detail_window.destroy()

    def move(self, x: float, y: float) -> None:
        """按屏幕逻辑像素移动窗口。

        不走 pywebview 的 Window.move：本模块给 SetWindowPos 设了严格 argtypes，
        pywebview 内部传 None 当 cx/cy 会抛 TypeError。
        """
        hwnd = find_window("通知详情")
        if not hwnd:
            return
        try:
            scale = (user32.GetDpiForWindow(wintypes.HWND(hwnd)) or 96) / 96.0
        except Exception:  # noqa: BLE001
            scale = 1.0
        user32.SetWindowPos(
            wintypes.HWND(hwnd),
            None,
            int(x * scale),
            int(y * scale),
            0,
            0,
            SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
        )

    def resize(self, width: float, height: float) -> None:
        if _detail_window is None:
            return
        w = max(360, min(int(width), 4000))
        h = max(240, min(int(height), 4000))
        _detail_window.resize(w, h)


def _on_detail_closed() -> None:
    global _detail_window
    _detail_window = None


def open_detail_window(url: str, anchor_title: str = "") -> bool:
    """在独立系统窗口打开通知详情，可拖到看板窗口之外。返回是否成功。

    复用已开窗口（只换 URL）；窗口关闭后自动重建。
    """
    global _detail_window
    if not webview.windows:
        return False
    win = _detail_window
    if win is not None:
        try:
            win.load_url(url)
            win.show()
            return True
        except Exception:  # noqa: BLE001  窗口已被销毁
            _detail_window = None

    ax, ay, aw, ah = get_work_area()
    w = min(760, int(aw * 0.9))
    h = min(780, int(ah * 0.9))
    x = max(ax, ax + (aw - w) // 2)
    y = max(ay, ay + (ah - h) // 2)
    # 有看板窗口时，默认落在它左侧（不盖住看板）
    anchor = find_window(anchor_title) if anchor_title else 0
    if anchor:
        bx, by, bw, bh = get_window_rect(anchor)
        left = bx - w - 16
        if left >= ax:
            x = left
            y = max(ay, min(ay + ah - h, by))

    try:
        from ..config import get_theme

        bg = str(get_theme().get("card_bg") or "")
        bg = "#" + bg.lstrip("#") if bg else ""
        if len(bg) not in (4, 7):
            bg = "#12161d"
    except Exception:  # noqa: BLE001
        bg = "#12161d"
    try:
        win = webview.create_window(
            "通知详情",
            url=url,
            width=w,
            height=h,
            x=x,
            y=y,
            min_size=(360, 240),
            background_color=bg,
            frameless=True,
            easy_drag=False,
            js_api=DetailApi(),
        )
    except Exception as exc:  # noqa: BLE001  无 GUI 环境
        log.warning("创建独立详情窗口失败：%s", exc)
        return False
    if win is None:
        return False
    win.events.closed += _on_detail_closed
    _detail_window = win
    return True


class WindowApi:
    """暴露给前端 JS 的窗口操作（window.pywebview.api.*）。"""

    def close(self) -> None:
        if webview.windows:
            webview.windows[0].destroy()

    def minimize(self) -> None:
        if not webview.windows:
            return
        hwnd = find_window(webview.windows[0].title)
        if hwnd:
            user32.ShowWindow(hwnd, SW_MINIMIZE)
        else:
            webview.windows[0].minimize()

    def toggle_fullscreen(self) -> None:
        if webview.windows:
            webview.windows[0].toggle_fullscreen()

    def set_fullscreen(self, on: bool) -> bool:
        return set_fullscreen_state(on)

    def is_fullscreen(self) -> bool:
        return _fullscreen

    def toggle_pin(self) -> bool:
        """切换置顶（覆盖在其他窗口上）。返回当前是否置顶。"""
        if not webview.windows:
            return False
        hwnd = find_window(webview.windows[0].title)
        if hwnd:
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            topmost = bool(style & WS_EX_TOPMOST)
            set_topmost(hwnd, not topmost)
            return not topmost
        return False

    def toggle_lock(self) -> bool:
        """切换「锁定」：解锁后可拖拽/调整大小。返回切换后是否锁定。"""
        if not webview.windows:
            return True
        hwnd = find_window(webview.windows[0].title)
        if not hwnd:
            return True
        style = user32.GetWindowLongW(hwnd, GWL_STYLE)
        currently_resizable = bool(style & WS_THICKFRAME)
        set_resizable(hwnd, not currently_resizable)
        return currently_resizable  # 新的 locked 状态

    def start_drag(self) -> None:
        """从任意位置发起窗口拖动（配合前端 mousedown）。"""
        if not webview.windows:
            return
        hwnd = find_window(webview.windows[0].title)
        if hwnd:
            user32.ReleaseCapture()
            user32.SendMessageW(hwnd, WM_NCLBUTTONDOWN, HTCAPTION, 0)

    def save_position(self) -> dict | None:
        """把当前窗口位置/尺寸写回 config.json，下次启动沿用。"""
        if not webview.windows:
            return None
        hwnd = find_window(webview.windows[0].title)
        if not hwnd:
            return None
        x, y, w, h = get_window_rect(hwnd)
        from ..config import config

        win = dict(config.get("window") or {})
        win.update({"x": x, "y": y, "w": w, "h": h})
        config.set("window", win)
        config.save()
        return {"x": x, "y": y, "w": w, "h": h}

    def get_layout(self) -> str:
        """返回当前布局名。"""
        from ..config import config

        win = dict(config.get("window") or {})
        return win.get("layout") or "right_half"

    def set_layout(self, name: str) -> dict | None:
        """切换布局：计算几何、立即应用并保存到配置。"""
        if not webview.windows:
            return None
        from ..config import config

        win = dict(config.get("window") or {})
        x, y, w, h = layout_bounds(name)
        hwnd = find_window(webview.windows[0].title)
        if hwnd:
            apply_window(hwnd, x, y, w, h)
        win["layout"] = name
        win.update({"x": x, "y": y, "w": w, "h": h})
        config.set("window", win)
        config.save()
        return {"layout": name, "x": x, "y": y, "w": w, "h": h}
