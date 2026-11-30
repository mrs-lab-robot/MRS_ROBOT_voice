#!/bin/bash
# 把 ReSpeaker XVF3800 从 I2S 固件刷成 USB 固件（48kHz/2ch）
# 前提：板子已按住 Mute 上电进入 Safe Mode，dfu-util -l 能看到 2886:001a
set -e
FW="$HOME/respeaker_fw/fw_v211_48k2ch.bin"
[ -f "$FW" ] || { echo "固件不存在: $FW"; exit 1; }
echo "=== 当前 DFU 设备 ==="
dfu-util -l
echo "=== 开始烧录 (alt=1 Upgrade) ==="
dfu-util -R -e -a 1 -D "$FW"
echo "=== 烧录完成，等待设备重启 ==="
sleep 3
for i in $(seq 1 20); do
  if lsusb -d 2886:001a | grep -q .; then
    echo "设备已重新枚举:"; lsusb -d 2886:001a; break
  fi
  sleep 1
done
echo "=== 声卡列表 ==="
arecord -l
