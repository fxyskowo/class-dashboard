"""从 GitHub Releases 检查并安装更新。

更新服务器就是公开仓库的 Releases：`/releases/latest` 返回最新 tag、
更新说明和附件。附件使用固定文件名 `ClassDashboard-win-x64.exe`，
旁边附 `.sha256` 校验文件。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import config
from .version import CURRENT_VERSION, GITHUB_REPO

ASSET_NAME = "ClassDashboard-win-x64.exe"
CHECK_INTERVAL = 600  # 秒；成功结果缓存，避免触发 GitHub API 限流
USER_AGENT = "ClassDashboard-Updater"

_cache: dict[str, Any] = {"at": 0.0, "data": None}
_lock = threading.Lock()


def _setting(key: str, default: str = "") -> str:
    value = config.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return default


def _repo() -> str:
    return _setting("update_repo", GITHUB_REPO)


def _api_url(repo: str) -> str:
    override = _setting("update_api")
    if override:
        return override.replace("{repo}", repo)
    return f"https://api.github.com/repos/{repo}/releases/latest"


def _mirror(url: str) -> str:
    """下载镜像前缀（如 https://gh-proxy.com/），只作用于附件下载地址。"""
    prefix = _setting("update_mirror")
    if prefix and url.startswith("https://github.com/"):
        return prefix.rstrip("/") + "/" + url
    return url


def _get(url: str, timeout: float = 15.0, raw: bool = False):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json" if not raw else "*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _parse_version(value: str) -> tuple[int, int, int]:
    nums = re.findall(r"\d+", str(value or ""))
    parts = [int(n) for n in nums[:3]]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)  # type: ignore[return-value]


def _pick_asset(release: dict) -> dict | None:
    assets = release.get("assets") or []
    for a in assets:
        if a.get("name") == ASSET_NAME:
            return a
    for a in assets:
        name = str(a.get("name") or "")
        if name.lower().endswith(".exe"):
            return a
    return None


def _sidecar_asset(release: dict, asset: dict) -> dict | None:
    target = f"{asset.get('name')}.sha256"
    for a in release.get("assets") or []:
        if a.get("name") == target:
            return a
    return None


def check(force: bool = False) -> dict[str, Any]:
    """返回更新状态。网络失败时带 error 字段，不抛异常。"""
    repo = _repo()
    result: dict[str, Any] = {
        "configured": bool(repo),
        "current": CURRENT_VERSION,
        "latest": "",
        "available": False,
        "notes": "",
        "published_at": "",
        "asset_size": 0,
        "html_url": "",
        "error": "",
    }
    if not repo:
        result["error"] = "未配置发布仓库（update_repo）。"
        return result
    if not force:
        with _lock:
            cached = _cache.get("data")
            if cached and time.time() - float(_cache.get("at") or 0) < CHECK_INTERVAL:
                return cached

    try:
        raw = _get(_api_url(repo))
        release = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            result["error"] = "仓库或 Release 不存在，检查 update_repo。"
        elif e.code == 403:
            result["error"] = "GitHub API 限流，稍后再试。"
        else:
            result["error"] = f"GitHub API 返回 {e.code}"
        return result
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        result["error"] = f"无法连接 GitHub：{e}"
        return result
    except (ValueError, KeyError) as e:
        result["error"] = f"Release 数据无效：{e}"
        return result

    tag = str(release.get("tag_name") or "").strip()
    latest = tag[1:] if tag[:1] in ("v", "V") else tag
    asset = _pick_asset(release)
    result.update(
        {
            "latest": latest,
            "available": bool(latest) and _parse_version(latest) > _parse_version(CURRENT_VERSION),
            "notes": str(release.get("body") or ""),
            "published_at": str(release.get("published_at") or ""),
            "asset_size": int((asset or {}).get("size") or 0),
            "html_url": str(release.get("html_url") or ""),
        }
    )
    if result["available"] and not asset:
        result["error"] = f"Release 中没有 {ASSET_NAME} 附件。"
        result["available"] = False

    with _lock:
        _cache["at"] = time.time()
        _cache["data"] = result
    return result


def _download(url: str, dest: Path) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as f:
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            f.write(chunk)
    tmp.replace(dest)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_updater(exe_dir: Path) -> Path:
    """生成等待旧进程退出后替换 exe 的批处理。参数用 ASCII 路径传入，避免编码问题。"""
    bat = exe_dir / "update.bat"
    bat.write_text(
        "@echo off\r\n"
        "setlocal enableextensions\r\n"
        "set \"N=0\"\r\n"
        ":wait\r\n"
        "del /f \"%~1\" >nul 2>&1\r\n"
        "if not exist \"%~1\" goto replace\r\n"
        "set /a N+=1\r\n"
        "if %N% geq 60 goto fail\r\n"
        "timeout /t 1 /nobreak >nul\r\n"
        "goto wait\r\n"
        ":replace\r\n"
        "move /y \"%~2\" \"%~1\" >nul 2>&1\r\n"
        "if errorlevel 1 goto fail\r\n"
        "start \"\" \"%~1\"\r\n"
        "del \"%~f0\" >nul 2>&1\r\n"
        "exit /b 0\r\n"
        ":fail\r\n"
        "exit /b 1\r\n",
        encoding="ascii",
    )
    return bat


def install() -> dict[str, Any]:
    """下载最新版、校验、启动替换脚本。调用方随后应退出程序。"""
    if not getattr(sys, "frozen", False):
        return {"ok": False, "error": "源码运行不支持自动替换，请手动下载发行包。"}
    state = check(force=True)
    if state.get("error"):
        return {"ok": False, "error": state["error"]}
    if not state.get("available"):
        return {"ok": False, "error": "已是最新版本。"}

    repo = _repo()
    try:
        release = json.loads(_get(_api_url(repo)).decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"获取 Release 失败：{e}"}
    asset = _pick_asset(release)
    if not asset:
        return {"ok": False, "error": f"Release 中没有 {ASSET_NAME} 附件。"}
    sidecar = _sidecar_asset(release, asset)
    if not sidecar:
        return {"ok": False, "error": f"缺少 {asset['name']}.sha256，拒绝安装。"}

    exe_dir = Path(sys.executable).resolve().parent
    target = exe_dir / f"{ASSET_NAME}.new"
    try:
        _download(_mirror(str(asset["browser_download_url"])), target)
        expected = _get(_mirror(str(sidecar["browser_download_url"])), raw=True).decode(
            "utf-8", "ignore"
        )
        expected = (re.findall(r"[0-9a-fA-F]{64}", expected) or [""])[0].lower()
        actual = _sha256(target)
        if not expected or actual != expected:
            target.unlink(missing_ok=True)
            return {"ok": False, "error": "SHA256 校验失败，已删除下载文件。"}
    except Exception as e:  # noqa: BLE001
        target.unlink(missing_ok=True)
        return {"ok": False, "error": f"下载失败：{e}"}

    bat = _write_updater(exe_dir)
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    subprocess.Popen(
        ["cmd", "/c", str(bat), sys.executable, str(target)],
        cwd=str(exe_dir),
        creationflags=flags,
        close_fds=True,
    )
    return {"ok": True, "version": state["latest"], "target": str(target)}
