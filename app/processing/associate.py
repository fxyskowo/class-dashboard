"""文件-消息关联：时间窗 + 文件名/内容关键词 + 可选 AI 重排。"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from sqlalchemy import select

from ..db.models import Attachment, Notice

# 自动关联的分数阈值（低于此值只作为「建议」，不自动绑定）
AUTO_LINK_THRESHOLD = 50.0

_CJK_RE = re.compile(r"[一-鿿]+")
_ALNUM_RE = re.compile(r"[A-Za-z0-9]{2,}")


def _tokens(text: str) -> set[str]:
    """中文字符 bigram + 英文/数字词，用于无词典的模糊匹配。"""
    toks: set[str] = set()
    for run in _CJK_RE.findall(text or ""):
        if len(run) == 1:
            toks.add(run)
        else:
            for i in range(len(run) - 1):
                toks.add(run[i : i + 2])
    for w in _ALNUM_RE.findall(text or ""):
        toks.add(w.lower())
    return toks


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def suggest_notices(
    session,
    attachment: Attachment,
    window_minutes: int = 60,
    top_n: int = 6,
) -> list[dict]:
    """返回候选通知列表，按相关度降序。每项 {id, title, score, reason}。"""
    notices = session.scalars(
        select(Notice)
        .where(Notice.read_state != "cleared")
        .order_by(Notice.received_at.desc())
        .limit(120)
    ).all()

    fname_tokens = _tokens(attachment.file_name)
    content_tokens = _tokens((attachment.content_text or "")[:3000])
    created = _as_utc(attachment.created_at)

    scored: list[dict] = []
    for n in notices:
        score = 0.0
        reasons: list[str] = []
        received = _as_utc(n.received_at)
        time_match = False

        if created and received:
            delta_min = abs((created - received).total_seconds()) / 60.0
            if delta_min <= window_minutes:
                time_match = True
                score += 30.0 * (1 - delta_min / window_minutes)
                reasons.append(f"时间接近({int(delta_min)}分)")

        n_tokens = _tokens((n.original_text or "")[:800])
        name_overlap = fname_tokens & n_tokens
        if name_overlap:
            score += 40.0 + min(20.0, 10.0 * len(name_overlap))
            reasons.append("文件名匹配")

        if content_tokens & n_tokens:
            score += 20.0 + min(10.0, 5.0 * len(content_tokens & n_tokens))
            reasons.append("内容匹配")

        if score > 0:
            title = (n.original_text or "")[:40]
            scored.append({
                "id": n.id,
                "title": title,
                "score": round(score, 1),
                "reason": "、".join(reasons),
                "time_match": time_match,
                "name_overlap": sorted(name_overlap),
            })

    scored.sort(key=lambda x: -x["score"])
    return scored[:top_n]


def auto_link(session, attachment: Attachment) -> int | None:
    """尝试自动关联：高置信度时返回 notice_id，否则 None。

    自动挂载会直接改变看板归属，宁缺毋滥：
    - 必须在时间窗内（旧文件不能凭一个公共词挂到任何近期通知）；
    - 文件名至少命中两个词。单个公共词（「作业」「通知」）常与通知主题无关，
      只进建议列表，留给人工拖拽挂载。
    """
    candidates = suggest_notices(session, attachment)
    if not candidates:
        return None
    best = candidates[0]
    if best["score"] < AUTO_LINK_THRESHOLD:
        return None
    if not best.get("time_match"):
        return None
    if len(best.get("name_overlap") or []) < 2:
        return None
    return best["id"]
