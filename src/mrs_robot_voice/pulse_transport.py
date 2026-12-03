"""基于 PulseAudio（parec / paplay）的本地音频传输。

为什么不用官方 `LocalAudioTransport`：
    官方走 PortAudio。本机上 PortAudio 只能看到 ALSA/OSS 两个 host API，而
    reSpeaker XVF3800 的采集通道被 PulseAudio 独占，PortAudio 枚举到的是
    `in=0`；强行打开要么报错，要么读到全零（实测各种采样率/声道组合都是零）。
    同一时刻 `parec` 经 PulseAudio 路由采集完全正常（RMS 数百），所以改成
    用子进程读写 PulseAudio，绕开 PortAudio。

双流模式（`dual_stream=true`）：
    XVF3800 的 USB 2 通道可以分别路由。L 通道保持 category 7（ASR 波束），
    继续喂 STT；R 通道设为 category 6（语音通信路径），回声抑制更强，单独
    跑一个 VAD 作为“播报中插话”的中断信号。R 通道不进入主流水线。
"""

from __future__ import annotations

import asyncio
import os
import threading
import time

from loguru import logger

from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    EndFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    StartFrame,
    TTSStartedFrame,
)
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import BaseTransport, TransportParams


class PulseAudioParams(TransportParams):
    """PulseAudio 子进程传输参数。"""

    input_device: str | None = None      # PulseAudio source 名；None=默认源
    output_device: str | None = None     # PulseAudio sink 名；None=默认汇
    input_sample_rate: int = 16000
    dual_stream: bool = False           # L=ASR，R=打断评分

    def __init__(self, **kwargs):
        # 官方 LocalAudioTransport 也是显式打开这两项；漏掉的话输入帧不会进流水线
        kwargs.setdefault("audio_in_enabled", True)
        kwargs.setdefault("audio_out_enabled", True)
        super().__init__(**kwargs)


class PulseAudioInputTransport(BaseInputTransport):
    """用 parec 采集，按 20ms 一块推入流水线。"""

    _params: PulseAudioParams

    def __init__(self, params: PulseAudioParams):
        super().__init__(params)
        self._proc = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._rate = params.input_sample_rate
        self._dual = bool(params.dual_stream)
        self._barge_analyzer = None
        self._barge_params = None
        self._barge_queue: asyncio.Queue | None = None
        self._barge_task: asyncio.Task | None = None
        self._barge_active = False
        self._barge_handler = None
        self._bot_speaking = False
        self._bot_speaking_since = 0.0
        self._last_barge_at = 0.0

    async def start(self, frame: StartFrame):
        await super().start(frame)
        self._loop = asyncio.get_running_loop()
        channels = 2 if self._dual else 1
        cmd = [
            "parec", "--format=s16le", f"--rate={self._rate}",
            f"--channels={channels}", "--raw", "--latency-msec=60",
        ]
        if self._params.input_device:
            cmd.append(f"--device={self._params.input_device}")
        self._stop.clear()
        # 用同步 Popen：读流发生在普通线程里，不能被 asyncio 的子进程流阻塞
        import subprocess
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        logger.info("PulseAudio 采集启动：{} @ {}Hz{}",
                    self._params.input_device or "(默认源)", self._rate,
                    "（双流 L=ASR/R=打断）" if self._dual else "")
        if self._dual:
            from pipecat.audio.vad.silero import SileroVADAnalyzer
            from pipecat.audio.vad.vad_analyzer import VADParams

            self._barge_params = VADParams(
                confidence=0.8, start_secs=0.2, stop_secs=0.4, min_volume=0.06,
            )
            self._barge_analyzer = await asyncio.to_thread(
                SileroVADAnalyzer, params=self._barge_params,
            )
            self._barge_analyzer.set_sample_rate(self._rate)
            self._barge_queue = asyncio.Queue(maxsize=64)
            self._barge_task = asyncio.create_task(self._barge_worker())
            logger.info("双流打断已启用：R=category 6，VAD 门限 0.02")
        self._thread = threading.Thread(target=self._reader, daemon=True, name="pulse-mic")
        self._thread.start()
        await self.set_transport_ready(frame)

    def _reader(self) -> None:
        """阻塞读 parec 输出（在独立线程），20ms 一块推给流水线。"""
        import numpy as _np

        channels = 2 if self._dual else 1
        block = int(self._rate * 0.02) * 2 * channels
        n = 0
        while not self._stop.is_set() and self._proc and self._proc.stdout:
            try:
                data = self._proc.stdout.read(block)
            except Exception:  # noqa: BLE001
                break
            if not data:
                break
            if len(data) < block:
                continue
            n += 1
            if self._dual:
                samples = _np.frombuffer(data, dtype=_np.int16)
                if samples.size % channels:
                    continue
                samples = samples.reshape(-1, channels)
                left = samples[:, 0].tobytes()
                right = samples[:, 1].tobytes()
                frame = InputAudioRawFrame(audio=left, sample_rate=self._rate, num_channels=1)
                if self._bot_speaking and self._barge_queue is not None and self._loop is not None:
                    try:
                        self._loop.call_soon_threadsafe(self._offer_barge, right)
                    except Exception:  # noqa: BLE001
                        pass
            else:
                frame = InputAudioRawFrame(audio=data, sample_rate=self._rate, num_channels=1)
            if n % 100 == 0:      # 每 2 秒打一次电平（仅 DEBUG 级别，正常运行时看不到）
                x = _np.frombuffer(frame.audio, dtype=_np.int16).astype(_np.float32)
                rms = float(_np.sqrt(_np.mean(x ** 2))) if x.size else 0.0
                logger.debug("采集中：已推 {} 帧，当前 RMS={:.0f}", n, rms)
            if self._loop is not None and not self._loop.is_closed():
                try:
                    asyncio.run_coroutine_threadsafe(self.push_audio_frame(frame), self._loop)
                except Exception:  # noqa: BLE001
                    break

    def _offer_barge(self, audio: bytes) -> None:
        queue_ = self._barge_queue
        if queue_ is None:
            return
        try:
            queue_.put_nowait(audio)
        except asyncio.QueueFull:
            try:
                queue_.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                queue_.put_nowait(audio)
            except asyncio.QueueFull:
                pass

    def set_barge_in_handler(self, handler) -> None:
        """Register an async callback fired on a barge-in onset."""
        self._barge_handler = handler

    def set_bot_speaking(self, speaking: bool) -> None:
        """Enable/disable the R-channel barge-in detector."""
        speaking = bool(speaking)
        if speaking == self._bot_speaking:
            return
        self._bot_speaking = speaking
        if speaking:
            self._bot_speaking_since = time.monotonic()
        if not speaking:
            self._barge_active = False
            self._last_barge_at = 0.0
            self._bot_speaking_since = 0.0
            if self._barge_analyzer is not None and self._barge_params is not None:
                self._barge_analyzer.set_params(self._barge_params)
            queue_ = self._barge_queue
            if queue_ is not None:
                while not queue_.empty():
                    try:
                        queue_.get_nowait()
                    except asyncio.QueueEmpty:
                        break

    async def _barge_worker(self) -> None:
        from pipecat.audio.vad.vad_analyzer import VADState

        while True:
            audio = await self._barge_queue.get()
            if audio is None:
                break
            if not self._bot_speaking:
                continue
            # Ignore the onset of the robot's own playback.  The first few
            # hundred milliseconds of TTS are the most likely to leak past
            # AEC and would otherwise interrupt every reply immediately.
            if time.monotonic() - self._bot_speaking_since < 0.8:
                continue
            try:
                state = await self._barge_analyzer.analyze_audio(audio)
            except Exception:  # noqa: BLE001
                logger.exception("双流打断 VAD 失败")
                continue
            if state == VADState.SPEAKING and not self._barge_active:
                now = time.monotonic()
                if now - self._last_barge_at < 1.0:
                    self._barge_active = True
                    continue
                self._last_barge_at = now
                self._barge_active = True
                logger.info("双流 R 通道检测到开口")
                handler = self._barge_handler
                if handler is not None:
                    try:
                        await handler()
                    except Exception:  # noqa: BLE001
                        logger.exception("双流打断回调失败")
            elif state == VADState.QUIET:
                self._barge_active = False

    async def _stop_barge(self) -> None:
        task = self._barge_task
        self._barge_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        queue_ = self._barge_queue
        if queue_ is not None:
            try:
                queue_.put_nowait(None)
            except asyncio.QueueFull:
                pass

    async def stop(self, frame: EndFrame):
        await self._stop_barge()
        self._shutdown()
        await super().stop(frame)

    async def cleanup(self):
        await self._stop_barge()
        self._shutdown()
        await super().cleanup()

    def _shutdown(self) -> None:
        self._stop.set()
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass


class PulseAudioOutputTransport(BaseOutputTransport):
    """用 paplay 播放；采样率变化时自动重启 paplay。"""

    _params: PulseAudioParams

    def __init__(self, params: PulseAudioParams):
        super().__init__(params)
        self._proc = None
        self._rate = 0
        self._lock = asyncio.Lock()
        self._playback_deadline = 0.0
        self._write_failure_logged = False
        self._open_time = 0.0
        # After an interruption, keep discarding the current utterance's
        # remaining audio frames until a new BotStartedSpeakingFrame arrives.
        # Without this, TTS frames already queued keep reopening paplay and
        # the "interrupted" long reply continues to play.
        self._discard_audio = False
        self._discard_logged = False
        self._discard_since = 0.0
        self._last_generation = None
        self._discard_generation = None

    async def process_frame(self, frame, direction):
        if isinstance(frame, InterruptionFrame):
            self.interrupt()
        elif isinstance(frame, (BotStartedSpeakingFrame, TTSStartedFrame)):
            # A new TTS utterance is starting; stop dropping the previous
            # interrupted utterance's audio frames.
            self._discard_audio = False
            self._discard_logged = False
            self._discard_since = 0.0
            self._discard_generation = None
        await super().process_frame(frame, direction)

    def _set_sink_level(self) -> None:
        """Keep the output sink audible.

        module-stream-restore can restore a saved 10%/-60 dB device volume
        after a stream disconnects; the reply then plays into a silent sink.
        Re-assert the level before each paplay instance.
        """
        sink = os.environ.get("PULSE_SINK", "")
        if not sink:
            return
        import subprocess
        try:
            subprocess.run(
                ["pactl", "set-sink-mute", sink, "0"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
            )
            subprocess.run(
                ["pactl", "set-sink-volume", sink, "80%"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
            )
        except Exception:  # noqa: BLE001
            pass

    async def start(self, frame: StartFrame):
        await super().start(frame)
        await self.set_transport_ready(frame)

    def _open(self, rate: int) -> None:
        import subprocess

        self._set_sink_level()

        if self._proc is not None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
                self._proc.terminate()
            except Exception:  # noqa: BLE001
                pass
        cmd = [
            "paplay", "--raw", "--format=s16le", f"--rate={rate}",
            "--channels=1", "--stream-name=mrs-robot-voice",
        ]
        if self._params.output_device:
            cmd.extend(["--device", self._params.output_device])
        self._proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        self._rate = rate
        self._playback_deadline = 0.0
        self._write_failure_logged = False
        self._open_time = time.monotonic()
        logger.info("paplay 启动：rate={} sink={}", rate,
                    os.environ.get("PULSE_SINK", "(default)"))

    async def write_audio_frame(self, frame: OutputAudioRawFrame) -> bool:
        if not frame.audio:
            return True
        generation = getattr(frame, "mrs_tts_generation", None)
        if generation is not None:
            self._last_generation = generation
            if (self._discard_generation is not None
                    and generation != self._discard_generation):
                # A new TTS utterance, even if it starts quickly after the
                # interruption, must not inherit the old discard state.
                self._discard_audio = False
                self._discard_logged = False
                self._discard_since = 0.0
                self._discard_generation = None
        if self._discard_audio:
            # TTSStartedFrame normally clears this, but keep a safety valve:
            # if the frame was missed, a new utterance arriving after a pause
            # must still be audible.
            if time.monotonic() - self._discard_since > 0.35:
                self._discard_audio = False
                self._discard_logged = False
            else:
                if not self._discard_logged:
                    logger.info("丢弃打断后的残留播报音频")
                    self._discard_logged = True
                return True
        async with self._lock:
            if self._proc is None or self._rate != frame.sample_rate:
                self._open(frame.sample_rate)
            try:
                assert self._proc is not None and self._proc.stdin is not None
                self._proc.stdin.write(frame.audio)
                self._proc.stdin.flush()
                # paplay consumes a pipe asynchronously.  Pipecat's stop frame
                # therefore means that all bytes were handed to paplay, not
                # that the speaker has finished them.  Keep a local estimate so
                # callers can order microphone/action state after playback.
                bytes_per_second = max(1, frame.sample_rate * 2 * frame.num_channels)
                duration = len(frame.audio) / bytes_per_second
                self._playback_deadline = max(self._playback_deadline, time.monotonic()) + duration
            except Exception as e:  # noqa: BLE001
                if not self._write_failure_logged:
                    err = ""
                    proc = self._proc
                    if proc is not None and proc.poll() is not None:
                        try:
                            err = (proc.stderr.read() or b"").decode(
                                "utf-8", "replace").strip()
                        except Exception:  # noqa: BLE001
                            pass
                    logger.warning(
                        "paplay 写入失败：{}；PULSE_SINK={}；paplay 输出={}",
                        e, os.environ.get("PULSE_SINK", "(unset)"), err or "无",
                    )
                    self._write_failure_logged = True
                return False
        return True

    async def wait_until_idle(self, timeout: float = 10.0) -> bool:
        """Wait until audio written to paplay should have reached the speaker."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            remaining = self._playback_deadline - time.monotonic()
            if remaining <= 0:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(min(remaining, max(0.0, deadline - time.monotonic())))

    def is_playing(self) -> bool:
        """Whether the speaker still has queued audio (small tail margin)."""
        return self._proc is not None and self._playback_deadline + 0.3 > time.monotonic()

    async def stop(self, frame: EndFrame):
        self._shutdown()
        await super().stop(frame)

    async def cleanup(self):
        self._shutdown()
        await super().cleanup()

    def _shutdown(self) -> None:
        proc = self._proc
        self._proc = None
        self._playback_deadline = 0.0
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass

    def interrupt(self) -> None:
        """Stop the current paplay buffer immediately for barge-in."""
        # VAD can fire on the very first frames of the robot's own short reply
        # (e.g. "我叫天智。"). Give the utterance a small start window so an
        # echo-triggered interruption cannot swallow it; real user barge-in
        # after that still stops paplay immediately.
        if self._proc is not None and time.monotonic() - self._open_time < 0.30:
            logger.debug("忽略过早的打断：paplay 刚启动")
            return
        # Only arm discard when there is an active playback.  An interruption
        # while idle must not poison the next utterance (which used to leave
        # _discard_audio stuck forever and produced a completely silent TTS).
        if self._proc is None:
            return
        # Discard the rest of the current utterance too: TTS frames already
        # queued would otherwise reopen paplay and the long reply would keep
        # playing after the interruption.
        self._discard_audio = True
        self._discard_logged = False
        self._discard_since = time.monotonic()
        self._discard_generation = self._last_generation
        self._shutdown()


class PulseAudioTransport(BaseTransport):
    """把 PulseAudio 输入/输出封装成 Pipecat transport。"""

    def __init__(self, params: PulseAudioParams | None = None):
        super().__init__()
        self._params = params or PulseAudioParams()
        self._input = PulseAudioInputTransport(self._params)
        self._output = PulseAudioOutputTransport(self._params)

    def input(self):
        return self._input

    def output(self):
        return self._output
