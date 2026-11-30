#!/usr/bin/env python3
"""Silero VAD（基于 sherpa-onnx 封装）—— 与 XVF3800 硬件 VAD 互补。

为什么用 sherpa 的封装而不是自己调 ONNX：
  直接喂 silero_vad.onnx 需要精确维护 LSTM state 和 512 样本窗口，
  试过一版概率恒为 0.03（调用姿势不对）。sherpa-onnx 的 VoiceActivityDetector
  把这些都处理好了，并且提供 is_speech_detected() 做实时判断。

分工：
  - XVF3800 硬件 VAD：专用芯片，低延迟、抗稳态噪声，是主力
  - Silero：神经网络语音/非语音二分类，对突发噪声（关门、碰桌子）更敏感
  两者取「或」——任意一个认为是语音就继续录，宁可多录一点也不要漏掉字头。
"""
import os

MODEL_DEFAULT = os.path.expanduser("~/sherpa/silero_vad/silero_vad.onnx")


class SileroVAD:
    """sherpa-onnx VAD 的极简封装。初始化失败时 ok=False，上层自动降级。"""

    def __init__(self, model_path=MODEL_DEFAULT, sample_rate=16000,
                 threshold=0.5):
        self.ok = False
        self._vad = None
        try:
            import sherpa_onnx
            cfg = sherpa_onnx.VadModelConfig()
            cfg.silero_vad.model = model_path
            cfg.silero_vad.threshold = float(threshold)
            cfg.silero_vad.min_silence_duration = 0.25
            cfg.silero_vad.min_speech_duration = 0.15
            cfg.sample_rate = sample_rate
            self._vad = sherpa_onnx.VoiceActivityDetector(
                cfg, buffer_size_in_seconds=30)
            self.ok = True
        except Exception as e:  # noqa: BLE001
            print("[VAD] Silero 不可用，仅用硬件 VAD: %s" % e, flush=True)

    def reset(self):
        if self._vad is not None:
            try:
                self._vad.reset()
            except Exception:  # noqa: BLE001
                pass

    def is_speech(self, x16, hw_hint=None):
        """喂一段 16k float32 音频，返回当前是否有人说话。不可用返回 None。"""
        if not self.ok or self._vad is None:
            return None
        try:
            self._vad.accept_waveform(x16)
            detected = bool(self._vad.is_speech_detected())
            # 及时清掉已完成的语音段，避免内部缓冲越积越多
            while not self._vad.empty():
                self._vad.pop()
            return detected
        except Exception:  # noqa: BLE001
            return None


if __name__ == "__main__":
    import sys
    import wave

    import numpy as np
    v = SileroVAD()
    if not v.ok:
        sys.exit(1)
    for path in sys.argv[1:]:
        if not os.path.exists(path):
            continue
        with wave.open(path) as w:
            sr = w.getframerate()
            nch = w.getnchannels()
            raw = w.readframes(w.getnframes())
        x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if nch > 1:
            x = x.reshape(-1, nch).mean(axis=1)
        if sr != 16000:
            step = sr / 16000.0
            x = np.ascontiguousarray(x[(np.arange(int(len(x) / step)) * step).astype(int)])
        v.reset()
        hits = 0
        total = 0
        for i in range(0, len(x) - 1600, 1600):
            total += 1
            if v.is_speech(x[i:i + 1600]):
                hits += 1
        print("%-40s 语音占比 %.0f%% (%d/%d 块)" % (
            os.path.basename(path), 100.0 * hits / max(1, total), hits, total))
