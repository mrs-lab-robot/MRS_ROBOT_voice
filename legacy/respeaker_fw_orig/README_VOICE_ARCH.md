# OpenFlex 语音交互系统 · 架构说明

面向第一次接触这套系统的人，从硬件到软件、从一次对话的完整时序到每个模块的接口，
按"能照着复现和继续开发"的标准写。

---

## 1. 这套系统能做什么

对着机器人说「天智你好」，然后用自然语言下指令：

- **底盘**：往前走、后退、左移、右移、左转、右转、停下
- **头部**：点头、摇头、回正
- **手臂**：抬/放（分左右）、归位
- **夹爪**：张开/闭合（分左右）
- **控制台功能**：启停整机、CAN、VR、相机、雷达、图传、定位、采集、训练、推理、灯效
- **示教动作**：用户用 VR 录一段动作（挥手、招手等），之后用语音触发复现
- **对话**：闲聊、问电量等；没有的能力会如实说"没有这个动作"

延迟实测：说完话到机器人开口 **0.6~1.5 秒**（取决于回复是否命中 TTS 缓存）。

---

## 2. 硬件组成

| 部件 | 型号 | 作用 | 关键参数 |
|---|---|---|---|
| 语音输入 | **ReSpeaker XVF3800 4-Mic Array**（XIAO ESP32S3 版） | 四麦阵列，采集人声 | USB 固件 v2.1.1，48kHz / 2ch / S16_LE；板载**硬件 VAD**、AEC、波束成形、DOA |
| 语音输出 | USB 音箱（Generic USB2.0 Device） | 播报 TTS | 默认 sink，音量建议 50~100% |
| 计算主机 | WYH PC（`opemflex-GEM12`） | 跑 ASR/LLM/TTS/ROS 全套 | RTX 4090 48G，Ubuntu 22.04，ROS 2 Humble |
| 机器人本体 | OpenFlex 轮式双臂 | 被控对象 | 舵轮底盘（支持横移）+ 双臂 7 轴 + 平行夹爪 + 头部 2 轴 + 升降台 |
| 遥操作 | PICO VR 头显 | 示教录制、VR 遥操作 | 与主机同一局域网 |

**重要**：语音、ASR、LLM、TTS、ROS 全部跑在 **WYH 这一台机器**上，没有跨机通信。

### 硬件相关的坑（必读）

1. **声卡编号会变**：所有脚本按名字匹配（`reSpeaker XVF3800`、`USB2.0 Device`），不要写死 card 号
2. **音频路由必须配置**：`AUDIO_MGR_OP_L/R` 要设成 `6 3`（处理后波束），否则录出来全是底噪
3. **音量会被重置**：机器重启后 sink 音量可能掉到 15%，唤醒会完全失效
4. **麦克风增益**默认 90，唤醒不灵可调到 120~150（`MRS_MIC_GAIN`）

---

## 3. 总体架构

```
                    ┌─────────────────────────────────────────────┐
                    │              WYH 主机 (RTX 4090)             │
                    │                                             │
  ┌──────────┐      │  ┌──────────────────────────────────────┐   │
  │ XVF3800  │      │  │   voice_assistant.py（语音主控）      │   │
  │ 四麦阵列 │─arecord──▶│  ① KWS 唤醒  ② 录音+断句              │   │
  │ (48k/2ch)│      │  │  ③ ASR 识别  ④ 调 LLM  ⑤ 执行/播报   │   │
  └──────────┘      │  └───┬──────────┬───────────┬───────────┘   │
                    │      │HTTP      │import      │写文件         │
  ┌──────────┐      │      ▼          ▼            ▼              │
  │ USB 音箱 │◀─aplay──┌──────────┐ ┌──────────┐ ┌─────────────┐  │
  │          │      │  │llm_service│ │ voice_ros │ │ /tmp/*.json │  │
  └──────────┘      │  │Qwen2.5-7B │ │ ROS 桥    │ │ 供 GUI 读写 │  │
                    │  │ (8765)    │ │           │ └──────┬──────┘  │
                    │  └──────────┘ └─────┬─────┘        │         │
                    │                     │              ▼         │
                    │                     │      ┌──────────────┐  │
                    │                     │      │ MRS 控制台 GUI│  │
                    │                     │      │（语音卡片）   │  │
                    │                     │      └──────────────┘  │
                    └─────────────────────┼───────────────────────┘
                                          │ ROS 2 (DDS, ROS_DOMAIN_ID=2)
                                          ▼
                    ┌─────────────────────────────────────────────┐
                    │  OpenFlex 机器人                             │
                    │  /cmd_vel                        → 底盘      │
                    │  /head_forward_position_controller/commands   │
                    │  /left|right_forward_position_controller/…    │
                    │  /joint_states                   ← 关节反馈  │
                    └─────────────────────────────────────────────┘
```

---

## 4. 一次完整对话的时序

```
用户说"天智你好"
   │
   ├─▶ [KWS] sherpa-onnx 关键词检测（常驻，100ms 一帧）
   │      命中 → ①调 /warmup 预热大模型（异步）②播"嗯"③进入录音
   │
   ├─▶ [录音] arecord 48k → 每 100ms 一块
   │      判据：XVF3800 硬件 VAD（回退能量阈值）
   │      断句：连续静音 0.6s 认为说完；最长 8s
   │
   ├─▶ [ASR] 48k→16k 抽取 → SenseVoice int8 → 文本（约 0.16s）
   │
   ├─▶ [纠错] "抬启左臂"→"抬起左臂"、"假爪"→"夹爪"（近音纠错表）
   │
   ├─▶ [理解] POST http://127.0.0.1:8765/chat
   │      Qwen2.5-7B 4bit → {"reply": "...", "action": "arm_up_left"}
   │      失败回退：热词表匹配 → 正则规则表匹配
   │
   ├─▶ [执行] action 分四类：
   │      motion_*  → motion_lib 后台回放示教动作
   │      机器人动作 → voice_ros 直接发 ROS 话题
   │      控制台功能 → 写 /tmp/openflex_voice_cmd.json，GUI 轮询执行
   │      其它        → 仅对话
   │
   └─▶ [播报] edge-tts 合成 → aplay → 播报期间关麦防自问自答
```

**延迟构成**（实测）：

| 环节 | 耗时 | 说明 |
|---|---|---|
| 尾静音判定 | 0.6s | 不能更短，否则断句会切碎 |
| ASR | 0.16s | SenseVoice int8 |
| LLM | 0.3~0.9s | 4bit 量化，温启动 |
| TTS 合成 | 0~1.5s | 缓存命中 0s，未命中走 edge-tts 流式 |

---

## 5. 软件模块

```
~/respeaker_fw/
├── voice_assistant.py        1107 行  ★ 语音主控（常驻进程）
├── llm_service.py             672 行  ★ 大模型服务（systemd 常驻，端口 8765）
├── voice_ros.py               576 行  ★ ROS 动作桥
├── motion_lib.py              195 行    示教动作库（存/读/回放）
├── motion_recorder_daemon.py  110 行    录制守护进程（GUI 控制）
├── voice_vad.py               117 行    Silero VAD（已实现未启用）
├── xvf_ctrl.py                188 行    XVF3800 控制（LED/DOA/增益/VAD）
├── hotwords.json              196 行    动作触发词表（可编辑）
├── motions/                            示教动作库（JSON + 索引）
└── README_VOICE_ARCH.md                本文档
```

### 5.1 `voice_assistant.py` — 语音主控

**职责**：串起"听到→听懂→执行→回答"的整条链路，是唯一直接操作麦克风和音箱的进程。

**线程模型**：

```
主线程       KWS 检测 → 录音 → ASR → 调 LLM → 执行 → 播报（同步串行）
ros-spin     voice_ros 内部：处理 /joint_states 和 /cmd_vel 回调
play-motion  示教动作回放（后台，便于"停下"打断）
tts-prefetch 启动时预合成常用语，填 TTS 缓存
```

**关键参数**（都可用环境变量覆盖）：

| 参数 | 默认 | 说明 |
|---|---|---|
| `MRS_VAD_SILENCE` | 0.6s | 尾静音断句阈值 |
| `MRS_POST_SETTLE` | 0.1s | 播完到开麦的沉降 |
| `MRS_WAKE_ACK` | "嗯" | 唤醒应答语（设空则不应答，最快开麦） |
| `MRS_MIC_GAIN` | 0（不改） | 麦克风增益 |
| `MRS_KWS_THRESHOLD` | 0.06 | 唤醒灵敏度，越低越灵敏 |
| `MRS_SINK_VOLUME` | 50% | 启动时设置的扬声器音量 |

**启动方式**：由 MRS 控制台的「启动语音控制」按钮拉起（推荐），或命令行 `--no-enable-check` 调试。

**运行许可机制**：GUI 点击启动时创建 `/tmp/openflex_voice_enable` 并每 2 秒刷新时间戳；助手检查该文件，超过 10 秒未刷新即自行退出。**保证"没点按钮就不会响应唤醒"**。

### 5.2 `llm_service.py` — 大模型服务

**职责**：把中文自然语言翻译成动作标签 JSON。

**接口**（HTTP，`127.0.0.1:8765`）：

| 端点 | 方法 | 说明 |
|---|---|---|
| `/chat` | POST | `{"text":"..."}` → `{"reply":"...","action":"..."}` |
| `/warmup` | POST | 后台加载模型（唤醒瞬间调用，用应答+录音时间掩盖加载） |
| `/unload` | POST | 立即卸载释放显存 |
| `/health` | GET | 状态查询 |

**动作解析的三层兜底**（可靠性关键）：

```
① 大模型输出 action（最灵活，能理解没见过的说法）
     ↓ 没给 action 或给了 none
② 热词表匹配（hotwords.json，最长命中优先）
     ↓ 没命中
③ 正则规则表（RULE_ACTIONS，覆盖固定说法）
```

**显存策略**：4bit 预量化 + 按需加载。空闲不占显存，唤醒时加载（3 秒），空闲 180 秒自动卸载，留给 VLA 推理。

### 5.3 `voice_ros.py` — ROS 动作桥

**职责**：把所有"机器人动作"变成 ROS 话题消息，并做安全限幅。

**发布**：

| 话题 | 类型 | 内容 |
|---|---|---|
| `/cmd_vel` | `geometry_msgs/Twist` | 底盘速度 |
| `/head_forward_position_controller/commands` | `Float64MultiArray` | `[yaw, pitch]` |
| `/left_forward_position_controller/commands` | `Float64MultiArray` | `[joint1..joint7, finger]` **8 个值** |
| `/right_forward_position_controller/commands` | 同上 | 同上 |

**订阅**：`/joint_states`（sensor_data QoS）、`/cmd_vel`（VR 互锁用）

**安全限幅**：

| 项目 | 限制 |
|---|---|
| 底盘线速度 | ≤0.12 m/s |
| 底盘横移 | ≤0.10 m/s |
| 底盘角速度 | ≤0.5 rad/s |
| 单次底盘运动 | ≤1.5 秒，到点自动归零 |
| 头部 | 增量 ±0.15rad，按 URDF 限位钳制 |
| 手臂 | 每 100ms ≤0.05rad 分步逼近，不甩臂 |
| 夹爪 | 0~0.044m（URDF 行程） |

**VR 互锁**：订阅 `/cmd_vel` 观察外部发布者，1 秒内 ≥5 条即判定"有人在控制底盘"，此时拒绝语音移动（但急停始终允许）。**必须看所有消息而非只看非零值**——VR 静止时也在持续发 0，会覆盖语音速度。

### 5.4 `motion_lib.py` — 示教动作库

**存储**：

```
motions/
├── index.json          # {key: {name, file, arm, duration, phrases}}
└── <key>.json          # {name, arm, duration, phrases, keyframes:[{t, joints, gripper}]}
```

**回放**：50Hz 在关键帧之间线性插值，下发到对应手臂的控制器话题。与 VR 遥操作走同一话题，所以轨迹形态与录制时一致。

**打断**：播放跑在后台线程，说"停下"或急停词会设置 `stop_event` 立即中断。

### 5.5 其他

| 文件 | 作用 |
|---|---|
| `motion_recorder_daemon.py` | 常驻录制器，GUI 通过 stdin 发 `start`/`stop` 控制；订阅 `/joint_states` 缓存轨迹 |
| `xvf_ctrl.py` | XVF3800 控制：LED 灯效、DOA 方向、麦克风增益/静音、硬件 VAD 读取 |
| `voice_vad.py` | Silero VAD ONNX 封装（模型已下载、接口已实现，当前未接入主流程） |
| `hotwords.json` | 动作触发词表，30 个动作 × 多组说法，**加词不用改代码** |

---

## 6. 模块间通信

### 6.1 文件接口（跨进程解耦）

| 文件 | 写入方 | 读取方 | 用途 |
|---|---|---|---|
| `/tmp/openflex_voice_enable` | GUI | 助手 | 运行许可心跳 |
| `/tmp/openflex_voice_cmd.json` | 助手 | GUI | 控制台动作指令（消费即删） |
| `/tmp/openflex_voice_last.json` | 助手 | GUI | 每轮「听到→回复→动作」只读回显 |
| `/tmp/motion_rec_tmp.json` | 录制器 | GUI | 录制结果 |

**为什么用文件而不是 ROS 话题**：GUI 和助手运行在不同 Python 环境（GUI 在 ROS 环境，助手用系统 python 以支持 pyusb/sherpa），文件是最省事的解耦方式，且天然支持"消费即删"语义。

### 6.2 HTTP

助手 → LLM 服务，`127.0.0.1:8765`，JSON 请求/响应。

### 6.3 ROS 2

助手 → 机器人，`ROS_DOMAIN_ID=2`。

---

## 7. 安全设计

语音控制机器人比点按钮危险，所以做了这些约束：

| 机制 | 说明 |
|---|---|
| **速度/时长/限位三重钳制** | 见 5.3 表格，任何一层都不会让机器人"跑飞" |
| **VR 互锁** | VR 在控制底盘时，语音移动被拒绝并如实告知 |
| **急停直达** | "住手"免唤醒直达，先刹底盘、打断动作，再做其它关闭 |
| **步进而非跳变** | 手臂/夹爪按 100ms 分步逼近目标，不会突然甩动 |
| **动作互斥** | 示教动作播放期间，拒绝插入新的手臂指令 |
| **不假装执行** | 动作没执行成功时，回复必须如实说做不到 |
| **运行许可** | 没点「启动语音控制」就不会响应唤醒 |

---

## 8. 部署与运维

### 服务管理

```bash
export XDG_RUNTIME_DIR=/run/user/1003
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1003/bus

systemctl --user status xvf3800-llm      # 大模型服务状态
systemctl --user restart xvf3800-llm     # 改代码后重启
tail -f /tmp/llm.log                     # 大模型日志
```

语音助手由 GUI 按钮管理，日志显示在控制台日志区。

### 加一个新动作（不用改代码）

1. 编辑 `~/respeaker_fw/hotwords.json`，在对应 action 下加说法
2. 重启 LLM 服务

### 加一个新示教动作

1. GUI「开始录制」→ VR 做动作 →「结束录制」→ 命名 + 填触发词
2. 重启 LLM 服务（动作库在启动时加载）

---

## 9. 已知限制与后续方向

**当前限制**：

- TTS 首次响应的 1.5 秒是 edge-tts 服务端固有延迟，换本地 TTS 可降到 0.2s，但音色明显变差
- 手臂"抬起/放下"只动 joint2 单关节，姿态有限
- 示教动作回放不做自碰撞检测，录制时需人工确保轨迹安全
- Silero VAD 已准备好但未启用（当前硬件 VAD 够用）

**可以继续做的**：

- 接 Silero VAD 做更精细的端点检测
- 动作库加"前置条件检查"（如电量不足时拒绝大幅动作）
- 多步指令（"先抬手再张开夹爪"）
- 端到端语音模型（GLM-4-Voice）做闲聊分支，控制仍走现有级联
