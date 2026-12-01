"""基于 PulseAudio（parec / paplay）的本地音频传输。

为什么不用官方 `LocalAudioTransport`：
    官方走 PortAudio。本机上 PortAudio 只能看到 ALSA/OSS 两个 host API，而
    reSpeaker XVF3800 的采集通道被 PulseAudio 独占，PortAudio 枚举到的是
    `in=0`；强行打开要么报错，要么读到全零（实测各种采样率/声道组合都是零）。
    同一时刻 `parec` 经 PulseAudio 路由采集完全正常（RMS 数百），所以改成
    用子进程读写 PulseAudio，绕开 PortAudio。

代价：多一个「非官方组件」，换来的是能真正听到用户说话。
"""

from __future__ import annotations

import asyncio
import os
import threading
import time

from loguru import logger

from pipecat.frames.frames import EndFrame, InputAudioRawFrame, OutputAudioRawFrame, StartFrame
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import BaseTransport, TransportParams


class PulseAudioParams(TransportParams):
    """PulseAudio 子进程传输参数。"""

    input_device: str | None = None      # PulseAudio source 名；None=默认源
    output_device: str | None = None     # PulseAudio sink 名；None=默认汇
    input_sample_rate: int = 16000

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

    async def start(self, frame: StartFrame):
        await super().start(frame)
        self._loop = asyncio.get_running_loop()
        cmd = [
            "parec", "--format=s16le", f"--rate={self._rate}",
            "--channels=1", "--raw", "--latency-msec=60",
        ]
        if self._params.input_device:
            cmd.append(f"--device={self._params.input_device}")
        self._stop.clear()
        # 用同步 Popen：读流发生在普通线程里，不能被 asyncio 的子进程流阻塞
        import subprocess
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        logger.info("PulseAudio 采集启动：{} @ {}Hz", self._params.input_device or "(默认源)", self._rate)
        self._thread = threading.Thread(target=self._reader, daemon=True, name="pulse-mic")
        self._thread.start()
        await self.set_transport_ready(frame)

    def _reader(self) -> None:
        """阻塞读 parec 输出（在独立线程），20ms 一块推给流水线。"""
        import numpy as _np

        block = int(self._rate * 0.02) * 2      # 20ms，s16le 每样本 2 字节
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
            if n % 100 == 0:      # 每 2 秒打一次电平（仅 DEBUG 级别，正常运行时看不到）
                x = _np.frombuffer(data, dtype=_np.int16).astype(_np.float32)
                rms = float(_np.sqrt(_np.mean(x ** 2))) if x.size else 0.0
                logger.debug("采集中：已推 {} 帧，当前 RMS={:.0f}", n, rms)
            frame = InputAudioRawFrame(audio=data, sample_rate=self._rate, num_channels=1)
            if self._loop is not None and not self._loop.is_closed():
                try:
                    asyncio.run_coroutine_threadsafe(self.push_audio_frame(frame), self._loop)
                except Exception:  # noqa: BLE001
                    break

    async def stop(self, frame: EndFrame):
        self._shutdown()
        await super().stop(frame)

    async def cleanup(self):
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

    async def start(self, frame: StartFrame):
        await super().start(frame)
        await self.set_transport_ready(frame)

    def _open(self, rate: int) -> None:
        import subprocess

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
        if self._proc is None:
            return
        # VAD can fire on the very first frames of the robot's own short reply
        # (e.g. "我叫天智。"). Give the utterance a small start window so an
        # echo-triggered interruption cannot swallow it; real user barge-in
        # after that still stops paplay immediately.
        if time.monotonic() - self._open_time < 0.30:
            logger.debug("忽略过早的打断：paplay 刚启动")
            return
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
