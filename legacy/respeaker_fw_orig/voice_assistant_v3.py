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

RAW = 48000
SR = 16000
BLOCK_MS = 100
BLOCK_RAW_BYTES = int(RAW * BLOCK_MS / 1000) * 2
HOME = os.path.expanduser("~")

KWS_DIR = os.path.join(HOME, "sherpa/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01")
KWS_KEYWORDS = os.path.join(HOME, "sherpa/kws_keywords.txt")
ASR_DIR = os.path.join(HOME, "sherpa/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17")
TTS_LOCAL_DIR = os.path.join(HOME, "sherpa/vits-melo-tts-zh_en")

LLM_URL = "http://127.0.0.1:8765/chat"
WAKE_ACK = "我在"
CMD_FILE = "/tmp/openflex_voice_cmd.json"
TTS_CACHE_DIR = "/tmp/mrs_tts_cache"
DEFAULT_VOICE = os.environ.get("MRS_TTS_VOICE", "zh-CN-XiaoxiaoNeural")
TTS_RATE = os.environ.get("MRS_TTS_RATE", "-8%")
TTS_FALLBACK_VOICE = "zh-CN-XiaoxiaoNeural"
# 本地引擎语速（MeloTTS：1.0 偏快，0.9 更接近 edge-tts 的 -8%）
TTS_LOCAL_SPEED = float(os.environ.get("MRS_TTS_LOCAL_SPEED", "0.95"))

# 录音参数（自动断句）
REC_MAX_SECS = 8.0        # 一句话最长录多久
REC_MIN_SECS = 0.7        # 太短的忽略
SILENCE_END = float(os.environ.get("MRS_VAD_SILENCE", "0.4"))  # 静音多久算说完（v2 是 0.75）
POST_SPEECH_SETTLE = float(os.environ.get("MRS_POST_SETTLE", "0.2"))  # 播完到开麦的沉降（v2 是 0.35）
SPEECH_THR = 700.0        # 能量兜底阈值（硬件 VAD 不可用时）

# 预合成清单：这些固定回复在后台用 edge-tts 合成好，命中后 0 延迟且音色最佳
PREFETCH_TEXTS = [
    "我在", "我在呢。", "好的。", "已取消。", "我没听清，可以再说一遍吗",
    "好的，灯换成彩虹色啦。", "好的，灯光会跟随你的声音了。",
    "好，这就启动整机控制。", "整机控制已开启。", "已紧急停止",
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


def downsample_3(x):
    n = len(x) // 3 * 3
    return x[:n].reshape(-1, 3).mean(axis=1).astype(np.float32)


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
        if out_sink:
            for cmd in (["set-default-sink", out_sink],
                        ["set-sink-mute", out_sink, "0"],
                        ["set-sink-volume", out_sink, "100%"]):
                subprocess.run(["pactl"] + cmd, capture_output=True, timeout=5)

    # ── 缓存路径 ────────────────────────────────────────────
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
    def __init__(self, use_wake=True):
        if use_wake:
            log("加载 KWS 模型…")
            self.kws = sherpa_onnx.KeywordSpotter(
                tokens=os.path.join(KWS_DIR, "tokens.txt"),
                encoder=os.path.join(KWS_DIR, "encoder-epoch-99-avg-1-chunk-16-left-64.int8.onnx"),
                decoder=os.path.join(KWS_DIR, "decoder-epoch-99-avg-1-chunk-16-left-64.int8.onnx"),
                joiner=os.path.join(KWS_DIR, "joiner-epoch-99-avg-1-chunk-16-left-64.int8.onnx"),
                num_threads=2, max_active_paths=4,
                keywords_file=KWS_KEYWORDS,
                keywords_score=3.0, keywords_threshold=0.10, num_trailing_blanks=1,
                provider="cpu")
        else:
            self.kws = None
        log("加载 ASR 模型…")
        self.asr = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=os.path.join(ASR_DIR, "model.int8.onnx"),
            tokens=os.path.join(ASR_DIR, "tokens.txt"),
            num_threads=4, use_itn=True, debug=False, language="zh")

    def transcribe(self, x16):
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


def ask_llm(text, timeout=45):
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

    def flush(self):
        """丢弃管道里积压的数据（最多 0.5 秒）"""
        import select
        n = 0
        while n < 5:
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
            log("XVF3800 控制通道就绪（硬件 VAD 可用）")
        except Exception as e:  # noqa: BLE001
            log("XVF3800 控制通道不可用（回退能量 VAD）: %s" % e)

        self.eng = Engine(use_wake=not args.no_wake)
        self.mic = Mic(self.mic_dev, self.alsa_card)
        self._last_status = (0.0, None)
        self._interrupted = False

    # ── 硬件 VAD ────────────────────────────────────────────
    def hw_speech(self):
        """硬件 VAD：True/False；不可用返回 None"""
        if self.xvf is None:
            return None
        try:
            return self.xvf.speech_detected()
        except Exception:
            return None

    # ── 播报（不打断，只丢弃自听数据）──────────────────────
    def say(self, text, barge_in=False):
        """播报：播报期间把麦克风增益压到 0（关麦），播完恢复，
        彻底避免喇叭声音被自己听到造成"自问自答"。

        返回 {"synth": 合成耗时, "play": 播放耗时}，供延迟统计。
        真正开始出声的时刻记在 self.last_audio_start。
        """
        if not text:
            return {"synth": 0.0, "play": 0.0}
        t0 = time.time()
        path = self.tts.synth(text)
        t_synth = time.time() - t0
        if not path:
            log("TTS 不可用，跳过播报")
            return {"synth": t_synth, "play": 0.0}
        self.mic.flush()

        # ① 关麦
        muted = False
        if self.xvf is not None:
            try:
                self._mic_gain = self.xvf.get_mic_gain() or 90.0
                self.xvf.mute_mic()
                muted = True
            except Exception as e:  # noqa: BLE001
                log("关麦失败（继续播报）: %s" % e)

        p = subprocess.Popen(["aplay", "-q", path],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
        # ③ 丢掉开麦瞬间的残留音频，并重置 KWS 状态
        self.mic.flush()
        if self.eng.kws is not None and getattr(self, "_stream", None) is not None:
            try:
                self.eng.kws.reset_stream(self._stream)
            except Exception:  # noqa: BLE001
                pass
        return {"synth": t_synth, "play": time.time() - t_play0}

    # ── 自动断句录音 ────────────────────────────────────────
    def record(self, max_secs=REC_MAX_SECS):
        """录一句话，靠硬件 VAD（回退能量）自动判断说完"""
        self.mic.flush()
        buf, silent, started = [], 0.0, False
        t0 = time.time()
        noise = 350.0
        while time.time() - t0 < max_secs:
            raw = self.mic.read_raw()
            if raw is None:
                break
            x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(x ** 2)) * 32768)

            hw = self.hw_speech()
            voiced = hw if hw is not None else (rms > max(SPEECH_THR, noise * 2.5))
            if not started and hw is None and rms < SPEECH_THR:
                noise = 0.98 * noise + 0.02 * rms

            buf.append(raw)
            if voiced:
                started, silent = True, 0.0
            elif started:
                silent += BLOCK_MS / 1000.0
                if silent >= SILENCE_END:
                    break
            elif time.time() - t0 > 2.5:      # 2.5 秒还没开口
                break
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

    # ── 状态查询 ────────────────────────────────────────────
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
                            write_cmd(r, ack, action)
                            self.say(ack)
                            cooldown_until = time.time() + 2.0
                            continue
                        triggered = True
                        log("唤醒: %s" % r)
                else:
                    triggered = True

                if not triggered or time.time() < cooldown_until:
                    continue
                cooldown_until = time.time() + 1.5

                warmup_llm()
                self.say(WAKE_ACK)

                audio, dur = self.record()
                t_speech_end = time.time()
                if not audio or dur < REC_MIN_SECS:
                    continue
                a48 = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
                t_asr0 = time.time()
                text = self.eng.transcribe(downsample_3(a48))
                t_asr = time.time() - t_asr0
                clean = re.sub(r"[，,。.！!？?、\s]", "", text)
                log("识别: %r (%.1fs)" % (text, dur))
                if not clean:
                    self.say("我没听清，可以再说一遍吗")
                    continue

                # 本地状态查询优先
                st = self.status_reply(text)
                if st:
                    log("状态播报: %s" % st)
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
                        self.log_jsonl({"t": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                        "text": text, "reply": "已取消", "action": "cancelled"})
                        continue

                if action != "none":
                    write_cmd(text, reply, action)
                    log("已下发控制指令: %s" % action)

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
            self.mic.close()


def main():
    global LLM_URL, SILENCE_END, POST_SPEECH_SETTLE, REC_MAX_SECS
    ap = argparse.ArgumentParser()
    ap.add_argument("--mic-device", default="", help="PulseAudio 源名（默认自动找 reSpeaker）")
    ap.add_argument("--output-device", default="", help="PulseAudio 输出名（默认自动找 USB 音箱）")
    ap.add_argument("--voice", default=DEFAULT_VOICE, help="edge-tts 音色")
    ap.add_argument("--no-wake", action="store_true", help="不用唤醒词，一直监听")
    ap.add_argument("--log", default="", help="JSONL 日志路径")
    ap.add_argument("--llm-url", default=LLM_URL)
    ap.add_argument("--debug-dump", default="", help="把喂给KWS的16k音频存到该路径(调试用)")
    # ── v3 低延迟参数 ──
    ap.add_argument("--tts-engine", choices=("auto", "local", "edge"), default="auto",
                    help="auto=本地快引擎优先、edge缓存命中最佳音色(默认)；"
                         "local=只用本地MeloTTS(最快，离线)；edge=只用edge-tts(音色最好但慢)")
    ap.add_argument("--vad-silence", type=float, default=SILENCE_END,
                    help="尾静音多久算说完（秒，默认 %.2f，v2 是 0.75）" % SILENCE_END)
    ap.add_argument("--post-settle", type=float, default=POST_SPEECH_SETTLE,
                    help="播完到开麦的沉降秒数（默认 %.2f，v2 是 0.35）" % POST_SPEECH_SETTLE)
    ap.add_argument("--legacy", action="store_true",
                    help="完全回退 v2 行为（edge-tts + 尾静音0.75 + 沉降0.35）")
    args = ap.parse_args()
    LLM_URL = args.llm_url
    if args.legacy:
        args.tts_engine = "edge"
        args.vad_silence = 0.75
        args.post_settle = 0.35
        log("[模式] legacy：已回退 v2 行为")
    SILENCE_END = args.vad_silence
    POST_SPEECH_SETTLE = args.post_settle
    log("[模式] TTS引擎=%s 尾静音=%.2fs 沉降=%.2fs" % (
        args.tts_engine, SILENCE_END, POST_SPEECH_SETTLE))

    Assistant(args).run()


if __name__ == "__main__":
    main()
