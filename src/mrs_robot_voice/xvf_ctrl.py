#!/usr/bin/env python3
"""ReSpeaker XVF3800 常驻控制客户端

直接复用 ~/respeaker_44mm_firmware/xvf_host.py 的 USB 协议（ctrl_transfer），
避免每次起 Python 子进程（100ms+），从而支持实时硬件 VAD 轮询。

线程安全：内部加锁，可被 TTS 线程 / 主循环同时调用。
"""
import contextlib
import io
import sys
import threading
import time
from pathlib import Path

XVF_DIR = str(Path.home() / "respeaker_44mm_firmware")
if XVF_DIR not in sys.path:
    sys.path.insert(0, XVF_DIR)

import xvf_host  # noqa: E402

# 屏蔽 xvf_host 内部的 print 调试输出（模块级替换，不影响其它模块）
xvf_host.print = lambda *a, **k: None  # noqa: E731

# LED 效果常量
LED_OFF, LED_BREATH, LED_RAINBOW, LED_SINGLE, LED_DOA, LED_RING = 0, 1, 2, 3, 4, 5

# GPO 引脚（XVF3800 数据手册）
GPO_AMP_ENABLE = 31      # X0D31：低电平 = 使能功放
GPO_WS2812_POWER = 33    # X0D33：高电平 = 给 WS2812 供电


class XvfCtrl:
    """XVF3800 常驻控制客户端"""

    def __init__(self, retry=3, verbose=False):
        self.lock = threading.RLock()
        self.rs = None
        self.verbose = verbose
        self.retry = retry
        self._connect()

    # ── 连接管理 ──────────────────────────────────────────────
    def _connect(self):
        last = None
        for i in range(self.retry):
            try:
                # 注意：xvf_host.find() 返回的已经是 ReSpeaker 实例（main 里直接 dev.write）
                dev = xvf_host.find()
                if dev is None:
                    raise RuntimeError("未找到 XVF3800（VID 2886:001A）")
                self.rs = dev
                self._log("已连接 XVF3800")
                return
            except Exception as e:  # noqa: BLE001
                last = e
                time.sleep(0.5)
        raise RuntimeError("连接 XVF3800 失败: %s" % last)

    def _reconnect(self):
        with self.lock:
            try:
                self.rs.close()
            except Exception:
                pass
            self.rs = None
            self._connect()

    def _log(self, *a):
        if self.verbose:
            print("[xvf]", *a, flush=True)

    def _call(self, fn, *args):
        """带重连的 USB 调用"""
        with self.lock:
            try:
                return fn(*args)
            except Exception as e:  # noqa: BLE001
                self._log("USB 调用失败(%s)，重连…" % e)
                self._reconnect()
                return fn(*args)

    # ── 通用读写 ──────────────────────────────────────────────
    def read(self, name):
        return self._call(self.rs.read, name)

    def write(self, name, values):
        return self._call(self.rs.write, name, list(values))

    # ── 硬件 VAD / DOA ───────────────────────────────────────
    def doa(self):
        """返回 (角度 0-359, 是否检测到语音)"""
        r = self.read("DOA_VALUE")
        if not r or len(r) < 2:
            return (0, 0)
        return (int(r[0]), int(r[1]))

    def speech_detected(self):
        """只取硬件 VAD 标志（比读整包快一点）"""
        return self.doa()[1] == 1

    # ── LED ──────────────────────────────────────────────────
    def set_led_effect(self, mode):
        self.write("LED_EFFECT", [int(mode)])

    def set_led_brightness(self, value):
        self.write("LED_BRIGHTNESS", [max(0, min(100, int(value)))])

    def set_led_color(self, rgb):
        self.write("LED_COLOR", [int(rgb)])

    def set_led_doa_colors(self, base_rgb, doa_rgb):
        self.write("LED_DOA_COLOR", [int(base_rgb), int(doa_rgb)])

    def set_led_ring(self, colors12):
        """12 颗 WS2812 逐颗设色"""
        assert len(colors12) == 12
        self.write("LED_RING_COLOR", [int(c) for c in colors12])

    # ── GPIO（功放 / 灯带供电）──────────────────────────────
    def gpo_read(self):
        """读所有 GPO 电平：X0D11, X0D30, X0D31, X0D32, X0D33, X0D39"""
        return self.read("GPO_READ_VALUES")

    def gpo_write(self, pin, value, port=0):
        """写 GPO：先设 port/pin 索引，再写电平"""
        self.write("GPO_PORT_PIN_INDEX", [port, int(pin)])
        self.write("GPO_WRITE_VALUE", [int(value), 0])

    # ── 麦克风增益（播报时关麦，防自问自答）────────────────
    def set_mic_gain(self, gain):
        """设置麦克风前置增益（实测 0.0 完全可写，等于关麦）"""
        self.write("AUDIO_MGR_MIC_GAIN", [float(gain)])
        self._log("麦克风增益 -> %.1f" % float(gain))

    def get_mic_gain(self):
        r = self.read("AUDIO_MGR_MIC_GAIN")
        return float(r[0]) if r else None

    def mute_mic(self):
        self.set_mic_gain(0.0)

    def unmute_mic(self, gain=90.0):
        self.set_mic_gain(gain)

    def set_amp_enable(self, enable):
        """功放使能（X0D31 低电平使能）"""
        self.gpo_write(GPO_AMP_ENABLE, 0 if enable else 1)
        self._log("功放 %s" % ("开启" if enable else "关闭"))

    # ── 参数（AEC 等）───────────────────────────────────────
    def get_param(self, name):
        return self.read(name)

    def set_param(self, name, values):
        return self.write(name, values)

    def save_config(self):
        self.write("SAVE_CONFIGURATION", [1])

    def close(self):
        with self.lock:
            try:
                self.rs.close()
            except Exception:
                pass


def _demo():
    """自检：读 DOA / GPO，闪一下灯，出入功放"""
    c = XvfCtrl(verbose=True)
    print("VERSION:", c.read("VERSION"))
    print("DOA:", c.doa())
    print("GPO:", c.gpo_read())
    print("AEC_RT60:", c.read("AEC_RT60"))
    print("PP_DTSENSITIVE:", c.read("PP_DTSENSITIVE"))
    for m, n in ((LED_RAINBOW, "彩虹"), (LED_DOA, "DOA")):
        c.set_led_effect(m)
        print("LED ->", n)
        time.sleep(1.0)
    print("功放关 -> 开")
    c.set_amp_enable(False); time.sleep(0.5)
    c.set_amp_enable(True)
    print("GPO after:", c.gpo_read())


if __name__ == "__main__":
    _demo()
