"""密钥管理：用 Windows 凭据管理器存储 API Key 等敏感信息，不落明文。

用法（交互式录入）：
    python -m app.secrets set deepseek_api_key
用法（命令行直接传值，值不会出现在 shell 历史之外）：
    python -m app.secrets set deepseek_api_key <value>
"""
from __future__ import annotations

import getpass
import sys

try:
    import keyring
except ImportError:  # pragma: no cover - 缺依赖时降级
    keyring = None

SERVICE = "class-dashboard"

# 可用的密钥名
KNOWN_KEYS = {
    "deepseek_api_key": "DeepSeek API Key",
    "qq_access_token": "NapCat/OneBot access_token",
    "qqbot_secret": "QQ 官方机器人 Secret",
}


def get(name: str) -> str | None:
    if keyring is not None:
        try:
            value = keyring.get_password(SERVICE, name)
            if value:
                return value
        except Exception:
            pass
    return None


def set_secret(name: str, value: str) -> None:
    if keyring is None:
        raise RuntimeError("未安装 keyring，无法保存密钥")
    keyring.set_password(SERVICE, name, value)


def delete(name: str) -> None:
    if keyring is None:
        return
    try:
        keyring.delete_password(SERVICE, name)
    except Exception:
        pass


def main(argv: list[str]) -> None:
    if len(argv) < 2 or argv[1] not in ("set", "get", "del"):
        print("用法: python -m app.secrets set|get|del <key> [value]")
        print("可用 key:", ", ".join(KNOWN_KEYS))
        return

    cmd, name = argv[1], argv[2]
    if name not in KNOWN_KEYS:
        print(f"未知 key「{name}」，可用: {', '.join(KNOWN_KEYS)}")
        return

    if cmd == "set":
        value = argv[3] if len(argv) > 3 else getpass.getpass(f"输入 {KNOWN_KEYS[name]}: ")
        set_secret(name, value.strip())
        print(f"已保存 {KNOWN_KEYS[name]} 到 Windows 凭据管理器")
    elif cmd == "get":
        v = get(name)
        print(f"{KNOWN_KEYS[name]}: {'已设置' if v else '未设置'}")
    elif cmd == "del":
        delete(name)
        print(f"已删除 {KNOWN_KEYS[name]}")


if __name__ == "__main__":
    main(sys.argv)
