"""Sherpa-onnx streaming keyword spotting for wake word and stop commands.

The KWS observes the same 16 kHz mono audio that feeds the STT.  While the
session is IDLE it reports the wake keyword.  While the bot is speaking it
ignores the wake keyword and instead reports stop commands ("停止", "安静"...),
so a reply can be interrupted without waiting for segmented ASR.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import queue
import threading
import time

from loguru import logger

from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    InputAudioRawFrame,
    InterruptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor


class KwsWakeProcessor(FrameProcessor):
    """Observe microphone frames and report wake/stop keywords without consuming them."""

    _STOP_KEYWORDS = ("停止", "停下", "停一下", "安静", "住手", "别说了", "不要说了")

    def __init__(
        self,
        *,
        model_dir: str,
        keywords_file: str,
        threshold: float,
        score: float,
        on_keyword,
        is_idle,
        is_action_active=None,
        on_stop_keyword=None,
        on_pause_keyword=None,
        on_resume_keyword=None,
        stop_keywords: tuple[str, ...] | None = None,
        name: str = "KwsWake",
    ):
        super().__init__(name=name)
        self._model_dir = Path(model_dir).expanduser()
        self._keywords_file = Path(keywords_file).expanduser()
        self._threshold = float(threshold)
        self._score = float(score)
        self._on_keyword = on_keyword
        self._is_idle = is_idle
        self._is_action_active = is_action_active or (lambda: False)
        self._on_stop_keyword = on_stop_keyword
        self._on_pause_keyword = on_pause_keyword
        self._on_resume_keyword = on_resume_keyword
        self._stop_keywords = tuple(stop_keywords or self._STOP_KEYWORDS)
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=100)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._failed = False
        self._bot_speaking = False
        self._enabled = True
        self._last_stop_at = 0.0
        self._last_pause_at = 0.0
        self._last_resume_at = 0.0

    def _start_worker(self):
        if self._thread is not None or self._failed:
            return
        self._loop = asyncio.get_running_loop()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="kws-wake",
        )
        self._thread.start()

    async def process_frame(self, frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, BotStartedSpeakingFrame):
            self._bot_speaking = True
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._bot_speaking = False
        if isinstance(frame, InputAudioRawFrame):
            self._start_worker()
            if self._enabled and self._thread is not None and (
                    self._is_idle() or self._bot_speaking or self._is_action_active()
                ):
                self._enqueue(frame.audio)
        await self.push_frame(frame, direction)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        if not self._enabled:
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break

    def _enqueue(self, audio: bytes):
        try:
            self._queue.put_nowait(audio)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(audio)
            except queue.Full:
                pass

    def _notify(self, keyword: str):
        if not self._enabled or not keyword:
            return
        action_active = self._is_action_active()
        if (any(stop in keyword for stop in self._stop_keywords)
                and (self._bot_speaking or action_active)):
            now = time.monotonic()
            if now - self._last_stop_at < 1.0:
                return
            self._last_stop_at = now
            logger.info("KWS 停止词命中：{}", keyword)
            asyncio.create_task(self._emit_interruption(keyword))
            return
        # Pause/resume are only accepted while a motion is running and the
        # speaker is not playing (so a TTS echo saying '继续' cannot pause it).
        if action_active and not self._bot_speaking:
            if "暂停" in keyword and self._on_pause_keyword is not None:
                now = time.monotonic()
                if now - self._last_pause_at < 1.0:
                    return
                self._last_pause_at = now
                logger.info("KWS 暂停词命中：{}", keyword)
                asyncio.create_task(self._emit_pause(keyword))
                return
            if "继续" in keyword and self._on_resume_keyword is not None:
                now = time.monotonic()
                if now - self._last_resume_at < 1.0:
                    return
                self._last_resume_at = now
                logger.info("KWS 继续词命中：{}", keyword)
                asyncio.create_task(self._emit_resume(keyword))
                return
        if "天智" in keyword and self._is_idle() and not self._bot_speaking:
            logger.info("KWS 命中：{}", keyword)
            try:
                self._on_keyword("天智")
            except Exception:  # noqa: BLE001
                logger.exception("KWS 唤醒回调失败")

    async def _emit_interruption(self, keyword: str):
        try:
            # The pipeline callback owns the unified stop intent: broadcast
            # InterruptionFrame and cancel the active bridge request.  Fall
            # back to a local interruption when no callback was supplied.
            if self._on_stop_keyword is not None:
                await self._on_stop_keyword(keyword)
                return
            await self.broadcast_frame(InterruptionFrame)
        except Exception:  # noqa: BLE001
            logger.exception("KWS 停止词广播打断失败：{}", keyword)

    async def _emit_pause(self, keyword: str):
        try:
            await self._on_pause_keyword(keyword)
        except Exception:  # noqa: BLE001
            logger.exception("KWS 暂停回调失败")

    async def _emit_resume(self, keyword: str):
        try:
            await self._on_resume_keyword(keyword)
        except Exception:  # noqa: BLE001
            logger.exception("KWS 继续回调失败")

    def _run(self):
        try:
            import numpy as np
            import sherpa_onnx

            model = self._model_dir
            spotter = sherpa_onnx.KeywordSpotter(
                tokens=str(model / "tokens.txt"),
                encoder=str(model / "encoder-epoch-99-avg-1-chunk-16-left-64.int8.onnx"),
                decoder=str(model / "decoder-epoch-99-avg-1-chunk-16-left-64.int8.onnx"),
                joiner=str(model / "joiner-epoch-99-avg-1-chunk-16-left-64.int8.onnx"),
                num_threads=2,
                max_active_paths=8,
                keywords_file=str(self._keywords_file),
                keywords_score=self._score,
                keywords_threshold=self._threshold,
                num_trailing_blanks=1,
                provider="cpu",
            )
            stream = spotter.create_stream()
            logger.info("KWS 就绪：{}", self._keywords_file)
        except Exception:  # noqa: BLE001
            self._failed = True
            logger.exception("KWS 加载失败，继续使用 ASR 文本唤醒")
            return

        while not self._stop.is_set():
            try:
                audio = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if audio is None:
                break
            try:
                samples = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
                if not samples.size:
                    continue
                stream.accept_waveform(16000, samples)
                while spotter.is_ready(stream):
                    spotter.decode_stream(stream)
                result = spotter.get_result(stream)
                if result:
                    spotter.reset_stream(stream)
                    if self._loop is not None:
                        self._loop.call_soon_threadsafe(self._notify, result)
            except Exception:  # noqa: BLE001
                logger.exception("KWS 处理失败")
                try:
                    spotter.reset_stream(stream)
                except Exception:  # noqa: BLE001
                    pass
        logger.info("KWS 已停止")

    async def cleanup(self):
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread is not None:
            await asyncio.to_thread(self._thread.join, 2.0)
            self._thread = None
        await super().cleanup()
