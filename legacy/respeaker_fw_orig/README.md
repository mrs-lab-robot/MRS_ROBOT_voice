# ReSpeaker XVF3800 语音模块 — 使用说明（WYH 机）

## 硬件现状
- 板子: **ReSpeaker XVF3800 4-Mic Array（板载 XIAO ESP32S3 版本）**
- 供电/数据: **XMOS USB-C 口**（靠近 3.5mm 耳机孔那个）已连到 WYH 电脑
- XIAO 的 USB 口现在已无用途（原 I2S 桥接方案作废），可拔掉
- 喇叭: 独立 USB 音箱，系统里是 `card 4 USB2.0 Device`，也是 PulseAudio 默认输出
- 固件: 原厂 I2S 固件已换成 **USB 固件 v2.1.1 (48kHz/2ch)**
  - 校验: `python3 ~/respeaker_44mm_firmware/xvf_host.py VERSION` → `[2, 1, 1]`

## 声卡
```
arecord -l | grep -A2 reSpeaker     # 录音: card "Array [reSpeaker XVF3800 4-Mic Array]"
aplay   -l | grep -A2 reSpeaker     # 播放: 同一张卡
```
- 录音/播放都是 **2 声道 / 48000 Hz / S16_LE**
- card 编号会变，脚本里一律**按名字匹配**，别写死编号

## 录音 + 播放
```bash
# 一键: 录 5 秒再从 USB 音箱放出来
~/respeaker_fw/record_play.sh 5

# 手动
arecord -D plughw:5,0 -c 2 -r 48000 -f S16_LE -d 5 /tmp/rec.wav   # 5=实际card号
aplay   /tmp/rec.wav                      # 走默认输出 = USB 音箱
aplay -D plughw:5,0 /tmp/rec.wav          # 走板载 3.5mm / JST 功放口
```

## 控制通道（DOA / LED / AEC 参数）
已装 `python3-usb`(pyusb) 并加了 udev 规则 `/etc/udev/rules.d/99-respeaker-xvf3800.rules`（免 sudo）。
```bash
cd ~/respeaker_44mm_firmware
python3 xvf_host.py VERSION                    # 固件版本
python3 xvf_host.py DOA_VALUE                  # [角度, 是否检测到语音]
python3 xvf_host.py LED_BRIGHTNESS --values 100
python3 xvf_host.py LED_COLOR --values 0xFF0000
python3 xvf_host.py --list                     # 全部命令
python3 xvf_host.py SAVE_CONFIGURATION --values 1   # 参数存进 flash
```

## 刷回 I2S 固件（还原成出厂状态）
1. 拔掉 XMOS 的 USB 线；按住板上 **Mute** 键不放；重新插上 XMOS USB 线；红灯闪烁后松开 → Safe Mode
2. `echo 123 | sudo -S dfu-util -R -e -a 1 -D ~/respeaker_fw/i2s_master_v1.0.9_48k.bin`

## 目录说明
- `~/respeaker_fw/` — 本说明、固件、烧录/测试脚本
  - `fw_v211_48k2ch.bin` USB 固件 v2.1.1（当前使用）
  - `i2s_master_v1.0.9_48k.bin` I2S 固件（备份，用于还原）
- `~/respeaker_44mm_firmware/` — Seeed 官方 `xvf_host.py` 控制脚本 + 读 DOA 示例
- `~/respeaker_build/` — 之前那轮未完成的 XIAO I2S 串口桥接尝试（已不需要，保留备查）

## 已知现象
- 环境噪声下录音 RMS ~600，峰值 ~3200；XVF3800 自带 AGC，人声靠近说话电平会明显上升
- 板子刚刷完固件时 PulseAudio 可能仍把默认设备指到别的卡，用 `pactl info` 看默认源/出口
