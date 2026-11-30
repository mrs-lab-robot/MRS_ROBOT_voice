"""基于 edge-tts（微软「晓晓」）的 Pipecat TTS 服务。

替换官方 `PiperTTSService`：Piper 是纯本地、完全离线，但音色与之前用的
「晓晓」差别明显；用户希望换回原来的音色。

实现方式是 edge-tts 产出 mp3 → ffmpeg 转 16-bit PCM → 交给 Pipecat
基类切帧。合成后的 PCM 按文本、音色和语速做运行时缓存，固定短反馈第二次
开始即可立即播放；缓存只放在 /tmp，不进入仓库。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from collections.abc import AsyncIterator

import numpy as np
from loguru import logger
from typing_extensions import override

from pipecat.frames.frames import ErrorFrame, Frame
from pipecat.services.tts_service import TTSService

DEFAULT_VOICE = os.environ.get("MRS_EDGE_VOICE", "zh-CN-XiaoxiaoNeural")
DEFAULT_RATE = os.environ.get("MRS_EDGE_RATE", "-8%")
OUT_SAMPLE_RATE = 24000


class EdgeTTSService(TTSService):
    """用 edge-tts 合成中文语音（与旧语音助手同一音色）。"""

    def __init__(
        self,
        *,
        voice: str = DEFAULT_VOICE,
        rate: str = DEFAULT_RATE,
        mute_mic_during_speech: bool = True,
        cache_dir: str | os.PathLike[str] | None = None,
        **kwargs,
    ):
        # Pipecat 1.17 要求所有 settings 字段显式初始化，否则启动时报 ERROR
        from pipecat.services.settings import TTSSettings

        _kwargs = dict(kwargs)
        # Emit playback completion frames so observers can restore LED state
        # after audio reaches the output transport.
        _kwargs.setdefault("push_stop_frames", True)
        _kwargs.setdefault(
            "settings",
            TTSSettings(model="edge-tts", voice=voice, language=None),
        )
        super().__init__(**_kwargs)
        self._voice = voice
        self._rate = rate
        self._mute_mic_during_speech = mute_mic_during_speech
        self._cache_dir = Path(cache_dir or os.environ.get(
            "MRS_TTS_CACHE_DIR", "/tmp/mrs_robot_voice_tts"
        ))
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._cleanup_cache()

    def _cleanup_cache(self, max_files: int = 800, max_age_days: int = 7) -> None:
        """Bound the runtime cache so repeated conversations cannot fill /tmp."""
        try:
            now = time.time()
            files = [path for path in self._cache_dir.glob("*.pcm") if path.is_file()]
            for path in files:
                if now - path.stat().st_mtime > max_age_days * 86400:
                    path.unlink(missing_ok=True)
            files = sorted(
                (path for path in self._cache_dir.glob("*.pcm") if path.is_file()),
                key=lambda path: path.stat().st_mtime,
            )
            for path in files[:-max_files]:
                path.unlink(missing_ok=True)
        except OSError:
            logger.debug("无法清理 Edge TTS 缓存目录：{}", self._cache_dir)

    def _cache_path(self, text: str) -> Path:
        key = hashlib.sha256(
            f"{self._voice}\0{self._rate}\0{text}".encode("utf-8")
        ).hexdigest()[:24]
        return self._cache_dir / f"{key}.pcm"

    @staticmethod
    def _valid(path: Path) -> bool:
        try:
            return path.stat().st_size > 1000
        except OSError:
            return False

    _EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️‍]")
    _INTERNAL = re.compile(
        r"[（(]?\s*(?:正在)?调用(?:头部动作|工具|动作|本体动作)\s*[）)]?"
        r"|\bperform_head_gesture\b|\bplay_taught_motion\b|\bstop_head_gesture\b",
        re.IGNORECASE,
    )

    @classmethod
    def _sanitize_text(cls, text: str) -> str:
        """Drop emoji/symbol-only replies and internal tool narration."""
        cleaned = cls._EMOJI.sub("", text)
        cleaned = cls._INTERNAL.sub("", cleaned).strip()
        if not re.search(r"[0-9A-Za-z一-鿿]", cleaned):
            cleaned = "嗯。"
        if cleaned != text.strip():
            logger.info("播报文本清理：{!r} -> {!r}", text, cleaned)
        return cleaned

    @staticmethod
    def _normalize_pcm(data: bytes, target_rms: float = 0.08) -> bytes:
        """Keep short acknowledgements and long replies at a similar level."""
        if not data:
            return data
        if len(data) % 2:
            data = data[:-1]
        samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
        if not samples.size:
            return data
        rms = float(np.sqrt(np.mean(samples ** 2)))
        if rms < 1e-5:
            return data
        gain = min(2.5, max(0.6, target_rms / rms))
        logger.info("播报音量：rms={:.3f} gain={:.2f}", rms, gain)
        if abs(gain - 1.0) < 0.02:
            return data
        return (np.clip(samples * gain, -1.0, 1.0) * 32767).astype(np.int16).tobytes()

    async def prewarm(self, texts: tuple[str, ...]) -> None:
        """后台合成固定短反馈，避免阻塞流水线启动。"""
        for text in texts:
            if not text.strip() or self._valid(self._cache_path(text)):
                continue
            try:
                await self._synthesize(text)
            except Exception:
                logger.debug("Edge TTS 预热失败：{}", text)

    async def _synthesize(self, text: str) -> bytes:
        mp3_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as file:
                mp3_path = file.name
            import edge_tts

            await edge_tts.Communicate(text, self._voice, rate=self._rate).save(mp3_path)
            if not os.path.exists(mp3_path) or os.path.getsize(mp3_path) == 0:
                raise RuntimeError("edge-tts 未返回音频")
            pcm = await asyncio.to_thread(
                subprocess.run,
                ["ffmpeg", "-y", "-loglevel", "error", "-i", mp3_path,
                 "-f", "s16le", "-ar", str(OUT_SAMPLE_RATE), "-ac", "1", "pipe:1"],
                capture_output=True, timeout=30, check=False,
            )
            data = pcm.stdout or b""
            if not data:
                raise RuntimeError("音频转码失败")
            path = self._cache_path(text)
            temporary = self._cache_dir / f".{path.name}.{os.getpid()}.{id(data)}.tmp"
            await asyncio.to_thread(temporary.write_bytes, data)
            os.replace(temporary, path)
            return data
        finally:
            if mp3_path:
                try:
                    os.remove(mp3_path)
                except OSError:
                    pass

    @override
    async def run_tts(self, text: str, context_id: str) -> AsyncIterator[Frame]:
        if not text.strip():
            return
        text = self._sanitize_text(text)
        logger.info("播报：{}", text)
        from .led import LED_SPEAK, mute_mic, set_led

        await set_led(LED_SPEAK)      # 播报中：黄
        # 播报期间硬件关麦：pulse transport 没有 PortAudio 那层回声消除，
        # 不关的话音箱声音会被麦克风录进去，触发 VAD→ASR→再播报的自激循环。
        if self._mute_mic_during_speech:
            await mute_mic()
        await self.start_tts_usage_metrics(text)
        try:
            path = self._cache_path(text)
            if self._valid(path):
                data = await asyncio.to_thread(path.read_bytes)
                logger.debug("播报命中缓存：{}", text)
            else:
                try:
                    data = await self._synthesize(text)
                except Exception as first:  # noqa: BLE001
                    # edge-tts occasionally returns an empty stream; retry once
                    # instead of dropping the whole reply.
                    logger.warning("Edge TTS 合成失败，重试一次：{}（{}）", text, first)
                    await asyncio.sleep(0.35)
                    data = await self._synthesize(text)
            data = self._normalize_pcm(data)

            block = int(OUT_SAMPLE_RATE * 0.02) * 2      # 20ms

            async def gen() -> AsyncIterator[bytes]:
                for i in range(0, len(data), block):
                    yield data[i:i + block]

            async for frame in self._stream_audio_frames_from_iterator(
                gen(), in_sample_rate=OUT_SAMPLE_RATE, context_id=context_id
            ):
                await self.stop_ttfb_metrics()
                yield frame
        except Exception as e:  # noqa: BLE001
            logger.exception("edge-tts 合成失败")
            yield ErrorFrame(error=f"edge-tts 合成失败: {e}")
        finally:
            # 麦克风和监听灯在真实输出结束帧到达后由 pipeline 恢复。
            # 这里的生成器结束只代表音频帧已交给输出端，不能代表音箱已经播完。
            await self.stop_ttfb_metrics()
