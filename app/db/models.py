"""SQLite 数据模型（SQLAlchemy 2.0 declarative）。

核心表：subjects / notices / attachments；
后续里程碑使用：archive_runs / archive_items / process_jobs。
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    event,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Subject(Base):
    __tablename__ = "subjects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    color: Mapped[str] = mapped_column(String(16), default="#8a94a6")
    folder_name: Mapped[str] = mapped_column(String(64), default="")
    sort: Mapped[int] = mapped_column(Integer, default=0)

    notices: Mapped[list["Notice"]] = relationship(back_populates="subject")
    attachments: Mapped[list["Attachment"]] = relationship(back_populates="subject")


class Notice(Base):
    __tablename__ = "notices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(16), default="manual")  # qq/manual/zhxy
    source_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dedupe_key: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    sender_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # QQ 发送者 user_id，用于合并
    sender_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    group_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 群消息群号，私聊 None（用于自动回复）
    mentioned: Mapped[bool] = mapped_column(Boolean, default=False)  # 群消息是否 @ 了机器人（仅此时才自动回复）

    category: Mapped[str] = mapped_column(String(16), default="其他")
    subject_id: Mapped[int | None] = mapped_column(ForeignKey("subjects.id"), nullable=True)

    title: Mapped[str] = mapped_column(String(256), default="")
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_text: Mapped[str] = mapped_column(Text, default="")
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    read_state: Mapped[str] = mapped_column(String(16), default="unread")  # unread/confirmed/cleared
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 转入已清除的时间，用于定期归纳
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)  # 置顶提醒
    modified: Mapped[bool] = mapped_column(Boolean, default=False)  # 补充消息并入后标「已修改」
    merge_target_id: Mapped[int | None] = mapped_column(
        ForeignKey("notices.id", ondelete="SET NULL"), nullable=True)  # 确认收到后并入的目标通知
    priority: Mapped[str | None] = mapped_column(String(8), nullable=True)  # 高/中/低
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)

    # 同账号连续同类消息合并成一条：确认收到后按规则分割并重新概括
    merged_group: Mapped[bool] = mapped_column(Boolean, default=False)
    # AI 识别出的「事件」键（学科+活动）：同事件的多段内容归并为一条
    event_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 拆分出的子通知指向原通知，供撤回时级联清理
    split_parent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 喊人通知高亮区间（JSON [[start,end],...]，字符偏移，对 original_text）
    highlight_spans_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    # 智慧校园原始信息：通知部门 / 通知人 / 平台时间 / 到期时间
    zhxy_dept: Mapped[str | None] = mapped_column(String(128), nullable=True)
    zhxy_notifier: Mapped[str | None] = mapped_column(String(128), nullable=True)
    zhxy_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expire_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # 手动排序：默认 = -received_at 时间戳（升序即新→老），拖拽后取相邻中点
    sort_order: Mapped[float | None] = mapped_column(Float, nullable=True)

    # 人工编辑过的字段（JSON），重跑 AI 时跳过这些字段，避免覆盖人工修改
    manual_fields_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    # 手动合并撤销帧栈（JSON 列表）：每帧记录被并入通知的快照与目标合并前文本，
    # 仅手动拖拽合并写入，供「撤销合并」逐级还原。
    merge_parts_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    subject: Mapped[Subject | None] = relationship(back_populates="notices")
    attachments: Mapped[list["Attachment"]] = relationship(back_populates="notice")


@event.listens_for(Notice, "before_insert")
def _default_sort_order(_mapper, _connection, target: Notice) -> None:
    """默认排序键：-received_at（升序即新→老）；拖拽排序后由人工值覆盖。"""
    if target.sort_order is not None:
        return
    t = target.received_at or utcnow()
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    target.sort_order = -t.timestamp()


class SelfMessage(Base):
    """本账号（self_id）发出的消息，供 AI 理解老师追问的上下文。"""

    __tablename__ = "self_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)  # 消息 ID 去重
    target_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 私聊对方 user_id
    group_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class QqMessage(Base):
    """QQ 私聊消息快照：撤回时据此从通知原文中精确删除对应文字。

    notice_id 随自动/手动合并更新；目标通知被删除时置空（FK ondelete SET NULL）。
    """

    __tablename__ = "qq_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    notice_id: Mapped[int | None] = mapped_column(
        ForeignKey("notices.id", ondelete="SET NULL"), nullable=True)
    sender_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    group_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Attachment(Base):
    __tablename__ = "attachments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    notice_id: Mapped[int | None] = mapped_column(ForeignKey("notices.id"), nullable=True)
    source: Mapped[str] = mapped_column(String(16), default="manual")

    file_path: Mapped[str] = mapped_column(String(512), nullable=False)
    file_name: Mapped[str] = mapped_column(String(256), default="")
    file_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mime: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    file_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    file_size: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 期望字节数（消息里的文件大小）
    file_id: Mapped[str | None] = mapped_column(String(128), nullable=True)  # QQ file_id，懒下载时凭此取文件
    source_path: Mapped[str | None] = mapped_column(String(512), nullable=True)  # LLOneBot 本地路径兜底
    pending: Mapped[bool] = mapped_column(Boolean, default=False)  # 懒下载：尚未获取文件字节
    cloud_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)  # 已转存网盘的远端路径

    content_text: Mapped[str | None] = mapped_column(Text, nullable=True)  # 提取文本（图片=OCR，文档=解析）
    ai_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    subject_id: Mapped[int | None] = mapped_column(ForeignKey("subjects.id"), nullable=True)
    is_answer: Mapped[bool] = mapped_column(Boolean, default=False)
    keywords: Mapped[str | None] = mapped_column(String(512), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)

    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    board_hidden: Mapped[bool] = mapped_column(Boolean, default=False)  # 用户从看板删除后不再自动上板
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    notice: Mapped[Notice | None] = relationship(back_populates="attachments")
    subject: Mapped[Subject | None] = relationship(back_populates="attachments")


class ArchiveRun(Base):
    __tablename__ = "archive_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(16), default="running")
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    items: Mapped[list["ArchiveItem"]] = relationship(back_populates="run")


class ArchiveItem(Base):
    __tablename__ = "archive_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("archive_runs.id"))
    attachment_id: Mapped[int | None] = mapped_column(ForeignKey("attachments.id"), nullable=True)

    src_path: Mapped[str] = mapped_column(String(512), default="")
    dst_path: Mapped[str] = mapped_column(String(512), default="")
    action: Mapped[str] = mapped_column(String(16), default="move")  # move/copy/skip
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/done/skipped/error
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    run: Mapped[ArchiveRun] = relationship(back_populates="items")


class AuthToken(Base):
    """远程访问登录 token：只存 SHA-256 哈希，重启后仍有效。"""

    __tablename__ = "auth_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ProcessJob(Base):
    __tablename__ = "process_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(24))  # ocr/ai_notice/ai_file/parse
    ref_type: Mapped[str] = mapped_column(String(16))  # notice/attachment
    ref_id: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/running/done/failed
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class BoardItem(Base):
    """全屏看板（画布便签墙）上的一个可拖动/缩放条目。

    kind: notice（作业通知，引用 notice_id）/ text（手写文本框）/
          image（图片附件，引用 attachment_id）/ file（非图片文件超链接，引用 attachment_id）。
    x/y/w/h 为画布内绝对像素坐标；font_size 为每框独立字号；z 为层级。
    """

    __tablename__ = "board_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), default="text")
    notice_id: Mapped[int | None] = mapped_column(
        ForeignKey("notices.id", ondelete="SET NULL"), nullable=True)
    attachment_id: Mapped[int | None] = mapped_column(
        ForeignKey("attachments.id", ondelete="SET NULL"), nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)  # kind=text 的内容

    x: Mapped[float] = mapped_column(Float, default=0.0)
    y: Mapped[float] = mapped_column(Float, default=0.0)
    w: Mapped[float] = mapped_column(Float, default=320.0)
    h: Mapped[float] = mapped_column(Float, default=180.0)
    font_size: Mapped[int] = mapped_column(Integer, default=28)
    z: Mapped[int] = mapped_column(Integer, default=0)

    # 单条便签的样式覆盖（null = 用主题默认）
    bg_color: Mapped[str | None] = mapped_column(String(7), nullable=True)   # 卡片背景色 hex
    text_color: Mapped[str | None] = mapped_column(String(7), nullable=True)  # 卡片字体色 hex
    # 框选高亮区间（JSON [[start,end],...]，字符偏移，对当前展示文本——摘要或原文）
    highlight_spans_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 高亮底色（null = 用默认紫 #7c3aed）
    highlight_color: Mapped[str | None] = mapped_column(String(7), nullable=True)
    # 图片视觉裁切（不改文件）：旧版 object-position + 缩放（停用，保留列）
    crop_x: Mapped[float] = mapped_column(Float, default=50.0)
    crop_y: Mapped[float] = mapped_column(Float, default=50.0)
    crop_scale: Mapped[float] = mapped_column(Float, default=1.0)
    # 图片自由四角裁切矩形（归一化图片坐标 0..1，默认整图）
    crop_l: Mapped[float] = mapped_column(Float, default=0.0)
    crop_t: Mapped[float] = mapped_column(Float, default=0.0)
    crop_r: Mapped[float] = mapped_column(Float, default=1.0)
    crop_b: Mapped[float] = mapped_column(Float, default=1.0)
    # 通知卡附带的图片是否已拆成独立图片卡（旧数据首次读取时补拆一次）
    images_split: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
