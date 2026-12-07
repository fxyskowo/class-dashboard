"""SQLite 引擎、会话与初始化（含建表 + 学科种子）。"""
from __future__ import annotations

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from ..config import DB_URL, DEFAULT_SUBJECTS, ensure_dirs
from .models import Base, Subject

# WAL 模式 + 外键约束；check_same_thread=False 供多线程使用
engine = create_engine(
    DB_URL,
    connect_args={"check_same_thread": False, "timeout": 30},
    future=True,
)


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_conn, _record):  # noqa: ANN001
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db() -> None:
    """建表并写入学科种子。幂等，可反复调用。"""
    ensure_dirs()
    Base.metadata.create_all(engine)
    _migrate()
    with SessionLocal() as session:
        # 按名称补齐默认学科：老版本数据库已有数据时也能补上后加的学科（如「生物」）。
        # 同时把 sort 对齐到 DEFAULT_SUBJECTS（学科排序未开放用户编辑，幂等覆盖安全）。
        rows = {s.name: s for s in session.scalars(select(Subject)).all()}
        changed = False
        for s in DEFAULT_SUBJECTS:
            row = rows.get(s["name"])
            if row is None:
                session.add(Subject(**s))
                changed = True
            elif row.sort != s["sort"]:
                row.sort = s["sort"]
                changed = True
        if changed:
            session.commit()


def _migrate() -> None:
    """轻量迁移：为已存在的表补充后加的列（create_all 不会改已有表）。"""
    from sqlalchemy import text

    with engine.begin() as conn:
        cols = {row[1] for row in conn.execute(text("PRAGMA table_info(notices)"))}
        if "sender_id" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN sender_id VARCHAR(64)"))
        if "sender_name" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN sender_name VARCHAR(128)"))
        if "group_id" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN group_id INTEGER"))
        if "mentioned" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN mentioned BOOLEAN DEFAULT 0"))
        if "pinned" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN pinned BOOLEAN DEFAULT 0"))
        if "modified" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN modified BOOLEAN DEFAULT 0"))
        if "merge_target_id" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN merge_target_id INTEGER"))
        # 通知概括/分类/排序改造新增列
        if "merged_group" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN merged_group BOOLEAN DEFAULT 0"))
        if "highlight_spans_json" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN highlight_spans_json TEXT"))
        if "zhxy_dept" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN zhxy_dept VARCHAR(128)"))
        if "zhxy_notifier" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN zhxy_notifier VARCHAR(128)"))
        if "zhxy_time" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN zhxy_time DATETIME"))
        if "expire_at" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN expire_at DATETIME"))
        if "sort_order" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN sort_order REAL"))
        if "manual_fields_json" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN manual_fields_json TEXT"))
        if "merge_parts_json" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN merge_parts_json TEXT"))
        # 拆分规则：事件键 + 子通知父链（撤回时级联清理）
        if "event_key" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN event_key VARCHAR(128)"))
        if "split_parent_id" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN split_parent_id INTEGER"))
        if "cleared_at" not in cols:
            conn.execute(text("ALTER TABLE notices ADD COLUMN cleared_at DATETIME"))
            # 旧数据回填：已清除通知用 updated_at 近似清除时间
            conn.execute(text(
                "UPDATE notices SET cleared_at = updated_at "
                "WHERE read_state = 'cleared' AND cleared_at IS NULL"
            ))
        # 已清除通知不再保留置顶状态（含历史数据）
        conn.execute(text(
            "UPDATE notices SET pinned = 0 WHERE read_state = 'cleared' AND pinned != 0"
        ))
        # 回填默认排序键：-received_at（升序即新→老）
        conn.execute(text(
            "UPDATE notices SET sort_order = -strftime('%s', received_at) "
            "WHERE sort_order IS NULL AND received_at IS NOT NULL"
        ))

        acols = {row[1] for row in conn.execute(text("PRAGMA table_info(attachments)"))}
        if "board_hidden" not in acols:
            conn.execute(text("ALTER TABLE attachments ADD COLUMN board_hidden BOOLEAN DEFAULT 0"))
        # 懒下载：文件大小 + 取文件所需元数据 + 待下载标记
        if "file_size" not in acols:
            conn.execute(text("ALTER TABLE attachments ADD COLUMN file_size INTEGER"))
        if "file_id" not in acols:
            conn.execute(text("ALTER TABLE attachments ADD COLUMN file_id VARCHAR(128)"))
        if "source_path" not in acols:
            conn.execute(text("ALTER TABLE attachments ADD COLUMN source_path VARCHAR(512)"))
        if "pending" not in acols:
            conn.execute(text("ALTER TABLE attachments ADD COLUMN pending BOOLEAN DEFAULT 0"))
        # 收到文档自动转存网盘：记录已上传的远端路径（非空即已转存）
        if "cloud_path" not in acols:
            conn.execute(text("ALTER TABLE attachments ADD COLUMN cloud_path VARCHAR(1024)"))

        # 全屏看板便签：单条样式覆盖 + 框选高亮 + 图片视觉裁切
        bcols = {row[1] for row in conn.execute(text("PRAGMA table_info(board_items)"))}
        if "bg_color" not in bcols:
            conn.execute(text("ALTER TABLE board_items ADD COLUMN bg_color VARCHAR(7)"))
        if "text_color" not in bcols:
            conn.execute(text("ALTER TABLE board_items ADD COLUMN text_color VARCHAR(7)"))
        if "highlight_spans_json" not in bcols:
            conn.execute(text("ALTER TABLE board_items ADD COLUMN highlight_spans_json TEXT"))
        if "highlight_color" not in bcols:
            conn.execute(text("ALTER TABLE board_items ADD COLUMN highlight_color VARCHAR(7)"))
        if "crop_x" not in bcols:
            conn.execute(text("ALTER TABLE board_items ADD COLUMN crop_x REAL DEFAULT 50"))
        if "crop_y" not in bcols:
            conn.execute(text("ALTER TABLE board_items ADD COLUMN crop_y REAL DEFAULT 50"))
        if "crop_scale" not in bcols:
            conn.execute(text("ALTER TABLE board_items ADD COLUMN crop_scale REAL DEFAULT 1"))
        # 自由四角裁切矩形（归一化图片坐标）
        if "crop_l" not in bcols:
            conn.execute(text("ALTER TABLE board_items ADD COLUMN crop_l REAL DEFAULT 0"))
        if "crop_t" not in bcols:
            conn.execute(text("ALTER TABLE board_items ADD COLUMN crop_t REAL DEFAULT 0"))
        if "crop_r" not in bcols:
            conn.execute(text("ALTER TABLE board_items ADD COLUMN crop_r REAL DEFAULT 1"))
        if "crop_b" not in bcols:
            conn.execute(text("ALTER TABLE board_items ADD COLUMN crop_b REAL DEFAULT 1"))
        # 通知卡图片是否已拆成独立图片卡
        if "images_split" not in bcols:
            conn.execute(text("ALTER TABLE board_items ADD COLUMN images_split BOOLEAN DEFAULT 0"))

        # 数据迁移：旧分类「作业情况反馈」并入「作业」
        conn.execute(text("UPDATE notices SET category='作业' WHERE category='作业情况反馈'"))

        # 一次性清理：旧版 GET /api/board 会自动把「作业」通知和所有图片附件铺到画布，
        # 已放置的 image 便签会长期残留，进入全屏看板时一次性冒出大量历史图片卡。
        # 只删旧自动排版特征仍完整保留的图片卡：x==y 且在 40 的整数倍格位、宽 320、
        # 未改过样式/裁切。用户移动/裁切/改过样式的卡不动。
        # 如果用户在旧版删除过图片卡，附件已有 board_hidden，不会再次自动上板。
        from ..config import config as _cfg

        if not _cfg.get("board_auto_images_cleaned"):
            result = conn.execute(text(
                "DELETE FROM board_items WHERE id IN ("
                " SELECT b.id FROM board_items b"
                " WHERE b.kind = 'image'"
                " AND b.x = b.y"
                " AND b.x IN (40, 80, 120, 160, 200, 240, 280, 320)"
                " AND b.w = 320"
                " AND COALESCE(b.crop_l, 0) = 0 AND COALESCE(b.crop_t, 0) = 0"
                " AND COALESCE(b.crop_r, 1) = 1 AND COALESCE(b.crop_b, 1) = 1"
                " AND b.bg_color IS NULL AND b.text_color IS NULL"
                ")"
            ))
            _cfg.set("board_auto_images_cleaned", True)
            _cfg.save()
            if result.rowcount:
                import logging

                logging.getLogger("db").info("清理旧版自动图片便签 %d 个", result.rowcount)


def get_session() -> Session:
    return SessionLocal()
