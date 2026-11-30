"""Sherpa-onnx streaming keyword spotting as a wake-word front end.

The KWS observes the same 16 kHz mono audio that feeds the STT. When it hears
the wake keyword while the session is IDLE, it switches the Pipecat wake
strategy to AWAKE. The existing transcript-prefix gate stays in place as a
fallback, so a missed keyword can still wake through ASR text.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import queue
import threading

from loguru import logger

from pipecat.frames.frames import InputAudioRawFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor


class KwsWakeProcessor(FrameProcessor):
    """Observe microphone frames and report wake keywords without consuming them."""

    def __init__(
        self,
        *,
        model_dir: str,
        keywords_file: str,
        threshold: float,
        score: float,
        on_keyword,
        is_idle,
        name: str = "KwsWake",
    ):
        super().__init__(name=name)
        self._model_dir = Path(model_dir).expanduser()
        self._keywords_file = Path(keywords_file).expanduser()
        self._threshold = float(threshold)
        self._score = float(score)
        self._on_keyword = on_keyword
        self._is_idle = is_idle
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=100)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._failed = False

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
        if isinstance(frame, InputAudioRawFrame):
            self._start_worker()
            if self._thread is not None and self._is_idle():
                try:
                    self._queue.put_nowait(frame.audio)
                except queue.Full:
                    try:
                        self._queue.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        self._queue.put_nowait(frame.audio)
                    except queue.Full:
                        pass
        await self.push_frame(frame, direction)

    def _notify(self, keyword: str):
        if not self._is_idle():
            return
        logger.info("KWS 命中：{}", keyword)
        try:
            self._on_keyword("天智")
        except Exception:  # noqa: BLE001
            logger.exception("KWS 唤醒回调失败")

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
                    if "天智" in result:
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
