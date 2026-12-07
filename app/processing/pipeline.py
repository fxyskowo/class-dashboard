"""处理管线：把「提取文本 / OCR / AI 概括 / 分类 / 关联」串起来。

用线程安全的内存队列 + 后台 worker；启动时扫描缺处理结果的记录补排队。
AI 不可用（无 key）时静默跳过，通知仍以原文展示。
"""
from __future__ import annotations

import hashlib
import json
import logging
import queue
import re
import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select

from ..config import sender_is_head, sender_subject_name
from ..db.database import SessionLocal
from ..db.models import (
    ArchiveItem,
    Attachment,
    BoardItem,
    Notice,
    QqMessage,
    SelfMessage,
    Subject,
)
from . import ai, associate, files, ocr

log = logging.getLogger("pipeline")

_q: "queue.Queue[tuple[str, int]]" = queue.Queue()

# 非学科类通知（班主任此类通知不显示学科分类）
_GENERAL_CATEGORIES = {"班级公告", "喊人通知", "其他"}

# 连续消息按「同一事件」归并（跨类别/学科，含喊人通知）；类别+学科相同不再作为合并依据，见 _find_merge_target / _merge_or_defer


def enqueue_notice(notice_id: int) -> None:
    _q.put(("notice", notice_id))


def enqueue_attachment(attachment_id: int) -> None:
    _q.put(("attachment", attachment_id))


def _manual_fields(n: Notice) -> set[str]:
    if not n.manual_fields_json:
        return set()
    try:
        return set(json.loads(n.manual_fields_json))
    except (json.JSONDecodeError, TypeError):
        return set()


def _subject_id(session, name: str) -> int | None:
    return session.scalar(select(Subject.id).where(Subject.name == name))


def _parse_due(s: str) -> datetime | None:
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip(), fmt)
        except (ValueError, AttributeError):
            continue
    return None


_FILE_PLACEHOLDER_RE = re.compile(r"^\[(群文件|图片|文件|图片/文件消息)[^\]]*\]\s*.*$")


def _is_file_placeholder(text: str) -> bool:
    """纯文件/图片占位文本（如 [群文件] xxx、[图片]、[文件:xxx]）。"""
    return bool(_FILE_PLACEHOLDER_RE.match((text or "").strip()))


def _as_utc(t: datetime | None) -> datetime:
    if t is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def _recent_context(session, n: Notice) -> str:
    """同一发送者此前若干条消息文本，作为理解本条通知的语境（仅 QQ 来源）。

    包含本账号（self_id）发出的消息（前缀「（我方）」），便于理解老师本条在回答什么。
    每条老师消息带「事件/类别/学科」元数据，供模型跨消息沿用同一事件键。
    """
    if n.source != "qq" or not n.sender_id:
        return ""
    window = n.received_at - timedelta(minutes=30)
    rows = session.scalars(
        select(Notice)
        .where(
            Notice.source == "qq",
            Notice.sender_id == n.sender_id,
            Notice.id != n.id,
            Notice.received_at < n.received_at,
            Notice.received_at >= window,
        )
        .order_by(Notice.received_at.desc())
        .limit(5)
    ).all()
    if n.group_id is None:
        self_cond = and_(
            SelfMessage.group_id.is_(None),
            SelfMessage.target_id == n.sender_id,
        )
    else:
        self_cond = SelfMessage.group_id == n.group_id
    self_rows = session.scalars(
        select(SelfMessage)
        .where(
            self_cond,
            SelfMessage.created_at < n.received_at,
            SelfMessage.created_at >= window,
        )
        .order_by(SelfMessage.created_at.desc())
        .limit(5)
    ).all()
    entries: list[tuple[datetime, str]] = []
    for r in rows:
        text = (r.original_text or "").strip()
        if not text:
            continue
        meta: list[str] = []
        if r.event_key:
            meta.append(f"事件：{r.event_key}")
        if r.read_state == "confirmed":
            meta.append("已确认")
        if r.category:
            meta.append(f"类别：{r.category}")
        subj_name = r.subject.name if r.subject else None
        if subj_name and subj_name != "其他":
            meta.append(f"学科：{subj_name}")
        who = r.sender_name or "老师"
        prefix = f"（{who}｜{'｜'.join(meta)}）" if meta else f"（{who}）"
        entries.append((r.received_at, f"{prefix}{text}"))
    entries += [
        (r.created_at, f"（我方）{r.text.strip()}")
        for r in self_rows if (r.text or "").strip() not in ("", "收到")
    ]
    parts = [text for _, text in sorted(
        (e for e in entries if e[1]), key=lambda e: _as_utc(e[0])
    )]
    return "\n".join(parts)


# 喊人类片段：同一句内命中召唤/找人动作即整句高亮
_SUMMON_RE = re.compile(
    r"[^。！？!?；;\n]*(?:"
    r"来(?:我)?办公室|来一下|过来一下|来拿|来领|来取|来抱|"
    r"来\s*[一两二三四五六七八九十0-9]+\s*(?:个|名)?(?:同学|人)|"
    r"抱一下|抱走|"
    r"去办公室|去拿|领一下|发一下|发下去|发掉|分发|"
    r"找一下|课代表"
    r")[^。！？!?；;\n]*"
)


def summon_spans(text: str) -> list[list[int]]:
    """返回原文中喊人类片段的字符偏移区间 [[start, end], ...]。"""
    return [[m.start(), m.end()] for m in _SUMMON_RE.finditer(text or "")]


def _set_highlight(n: Notice) -> None:
    """把原文里的喊人片段偏移写入 highlight_spans_json（无命中则清空）。"""
    spans = summon_spans(n.original_text or "")
    n.highlight_spans_json = json.dumps(spans, ensure_ascii=False) if spans else None


def _subject_name(session, n: Notice) -> str | None:
    if not n.subject_id:
        return None
    subj = session.get(Subject, n.subject_id)
    return subj.name if subj else None


def _subjects_compatible(session, a: Notice, b: Notice) -> bool:
    """学科是否可视为同一事件：任一未标/「其他」兼容，两个明确且不同不兼容。"""
    sa, sb = _subject_name(session, a), _subject_name(session, b)
    if not sa or not sb or sa == "其他" or sb == "其他":
        return True
    return sa == sb


_GENERIC_EVENT_KEYS = {"作业", "公告", "通知", "其他", "召唤", "情况", "名单", "班级"}


def _bigrams(s: str) -> set[str]:
    return {s[i : i + 2] for i in range(len(s) - 1)} or {s}


def _events_similar(a: str, b: str) -> bool:
    """事件键近似：允许模型把同一话题写成「生物学案」/「生物学案领取分发」。"""
    a, b = (a or "").strip(), (b or "").strip()
    if not a or not b:
        return False
    if a == b:
        return True
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= 3 and short in long and len(short) / len(long) >= 0.5:
        return True
    ba, bb = _bigrams(a), _bigrams(b)
    return len(ba & bb) / max(1, len(ba | bb)) >= 0.6


def _find_merge_target(session, n: Notice, continues: bool = False) -> Notice | None:
    """找同一发送者最近一条同一事件的通知，用于合并（补充/追加/片段消息）。

    只有事件相同（或模型明确标记 continues）才合并；类别+学科相同不再作为合并依据，
    否则「座位表」「宿舍调整」这类同类别公告会被错误并成一条。
    喊人通知也可以并入同一事件链，召唤信息保留在原文高亮与摘要中。

    已确认（收到）的通知不再接受普通「事件相同」的静默合并：同一发送者同一学科
    后续补发的另一项独立作业必须各自成条、保留自己的「收到」按钮。只有模型明确
    标记 continues 且事件一致（或本条无事件键）时，才允许并入已确认通知。
    """
    if n.source != "qq" or not n.sender_id:
        return None
    window = n.received_at - timedelta(minutes=30)
    base = session.query(Notice).filter(
        Notice.source == "qq",
        Notice.sender_id == n.sender_id,
        Notice.id != n.id,
        Notice.read_state.in_(["unread", "confirmed"]),
        # 合并组保留首条 received_at；updated_at 让持续超过 30 分钟的同一事件链仍能续接
        or_(Notice.received_at >= window, Notice.updated_at >= window),
        Notice.received_at <= n.received_at,
    )
    candidates = base.order_by(Notice.received_at.desc()).all()
    if n.event_key and n.event_key not in _GENERIC_EVENT_KEYS:
        for target in candidates:
            if not target.event_key or target.event_key in _GENERIC_EVENT_KEYS:
                continue
            if not _events_similar(n.event_key, target.event_key):
                continue
            # 已确认的通知：普通相似事件不静默并入，避免另一项独立作业失去自己的确认按钮
            if target.read_state == "confirmed" and not continues:
                continue
            if _subjects_compatible(session, n, target):
                return target
    # 片段/回答：模型确认承接上一条时，并入最近一条同发送者消息（短窗口，避免跨话题）
    if continues:
        short = n.received_at - timedelta(minutes=10)
        for target in candidates:
            if _as_utc(target.received_at) < _as_utc(short):
                continue
            # 已确认的续接也必须话题一致；两个事件键都明确且不同 → 是另一件事
            if target.read_state == "confirmed":
                te, ne = target.event_key or "", n.event_key or ""
                if (
                    te and ne
                    and te not in _GENERIC_EVENT_KEYS
                    and ne not in _GENERIC_EVENT_KEYS
                    and not _events_similar(ne, te)
                ):
                    continue
            return target
    return None


def _find_file_notice_target(session, n: Notice) -> Notice | None:
    """找同账号最近一条「仅文件/图片、无正文」的通知。

    用于把后续被判定为「其他」的消息并入该文件通知正文，避免文件与说明分裂成两条。
    """
    if n.source != "qq" or not n.sender_id:
        return None
    window = n.received_at - timedelta(minutes=30)
    return (
        session.query(Notice)
        .filter(
            Notice.source == "qq",
            Notice.sender_id == n.sender_id,
            Notice.id != n.id,
            Notice.read_state.in_(["unread", "confirmed"]),
            or_(Notice.original_text.is_(None), Notice.original_text == ""),
            Notice.attachments.any(),
            Notice.received_at >= window,
            Notice.received_at <= n.received_at,
        )
        .order_by(Notice.received_at.desc())
        .first()
    )


_CORRECTION_RE = re.compile(
    r"开个玩笑|开玩笑|更正|纠正|说错|打错|重说|收回(?:刚才|上面)?的话|不是这个意思"
)


def _summary_prefix(s: str) -> tuple[str, str]:
    """拆出摘要的「主题：」前缀，如「作业：」「家长会地点：」。"""
    m = re.match(r"^([^：:]{1,24}[：:])(.*)$", (s or "").strip())
    return (m.group(1), m.group(2).strip()) if m else ("", (s or "").strip())


def _join_summaries(
    current: str | None, incoming: str | None, correction: bool = False
) -> str | None:
    """拼接两段摘要：去重复片段、同前缀去重；更正类消息替换同前缀旧说法。"""
    cur = (current or "").strip()
    inc_full = (incoming or "").strip()
    if not cur:
        return inc_full or None
    if not inc_full:
        return cur
    p_inc, b_inc = _summary_prefix(inc_full)
    clauses = [c.strip() for c in re.split(r"[；;]", cur) if c.strip()]
    same = bool(p_inc) and any(_summary_prefix(c)[0] == p_inc for c in clauses)
    inc = b_inc if same else inc_full
    if correction and same:
        clauses = [c for c in clauses if _summary_prefix(c)[0] != p_inc]
    if not clauses:
        return inc_full
    # 已有片段覆盖本条（如「生物…物理…」覆盖「物理…」）→ 本条不追加
    if any(inc in c for c in clauses):
        return "；".join(clauses)
    # 本条覆盖旧片段 → 旧片段删除
    clauses = [c for c in clauses if c not in inc]
    if correction and same:
        return "；".join(clauses + [inc_full])
    return "；".join(clauses + [inc])


def _combine_notice(
    session, source: Notice, target: Notice, modified: bool, mark_group: bool = True
) -> None:
    """把 source 并入 target：拼接正文、合并摘要、移动附件、删除 source。

    保留 target 原接收时间（补充消息只改正文，不改原通知时间）。
    mark_group=True（自动同类归并）时标记为合并组，确认收到后按规则分割重概括；
    人工拖拽合并（mark_group=False）不分割，尊重用户操作。
    """
    text_parts = [
        t.strip() for t in (target.original_text, source.original_text) if t and t.strip()
    ]
    target.original_text = "\n".join(text_parts)
    target.content_hash = hashlib.sha256(target.original_text.encode("utf-8")).hexdigest()
    if mark_group:
        target.merged_group = True
    if target.source == "qq":
        _set_highlight(target)
    # 直接合并两段已生成的摘要（各自 ≤40 字），避免重跑 AI 时因字数限制丢掉其中一条。
    # 去重 + 同前缀替换；更正/改口消息（「开个玩笑」「更正」）替换旧说法。
    target.summary = _join_summaries(
        target.summary,
        source.summary,
        correction=bool(_CORRECTION_RE.search(source.original_text or "")),
    )
    # 通过关系集合移动附件。只改 a.notice_id 时，delete(source) 会因
    # source.attachments 仍持有这些对象而把外键重新置 NULL（one-to-many 默认行为），
    # 附件最终落进「未关联文件」。先清空 source 集合、再挂到 target，关系层一致。
    moved = session.query(Attachment).filter(Attachment.notice_id == source.id).all()
    if moved:
        source.attachments.clear()
        target.attachments.extend(moved)
    # 消息快照改指向合并后的通知，撤回时才能正确定位
    session.query(QqMessage).filter(QqMessage.notice_id == source.id).update(
        {QqMessage.notice_id: target.id}, synchronize_session=False
    )
    if not target.sender_name and source.sender_name:
        target.sender_name = source.sender_name
    if modified:
        target.modified = True
    session.delete(source)


def merge_notice_into(
    session, source: Notice, target: Notice, modified: bool = True, record_undo: bool = False
) -> None:
    """把补充通知 source 并入目标 target。modified=True 时标「已修改」。

    人工合并（含确认后并入已确认目标）不标记合并组，避免确认时又被拆分。
    record_undo=True（手动拖拽合并）时记录撤销帧，供「撤销合并」还原。
    """
    if record_undo:
        _push_merge_frame(session, target, source)
    _combine_notice(session, source, target, modified=modified, mark_group=False)


def _merge_frames(n: Notice) -> list[dict]:
    if not n.merge_parts_json:
        return []
    try:
        frames = json.loads(n.merge_parts_json)
    except (json.JSONDecodeError, TypeError):
        return []
    return frames if isinstance(frames, list) else []


def _push_merge_frame(session, target: Notice, source: Notice) -> None:
    """把一次手动合并记入目标通知的撤销帧栈（含目标合并前文本与 source 快照）。"""
    frames = _merge_frames(target)
    src_attachment_ids = [
        a.id
        for a in session.query(Attachment).filter(Attachment.notice_id == source.id).all()
    ]
    frames.append(
        {
            "tgt_text_before": target.original_text or "",
            "tgt_summary_before": target.summary,
            "src": {
                "source": source.source,
                "source_id": source.source_id,
                "dedupe_key": source.dedupe_key,
                "sender_id": source.sender_id,
                "sender_name": source.sender_name,
                "group_id": source.group_id,
                "category": source.category,
                "subject_id": source.subject_id,
                "title": source.title or "",
                "summary": source.summary,
                "original_text": source.original_text or "",
                "content_hash": source.content_hash,
                "read_state": source.read_state,
                "pinned": bool(source.pinned),
                "modified": bool(source.modified),
                "priority": source.priority,
                "due_at": source.due_at.isoformat() if source.due_at else None,
                "received_at": source.received_at.isoformat() if source.received_at else None,
                "event_key": source.event_key,
                "split_parent_id": source.split_parent_id,
            },
            "src_attachment_ids": src_attachment_ids,
        }
    )
    target.merge_parts_json = json.dumps(frames, ensure_ascii=False)


def _dt_from_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def unmerge_notice(session, n: Notice) -> Notice | None:
    """撤销最近一次手动合并：还原目标正文/摘要，并按快照重建被并入的通知。

    无撤销帧时返回 None。附件按快照移回重建的通知。
    """
    frames = _merge_frames(n)
    if not frames:
        return None
    frame = frames.pop()
    src = frame.get("src") or {}
    # 还原目标到合并前状态
    n.original_text = frame.get("tgt_text_before") or ""
    n.content_hash = hashlib.sha256(n.original_text.encode("utf-8")).hexdigest()
    n.summary = frame.get("tgt_summary_before")
    if n.source == "qq":
        _set_highlight(n)
    # 按快照重建被并入的通知（dedupe_key 若已被占用则置空，避免唯一约束冲突）
    dedupe_key = src.get("dedupe_key")
    if dedupe_key and session.query(Notice).filter_by(dedupe_key=dedupe_key).first():
        dedupe_key = None
    nn = Notice(
        source=src.get("source") or n.source,
        source_id=src.get("source_id"),
        dedupe_key=dedupe_key,
        sender_id=src.get("sender_id"),
        sender_name=src.get("sender_name"),
        group_id=src.get("group_id"),
        category=src.get("category") or "其他",
        subject_id=src.get("subject_id"),
        title=src.get("title") or "",
        summary=src.get("summary"),
        original_text=src.get("original_text") or "",
        content_hash=src.get("content_hash"),
        read_state=src.get("read_state") or "unread",
        pinned=bool(src.get("pinned")),
        modified=bool(src.get("modified")),
        priority=src.get("priority"),
        due_at=_dt_from_iso(src.get("due_at")),
        received_at=_dt_from_iso(src.get("received_at")) or datetime.utcnow(),
        event_key=src.get("event_key"),
        split_parent_id=src.get("split_parent_id"),
    )
    session.add(nn)
    session.flush()
    for aid in frame.get("src_attachment_ids") or []:
        a = session.get(Attachment, aid)
        # 只收回仍挂在被撤销通知上的附件；合并后已被重新挂到别处的附件不能抢回，
        # 否则会在另一条通知下显示不属于它的文件名。
        if a is not None and a.notice_id == n.id:
            a.notice_id = nn.id
    n.merge_parts_json = json.dumps(frames, ensure_ascii=False) if frames else None
    return nn


def _detach_and_delete_notice(session, n: Notice) -> None:
    """删除通知并解除附件挂载（与喊人通知确认后删除一致），文件仍可在文件列表中找到。"""
    for a in list(n.attachments):
        a.notice_id = None
    session.query(QqMessage).filter(QqMessage.notice_id == n.id).update(
        {QqMessage.notice_id: None}, synchronize_session=False
    )
    session.delete(n)


def clear_notice_attachments(session, notice: Notice) -> None:
    """通知转入已清除时删除其附件记录（保留磁盘文件）。

    附件不再挂到已清除通知上，也不会因通知被删除而变成「未关联文件」；
    磁盘文件保持原位（文件根目录或已归档的学科文件夹），可继续用文件管理器打开。
    同时清理归档清单引用与画布文件卡，避免悬空引用。
    """
    # 按外键直接查库，避免关系缓存陈旧漏删
    attachments = (
        session.query(Attachment).filter(Attachment.notice_id == notice.id).all()
    )
    ids = [a.id for a in attachments]
    if not ids:
        return
    # 先落库调用方刚添加的归档清单（如每日归档先 move 后清空），否则删附件会撞外键
    session.flush()
    for item in (
        session.query(ArchiveItem).filter(ArchiveItem.attachment_id.in_(ids)).all()
    ):
        item.attachment_id = None
    session.query(BoardItem).filter(
        BoardItem.attachment_id.in_(ids),
        BoardItem.kind.in_(["image", "file"]),
    ).delete(synchronize_session=False)
    for a in attachments:
        session.delete(a)


def _other_message_count(session, notice_id: int, message_id: str) -> int:
    """该通知上除这条消息外的其他 QQ 消息数（判断通知是否仅由这条消息产生）。"""
    return session.query(QqMessage).filter(
        QqMessage.notice_id == notice_id,
        QqMessage.message_id != message_id,
    ).count()


def on_message_recalled(message_id) -> None:
    """QQ 撤回：整条通知删除；消息已并入其他通知时，从原文删去该消息文字并重新概括。"""
    mid = str(message_id)
    nid: int | None = None
    with SessionLocal() as session:
        rec = session.query(QqMessage).filter_by(message_id=mid).first()
        raw = (rec.text or "").strip() if rec else ""
        notice = None
        if rec is not None and rec.notice_id is not None:
            notice = session.get(Notice, rec.notice_id)
            if notice is not None and notice.source != "qq":
                notice = None
            if notice is not None and raw and raw not in (notice.original_text or ""):
                notice = None  # 原文已被 AI 拆分/改写，改用去重键或原句检索
        if notice is None:
            notice = session.query(Notice).filter_by(dedupe_key=f"qq:{mid}").first()
        if notice is None and raw:
            notice = (
                session.query(Notice)
                .filter(Notice.source == "qq", func.instr(Notice.original_text, raw) > 0)
                .order_by(Notice.received_at.desc())
                .first()
            )
        if notice is None or notice.source != "qq":
            session.commit()
            return

        # 原消息被拆成多条通知：撤回时一并删除所有子分段，避免孤儿卡片
        for child in session.scalars(
            select(Notice).where(Notice.split_parent_id == notice.id)
        ).all():
            _detach_and_delete_notice(session, child)

        sole = (
            notice.dedupe_key == f"qq:{mid}"
            and _other_message_count(session, notice.id, mid) == 0
        )
        # 纯图片/文件消息无正文：仅当通知由它单独产生时整条删除。
        # rec 为空说明是本次升级前的旧消息，只能按去重键判断，整条删除。
        if not raw:
            if sole and (rec is None or not (notice.original_text or "").strip()):
                _detach_and_delete_notice(session, notice)
            session.commit()
            return

        text = notice.original_text or ""
        pos = text.find(raw)
        if pos >= 0:
            text = (text[:pos] + text[pos + len(raw):])
            text = re.sub(r"\n{3,}", "\n\n", text).strip()
        elif sole and not notice.attachments:
            # 原文被 AI 改写而找不到原句，且通知只来自这条消息：整条删除
            _detach_and_delete_notice(session, notice)
            session.commit()
            return
        else:
            log.info("撤回消息 %s 在通知 #%s 原文中未找到，保留原文", mid, notice.id)
            session.commit()
            return

        if not text:
            if notice.attachments and not sole:
                # 正文全部是撤回内容，但通知还含其他消息的附件：降级为附件卡
                notice.original_text = ""
                notice.content_hash = hashlib.sha256(b"").hexdigest()
                notice.title = ""
                notice.highlight_spans_json = None
                if "summary" not in _manual_fields(notice):
                    notice.summary = None
                session.commit()
                return
            _detach_and_delete_notice(session, notice)
            session.commit()
            return

        notice.original_text = text
        notice.content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        _set_highlight(notice)
        if "summary" not in _manual_fields(notice):
            notice.summary = None  # 作废旧概括，按删去后的原文重新生成
        session.commit()
        nid = notice.id
    if nid is not None:
        enqueue_notice(nid)
        log.info("QQ 消息 %s 已撤回，通知 #%s 已更新并重新概括", mid, nid)


def _apply_summon(session, n: Notice) -> None:
    """喊人通知：正文明确所属学科，且默认置顶（确认收到后由 API 侧自动删除）。"""
    subj_name = None
    if n.subject_id:
        subj = session.get(Subject, n.subject_id)
        subj_name = subj.name if subj else None
    body = (n.summary or "").strip()
    if subj_name and subj_name != "其他" and subj_name not in body:
        n.summary = f"{subj_name}：{body}" if body else subj_name
    n.pinned = True


def _apply_analysis(session, n: Notice, result) -> None:
    """把 AI 分析结果套用到通知，尊重人工编辑过的字段。"""
    manual = _manual_fields(n)
    if "category" not in manual:
        n.category = result.category
    # 事件键仅用于自动归并，不展示、不受人工字段保护
    n.event_key = _normalize_event(getattr(result, "event", ""))[:128] or None
    if "subject_id" not in manual and result.subject and n.subject_id is None:
        sid = _subject_id(session, result.subject)
        if sid is not None:
            n.subject_id = sid
    if "summary" not in manual:
        n.summary = result.summary or None
    if "priority" not in manual:
        n.priority = result.priority
    if "due_at" not in manual and result.due_at:
        n.due_at = _parse_due(result.due_at)
    # 班级公告：学科老师的公告带上其学科（供课堂专注过滤）；班主任的保持无学科（全班可见）。
    if n.category == "班级公告" and "subject_id" not in manual:
        if sender_is_head(n.sender_id or ""):
            n.subject_id = None
        else:
            subj_name = sender_subject_name(n.sender_id or "")
            n.subject_id = _subject_id(session, subj_name) if subj_name else None
    # 班主任：识别为非学科通知则不显示学科分类
    if (
        sender_is_head(n.sender_id or "")
        and n.category in _GENERAL_CATEGORIES
        and "subject_id" not in manual
    ):
        n.subject_id = None
    if n.category == "喊人通知":
        _apply_summon(session, n)
    n.confidence = result.confidence


def _create_split_notice(session, src: Notice, result) -> Notice | None:
    """复合通知：把拆分出的额外一条落成新通知（同发送者、同时间、独立需「收到」）。"""
    text = (result.text or result.summary or "").strip()
    if not text:
        return None
    nn = Notice(
        source=src.source,
        source_id=None,
        dedupe_key=None,
        split_parent_id=src.id,
        sender_id=src.sender_id,
        sender_name=src.sender_name,
        group_id=src.group_id,
        mentioned=bool(src.mentioned),
        category="其他",
        original_text=text,
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        read_state=src.read_state,
        received_at=src.received_at,
    )
    session.add(nn)
    session.flush()
    _apply_analysis(session, nn, result)
    if nn.source == "qq":
        _set_highlight(nn)
    return nn


def _merge_or_defer(session, n: Notice, continues: bool = False) -> None:
    """同一事件消息归并：
    - 目标仍是「未读」→ 直接并入目标（合并摘要、拼接原文，不标「已修改」）；
    - 目标已「确认」→ 仅当模型明确判断为同一任务续接（continues）才并入，
      重新整合概括后标「已修改」；重新拆出的其他独立段落保持未读，各自需确认。
    """
    if n.source != "qq" or not n.sender_id:
        return
    target = _find_merge_target(session, n, continues=continues)
    if target is None:
        return
    was_summon = n.category == "喊人通知"
    if target.read_state == "unread":
        _combine_notice(session, n, target, modified=False)
        # 并入的喊人信息要让整条卡保持召唤样式与置顶
        if was_summon:
            if target.category != "喊人通知":
                target.category = "喊人通知"
            target.pinned = True
    else:
        _combine_notice(session, n, target, modified=True, mark_group=False)
        # 自动并入后重拆出的独立事项不能视为用户已收到：保留各自确认按钮
        split_and_resummarize(session, target, inherit_state=False)


_SECTION_SUFFIX_RE = re.compile(r"(?:优秀|合格|不合格|缺交|重默|补交|名单|情况反馈|情况)+$")


def _normalize_event(value: str) -> str:
    """事件键归一化：去空白/标点、统一小写，并去掉末尾的分段词。

    模型偶尔把「优秀/不合格/名单」写进 event；去掉后同一次默写的各段才能合并。
    只去末尾，避免误伤「优秀作文比赛」这类真实事件名。
    """
    v = re.sub(r"[\s，,。.;；:：、/\\|·（）()\[\]【】]+", "", value or "").lower()
    return _SECTION_SUFFIX_RE.sub("", v)


def _explicit_subject(r) -> str | None:
    """该结果是否明确写出学科；「其他/未标注」不算。"""
    subj = (getattr(r, "subject", "") or "").strip()
    if getattr(r, "subject_explicit", False) and subj and subj != "其他":
        return subj
    return None


def _group_key(r) -> tuple[str, ...]:
    """归并键：召唤组 / 事件 / 旧格式「类别+学科」。"""
    if getattr(r, "is_summon", False):
        return ("SUMMON",)
    event = _normalize_event(getattr(r, "event", ""))
    if event:
        return ("EVENT", event)
    return ("CLASS", r.category or "", r.subject or "")


def _merge_result_into(first, r) -> None:
    if r.text:
        first.text = f"{first.text}；{r.text}" if first.text else r.text
    if r.summary:
        first.summary = _join_summaries(
            first.summary,
            r.summary,
            correction=bool(_CORRECTION_RE.search(r.text or "")),
        )
    if not first.priority and r.priority:
        first.priority = r.priority
    if not first.due_at and r.due_at:
        first.due_at = r.due_at
    if r.confidence and (not first.confidence or r.confidence > first.confidence):
        first.confidence = r.confidence
    # 同一事件内：优先非「其他」的类别与明确写出的学科
    if (first.category or "其他") == "其他" and (r.category or "其他") != "其他":
        first.category = r.category
    if _explicit_subject(r) and not _explicit_subject(first):
        first.subject = r.subject
        first.subject_explicit = True


def _group_results(results: list) -> list:
    """按事件归并同一条消息的 AI 结果。

    同一 event 的所有分段合并为一条，忽略类别/学科差异（修 AI 字段不一致）。
    event 不同则永不合并；无 event 时退回「类别 + 学科」。
    未标注学科仅当全消息只有一个明确学科时才继承；多个明确学科时不猜、不并。
    """
    explicit = {s for r in results if (s := _explicit_subject(r))}
    groups: list = []
    by_key: dict[tuple[str, ...], list] = {}
    for r in results:
        key = _group_key(r)
        candidates = by_key.setdefault(key, [])
        target = None
        for first in candidates:
            # 同 event 但两个学科都明确且不同：视为不同事件，拒绝合并。
            # 召唤组不区分学科，全部并成一条「喊人通知」。
            if key[0] == "EVENT":
                fs, rs = _explicit_subject(first), _explicit_subject(r)
                if fs and rs and fs != rs:
                    continue
            target = first
            break
        if target is None:
            candidates.append(r)
            groups.append(r)
        else:
            _merge_result_into(target, r)

    # 旧格式兜底：没有 event 的未标注片段，仅在唯一明确学科时并回同类别
    if len(explicit) == 1:
        only = next(iter(explicit))
        kept: list = []
        for g in groups:
            has_event = bool(_normalize_event(getattr(g, "event", ""))) or getattr(g, "is_summon", False)
            if not has_event and (g.subject or "其他") == "其他":
                target = next(
                    (
                        h
                        for h in kept
                        if not _normalize_event(getattr(h, "event", ""))
                        and (h.category or "") == (g.category or "")
                        and _explicit_subject(h) == only
                    ),
                    None,
                )
                if target is not None:
                    _merge_result_into(target, g)
                    continue
            kept.append(g)
        groups = kept
    return groups


def _notice_ocr_text(n: Notice) -> str:
    """通知关联附件的 OCR/提取文本，供拆分与概括使用。"""
    parts = [(a.content_text or "").strip() for a in n.attachments]
    return "\n".join(p for p in parts if p)


def _keep_first_segment(n: Notice, first_text: str, source_text: str) -> None:
    """拆分后原通知只保留首段。

    超长输入（AI 只看到 4000 字截断）或 AI 改写（非原文子串）时保留全文，
    避免用片段覆盖导致后半段内容永久丢失。
    """
    text = (first_text or "").strip()
    if not text or len(source_text or "") > 4000:
        return
    if text not in (source_text or ""):
        return
    n.original_text = text
    n.content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()


def process_notice(notice_id: int) -> None:
    with SessionLocal() as session:
        n = session.get(Notice, notice_id)
        if not n or not n.original_text.strip():
            return
        if _is_file_placeholder(n.original_text):
            return  # 纯文件消息，由 process_attachment 负责摘要
        if n.source == "zhxy":
            # 学校部门通知不做 AI 分类：只按部门展示，前端直接呈现原文
            n.category = "智慧校园通知"
            n.subject_id = None
            n.summary = ""  # 空摘要：前端展示原文，且避免启动扫描反复入队
            session.commit()
            return
        context = _recent_context(session, n)
        source_text = n.original_text
        results = ai.analyze_notices(
            source_text, ocr_text=_notice_ocr_text(n), context=context
        )
        if not results:  # 无 key 或调用失败，保持原文展示
            return
        results = _group_results(results)
        first = results[0]
        # 复合通知：第一条占用原通知，正文只保留其对应片段（超长/改写时保留全文）
        if len(results) > 1 and first.text:
            _keep_first_segment(n, first.text, source_text)
        _apply_analysis(session, n, first)
        if n.source == "qq":
            _set_highlight(n)
        # 拆出剩余通知（各自独立、需再次「收到」），按同一事件归并
        for extra in results[1:]:
            nn = _create_split_notice(session, n, extra)
            if nn is not None:
                _merge_or_defer(session, nn, continues=bool(getattr(extra, "continues", False)))
        # 同账号「其他」消息：并入最近的文件通知正文，不再单独成卡
        if n.source == "qq" and n.category == "其他" and n.sender_id:
            target = _find_file_notice_target(session, n)
            if target is not None:
                _combine_notice(session, n, target, modified=False, mark_group=False)
                session.commit()
                return
        _merge_or_defer(session, n, continues=bool(getattr(first, "continues", False)))
        session.commit()


def split_and_resummarize(
    session, n: Notice, inherit_state: bool = True
) -> list[int]:
    """合并组确认收到后：按规则分割并重新概括（同一条仍占原通知，其余拆成新通知）。

    inherit_state=True（用户确认合并组时）：拆出的也视为已收到；
    False（自动并入已确认通知后重拆）：拆出的保持未读，需各自确认。
    返回新拆出的通知 id 列表；AI 不可用或拆分失败时保持合并原文，返回空列表。
    """
    text = (n.original_text or "").strip()
    if not text:
        n.merged_group = False
        return []
    context = _recent_context(session, n)
    results = ai.analyze_notices(text, ocr_text=_notice_ocr_text(n), context=context)
    if not results:
        return []  # 降级：保持合并原文与合并标记，下次还能重试
    # 分析成功后才清除合并标记；失败时保留拆分按钮
    n.merged_group = False
    results = _group_results(results)
    first = results[0]
    if len(results) > 1 and first.text:
        _keep_first_segment(n, first.text, text)
    _apply_analysis(session, n, first)
    created: list[int] = []
    for extra in results[1:]:
        nn = _create_split_notice(session, n, extra)
        if nn is not None:
            nn.read_state = n.read_state if inherit_state else "unread"
            created.append(nn.id)
    if n.source == "qq":
        _set_highlight(n)
    return created


def _classify_attachment_file(session, a: Attachment) -> bool:
    """按文件名（不读全文）用模型分类文件到学科，并写入摘要/关键词。成功返回 True。"""
    fa = ai.analyze_file(a.file_name, "")
    if fa is None:
        return False
    if fa.subject and fa.subject != "其他":
        sid = _subject_id(session, fa.subject)
        if sid is not None:
            a.subject_id = sid
    a.ai_summary = fa.summary or None
    a.is_answer = fa.is_answer
    a.keywords = " ".join(fa.keywords) or None
    a.confidence = fa.confidence
    return True


def process_attachment(attachment_id: int) -> None:
    with SessionLocal() as session:
        a = session.get(Attachment, attachment_id)
        if not a:
            return
        # 不自动提取全文/OCR（避免大文件烧 token）；仅尝试自动关联
        if a.notice_id is None:
            nid = associate.auto_link(session, a)
            if nid:
                a.notice_id = nid
        # 手动上传 / 监控目录拷贝的文件：按文件名用模型分类到学科（只读文件名，不读全文）
        if a.source in ("manual", "folder") and a.subject_id is None:
            _classify_attachment_file(session, a)
        session.commit()


def classify_unclassified() -> int:
    """对所有尚未分类学科的文件按文件名用模型分类（手动触发）。返回成功分类数。"""
    count = 0
    with SessionLocal() as session:
        rows = session.scalars(
            select(Attachment).where(
                Attachment.subject_id.is_(None),
                Attachment.archived.is_(False),
            )
        ).all()
        for a in rows:
            if _classify_attachment_file(session, a):
                count += 1
        session.commit()
    return count


def summarize_attachment(attachment_id: int) -> bool:
    """手动触发：基于文件名 + 关联通知上下文推测文件内容（不读全文）。成功返回 True。"""
    with SessionLocal() as session:
        a = session.get(Attachment, attachment_id)
        if not a:
            return False
        context = ""
        if a.notice_id:
            n = session.get(Notice, a.notice_id)
            if n:
                context = n.original_text or ""
        fa = ai.analyze_file(a.file_name, context[:2000])
        if fa is None:
            return False
        a.ai_summary = fa.summary or None
        a.is_answer = fa.is_answer
        a.keywords = " ".join(fa.keywords) or None
        # 摘要能认定学科时，直接对应分类（文件本身 + 关联通知）
        if fa.subject and fa.subject != "其他":
            sid = _subject_id(session, fa.subject)
            if sid is not None:
                if a.subject_id is None:
                    a.subject_id = sid
                if a.notice_id:
                    n = session.get(Notice, a.notice_id)
                    if n and n.subject_id is None:
                        n.subject_id = sid
        a.confidence = fa.confidence
        session.commit()
        return True


def _worker() -> None:
    while True:
        try:
            kind, ref_id = _q.get(timeout=1)
        except queue.Empty:
            continue
        try:
            if kind == "notice":
                process_notice(ref_id)
            else:
                process_attachment(ref_id)
        except Exception:  # noqa: BLE001
            log.exception("处理 %s #%s 失败", kind, ref_id)


def start_worker() -> None:
    threading.Thread(target=_worker, daemon=True, name="pipeline-worker").start()


def reapply_sender_identities() -> None:
    """把已配置的账号身份重新套用到 QQ 通知（新增/修改身份后调用）。"""
    from ..config import get_account_identities

    idents = get_account_identities()
    if not idents:
        return
    with SessionLocal() as session:
        sid_cache: dict[str, int | None] = {}
        for ident in idents:
            subj = ident.get("subject")
            if not subj:
                continue
            sid = sid_cache.get(subj)
            if sid is None and subj not in sid_cache:
                sid = _subject_id(session, subj)
                sid_cache[subj] = sid
            if sid is None:
                continue
            rows = session.scalars(
                select(Notice).where(
                    Notice.source == "qq",
                    Notice.sender_id == str(ident.get("sender_id")),
                    Notice.subject_id.is_(None),
                )
            ).all()
            for n in rows:
                n.subject_id = sid
        session.commit()


def initial_scan() -> None:
    """启动时把尚未处理完的记录补入队。"""
    try:
        reapply_sender_identities()
        with SessionLocal() as session:
            for nid in session.scalars(select(Notice.id).where(Notice.summary.is_(None))).all():
                enqueue_notice(nid)
    except Exception:  # noqa: BLE001
        log.exception("initial_scan 失败")
