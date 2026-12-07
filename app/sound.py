"""看板响铃：Windows 内置 winsound，无第三方依赖。

ClassIsland 插件的 NotificationContent 没有音效接口，且上下课铃声由 ClassIsland
自身设置控制；为避免耦合与误触，立即通知的「响铃」由看板（PC）播放。
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

from .config import DATA_DIR

log = logging.getLogger("sound")

# 默认响铃：QQ 消息提示音（随项目复制到 data/sounds，避免依赖 QQ 安装目录版本号）
DEFAULT_RING_FILE = DATA_DIR / "sounds" / "qq_msg.wav"

# 同一时刻只播放一遍：重复请求会截断前一次，产生「卡带/电流音」
_play_lock = threading.Lock()
_playing_until = 0.0


def play_ring(path: str | None = None) -> None:
    """后台播放响铃：给 wav 文件则异步播放，否则三声短 Beep。非阻塞。"""
    threading.Thread(target=_play, args=(path,), daemon=True, name="ring-sound").start()


def _wav_seconds(path: Path) -> float:
    try:
        import wave

        with wave.open(str(path), "rb") as f:
            rate = f.getframerate() or 1
            return f.getnframes() / float(rate)
    except Exception:  # noqa: BLE001
        return 0.0


def _play(path: str | None) -> None:
    import time

    global _playing_until
    try:
        import winsound
    except ImportError:  # 非 Windows 环境静默跳过
        return
    target = Path(path) if path else DEFAULT_RING_FILE
    with _play_lock:
        now = time.monotonic()
        if now < _playing_until:
            log.info("响铃正在播放，跳过重复请求")
            return
        seconds = _wav_seconds(target) if target.is_file() else 1.8
        _playing_until = now + max(seconds, 0.6)
    if not target.is_file():
        log.warning("响铃文件不存在：%s，改用内置提示音", target)
    if target.is_file():
        try:
            # winsound.PlaySound 成功时返回 None，只有失败才返回 False
            ok = winsound.PlaySound(
                str(target), winsound.SND_FILENAME | winsound.SND_ASYNC
            )
            if ok is not False:
                log.info("播放响铃：%s", target)
                return
            log.warning("响铃文件播放被系统拒绝：%s", target)
        except Exception:  # noqa: BLE001
            log.warning("响铃文件播放失败，改用内置提示音", exc_info=True)
    try:
        # 三组双音，组间留白（不能 Beep(0)，0Hz 会直接抛异常中断）
        for _ in range(3):
            winsound.Beep(880, 180)
            winsound.Beep(1320, 240)
            time.sleep(0.18)
        log.info("播放内置提示音")
    except Exception:  # noqa: BLE001
        log.warning("内置提示音失败，改用系统提示音", exc_info=True)
        try:
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:  # noqa: BLE001
            log.warning("系统提示音播放失败", exc_info=True)
