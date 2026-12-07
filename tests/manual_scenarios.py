"""随机连续消息情景测试：真实调用 DeepSeek，落临时库，打印归并/概括结果。

用法：.venv/Scripts/python.exe -X utf8 tests/manual_scenarios.py
每次运行会真实消耗 DeepSeek token；数据写在系统临时目录，不碰正式看板数据。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 必须在导入 app 之前指定数据目录（config 在导入时读取该环境变量）
data_dir = Path(tempfile.mkdtemp(prefix="classdash_scenarios_"))
os.environ["CLASSDASH_DATA_DIR"] = str(data_dir)

from app.config import config  # noqa: E402
from app.db.database import SessionLocal, init_db  # noqa: E402
from app.db.models import Notice, SelfMessage  # noqa: E402
from app.processing import pipeline  # noqa: E402

HEAD = "10001"
BIO = "10002"
ME = "self"

# 每行：(角色, 文本)。head=班主任兼数学，bio=生物老师，self=本账号发出
SCENARIOS: list[tuple[str, list[tuple[str, str]]]] = [
    (
        "A 运动会报名",
        [
            ("head", "运动会报名表放在班务室，想报项目的同学课间来拿"),
            ("head", "每人最多报两项，周五放学前交回"),
            ("head", "接力项目单独找体育委员登记"),
            ("head", "小A你负责收表"),
            ("head", "报名表不够再找我拿"),
        ],
    ),
    (
        "B 期中考试",
        [
            ("head", "下周三周四期中考试，考场按上次月考座位安排"),
            ("head", "数学考试允许带计算器"),
            ("head", "英语听力用广播，提前十分钟到考场"),
            ("self", "老师物理考试能带尺子吗"),
            ("head", "尺子可以，其他科目按监考老师要求"),
        ],
    ),
    (
        "C 卫生大扫除",
        [
            ("head", "今天下午大扫除，各组按值日表分工"),
            ("head", "擦窗户的同学注意安全，不要站窗台"),
            ("head", "小B小C去后勤领清洁用品"),
            ("head", "垃圾袋不够的话去一楼储藏室拿"),
        ],
    ),
    (
        "D 教辅资料费",
        [
            ("head", "教辅资料费 58 元，下周一前交给生活委员"),
            ("head", "可以微信转，备注姓名学号"),
            ("head", "已经交过的不用重复交"),
            ("self", "老师住宿生也是 58 吗"),
            ("head", "住宿生多 20 元住宿管理费"),
        ],
    ),
    (
        "E 各科作业名单",
        [
            ("self", "老师今天作业是什么"),
            ("head", "数学：练习册 P40 到 P41"),
            ("head", "课代表来数一下作业"),
            ("head", "生物：小D，物理：小F"),
            ("head", "政治：小E。历史：小H"),
        ],
    ),
    (
        "F 家长会",
        [
            ("head", "周五晚七点家长会，地点待定"),
            ("self", "老师家长会在哪开"),
            ("head", "爱去哪去哪"),
            ("head", "开个玩笑，在报告厅"),
            ("head", "家长尽量都到，不能到的提前说"),
        ],
    ),
]


def seed_identities() -> None:
    config.set(
        "account_identities",
        [
            {"sender_id": HEAD, "name": "班主任", "subject": "数学", "is_head": True},
            {"sender_id": BIO, "name": "生物老师", "subject": "生物", "is_head": False},
        ],
    )


def run_scenario(title: str, msgs: list[tuple[str, str]], base: datetime) -> None:
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")
    with SessionLocal() as session:
        for i, (role, text) in enumerate(msgs):
            ts = base + timedelta(minutes=i)
            if role == ME:
                session.add(SelfMessage(text=text, target_id=HEAD, created_at=ts))
                session.commit()
                print(f"[我方] {text}")
                continue
            sender_id, sender_name = (HEAD, "班主任") if role == "head" else (BIO, "生物老师")
            n = Notice(
                source="qq",
                sender_id=sender_id,
                sender_name=sender_name,
                original_text=text,
                category="其他",
                read_state="unread",
                received_at=ts,
            )
            session.add(n)
            session.commit()
            print(f"[{sender_name}] {text}")
            pipeline.process_notice(n.id)

        session.expire_all()
        rows = session.query(Notice).order_by(Notice.received_at).all()
        print(f"\n--- 结果：{len(rows)} 条通知 ---")
        for n in rows:
            subj = n.subject.name if n.subject else "-"
            tags = []
            if n.merged_group:
                tags.append("合并组")
            if n.modified:
                tags.append("已修改")
            if n.pinned:
                tags.append("置顶")
            tag = ("·" + "/".join(tags)) if tags else ""
            print(
                f"#{n.id} [{n.category}｜{subj}] 事件={n.event_key}{tag}\n"
                f"    原文：{n.original_text}\n"
                f"    摘要：{n.summary}"
            )


def main() -> None:
    config.load()
    init_db()
    seed_identities()
    base = datetime(2026, 11, 22, 1, 0, tzinfo=timezone.utc)
    only = sys.argv[1].upper() if len(sys.argv) > 1 else ""
    try:
        for title, msgs in SCENARIOS:
            if only and not title.upper().startswith(only):
                continue
            run_scenario(title, msgs, base)
            base += timedelta(hours=2)
    finally:
        shutil.rmtree(data_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
