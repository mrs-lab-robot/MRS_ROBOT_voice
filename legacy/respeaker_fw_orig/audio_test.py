#!/usr/bin/env python3
"""ReSpeaker XVF3800 录音+播放一键测试
用法: python3 audio_test.py <录音秒数> [播放设备]
录音走 XVF3800(card 由设备名自动匹配)，播放默认走系统默认输出(USB 音箱)
"""
import subprocess, sys, re, os, time

secs = float(sys.argv[1]) if len(sys.argv) > 1 else 5.0
play_dev = sys.argv[2] if len(sys.argv) > 2 else None
wav = "/tmp/xvf3800_record_%d.wav" % int(time.time())

# 找 reSpeaker 声卡号
out = subprocess.run(["arecord", "-l"], capture_output=True, text=True).stdout
card = None
for line in out.splitlines():
    if re.search(r"reSpeaker|XVF3800|Array", line, re.I):
        m = re.search(r"card (\d+):", line)
        if m:
            card = m.group(1); print("找到录音设备:", line.strip()); break
if card is None:
    print("未找到 reSpeaker 声卡，arecord -l 输出：\n" + out); sys.exit(1)

dev = "plughw:%s,0" % card
print("录音 %.1f 秒 -> %s (设备 %s)" % (secs, wav, dev))
subprocess.run(["arecord", "-D", dev, "-c", "2", "-r", "48000", "-f", "S16_LE",
                "-d", str(int(round(secs))), wav], check=True)

import wave, audioop
w = wave.open(wav); d = w.readframes(w.getnframes())
print("录音完成: %.2f 秒, %d ch, %d Hz, RMS=%d, 峰值=%d" % (
    w.getnframes()/w.getframerate(), w.getnchannels(), w.getframerate(),
    audioop.rms(d, 2), audioop.max(d, 2)))

cmd = ["aplay"] + (["-D", play_dev] if play_dev else []) + [wav]
print("回放:", " ".join(cmd))
subprocess.run(cmd, check=True)
print("完成")
