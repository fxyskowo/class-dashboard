"""AI 服务：DeepSeek（OpenAI 兼容）做摘要、学科分类、文件概括、关联重排。

- 严格 JSON 输出 + Pydantic 校验，非法枚举回退「其他/待确认」。
- 按「模型 + prompt 版本 + 内容哈希」做持久缓存，避免重复计费。
- 无 API Key 时返回 None（调用方降级到规则/原文）。
"""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from .. import secrets
from ..config import CATEGORIES, DATA_DIR, DEFAULT_SUBJECTS

SUBJECTS = [s["name"] for s in DEFAULT_SUBJECTS]
CATEGORY_LIST = list(CATEGORIES.keys())

# 受限学科：须原文明确写出才可判定，否则回退到对应普通学科。
# 文科化学仅当原文出现「文科化学」才标文科化学；一般化学通知仍标「化学」。
_SUBJECT_EXPLICIT_FALLBACK = {"文科化学": "化学"}

_CATEGORY_DESC = {
    "作业": "布置作业/练习/背诵任务",
    "情况反馈": "作业补交、重默、默写重默、作业完成情况反馈",
    "课件笔记": "课件/讲义/笔记/试卷资料",
    "喊人通知": "找某同学/课代表、临时找人",
    "班级公告": "校车/放假/活动/安排等班级通知（非学科）",
    "智慧校园通知": "学校/智慧校园平台发布的通知公告",
    "其他": "确实无法判断类别（先参考上文语境中同一发送者最近的类别）",
}

BASE_URL = "https://api.deepseek.com"
ASR_URL = f"{BASE_URL}/v1/tools/asr"
MODEL = "deepseek-v4-flash"
PROMPT_VERSION = "v15"  # v15: 已确认后补发的另一项作业另立事件；同学科两份作业分开

_cache_file = DATA_DIR / "ai_cache.json"
_cache: dict[str, Any] = {}
_lock = threading.Lock()


def _load_cache() -> None:
    global _cache
    try:
        if _cache_file.exists():
            _cache = json.loads(_cache_file.read_text(encoding="utf-8"))
    except Exception:
        _cache = {}


def _save_cache() -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _cache_file.write_text(json.dumps(_cache, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _cache_key(kind: str, content: str) -> str:
    raw = f"{MODEL}|{PROMPT_VERSION}|{kind}|{content}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cached(kind: str, content: str) -> Any | None:
    return _cache.get(_cache_key(kind, content))


def _set_cache(kind: str, content: str, value: Any) -> None:
    _cache[_cache_key(kind, content)] = value
    _save_cache()


def api_key() -> str | None:
    return secrets.get("deepseek_api_key")


def is_available() -> bool:
    return bool(api_key())


def transcribe_audio(data: bytes, filename: str = "voice.wav") -> dict[str, Any]:
    """DeepSeek ASR：整段上传 WAV/Ogg Opus，返回 {ok,text,duration_ms,error}。

    录音由手表端采集为 16kHz 单声道 16-bit PCM WAV；上限 8 MiB / 120 秒由调用方先拦。
    """
    key = api_key()
    if not key:
        return {"ok": False, "error": "未配置 DeepSeek API Key"}
    if not data:
        return {"ok": False, "error": "录音为空"}
    mime = "audio/ogg" if filename.lower().endswith((".ogg", ".opus")) else "audio/wav"
    try:
        import httpx  # 惰性导入

        resp = httpx.post(
            ASR_URL,
            files={"file": (filename, data, mime)},
            headers={"Authorization": f"Bearer {key}"},
            timeout=120,
            trust_env=False,  # 绕过系统代理，与聊天接口一致
        )
        if resp.status_code >= 400:
            try:
                detail = (resp.json().get("error") or {}).get("message") or resp.text
            except Exception:  # noqa: BLE001
                detail = resp.text
            return {"ok": False, "error": f"ASR HTTP {resp.status_code}: {str(detail)[:200]}"}
        result = resp.json()
        text = str(result.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "语音识别结果为空"}
        return {"ok": True, "text": text, "duration_ms": result.get("duration_ms")}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"语音识别失败：{e}"}


def _chat(messages: list[dict], tools: list[dict] | None = None) -> dict | None:
    """底层对话调用：返回完整 assistant 消息（可能带 tool_calls）。无 key 或失败返回 None。

    带 tools 时不设 response_format（DeepSeek 不支持 tools 与 JSON 模式同时使用），
    thinking 仍关闭，避免 thinking 模式下 temperature 失效。
    """
    key = api_key()
    if not key:
        return None
    payload = {
        "model": MODEL,
        "messages": messages,
        "temperature": 0.2,
        "thinking": {"type": "disabled"},
        "stream": False,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    else:
        payload["response_format"] = {"type": "json_object"}
    try:
        import httpx  # 惰性导入，避免缺失时影响应用启动

        resp = httpx.post(
            f"{BASE_URL}/chat/completions",
            json=payload,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            timeout=120 if tools else 60,
            trust_env=False,  # 绕过系统代理(Clash 会拦 api.deepseek.com)，国内 API 直连
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]
    except Exception:  # noqa: BLE001
        return None


def _call(messages: list[dict]) -> str | None:
    """只要文本内容（摘要/分类等 JSON 场景）。"""
    msg = _chat(messages)
    if not msg:
        return None
    return msg.get("content")


def _parse_json(text: str | None) -> dict:
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # 容错：截取第一个 { 到最后一个 }
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                return {}
        return {}


# ---------- 通知级 ----------

class NoticeAnalysis(BaseModel):
    text: str = ""
    summary: str = ""
    event: str = ""  # 事件键：学科+活动（如「语文默写」）；同事件多段必须归并
    section: str = ""  # 分段角色：优秀/合格/不合格/缺交/重默/作业/召唤/其他
    is_summon: bool = False  # 临时差事（课代表来拿、某某来一下）
    continues: bool = False  # 是否承接上一条同发送者消息（同一事件的补充/片段/回答）
    category: str = "其他"
    subject: str = "其他"
    subject_explicit: bool = True  # 学科是否在原文明确写出（旧缓存无此字段时按已写明处理）
    priority: str | None = None
    due_at: str | None = None
    confidence: float = 0.5


def _validate_notice(d: dict) -> NoticeAnalysis:
    cat = d.get("category", "其他")
    if cat == "作业情况反馈":  # 旧分类并入「情况反馈」
        cat = "情况反馈"
    if cat not in CATEGORY_LIST:
        cat = "其他"
    subj = d.get("subject")
    subj = subj if subj in SUBJECTS else "其他"
    # 受限学科须原文明确写出，否则回退到对应普通学科
    if subj in _SUBJECT_EXPLICIT_FALLBACK and subj not in str(d.get("text", "") or ""):
        subj = _SUBJECT_EXPLICIT_FALLBACK[subj]
    # 旧 prompt 没有 subject_explicit：按「写了明确学科」推断
    explicit = d.get("subject_explicit")
    if explicit is None:
        explicit = subj != "其他"
    priority = d.get("priority")
    if priority not in ("高", "中", "低"):
        priority = None
    return NoticeAnalysis(
        text=str(d.get("text", "")).strip(),
        summary=str(d.get("summary", "")).strip(),
        event=str(d.get("event", "") or "").strip(),
        section=str(d.get("section", "") or "").strip(),
        is_summon=bool(d.get("is_summon", False)),
        continues=bool(d.get("continues", False)),
        category=cat,
        subject=subj,
        subject_explicit=bool(explicit) and subj != "其他",
        priority=priority,
        due_at=d.get("due_at"),
        confidence=float(d.get("confidence", 0.5) or 0.5),
    )


def analyze_notice(text: str, ocr_text: str | None = None, context: str | None = None) -> NoticeAnalysis | None:
    """生成通知摘要/分类/学科。context 为同一发送者此前消息文本，用于补全语境。无 key 或失败返回 None。"""
    if not text.strip():
        return None
    content = text + ("\n[图片OCR]\n" + ocr_text if ocr_text else "")
    ctx = (context or "").strip()
    full = f"【本条通知】\n{content}\n\n【上文语境（仅用于理解指代，勿当作新通知）】\n{ctx}" if ctx else content
    cached = _cached("notice", full)
    if cached is not None:
        return _validate_notice(cached) if cached else None

    if not is_available():
        return None

    subjects = "、".join(SUBJECTS)
    cats = "、".join(CATEGORY_LIST)
    cats_hint = "；".join(f"{k}：{v}" for k, v in _CATEGORY_DESC.items())
    prompt = (
        "你是班主任的班级信息整理助手。请只对【本条通知】做概括与分类。"
        "【上文语境】是同一发送者之前发的消息，仅用于补全本条里省略的指代对象（例如上文在布置作业，本条「课代表来拿一下」应补全为「课代表来拿作业」）；"
        "摘要只能写【本条通知】本身，严禁把上文已说的作业/任务内容并进摘要。\n"
        "分类要点：\n"
        "1. 作业补交、重默、默写重默、作业完成情况反馈 → 「情况反馈」，不要归到「作业」。\n"
        "2. 「班级公告」不属于任何学科，subject 必须填「其他」。\n"
        "3. 确实无法判断类别时，先参考【上文语境】中同一发送者最近一条的类别；仍无法判断才填「其他」。\n"
        "概括要点：\n"
        "4. 涉及要求同学补交/重默的，必须完整传达名单、科目、作业内容与时间要求，不得省略或缩写名单，此时摘要可超过40字。\n"
        "5. 若原文本身无法概括出有效内容（纯寒暄、纯符号等），summary 填空字符串 \"\"，前端会直接展示原文。\n"
        "输出 JSON 对象（不要输出任何多余文字），字段如下：\n"
        '"summary": "一般不超过40字，只写本条要做的事/时间/地点/要求，去掉问候寒暄和礼貌用语；若本条是布置作业且附带对课代表的临时指令，省略该指令", '
        f'"category": "从[{cats}]中选一个（含义：{cats_hint}）", '
        f'"subject": "从[{subjects}]中选一个，无法判断填其他", '
        '"priority": "高/中/低，普通消息可null", '
        '"due_at": "截止时间，格式YYYY-MM-DD或YYYY-MM-DD HH:MM，没有则null", '
        '"confidence": 0到1的分类置信度}\n\n'
        f"{full[:4000]}"
    )
    raw = _call([{"role": "user", "content": prompt}])
    if raw is None:
        return None  # 调用失败不缓存，保持原文
    parsed = _parse_json(raw)
    result = _validate_notice(parsed) if parsed else NoticeAnalysis()
    _set_cache("notice", full, result.model_dump())
    return result


def analyze_notices(text: str, ocr_text: str | None = None, context: str | None = None) -> list[NoticeAnalysis] | None:
    """识别并拆分通知：一条消息含多个独立主题（复合通知）时拆成多条。

    每条带 text（该条通知的原文片段）；整条就是一条时返回单元素列表。
    无 key 或失败返回 None（调用方降级到原文展示）。
    """
    if not text.strip():
        return None
    content = text + ("\n[图片OCR]\n" + ocr_text if ocr_text else "")
    ctx = (context or "").strip()
    full = f"【本条消息】\n{content}\n\n【上文语境】\n{ctx}" if ctx else content
    cached = _cached("notice_multi", full)
    if cached is not None:
        return [NoticeAnalysis(**x) for x in cached] if cached else None

    if not is_available():
        return None

    subjects = "、".join(SUBJECTS)
    cats = "、".join(CATEGORY_LIST)
    cats_hint = "；".join(f"{k}：{v}" for k, v in _CATEGORY_DESC.items())
    prompt = (
        "你是班主任的班级信息整理助手。下面这条消息可能包含一条或多条独立的通知。拆分只看「事件」：每条一个 JSON 对象，放进数组输出。\n"
        "【上文语境】按时间顺序列出同一发送者此前的消息；以「（我方）」开头的是本账号发出的消息，只用于理解本条在回答/指代什么，不是老师的新通知。标注「已确认」表示该条我们已经回复收到。\n"
        "事件与续接要点：\n"
        "1. event 是稳定的话题键，写「对象+事项」（如「延迟晚自习座位表」「宿舍调整」「生物学案领取分发」「家长会地点」），不得用「召唤」「通知」「作业」「公告」「其他」等空泛词。同一话题在连续多条消息中必须逐字相同；上文已给出「事件：X」时，本条属于同一话题就逐字沿用 X。同一件事换执行人时不要把执行人写进 event（「小B来拿作业」「课代表来数了」都写「作业领取分发」）；只针对某个人的单独询问可写人名。同一上级事项的多个方面（时间、地点、携带物品、规定、注意事项）也必须沿用上文已给出的 event，不得为每个方面新建「…安排」「…规定」「…要求」键；例如上文「期中考试」后，考场、计算器、听力、带尺子各条都沿用「期中考试」。\n"
        "2. continues=true 仅当本条是紧接上一条同发送者消息的补充、续写、追问、回答或语义片段（如「接济一下」「都发掉」「还有」「同上」），离开上文无法独立成立。新话题即使类别/学科相同也必须 continues=false。特别地，上文同一发送者已布置过一项作业（尤其该条已标「已确认」）时，本条再布置内容或要求不同的另一项作业，属于新任务：必须新建不同 event、continues=false，不得沿用已确认的 event。\n"
        "3. 同一 event 的所有分段（优秀、合格、不合格、缺交、重默等名单）必须合并在一条里输出；同事件的多条结果 event 必须逐字相同，category 与 subject 也必须一致。event 只写学科+活动，不要包含优秀/合格/不合格/缺交/重默/名单等分段词。\n"
        "4. 事件不同才拆：语文默写、英语默写是两个 event；不同学科作业也各自一条。同一学科先后布置的两项不同作业（题目/提交要求不同）也是两个 event，event 要写出区分对象（如「数学练习册」与「数学试卷改错」），后一项不得沿用前一项的 event。同一事项的不同方面（时间、地点、携带物品）仍沿用同一个 event。\n"
        "5. 临时差事（课代表来办公室抱走、某某来一下、去拿/发东西）is_summon=true，同一条消息内单独一条「喊人通知」；但 event 仍填所属事项（如「生物学案领取分发」），不要填「召唤」。直接点名某同学（「小A你在干什么」「某某在吗」）也算 is_summon=true。反馈流程内的集体要求（不合格者中午来办公室重默）is_summon=false，留在情况反馈。但「生物：小D」「物理：小F」这类「学科+人名」名单是在列课代表/负责人，不是召唤，is_summon=false，category 按事项判断（作业任务用「作业」，其余用「班级公告」）。跨消息也一样：即使上文在说同一上级事项（如大扫除、运动会报名），本条若是临时差事，event 写差事本身（如「清洁用品领取」「报名表收取」），不要沿用上级事项键。\n"
        "6. 学科未在原文写明时 subject 填 null、subject_explicit=false，不得用「其他」冒充未知；明确写出才填学科并 subject_explicit=true。补充作业未写学科时，event 可按上文语境补全学科，但摘要不得并入上文内容。\n"
        "分类要点：\n"
        "7. 作业补交、重默、默写重默、默写/测验成绩反馈（优秀、合格、不合格名单）→ 「情况反馈」，不要归到「作业」。\n"
        "8. 「班级公告」不属于任何学科，subject 填 null。\n"
        "9. 确实无法判断类别时，先参考【上文语境】中同一发送者最近一条的类别；仍无法判断才填「其他」。\n"
        "概括要点：\n"
        "10. 涉及要求同学补交/重默的，必须完整传达名单、科目、作业内容与时间要求，不得省略或缩写名单，此时摘要可超过40字。\n"
        "11. 片段消息必须结合上文补全主语/宾语后再概括，不得只输出片段原词。例：「生物学案有多的给金老师」后接「接济一下」→「多余的生物学案分一些给金老师」。补全只用于理解，不得编造上文没有的对象。\n"
        "12. 若本条是在回答上文「（我方）」的问题，摘要必须点明问题主题并保留回答原意，例如「家长会地点：老师回复『爱去哪去哪』（未明确）」；不得只写回答原词，也不得把该回答并入无关事件。若老师只是反问/敷衍（「干嘛」「什么」「自己看」），摘要写「<问题主题>：老师未回答，反问『干嘛』」，不得留空；此条优先于第14条。若老师随后更正或改口（「开个玩笑」「更正」「说错了」），本条摘要只写最终结论并注明替换，如「家长会地点：在报告厅（此前为玩笑）」，不要再保留被否定的回答。\n"
        "13. 图片/文件消息：文字只有标题或一句话时，摘要保留「见图/见表」；不得臆造图中内容。\n"
        "14. 若某条原文本身无法概括出有效内容（纯寒暄、纯符号等），summary 填空字符串 \"\"，前端会直接展示原文。\n"
        '[{"text":"该条通知的原文片段（须保留原文信息，不得编造）",'
        '"summary":"一般不超过40字，只写本条要做的事/时间/地点/要求；片段消息按上文补全后概括",'
        '"event":"稳定话题键（对象+事项，如「语文默写」「生物学案领取分发」；不含优秀/合格/不合格/缺交/重默/名单等分段词，也不用「召唤」）；同一 event 的连续消息必须逐字相同",'
        '"section":"优秀/合格/不合格/缺交/重默/作业/召唤/其他",'
        '"is_summon":true或false（仅临时差事为 true）,'
        '"continues":true或false（是否承接上一条同发送者消息的同一事件）,'
        f'"category":"从[{cats}]中选一个（含义：{cats_hint}）",'
        f'"subject":"从[{subjects}]中选一个；原文未写明填 null",'
        '"subject_explicit":true或false,'
        '"priority":"高/中/低，普通消息可null","due_at":"截止时间YYYY-MM-DD或YYYY-MM-DD HH:MM，没有则null","confidence":0到1}]\n'
        "若整条消息就是一条通知，数组只含一个对象。输出 JSON 对象形如 {\"notices\":[...]}，不要输出任何多余文字。\n\n"
        f"{full[:4000]}"
    )
    raw = _call([{"role": "user", "content": prompt}])
    if raw is None:
        return None  # 调用失败不缓存
    parsed = _parse_json(raw)
    if isinstance(parsed, list):
        arr = parsed
    elif isinstance(parsed, dict):
        arr = parsed.get("notices")
        if not isinstance(arr, list):
            arr = [parsed]
    else:
        arr = []
    results = [_validate_notice(x) for x in arr if isinstance(x, dict)]
    results = [r for r in results if r.text or r.summary]
    if not results:
        return None
    _set_cache("notice_multi", full, [r.model_dump() for r in results])
    return results


# ---------- 文件级 ----------

class FileAnalysis(BaseModel):
    summary: str = ""
    subject: str = "其他"
    doc_type: str = "其他"
    is_answer: bool = False
    keywords: list[str] = []
    confidence: float = 0.5


def _validate_file(d: dict) -> FileAnalysis:
    subj = d.get("subject", "其他")
    if subj not in SUBJECTS:
        subj = "其他"
    return FileAnalysis(
        summary=str(d.get("summary", "")).strip(),
        subject=subj,
        doc_type=str(d.get("doc_type", "其他")).strip(),
        is_answer=bool(d.get("is_answer", False)),
        keywords=list(d.get("keywords", []) or []),
        confidence=float(d.get("confidence", 0.5) or 0.5),
    )


def analyze_file(filename: str, text: str) -> FileAnalysis | None:
    """基于文件名+上下文推测文件内容（不读全文）。无 key 或失败返回 None。"""
    if not filename.strip():
        return None
    context = (text or "").strip()
    content = f"文件名：{filename}\n相关上下文：{context[:2000]}" if context else f"文件名：{filename}"
    cached = _cached("file", content)
    if cached is not None:
        return _validate_file(cached) if cached else None

    if not is_available():
        return None

    subjects = "、".join(SUBJECTS)
    prompt = (
        "你是班主任的文件整理助手。请根据文件名和相关上下文推测这份文件的内容与用途（不要读取文件全文），"
        "输出一个 JSON 对象（不要输出任何多余文字）：\n"
        '{"summary": "30字以内概括这份文件是什么、干什么用", '
        f'"subject": "从[{subjects}]中选所属学科，无法判断填其他", '
        '"doc_type": "课件/讲义/试卷/作业/答案/通知/图片/其他", '
        '"is_answer": true或false（是否是某份作业的答案或解析）, '
        '"keywords": ["2-4个关键词"], '
        '"confidence": 0到1的置信度}\n\n'
        f"{content}"
    )
    raw = _call([{"role": "user", "content": prompt}])
    if raw is None:
        return None  # 调用失败不缓存
    parsed = _parse_json(raw)
    result = _validate_file(parsed) if parsed else FileAnalysis()
    _set_cache("file", content, result.model_dump())
    return result


# ---------- OCR 文本整理 ----------

def clean_ocr(text: str) -> str | None:
    """用 AI 整理 OCR 文本：合并断行、补齐标点、纠正明显错字。无 key 或失败返回 None。"""
    if not text.strip():
        return None
    cached = _cached("ocr_clean", text)
    if cached is not None:
        return cached if cached else None
    if not is_available():
        return None
    prompt = (
        "你是文字整理助手。请把下面的 OCR 识别文本整理得整齐易读："
        "合并被错误拆分的句子、去掉多余空格与空行、补齐明显缺失的标点、纠正明显错别字，"
        "但保持原文含义与顺序不变。直接输出整理后的纯文本，不要任何解释或前后缀。\n\n"
        f"{text[:4000]}"
    )
    raw = _call([{"role": "user", "content": prompt}])
    if raw is None:
        return None
    cleaned = raw.strip()
    _set_cache("ocr_clean", text, cleaned)
    return cleaned


# ---------- 关联重排 ----------

def search_notices(query: str, candidates: list[str]) -> list[int]:
    """按搜索词判断候选通知是否语义相关，返回相关候选索引（可空，最多 30 个）。

    用于近 7 天通知的模糊搜索：只返回真正相关的候选，无 key 或失败返回 []（调用方退化为关键词匹配）。
    搜索词随机，不写入 ai_cache.json，避免缓存膨胀。
    """
    q = (query or "").strip()
    n = len(candidates)
    if not q or n == 0 or not is_available():
        return []
    lines = "\n".join(f"{i}. {c[:200]}" for i, c in enumerate(candidates))
    prompt = (
        "下面是一组班级通知候选和用户的搜索词。请只挑出与搜索词**语义对应**的候选通知，"
        "输出 JSON（不要输出任何多余文字）：\n"
        '{"hits": [候选序号，按相关度从高到低，无关的绝不列出，最多20个]}\n\n'
        "判定规则（宁缺毋滥）：\n"
        "1. 必须是同一件事或同一类事项；仅同属班级通知、字面相似都不算相关。\n"
        "2. 搜索词含学科时，只保留该学科的内容，其他学科一律不列。"
        "例如搜索「英语作业」不得列出数学/语文作业。\n"
        "3. 搜索词含事项类型（作业/考试/报名/放假/喊人/补交等）时，只保留同类型事项。\n"
        "4. 候选开头的 [学科] 是判定依据；拿不准就不列。\n\n"
        f"搜索词：{q[:200]}\n\n候选通知：\n{lines}"
    )
    raw = _call([{"role": "user", "content": prompt}])
    parsed = _parse_json(raw)
    hits = parsed.get("hits")
    if not isinstance(hits, list):
        return []
    out: list[int] = []
    for x in hits:
        try:
            i = int(x)
        except (TypeError, ValueError):
            continue
        if 0 <= i < n and i not in out:
            out.append(i)
    return out[:30]


def rank_associations(notice_text: str, candidates: list[str]) -> list[int]:
    """给定通知文本与候选文件描述列表，返回按相关度排序的索引。

    无 key 或失败时返回原顺序。
    """
    n = len(candidates)
    if n <= 1 or not is_available():
        return list(range(n))
    lines = "\n".join(f"{i}. {c[:200]}" for i, c in enumerate(candidates))
    prompt = (
        "下面是班级里一条通知和几个候选文件。请判断哪些文件最可能与该通知相关，"
        "输出 JSON（不要输出任何多余文字）：\n"
        '{"rank": [文件序号，从最相关到最不相关]}\n\n'
        f"通知：{notice_text[:1500]}\n\n候选文件：\n{lines}"
    )
    raw = _call([{"role": "user", "content": prompt}])
    parsed = _parse_json(raw)
    rank = parsed.get("rank")
    if isinstance(rank, list):
        try:
            order = [int(x) for x in rank if isinstance(x, (int, str)) and str(x).isdigit()]
            order = [x for x in order if 0 <= x < n]
            rest = [i for i in range(n) if i not in order]
            return order + rest
        except Exception:
            pass
    return list(range(n))


_load_cache()
