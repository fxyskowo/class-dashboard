"""开机自启动：通过 HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run 注册表项管理。

命令固定指向本项目的 launch.pyw（用 venv 的 pythonw.exe 运行，不弹控制台）。
"""
from __future__ import annotations

import sys
import winreg

from .config import BASE_DIR

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_NAME = "班级桌面看板"


def pythonw_path() -> str:
    if getattr(sys, "frozen", False):
        return sys.executable
    return str(BASE_DIR / ".venv" / "Scripts" / "pythonw.exe")


def launch_pyw() -> str:
    if getattr(sys, "frozen", False):
        return sys.executable
    return str(BASE_DIR / "launch.pyw")


def command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    return f'"{pythonw_path()}" "{launch_pyw()}"'


def is_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, APP_NAME)
        return bool(value)
    except FileNotFoundError:
        return False
    except OSError:
        return False


def enable() -> None:
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, command())


def disable() -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, APP_NAME)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def sync(enabled: bool) -> None:
    """按配置标志对齐注册表状态（幂等）。"""
    if enabled:
        enable()
    else:
        disable()


def main(argv: list[str]) -> None:
    if len(argv) < 2 or argv[1] not in ("on", "off", "status"):
        print("用法: python -m app.autostart on|off|status")
        return
    cmd = argv[1]
    if cmd == "on":
        enable()
        print(f"已启用开机自启动：{command()}")
    elif cmd == "off":
        disable()
        print("已关闭开机自启动")
    else:
        print("开机自启动：", "已启用" if is_enabled() else "未启用")


if __name__ == "__main__":
    main(sys.argv)
