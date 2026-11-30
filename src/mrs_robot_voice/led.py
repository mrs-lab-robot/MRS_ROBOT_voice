"""XVF3800 灯环状态反馈（唤醒蓝 / 监听绿 / 播报黄）。

通过子进程调 `xvf_host.py`（系统 Python 才有 pyusb），并用 `asyncio.to_thread`
放到线程里，避免阻塞语音流水线。失败静默，不影响对话。
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import threading

XVF_SCRIPT = os.path.expanduser("~/respeaker_44mm_firmware/xvf_host.py")
PYTHON = "/usr/bin/python3"

LED_WAKE = 0x0066FF      # 唤醒
LED_LISTEN = 0x00FF66    # 监听中
LED_SPEAK = 0xFFAA00     # 播报中

_enabled = os.environ.get("MRS_LED_FEEDBACK", "1") != "0"
_lock = threading.Lock()
_snapshot: tuple[int, int] | None = None


def _read_sync(name: str) -> int | None:
    if not os.path.isfile(XVF_SCRIPT):
        return None
    try:
        result = subprocess.run(
            [PYTHON, XVF_SCRIPT, name], capture_output=True, text=True, timeout=5,
        )
        match = re.search(rf"{re.escape(name)}:\s*\[?\s*(0x[0-9A-Fa-f]+|\d+)", result.stdout)
        if result.returncode == 0 and match:
            return int(match.group(1), 0)
    except Exception:  # noqa: BLE001
        pass
    return None


def _set_sync(rgb: int) -> None:
    if not os.path.isfile(XVF_SCRIPT):
        return
    try:
        subprocess.run([PYTHON, XVF_SCRIPT, "LED_EFFECT", "--values", "3"],
                       capture_output=True, timeout=5)
        subprocess.run([PYTHON, XVF_SCRIPT, "LED_COLOR", "--values", "0x%06X" % rgb],
                       capture_output=True, timeout=5)
    except Exception:  # noqa: BLE001
        pass


def _wake_sync() -> None:
    global _snapshot
    with _lock:
        effect = _read_sync("LED_EFFECT")
        color = _read_sync("LED_COLOR")
        _snapshot = (effect, color) if effect is not None and color is not None else None
        _set_sync(LED_WAKE)


def _restore_sync(clear_snapshot: bool) -> None:
    global _snapshot
    with _lock:
        snapshot = _snapshot
        if clear_snapshot:
            _snapshot = None
        if snapshot is None or not os.path.isfile(XVF_SCRIPT):
            return
        effect, color = snapshot
        try:
            subprocess.run([PYTHON, XVF_SCRIPT, "LED_EFFECT", "--values", str(effect)],
                           capture_output=True, timeout=5)
            subprocess.run([PYTHON, XVF_SCRIPT, "LED_COLOR", "--values", "0x%06X" % color],
                           capture_output=True, timeout=5)
        except Exception:  # noqa: BLE001
            pass


async def wake_led() -> None:
    """Save the current ambience and show the blue wake state."""
    if _enabled:
        try:
            await asyncio.to_thread(_wake_sync)
        except Exception:  # noqa: BLE001
            pass


async def restore_led(*, clear_snapshot: bool = False) -> None:
    """Restore the ambience captured when the wake phrase was detected."""
    if _enabled:
        try:
            await asyncio.to_thread(_restore_sync, clear_snapshot)
        except Exception:  # noqa: BLE001
            pass


async def set_led(rgb: int) -> None:
    """异步设置灯环颜色（不阻塞事件循环）。"""
    if not _enabled:
        return
    try:
        await asyncio.to_thread(_set_sync, rgb)
    except Exception:  # noqa: BLE001
        pass


# ── 麦克风增益（播报期间关麦，防自问自答）──────────────────
MIC_GAIN_DEFAULT = float(os.environ.get("MRS_MIC_GAIN", "110"))


def _set_gain_sync(gain: float) -> None:
    if not os.path.isfile(XVF_SCRIPT):
        return
    try:
        subprocess.run(
            [PYTHON, XVF_SCRIPT, "AUDIO_MGR_MIC_GAIN", "--values", str(gain)],
            capture_output=True, timeout=5,
        )
    except Exception:  # noqa: BLE001
        pass


async def set_mic_gain(gain: float) -> None:
    """异步设置 XVF3800 前置增益。gain=0 即硬件静音。"""
    try:
        await asyncio.to_thread(_set_gain_sync, gain)
    except Exception:  # noqa: BLE001
        pass


async def mute_mic() -> None:
    await set_mic_gain(0.0)


async def unmute_mic() -> None:
    await set_mic_gain(MIC_GAIN_DEFAULT)
