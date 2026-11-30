#!/usr/bin/env python3
"""ReSpeaker XVF3800 语音助手常驻服务

流程：
  KWS 实时监听「你好」
    -> 喇叭说「我在」
    -> 录 5 秒（48kHz 原始，音质好）
    -> SenseVoice 识别
        -> 含「天气」: 喇叭回答「晴天」
        -> 其它    : 原样回放刚说的话
"""
import os, re, signal, subprocess, sys, threading, time, wave
import numpy as np
import sherpa_onnx

RAW = 48000                 # XVF3800 硬件采样率
SR = 16000                  # KWS / ASR 需要 16k
BLOCK_MS = 100
BLOCK_RAW_BYTES = int(RAW * BLOCK_MS / 1000) * 2      # 9600 字节 / 100ms
BLOCK_16K = int(SR * BLOCK_MS / 1000)                 # 1600 采样

HOME = os.path.expanduser("~")
KWS_DIR = os.path.join(HOME, "sherpa/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01")
KWS_KEYWORDS = os.path.join(HOME, "sherpa/kws_keywords.txt")
ASR_DIR = os.path.join(HOME, "sherpa/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17")
TTS_DIR = os.path.join(HOME, "sherpa/vits-melo-tts-zh_en")

WAKE_ACK = "我在"
WEATHER_WORDS = ("天气", "气温", "下雨", "晴", "阴天", "冷", "热")
WEATHER_ANSWER = "晴天"
CMD_SECS = 5.0
DEFAULT_WAKE = "你好"


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def find_card(pattern, tool):
    try:
        out = subprocess.run([tool, "-l"], capture_output=True, text=True).stdout
    except Exception:
        return None
    for line in out.splitlines():
        if re.search(pattern, line, re.I):
            m = re.search(r"card (\d+):", line)
            if m:
                return m.group(1)
    return None


def downsample_3(x):
    """48k -> 16k：先 3 点平均做简单低通，再 3:1 抽取"""
    n = len(x) // 3 * 3
    y = x[:n].reshape(-1, 3).mean(axis=1)
    return y.astype(np.float32)


def save_wav16(x, path, sr=SR):
    d = (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()
    w = wave.open(path, "wb"); w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
    w.writeframes(d); w.close()


class Engine:
    def __init__(self):
        log("加载 KWS 模型…")
        self.kws = sherpa_onnx.KeywordSpotter(
            tokens=os.path.join(KWS_DIR, "tokens.txt"),
            encoder=os.path.join(KWS_DIR, "encoder-epoch-99-avg-1-chunk-16-left-64.int8.onnx"),
            decoder=os.path.join(KWS_DIR, "decoder-epoch-99-avg-1-chunk-16-left-64.int8.onnx"),
            joiner=os.path.join(KWS_DIR, "joiner-epoch-99-avg-1-chunk-16-left-64.int8.onnx"),
            num_threads=2, max_active_paths=4,
            keywords_file=KWS_KEYWORDS,
            keywords_score=1.0, keywords_threshold=0.25, num_trailing_blanks=1,
            provider="cpu")

        log("加载 ASR 模型…")
        self.asr = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=os.path.join(ASR_DIR, "model.int8.onnx"),
            tokens=os.path.join(ASR_DIR, "tokens.txt"),
            num_threads=4, use_itn=True, debug=False, language="zh")

        log("加载 TTS 模型…")
        cfg = sherpa_onnx.OfflineTtsConfig(
            model=sherpa_onnx.OfflineTtsModelConfig(
                vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                    model=os.path.join(TTS_DIR, "model.onnx"),
                    lexicon=os.path.join(TTS_DIR, "lexicon.txt"),
                    tokens=os.path.join(TTS_DIR, "tokens.txt"),
                    dict_dir=os.path.join(TTS_DIR, "dict")),
                num_threads=2, debug=False, provider="cpu"),
            max_num_sentences=1, rule_fsts="")
        self.tts = sherpa_onnx.OfflineTts(cfg)

    def transcribe(self, x16):
        s = self.asr.create_stream()
        s.accept_waveform(SR, x16)
        self.asr.decode_stream(s)
        return (s.result.text or "").strip()

    def say(self, text, path):
        a = self.tts.generate(text, sid=0, speed=1.0)
        s = np.array(a.samples, dtype=np.float32)
        d = (np.clip(s, -1, 1) * 32767).astype(np.int16).tobytes()
        w = wave.open(path, "wb"); w.setnchannels(1); w.setsampwidth(2); w.setframerate(a.sample_rate)
        w.writeframes(d); w.close()
        return len(s) / a.sample_rate


class Mic:
    def __init__(self, card):
        self.p = subprocess.Popen(
            ["arecord", "-D", "plughw:%s,0" % card, "-c", "1", "-r", str(RAW),
             "-f", "S16_LE", "-t", "raw", "-q"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def read_raw(self):
        b = self.p.stdout.read(BLOCK_RAW_BYTES)
        if not b or len(b) < BLOCK_RAW_BYTES:
            return None
        return b

    def close(self):
        try:
            self.p.terminate()
        except Exception:
            pass


def main():
    mic_card = find_card("reSpeaker XVF3800", "arecord")
    spk_card = find_card(r"USB2\.0 Device", "aplay")
    if mic_card is None:
        sys.exit("找不到 reSpeaker 声卡")
    log("麦克风 card %s / 音箱 card %s" % (mic_card, spk_card))

    eng = Engine()
    mic = Mic(mic_card)
    spk_dev = "plughw:%s,0" % spk_card if spk_card else "default"

    def aplay(path):
        subprocess.run(["aplay", "-q", "-D", spk_dev, path],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def drain(secs):
        """读掉麦克风数据（避免管道积压），不处理"""
        t0 = time.time()
        while time.time() - t0 < secs:
            if mic.read_raw() is None:
                break

    def play_say(text):
        path = "/tmp/tts_say.wav"
        dur = eng.say(text, path)
        log("TTS「%s」%.2fs" % (text, dur))
        th = threading.Thread(target=aplay, args=(path,), daemon=True)
        th.start()
        drain(dur + 0.25)
        th.join(timeout=5)
        time.sleep(0.2)

    log("开始监听…")
    kws = eng.kws
    stream = kws.create_stream()
    cooldown_until = 0.0
    try:
        while True:
            raw = mic.read_raw()
            if raw is None:
                log("录音流中断，退出")
                break
            x48 = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            x16 = downsample_3(x48)
            stream.accept_waveform(SR, x16)
            while kws.is_ready(stream):
                kws.decode_stream(stream)
            r = kws.get_result(stream)
            if not r:
                continue
            kws.reset_stream(stream)
            if time.time() < cooldown_until:
                continue
            cooldown_until = time.time() + 2.0
            log("唤醒: %s" % r)

            play_say(WAKE_ACK)

            # 录指令（48k 原始，音质好）
            buf = []
            nblocks = int(CMD_SECS / (BLOCK_MS / 1000.0))
            for _ in range(nblocks):
                b = mic.read_raw()
                if b is None: break
                buf.append(b)
            audio48 = b"".join(buf)
            a48 = np.frombuffer(audio48, dtype=np.int16).astype(np.float32) / 32768.0
            a16 = downsample_3(a48)
            text = eng.transcribe(a16)
            log("识别: %r (%.1fs)" % (text, len(a48)/RAW))

            if not re.sub(r"[，,。.！!？?、\s]", "", text):
                log("没听到内容")
                continue

            if any(w in text for w in WEATHER_WORDS):
                log("命中天气 -> 回答「%s」" % WEATHER_ANSWER)
                play_say(WEATHER_ANSWER)
            else:
                # 原样回放（用 48k 原始数据，音质更好）
                path = "/tmp/last_utterance.wav"
                d = (np.clip(a48, -1, 1) * 32767).astype(np.int16).tobytes()
                w = wave.open(path, "wb"); w.setnchannels(1); w.setsampwidth(2); w.setframerate(RAW)
                w.writeframes(d); w.close()
                log("回放 %.1fs" % (len(a48)/RAW))
                aplay(path)
    except KeyboardInterrupt:
        log("收到中断，退出")
    finally:
        mic.close()


if __name__ == "__main__":
    main()
