#!/usr/bin/env python3
"""ReSpeaker XVF3800 唤醒词演示

听到唤醒词「你好」→ 播放三声嘟嘟嘟 → 播放唤醒词后的语句

用法:
  python3 wake_word.py                 # 常驻监听
  python3 wake_word.py --debug         # 打印识别文本
  python3 wake_word.py --wake 你好小助手 --cmd-secs 5
"""
import argparse, os, re, subprocess, sys, threading, time, wave
import numpy as np
import sherpa_onnx

SR = 16000
BLOCK_MS = 100
MODEL_DIR = os.path.expanduser("~/sherpa/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17")
DING = "/tmp/ding3.wav"
COOLDOWN = 2.0          # 触发后冷却
SILENCE_END = 0.7       # 静音多久算一句结束
MIN_SPEECH = 0.25
SPEECH_THR = 700.0      # 能量阈值（实测静音 250-400，说话 1000+）
CMD_SECS = 5.0          # 唤醒后录制指令的时长


def find_card(pattern, tool):
    out = subprocess.run([tool, "-l"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if re.search(pattern, line, re.I):
            m = re.search(r"card (\d+):", line)
            if m:
                return m.group(1)
    return None


def make_ding():
    if not os.path.exists(DING):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error",
                        "-f", "lavfi", "-i", "sine=frequency=1000:duration=0.18",
                        "-ar", "48000", "-ac", "2", DING], check=True)


def save_wav(samples, path):
    d = (np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes()
    w = wave.open(path, "wb"); w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
    w.writeframes(d); w.close()


def trim_silence(x, thr=SPEECH_THR, pad=0.15):
    """裁掉首尾静音"""
    win = int(SR * 0.05)
    frames = [np.sqrt(np.mean(x[i:i+win] ** 2)) * 32768 for i in range(0, max(1, len(x)-win), win)]
    idx = [i for i, v in enumerate(frames) if v > thr]
    if not idx:
        return x
    s = max(0, int((idx[0] * 0.05 - pad) * SR))
    e = min(len(x), int(((idx[-1] + 1) * 0.05 + pad) * SR))
    return x[s:e]


class Asr:
    def __init__(self):
        self.rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=os.path.join(MODEL_DIR, "model.int8.onnx"),
            tokens=os.path.join(MODEL_DIR, "tokens.txt"),
            num_threads=4, use_itn=True, debug=False, language="zh")

    def transcribe(self, samples):
        s = self.rec.create_stream()
        s.accept_waveform(SR, samples)
        self.rec.decode_stream(s)
        r = s.result
        return (r.text or "").strip(), list(getattr(r, "tokens", [])), list(getattr(r, "timestamps", []))


class Player:
    def __init__(self, card):
        self.card = card

    def play(self, path):
        subprocess.run(["aplay", "-q", "-D", "plughw:%s,0" % self.card, path],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def play_async(self, path):
        t = threading.Thread(target=self.play, args=(path,), daemon=True)
        t.start()
        return t


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wake", default="你好")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--cmd-secs", type=float, default=CMD_SECS)
    args = ap.parse_args()

    mic = find_card("reSpeaker XVF3800", "arecord")
    spk = find_card(r"USB2\.0 Device", "aplay")
    if mic is None:
        sys.exit("找不到 reSpeaker 声卡")
    print("麦克风 card %s / 音箱 card %s / 唤醒词「%s」" % (mic, spk, args.wake), flush=True)

    make_ding()
    asr = Asr()
    player = Player(spk) if spk else None
    print("模型加载完成，开始监听…", flush=True)

    p = subprocess.Popen(["arecord", "-D", "plughw:%s,0" % mic, "-c", "1", "-r", str(SR),
                          "-f", "S16_LE", "-t", "raw", "-q"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    nbytes = int(SR * BLOCK_MS / 1000) * 2

    def read_block():
        raw = p.stdout.read(nbytes)
        if not raw or len(raw) < nbytes:
            return None
        return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0

    noise = 350.0
    thr = SPEECH_THR
    speech = []
    silence = 0.0
    speaking = False
    last_trigger = 0.0

    print("请说「%s」试试…" % args.wake, flush=True)
    try:
        while True:
            x = read_block()
            if x is None:
                print("录音流中断", flush=True); break
            rms = float(np.sqrt(np.mean(x ** 2)) * 32768)

            if not speaking and rms < thr:
                noise = 0.98 * noise + 0.02 * rms
                thr = max(SPEECH_THR, noise * 2.5)

            if rms > thr:
                speaking = True; silence = 0.0; speech.append(x)
                continue
            if not speaking:
                continue

            silence += BLOCK_MS / 1000.0
            speech.append(x)
            if silence < SILENCE_END:
                continue

            seg = np.concatenate(speech) if speech else np.array([], dtype=np.float32)
            speaking = False; speech = []
            if len(seg) / SR < MIN_SPEECH:
                continue

            text, toks, ts = asr.transcribe(seg)
            clean = re.sub(r"[，,。.！!？?、\s]", "", text)
            if args.debug and text:
                print("[识别] %.1fs %s" % (len(seg)/SR, text), flush=True)
            if not clean:
                continue
            if args.wake not in text or time.time() - last_trigger < COOLDOWN:
                continue

            last_trigger = time.time()
            print("[唤醒] %s（识别: %s）" % (args.wake, text), flush=True)

            rest = re.sub(r"[，,。.！!？?、\s]", "", text.split(args.wake, 1)[1]) if args.wake in text else ""
            if len(rest) >= 2:
                # 「你好」后面同一句还有内容 -> 直接裁掉唤醒词回放
                end = 0.0
                for tk, t in zip(toks, ts):
                    if tk in args.wake or args.wake[-1] in tk:
                        end = max(end, float(t))
                start = max(0.0, min(end, len(seg)/SR - 0.2))
                seg2 = seg[int(start * SR):]
                path = "/tmp/wake_inline.wav"; save_wav(seg2, path)
                print("[同句回放] %s" % rest, flush=True)
                if player: player.play_async(DING); time.sleep(0.9); player.play(path)
                continue

            # 否则：嘟三声 -> 录 N 秒 -> 裁静音回放
            if player: player.play(DING)
            buf = []
            nblocks = int(args.cmd_secs / (BLOCK_MS / 1000.0))
            for _ in range(nblocks):
                y = read_block()
                if y is None: break
                buf.append(y)
            cmd = np.concatenate(buf) if buf else np.array([], dtype=np.float32)
            cmd = trim_silence(cmd)
            if len(cmd) / SR < 0.3:
                print("[超时] 唤醒后没听到指令", flush=True)
                continue
            path = "/tmp/wake_cmd.wav"; save_wav(cmd, path)
            ctext, _, _ = asr.transcribe(cmd)
            print("[指令回放] %.1fs %r" % (len(cmd)/SR, ctext), flush=True)
            if player: player.play(path)
    except KeyboardInterrupt:
        print("\n退出", flush=True)
    finally:
        p.terminate()


if __name__ == "__main__":
    main()
