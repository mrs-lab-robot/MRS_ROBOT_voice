# XVF3800 语音助手常驻服务

## 功能
说「你好」→ 喇叭回答「我在」→ 说「今天天气怎么样」→ 喇叭回答「晴天」
（问其它内容则原样回放你说的那句话）

## 服务管理
```bash
export XDG_RUNTIME_DIR=/run/user/1003
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1003/bus

systemctl --user status xvf3800-voice     # 状态
systemctl --user restart xvf3800-voice    # 重启
systemctl --user stop xvf3800-voice       # 停止
systemctl --user is-enabled xvf3800-voice # 是否开机自启
tail -f /tmp/voice.log                    # 实时日志
```
- 已 `enable`，并 `loginctl enable-linger`（开机未登录也会启动）
- 服务文件：`~/.config/systemd/user/xvf3800-voice.service`
- 崩溃自动重启（Restart=always, RestartSec=3）

## 技术栈（全部离线）
| 环节 | 方案 | 位置 |
|---|---|---|
| 唤醒词 | sherpa-onnx KWS zipformer-wenetspeech 3.3M（int8） | `~/sherpa/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01/` |
| 识别 | sherpa-onnx SenseVoice（int8, 229MB） | `~/sherpa/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/` |
| 播报 | sherpa-onnx VITS melo-tts-zh_en（163MB，44100Hz） | `~/sherpa/vits-melo-tts-zh_en/` |

唤醒词定义：`~/sherpa/kws_keywords.txt`
```
n ǐ h ǎo @你好
```
（格式：拼音 token 序列 `@中文文本`，可加多行定义多个唤醒词）

## 改回答内容
编辑 `~/respeaker_fw/voice_service.py` 顶部：
```python
WAKE_ACK = "我在"              # 唤醒应答
WEATHER_WORDS = ("天气", "气温", ...)   # 命中这些词就答天气
WEATHER_ANSWER = "晴天"        # 天气回答
CMD_SECS = 5.0                 # 唤醒后录音时长
```
改完 `systemctl --user restart xvf3800-voice`。

## 音频链路要点（踩过的坑）
1. **必须用 48kHz 采集，程序内 3:1 抽取降到 16k** 给 KWS/ASR；不要用 `plughw` 直接转 16k（音质损失、人声发闷）。
2. **回放用 48k 原始音频**，比转码后的 16k 清晰得多。
3. **TTS 播完再录音**，播放期间的数据全部丢弃（drain），否则"我在"会被录进回放里。
4. **输出路由必须是处理后波束**：
   `xvf_host.py AUDIO_MGR_OP_L --values 6 3` / `AUDIO_MGR_OP_R --values 6 3` + `SAVE_CONFIGURATION --values 1`
   否则录到的全是底噪，KWS 和 ASR 都不会工作。

## 实测日志（2026-11-23）
```
[15:30:19] 唤醒: 你好
[15:30:19] TTS「我在」0.53s
[15:30:25] 识别: 今天天气怎么样？ (5.0s)
[15:30:25] 命中天气 -> 回答「晴天」
[15:30:25] TTS「晴天」0.37s
```
耗时：KWS 实时；TTS 合成 0.15s；ASR 约 0.2s。
