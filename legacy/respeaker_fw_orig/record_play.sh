#!/bin/bash
# 用法: ./record_play.sh [秒数]
# 录音: reSpeaker XVF3800（按名字自动找 card）  播放: USB 音箱（按名字自动找 card），找不到则走系统默认输出
SECS=${1:-5}
MCARD=$(arecord -l | awk "/reSpeaker XVF3800/{print \$2}" | tr -d ":")
SCARD=$(aplay -l | awk "/USB2.0 Device/{print \$2}" | tr -d ":" | head -1)
[ -z "$MCARD" ] && { echo "找不到 reSpeaker 声卡"; arecord -l; exit 1; }
OUT=/tmp/xvf_rec_$(date +%H%M%S).wav
echo "录音 ${SECS}s (card $MCARD) -> $OUT"
arecord -D plughw:$MCARD,0 -c 2 -r 48000 -f S16_LE -d "$SECS" "$OUT" || exit 1
if [ -n "$SCARD" ]; then
  echo "回放 -> USB 音箱 (card $SCARD)"; aplay -D plughw:$SCARD,0 "$OUT"
else
  echo "回放 -> 系统默认输出"; aplay "$OUT"
fi
echo "OK: $OUT"
