# 唤醒词功能（ReSpeaker XVF3800）

## 功能
听到唤醒词「你好」→ 播放三声嘟嘟嘟 → 播放唤醒词后说的话

## 运行
```bash
cd ~/respeaker_fw
python3 wake_word.py              # 常驻监听
python3 wake_word.py --debug      # 打印识别文本
python3 wake_word.py --wake 小助手 --cmd-secs 6   # 换唤醒词/录制时长
```

## 后台运行
```bash
setsid nohup python3 ~/respeaker_fw/wake_word.py --debug > /tmp/wake.log 2>&1 &
tail -f /tmp/wake.log      # 看实时日志
pkill -f "wake_word.py"    # 停止
```

## 交互方式
1. 说「你好」→ 听到三声嘟嘟嘟
2. 说指令 → 系统把这句话播放出来
3. 如果连说「你好，今天天气怎么样」，会直接回放"你好"之后的部分

## 关键参数
- 识别模型：SenseVoice（sherpa-onnx），`~/sherpa/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/model.int8.onnx`
- VAD 能量阈值 `SPEECH_THR=700`（实测静音 250-400，说话 1000+）
- 唤醒后录制 `--cmd-secs`（默认 5 秒），自动裁剪首尾静音

## 依赖
```bash
pip install --user sherpa-onnx
```
模型下载：
```bash
cd ~/sherpa
curl -LO https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.tar.bz2
tar xjf sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.tar.bz2
```

## 重要：音频路由（否则识别不出来）
XVF3800 出厂/默认的输出路由可能是 `[8,0]` / `[7,3]`，录出来全是底噪。
必须设为处理后波束：
```bash
cd ~/respeaker_44mm_firmware
python3 xvf_host.py AUDIO_MGR_OP_L --values 6 3
python3 xvf_host.py AUDIO_MGR_OP_R --values 6 3
python3 xvf_host.py SAVE_CONFIGURATION --values 1   # 存 flash，重启不丢
```

## 实测记录（2026-11-23）
- 识别「你好」成功唤醒，三声嘟嘟嘟正常
- 唤醒后说「今天天气怎么样」→ 识别准确并回放
- 识别耗时约 0.2 秒（6 秒音频，CPU）
