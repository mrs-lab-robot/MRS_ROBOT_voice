"""基于 edge-tts（微软「晓晓」）的 Pipecat TTS 服务。

替换官方 `PiperTTSService`：Piper 是纯本地、完全离线，但音色与之前用的
「晓晓」差别明显；用户希望换回原来的音色。

实现方式是 edge-tts 产出 mp3 → ffmpeg 转 PCM → 交给 Pipecat 基类切帧。
未命中缓存时使用 edge-tts 的流式音频 + ffmpeg 管道，收到第一块音频就开始
输出，避免等整句 mp3 下载和转码完才播报；合成后的 PCM 按文本、音色和语速
做运行时缓存，固定短反馈第二次开始即可立即播放。缓存只放在 /tmp，不进入仓库。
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
        self._recent_texts: list[tuple[float, str]] = []
        self._generation = 0
        self._short_reply_cursor = 0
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

    def recent_texts(self, within: float = 8.0) -> list[str]:
        """Return recently spoken texts, used to reject TTS echo transcripts."""
        now = time.time()
        self._recent_texts = [
            (stamp, text) for stamp, text in self._recent_texts
            if now - stamp <= within
        ]
        return [text for _, text in self._recent_texts]

    def spoke_recently(self, within: float = 2.5) -> bool:
        """Whether the bot started speaking within the last few seconds."""
        now = time.time()
        self._recent_texts = [
            (stamp, text) for stamp, text in self._recent_texts
            if now - stamp <= 8.0
        ]
        return any(now - stamp <= within for stamp, _ in self._recent_texts)

    _EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️‍]")
    _STAGE = re.compile(r"[（(][^）)]{0,80}[）)]")
    _INTERNAL = re.compile(
        r"[（(]?\s*(?:正在)?调用(?:头部动作|工具|动作|本体动作)\s*[）)]?"
        r"|\bperform_head_gesture\b|\bplay_taught_motion\b|\bstop_head_gesture\b",
        re.IGNORECASE,
    )

    _SHORT_REPLY_GROUPS = {
        "好": (
            "好的，我这就去办。",
            "好呀，交给我吧。",
            "行，我这就处理。",
            "没问题，我马上安排。",
        ),
        "好的": (
            "好的，我这就去办。",
            "好呀，交给我吧。",
            "行，我这就处理。",
            "没问题，我马上安排。",
        ),
        "好呀": (
            "好呀，交给我吧。",
            "好的，我这就处理。",
            "行，没问题。",
        ),
        "行": (
            "行，我这就处理。",
            "好的，交给我吧。",
            "没问题，我马上办。",
        ),
        "可以": (
            "可以的，我这就去处理。",
            "没问题，交给我来办吧。",
            "行，我这就安排。",
        ),
        "会": (
            "会的，这个我可以做到。",
            "当然会，交给我来处理就好。",
        ),
        "会呀": (
            "会呀，这个我可以帮你做到。",
            "会的，这类事情我比较拿手。",
        ),
        "会的": (
            "会的，这个我可以做到。",
            "当然会，交给我来处理就好。",
        ),
        "对": (
            "对，是这样的。",
            "是的，你说得没错。",
            "没错，就是这样。",
        ),
        "是": (
            "是的，你说得没错。",
            "对，是这样的。",
        ),
        "是的": (
            "是的，你说得没错。",
            "对，是这样的。",
            "没错，就是这样。",
        ),
        "嗯": (
            "嗯，我在听，你继续说。",
            "嗯，我听着呢。",
        ),
        "谢谢": (
            "不客气，能帮到你就好。",
            "不用客气，有需要再叫我就行。",
        ),
        "你好": (
            "你好呀，有什么想聊的或者需要我帮忙的？",
            "你好，很高兴见到你。",
        ),
        "不客气": (
            "不客气，之后有需要随时叫我。",
            "不用谢，这是我应该做的。",
        ),
        "继续": (
            "好的，我们继续刚才的事情。",
            "好，接着往下进行。",
        ),
        "好的继续": (
            "好的，我们继续刚才的事情。",
            "好，接着往下进行。",
        ),
        "暂停": (
            "好的，我先暂停一下，需要继续时告诉我。",
            "已经先暂停了，随时可以继续。",
        ),
        "好的已暂停": (
            "好的，已经暂停了，需要继续时告诉我。",
            "已经先暂停，等你叫我继续。",
        ),
        "明白": (
            "好的，我记下了，会按这个来。",
            "明白了，我记下了。",
        ),
        "好的明白": (
            "好的，我记下了，会按你说的来。",
            "明白了，我记下了。",
        ),
    }
    _SHORT_REPLY_FALLBACKS = (
        "好的，我记下了。",
        "收到，我了解了。",
        "嗯，我知道了。",
        "好的，我记住了。",
    )
    _SELF_INTRO = re.compile(r"^我叫([^，。！？!?\s]{1,8})[。！!]?$")
    _ARRIVAL = re.compile(r"^到(.{1,12}?)了[。！!]?$")
    _CALL_ME = re.compile(r"^有事叫我[。！!]?$")

    def _pick_short_reply(self, options) -> str:
        index = self._short_reply_cursor % len(options)
        self._short_reply_cursor += 1
        return options[index]

    def _pad_short_reply(self, text: str) -> str:
        stripped = text.strip()
        self_intro = self._SELF_INTRO.match(stripped)
        if self_intro:
            expanded = (
                f"我叫{self_intro.group(1)}，是 MRS 实验室的语音助手，"
                "有什么需要可以随时叫我。"
            )
            logger.info("短回复扩展：{!r} -> {!r}", text, expanded)
            return expanded
        arrival = self._ARRIVAL.match(stripped)
        if arrival:
            expanded = f"已经到{arrival.group(1)}了，我停稳了，接下来听你安排。"
            logger.info("短回复扩展：{!r} -> {!r}", text, expanded)
            return expanded
        if self._CALL_ME.match(stripped):
            expanded = "好的，有需要随时叫我，我会尽快回应。"
            logger.info("短回复扩展：{!r} -> {!r}", text, expanded)
            return expanded
        bare = re.sub(r"[。！？!?，,\s]", "", text)
        options = self._SHORT_REPLY_GROUPS.get(bare)
        if options is not None:
            mapped = self._pick_short_reply(options)
            logger.info("短回复扩展：{!r} -> {!r}", text, mapped)
            return mapped
        if len(bare) >= 5:
            return text
        mapped = self._pick_short_reply(self._SHORT_REPLY_FALLBACKS)
        logger.info("短回复扩展：{!r} -> {!r}", text, mapped)
        return mapped

    def _sanitize_text(self, text: str) -> str:
        """Drop emoji/symbol-only replies and internal tool narration."""
        cleaned = self._EMOJI.sub("", text)
        cleaned = self._STAGE.sub("", cleaned).strip()
        cleaned = self._INTERNAL.sub("", cleaned).strip()
        if not re.search(r"[0-9A-Za-z一-鿿]", cleaned):
            cleaned = "嗯。"
        cleaned = self._pad_short_reply(cleaned)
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

    def _write_cache(self, text: str, data: bytes) -> None:
        try:
            path = self._cache_path(text)
            temporary = self._cache_dir / f".{path.name}.{os.getpid()}.{id(data)}.tmp"
            temporary.write_bytes(data)
            os.replace(temporary, path)
        except OSError:
            logger.debug("无法写入 TTS 缓存：{}", text)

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
            self._write_cache(text, data)
            return data
        finally:
            if mp3_path:
                try:
                    os.remove(mp3_path)
                except OSError:
                    pass

    async def _stream_pcm(self, text: str) -> AsyncIterator[bytes]:
        """Yield PCM as soon as edge-tts starts producing audio.

        The first audio chunk is transcoded by a long-running ffmpeg process,
        so playback starts after network+codec latency instead of waiting for
        the whole sentence.  Cached utterances keep the old instant path.
        """
        block = int(OUT_SAMPLE_RATE * 0.02) * 2      # 20ms
        path = self._cache_path(text)
        if self._valid(path):
            data = await asyncio.to_thread(path.read_bytes)
            for i in range(0, len(data), block):
                yield data[i:i + block]
            return

        import edge_tts

        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-loglevel", "error", "-f", "mp3", "-i", "pipe:0",
            "-f", "s16le", "-ar", str(OUT_SAMPLE_RATE), "-ac", "1", "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        collected = bytearray()
        yielded = False

        async def feed() -> None:
            try:
                async for chunk in edge_tts.Communicate(
                    text, self._voice, rate=self._rate
                ).stream():
                    if chunk.get("type") == "audio" and chunk.get("data"):
                        proc.stdin.write(chunk["data"])
                        await proc.stdin.drain()
            finally:
                try:
                    proc.stdin.close()
                except Exception:  # noqa: BLE001
                    pass

        feeder = asyncio.create_task(feed())
        try:
            while True:
                pcm = await proc.stdout.read(block)
                if not pcm:
                    break
                collected.extend(pcm)
                yielded = True
                yield pcm
            await feeder
            returncode = await proc.wait()
            if returncode != 0:
                raise RuntimeError(f"ffmpeg 退出码 {returncode}")
            if collected:
                await asyncio.to_thread(self._write_cache, text, bytes(collected))
        except Exception as exc:  # noqa: BLE001
            logger.warning("流式 TTS 失败，回退完整合成：{}（{}）", text, exc)
            if not yielded:
                data = await self._synthesize(text)
                data = self._normalize_pcm(data)
                for i in range(0, len(data), block):
                    yield data[i:i + block]
        finally:
            if not feeder.done():
                feeder.cancel()
                try:
                    await feeder
                except Exception:  # noqa: BLE001
                    pass
            if proc.returncode is None:
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await proc.wait()
                except Exception:  # noqa: BLE001
                    pass

    @override
    async def run_tts(self, text: str, context_id: str) -> AsyncIterator[Frame]:
        if not text.strip():
            return
        text = self._sanitize_text(text)
        logger.info("播报：{}", text)
        self._generation += 1
        generation = self._generation
        self._recent_texts.append((time.time(), text))
        if len(self._recent_texts) > 12:
            self._recent_texts = self._recent_texts[-12:]
        from .led import LED_SPEAK, mute_mic, set_led

        await set_led(LED_SPEAK)      # 播报中：黄
        # 播报期间硬件关麦：pulse transport 没有 PortAudio 那层回声消除，
        # 不关的话音箱声音会被麦克风录进去，触发 VAD→ASR→再播报的自激循环。
        if self._mute_mic_during_speech:
            await mute_mic()
        await self.start_tts_usage_metrics(text)
        try:
            async for frame in self._stream_audio_frames_from_iterator(
                self._stream_pcm(text),
                in_sample_rate=OUT_SAMPLE_RATE,
                context_id=context_id,
            ):
                try:
                    frame.mrs_tts_generation = generation
                except Exception:  # noqa: BLE001
                    pass
                await self.stop_ttfb_metrics()
                yield frame
        except Exception as e:  # noqa: BLE001
            logger.exception("edge-tts 合成失败")
            yield ErrorFrame(error=f"edge-tts 合成失败: {e}")
        finally:
            # 麦克风和监听灯在真实输出结束帧到达后由 pipeline 恢复。
            # 这里的生成器结束只代表音频帧已交给输出端，不能代表音箱已经播完。
            await self.stop_ttfb_metrics()
