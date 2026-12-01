"""文本后处理：ASR 领域热词构建 + 近音纠错。

从旧的 `respeaker_fw/voice_assistant.py` 与 `llm_service.py` 提取，作为
Pipecat 流水线里 STT 之后、LLM 之前的一道清洗。保持纯函数、无 ROS/GUI 依赖，
方便单测。

三层纠错各管一段：
  1. 热词偏置（交给 ASR 自己做，见 qwen3_stt.build_hotwords）
  2. 拼音模糊纠错（pinyin_guard，管同音不同字的临场变体）
  3. 字面替换（literal_fix，管已知的高频错法）
"""

from __future__ import annotations

import re

TARGET_WORD = "夹爪"
# 「爪」在此读 zhao（jiazhao），不是 zhua
TARGET_PINYIN = "jiazhao"
# 只有句子里出现这些字时才做拼音纠错，避免把普通对话里的近音词误改
ACTION_CHARS = "开关张合握松抓夹爪手紧闭打拉推伸收"

try:
    from pypinyin import lazy_pinyin as _lazy_pinyin

    _HAS_PINYIN = True
except Exception:  # noqa: BLE001
    _HAS_PINYIN = False

# 已知高频错法（字面）。热词偏置生效后大部分不会出现，留作兜底。
LITERAL_FIXES = [
    (r"天志|天至|天治|天制|天芝", "天智"),
    (r"抬启|台起|抬其|太起", "抬起"),
    (r"扁扁头|点点图|点点投|点投|点透|垫垫头", "点头"),
    (r"摇投|要投|遥头|摇透", "摇头"),
    (r"夹爪|假爪|加爪|家装|家口|家抓|甲爪|夹找|假找|家长|家掌|夹掌|家帐", "夹爪"),
    (r"洗胳膊|细胳膊|西胳膊", "抬胳膊"),
    (r"其用|起用", "启用"),
    (r"住首|驻守", "住手"),
    (r"挺直|听止|亭止", "停止"),
    (r"必紧|壁紧|毕紧|臂紧", "闭紧"),
    (r"必合|壁合", "闭合"),
    (r"底牌|底盘儿", "底盘"),
]

# 固定领域词。实测只有「夹爪」需要热词偏置；把唤醒词也加进去会让
# Qwen3-ASR 出现“夹爪，天智”这类热词串词，反而降低识别稳定性。
DOMAIN_WORDS = ("夹爪",)


def looks_like_hotword_spam(text: str, hotwords: str) -> bool:
    """判断模型是否把热词列表复述成了正文。

    Qwen3-ASR 的热词在 prompt 里，个别音频下模型会开始照抄那份列表，
    输出成「归位，回零，彩虹，呼吸，环形…」这种样子。命中就丢空重来，
    不要把这份垃圾送进 LLM。
    """
    if not text or not hotwords:
        return False
    parts = [p.strip() for p in re.split(r"[，,、\s]+", text) if p.strip()]
    if len(parts) < 5:
        return False
    hw = set(hotwords.split())
    hits = sum(1 for p in parts if p in hw)
    return hits >= 4


def edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def build_hotwords(hotwords_json: str | None = None, max_words: int = 3) -> str:
    """拼出给 ASR 的热词串。

    **故意只放极少几个词**：实测把动作触发词也塞进热词后，Qwen3-ASR 会
    开始复述词表（热词 ≥5 个时极易触发），而除「夹爪」外的领域词本来
    识别就准。所以这里忽略 hotwords_json，只用固定的 DOMAIN_WORDS。
    """
    return " ".join(list(DOMAIN_WORDS)[:max_words])


def pinyin_guard(text: str, max_dist: int = 2) -> str:
    """把拼音接近「夹爪」的两字词纠正过来。不可用/不适用时原样返回。"""
    if not _HAS_PINYIN or not text or TARGET_WORD in text:
        return text
    if not any(ch in text for ch in ACTION_CHARS):
        return text
    chars = list(text)
    n = len(chars)
    i = 0
    while i < n - 1:
        seg = "".join(chars[i : i + 2])
        if all("一" <= c <= "鿿" for c in seg) and seg != TARGET_WORD:
            try:
                py = "".join(_lazy_pinyin(seg))
            except Exception:  # noqa: BLE001
                py = ""
            if py and edit_distance(py, TARGET_PINYIN) <= max_dist:
                chars[i : i + 2] = list(TARGET_WORD)
                i += 2
                continue
        i += 1
    return "".join(chars)


def literal_fix(text: str) -> str:
    if not text:
        return text
    out = text
    for pat, rep in LITERAL_FIXES:
        out = re.sub(pat, rep, out)
    return out


# 唤醒词的实测近音误识。只在“整句就是该词”或“该词后面紧跟分隔符”时
# 归一为天智，避免把“前置摄像头”这类正常词误改成唤醒词。
WAKE_ALIASES = ("前置", "签字", "钳制", "三日", "偏置")
WAKE_PINYIN = "tianzhi"


def _wake_pinyin_close(segment: str, max_dist: int = 1) -> bool:
    if not _HAS_PINYIN or not segment:
        return False
    if not all("一" <= char <= "鿿" for char in segment):
        return False
    try:
        pinyin = "".join(_lazy_pinyin(segment))
    except Exception:  # noqa: BLE001
        return False
    return bool(pinyin) and edit_distance(pinyin, WAKE_PINYIN) <= max_dist


def normalize_wake_alias(text: str) -> str:
    stripped = text.strip()
    for alias in WAKE_ALIASES:
        if stripped == alias:
            return "天智"
        match = re.match(rf"^{re.escape(alias)}([，,。.！!？?、:：;；\s]+)", stripped)
        if match:
            return "天智" + stripped[len(alias):]
    # Pinyin fallback for short wake attempts such as "偏置/前置" that are
    # not in the literal alias table. Do not touch a normal sentence like
    # "前置摄像头..." (no separator and too long).
    if len(stripped) <= 4 and _wake_pinyin_close(stripped):
        return "天智"
    prefix = re.match(r"^([一-鿿]{2,3})([，,。.！!？?、:：;；\s]+)(.*)$", stripped)
    if prefix and _wake_pinyin_close(prefix.group(1)):
        return "天智" + stripped[len(prefix.group(1)):]
    return text


def clean(text: str) -> str:
    """完整清洗链：唤醒近音归一 → 字面替换 → 拼音纠错。"""
    return pinyin_guard(literal_fix(normalize_wake_alias(text)))
