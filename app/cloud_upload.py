"""收到文档自动转存到 WebDAV 网盘。

推荐用本机 OpenList（alist 的 fork）把阿里云盘/百度/123/夸克等挂成 WebDAV：
  OpenList WebDAV 地址默认 http://127.0.0.1:5244/dav，用户名/密码即 OpenList 账号。
只转存文档，不转存图片。懒下载（pending）文档在转存时按文件元数据取字节到暂存目录，
上传完成后立即删除暂存文件；附件记录仍保持 pending（file_path 为空），用户之后点开时
照常走原有懒下载流程落桌面。
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from pathlib import Path
from urllib.parse import quote

from .config import DATA_DIR, get_cloud_upload
from .db.database import SessionLocal
from .db.models import Attachment

log = logging.getLogger("cloud_upload")

# 懒下载文档的临时落盘目录（上传成功或失败后都删除，不留档）
CLOUD_STAGING_DIR = DATA_DIR / "cloud_staging"

# 图片扩展名：图片不转存（与 qq._IMAGE_SUFFIXES 一致）
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}

_q: "queue.Queue[int]" = queue.Queue()

# 首次失败后每次重试前的等待秒数（共 3 次重试，合计 4 次尝试）
_RETRY_DELAYS = (5, 15, 60)


def enqueue_upload(attachment_id: int) -> None:
    """登记一条待转存的附件（由 QQ 消息源在文档落定后调用）。"""
    _q.put(attachment_id)


def start_uploader() -> None:
    """启动后台转存线程（幂等：只在入口调用一次）。"""
    threading.Thread(target=_upload_worker, daemon=True, name="cloud-uploader").start()
    log.info("云盘转存线程已启动")


def _upload_worker() -> None:
    while True:
        try:
            aid = _q.get(timeout=1)
        except queue.Empty:
            continue
        try:
            upload_attachment(aid)
        except Exception:  # noqa: BLE001
            log.exception("转存附件 #%s 失败", aid)


def _is_image(a: Attachment) -> bool:
    """按 mime / file_type / 文件名后缀判断是否图片（图片不转存）。"""
    if a.mime and a.mime.lower().startswith("image/"):
        return True
    ext = (a.file_type or "").strip().lower()
    ext = ("." + ext.lstrip(".")) if ext else (Path(a.file_name or "").suffix or "").lower()
    return ext in _IMAGE_SUFFIXES


def _remote_url(cfg: dict, file_name: str) -> str:
    """拼出 WebDAV 目标 URL：根 + 可选子目录 + 文件名（UTF-8 百分号编码）。"""
    parts = [(cfg.get("url") or "").strip().rstrip("/")]
    remote_dir = (cfg.get("remote_dir") or "").strip().strip("/")
    if remote_dir:
        parts.append(quote(remote_dir, safe="/"))
    parts.append(quote(file_name or "文件", safe=""))
    return "/".join(p for p in parts if p)


def upload_attachment(attachment_id: int) -> None:
    """把单个文档附件上传到 WebDAV；成功回写 cloud_path。"""
    cfg = get_cloud_upload()
    if not cfg.get("enabled"):
        return
    if not (cfg.get("url") or "").strip():
        log.warning("云盘转存已启用但未配置 WebDAV 地址，跳过")
        return

    data: bytes | None = None
    file_name = "文件"
    staging: Path | None = None
    with SessionLocal() as session:
        a = session.get(Attachment, attachment_id)
        if a is None or a.cloud_path or _is_image(a):
            return
        file_name = a.file_name or "文件"
        path = Path(a.file_path) if a.file_path else None
        if not a.pending and path is not None and path.is_file():
            # 已落盘文档（群文件等）：直接读取，不删除原文件
            try:
                data = path.read_bytes()
            except OSError:
                log.exception("读取本地文件失败: %s", path)
                return
        else:
            # 懒下载文档：按元数据取字节，写暂存目录，不落桌面
            from .sources.qq import qq_source

            data = qq_source._fetch_attachment_bytes(a)
            if not data:
                log.warning("转存取文件失败，无可用来源: %s", file_name)
                return
            CLOUD_STAGING_DIR.mkdir(parents=True, exist_ok=True)
            ext = (Path(file_name).suffix or "").lower()
            staging = CLOUD_STAGING_DIR / f"{attachment_id}{ext}"
            try:
                staging.write_bytes(data)
            except OSError:
                log.exception("写暂存文件失败: %s", staging)
                return

    remote = _remote_url(cfg, file_name)
    ok = False
    try:
        ok = _put_with_retry(cfg, remote, data)
    finally:
        if staging is not None:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                log.exception("删除暂存文件失败: %s", staging)

    if not ok:
        log.error("转存失败: %s → %s", file_name, remote)
        return
    with SessionLocal() as session:
        a = session.get(Attachment, attachment_id)
        if a is not None:
            a.cloud_path = remote
            session.commit()
    log.info("已转存到网盘: %s → %s", file_name, remote)


def _ensure_remote_dir(httpx, cfg: dict, timeout: float, auth) -> None:
    """尽最大努力创建 remote_dir（逐级 MKCOL）。已存在(405)忽略，其余错误留给 PUT 暴露。"""
    remote_dir = (cfg.get("remote_dir") or "").strip().strip("/")
    if not remote_dir:
        return
    cur = (cfg.get("url") or "").strip().rstrip("/")
    for part in remote_dir.split("/"):
        part = part.strip()
        if not part:
            continue
        cur = cur + "/" + quote(part, safe="")
        try:
            resp = httpx.request("MKCOL", cur, auth=auth, timeout=timeout)
            if resp.status_code not in (200, 201, 204, 405):
                log.debug("MKCOL %s 返回 %s", cur, resp.status_code)
        except Exception:  # noqa: BLE001
            log.debug("MKCOL 异常: %s", cur, exc_info=True)


def _put_with_retry(cfg: dict, remote: str, data: bytes | None) -> bool:
    """PUT bytes 到 WebDAV，失败重试；200/201/204 视为成功。"""
    if data is None:
        return False
    try:
        import httpx
    except ImportError:
        log.error("缺少 httpx 依赖，无法转存到网盘")
        return False

    timeout = float(cfg.get("timeout") or 60)
    user = (cfg.get("username") or "").strip()
    auth = (user, cfg.get("password") or "") if user else None
    _ensure_remote_dir(httpx, cfg, timeout, auth)  # OpenList 需先建目标目录
    for i in range(len(_RETRY_DELAYS) + 1):
        try:
            resp = httpx.put(remote, content=data, auth=auth, timeout=timeout)
            if resp.status_code in (200, 201, 204):
                return True
            log.warning("转存 PUT 返回 %s: %s", resp.status_code, remote)
        except Exception:  # noqa: BLE001
            log.exception("转存请求异常（第 %d 次）: %s", i + 1, remote)
        if i < len(_RETRY_DELAYS):
            time.sleep(_RETRY_DELAYS[i])
    return False
