"""AI 指令代理：自然语言 → 工具调用 → 看板操作。

用户在任意端输入一句话（如「把数学作业置顶」「确认收到第三条」），
模型结合当前看板快照理解意图，逐轮调用工具完成操作，最后用自然语言回执。
工具直接复用已有的管线逻辑，行为与网页按钮一致。
"""
from __future__ import annotations

import hashlib
import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select

from .. import ui_events
from ..config import CATEGORIES
from ..db.database import get_session
from ..db.models import Notice, Subject
from . import ai, pipeline

MAX_ROUNDS = 4          # 工具循环上限（含模型最终答复那一轮）
SNAPSHOT_LIMIT = 40     # 注入快照的通知条数上限
SUMMARY_LIMIT = 80      # 单条摘要截断长度

# 会话上下文：同一 session_id 的前几轮问答带入下一轮，用于「接续上文」
_sessions: dict[str, list[dict]] = {}
_sessions_lock = threading.Lock()
MAX_SESSIONS = 50
MAX_HISTORY = 12        # 最多保留 6 轮（user + assistant 各一条为一轮）

SYSTEM_PROMPT = (
    "你是班级桌面看板的操作助手。用户用一句话描述需求，你调用工具直接执行，不要只给建议。\n"
    "规则：\n"
    "1. 先用【当前看板】里的 id 定位通知；用户说「第三条」时指列表中从上往下的第 3 条。\n"
    "2. 用户要「确认收到」用 confirm_notice；要删除/清掉用 clear_notice；要置顶/取消置顶用 pin_notice。\n"
    "3. 修改摘要/原文/分类/学科用 edit_notice；合并两条用 merge_notices（source 并入 target）；\n"
    "   撤销手动合并用 unmerge_notice；拆分 AI 合并组用 split_group；新增通知用 create_notice。\n"
    "4. 需求不明确或涉及多条候选时，先不执行，直接用一句话向用户确认要操作哪一条。\n"
    "5. 全部操作完成后，用一句简短中文说明做了什么；不要输出 JSON 或工具名。\n"
    "6. 分类只能取：" + "、".join(CATEGORIES.keys()) + "。\n"
    "7. 对话里带有此前轮次时，结合上文理解用户的追问（例如上一轮你反问「要操作哪一条」，"
    "这一轮用户只补一个序号或条件，就直接执行）。\n"
    "8. 用户要「在电脑上看原文 / 显示原文」用 show_original；要「单独开窗口看」用 open_detail。\n"
    "9. 新建通知时，create_notice 的 text 必须原样使用用户提供的内容，不得概括、改写或补全；看板收到后会自行概括。\n"
    "10. 修改通知原文前先调用 get_notice 读取完整原文；只改用户要求的部分，保留其余全部内容。\n"
    "11. 用户要求「补充 / 追加」内容时，用 edit_notice 的 append_text 原样转发新增文字，不要概括；不要自己重写整段原文。\n"
    "12. 用户要求直接静默修改时，edit_notice 传 silent=true；修改本身不标「已修改」，看板仍会自动重新概括。\n"
    "13. 用户要「发 QQ / 给某人发消息」用 qq_send；收件人只给了姓名或学科时填入 name，"
    "给的是 QQ 号或群号时分别填 user_id / group_id；text 原样转发，不得改动。\n"
    "14. 用户要「回复这条通知 / 告诉他…」用 qq_reply_notice，携带 notice_id 与回复原文。\n"
    "15. 用户要「在电脑上打开这个文件 / 附件」用 open_attachment；先在【当前看板】或 list_notices 里确认 attachment_id。\n"
)

TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "list_notices",
            "description": "按条件查询通知（默认只查未清除的）。用于找到用户指的通知 id。",
            "parameters": {
                "type": "object",
                "properties": {
                    "state": {"type": "string", "description": "unread/confirmed/cleared，可省略"},
                    "subject": {"type": "string", "description": "学科名，如 数学"},
                    "category": {"type": "string", "description": "分类名，如 作业"},
                    "keyword": {"type": "string", "description": "摘要/原文关键词"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_notice",
            "description": "读取一条通知的完整原文与摘要（不截断）。修改原文前必须先调用，避免只看到快照里被截断的内容。",
            "parameters": {
                "type": "object",
                "properties": {"notice_id": {"type": "integer"}},
                "required": ["notice_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "confirm_notice",
            "description": "把通知标记为已确认收到；合并组会自动拆分，喊人通知按既有规则处理。",
            "parameters": {
                "type": "object",
                "properties": {
                    "notice_id": {"type": "integer"},
                    "reply": {"type": "boolean", "description": "是否给 QQ 发送者回复「收到」，默认 false"},
                },
                "required": ["notice_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clear_notice",
            "description": "清除通知（转入已清除，可恢复）。",
            "parameters": {
                "type": "object",
                "properties": {"notice_id": {"type": "integer"}},
                "required": ["notice_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pin_notice",
            "description": "置顶或取消置顶。",
            "parameters": {
                "type": "object",
                "properties": {
                    "notice_id": {"type": "integer"},
                    "pinned": {"type": "boolean", "description": "true 为置顶，false 为取消置顶"},
                },
                "required": ["notice_id", "pinned"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_notice",
            "description": "修改通知的摘要、原文、分类、学科或优先级，只传需要改的字段。追加内容用 append_text，原样转发，不要概括。",
            "parameters": {
                "type": "object",
                "properties": {
                    "notice_id": {"type": "integer"},
                    "summary": {"type": "string"},
                    "original_text": {"type": "string", "description": "完整替换原文；必须保留用户未要求修改的内容"},
                    "append_text": {"type": "string", "description": "追加到原文末尾的原始内容，原样转发不概括；系统随后会重新概括"},
                    "category": {"type": "string"},
                    "subject": {"type": "string", "description": "学科名，如 数学"},
                    "priority": {"type": "string", "description": "高/中/低"},
                    "silent": {"type": "boolean", "description": "静默修改：不标记已修改、不记录为人工字段（看板仍会自动重新概括）"},
                },
                "required": ["notice_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "merge_notices",
            "description": "把 source 通知并入 target 通知（source 会消失），可撤销。",
            "parameters": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "integer"},
                    "target_id": {"type": "integer"},
                },
                "required": ["source_id", "target_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "unmerge_notice",
            "description": "撤销最近一次手动合并，还原被并入的通知。",
            "parameters": {
                "type": "object",
                "properties": {"notice_id": {"type": "integer"}},
                "required": ["notice_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "split_group",
            "description": "拆分 AI 自动合并组，按规则重新概括成多条通知。",
            "parameters": {
                "type": "object",
                "properties": {"notice_id": {"type": "integer"}},
                "required": ["notice_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_notice",
            "description": "新建一条通知。text 必须是用户给的原始内容，不得概括或改写；看板收到后会自动做摘要与分类。新建后需确认收到。",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "通知原文，原样转发用户提供的内容"},
                    "category": {"type": "string"},
                    "subject": {"type": "string"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "show_original",
            "description": "在桌面主屏看板上显示/隐藏某条通知的原文（等同于点电脑上的「查看原文」按钮）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "notice_id": {"type": "integer"},
                    "show": {"type": "boolean", "description": "true 显示原文，false 显示摘要，省略则切换"},
                },
                "required": ["notice_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_detail",
            "description": "在桌面主屏打开这条通知的独立详情窗口。",
            "parameters": {
                "type": "object",
                "properties": {"notice_id": {"type": "integer"}},
                "required": ["notice_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "qq_send",
            "description": "通过 QQ 主动发送文本消息。收件人可用 user_id（QQ 号）、group_id（群号）或 name（联系人备注/姓名/学科，如「王老师」「数学」）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": ["integer", "string"], "description": "QQ 号（私聊）"},
                    "group_id": {"type": "integer", "description": "群号（群聊）"},
                    "name": {"type": "string", "description": "联系人或群名称（二选一，与 user_id/group_id 互斥）"},
                    "text": {"type": "string", "description": "要发送的原文，必须原样使用用户内容"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "qq_reply_notice",
            "description": "引用回复某条 QQ 通知的发送者，内容自定义（等同引用消息）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "notice_id": {"type": "integer"},
                    "text": {"type": "string", "description": "回复原文"},
                },
                "required": ["notice_id", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_attachment",
            "description": "在电脑上打开某条附件文件（等同点击附件的「打开」；桌面与手机端均可用）。",
            "parameters": {
                "type": "object",
                "properties": {"attachment_id": {"type": "integer"}},
                "required": ["attachment_id"],
            },
        },
    },
]


def _brief(n: Notice) -> dict[str, Any]:
    """给模型看的通知摘要。"""
    return {
        "id": n.id,
        "category": "智慧校园通知" if n.source == "zhxy" else n.category,
        "subject": n.subject.name if n.subject else None,
        "summary": (n.summary or n.original_text or "").strip()[:200],
        "read_state": n.read_state,
        "pinned": bool(n.pinned),
        "merged_group": bool(n.merged_group),
        "merge_count": len(pipeline._merge_frames(n)),
        "sender": n.sender_name,
    }


def _snapshot() -> str:
    """当前看板快照，供模型把「第三条 / 数学作业」映射到 id。"""
    with get_session() as session:
        rows = session.scalars(
            select(Notice)
            .where(Notice.read_state != "cleared")
            .order_by(Notice.pinned.desc(), Notice.sort_order.asc(), Notice.id.desc())
            .limit(SNAPSHOT_LIMIT)
        ).all()
        lines = []
        for i, n in enumerate(rows, 1):
            marks = []
            if n.pinned:
                marks.append("置顶")
            if n.read_state == "unread":
                marks.append("未读")
            if n.merged_group:
                marks.append("AI合并组")
            tag = f"[{n.category}]" + (f"[{n.subject.name}]" if n.subject else "")
            marks_s = ("(" + "/".join(marks) + ")") if marks else ""
            text = (n.summary or n.original_text or "").strip().replace("\n", " ")
            atts = [f"附件{a.id}:{a.file_name}" for a in (n.attachments or [])]
            att_s = ("[" + "、".join(atts) + "]") if atts else ""
            lines.append(f"{i}. id={n.id} {tag}{marks_s} {text[:SUMMARY_LIMIT]}{att_s}")
    if not lines:
        return "【当前看板】没有未清除的通知。"
    return "【当前看板】按显示顺序（不含已清除）：\n" + "\n".join(lines)


def _subject_id(session, name: str | None) -> int | None:
    name = (name or "").strip()
    if not name:
        return None
    s = session.scalar(select(Subject).where(Subject.name == name))
    return s.id if s else None


def _mark_manual(n: Notice, fields: set[str]) -> None:
    """记录人工编辑字段，重跑 AI 时不覆盖。"""
    existing: set[str] = set()
    if n.manual_fields_json:
        try:
            existing = set(json.loads(n.manual_fields_json))
        except (json.JSONDecodeError, TypeError):
            existing = set()
    n.manual_fields_json = json.dumps(sorted(existing | fields), ensure_ascii=False)


# ---------- 各工具的执行 ----------

def _op_list(args: dict) -> Any:
    with get_session() as session:
        q = select(Notice).order_by(Notice.sort_order.asc(), Notice.id.desc()).limit(50)
        state = (args.get("state") or "").strip()
        if state in ("unread", "confirmed", "cleared"):
            q = q.where(Notice.read_state == state)
        else:
            q = q.where(Notice.read_state != "cleared")
        keyword = (args.get("keyword") or "").strip()
        rows = session.scalars(q).all()
        out = []
        for n in rows:
            if args.get("subject") and (not n.subject or n.subject.name != args["subject"]):
                continue
            if args.get("category") and n.category != args["category"]:
                continue
            if keyword and keyword not in f"{n.summary or ''}{n.original_text or ''}":
                continue
            out.append(_brief(n))
        return {"count": len(out), "notices": out}


def _op_confirm(args: dict, actions: list[str]) -> Any:
    nid = int(args.get("notice_id") or 0)
    reply = bool(args.get("reply"))
    with get_session() as session:
        n = session.get(Notice, nid)
        if not n:
            return {"ok": False, "error": f"通知 {nid} 不存在"}
        n.read_state = "confirmed"
        sender_id, group_id, is_qq = n.sender_id, n.group_id, n.source == "qq"
        # 群消息仅在 @ 过本账号时可回复（@ 原发送者）
        group_replyable = bool(is_qq and n.group_id is not None and n.mentioned)
        merged_into = None
        if n.merge_target_id is not None:
            target = session.get(Notice, n.merge_target_id)
            if target is not None and target.id != n.id:
                pipeline.merge_notice_into(session, n, target)
                merged_into = target.id
        if merged_into is None:
            if n.merged_group:
                pipeline.split_and_resummarize(session, n)
            else:
                n.modified = False
        n.updated_at = datetime.now(timezone.utc)
        label = (n.summary or n.original_text or "")[:30]
        session.commit()
    replied = False
    if reply and is_qq and (sender_id or group_replyable):
        from ..sources.qq import qq_source

        # 合并后原通知已删除，但仍要回复「原发送者」，故用已捕获的 sender/group 直接发
        target_nid = merged_into or nid
        if group_id is not None:
            sender_id = qq_source.latest_sender_id(target_nid) or ""
        if sender_id:
            quote = qq_source.latest_message_id(target_nid)
            qq_source.send_text(
                sender_id, group_id, "收到", quote_message_id=quote,
                at_user_id=sender_id if group_id else None,
            )
            replied = True
    suffix = "，并回复发送者「收到」" if replied else ""
    actions.append(f"确认收到「{label}」{suffix}")
    return {"ok": True, "id": merged_into or nid}


def _op_clear(args: dict, actions: list[str]) -> Any:
    nid = int(args.get("notice_id") or 0)
    with get_session() as session:
        n = session.get(Notice, nid)
        if not n:
            return {"ok": False, "error": f"通知 {nid} 不存在"}
        n.read_state = "cleared"
        n.cleared_at = datetime.now(timezone.utc)
        n.pinned = False
        n.updated_at = datetime.now(timezone.utc)
        pipeline.clear_notice_attachments(session, n)
        label = (n.summary or n.original_text or "")[:30]
        session.commit()
    actions.append(f"清除「{label}」")
    return {"ok": True, "id": nid}


def _op_pin(args: dict, actions: list[str]) -> Any:
    nid = int(args.get("notice_id") or 0)
    pinned = bool(args.get("pinned"))
    with get_session() as session:
        n = session.get(Notice, nid)
        if not n:
            return {"ok": False, "error": f"通知 {nid} 不存在"}
        if n.read_state == "cleared" and pinned:
            return {"ok": False, "error": "已清除的通知不能置顶"}
        n.pinned = pinned
        n.updated_at = datetime.now(timezone.utc)
        label = (n.summary or n.original_text or "")[:30]
        session.commit()
    actions.append(("置顶" if pinned else "取消置顶") + f"「{label}」")
    return {"ok": True, "id": nid, "pinned": pinned}


def _op_get(args: dict) -> Any:
    """返回完整原文，避免模型只按快照里的截断内容改写。"""
    nid = int(args.get("notice_id") or 0)
    with get_session() as session:
        n = session.get(Notice, nid)
        if not n:
            return {"ok": False, "error": f"通知 {nid} 不存在"}
        return {
            "ok": True,
            "id": n.id,
            "category": n.category,
            "subject": n.subject.name if n.subject else None,
            "summary": n.summary or "",
            "original_text": n.original_text or "",
            "read_state": n.read_state,
            "pinned": bool(n.pinned),
        }


def _op_edit(args: dict, actions: list[str]) -> Any:
    nid = int(args.get("notice_id") or 0)
    silent = bool(args.get("silent"))
    content_changed = False
    with get_session() as session:
        n = session.get(Notice, nid)
        if not n:
            return {"ok": False, "error": f"通知 {nid} 不存在"}
        manual_before = pipeline._manual_fields(n)
        changed: list[str] = []
        fields: set[str] = set()
        summary_given = args.get("summary") is not None
        if summary_given:
            n.summary = str(args["summary"]).strip()
            changed.append("摘要")
            fields.add("summary")
        # 追加内容：原样转发送来的文字，不概括；由看板随后重新概括
        appended = args.get("append_text")
        if appended is not None and str(appended).strip():
            addition = str(appended).strip()
            prev = (n.original_text or "").rstrip()
            n.original_text = f"{prev}\n{addition}" if prev else addition
            n.content_hash = hashlib.sha256(n.original_text.encode("utf-8")).hexdigest()
            changed.append("原文（追加）")
            fields.add("original_text")
            content_changed = True
        if args.get("original_text") is not None:
            n.original_text = str(args["original_text"]).strip()
            n.content_hash = hashlib.sha256(n.original_text.encode("utf-8")).hexdigest()
            changed.append("原文")
            fields.add("original_text")
            content_changed = True
        if content_changed:
            if n.source == "qq":
                pipeline._set_highlight(n)
            # 原文变了，旧摘要作废；接收端收到后按新原文重新概括
            if not summary_given:
                n.summary = None
                if "summary" in manual_before:
                    left = manual_before - {"summary"}
                    n.manual_fields_json = json.dumps(sorted(left), ensure_ascii=False) if left else None
        if args.get("category"):
            cat = str(args["category"]).strip()
            if cat not in CATEGORIES:
                return {"ok": False, "error": f"分类必须是：{'、'.join(CATEGORIES.keys())}"}
            n.category = cat
            changed.append("分类")
            fields.add("category")
        if args.get("subject"):
            sid = _subject_id(session, str(args["subject"]))
            if sid is None:
                return {"ok": False, "error": f"没有学科「{args['subject']}」"}
            n.subject_id = sid
            changed.append("学科")
            fields.add("subject_id")
        if args.get("priority") in ("高", "中", "低"):
            n.priority = args["priority"]
            changed.append("优先级")
            fields.add("priority")
        if not fields:
            return {"ok": False, "error": "没有要修改的字段"}
        if silent:
            n.modified = False  # 静默修改不显示「已修改」
        else:
            _mark_manual(n, fields)
        n.updated_at = datetime.now(timezone.utc)
        label = (n.original_text or n.summary or "")[:30]
        session.commit()
    if content_changed:
        pipeline.enqueue_notice(nid)  # 接收端收到原文后重新概括
    actions.append(f"编辑「{label}」：修改了{('、'.join(changed))}{'（静默）' if silent else ''}")
    return {"ok": True, "id": nid, "changed": changed, "silent": silent, "reanalyze": content_changed}


def _op_merge(args: dict, actions: list[str]) -> Any:
    sid = int(args.get("source_id") or 0)
    tid = int(args.get("target_id") or 0)
    if sid == tid:
        return {"ok": False, "error": "不能合并到自己"}
    with get_session() as session:
        src = session.get(Notice, sid)
        tgt = session.get(Notice, tid)
        if not src or not tgt:
            return {"ok": False, "error": "通知不存在"}
        label = (tgt.summary or tgt.original_text or "")[:30]
        pipeline.merge_notice_into(session, src, tgt, modified=False, record_undo=True)
        session.commit()
    actions.append(f"把通知 {sid} 合并进「{label}」")
    return {"ok": True, "id": tid}


def _op_unmerge(args: dict, actions: list[str]) -> Any:
    nid = int(args.get("notice_id") or 0)
    with get_session() as session:
        n = session.get(Notice, nid)
        if not n:
            return {"ok": False, "error": f"通知 {nid} 不存在"}
        restored = pipeline.unmerge_notice(session, n)
        if restored is None:
            return {"ok": False, "error": "该通知没有可撤销的手动合并"}
        label = (restored.summary or restored.original_text or "")[:30]
        session.commit()
    actions.append(f"撤销合并，还原出「{label}」")
    return {"ok": True, "id": nid, "restored_id": restored.id}


def _op_split(args: dict, actions: list[str]) -> Any:
    nid = int(args.get("notice_id") or 0)
    with get_session() as session:
        n = session.get(Notice, nid)
        if not n:
            return {"ok": False, "error": f"通知 {nid} 不存在"}
        if not n.merged_group:
            return {"ok": False, "error": "该通知不是 AI 合并组"}
        extra = pipeline.split_and_resummarize(session, n)
        session.commit()
        ids = [nid, *extra]
    actions.append(f"拆分合并组，得到 {len(ids)} 条通知")
    return {"ok": True, "ids": ids}


def _op_create(args: dict, actions: list[str]) -> Any:
    text = str(args.get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "内容为空"}
    with get_session() as session:
        category = str(args.get("category") or "").strip()
        n = Notice(
            source="manual",
            category=category if category in CATEGORIES else "其他",
            subject_id=_subject_id(session, args.get("subject")),
            original_text=text,
            content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            read_state="unread",  # 与其它来源一致：需要确认收到
            received_at=datetime.now(timezone.utc),
        )
        session.add(n)
        session.commit()
        session.refresh(n)
        nid = n.id
    pipeline.enqueue_notice(nid)
    actions.append(f"新建通知「{text[:30]}」")
    return {"ok": True, "id": nid}


def _op_show_original(args: dict, actions: list[str]) -> Any:
    nid = int(args.get("notice_id") or 0)
    show = args.get("show")
    if isinstance(show, str):
        show = show.strip().lower() not in ("", "0", "false", "no", "off")
    elif show is not None:
        show = bool(show)
    with get_session() as session:
        n = session.get(Notice, nid)
        if not n:
            return {"ok": False, "error": f"通知 {nid} 不存在"}
        label = (n.summary or n.original_text or "")[:30]
    ui_events.push("show_original", notice_id=nid, show=show)
    verb = "在桌面显示原文" if show else ("在桌面显示摘要" if show is False else "切换桌面原文显示")
    actions.append(f"{verb}「{label}」")
    return {"ok": True, "id": nid, "show": show}


def _op_open_detail(args: dict, actions: list[str]) -> Any:
    nid = int(args.get("notice_id") or 0)
    with get_session() as session:
        n = session.get(Notice, nid)
        if not n:
            return {"ok": False, "error": f"通知 {nid} 不存在"}
        label = (n.summary or n.original_text or "")[:30]
    ui_events.push("open_detail", notice_id=nid)
    actions.append(f"在桌面打开独立窗口「{label}」")
    return {"ok": True, "id": nid}


def _resolve_qq_target(args: dict) -> tuple[str | None, int | None, str | None]:
    """解析 QQ 收件人：显式 user_id/group_id 优先，否则按 name 在身份配置与通知发送者中查找。"""
    from ..config import get_account_identities

    user_id = args.get("user_id")
    group_id = args.get("group_id")
    if user_id is not None and str(user_id).strip():
        return str(user_id).strip(), None, None
    if group_id is not None and str(group_id).strip():
        return None, int(group_id), None
    name = (args.get("name") or "").strip()
    if not name:
        return None, None, "缺少收件人：请提供 user_id、group_id 或 name"
    for ident in get_account_identities():
        names = {(ident.get("name") or "").strip(), (ident.get("subject") or "").strip()}
        if name in names and ident.get("sender_id"):
            return str(ident["sender_id"]), None, None
    with get_session() as session:
        rows = session.scalars(
            select(Notice).where(Notice.source == "qq", Notice.sender_name.isnot(None))
            .order_by(Notice.id.desc()).limit(200)
        ).all()
        for n in rows:
            sname = (n.sender_name or "").strip()
            if name and name in sname and n.sender_id:
                return str(n.sender_id), None, None
    return None, None, f"找不到 QQ 联系人「{name}」"


def _op_qq_send(args: dict, actions: list[str]) -> Any:
    text = args.get("text") or ""
    user_id, group_id, err = _resolve_qq_target(args)
    if err:
        return {"ok": False, "error": err}
    from ..sources.qq import qq_source

    ok = qq_source.send_text(user_id, group_id, text)
    if not ok:
        return {"ok": False, "error": "QQ 消息发送失败（框架未连接？）"}
    target = f"群{group_id}" if group_id else f"QQ {user_id}"
    actions.append(f"向{target}发送消息「{text[:30]}」")
    return {"ok": True, "target": target}


def _op_qq_reply(args: dict, actions: list[str]) -> Any:
    nid = int(args.get("notice_id") or 0)
    text = args.get("text") or ""
    if not text:
        return {"ok": False, "error": "回复内容为空"}
    from ..sources.qq import qq_source

    if not qq_source.qq_reply_text(nid, text):
        return {"ok": False, "error": f"通知 {nid} 不是可回复的 QQ 通知，或发送失败"}
    actions.append(f"引用回复通知 {nid}「{text[:30]}」")
    return {"ok": True, "id": nid}


def _op_open_attachment(args: dict, actions: list[str]) -> Any:
    import os

    aid = int(args.get("attachment_id") or 0)
    from ..api.server import _resolve_attachment_path
    from ..db.models import Attachment

    with get_session() as session:
        a = session.get(Attachment, aid)
        if not a:
            return {"ok": False, "error": f"附件 {aid} 不存在"}
        resolved = _resolve_attachment_path(session, a)
        if resolved is None:
            return {"ok": False, "error": "文件不存在或已被移动"}
        path = str(resolved)
        file_name = a.file_name or resolved.name
    try:
        from ..api.server import drop_topmost_for_external

        drop_topmost_for_external()
    except Exception:  # noqa: BLE001
        pass
    os.startfile(path)  # noqa: S606 - 用户明确指令才打开
    actions.append(f"打开文件「{file_name}」")
    return {"ok": True, "path": path}


_EXECUTORS = {
    "list_notices": lambda a, out: _op_list(a),
    "get_notice": lambda a, out: _op_get(a),
    "confirm_notice": _op_confirm,
    "clear_notice": _op_clear,
    "pin_notice": _op_pin,
    "edit_notice": _op_edit,
    "merge_notices": _op_merge,
    "unmerge_notice": _op_unmerge,
    "split_group": _op_split,
    "create_notice": _op_create,
    "show_original": _op_show_original,
    "open_detail": _op_open_detail,
    "qq_send": _op_qq_send,
    "qq_reply_notice": _op_qq_reply,
    "open_attachment": _op_open_attachment,
}


def _execute(name: str, args: dict, actions: list[str]) -> Any:
    fn = _EXECUTORS.get(name)
    if fn is None:
        return {"ok": False, "error": f"未知工具 {name}"}
    try:
        return fn(args, actions)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


# ---------- 入口 ----------

def _load_history(session_id: str) -> list[dict]:
    with _sessions_lock:
        return [dict(m) for m in _sessions.get(session_id, [])]


def _remember(session_id: str, user_text: str, reply: str) -> None:
    """记录本轮问答，供下一次追问接续上下文。"""
    if not session_id:
        return
    with _sessions_lock:
        history = _sessions.get(session_id, [])
        history = history + [
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": reply or "已完成"},
        ]
        _sessions[session_id] = history[-MAX_HISTORY:]
        # 超出容量时丢弃最早的会话（dict 保持插入顺序）
        while len(_sessions) > MAX_SESSIONS:
            _sessions.pop(next(iter(_sessions)))


def run_command(text: str, session_id: str | None = None) -> dict[str, Any]:
    """执行一条自然语言指令，返回 {ok, reply, actions, session_id}。

    session_id 相同则带入上一轮问答：AI 上一轮没听懂而反问时，用户下一句可以直接补充。
    """
    text = (text or "").strip()
    if not text:
        return {"ok": False, "reply": "指令为空", "actions": [], "session_id": session_id or ""}
    if not ai.is_available():
        return {
            "ok": False,
            "reply": "AI 不可用：请先在设置中配置 DeepSeek API Key",
            "actions": [],
            "session_id": session_id or "",
        }

    sid = (session_id or "").strip() or uuid.uuid4().hex
    actions: list[str] = []
    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT + "\n" + _snapshot()},
        *_load_history(sid),
        {"role": "user", "content": text},
    ]

    reply = ""
    for _ in range(MAX_ROUNDS):
        msg = ai._chat(messages, tools=TOOLS)
        if msg is None:
            return {
                "ok": False,
                "reply": "AI 调用失败，请检查网络或密钥后重试",
                "actions": actions,
                "session_id": sid,
            }
        calls = msg.get("tool_calls") or []
        if not calls:
            reply = (msg.get("content") or "").strip()
            break
        messages.append(
            {
                "role": "assistant",
                "content": msg.get("content") or "",
                "tool_calls": calls,
            }
        )
        for call in calls:
            fn = call.get("function") or {}
            name = fn.get("name") or ""
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            result = _execute(name, args, actions)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id") or "",
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )
    else:
        reply = "已达到处理轮数上限，已完成上述操作。"

    final_reply = reply or "已完成"
    _remember(sid, text, final_reply)
    return {"ok": True, "reply": final_reply, "actions": actions, "session_id": sid}
