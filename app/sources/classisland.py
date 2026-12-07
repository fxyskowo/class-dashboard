"""ClassIsland 课表接入：课堂专注模式 + 下课提醒（改由插件拉取）。

数据来源（两条路径）：
  1. 读 ClassIsland 档案文件（data/Profiles/<SelectedProfile>），解析时间表 / 课表 / 科目，
     用本机时钟算出「当前时间点」与「当前课程」，供专注模式使用。
  2. ClassIsland 插件每 5 秒 POST /api/classisland/state 推实时状态（优先于读档案）。

下课提醒：插件下课时 GET /api/classisland/pull，看板返回「上次获取以来」所有未确认通知，
由 ClassIsland 原生通知显示；GET /api/classisland/unread 供插件角标组件轮询。

档案结构（ClassIsland 2.1.x 实测）：
  TimeLayouts[guid].Layouts[] : {StartTime, EndTime ("HH:MM:SS"), TimeType, DefaultClassId}
                                TimeType 0=上课、1=课间、2=分割线
  ClassPlans[guid]            : {TimeLayoutId, TimeRule:{WeekDay, WeekCountDiv, WeekCountDivTotal},
                                 Classes:[{SubjectId,...}], AssociatedGroup, IsEnabled}
                                Classes[] 按顺序对应 TimeLayout 里 TimeType==0 的上课点
  Subjects[guid]              : {Name, Initial, TeacherName}
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from ..config import get_classisland_settings, sender_display_name, set_classisland_settings
from ..db.database import SessionLocal
from ..db.models import Notice, QqMessage, Subject
from ..processing.files import IMAGE_EXT

log = logging.getLogger("classisland")

# 常见 ClassIsland 数据目录候选（均需含 Profiles/ 子目录）
_CANDIDATE_DATA_DIRS = [
    Path(r"D:\ClassIsland_app_windows_x64_selfContained_folder\data"),
    Path(r"D:\ClassIsland\data"),
    Path(r"D:\ClassIsland"),
]


def _env_data_dir() -> Path | None:
    la = os.environ.get("LOCALAPPDATA")
    if not la:
        return None
    return Path(la) / "ClassIsland"


def _to_seconds(value: Any) -> int | None:
    """'HH:MM:SS' 或 'HH:MM' → 当日秒数；无法解析返回 None。"""
    if not isinstance(value, str):
        return None
    m = re.match(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$", value)
    if not m:
        return None
    h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    return h * 3600 + mi * 60 + s


# 课程名里出现这些字样，说明是副科/周测/自习等无法对应学科教师的时段，不开启专注。
_NON_FOCUS_MARKERS = ("周测", "自习", "选修", "社团", "班会", "早读")

# 专注学科别名：课程名里的学科 → 按哪个学科专注（文科化学按化学老师通知）。
_DEFAULT_SUBJECT_ALIASES: dict[str, str] = {"文科化学": "化学"}

# 静音相关默认值（可在设置中修改）
_DEFAULT_NOON_MARKERS = ["午休"]
_DEFAULT_MUTE_AUTO_REPLY = "当前处于上课状态，qq已静音，如需立即提醒，请发送“立即通知”"
_DEFAULT_MUTE_TRIGGER = "立即通知"
_DEFAULT_RING_REPLY = "已响铃提醒"
_RING_TTL_SECONDS = 900  # 立即通知请求 15 分钟内有效


def _is_image(att) -> bool:
    """附件是否为图片（优先 mime，其次扩展名），与 API 层判定一致。"""
    if att.mime and att.mime.startswith("image/"):
        return True
    ext = (att.file_type or "").lower().lstrip(".")
    return f".{ext}" in IMAGE_EXT


class ClassIslandSource:
    def __init__(self) -> None:
        self._cache: dict | None = None
        self._cache_mtime: float | None = None
        self._cache_path: Path | None = None
        self._override_key: str | None = None  # 手动关闭专注：作用的时间点标识
        # ClassIsland 插件推送的实时状态（优先于读档案；超过 TTL 视为失效）
        self._pushed: dict | None = None
        self._pushed_at: float = 0.0
        self._academic_cache: set[str] | None = None
        # 专注模式切换 QQ 在线状态：记录已成功同步的专注状态，失败时下次轮询重试
        self._focus_active: bool | None = None
        self._dnd_retry_at: float = 0.0
        # 「立即通知」待插件拉取的响铃请求；插件轮询 /api/classisland/ring 消费
        self._pending_ring: dict | None = None
        # 响铃事件序号：前端每 2 秒轮询 /api/status，发现变大就播放提示音
        self._ring_seq: int = 0
        # 当天课表（插件推送）：供远程「临时调课」选择；以及待插件执行的调课指令
        self._classes: list[dict] = []
        self._classes_at: float = 0.0
        # 完整学科名列表（插件推送）：供远程「临时调课」选学科
        self._subjects: list[str] = []
        self._swap_cmd: dict | None = None
        # 演示锁：到点前忽略插件真实推送，用注入状态跑「上课→下课」演示
        self._hold_until: float = 0.0
        # 手动专注：不看课表强制静音（测试 / 临时使用），手动关闭前一直有效
        self._manual_focus: bool = False

    @property
    def ring_seq(self) -> int:
        """响铃事件序号，前端轮询 /api/status 检测新响铃。"""
        return self._ring_seq

    # ---------- 配置 ----------
    def _cfg(self) -> dict:
        return get_classisland_settings()

    def enabled(self) -> bool:
        """显式配置优先；未配置时，若找到档案文件则自动启用。"""
        v = self._cfg().get("enabled")
        if v is None:
            return self._profile_path() is not None
        return bool(v)

    def _hard_disabled(self) -> bool:
        """用户显式关闭。插件推送与档案解析都受此约束。"""
        return self._cfg().get("enabled") is False

    def _push_fresh(self) -> bool:
        return self._pushed is not None and (time.time() - self._pushed_at) < 120

    def _data_dir(self) -> Path | None:
        d = (self._cfg().get("data_dir") or "").strip()
        if d:
            p = Path(d)
            return p if p.is_dir() else None
        for cand in _CANDIDATE_DATA_DIRS:
            if cand.is_dir() and (cand / "Profiles").is_dir():
                return cand
        env = _env_data_dir()
        if env and env.is_dir() and (env / "Profiles").is_dir():
            return env
        return None

    def _profile_path(self) -> Path | None:
        d = self._data_dir()
        if d is None:
            return None
        name = (self._cfg().get("profile") or "").strip()
        if not name:
            try:
                sj = json.loads((d / "Settings.json").read_text(encoding="utf-8-sig"))
                name = (sj.get("SelectedProfile") or "").strip()
            except (OSError, json.JSONDecodeError):
                name = ""
        name = name or "Default.json"
        p = d / "Profiles" / name
        return p if p.is_file() else None

    def settings(self) -> dict:
        d = self._cfg()
        return {
            "enabled": self.enabled(),
            "data_dir": str(self._data_dir() or ""),
            "profile": d.get("profile") or "Default.json",
            "focus_enabled": bool(d.get("focus_enabled", True)),
            "focus_qq_dnd": bool(d.get("focus_qq_dnd", True)),
            "focus_subject_aliases": dict(d.get("focus_subject_aliases") or _DEFAULT_SUBJECT_ALIASES),
            "noon_break_markers": list(d.get("noon_break_markers") or _DEFAULT_NOON_MARKERS),
            "mute_auto_reply_text": (d.get("mute_auto_reply_text") or _DEFAULT_MUTE_AUTO_REPLY),
            "mute_trigger_text": (d.get("mute_trigger_text") or _DEFAULT_MUTE_TRIGGER),
            "ring_reply_text": (d.get("ring_reply_text") or _DEFAULT_RING_REPLY),
            "ring_sound_path": (d.get("ring_sound_path") or ""),
        }

    def update_settings(self, patch: dict) -> dict:
        d = dict(self._cfg())
        for k in (
            "enabled", "data_dir", "profile", "focus_enabled", "focus_qq_dnd",
            "focus_subject_aliases", "noon_break_markers", "mute_auto_reply_text",
            "mute_trigger_text", "ring_reply_text", "ring_sound_path",
        ):
            if k in patch:
                d[k] = patch[k]
        if "data_dir" in patch or "profile" in patch:
            self._cache = None
            self._cache_mtime = None
            self._cache_path = None
        set_classisland_settings(d)
        return self.settings()

    def _noon_markers(self) -> list[str]:
        raw = self._cfg().get("noon_break_markers")
        if isinstance(raw, list) and raw:
            markers = [str(m).strip() for m in raw if str(m).strip()]
            if markers:
                return markers
        return _DEFAULT_NOON_MARKERS

    def _is_noon_break(self, break_name: str | None) -> bool:
        if not break_name:
            return False
        return any(m in break_name for m in self._noon_markers())

    def _academic_subjects(self) -> set[str]:
        """看板已配置的学科名（去掉「其他」），作为专注可接受的学科集合。"""
        if self._academic_cache is not None:
            return self._academic_cache
        names: set[str] = set()
        try:
            with SessionLocal() as session:
                for s in session.scalars(select(Subject)).all():
                    if s.name and s.name != "其他":
                        names.add(s.name)
        except Exception:
            names = set()
        if not names:
            # DB 异常时回退到默认学科，避免专注永远失效。
            names = {"语文", "数学", "英语", "物理", "化学", "生物", "政治", "历史", "地理"}
        self._academic_cache = names
        return names

    def _focus_subjects(self, subject_name: str | None) -> list[str]:
        """当前课程的「可专注学科」：读取课程名里出现的所有已配置学科名。

        拼班课程名含两个学科与无关标识（'物理/历史（合班）3班'、'语文数学A1'）时，
        逐个学科名做子串匹配即可全部识别；副科/周测/自习等返回空。
        别名映射（文科化学 → 化学）在匹配后规范化，去重保序。
        """
        if not subject_name:
            return []
        name = subject_name.strip()
        if any(m in name for m in _NON_FOCUS_MARKERS):
            return []
        academic = self._academic_subjects()
        aliases = self._cfg().get("focus_subject_aliases", _DEFAULT_SUBJECT_ALIASES) or {}
        matched = [s for s in academic if s in name]
        if not matched and name in aliases:
            matched = [name]  # 课程名整体即别名键（学科未单独配置时兜底）
        matched.sort(key=lambda s: name.find(s))  # 按在课程名中出现顺序
        result: list[str] = []
        seen: set[str] = set()
        for s in matched:
            s = str(aliases.get(s, s) or "").strip()
            if s and s not in seen:
                seen.add(s)
                result.append(s)
        return result

    # ---------- 档案解析 ----------
    def _load_profile(self) -> dict | None:
        path = self._profile_path()
        if path is None:
            return None
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        if self._cache is not None and self._cache_mtime == mtime and self._cache_path == path:
            return self._cache
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            log.exception("读取 ClassIsland 档案失败")
            return None
        self._cache = self._normalize(raw, path)
        self._cache_mtime = mtime
        self._cache_path = path
        return self._cache

    def _normalize(self, raw: dict, path: Path) -> dict:
        subjects: dict[str, dict] = {}
        for gid, s in (raw.get("Subjects") or {}).items():
            if isinstance(s, dict):
                subjects[str(gid)] = {
                    "name": (s.get("Name") or "").strip(),
                    "teacher": (s.get("TeacherName") or "").strip(),
                }

        time_layouts: dict[str, list[dict]] = {}
        for gid, tl in (raw.get("TimeLayouts") or {}).items():
            if not isinstance(tl, dict):
                continue
            items: list[dict] = []
            for it in (tl.get("Layouts") or []):
                if not isinstance(it, dict):
                    continue
                start = _to_seconds(it.get("StartTime"))
                end = _to_seconds(it.get("EndTime"))
                if start is None or end is None:
                    continue
                items.append({
                    "start": start,
                    "end": end,
                    "type": int(it.get("TimeType") or 0),
                    "break_name": (it.get("BreakName") or "").strip(),
                })
            time_layouts[str(gid)] = items

        class_plans: list[dict] = []
        for gid, cp in (raw.get("ClassPlans") or {}).items():
            if not isinstance(cp, dict):
                continue
            tr = cp.get("TimeRule") or {}
            classes: list[str] = []
            for ci in (cp.get("Classes") or []):
                classes.append(str(ci.get("SubjectId") or "") if isinstance(ci, dict) else "")
            class_plans.append({
                "id": str(gid),
                "layout": str(cp.get("TimeLayoutId") or ""),
                "weekday": int(tr.get("WeekDay") or 0),
                "div": int(tr.get("WeekCountDiv") or 0),
                "div_total": int(tr.get("WeekCountDivTotal") or 0),
                "classes": classes,
                "group": str(cp.get("AssociatedGroup") or ""),
                "enabled": cp.get("IsEnabled", True) is not False,
            })

        # 单双周基准：data/Settings.json 的 SingleWeekStartTime
        single_week_start = None
        try:
            sj = json.loads((path.parent.parent / "Settings.json").read_text(encoding="utf-8-sig"))
            sw = sj.get("SingleWeekStartTime")
            if sw:
                single_week_start = datetime.fromisoformat(sw)
        except (OSError, ValueError, json.JSONDecodeError):
            pass

        return {
            "subjects": subjects,
            "time_layouts": time_layouts,
            "class_plans": class_plans,
            "selected_group": str(raw.get("SelectedClassPlanGroupId") or ""),
            "temp_plan": raw.get("TempClassPlanId"),
            "overlay_plan": raw.get("OverlayClassPlanId"),
            "ordered": raw.get("OrderedSchedules") or {},
            "single_week_start": single_week_start,
        }

    # ---------- 课表解析 ----------
    def _ordered_id(self, ordered: Any, date) -> str | None:
        if not isinstance(ordered, dict):
            return None
        for key in (date.isoformat(), date.strftime("%Y%m%d")):
            v = ordered.get(key)
            if isinstance(v, str) and v:
                return v
            if isinstance(v, dict):
                for k in ("ClassPlanId", "ClassPlanID", "Id", "ClassPlan"):
                    if v.get(k):
                        return str(v[k])
        return None

    def _parity_ok(self, plan: dict, single_week_start: datetime | None, now: datetime) -> bool:
        total = plan.get("div_total") or 0
        if total <= 1 or single_week_start is None:
            return True
        try:
            weeks = (now.date() - single_week_start.date()).days // 7
            return (weeks % total) == (plan.get("div") or 0)
        except (TypeError, ValueError):
            return True

    def _resolve_plan(self, prof: dict, now: datetime, weekday: int) -> dict | None:
        plans = {p["id"]: p for p in prof["class_plans"]}
        # 1. 指定日期覆盖
        oid = self._ordered_id(prof.get("ordered"), now.date())
        if oid and oid in plans:
            return plans[oid]
        # 2. 临时课表 / 覆盖层
        for key in ("temp_plan", "overlay_plan"):
            pid = prof.get(key)
            if pid and str(pid) in plans:
                return plans[str(pid)]
        # 3. 按星期 + 课表群 + 单双周
        selected = prof.get("selected_group") or ""
        cands: list[dict] = []
        for p in prof["class_plans"]:
            if not p["enabled"]:
                continue
            if p["weekday"] and p["weekday"] != weekday:
                continue
            if p["group"] and selected and p["group"] not in (
                selected, "00000000-0000-0000-0000-000000000000"
            ):
                continue
            cands.append(p)
        if not cands:
            return None
        for p in cands:
            if self._parity_ok(p, prof.get("single_week_start"), now):
                return p
        return cands[0]

    # ---------- 当前状态 ----------
    def current_state(self) -> dict:
        st: dict[str, Any] = {
            "enabled": self.enabled(),
            "on_class": False,
            "time_type": None,
            "subject_name": None,
            "teacher_name": None,
            "allowed_subjects": [],
            "time_point_start": None,
            "time_point_end": None,
            "time_point_key": None,
            "break_name": None,
            "is_noon_break": False,
            "source": "none",
        }
        if self._hard_disabled():
            st["enabled"] = False
            return st
        # 插件实时推送优先（ClassIsland 内部状态比档案解析更准，含临时课表/调课）
        if self._push_fresh():
            st = dict(self._pushed or {})
            st["enabled"] = True
            st["source"] = "plugin"
            return st
        if not st["enabled"]:
            return st
        prof = self._load_profile()
        if not prof:
            return st
        st["source"] = "file"
        now = datetime.now()
        plan = self._resolve_plan(prof, now, now.isoweekday())
        if not plan:
            return st
        layout = prof["time_layouts"].get(plan["layout"])
        if not layout:
            return st

        now_s = now.hour * 3600 + now.minute * 60 + now.second
        current = None
        for item in layout:
            if item["end"] <= item["start"]:
                continue  # 零时长分割线，跳过
            if item["start"] <= now_s < item["end"]:
                current = item
                break
        if current is None:
            return st

        st["time_type"] = current["type"]
        st["time_point_start"] = current["start"]
        st["time_point_end"] = current["end"]
        st["time_point_key"] = f"{now.date().isoformat()}:{current['start']}"
        st["break_name"] = current.get("break_name") or None
        st["is_noon_break"] = current["type"] == 1 and self._is_noon_break(st["break_name"])
        if current["type"] != 0:
            return st

        # 当前上课点在 TimeType==0 序列中的序号 → 课表对应科目
        idx = 0
        for item in layout:
            if item["type"] != 0:
                continue
            if item is current:
                break
            idx += 1
        subject_id = plan["classes"][idx] if 0 <= idx < len(plan["classes"]) else None
        subj = prof["subjects"].get(subject_id) if subject_id else None

        st["on_class"] = True  # 上课点（即使未配置科目）
        if subj and subj["name"]:
            st["subject_name"] = subj["name"]
            st["teacher_name"] = subj["teacher"] or None
            st["allowed_subjects"] = self._focus_subjects(subj["name"])
        return st

    def _mute_active(self, st: dict, cfg: dict) -> bool:
        """静音生效：手动专注强制开启；否则上课（所有课程）或午休，且总开关开启、本节未手动关闭。

        不再依赖 allowed_subjects（看板已不做展示过滤）。
        """
        if self._manual_focus:
            return True
        key = st.get("time_point_key")
        overridden = bool(key) and self._override_key == key
        return bool(
            (st.get("on_class") or st.get("is_noon_break"))
            and bool(cfg.get("focus_enabled", True))
            and not overridden
        )

    def status(self) -> dict:
        st = self.current_state()
        cfg = self._cfg()
        focus_enabled = bool(cfg.get("focus_enabled", True))
        key = st.get("time_point_key")
        overridden = bool(key) and self._override_key == key
        mute_active = self._mute_active(st, cfg)
        st.update({
            "focus_enabled": focus_enabled,
            "focus_overridden": overridden,
            "manual_focus": self._manual_focus,
            # focus_active 保留为兼容旧字段，语义现为「静音生效」
            "focus_active": mute_active,
            "mute_active": mute_active,
        })
        self._sync_qq_dnd(mute_active)
        return st

    def mute_state(self) -> dict:
        """只读静音状态（供 QQ 线程判断自动回复，不触发 QQ 状态同步）。"""
        try:
            st = self.current_state()
        except Exception:  # noqa: BLE001
            log.exception("读取课表状态失败")
            return {"mute_active": False, "time_point_key": None,
                    "time_point_start": None, "break_name": None}
        cfg = self._cfg()
        return {
            "mute_active": self._mute_active(st, cfg),
            "manual_focus": self._manual_focus,
            "time_point_key": st.get("time_point_key"),
            "time_point_start": st.get("time_point_start"),
            "break_name": st.get("break_name"),
            "allowed_subjects": st.get("allowed_subjects") or [],
        }

    def _sync_qq_dnd(self, focus_active: bool) -> None:
        """静音状态变化时同步 QQ 在线状态：开启切「请勿打扰」静音，结束恢复在线。

        只有切换成功才记住状态；失败（QQ 未连上、LLOneBot 未响应）留待下次轮询重试，
        每 30 秒最多重试一次。静音即代表切 DND，不再单独提供开关。
        """
        if focus_active == self._focus_active:
            return
        if self._focus_active is None and not focus_active:
            # 启动时本来就不在静音：不主动改 QQ 状态，避免覆盖用户手动设置
            self._focus_active = False
            return
        from ..sources.qq import qq_source

        if not qq_source.enabled:
            self._focus_active = focus_active
            return
        now = time.monotonic()
        if now - self._dnd_retry_at < 30:
            return
        if qq_source.set_online_status("dnd" if focus_active else "online"):
            self._focus_active = focus_active
            self._dnd_retry_at = 0.0
            log.info("专注模式%s：QQ 已切至%s", "开启" if focus_active else "结束",
                     "请勿打扰" if focus_active else "在线")
        else:
            self._dnd_retry_at = now
            log.warning("专注模式%s：QQ 状态切换失败，30 秒后重试",
                        "开启" if focus_active else "结束")

    def set_focus_override(self) -> dict:
        """关闭本节课专注（下一时间点自动恢复）。"""
        st = self.current_state()
        self._override_key = st.get("time_point_key")
        log.info("本节课关闭专注：%s", self._override_key)
        return self.status()

    def set_manual_focus(self, enabled: bool) -> dict:
        """手动开启/退出专注：不看课表强制静音，供测试或临时使用。"""
        self._manual_focus = bool(enabled)
        if self._manual_focus:
            self._override_key = None  # 手动开启优先于「本节课关闭」
        log.info("手动专注：%s", "开启" if self._manual_focus else "关闭")
        return self.status()

    # ---------- 插件拉取（提醒改拉取） ----------
    @staticmethod
    def _notice_item(n: Notice) -> dict:
        """通知 → 插件提醒条（分类/学科/发送人/正文/附件名）。"""
        att_names = [
            a.file_name for a in n.attachments if a.file_name and not _is_image(a)
        ]
        text = (n.original_text or n.summary or n.title or "").strip()
        # 仅附件通知：无正文，正文回退成文件名；附件列表里不再重复一次该文件名
        if text and not (n.original_text or n.summary):
            att_names = [a for a in att_names if a != text]
        return {
            "id": n.id,
            "category": (n.category or "").strip(),
            "subject": (n.subject.name if n.subject else "").strip(),
            "sender": (sender_display_name(n.sender_id) or n.sender_name or "").strip(),
            "text": text,
            "attachments": att_names,
        }

    def pull(self) -> dict:
        """插件「获取申请」：返回当前所有未确认通知（不做增量、不记游标）。"""
        now = datetime.now(timezone.utc)
        with SessionLocal() as session:
            stmt = (
                select(Notice)
                .options(selectinload(Notice.attachments), selectinload(Notice.subject))
                .where(Notice.read_state == "unread")
            )
            rows = session.scalars(stmt.order_by(Notice.received_at.desc())).all()
            items = [self._notice_item(n) for n in rows]

        log.info("插件拉取：%d 条未确认通知", len(items))
        return {"items": items, "at": now.isoformat()}

    # ---------- 立即通知（响铃） ----------
    def _local_to_utc_naive(self, dt: datetime) -> datetime:
        """本地 naive 时间 → UTC naive（数据库 received_at 以 UTC naive 存储）。"""
        if dt.tzinfo is None:
            dt = dt.astimezone()  # 视为本机时区
        return dt.astimezone(timezone.utc).replace(tzinfo=None)

    def trigger_ring(self, sender_id: str, group_id: int | None, message_id=None) -> dict:
        """发送「立即通知」：推送该发送者此前所有未确认通知、置响铃、QQ 回复已响铃。"""
        # 触发消息本身所属通知：不算「此前未确认」，排除
        trigger_notice_id: int | None = None
        if message_id is not None:
            with SessionLocal() as session:
                trigger_notice_id = session.scalar(
                    select(QqMessage.notice_id)
                    .where(QqMessage.message_id == str(message_id))
                    .order_by(QqMessage.id.desc())
                    .limit(1)
                )

        with SessionLocal() as session:
            stmt = (
                select(Notice)
                .options(selectinload(Notice.attachments), selectinload(Notice.subject))
                .where(
                    Notice.source == "qq",
                    Notice.read_state == "unread",
                )
            )
            # 群通知按 group_id 归属（sender_id 为空），私聊按 sender_id
            if group_id is not None:
                stmt = stmt.where(Notice.group_id == int(group_id))
            else:
                stmt = stmt.where(Notice.sender_id == str(sender_id))
            if trigger_notice_id is not None:
                stmt = stmt.where(Notice.id != trigger_notice_id)
            rows = session.scalars(stmt.order_by(Notice.received_at.asc())).all()
            items = [self._notice_item(n) for n in rows]

        cfg = self._cfg()
        ring_id = uuid.uuid4().hex
        self._pending_ring = {
            "ring_id": ring_id,
            "items": items,
            "acked": False,
            "at": time.time(),
        }
        self._ring_seq += 1
        log.info("立即通知：%s 触发，推送此前未确认 %d 条", sender_id, len(items))
        try:
            from ..sources.qq import qq_source

            qq_source.send_text(
                str(sender_id), group_id,
                (cfg.get("ring_reply_text") or _DEFAULT_RING_REPLY),
                quote_message_id=message_id,
                at_user_id=str(sender_id) if group_id is not None else None,
            )
        except Exception:  # noqa: BLE001
            log.exception("立即通知：QQ 回复失败")
        # 响铃由看板前端播放（/api/status 的 ring_seq 变化触发），避免 winsound
        # 与 WebView2 双路重复出声
        return {"ok": True, "count": len(items), "ring_id": ring_id}

    def show_notices(self, notice_ids: list[int] | None = None) -> dict:
        """演示/手动：把指定（默认全部未确认）通知排进响铃队列，由插件立即展示。"""
        with SessionLocal() as session:
            stmt = (
                select(Notice)
                .options(selectinload(Notice.attachments), selectinload(Notice.subject))
                .where(Notice.read_state == "unread")
                .order_by(Notice.received_at.desc())
            )
            if notice_ids:
                stmt = stmt.where(Notice.id.in_(notice_ids))
            rows = session.scalars(stmt).all()
            items = [self._notice_item(n) for n in rows]
        ring_id = uuid.uuid4().hex
        self._pending_ring = {
            "ring_id": ring_id,
            "items": items,
            "acked": False,
            "at": time.time(),
        }
        return {"ok": True, "count": len(items), "ring_id": ring_id}

    def ring_pending(self) -> dict:
        """插件轮询：是否有待显示的响铃请求（15 分钟内有效）。"""
        p = self._pending_ring
        if not p or p.get("acked"):
            return {"has_ring": False, "items": [], "ring_id": None}
        if time.time() - p.get("at", 0) > _RING_TTL_SECONDS:
            self._pending_ring = None
            return {"has_ring": False, "items": [], "ring_id": None}
        return {"has_ring": True, "items": p["items"], "ring_id": p["ring_id"]}

    def ring_ack(self, ring_id: str | None = None) -> dict:
        """插件确认已显示，清除响铃请求。"""
        p = self._pending_ring
        if not p:
            return {"ok": True}
        if ring_id and ring_id != p.get("ring_id"):
            return {"ok": False, "error": "ring_id 不匹配"}
        p["acked"] = True
        return {"ok": True}

    # ---------- 远程换课 / 临时调课 ----------
    def classes_today(self) -> dict:
        """当天课表（插件推送的最新一份），供远程选择要操作的课节。"""
        fresh = self._classes if time.time() - self._classes_at < 3600 else []
        return {
            "classes": list(fresh),
            "stale": not bool(fresh),
            "at": self._classes_at or None,
        }

    def subject_names(self) -> list[str]:
        """完整学科名列表（插件推送的 Profile.Subjects），供远程「临时调课」选学科。"""
        return list(self._subjects)

    def _queue_cmd(self, cmd: dict) -> dict:
        """记录一条待插件执行的换课/调课指令。"""
        self._swap_cmd = {**cmd, "swap_id": uuid.uuid4().hex, "at": time.time(), "result": None}
        return {"ok": True, "swap_id": self._swap_cmd["swap_id"]}

    def queue_swap(self, i: int, j: int) -> dict:
        """远程换课：把第 i 节与第 j 节互换（插件 Tick 轮询消费）。"""
        classes = self.classes_today()["classes"]
        if not classes:
            return {"ok": False, "error": "课表未就绪：ClassIsland 插件未推送今天的课程"}
        indexes = {c["index"] for c in classes}
        if i == j:
            return {"ok": False, "error": "不能与自身互换"}
        if i not in indexes or j not in indexes:
            return {"ok": False, "error": "节次超出当天课程范围"}
        log.info("远程换课请求：第 %d 节 ↔ 第 %d 节", i + 1, j + 1)
        return self._queue_cmd({"type": "swap", "i": i, "j": j})

    def queue_set_subject(self, i: int, subject_name: str) -> dict:
        """远程临时调课：把第 i 节临时改为指定学科（插件 Tick 轮询消费）。"""
        classes = self.classes_today()["classes"]
        if not classes:
            return {"ok": False, "error": "课表未就绪：ClassIsland 插件未推送今天的课程"}
        indexes = {c["index"] for c in classes}
        if i not in indexes:
            return {"ok": False, "error": "节次超出当天课程范围"}
        subject_name = (subject_name or "").strip()
        if not subject_name:
            return {"ok": False, "error": "未指定学科"}
        log.info("临时调课请求：第 %d 节 → %s", i + 1, subject_name)
        return self._queue_cmd({"type": "set_subject", "i": i, "subject": subject_name})

    def swap_pending(self) -> dict:
        """插件轮询：是否有待执行的换课/调课指令（5 分钟内有效）。"""
        c = self._swap_cmd
        if not c:
            return {"has_swap": False}
        if c.get("result") is not None:
            return {"has_swap": False, "result": c["result"]}
        if time.time() - c.get("at", 0) > 300:
            self._swap_cmd = None
            return {"has_swap": False}
        out = {"has_swap": True, "swap_id": c["swap_id"], "type": c["type"], "i": c["i"]}
        if c["type"] == "swap":
            out["j"] = c["j"]
        else:
            out["subject"] = c["subject"]
        return out

    def swap_result(self) -> dict:
        """最近一次换课指令的执行结果（供远程端轮询）。"""
        c = self._swap_cmd
        if not c or c.get("result") is None:
            return {"done": False}
        return {"done": True, **c["result"]}

    def swap_ack(self, swap_id: str | None, ok: bool, message: str = "") -> dict:
        """插件回报换课执行结果。"""
        c = self._swap_cmd
        if not c or (swap_id and swap_id != c.get("swap_id")):
            return {"ok": False, "error": "swap_id 不匹配"}
        c["result"] = {"ok": ok, "message": message}
        log.info("远程换课执行结果：%s %s", ok, message)
        return {"ok": True}

    def unread_count(self) -> dict:
        """未确认通知数（供插件角标组件轮询）。"""
        with SessionLocal() as session:
            n = session.scalar(
                select(func.count()).select_from(Notice).where(Notice.read_state == "unread")
            )
        count = int(n or 0)
        return {"unread_count": count, "has_unread": count > 0}

    def ingest_state(self, payload: dict) -> dict:
        """接收 ClassIsland 插件推送的实时状态（POST /api/classisland/state）。

        插件每几秒心跳一次，带当前时间点、课程与上课状态；120 秒未更新视为失效，
        自动回落到读档案。专注模式的手动关闭按 time_point_key 绑定，语义不变。
        """
        def _int(v: Any) -> int | None:
            try:
                return int(v) if v is not None else None
            except (TypeError, ValueError):
                return None

        mins = payload.get("demo_hold_minutes")
        if isinstance(mins, (int, float)) and mins >= 0:
            self._hold_until = time.time() + float(mins) * 60 if mins > 0 else 0.0
        elif self._hold_until > time.time():
            # 演示锁定中：忽略插件真实推送，保留注入的演示状态
            return self.status()

        start = _int(payload.get("time_point_start"))
        end = _int(payload.get("time_point_end"))
        on_class = bool(payload.get("on_class"))
        subject = (payload.get("subject_name") or "").strip() or None
        if not on_class:
            subject = None  # 课间/分割线不携带课程
        allowed = payload.get("allowed_subjects")
        if not isinstance(allowed, list) or not allowed:
            allowed = self._focus_subjects(subject)
        key = str(payload.get("time_point_key") or "").strip()
        if not key and start:
            key = f"{datetime.now().date().isoformat()}:{start}"
        time_type = _int(payload.get("time_type"))
        break_name = (payload.get("break_name") or "").strip() or None

        state = {
            "enabled": True,
            "on_class": on_class,
            "time_type": time_type,
            "subject_name": subject,
            "teacher_name": ((payload.get("teacher_name") or "").strip() or None) if subject else None,
            "allowed_subjects": [str(s).strip() for s in allowed if str(s).strip()],
            "time_point_start": start,
            "time_point_end": end,
            "time_point_key": key or None,
            "break_name": break_name,
            "is_noon_break": time_type == 1 and self._is_noon_break(break_name),
            "plan_name": (payload.get("plan_name") or "").strip() or None,
            "source": "plugin",
        }
        self._pushed = state
        self._pushed_at = time.time()
        classes = payload.get("classes")
        if isinstance(classes, list):
            clean: list[dict] = []
            for c in classes:
                if not isinstance(c, dict):
                    continue
                try:
                    idx = int(c.get("index"))
                except (TypeError, ValueError):
                    continue
                clean.append({
                    "index": idx,
                    "subject": (c.get("subject") or "").strip(),
                    "teacher": (c.get("teacher") or "").strip(),
                    "start": _int(c.get("start")),
                    "end": _int(c.get("end")),
                })
            clean.sort(key=lambda x: x["index"])
            self._classes = clean
            self._classes_at = time.time()
        subjects = payload.get("subjects")
        if isinstance(subjects, list):
            self._subjects = [str(s).strip() for s in subjects if str(s).strip()]
        log.debug("收到插件状态推送：%s", state)
        return self.status()

classisland_source = ClassIslandSource()
