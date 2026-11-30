#!/usr/bin/env python3
"""MRS 语音助手 v3：低延迟版（硬件VAD + 自动断句 + 危险确认 + 状态播报 + 免唤醒直达）

流程：
  KWS 监听「天智你好」（或紧急词）→ 预热大模型 → 喇叭说「我在」
    → 录一句话（硬件 VAD 自动断句）→ SenseVoice 识别
    → Qwen2.5 对话 → 危险操作二次确认 → 温柔女声播报
    → action != none 时写命令文件，由 MRS 控制台执行

v3 低延迟改动（相对 v2 的 3~4 秒「说完话→听见回答」）：
  1. TTS 双引擎：本地 MeloTTS(sherpa-onnx) 优先，合成 0.4s（vs edge-tts 1.8~3.0s）；
     edge-tts 音色更好，作为缓存命中/回退。用 --tts-engine 切换。
  2. 尾静音判定 0.75s → 0.4s（硬件 VAD 可靠，省 0.35s）
  3. 播完开麦沉降 0.35s → 0.2s
  4. 每轮打印各环节耗时，便于对比验证
  全部改动可用 --legacy 一键回退到 v2 行为。

用法：
  /usr/bin/python3 voice_assistant.py [--log /tmp/va.jsonl] [--no-wake]
  /usr/bin/python3 voice_assistant.py --tts-engine edge   # 只用 edge-tts（音色最好，最慢）
  /usr/bin/python3 voice_assistant.py --legacy            # 完全回退 v2
"""
import argparse, asyncio, hashlib, json, os, re, subprocess, sys, threading, time, urllib.request, wave
from pathlib import Path

import numpy as np
import sherpa_onnx

sys.path.insert(0, str(Path.home() / "respeaker_fw"))
from xvf_ctrl import XvfCtrl  # noqa: E402
import voice_ros  # noqa: E402  底盘运动桥（rclpy 不可用时自动降级）
import motion_lib  # noqa: E402  示教动作库：录制回放
import voice_vad  # noqa: E402  Silero VAD（与硬件 VAD 互补）

RAW = 48000
SR = 16000
BLOCK_MS = 100
BLOCK_RAW_BYTES = int(RAW * BLOCK_MS / 1000) * 2
HOME = os.path.expanduser("~")

KWS_DIR = os.path.join(HOME, "sherpa/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01")
KWS_KEYWORDS = os.path.join(HOME, "sherpa/kws_keywords.txt")
ASR_DIR = os.path.join(HOME, "sherpa/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17")
ASR_PARA_DIR = os.path.join(HOME, "sherpa/sherpa-onnx-paraformer-zh-2024-03-09")
ASR_QWEN3_DIR = os.path.join(HOME, "sherpa/sherpa-onnx-qwen3-asr-0.6B-int8")
HOTWORDS_JSON = os.path.join(HOME, "respeaker_fw/hotwords.json")


def build_hotwords(max_words=60):
    """收集 ASR 热词：动作触发词 + 领域词。

    Qwen3-ASR 支持真正的热词偏置（其它模型都不支持），实测能把「夹爪」
    从「家长/家掌」纠正过来，所以领域词表值得认真维护。

    注意热词会占用 prompt token（每个词约 4 个 token），词太多会挤占
    max_total_len 的预算，所以限制在 max_words 个以内、优先短词。
    """
    words = []

    def _add(w):
        w = (w or "").strip()
        if w and 1 < len(w) <= 6 and w not in words and len(words) < max_words:
            words.append(w)

    # 固定领域词（最优先，实测最容易错的排前面）
    for w in ("夹爪", "左臂", "右臂", "手臂", "归位", "回零", "彩虹", "呼吸",
              "环形", "点头", "摇头", "整机", "总线", "图传", "雷达", "触觉",
              "采集", "推理", "训练", "平移", "前进", "后退"):
        _add(w)
    # 动作库里的触发词（按长度升序，短词优先占位）
    try:
        with open(HOTWORDS_JSON, encoding="utf-8") as f:
            hw = json.load(f)
        if isinstance(hw, dict):
            cand = []
            for phrases in hw.values():
                for p in (phrases or []):
                    p = (p or "").strip()
                    if p and 1 < len(p) <= 6:
                        cand.append(p)
            for p in sorted(set(cand), key=len):
                _add(p)
    except Exception:  # noqa: BLE001
        pass
    return " ".join(words)
TTS_LOCAL_DIR = os.path.join(HOME, "sherpa/vits-melo-tts-zh_en")

LLM_URL = "http://127.0.0.1:8765/chat"
# 唤醒应答：越短，用户越能马上说指令（v3 之前是"我在"，约 0.55s 音频，
# 加上关麦/沉降，用户得等近 1 秒才能开口）
WAKE_ACK = os.environ.get("MRS_WAKE_ACK", "嗯")
CMD_FILE = "/tmp/openflex_voice_cmd.json"
# 每轮「听到→回复→动作」的展示文件：GUI 只读轮询，用来在控制台日志区显示发生了什么。
# 与 CMD_FILE 分开：CMD_FILE 是消费即删的执行指令，这个是只读的状态回显。
LAST_ROUND_FILE = "/tmp/openflex_voice_last.json"
# 运行许可文件：GUI 点「启动语音控制」时创建并每 2 秒刷新 mtime，点「停止」时删除。
# 助手心跳超时或文件消失就自行退出 —— 保证「没点按钮就不理会唤醒」。
ENABLE_FILE = "/tmp/openflex_voice_enable"
ENABLE_STALE = float(os.environ.get("MRS_ENABLE_STALE", "10"))
# 外部急停信号文件：GUI 的「紧急停止」按钮写它，助手轮询到就立刻停，
# 作为语音急停失效时（KWS 没识别出来）的备用通道。
ESTOP_FILE = "/tmp/openflex_estop"
# 示教动作回放速度：GUI 录制栏的下拉会写这个文件（"0.5" / "1.0" / "1.5" ...）
MOTION_SPEED_FILE = "/tmp/motion_playback_speed"

# LED 状态反馈（RGB）：让用户不看屏幕也能知道机器人在干什么
# 设 MRS_LED_FEEDBACK=0 可完全关闭，避免和手动灯效设置互相打扰
LED_FEEDBACK = os.environ.get("MRS_LED_FEEDBACK", "1") != "0"
LED_WAKE = 0x0066FF      # 唤醒 —— 蓝
LED_LISTEN = 0x00FF66    # 录音中 —— 绿
LED_SPEAK = 0xFFAA00     # 播报中 —— 黄
LED_ERROR = 0xFF0000     # 没听懂/出错 —— 红
TTS_CACHE_DIR = "/tmp/mrs_tts_cache"
DEFAULT_VOICE = os.environ.get("MRS_TTS_VOICE", "zh-CN-XiaoxiaoNeural")
TTS_RATE = os.environ.get("MRS_TTS_RATE", "-8%")
TTS_FALLBACK_VOICE = "zh-CN-XiaoxiaoNeural"
# 本地引擎语速（MeloTTS：1.0 偏快，0.9 更接近 edge-tts 的 -8%）
TTS_LOCAL_SPEED = float(os.environ.get("MRS_TTS_LOCAL_SPEED", "0.95"))
# 启动时把扬声器音量设成该值（%）。50 是日常舒适音量；
# 注意：用「播放 TTS 音频」做闭环测试时，50% 往往唤不醒 KWS，测试时临时调到 150%。
SINK_VOLUME = os.environ.get("MRS_SINK_VOLUME", "50%")

# 录音参数（自动断句）
REC_MAX_SECS = 8.0        # 一句话最长录多久
REC_MIN_SECS = 0.7        # 太短的忽略
SILENCE_END = float(os.environ.get("MRS_VAD_SILENCE", "1.5"))  # 静音多久算说完（0.6 会切碎句子；用户要求 1~2s）
POST_SPEECH_SETTLE = float(os.environ.get("MRS_POST_SETTLE", "0.05"))  # 播完到开麦的沉降
START_WAIT_SECS = float(os.environ.get("MRS_START_WAIT", "3.0"))  # 唤醒后等用户开口的最长时间
SPEECH_THR = 700.0        # 能量兜底阈值（硬件 VAD 不可用时）

# 远场/小声拾音参数（XVF3800 的 AGC 与前置增益）
# 实测默认值（gain 90 / AGC 上限 64 / 目标电平 0.004）下，隔一两米说话音量偏小，
# 识别容易掉字。这里适度抬高——太高会削波反而更糟，所以留了环境变量可回调。
MIC_GAIN_DEFAULT = float(os.environ.get("MRS_MIC_GAIN", "110"))
AGC_MAX_GAIN = float(os.environ.get("MRS_AGC_MAX_GAIN", "128"))
AGC_DESIRED = float(os.environ.get("MRS_AGC_DESIRED", "0.008"))

# 预合成清单：这些固定回复在后台用 edge-tts 合成好，命中后 0 延迟且音色最佳。
# 内容取自实际运行日志里的高频回复（控制类指令的回复高度重复）。
PREFETCH_TEXTS = [
    # 唤醒/确认
    "嗯", "我在", "我在呢。", "好的。", "已取消。", "我没听清，可以再说一遍吗",
    "抱歉，我没有这个动作。",
    # 灯效（最高频）
    "好的，灯换成彩虹色啦。", "好的，灯变成彩虹色了。",
    "好的，灯光会跟随你的声音了。", "好的，呼吸灯已开启。", "灯已经关掉了。",
    # 整机 / CAN / 传感器
    "整机控制已开启。", "好，这就启动整机控制。", "整机控制已停止。",
    "好的，正在启动CAN总线。", "好的，已关闭CAN总线。",
    "好的，全部传感器启动中。", "好的，正在关闭全部设备。",
    # 相机 / 雷达 / 图传 / 定位
    "好的，相机已启动。", "好的，相机已关闭。",
    "好的，雷达已启动。", "好的，雷达已关闭。",
    # 应急 / 其他
    "已紧急停止", "嗨！有什么可以帮助你的吗？",
    "读不到电池信息，可能电池监视器没启动。",
]

# 危险动作需要二次确认
DANGEROUS_ACTIONS = {
    "bringup_stop": "停止整机",
    "shutdown_all": "关闭全部设备",
    "disable_can": "禁用全部 CAN",
    "vr_stop": "停止 VR 遥操作",
    "train_stop": "停止训练",
    "infer_stop": "停止推理",
}
AFFIRMATIVE = ("确定", "确认", "是的", "是", "好", "可以", "对", "嗯", "执行", "没问题")

# 免唤醒直达：说出这些词不必先叫唤醒词，直接执行
EMERGENCY_WORDS = {
    "停止": ("shutdown_all", "已紧急停止"),
    "住手": ("shutdown_all", "已紧急停止"),
}


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


# 调试日志：把录音/识别关键信息写文件，便于 GUI 启动（stdout 被 GUI 捕获）时排查
DEBUG_LOG = "/tmp/va_debug.log"


def dbg(msg):
    try:
        with open(DEBUG_LOG, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
    except OSError:
        pass


def downsample_3(x):
    n = len(x) // 3 * 3
    return x[:n].reshape(-1, 3).mean(axis=1).astype(np.float32)


# ── 拼音模糊纠错 ────────────────────────────────────────────
# 「夹爪」是低频词，SenseVoice 和 Paraformer 都会听成「家长 / 家掌 / 家装」等近音词。
# 靠穷举变体永远补不完，这里用拼音编辑距离兜底：拼音接近 jiazhao 的两字词直接纠正。
try:
    from pypinyin import lazy_pinyin as _lazy_pinyin
    _HAS_PINYIN = True
except Exception:  # noqa: BLE001
    _HAS_PINYIN = False

_TARGET_WORD = "夹爪"
_TARGET_PINYIN = "jiazhao"          # 「爪」在这里读 zhao
# 只有句子里出现这些动作字时才纠错，避免把普通对话里的相近词误改
_ACTION_CHARS = "开关张合握松抓夹爪手紧闭打拉推伸收夹"


def _edit_distance(a, b):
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
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def pinyin_guard(text, max_dist=2):
    """把拼音接近「夹爪」的两字词纠正过来。失败/不可用时原样返回。"""
    if not _HAS_PINYIN or not text or _TARGET_WORD in text:
        return text
    if not any(ch in text for ch in _ACTION_CHARS):
        return text
    chars = list(text)
    n = len(chars)
    i = 0
    while i < n - 1:
        seg = "".join(chars[i:i + 2])
        if all('一' <= c <= '鿿' for c in seg) and seg != _TARGET_WORD:
            try:
                py = "".join(_lazy_pinyin(seg))
            except Exception:  # noqa: BLE001
                py = ""
            if py and _edit_distance(py, _TARGET_PINYIN) <= max_dist:
                chars[i:i + 2] = list(_TARGET_WORD)
                i += 2
                continue
        i += 1
    out = "".join(chars)
    if out != text:
        log("[拼音纠错] %r → %r" % (text, out))
    return out


def save_wav16(x, path, sr=SR):
    d = (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()
    w = wave.open(path, "wb"); w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
    w.writeframes(d); w.close()


class TTS:
    """双引擎 TTS：本地 MeloTTS（快）+ edge-tts（音色好）。

    engine 取值：
      local : 只用本地 MeloTTS，合成约 0.4s，完全离线
      edge  : 只用 edge-tts，音色最好但要 1.8~3.0s
      auto  : 默认。命中 edge 缓存直接播（零延迟 + 最佳音色）；
              未命中用本地引擎立即合成；同时在后台补 edge 缓存，
              下次同一句话就有 edge 音色。
    """

    def __init__(self, voice, out_sink, engine="auto", local_speed=TTS_LOCAL_SPEED):
        self.voice = voice
        self.out_sink = out_sink
        self.engine = engine
        self.local_speed = local_speed
        self._local_tts = None
        self._local_lock = threading.Lock()
        self._local_failed = False
        os.makedirs(TTS_CACHE_DIR, exist_ok=True)
        self._cleanup_cache()
        if out_sink:
            for cmd in (["set-default-sink", out_sink],
                        ["set-sink-mute", out_sink, "0"],
                        ["set-sink-volume", out_sink, SINK_VOLUME]):
                subprocess.run(["pactl"] + cmd, capture_output=True, timeout=5)

    # ── 缓存路径 ────────────────────────────────────────────
    @staticmethod
    def _cleanup_cache(max_files=800, max_age_days=7):
        """启动时清理 TTS 缓存：先删过期文件，再按最旧优先裁到上限。

        缓存是按文本哈希命名的，会随对话无限增长；长期运行必须有个兜底，
        否则 /tmp 迟早被塞满。
        """
        try:
            now = time.time()
            keep_until = max_files // 2      # 清理后至少留这么多，避免频繁全清
            files = []
            for name in os.listdir(TTS_CACHE_DIR):
                if not name.endswith((".wav", ".mp3")):
                    continue
                path = os.path.join(TTS_CACHE_DIR, name)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                files.append((st.st_mtime, st.st_size, path))
            if not files:
                return
            deleted = 0
            alive = []
            for mtime, size, path in files:
                if now - mtime > max_age_days * 86400:
                    try:
                        os.remove(path)
                        deleted += 1
                        continue
                    except OSError:
                        pass
                alive.append((mtime, path))
            if len(alive) > max_files:
                alive.sort()
                for _, path in alive[:len(alive) - keep_until]:
                    try:
                        os.remove(path)
                        deleted += 1
                    except OSError:
                        pass
            if deleted:
                log("[TTS] 缓存清理：删除 %d 个文件" % deleted)
        except Exception:  # noqa: BLE001
            pass

    def _cache_path(self, text, engine):
        h = hashlib.md5(("%s|%s|%s" % (engine, self.voice, text)).encode("utf-8")).hexdigest()[:16]
        return os.path.join(TTS_CACHE_DIR, h + ".wav")

    @staticmethod
    def _valid(path):
        return bool(path) and os.path.exists(path) and os.path.getsize(path) > 1000

    # ── 本地引擎（sherpa-onnx MeloTTS）───────────────────────
    def _ensure_local(self):
        """懒加载本地模型（2.3s），失败则永久回退 edge。"""
        if self._local_tts is not None or self._local_failed:
            return self._local_tts
        with self._local_lock:
            if self._local_tts is not None or self._local_failed:
                return self._local_tts
            try:
                import sherpa_onnx
                D = TTS_LOCAL_DIR
                cfg = sherpa_onnx.OfflineTtsConfig(
                    model=sherpa_onnx.OfflineTtsModelConfig(
                        vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                            model=os.path.join(D, "model.onnx"),
                            lexicon=os.path.join(D, "lexicon.txt"),
                            tokens=os.path.join(D, "tokens.txt"),
                            dict_dir=os.path.join(D, "dict")),
                        num_threads=4, provider="cpu"),
                    rule_fsts=",".join(os.path.join(D, x) for x in
                                       ("date.fst", "new_heteronym.fst", "phone.fst")))
                t0 = time.time()
                self._local_tts = sherpa_onnx.OfflineTts(cfg)
                log("[TTS] 本地 MeloTTS 就绪 %.2fs (sr=%d)" % (
                    time.time() - t0, self._local_tts.sample_rate))
            except Exception as e:  # noqa: BLE001
                log("[TTS] 本地引擎不可用，回退 edge-tts: %s" % e)
                self._local_failed = True
                self._local_tts = None
            return self._local_tts

    def _synth_local(self, text):
        tts = self._ensure_local()
        if tts is None:
            return None
        path = self._cache_path(text, "local")
        if self._valid(path):
            return path
        try:
            audio = tts.generate(text, sid=0, speed=self.local_speed)
            x = np.asarray(audio.samples, dtype=np.float32)
            if x.size == 0:
                return None
            d = (np.clip(x, -1, 1) * 32767).astype(np.int16)
            tmp = path + ".tmp"
            with wave.open(tmp, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(tts.sample_rate)
                w.writeframes(d.tobytes())
            os.replace(tmp, path)
            return path if self._valid(path) else None
        except Exception as e:  # noqa: BLE001
            log("[TTS] 本地合成失败: %s" % e)
            return None

    # ── edge 引擎 ───────────────────────────────────────────
    def _synth_edge(self, text):
        path = self._cache_path(text, "edge")
        if self._valid(path):
            return path
        mp3 = path + ".mp3"
        try:
            import edge_tts

            async def _run(voice):
                await edge_tts.Communicate(text, voice, rate=TTS_RATE).save(mp3)

            try:
                asyncio.run(_run(self.voice))
            except Exception as e:
                log("音色 %s 合成失败(%s)，回退 %s" % (self.voice, type(e).__name__, TTS_FALLBACK_VOICE))
                if self.voice != TTS_FALLBACK_VOICE:
                    asyncio.run(_run(TTS_FALLBACK_VOICE))
                else:
                    raise
            if not os.path.exists(mp3) or os.path.getsize(mp3) == 0:
                return None
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", mp3, path],
                           check=False, timeout=30)
            try:
                os.remove(mp3)
            except OSError:
                pass
            return path if self._valid(path) else None
        except Exception as e:  # noqa: BLE001
            log("TTS 合成失败: %s" % e)
            return None

    # ── 对外接口 ────────────────────────────────────────────
    def cached(self, text, want_edge=False):
        """只查缓存，不合成，命中返回 wav 路径。"""
        if not text:
            return None
        order = ("edge",) if (self.engine == "edge" or want_edge) else (
            ("edge", "local") if self.engine == "auto" else ("local", "edge"))
        for eng in order:
            p = self._cache_path(text, eng)
            if self._valid(p):
                return p
        return None

    def _start_stream(self, text, out_rate=24000):
        """edge-tts 流式合成 + 边下边播，返回已启动的 aplay 进程。

        首包到达（实测约 1.5s）即可出声，长句比「整段合成再播」快 1s 以上。
        同时把 mp3 落盘，播完在后台转成 wav 进缓存，下次这句话直接命中。
        """
        import edge_tts
        mp3_tmp = os.path.join(TTS_CACHE_DIR, "stream_%d.mp3" % int(time.time() * 1000))
        ff = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-i", "pipe:0",
             "-f", "s16le", "-ar", str(out_rate), "-ac", "1", "-flush_packets", "1", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        ap = subprocess.Popen(
            ["aplay", "-q", "-f", "S16_LE", "-r", str(out_rate), "-c", "1", "-t", "raw"],
            stdin=ff.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ff.stdout.close()

        def _feed():
            fh = None
            voice = self.voice
            try:
                fh = open(mp3_tmp, "wb")

                async def pump(v):
                    async for chunk in edge_tts.Communicate(text, v, rate=TTS_RATE).stream():
                        if chunk.get("type") == "audio":
                            d = chunk["data"]
                            fh.write(d)
                            try:
                                ff.stdin.write(d)
                                ff.stdin.flush()
                            except Exception:
                                return

                try:
                    asyncio.run(pump(voice))
                except Exception as e:
                    if voice != TTS_FALLBACK_VOICE:
                        log("流式合成失败(%s)，回退 %s" % (type(e).__name__, TTS_FALLBACK_VOICE))
                        asyncio.run(pump(TTS_FALLBACK_VOICE))
                    else:
                        raise
            except Exception as e:  # noqa: BLE001
                log("TTS 流式合成失败: %s" % e)
            finally:
                try:
                    if fh:
                        fh.close()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    ff.stdin.close()
                except Exception:  # noqa: BLE001
                    pass
                if os.path.exists(mp3_tmp) and os.path.getsize(mp3_tmp) > 1000:
                    threading.Thread(target=self._cache_from_mp3,
                                     args=(mp3_tmp, text), daemon=True).start()

        threading.Thread(target=_feed, daemon=True).start()
        return ap

    def _cache_from_mp3(self, mp3_path, text):
        """把流式播过的 mp3 转成 wav 写入 edge 缓存，下次同句直接命中。"""
        try:
            wav = self._cache_path(text, "edge")
            if not self._valid(wav):
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error",
                                "-i", mp3_path, wav], check=False, timeout=30)
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                os.remove(mp3_path)
            except OSError:
                pass

    def open_playback(self, text, want_edge=False):
        """返回 (aplay 进程, 来源)。来源：cache / stream / synth / none。

        优先级：缓存命中（0 延迟）→ 流式合成（首包即播）→ 整段合成。
        """
        if not text:
            return None, "none"
        path = self.cached(text, want_edge=want_edge)
        if path:
            return subprocess.Popen(["aplay", "-q", path],
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL), "cache"
        if self.engine in ("edge", "auto") and not want_edge:
            try:
                return self._start_stream(text), "stream"
            except Exception as e:  # noqa: BLE001
                log("流式播放启动失败，回退整段合成: %s" % e)
        path = self.synth(text, want_edge=want_edge)
        if not path:
            return None, "none"
        return subprocess.Popen(["aplay", "-q", path],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL), "synth"

    def synth(self, text, want_edge=False):
        """合成并返回 wav 路径。auto 模式下优先本地（快），命中 edge 缓存则用它。"""
        if not text:
            return None
        if self.engine == "edge" or want_edge:
            return self._synth_edge(text)
        if self.engine == "local":
            return self._synth_local(text) or self._synth_edge(text)
        # auto
        edge_path = self._cache_path(text, "edge")
        if self._valid(edge_path):
            return edge_path
        path = self._synth_local(text)
        if path is None:
            path = self._synth_edge(text)
        else:
            # 后台补 edge 缓存，下次这句话就能用最佳音色且零延迟
            threading.Thread(target=self._bg_edge_cache, args=(text,), daemon=True).start()
        return path

    def _bg_edge_cache(self, text):
        try:
            self._synth_edge(text)
        except Exception:
            pass

    def prewarm(self, texts):
        """后台预合成：edge 引擎填缓存（音色最好），本地引擎预热模型。"""
        def _w():
            if self.engine in ("auto", "edge"):
                for t in (texts or []):
                    try:
                        self._synth_edge(t)
                    except Exception:
                        pass
                    time.sleep(0.3)   # 轻微间隔，避免 edge-tts 被限流
            if self.engine in ("auto", "local"):
                try:
                    self._ensure_local()
                except Exception:
                    pass
        threading.Thread(target=_w, daemon=True).start()


class Engine:
    def __init__(self, use_wake=True, asr_engine="qwen3"):
        if use_wake:
            log("加载 KWS 模型…")
            # 唤醒灵敏度：threshold 越低越容易触发（也越容易误唤醒），score 越高越偏向关键词。
            # 默认比 v2 更宽松一点（0.10→0.06），解决「得喊两三次才醒」。
            kw_thr = float(os.environ.get("MRS_KWS_THRESHOLD", "0.06"))
            kw_score = float(os.environ.get("MRS_KWS_SCORE", "3.5"))
            log("KWS 参数：threshold=%.2f score=%.1f" % (kw_thr, kw_score))
            self.kws = sherpa_onnx.KeywordSpotter(
                tokens=os.path.join(KWS_DIR, "tokens.txt"),
                encoder=os.path.join(KWS_DIR, "encoder-epoch-99-avg-1-chunk-16-left-64.int8.onnx"),
                decoder=os.path.join(KWS_DIR, "decoder-epoch-99-avg-1-chunk-16-left-64.int8.onnx"),
                joiner=os.path.join(KWS_DIR, "joiner-epoch-99-avg-1-chunk-16-left-64.int8.onnx"),
                num_threads=2, max_active_paths=8,
                keywords_file=KWS_KEYWORDS,
                keywords_score=kw_score, keywords_threshold=kw_thr,
                num_trailing_blanks=1,
                provider="cpu")
        else:
            self.kws = None
        log("加载 ASR 模型…")
        qwen3_ok = os.path.isfile(os.path.join(ASR_QWEN3_DIR, "decoder.int8.onnx"))
        para_model = os.path.join(ASR_PARA_DIR, "model.int8.onnx")
        if asr_engine == "qwen3" and qwen3_ok:
            hw = build_hotwords()
            self.asr = sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
                conv_frontend=os.path.join(ASR_QWEN3_DIR, "conv_frontend.onnx"),
                encoder=os.path.join(ASR_QWEN3_DIR, "encoder.int8.onnx"),
                decoder=os.path.join(ASR_QWEN3_DIR, "decoder.int8.onnx"),
                tokenizer=os.path.join(ASR_QWEN3_DIR, "tokenizer"),
                num_threads=4, sample_rate=SR, feature_dim=80,
                decoding_method="greedy_search", debug=False, provider="cpu",
                max_new_tokens=64,
                # 关键：默认 max_total_len 太小，热词 + 音频会超限，模型直接返回空
                # 字符串（表现为「听不到」）。1024 足够 60 个热词 + 数秒音频。
                max_total_len=1024,
                hotwords=hw)
            self.asr_name = "Qwen3-ASR-0.6B（含热词偏置）"
            log("ASR 热词 %d 个：%s" % (len(hw.split()), hw[:80] + ("…" if len(hw) > 80 else "")))
        elif asr_engine == "paraformer" and os.path.isfile(para_model):
            self.asr = sherpa_onnx.OfflineRecognizer.from_paraformer(
                paraformer=para_model,
                tokens=os.path.join(ASR_PARA_DIR, "tokens.txt"),
                num_threads=4, sample_rate=SR, feature_dim=80,
                decoding_method="greedy_search", debug=False, provider="cpu")
            self.asr_name = "Paraformer-large（中文专用）"
        else:
            if asr_engine == "qwen3" and not qwen3_ok:
                log("Qwen3-ASR 模型不在 %s，回退" % ASR_QWEN3_DIR)
            elif asr_engine == "paraformer" and not os.path.isfile(para_model):
                log("Paraformer 模型不在 %s，回退" % ASR_PARA_DIR)
            self.asr = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=os.path.join(ASR_DIR, "model.int8.onnx"),
                tokens=os.path.join(ASR_DIR, "tokens.txt"),
                num_threads=4, use_itn=True, debug=False, language="zh")
            self.asr_name = "SenseVoice"
        log("ASR 引擎：%s" % self.asr_name)

    def transcribe(self, x16):
        """识别一段 16k 音频。

        送进模型前先做一次电平归一化：远场/小声说话时 RMS 可能只有几百，
        模型对幅度敏感，放大到合适水平能明显降低错字率。增益上限 8 倍，
        避免把底噪一起放大。
        """
        try:
            x = np.asarray(x16, dtype=np.float32)
            rms = float(np.sqrt(np.mean(x ** 2))) if x.size else 0.0
            if rms > 1e-4:
                gain = min(8.0, 0.06 / rms)      # 0.06 ≈ -24dBFS，偏保守
                if gain > 1.2:
                    x = np.clip(x * gain, -1.0, 1.0)
                    if os.environ.get("MRS_ASR_DEBUG") == "1":
                        log("  [ASR] 电平归一化 ×%.1f（RMS %.3f）" % (gain, rms))
            x16 = x
        except Exception:  # noqa: BLE001
            pass
        s = self.asr.create_stream()
        s.accept_waveform(SR, x16)
        self.asr.decode_stream(s)
        return (s.result.text or "").strip()


def warmup_llm():
    url = LLM_URL.rsplit("/", 1)[0] + "/warmup"
    try:
        req = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=2).read()
    except Exception:
        pass


def ask_llm(text, timeout=10):
    """调大模型。超时设短（10s）是有意的：模型未加载完时 /chat 会阻塞等加载，
    超时后走热词/规则兜底，用户至少能拿到动作，而不是干等。"""
    body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(LLM_URL, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        return d.get("reply", "").strip(), d.get("action", "none").strip()
    except Exception as e:
        log("调用大模型失败: %s" % e)
        return "", "none"


def write_cmd(text, reply, action):
    rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "text": text,
           "reply": reply, "action": action}
    tmp = CMD_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False)
        os.replace(tmp, CMD_FILE)
    except OSError as e:
        log("写命令文件失败: %s" % e)


def _enabled():
    """GUI 是否仍要求语音助手运行：看许可文件的 mtime 心跳。

    GUI 点「启动语音控制」会创建 ENABLE_FILE 并每 2 秒 touch 一次，
    点「停止」或 GUI 崩溃后文件停更 → 这里返回 False，助手自行退出。
    """
    try:
        return (time.time() - os.path.getmtime(ENABLE_FILE)) < ENABLE_STALE
    except OSError:
        return False


def write_last_round(text, reply, action, extra=None):
    """把本轮「听到→回复→动作」原子写入展示文件，供 GUI 只读轮询显示。

    用 tmp + os.replace，避免 GUI 读到写了一半的 JSON。
    """
    rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "text": text,
           "reply": reply, "action": action}
    if extra:
        rec.update(extra)
    tmp = LAST_ROUND_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False)
        os.replace(tmp, LAST_ROUND_FILE)
    except OSError as e:
        log("写展示文件失败: %s" % e)


class Mic:
    """ALSA 直连采集 48k 单声道（灵敏度最好），找不到则回退 parec"""

    def __init__(self, pulse_device=None, alsa_card=None):
        if alsa_card:
            cmd = ["arecord", "-D", "plughw:%s,0" % alsa_card, "-c", "1",
                   "-r", str(RAW), "-f", "S16_LE", "-t", "raw", "-q"]
            log("采集：ALSA card %s" % alsa_card)
        else:
            cmd = ["parec", "--format=s16le", "--rate=%d" % RAW,
                   "--channels=1", "--raw", "--latency-msec=100"]
            if pulse_device:
                cmd += ["--device=" + pulse_device]
            log("采集：PulseAudio %s" % (pulse_device or "(默认)"))
        self.p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def read_raw(self):
        b = self.p.stdout.read(BLOCK_RAW_BYTES)
        if not b or len(b) < BLOCK_RAW_BYTES:
            return None
        return b

    def flush(self, max_blocks=5):
        """丢弃管道里积压的数据（每块 100ms，默认最多 0.5 秒）。

        注意：唤醒后的开麦瞬间不能多丢 —— 用户往往抢在应答音刚落就开口，
        丢太多会把指令开头切掉，所以那边只丢 1 块（100ms）。
        """
        import select
        n = 0
        while n < max_blocks:
            try:
                r, _, _ = select.select([self.p.stdout], [], [], 0)
            except Exception:
                break
            if not r:
                break
            if not self.p.stdout.read(BLOCK_RAW_BYTES):
                break
            n += 1

    def close(self):
        try:
            self.p.terminate()
        except Exception:
            pass


def _norm(s):
    return re.sub(r"[\s_\-]", "", s).lower()


def pick_device(kind, keyword):
    try:
        out = subprocess.run(["pactl", "list", "short", kind],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return None
    kw = _norm(keyword)
    for line in out.splitlines():
        if ".monitor" in line:
            continue
        if kw in _norm(line):
            parts = line.split("\t")
            if len(parts) >= 2:
                return parts[1]
    return None


def find_alsa_card(pattern):
    try:
        out = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return None
    for line in out.splitlines():
        if re.search(pattern, line, re.I):
            m = re.search(r"card (\d+):", line)
            if m:
                return m.group(1)
    return None


def ros_battery():
    """读 /battery_state（ROS2），失败返回 None"""
    try:
        env = {**os.environ, "ROS_DOMAIN_ID": "2"}
        r = subprocess.run(
            ["bash", "-lc",
             "source /opt/ros/humble/setup.bash >/dev/null 2>&1; "
             "source ~/openflex_all/openflex_ws/install/setup.bash >/dev/null 2>&1; "
             "timeout 4 ros2 topic echo --once /battery_state 2>/dev/null"],
            capture_output=True, text=True, timeout=8, env=env)
        m = re.search(r"percentage:\s*([\d.]+)", r.stdout)
        if m:
            return float(m.group(1))
    except Exception:
        pass
    return None


class Assistant:
    def __init__(self, args):
        self.args = args
        self.mic_dev = args.mic_device or pick_device("sources", "reSpeaker")
        self.out_dev = args.output_device or pick_device("sinks", "USB2.0 Device")
        self.alsa_card = find_alsa_card("reSpeaker XVF3800")
        log("麦克风: %s (ALSA card %s)" % (self.mic_dev or "(默认)", self.alsa_card or "未找到"))
        log("扬声器: %s" % (self.out_dev or "(默认)"))

        if self.mic_dev:
            for cmd in (["set-source-mute", self.mic_dev, "0"],
                        ["set-source-volume", self.mic_dev, "100%"],
                        ["set-default-source", self.mic_dev]):
                subprocess.run(["pactl"] + cmd, capture_output=True, timeout=5)

        self.tts = TTS(args.voice, self.out_dev, engine=args.tts_engine)
        self.tts.prewarm(PREFETCH_TEXTS)

        # 硬件 VAD / LED / 功放客户端
        self.xvf = None
        try:
            self.xvf = XvfCtrl(verbose=False)
            try:
                cur_gain = self.xvf.get_mic_gain()
                log("XVF3800 控制通道就绪（硬件 VAD 可用，当前麦克风增益 %.0f）" % (cur_gain or 0))
            except Exception:
                log("XVF3800 控制通道就绪（硬件 VAD 可用）")
            # 唤醒不灵时可以提高增益（默认固件值是 90）；增益过高会削波、误唤醒也会增多
            # 远场/小声拾音：前置增益 + AGC 上限/目标电平一起抬，让较远距离也能听清
            mg = float(getattr(args, "mic_gain", 0) or 0)
            if mg > 0:
                self.xvf.set_mic_gain(mg)
                log("麦克风增益 → %.0f" % mg)
            for _name, _val, _label in (
                    ("PP_AGCMAXGAIN", AGC_MAX_GAIN, "AGC 最大增益"),
                    ("PP_AGCDESIREDLEVEL", AGC_DESIRED, "AGC 目标电平")):
                try:
                    self.xvf.write(_name, [_val])
                    log("%s → %s" % (_label, _val))
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            log("XVF3800 控制通道不可用（回退能量 VAD）: %s" % e)

        # 记住用户原先的灯效和颜色，语音交互结束后恢复回去
        self._led_orig = None
        self._led_color_orig = None
        self.refresh_led_snapshot()

        # Silero VAD：与 XVF3800 硬件 VAD 取「或」，提高对突发语音的灵敏度
        self.silero = None
        if not getattr(args, "no_silero_vad", False):
            try:
                v = voice_vad.SileroVAD()
                if v.ok:
                    self.silero = v
                    log("Silero VAD 已启用（与硬件 VAD 取或）")
                else:
                    log("Silero VAD 不可用，仅用硬件 VAD")
            except Exception as e:  # noqa: BLE001
                log("Silero VAD 加载失败: %s" % e)

        self.eng = Engine(use_wake=not args.no_wake,
                          asr_engine=getattr(args, "asr_engine", "qwen3"))
        self.mic = Mic(self.mic_dev, self.alsa_card)
        self._last_status = (0.0, None)
        self._interrupted = False
        self._motion_thread = None
        self._motion_stop = threading.Event()

        # 底盘运动桥：把「前进/后退/左转…」直接发到 /cmd_vel（限速+限时在 voice_ros 里兜底）
        self.ros = None
        if not args.no_ros_move:
            try:
                bridge = voice_ros.RosMoveBridge(topic=args.cmd_vel_topic)
                if bridge.start(timeout=6.0):
                    self.ros = bridge
                    log("底盘语音控制已启用 (%s)" % args.cmd_vel_topic)
                else:
                    log("底盘语音控制未启用（rclpy 不可用或超时）")
            except Exception as e:  # noqa: BLE001
                log("底盘运动桥初始化失败: %s" % e)

    # ── 硬件 VAD ────────────────────────────────────────────
    def hw_speech(self):
        """硬件 VAD：True/False；不可用返回 None"""
        if self.xvf is None:
            return None
        try:
            return self.xvf.speech_detected()
        except Exception:
            return None

    # ── LED 状态反馈 ────────────────────────────────────────
    def led(self, rgb):
        """把灯环设成指定颜色（表示当前状态）。失败静默。

        注意必须切到「单色」模式（LED_EFFECT=3）再设颜色：
        effect=0 是关灯，此时设颜色不会显示——之前灯不变就是这个原因。
        """
        if self.xvf is None or not LED_FEEDBACK:
            return
        try:
            self.xvf.set_led_effect(3)      # 3 = 单色常亮
            self.xvf.set_led_color(rgb)
        except Exception:  # noqa: BLE001
            pass

    def refresh_led_snapshot(self):
        """重新记录当前灯效模式 + 颜色，作为播报结束后要恢复的目标。

        每次唤醒都重读一次：用户在 GUI 里改了灯效/颜色后，
        语音播报不应把它恢复成助手启动时的旧值。
        """
        if self.xvf is None:
            return
        try:
            v = self.xvf.read("LED_EFFECT")
            self._led_orig = int(v[0]) if isinstance(v, (list, tuple)) and v else int(v)
        except Exception:  # noqa: BLE001
            pass
        try:
            c = self.xvf.read("LED_COLOR")
            self._led_color_orig = int(c[0]) if isinstance(c, (list, tuple)) and c else int(c)
        except Exception:  # noqa: BLE001
            pass

    def led_restore(self):
        """恢复用户原先的灯效模式和颜色（两者都要恢复，否则颜色会停在播报色）。"""
        if self.xvf is None or not LED_FEEDBACK:
            return
        try:
            if self._led_orig is not None:
                self.xvf.set_led_effect(self._led_orig)
            if self._led_color_orig is not None:
                self.xvf.set_led_color(self._led_color_orig)
        except Exception:  # noqa: BLE001
            pass

    # ── 播报（不打断，只丢弃自听数据）──────────────────────
    def say(self, text, barge_in=False):
        """播报：播报期间把麦克风增益压到 0（关麦），播完恢复，
        彻底避免喇叭声音被自己听到造成"自问自答"。

        返回 {"synth": 合成耗时, "play": 播放耗时}，供延迟统计。
        真正开始出声的时刻记在 self.last_audio_start。
        """
        if not text:
            return {"synth": 0.0, "play": 0.0}
        self.mic.flush()
        self.led(LED_SPEAK)     # 播报中：黄灯

        # ① 先关麦，再开始出声（流式播放一启动就有声音，必须抢先关）
        muted = False
        if self.xvf is not None:
            try:
                self._mic_gain = self.xvf.get_mic_gain() or 90.0
                self.xvf.mute_mic()
                muted = True
            except Exception as e:  # noqa: BLE001
                log("关麦失败（继续播报）: %s" % e)

        t0 = time.time()
        p, src = self.tts.open_playback(text)
        t_synth = time.time() - t0
        if p is None:
            log("TTS 不可用，跳过播报")
            if muted:
                try:
                    self.xvf.unmute_mic(getattr(self, "_mic_gain", 90.0))
                except Exception:  # noqa: BLE001
                    pass
            return {"synth": t_synth, "play": 0.0}

        t_play0 = time.time()
        self.last_audio_start = t_play0
        while p.poll() is None:
            if self.mic.read_raw() is None:   # 顺便探测采集流是否还活着
                break
            if time.time() - t_play0 > 30:
                p.kill(); break
        p.wait()

        # ② 等混响消散后再开麦
        time.sleep(POST_SPEECH_SETTLE)
        if muted:
            try:
                self.xvf.unmute_mic(getattr(self, "_mic_gain", 90.0))
            except Exception:  # noqa: BLE001
                pass
        # ③ 丢掉开麦瞬间的残留音频并重置 KWS 状态。
        #    用户要求"嗯"一结束就立刻开始录音，所以这里不再丢弃数据（0 块）：
        #    播报期间麦克风是硬件静音的，本来就没有自己的声音。
        if getattr(self, "_resume_mic_now", True):
            self.mic.flush(0)
        else:
            self.mic.flush(1)
        self.led_restore()      # 播完恢复用户原来的灯效
        if self.eng.kws is not None and getattr(self, "_stream", None) is not None:
            try:
                self.eng.kws.reset_stream(self._stream)
            except Exception:  # noqa: BLE001
                pass
        return {"synth": t_synth, "play": time.time() - t_play0}

    # ── 自动断句录音 ────────────────────────────────────────
    def record(self, max_secs=REC_MAX_SECS):
        """录一句话，靠硬件 VAD + Silero VAD（回退能量）自动判断说完"""
        self.led(LED_LISTEN)    # 录音中：绿灯
        self.mic.flush(0)   # 不丢数据：播报期间硬件静音，这里直接开录，抢话不丢字头
        if self.silero is not None:
            self.silero.reset()
        buf, silent, started = [], 0.0, False
        t0 = time.time()
        noise = 350.0
        stat = {"frames": 0, "voiced": 0, "raw_none": 0, "rms_max": 0.0,
                "hw_true": 0, "sil_true": 0}
        while time.time() - t0 < max_secs:
            raw = self.mic.read_raw()
            if raw is None:
                stat["raw_none"] += 1
                break
            x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(x ** 2)) * 32768)
            stat["frames"] += 1
            stat["rms_max"] = max(stat["rms_max"], rms)

            hw = self.hw_speech()
            sil = self.silero.is_speech(downsample_3(x)) if self.silero is not None else None
            if hw:
                stat["hw_true"] += 1
            if sil:
                stat["sil_true"] += 1
            if hw is not None and sil is not None:
                voiced = hw or sil           # 任一判为语音就继续，宁可多录不漏字头
            elif hw is not None:
                voiced = hw
            elif sil is not None:
                voiced = sil
            else:
                voiced = rms > max(SPEECH_THR, noise * 2.5)
            if voiced:
                stat["voiced"] += 1
                stat["last_voiced"] = stat["frames"]
            if not started and hw is None and sil is None and rms < SPEECH_THR:
                noise = 0.98 * noise + 0.02 * rms

            buf.append(raw)
            if voiced:
                started, silent = True, 0.0
            elif started:
                silent += BLOCK_MS / 1000.0
                if silent >= SILENCE_END:
                    break
            elif time.time() - t0 > START_WAIT_SECS:   # 等这么久还没开口就放弃
                break
        self._rec_stat = stat
        # 裁掉尾部静音：断句要等 1.5s 静音，这段静音白占 ASR 时间（Qwen3 是按音频
        # 长度算的），截到最后一个有声帧后再多留 300ms。
        last = stat.get("last_voiced", 0)
        if last > 0:
            keep = min(len(buf), last + 3) * BLOCK_RAW_BYTES
            return b"".join(buf)[:keep], time.time() - t0
        return b"".join(buf), time.time() - t0

    # ── 危险操作二次确认 ────────────────────────────────────
    def confirm(self, action):
        desc = DANGEROUS_ACTIONS.get(action)
        if not desc:
            return True
        self.say("确定要%s吗？" % desc, barge_in=False)
        audio, _ = self.record(max_secs=4.0)
        if not audio:
            log("确认超时，已取消：%s" % action)
            self.say("已取消。")
            return False
        a48 = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
        text = self.eng.transcribe(downsample_3(a48))
        log("确认回答: %r" % text)
        if any(w in text for w in AFFIRMATIVE):
            return True
        self.say("已取消。")
        return False

    # ── 示教动作回放 ────────────────────────────────────────
    def motion_playing(self):
        return self._motion_thread is not None and self._motion_thread.is_alive()

    @staticmethod
    def _motion_speed():
        """从 GUI 写的文件读回放速度，1.0 是原速；限制在 0.25~3.0 之间。"""
        try:
            with open(MOTION_SPEED_FILE, encoding="utf-8") as f:
                v = float(f.read().strip())
            return max(0.25, min(3.0, v))
        except Exception:  # noqa: BLE001
            return 1.0

    def play_motion(self, key):
        """后台播放示教动作。

        放后台线程是有意的：主循环要继续跑 KWS，用户喊「停止」才能立刻打断动作。
        """
        if self.ros is None or not self.ros.ok:
            log("底盘/手臂桥未就绪，无法播放动作")
            return False
        if self.motion_playing():
            log("上一个动作还在播放，本次忽略")
            return False
        motion = motion_lib.load_motion(key)
        if not motion:
            log("动作库里找不到 %s" % key)
            return False
        name = motion.get("name", key)
        arm = motion.get("arm", "left")
        dur = motion.get("duration", 0.0)
        speed = self._motion_speed()
        self._motion_stop.clear()

        def _run():
            ok = motion_lib.play_motion(self.ros, key, speed=speed,
                                        stop_event=self._motion_stop)
            log("动作「%s」%s" % (name, "播放完成" if ok else "被打断"))

        self._motion_thread = threading.Thread(target=_run, daemon=True,
                                               name="play-motion")
        self._motion_thread.start()
        log("开始播放动作「%s」（%s 臂，%.1fs，%.2fx）" % (name, arm, dur, speed))
        return True

    def stop_motion(self):
        """打断正在播放的示教动作。"""
        if self.motion_playing():
            self._motion_stop.set()
            log("已请求停止动作")
            return True
        return False

    # ── 状态查询 ────────────────────────────────────────────
    @staticmethod
    def _unsupported_reply(text):
        """识别文本像是动作指令、但没能映射成任何 action 时，返回如实告知的回复。

        典型场景：用户说「抬起一点」「打开假爪」——这些词没进动作表，
        大模型却会顺着回一句「好的，手臂抬起一点」，听起来像执行了，实际什么都没动。
        宁可明说做不到，也不能假装做了。
        """
        if not text or len(text) > 20:
            return None
        if re.search(r"抬起|抬高|举高|放低|放下|降低|降下来|伸出|收回|扭|挥|拍|蹲|跳|"
                     r"转身|旋转|抓|握紧|松开|张开|闭合|合上|升起|降下|"
                     r"关闭|开启|打开|启动|打开", text):
            return "抱歉，我没有这个动作。"
        if re.search(r"总线|can|相机|摄像头|雷达|激光|触觉|图传|定位|整机|推理|训练|采集",
                     text, re.I):
            return "没听清，能再说一遍吗？"
        return None

    def status_reply(self, text):
        """本地状态查询（电量等），命中返回答复文本"""
        if re.search(r"电量|电池|battery", text, re.I):
            now = time.time()
            ts, val = self._last_status
            if now - ts > 5:
                val = ros_battery()
                self._last_status = (now, val)
            if val is None:
                return "读不到电池信息，可能电池监视器没启动。"
            return "当前电量百分之%d。" % int(round(val))
        return None

    def log_jsonl(self, rec):
        if not self.args.log:
            return
        try:
            with open(self.args.log, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    # ── 主循环 ──────────────────────────────────────────────
    def run(self):
        log("开始监听…" + ("" if self.eng.kws else "（无唤醒词模式）"))
        self._stream = self.eng.kws.create_stream() if self.eng.kws else None
        stream = self._stream
        cooldown_until = 0.0
        try:
            while True:
                raw = self.mic.read_raw()
                if raw is None:
                    # USB 掉线/重枚举：自动重连，不退出
                    log("录音流中断，尝试重连…")
                    try:
                        self.mic.close()
                    except Exception:
                        pass
                    time.sleep(2)
                    try:
                        self.alsa_card = find_alsa_card("reSpeaker XVF3800") or self.alsa_card
                        self.mic = Mic(self.mic_dev, self.alsa_card)
                        self._stream = self.eng.kws.create_stream() if self.eng.kws else None
                        stream = self._stream
                        log("采集重连成功（card %s）" % self.alsa_card)
                    except Exception as e:  # noqa: BLE001
                        log("重连失败: %s，3 秒后重试" % e)
                        time.sleep(3)
                    continue
                x48 = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0

                # 周期性状态日志：确认采集与 KWS 在工作
                self._nblocks = getattr(self, "_nblocks", 0) + 1
                if self._nblocks % 50 == 0:
                    rms = float(np.sqrt(np.mean(x48 ** 2)) * 32768)
                    log("[心跳] 已处理 %d 块(%.0fs) 当前RMS=%.0f" % (
                        self._nblocks, self._nblocks * 0.1, rms))

                # 运行许可：GUI 点了「停止」或心跳断了就退出，避免残留进程继续响应唤醒
                if (self._nblocks % 10 == 0 and not self.args.no_enable_check
                        and not _enabled()):
                    log("[许可] 未收到 GUI 心跳（停止按钮/GUI 已退出），助手退出")
                    break

                # 外部急停（GUI 按钮）——0.5 秒轮询一次，作为语音急停的备用通道
                if self._nblocks % 5 == 0 and os.path.exists(ESTOP_FILE):
                    try:
                        os.remove(ESTOP_FILE)
                    except OSError:
                        pass
                    log("[急停] 收到 GUI 紧急停止信号")
                    self.stop_motion()
                    if getattr(self, "ros", None) is not None:
                        self.ros.stop()
                    self.say("已紧急停止")
                    cooldown_until = time.time() + 2.0
                    continue

                triggered = False
                if self.eng.kws is not None:
                    _x16 = downsample_3(x48)
                    if self.args.debug_dump:
                        self._dbg = getattr(self, '_dbg', [])
                        self._dbg.append(_x16)
                    stream.accept_waveform(SR, _x16)
                    while self.eng.kws.is_ready(stream):
                        self.eng.kws.decode_stream(stream)
                    r = self.eng.kws.get_result(stream)
                    if r:
                        self.eng.kws.reset_stream(stream)
                        # 免唤醒直达：紧急口令直接执行，不走唤醒流程
                        hit = next((v for k, v in EMERGENCY_WORDS.items() if k in r), None)
                        if hit:
                            action, ack = hit
                            log("紧急指令「%s」-> %s" % (r, action))
                            # 急停优先：先打断示教动作 + 刹住底盘，再做其它关闭动作
                            self.stop_motion()
                            if getattr(self, "ros", None) is not None:
                                self.ros.stop()
                                log("底盘已急停")
                            write_cmd(r, ack, action)
                            write_last_round(r, ack, action, {"src": "emergency"})
                            self.say(ack)
                            cooldown_until = time.time() + 2.0
                            continue
                        triggered = True
                        log("唤醒: %s" % r)
                        self.refresh_led_snapshot()   # 先记下用户当前的灯效/颜色
                        self.led(LED_WAKE)            # 唤醒：蓝灯
                else:
                    triggered = True

                if not triggered or time.time() < cooldown_until:
                    continue
                cooldown_until = time.time() + 1.5

                warmup_llm()
                self.say(WAKE_ACK)

                audio, dur = self.record()
                t_speech_end = time.time()
                _st = getattr(self, "_rec_stat", {})
                dbg("record 完成: dur=%.2fs bytes=%d 帧=%s 有声帧=%s 最大RMS=%.0f 硬件VAD=%s Silero=%s 断流=%s" % (
                    dur, len(audio), _st.get("frames"), _st.get("voiced"),
                    _st.get("rms_max", 0), _st.get("hw_true"), _st.get("sil_true"),
                    _st.get("raw_none", 0)))
                if not audio or dur < REC_MIN_SECS:
                    dbg("  → 丢弃（录音为空或太短）")
                    continue
                a48 = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
                t_asr0 = time.time()
                text = self.eng.transcribe(downsample_3(a48))
                dbg("ASR 结果: %r" % text)
                text = pinyin_guard(text)      # 拼音兜底纠「夹爪」类近音错字
                t_asr = time.time() - t_asr0
                clean = re.sub(r"[，,。.！!？?、\s]", "", text)
                log("识别: %r (%.1fs)" % (text, dur))
                if not clean:
                    # 识别为空/纯噪声：不算一次对话，不写展示文件（避免 GUI 日志被刷屏）
                    log("识别为空，忽略本轮")
                    self.say("我没听清，可以再说一遍吗")
                    continue

                # 本地状态查询优先
                st = self.status_reply(text)
                if st:
                    log("状态播报: %s" % st)
                    write_last_round(text, st, "status_query", {"src": "status"})
                    self.say(st)
                    self.log_jsonl({"t": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                    "text": text, "reply": st, "action": "status_query"})
                    continue

                t_llm0 = time.time()
                reply, action = ask_llm(text)
                t_llm = time.time() - t_llm0
                log("大模型: %r action=%s" % (reply, action))
                if not reply:
                    reply = "抱歉，我这边暂时想不出来。"

                # 危险操作二次确认
                if action in DANGEROUS_ACTIONS:
                    if not self.confirm(action):
                        write_last_round(text, "已取消", "cancelled", {"src": "confirm_denied"})
                        self.log_jsonl({"t": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                        "text": text, "reply": "已取消", "action": "cancelled"})
                        continue

                if action != "none":
                    if action == "move_stop":
                        self.stop_motion()   # 说「停下」也要能把正在播的动作停掉
                    if action.startswith("motion_"):
                        # 示教动作：后台回放，主循环继续跑以便「停止」打断
                        if self.play_motion(action[len("motion_"):]):
                            log("已触发示教动作: %s" % action)
                        else:
                            reply = "这个动作暂时播不了，检查整机控制或动作库。"
                    elif action in voice_ros.ROBOT_ACTIONS:
                        # 机器人动作（底盘/头部/手臂/夹爪）直接发 ROS，不走 GUI 指令文件
                        if self.motion_playing():
                            log("示教动作播放中，跳过插入的机器人指令: %s" % action)
                            reply = "正在做上一个动作，等它做完再说吧。"
                        elif voice_ros.execute_action(getattr(self, "ros", None), action):
                            log("已下发机器人指令: %s" % action)
                        else:
                            log("机器人指令未执行: %s（未启动整机控制，或 VR 正在接管）" % action)
                            if action in voice_ros.ACTION_MOTION:
                                reply = "VR 遥操作正在控制底盘，我先不动哦。"
                            else:
                                reply = "现在做不了这个动作，整机控制可能没启动。"
                    else:
                        write_cmd(text, reply, action)
                        log("已下发控制指令: %s" % action)

                # 动作不支持 / 意图不明：不许大模型顺着编「好的，已经…了」
                if action == "none":
                    unsupported = self._unsupported_reply(text)
                    if unsupported:
                        reply = unsupported
                        log("未匹配到动作，如实回复: %s" % reply)
                        write_last_round(text, reply, "unsupported",
                                         {"src": "unsupported"})
                    else:
                        write_last_round(text, reply, action)
                else:
                    write_last_round(text, reply, action)

                stat = self.say(reply)
                # 延迟统计：说话结束 → 喇叭开始出声
                if getattr(self, "last_audio_start", None):
                    total = self.last_audio_start - t_speech_end
                    log("[延迟] 说完→开口 %.2fs = 尾静音%.2fs + ASR%.2fs + LLM%.2fs + TTS合成%.2fs" % (
                        total, SILENCE_END, t_asr, t_llm, stat["synth"]))
                self.log_jsonl({"t": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                "text": text, "reply": reply, "action": action})
        except KeyboardInterrupt:
            log("收到中断，退出")
        finally:
            if self.args.debug_dump and getattr(self, '_dbg', None):
                a = np.concatenate(self._dbg)
                d = (np.clip(a, -1, 1) * 32767).astype(np.int16).tobytes()
                w = wave.open(self.args.debug_dump, 'wb')
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
                w.writeframes(d); w.close()
                log('调试音频已存: %s (%.1fs)' % (self.args.debug_dump, len(a)/SR))
            if getattr(self, "ros", None) is not None:
                try:
                    self.ros.stop()
                    self.ros.close()
                    log("底盘运动桥已关闭（零速度）")
                except Exception:  # noqa: BLE001
                    pass
            self.mic.close()


def main():
    global LLM_URL, SILENCE_END, POST_SPEECH_SETTLE, REC_MAX_SECS, WAKE_ACK
    ap = argparse.ArgumentParser()
    ap.add_argument("--mic-device", default="", help="PulseAudio 源名（默认自动找 reSpeaker）")
    ap.add_argument("--output-device", default="", help="PulseAudio 输出名（默认自动找 USB 音箱）")
    ap.add_argument("--voice", default=DEFAULT_VOICE, help="edge-tts 音色")
    ap.add_argument("--no-wake", action="store_true", help="不用唤醒词，一直监听")
    ap.add_argument("--log", default="", help="JSONL 日志路径")
    ap.add_argument("--llm-url", default=LLM_URL)
    ap.add_argument("--debug-dump", default="", help="把喂给KWS的16k音频存到该路径(调试用)")
    # ── v3 低延迟参数 ──
    ap.add_argument("--tts-engine", choices=("auto", "local", "edge"), default="edge",
                    help="edge=只用edge-tts，音色统一好听(默认)；"
                         "auto=本地快引擎优先、edge缓存命中最佳音色(快但音色会混)；"
                         "local=只用本地MeloTTS(最快最省事，但音色较差)")
    ap.add_argument("--vad-silence", type=float, default=SILENCE_END,
                    help="尾静音多久算说完（秒，默认 %.2f，v2 是 0.75）" % SILENCE_END)
    ap.add_argument("--post-settle", type=float, default=POST_SPEECH_SETTLE,
                    help="播完到开麦的沉降秒数（默认 %.2f，v2 是 0.35）" % POST_SPEECH_SETTLE)
    ap.add_argument("--legacy", action="store_true",
                    help="完全回退 v2 行为（edge-tts + 尾静音0.75 + 沉降0.35）")
    ap.add_argument("--no-enable-check", action="store_true",
                    help="跳过 GUI 运行许可检查（命令行调试用；正常由 GUI 启动）")
    ap.add_argument("--no-ros-move", action="store_true",
                    help="关闭底盘语音控制（不创建 /cmd_vel 发布桥）")
    ap.add_argument("--cmd-vel-topic", default="/cmd_vel",
                    help="底盘速度话题（默认 /cmd_vel）")
    ap.add_argument("--mic-gain", type=float, default=MIC_GAIN_DEFAULT,
                    help="XVF3800 前置增益（默认 110；0=不改；太高会削波）")
    ap.add_argument("--wake-ack", default=WAKE_ACK,
                    help="唤醒应答语（默认「嗯」；设成空字符串则不播报，开麦最快）")
    ap.add_argument("--no-silero-vad", action="store_true",
                    help="关闭 Silero VAD，只用 XVF3800 硬件 VAD")
    ap.add_argument("--asr-engine", choices=("qwen3", "paraformer", "sensevoice"),
                    default=os.environ.get("MRS_ASR_ENGINE", "qwen3"),
                    help="ASR 引擎：qwen3（支持热词，默认）/ paraformer / sensevoice")
    args = ap.parse_args()
    LLM_URL = args.llm_url
    WAKE_ACK = args.wake_ack.strip()
    if args.legacy:
        args.tts_engine = "edge"
        args.vad_silence = 0.75
        args.post_settle = 0.35
        WAKE_ACK = "我在"
        log("[模式] legacy：已回退 v2 行为")
    SILENCE_END = args.vad_silence
    POST_SPEECH_SETTLE = args.post_settle
    log("[模式] TTS引擎=%s 尾静音=%.2fs 沉降=%.2fs 唤醒应答=%r" % (
        args.tts_engine, SILENCE_END, POST_SPEECH_SETTLE, WAKE_ACK))

    # 运行许可：非命令行调试时，必须由 GUI 创建许可文件后才继续
    if not args.no_enable_check and not _enabled():
        log("[许可] 没有 GUI 的运行许可（%s），助手退出。" % ENABLE_FILE)
        log("       命令行调试请加 --no-enable-check")
        return

    Assistant(args).run()


if __name__ == "__main__":
    main()
