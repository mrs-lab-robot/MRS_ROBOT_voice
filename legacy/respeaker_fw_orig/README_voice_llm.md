# MRS 语音助手（大模型对话版）

## 架构

```
ReSpeaker XVF3800 (48kHz) ──arecord──► KWS 唤醒词「天智你好」
                                        │
                                        ▼
                              喇叭(USB音箱) 说「我在」
                                        │
                                        ▼
                          录 5 秒 ──► SenseVoice 识别
                                        │
                                        ▼
                      本地 Qwen2.5-7B (127.0.0.1:8765)
                                        │
                        ┌───────────────┴───────────────┐
                        ▼                               ▼
              edge-tts 温柔女声播报            action ≠ none 时写
              (zh-CN-XiaoxiaoNeural, -8%)      /tmp/openflex_voice_cmd.json
                                                        │
                                                        ▼
                                            MRS 控制台(每 500ms 轮询)
                                            执行 CAN / 整机 / VR / LED
```

## 三个组件

| 组件 | 文件 | 运行方式 | 说明 |
|---|---|---|---|
| 大模型服务 | `~/respeaker_fw/llm_service.py` | `systemctl --user`（**开机自启**） | Qwen2.5-7B-Instruct **4bit**，日常**不加载**，用时 3.1s 载入，显存 5.9GB |
| 语音助手 | `~/respeaker_fw/voice_assistant.py` | 控制台「启动语音控制」按钮 | KWS + ASR + LLM + TTS |
| 控制台集成 | `openflex_gui/pages/control_page.py` | MRS 控制台 | 灯效栏 + 指令执行 |

## 大模型：按需加载，平时不占显存

**实测数据对比**

| 方案 | 显存 | 加载耗时 | 速度 | 备注 |
|---|---|---|---|---|
| fp16 常驻（旧） | 15.2 GB | 4 s | 53 tok/s | 一直占着 |
| **4bit 预量化 + 按需加载（现用）** | **0（空闲）/ 5.9 GB（对话时）** | **3.1 s** | 24–60 tok/s | 空闲 180 s 自动释放 |

**工作方式**
- 服务启动后只开 HTTP，模型不加载 → 显存 24 MB
- 语音助手在**听到唤醒词的瞬间**调用 `POST /warmup`，用「我在」播报 + 5 秒录音的时间把模型加载完（3.1 秒，用户无感）
- 空闲 180 秒自动卸载，显存归还给 VLA 推理

**预量化模型**：`~/openflex_all/openflex_models/Qwen2.5-7B-Instruct-4bit`（5.5 GB，一次性生成，加载比现场量化快 4.5 倍）

```bash
# 手动控制
curl -s http://127.0.0.1:8765/health          # 看 loaded / loading
curl -s -X POST http://127.0.0.1:8765/warmup  # 预热
curl -s -X POST http://127.0.0.1:8765/unload  # 立即释放显存
```

**调参**（改 `/etc/systemd/system` 环境或 service 的 Environment）：
- `MRS_LLM_IDLE_UNLOAD=180` 空闲卸载秒数（0 = 不卸载）
- `MRS_LLM_4BIT=0` 改回 fp16
- `MRS_LLM_MODEL=<路径>` 换模型

## 服务管理

```bash
export XDG_RUNTIME_DIR=/run/user/1003
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1003/bus

systemctl --user status xvf3800-llm      # 大模型服务状态
systemctl --user restart xvf3800-llm     # 重启（改代码后）
tail -f /tmp/llm.log                     # 大模型日志
```

## 语音助手

**GUI 启动**：整机控制页 → 语音控制卡片 → 「启动语音控制」
（会自动选中 reSpeaker XVF3800 麦克风 + USB2.0 音箱）

**命令行启动**：
```bash
~/anaconda3/envs/gr00t16/bin/python ~/respeaker_fw/voice_assistant.py \
    --log /tmp/openflex_voice.jsonl
# 可选参数：
#   --no-wake            不用唤醒词，一直听
#   --voice zh-CN-XiaoyiNeural   换音色
#   --cmd-secs 6         唤醒后录音时长
```

日志：`/tmp/openflex_voice.jsonl`（每轮问答的 text/reply/action）

## 可用的语音控制

说「**天智你好**」唤醒，然后直接说指令：

| 说法示例 | 动作 |
|---|---|
| 启动整机控制 / 开始整机 | bringup_start |
| 停止整机 | bringup_stop |
| 启用全部 CAN / 打开总线 | enable_can |
| 禁用 CAN | disable_can |
| 启动 VR / 开始遥操作 | vr_start |
| 停止 VR | vr_stop |
| 检查一下设备状态 | status |
| 把灯换成彩虹色 / 呼吸灯 / 关灯 / 跟随说话方向 / 环形 | led_rainbow / led_breath / led_off / led_doa / led_ring |
| 灯调亮一点 / 调暗一点 | led_bright / led_dim |

### 全控制台动作（2026-11-24 扩展）

**传感启动页**
| 说法 | action |
|---|---|
| 启动相机 / 关闭相机 | camera_start / camera_stop |
| 启动雷达 / 把雷达关掉 | lidar_start / lidar_stop |
| 启动触觉 / 停止触觉 | tactile_start / tactile_stop |
| 启动图传 / 停止图传 | video_start / video_stop |
| 启动定位 / 停止定位 | locate_start / locate_stop |

**数据采集页**
| 开始采集 / 停止采集 | collect_start / collect_stop |
| 全部关闭 | shutdown_all |

**模型推理页**
| 开始推理 / 暂停推理 / 继续推理 / 停止推理 | infer_start / infer_pause / infer_resume / infer_stop |
| 遥操作接管 | infer_takeover |

**模型训练页**
| 开始训练 / 停止训练 / 检查训练环境 | train_start / train_stop / train_env |

支持两种语序（"启动相机"/"相机开一下"，"停止图传"/"把雷达关掉"），由规则兜底统一处理。

其它问题走大模型自由对话（天气问题固定回答"今天是晴天…"）。

## 灯效栏（GUI）

语音控制卡片底部新增：
**灯效 [关闭/呼吸/彩虹/单色/跟随说话方向/环形] [应用] [提亮] [调暗]**
通过 `~/respeaker_44mm_firmware/xvf_host.py` 控制（用 `/usr/bin/python3`，需 pyusb）。

## 关键实现细节

1. **采集用 ALSA 直连**（`arecord -D plughw:<card>,0`），48kHz；不要用 PulseAudio 的 parec（回声灵敏度差）。
2. **TTS 播报期间把麦克风数据 drain 掉**，否则"我在"会被录进后续录音。
3. **控制指令双保险**：大模型输出 JSON 的 action，失败时用关键词规则兜底（`RULE_ACTIONS`）。
4. **指令文件消费即删除**，避免重复执行。
5. 唤醒词定义：`~/sherpa/kws_keywords.txt`（当前 `t iān zh ì n ǐ h ǎo @天智你好`，旧版备份 `.bak`）。格式是「拼音声母+韵母 token 序列 @中文」，改完需重启语音助手。

## 8 项增强功能状态（2026-11-24 实测）

| 功能 | 状态 | 说明 |
|---|---|---|
| 硬件 VAD | ✅ 已启用 | 轮询 `DOA_VALUE` 第二个字段判断是否有人说话，失败时回退能量阈值 |
| 自动断句 | ✅ 已启用 | 静音 0.75s 自动结束录音，实测一句话 3.5–4.6 秒收尾，比固定 5 秒更快 |
| 打断播报 | ⛔ 已按用户要求移除 | 播报期间只丢弃自听数据，不再中途打断 |
| 危险操作二次确认 | ✅ 已实现 | 停止整机/关闭全部/禁用 CAN/停止 VR/训练/推理 会先播报"确定要…吗"，听到"确定/好/是"才执行 |
| 状态语音播报 | ✅ 已实现 | 问"电量多少"直接查 ROS `/battery_state` 播报百分比 |
| 免唤醒直达 | ✅ 已验证 | 说"停止"或"住手"无需唤醒词，直接执行 `shutdown_all` 并播报"已紧急停止" |
| 功放使能 GPIO | ❌ 固件不支持 | 穷尽 16+ 种 (port,pin,write-order) 组合，`GPO_READ_VALUES` 始终不变，v2.1.1 固件下 GPO 写入不可用 |
| AEC 参数调优 | ✅ 已应用并存 flash | `AEC_PCD_COUPLINGI` -1.0→**0.5**（启用 PCD 回波耦合抑制）、`PP_DTSENSITIVE` 0→**2**（改善双讲） |

## 关键实测结论（重要）

**1. 音量是唤醒的决定性变量**

扬声器音量 100% 时，TTS 合成的唤醒词无法被 KWS 捕获；**调到 150% 后可稳定唤醒**。原因是 XVF3800 的 AGC 在安静环境把增益压得很低（心跳日志显示静音 RMS 仅 22–80），TTS 语音本身电平又偏低，到麦克风处的信噪比不够。

```bash
pactl set-sink-volume alsa_output.usb-Generic_USB2.0_Device_20170726905923-01.analog-stereo 150%
```

真人近距离说话时音量足够，一般不需要这么高。

**2. 唤醒与免唤醒的实测日志**

```
[14:24:55] 紧急指令「停止」-> shutdown_all          ← 免唤醒直达
[14:55:47] 唤醒: 天智你好
[14:56:15] 唤醒: 天智你好
[14:56:20] 识别: '把灯换成彩虹色。' (4.1s)
[14:56:21] 大模型: '好的，灯换成彩虹色啦。' action=led_rainbow
[14:56:21] 已下发控制指令: led_rainbow
```

**3. 软件测试注意**

用扬声器播放 TTS 音频做闭环测试时，效果比真人差很多（TTS 音色与真人差异大、二次录音信噪比低）。SenseVoice 曾把合成的"急停"识别成"一天"。**最终验证应以真人语音为准**。

`--debug-dump <路径>` 可把助手实际喂给 KWS 的 16k 音频存盘，便于排查。

**4. 解释器必须是 /usr/bin/python3**

`xvf_host.py` 依赖 pyusb，只有系统 python 装了；`gr00t16` 环境没有。GUI 里的 `VOICE_RECEIVER_PYTHON` 已改为 `/usr/bin/python3`。

## 注意

- 大模型常驻占 **15.2GB 显存**。若要做 VLA 推理（pi0.5/GR00T），需先停掉：
  `systemctl --user stop xvf3800-llm`
- 语音助手运行时会**独占麦克风**（ALSA），其它程序无法同时录音。
- edge-tts 需要联网（微软云端合成）；断网时自动回退系统 `spd-say`。
- **PulseAudio 音量坑**：重启后 sink 音量会被重置到 **15%**，导致麦克风收不到喇叭声、KWS 完全无法唤醒。语音助手启动时已自动把 sink/source 音量拉满并解除静音。
- **card 编号会变**（重启后 reSpeaker 从 card 5 变成 card 4），所有脚本都按名字匹配，不要写死编号。
