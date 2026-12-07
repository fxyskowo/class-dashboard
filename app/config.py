"""集中配置：路径、学科、通知类别、颜色等。

所有可调项尽量集中在这里，方便后续迁移到 data/config.json。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

if getattr(sys, "frozen", False):
    # 打包后：静态资源（web/）解包在 _MEIPASS；数据目录放在 exe 同目录的 data/，
    # 便于整包拷走、配置随程序走。exe 所在目录需可写（不要放 Program Files）。
    BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    DATA_DIR = Path(
        os.environ.get("CLASSDASH_DATA_DIR", Path(sys.executable).resolve().parent / "data")
    )
else:
    # 项目根目录（本文件位于 app/config.py，根目录为上一级）
    BASE_DIR = Path(__file__).resolve().parent.parent
    # 数据目录（附件落地、SQLite、备份），外置以便打包升级不覆盖用户数据
    DATA_DIR = Path(os.environ.get("CLASSDASH_DATA_DIR", BASE_DIR / "data"))
ATTACHMENT_DIR = DATA_DIR / "attachments"
BACKUP_DIR = DATA_DIR / "backups"
CONFIG_PATH = DATA_DIR / "config.json"

DB_PATH = DATA_DIR / "dashboard.db"
DB_URL = f"sqlite:///{DB_PATH.as_posix()}"


def ensure_dirs() -> None:
    """确保运行时需要的目录存在。"""
    for d in (DATA_DIR, ATTACHMENT_DIR, BACKUP_DIR):
        d.mkdir(parents=True, exist_ok=True)


# ---- 通知类别与颜色（未读统一红色，确认后按类别分色） ----
CATEGORIES: dict[str, str] = {
    "作业": "#2f6fed",        # 蓝
    "情况反馈": "#d97706",     # 橙（补交/重默/完成情况反馈）
    "课件笔记": "#1fa873",    # 绿
    "喊人通知": "#8a5cf6",    # 紫
    "班级公告": "#0e9aa7",    # 青
    "智慧校园通知": "#7c5cff",  # 靛紫
    "其他": "#8a94a6",        # 灰
}

READ_STATE_COLORS: dict[str, str] = {
    "unread": "#e5484d",      # 未读红底
    "confirmed": "#ffffff",   # 确认后走类别色
    "cleared": "#f0f1f4",     # 已清除（淡灰，仅在"已清除"视图出现）
}

# ---- 学科 ----
DEFAULT_SUBJECTS: list[dict] = [
    {"name": "语文", "color": "#e5484d", "folder_name": "语文", "sort": 1},
    {"name": "数学", "color": "#2f6fed", "folder_name": "数学", "sort": 2},
    {"name": "英语", "color": "#1fa873", "folder_name": "英语", "sort": 3},
    {"name": "物理", "color": "#8a5cf6", "folder_name": "物理", "sort": 4},
    {"name": "化学", "color": "#e8832f", "folder_name": "化学", "sort": 5},
    {"name": "文科化学", "color": "#d97706", "folder_name": "文科化学", "sort": 6},
    {"name": "生物", "color": "#30a46c", "folder_name": "生物", "sort": 7},
    {"name": "政治", "color": "#b3564f", "folder_name": "政治", "sort": 8},
    {"name": "历史", "color": "#c78a3a", "folder_name": "历史", "sort": 9},
    {"name": "地理", "color": "#0e9aa7", "folder_name": "地理", "sort": 10},
    {"name": "其他", "color": "#8a94a6", "folder_name": "其他", "sort": 11},
]

# ---- 归档 ---- 桌面各学科文件夹所在根目录（默认=用户桌面）
def _desktop_dir() -> Path:
    """当前用户的桌面路径；支持 OneDrive / 组策略重定向，避免误建空 Desktop 文件夹。"""
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "Desktop")
                p = Path(os.path.expandvars(str(value)))
                if p.is_dir():
                    return p
        except OSError:
            pass
    p = Path.home() / "Desktop"
    if not p.is_dir() and (Path.home() / "桌面").is_dir():
        return Path.home() / "桌面"
    return p


DEFAULT_ARCHIVE_ROOT = str(_desktop_dir())


class Config:
    """运行时配置，首次运行后从 data/config.json 加载，未配置项用默认值。"""

    def __init__(self) -> None:
        self.data: dict = {}

    def load(self) -> None:
        if CONFIG_PATH.exists():
            try:
                self.data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.data = {}

    def save(self) -> None:
        ensure_dirs()
        CONFIG_PATH.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def set(self, key: str, value) -> None:
        self.data[key] = value


config = Config()


# ---- 发送账号身份（QQ 账号 → 学科教师 / 班主任）----
# account_identities: [{"sender_id", "name", "subject", "is_head"}]
#   subject: 所教学科名（可空）；is_head: 是否班主任。
#   学科教师与班主任可同时存在（复合身份）。

def get_account_identities() -> list[dict]:
    """返回已配置的账号身份列表（副本）。"""
    return [dict(i) for i in (config.get("account_identities") or [])]


def set_account_identities(idents: list[dict]) -> None:
    config.set("account_identities", idents)
    config.save()


def sender_subject_name(sender_id: str) -> str | None:
    """账号所教学科名；未配置学科返回 None。"""
    sid = str(sender_id)
    for ident in get_account_identities():
        if str(ident.get("sender_id")) == sid:
            return ident.get("subject") or None
    return None


def sender_is_head(sender_id: str) -> bool:
    """是否班主任（复合身份，可与学科教师同时存在）。"""
    sid = str(sender_id)
    return any(
        str(i.get("sender_id")) == sid and i.get("is_head")
        for i in get_account_identities()
    )


def sender_display_name(sender_id: str) -> str | None:
    """账号的备注名称（身份配置里的 name）；未配置备注返回 None。"""
    sid = str(sender_id)
    for ident in get_account_identities():
        if str(ident.get("sender_id")) == sid:
            return (ident.get("name") or "").strip() or None
    return None


# ---- ClassIsland 课表接入 ----

def get_classisland_settings() -> dict:
    """ClassIsland 接入配置副本（data_dir / profile / focus_enabled / last_reminder_at 等）。"""
    return dict(config.get("classisland") or {})


def set_classisland_settings(settings: dict) -> None:
    config.set("classisland", settings)
    config.save()


# ---- 收到文档自动转存到网盘（WebDAV）----

def get_cloud_upload() -> dict:
    """云盘转存配置副本（enabled / url / username / password / remote_dir / timeout）。"""
    return dict(config.get("cloud_upload") or {})


def set_cloud_upload(settings: dict) -> None:
    config.set("cloud_upload", settings)
    config.save()


# ---- LLOneBot 运维（自动重启 / exe 路径） ----

DEFAULT_LLONEBOT_EXE = r"D:\LuckyLillia-Desktop-win-x64\LuckyLillia.exe"


def get_llonebot_settings() -> dict:
    """LLOneBot（LuckyLillia）运维配置：exe 路径、自动重启开关、最小重启间隔秒。"""
    d = dict(config.get("llonebot") or {})
    return {
        "exe_path": (d.get("exe_path") or "").strip() or DEFAULT_LLONEBOT_EXE,
        "auto_restart": bool(d.get("auto_restart", True)),
        "restart_min_interval": int(d.get("restart_min_interval") or 180),
        # 断线后是否自动重连；关闭后断线即停止，不再重试
        "auto_reconnect": bool(d.get("auto_reconnect", True)),
    }


def set_llonebot_settings(patch: dict) -> dict:
    d = dict(config.get("llonebot") or {})
    for k in ("exe_path", "auto_restart", "restart_min_interval", "auto_reconnect"):
        if k in patch and patch[k] is not None:
            d[k] = patch[k]
    config.set("llonebot", d)
    config.save()
    return get_llonebot_settings()


# ---- QQ 群聊读取 / 群名映射 ----

def get_qq_group_settings() -> dict:
    """群聊读取设置：白名单群号 + 群号→群名映射（群名为空时运行时查 get_group_info）。"""
    d = dict(config.get("qq") or {})
    whitelist: list[int] = []
    for g in d.get("group_whitelist") or []:
        try:
            whitelist.append(int(g))
        except (TypeError, ValueError):
            continue
    names = {
        str(k): str(v) for k, v in (d.get("group_names") or {}).items() if str(v).strip()
    }
    return {"group_whitelist": sorted(set(whitelist)), "group_names": names}


def set_qq_group_settings(patch: dict) -> dict:
    d = dict(config.get("qq") or {})
    if patch.get("group_whitelist") is not None:
        ids: set[int] = set()
        for g in patch["group_whitelist"]:
            try:
                ids.add(int(g))
            except (TypeError, ValueError):
                continue
        d["group_whitelist"] = sorted(ids)
    if patch.get("group_names") is not None:
        d["group_names"] = {
            str(k): str(v) for k, v in patch["group_names"].items() if str(v).strip()
        }
    config.set("qq", d)
    config.save()
    return get_qq_group_settings()


# ---- 文件转发到 QQ 群（替换 WebDAV 转存） ----

def get_qq_forward() -> dict:
    d = dict(config.get("qq_forward") or {})
    senders = []
    for s in d.get("source_sender_ids") or []:
        s = str(s).strip()
        if s:
            senders.append(s)
    try:
        target = int(d.get("target_group_id") or 0) or None
    except (TypeError, ValueError):
        target = None
    return {
        "enabled": bool(d.get("enabled", False)),
        "source_sender_ids": senders,
        "target_group_id": target,
    }


def set_qq_forward(patch: dict) -> dict:
    d = dict(config.get("qq_forward") or {})
    for k in ("enabled", "source_sender_ids", "target_group_id"):
        if k not in patch:
            continue
        v = patch[k]
        if k == "enabled":
            d[k] = bool(v)
        elif k == "source_sender_ids":
            d[k] = [str(x).strip() for x in (v or []) if str(x).strip()]
        else:
            try:
                d[k] = int(v) if v not in (None, "", 0) else None
            except (TypeError, ValueError):
                d[k] = None
    config.set("qq_forward", d)
    config.save()
    return get_qq_forward()


# ---- 官方 QQ 机器人（开放平台，OneBot 失效时降级接收 @ 消息） ----

def get_qqbot() -> dict:
    d = dict(config.get("qqbot") or {})
    return {
        "enabled": bool(d.get("enabled", False)),
        "app_id": str(d.get("app_id") or "").strip(),
        "fallback_only": bool(d.get("fallback_only", True)),
    }


def set_qqbot(patch: dict) -> dict:
    d = dict(config.get("qqbot") or {})
    for k in ("enabled", "app_id", "fallback_only"):
        if k in patch and patch[k] is not None:
            d[k] = patch[k]
    config.set("qqbot", d)
    config.save()
    return get_qqbot()


# ---- 外观主题（可配置颜色；未配置项用默认值） ----
DEFAULT_THEME: dict = {
    "bg_top": "#eef1f5",
    "bg_bottom": "#dde3ea",
    "card_bg": "#ffffff",
    "text": "#161a20",
    "text_dim": "#4a5563",
    "accent": "#2563eb",
    "emphasis_bg": "#e5484d",  # 旧字段：未读/置顶共用基色，现作新色缺省时的回退
    "unread_bg": "#d9b120",    # 未读通知卡片背景基色
    "pinned_bg": "#d92d20",    # 置顶提醒卡片背景基色
    "summon_bg": "#5fc4f7",    # 喊人通知卡片背景基色
    "zhxy_bg": "#9175ff",      # 智慧校园通知卡片背景基色
    "font_scale": 1.0,  # 全局字号缩放（0.85~1.4）
}


def get_theme() -> dict:
    """返回主题配置副本（含全局色、类别色、学科色覆盖）。"""
    return dict(config.get("theme") or {})


def set_theme(theme: dict) -> None:
    config.set("theme", theme)
    config.save()


def effective_categories() -> dict[str, str]:
    """类别色：内置 CATEGORIES + 用户覆盖。"""
    cats = dict(CATEGORIES)
    override = (get_theme().get("categories") or {})
    for k, v in override.items():
        if k in cats and isinstance(v, str):
            cats[k] = v
    return cats


# ---- 文件归档 / 每日清理 ----

def get_file_root() -> str:
    """文件保存/归档根目录。生产默认桌面，测试可在设置中指定。"""
    v = str(config.get("file_root") or "").strip()
    if not v:
        return DEFAULT_ARCHIVE_ROOT
    # 支持 %USERPROFILE%\Desktop 和 ~/Desktop 这类手填写法
    return os.path.expandvars(os.path.expanduser(v))


def get_archive_time() -> str:
    """每日归档 + 清空通知的触发时间（HH:MM）。"""
    v = config.get("archive_time")
    return str(v).strip() if v else "22:00"


def get_archive_enabled() -> bool:
    """是否启用每日自动归档与清空。"""
    return bool(config.get("archive_enabled", True))


def get_watch_enabled() -> bool:
    """是否启用「手动拷贝文件」目录监控。"""
    return bool(config.get("watch_enabled", True))


# ---- 桌面壁纸半透明背景 ----

def get_wallpaper_bg() -> bool:
    """是否提取桌面壁纸作为看板半透明背景。"""
    return bool(config.get("wallpaper_bg", True))
