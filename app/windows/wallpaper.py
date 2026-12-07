"""裁取看板窗口所在区域的桌面壁纸，供前端模拟半透明窗口背景。

Windows 上 pywebview/WebView2 窗口无法可靠地真实透明，因此改为：
读取系统当前壁纸，按 Windows 的填充方式铺满虚拟桌面，再裁出窗口矩形区域。
看板把该图铺在窗口底层，并叠加半透明主题色，视觉上接近桌面透出。
"""
from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes
from io import BytesIO
from pathlib import Path

from PIL import Image

SPI_GETDESKWALLPAPER = 0x0073
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

user32 = ctypes.windll.user32
user32.SystemParametersInfoW.argtypes = [
    wintypes.UINT,
    wintypes.UINT,
    wintypes.LPVOID,
    wintypes.UINT,
]
user32.SystemParametersInfoW.restype = wintypes.BOOL
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL

_MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL,
    wintypes.HMONITOR,
    wintypes.HDC,
    ctypes.POINTER(wintypes.RECT),
    wintypes.LPARAM,
)

# 缓存铺好的整张虚拟桌面壁纸；键含路径、mtime 与尺寸/样式
_canvas_cache: dict[tuple, Image.Image] = {}
_cache_lock = threading.Lock()


class _WallpaperStyle:
    __slots__ = ("style", "tile")

    def __init__(self, style: int, tile: bool) -> None:
        self.style = style
        self.tile = tile


def _wallpaper_path() -> str:
    buf = ctypes.create_unicode_buffer(32768)
    ok = user32.SystemParametersInfoW(SPI_GETDESKWALLPAPER, len(buf), buf, 0)
    return buf.value if ok and buf.value else ""


def _wallpaper_style() -> _WallpaperStyle:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as key:
            style = int(winreg.QueryValueEx(key, "WallpaperStyle")[0])
            tile = str(winreg.QueryValueEx(key, "TileWallpaper")[0]).strip() == "1"
    except (OSError, ValueError):
        style, tile = 10, False  # 默认「填充」
    return _WallpaperStyle(style, tile)


def _virtual_screen() -> tuple[int, int, int, int]:
    return (
        user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
        max(1, user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)),
        max(1, user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)),
    )


def _monitor_rects(vx: int, vy: int, vw: int, vh: int) -> list[tuple[int, int, int, int]]:
    """枚举显示器矩形（x, y, w, h）。失败时退回整个虚拟屏幕。"""
    rects: list[tuple[int, int, int, int]] = []

    def _collect(hmon, hdc, lprc, data) -> bool:  # noqa: ANN001
        r = lprc.contents
        rects.append((r.left, r.top, r.right - r.left, r.bottom - r.top))
        return True

    try:
        user32.EnumDisplayMonitors(0, 0, _MONITORENUMPROC(_collect), 0)
    except Exception:  # noqa: BLE001
        rects = []
    return rects or [(vx, vy, vw, vh)]


def _build_region(
    img: Image.Image, width: int, height: int, style: int, tile: bool
) -> Image.Image:
    """按 Windows 壁纸样式把一张图铺入单块区域。"""
    iw, ih = img.size
    region = Image.new("RGB", (width, height), (0, 0, 0))
    if iw <= 0 or ih <= 0:
        return region
    if tile:
        for y in range(0, height, ih):
            for x in range(0, width, iw):
                region.paste(img, (x, y))
        return region
    if style == 2:  # 拉伸
        return img.resize((width, height), Image.Resampling.LANCZOS).convert("RGB")
    if style == 6:  # 适应（留黑边）
        scale = min(width / iw, height / ih)
        size = (max(1, round(iw * scale)), max(1, round(ih * scale)))
        region.paste(img.resize(size, Image.Resampling.LANCZOS),
                     ((width - size[0]) // 2, (height - size[1]) // 2))
        return region
    if style == 0:  # 居中（不缩放）
        region.paste(img, ((width - iw) // 2, (height - ih) // 2))
        return region
    # 填充 (10) 及其它未知值：等比铺满，居中裁切
    scale = max(width / iw, height / ih)
    size = (max(width, round(iw * scale)), max(height, round(ih * scale)))
    region.paste(img.resize(size, Image.Resampling.LANCZOS),
                 ((width - size[0]) // 2, (height - size[1]) // 2))
    return region


def _build_canvas(
    img: Image.Image, vx: int, vy: int, vw: int, vh: int,
    spec: _WallpaperStyle, monitors: list[tuple[int, int, int, int]],
) -> Image.Image:
    """按 Windows 壁纸样式铺满虚拟桌面；多显示器时各屏分别填充（Span 除外）。"""
    canvas = Image.new("RGB", (vw, vh), (0, 0, 0))
    if img.size[0] <= 0 or img.size[1] <= 0:
        return canvas
    if spec.style == 22:  # 跨区：整张图横跨全部显示器
        region = _build_region(img, vw, vh, 10, spec.tile)
        canvas.paste(region, (0, 0))
        return canvas
    for mx, my, mw, mh in monitors:
        region = _build_region(img, mw, mh, spec.style, spec.tile)
        canvas.paste(region, (mx - vx, my - vy))
    return canvas


def _desktop_canvas() -> Image.Image | None:
    path = _wallpaper_path()
    if not path:
        return None
    p = Path(path)
    try:
        mtime = p.stat().st_mtime_ns
    except OSError:
        return None
    vx, vy, vw, vh = _virtual_screen()
    spec = _wallpaper_style()
    monitors = _monitor_rects(vx, vy, vw, vh)
    key = (str(p), mtime, vx, vy, vw, vh, spec.style, spec.tile, tuple(monitors))
    with _cache_lock:
        cached = _canvas_cache.get(key)
    if cached is not None:
        return cached
    try:
        with Image.open(p) as src:
            img = src.convert("RGB")
    except Exception:  # noqa: BLE001  壁纸不存在/格式不支持
        return None
    canvas = _build_canvas(img, vx, vy, vw, vh, spec, monitors)
    with _cache_lock:
        _canvas_cache.clear()
        _canvas_cache[key] = canvas
    return canvas


def window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    rect = wintypes.RECT()
    if not hwnd or not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    w, h = rect.right - rect.left, rect.bottom - rect.top
    if w <= 0 or h <= 0:
        return None
    return rect.left, rect.top, w, h


def capture_window_background(hwnd: int) -> bytes | None:
    """返回窗口区域对应的壁纸 JPEG 字节；无壁纸或取窗口失败时返回 None。"""
    rect = window_rect(hwnd)
    if rect is None:
        return None
    canvas = _desktop_canvas()
    if canvas is None:
        return None
    x, y, w, h = rect
    vx, vy, vw, vh = _virtual_screen()
    left = max(0, min(vw - 1, x - vx))
    top = max(0, min(vh - 1, y - vy))
    right = max(left + 1, min(vw, left + w))
    bottom = max(top + 1, min(vh, top + h))
    crop = canvas.crop((left, top, right, bottom))
    if crop.size != (w, h):
        # 窗口超出虚拟屏幕（极少见）：补齐到窗口大小，避免前端拉伸错位
        padded = Image.new("RGB", (w, h), (0, 0, 0))
        padded.paste(crop, (0, 0))
        crop = padded
    buf = BytesIO()
    crop.save(buf, format="JPEG", quality=85)
    return buf.getvalue()
