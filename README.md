# MRS_ROBOT_voice

以 [Pipecat](https://github.com/pipecat-ai/pipecat) 官方组件为基础的中文语音入口，固定使用 `v1.17.0`，独立 Python >=3.11 环境。

为了适配现场 PulseAudio 与打断、唤醒词去除，本仓只保留必要的音频 transport、KWS、上下文过滤与会话控制代码。

- 仓库位置：`~/openflex_all/MRS_ROBOT_voice`
- 同级导航仓：`~/openflex_all/MRS_ROBOT_NAV`
- 远程仓库：`git@github.com:mrs-lab-robot/MRS_ROBOT_voice.git`（`main` 已推送）

## 官方组件

| 环节 | 直接使用的上游实现 |
| --- | --- |
| 本地音频 | `PulseAudioTransport`，内部调用 `parec` / `paplay`，输入 16 kHz 单声道 |
| 识别 | 正式 profile 使用本地 `Qwen3STTService`（sherpa-onnx Qwen3-ASR-0.6B，CPU）；官方 `WhisperSTTService` 保留为回退 |
| 大模型接口 | `OLLamaLLMService`，连接独立运行的 Ollama |
| 合成 | 默认 Edge TTS「晓晓」（`zh-CN-XiaoxiaoNeural`）；可选 `PiperTTSService` 离线音色 |
| 语音活动 | 官方 `SileroVADAnalyzer`，现场使用较低音量阈值和较长停顿 |
| 唤醒与对话轮次 | 可选 Sherpa-onnx KWS 混合唤醒 + 官方 `WakePhraseUserTurnStartStrategy` 的句首匹配 fallback；`WakePhraseFilter` 从送给模型的文本中去掉唤醒词 |
| 播报期间输入 | 现场 profile 关闭播报静音（`mute_during_speech = false`），由 XVF3800 硬件 AEC、双流 R 通道打断 VAD 和 KWS 停止词共同处理插话；`AlwaysUserMuteStrategy` 仅在显式开启静音时使用 |
| 流式传递、播放和打断 | Pipecat 的服务、聚合器和 transport |
| 流水线生命周期 | `PipelineWorker` / `WorkerRunner` |
| 可选头部工具 | 官方 `FunctionSchema` / `register_function` / `LLMContext`，仅增加必要的本体 bridge 客户端 |

默认唤醒词是“天智”。当前是混合唤醒：IDLE 时由可选 Sherpa-onnx 流式 KWS 监听“天智”，命中后切换 AWAKE；同时保留 ASR 文本句首门控作为 fallback。KWS 只处理 IDLE 音频，播报期间硬件关麦，因此不会因为 TTS 里的“天智”自唤醒。Qwen3-ASR 的热词只偏置识别，不能替代唤醒。空闲时普通讲话会被丢弃，只有 KWS 命中或句首文本命中才会打开会话。唤醒不播放语音提示，只把灯环切为蓝色；随后用户说话时为绿色，播报时为黄色，播报或短会话结束后恢复唤醒前的灯效。纯唤醒词只显示灯光反馈，不调用模型；“天智，请点头”会以“请点头”进入模型。

播报期间现场 profile 保持麦克风开启：XVF3800 硬件 AEC 抵消板载 3.5mm 播放，双流采集的 R 通道（category 6）独立做打断 VAD，KWS 同时监听停止词。说“停/停下/安静”等停止词会直接中断播报；说其他话只要被 R 通道或 ASR 判定为真实人声也会停止播报并进入新一轮，ASR 会比对最近 TTS 文本和短噪声以过滤回声与尾音。`audio.mute_during_speech=true` 时仍回退到官方 `AlwaysUserMuteStrategy`，此时不支持插话。该机制依赖现场 AEC 调参，实际效果以双讲测试为准。

音频由 PulseAudio transport 按 `PULSE_SOURCE` / `PULSE_SINK` 或 profile 中的 PulseAudio 名称选择；`devices` 命令只保留作 PortAudio 诊断，不参与现场启动。回答使用官方 `max_tokens` 参数限制生成长度，默认 128 token，并通过系统提示要求简短回答、听不清时询问。实体机由机器人 GUI 控制页统一启动和停止，开发检查命令与音频配置见部署文档。

官方示例与源码映射见 [架构说明](docs/architecture.md)。这是一组官方组件的组合，不代表上游提供了一个同名的现成机器人应用，也不代表实际对话效果已经验收。

## 项目架构与代码位置

```text
PulseAudioTransport（parec 双声道采集 / paplay 播放）
  ├─ L 通道 → KwsWakeProcessor（IDLE 监听“天智”；播报与动作期监听停止、暂停、继续）
  │           → Qwen3STTService（正式）或 WhisperSTTService（回退）
  └─ R 通道 → 独立打断 VAD（仅播报期间评分，命中即 InterruptionFrame）
  → LLMContextAggregatorPair
      ├─ PrefixWakePhraseUserTurnStartStrategy（ASR 文本前缀唤醒 fallback）
      ├─ Silero VAD + Smart Turn（起止判断）
      └─ AlwaysUserMuteStrategy（仅 mute_during_speech=true 时启用）
  → WakePhraseFilter（去唤醒词、结束词、停止词、暂停/继续直通）
  → OLLamaLLMService
      ├─ 普通问答 → EdgeTTSService「晓晓」 → PulseAudioTransport.output
      ├─ 本体动作工具 → Unix socket → 主仓 ROS Bridge → 执行器
      └─ 导航工具 → Unix socket → openflex_nav_service → Nav2

VoiceControlServer（.runtime/voice-control.sock）← GUI：standby/wake/disable/enable
```

语音仓只负责收音、转写、唤醒门控、LLM 工具调用和播报，不直接发布 ROS 关节或底盘命令。主仓 ROS Bridge 统一做就绪检查、控制权占用、取消和结果回传。语音**直接指令只开放头部点头/摇头/回正**；手臂、夹爪、底盘等其他本体动作不再提供直接工具，只能通过动作库里已示教的动作回放（`motion_recorder` 录制、`motion_play`/`play_taught_motion` 回放）。检查通过后先播报“好”，等播放结束再执行；执行成功、取消和无当前动作均保持静默，无法执行时只回复“整机控制还尚未启动。”空闲的头部滑块面板可以保持开启；VR、VLA 等其他头部发布者运行时需要先释放头部控制权。所有动作仍由同一个 bridge 执行，语音仓不导入 ROS。

目录职责如下：

| 路径 | 职责 |
| --- | --- |
| `src/mrs_robot_voice/main.py` | `check`、`smoke`、`devices`、`actions-status`、`run` 命令入口 |
| `src/mrs_robot_voice/config.py` | TOML profile、`[wake]`/`[actions]` 等配置校验与相对路径解析 |
| `src/mrs_robot_voice/pipeline.py` | 组装 Pipecat 官方服务、唤醒策略和流水线生命周期；串行化唤醒反馈与首个模型帧 |
| `src/mrs_robot_voice/pulse_transport.py` | PulseAudio 双流采集与播放：R 通道打断 VAD、打断后丢弃残留音频、每次播放前重设 sink 音量 |
| `src/mrs_robot_voice/kws_wake.py` | 可选流式 KWS：IDLE 唤醒、播报期停止词、动作期暂停/继续 |
| `src/mrs_robot_voice/control_server.py` | GUI 语音会话控制 socket：standby/wake/disable/enable/status |
| `src/mrs_robot_voice/wake_strategy.py` | 保留官方唤醒状态机，仅限制唤醒词必须出现在累计转写开头 |
| `src/mrs_robot_voice/actions.py` | 头部动作、动作库回放、停止/暂停/继续的 bridge 客户端；长动作非阻塞受理，不导入 ROS |
| `src/mrs_robot_voice/nav_actions.py` | 导航工具 `go_to`/`nav_status`/`nav_pause`/`nav_resume`/`nav_cancel`；调用导航服务 socket，不导入 ROS |
| `src/mrs_robot_voice/task_actions.py` | `run_task` 多步任务编排：导航到点 + 动作/手势，执行前预检、到点位置朝向确认、暂停/继续/取消与结果播报 |
| `src/mrs_robot_voice/edgetts_service.py` | Edge TTS「晓晓」播报、固定短反馈缓存与按语境轮换的短句扩展 |
| `config/voice.example.toml` | 不含机器信息的配置模板；`voice.local.toml` 只保存在本机 |
| `patches/openflex-head-actions.patch` | 主仓头部 ROS Bridge 的交付补丁 |
| `docs/architecture.md` | 官方组件映射、链路和扩展边界 |
| `docs/predefined-actions.md` | 预定义动作接入与示教数据约定 |
| `docs/acceptance-p0.md` | P0 现场验收清单、日志位置与判读口径 |
| `docs/navigation-usage-review.md` | 导航入口评估（历史记录，当前实现见 `navigation-integration.md`） |
| `docs/navigation-integration.md` | 语音导航链路、工具、异常分支和联调清单 |

### 预定义动作、VLA 和导航怎么扩展

三类任务共用主仓 ROS Bridge 的任务入口、资源占用、取消和结果契约，但执行器分开实现：

- 手臂预定义动作：在控制台示教并保存为动作库关键帧；语音只通过 `play_taught_motion` 回放，不提供手臂直接指令。
- VLA 操作：由持续闭环执行器读取相机和本体状态，调用 VLA 推理并分阶段反馈；语音只提交任务并等待结果，不在 Pipecat 进程里运行推理。
- 导航：由 Nav2 action 执行目标点、取消和反馈；语音提交地点或已解析的目标，不直接发布 `cmd_vel`。

目前语音直连只开放头部点头/摇头/回正；手臂、夹爪、底盘等动作全部走主仓动作库：控制台录制为动作库 JSON，语音通过 `play_taught_motion` 或 `motion_play` 回放。导航已通过独立导航仓的 `openflex_nav_service` 接入，支持命名地点导航、状态查询、暂停/继续和取消；`task_actions.py` 进一步支持“导航到点后执行已示教动作/手势”的多步任务，动作步骤要求整机控制与 bridge 已就绪，语音不会自动启动整机控制。VLA 和跨执行器的资源仲裁仍是后续工作。新增任务时先在主仓实现执行器/bridge 接口，再在 `actions.py`、`nav_actions.py` 或 `task_actions.py` 注册最小工具，并补充文本和接口验证。

## 安装与配置

Linux 本地音频需要 PortAudio 开发库及编译工具。使用独立环境：

```bash
uv sync --locked --extra local
cp config/voice.example.toml config/voice.local.toml
```

没有 uv 时可用：

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -e '.[local]'
```

填写本机 profile 的 `llm.base_url`，指向实际 Ollama 服务的 `/v1` 地址。模型名必须与服务中已准备的模型一致；默认选用官方非思考版 `qwen3:4b-instruct`。模型和音频配置见 [部署说明](docs/deployment.md)。真实配置、模型、凭据和运行产物不提交。

本机运行 `run` 前，需先按部署说明导入 `.env` 中的进程级音频路由；下面的检查命令不会打开声卡。

```bash
.venv/bin/python -m mrs_robot_voice check
.venv/bin/python -m mrs_robot_voice smoke --text '你好，Pipecat'
.venv/bin/python -m mrs_robot_voice --config config/voice.local.toml check --runtime
.venv/bin/python -m mrs_robot_voice --config config/voice.local.toml run
```

安装后也可用 `mrs-robot-voice`。`--config` 放在子命令前。

| 命令 | 范围 |
| --- | --- |
| `check` | 检查 Python、Pipecat 版本和 TOML 字段 |
| `check --runtime` | 另检查服务配置、TTS 缓存目录和官方组件导入；不连接服务、不加载模型、不打开声卡 |
| `smoke` | 官方 `IdentityFilter` 传递文本帧并正常结束；成功后输出 JSON |
| `devices` | 通过 PortAudio API 枚举诊断设备，不录音或播放；现场 transport 使用 PulseAudio |
| `actions-status` | 只读查询已配置的主仓头部动作服务；不执行动作 |
| `run` | 构造官方语音服务；首次可能下载模型，随后打开麦克风和播放设备；Ctrl+C / SIGTERM 停止 |

实体机运行时，GUI 控制页的“启动语音控制”是唯一运行入口。GUI 调用仓库根目录的 `start_voice.sh`；脚本按需启动项目内 Ollama，并在语音进程结束时停止本入口启动或接管的项目内实例。若检测到系统或其他目录的 Ollama，脚本会复用但不会停止它。`run` 命令仍用于无硬件检查和开发调试，不作为现场操作入口。语音卡片会显示语音进程状态：由 GUI 启动时显示“运行中”，外部已启动时显示“运行中（外部启动）”，停止按钮可以结束外部语音进程；导航启动不会自动启动语音。

## 当前状态

上游源码已 clone 到被忽略的 `.cache/pipecat`，应用依赖官方发布包。当前标准语音入口不依赖旧 `respeaker_fw` 脚本、Sherpa / Paraformer / Melo 模型或旧 `/chat`。

Ollama 与聊天模型已在独立目录准备，通过官方服务完成中文两轮流式推理。语音输出使用 Edge TTS「晓晓」（`zh-CN-XiaoxiaoNeural`，`-8%`），需要网络；离线可切换为官方 Piper，但音色不同。Qwen3-ASR profile 可通过 `stt.hotwords_json` 提供领域热词；Whisper profile 不提供热词偏置字段。真人识别和音质仍需现场验收。

本机通过被忽略的 `.env` 提供 PulseAudio 进程级输入输出选择。完整流水线启动时已确认连接目标麦克风和 XVF3800 的 3.5mm 输出；系统默认设备未更改。启动前需按 [部署说明](docs/deployment.md) 导入这些环境变量，应用不会自动读取 `.env`。

已按用户选择，将本机 profile、示例与默认模型切换为官方 `qwen3:4b-instruct`。该模型已完成短文本延迟对照，结果明显快于思考版；具体测试条件见开发说明。现场只从 GUI 控制页启动和停止语音入口，头部 bridge 单独部署；未修改系统服务。

首批无需示教的点头、摇头、头部回正与取消接口已实现，完成隔离模拟验证。点头执行两次，摇头使用收窄回中的节奏，成功动作保持静默；主仓包已重新构建安装，本机现场 profile 已开启动作工具并重启到新版本。长动作回放改为非阻塞受理，语音回答不会被动作阻塞；回放期间说“暂停/继续”直接调用 bridge 的 `/pause`、`/resume`，说停止词会取消当前回放。通用示例仍默认关闭，实机动作观感尚待验收，部署步骤、验证范围与待采集动作见 [预定义动作](docs/predefined-actions.md)。

导航与多步任务已接入并完成基础联调：

- 导航支持命名地点导航、状态查询、暂停/继续、取消，到达播报完成后由后台监听触发；
- `run_task` 支持“去门口后左臂抬起”这类导航+动作任务，执行前检查导航、定位、地点和动作 bridge，到达后用 `robot_pose` 做位置/朝向确认，失败不继续执行动作；
- 短句回复按语境轮换为相关口语长句，不再固定追加“我明白了”；
- 语音导航/任务的暂停、继续和停止词可作用于当前导航或任务；
- 当前最终集成基线、已验证范围和待现场验证事项见主仓 `docs/real-robot-version.md`。

实际检查记录见 [开发说明](docs/development.md)。

## 仓库与远程

- 位置：`~/openflex_all/MRS_ROBOT_voice`
- 远程：`git@github.com:mrs-lab-robot/MRS_ROBOT_voice.git`
- 同级导航仓：`~/openflex_all/MRS_ROBOT_NAV`
- 历史备份 tag：`backup-20261201-pre-kws-dualstream`、`fix-volume-streaming-stop-20261203`、`kws-dualstream-20261201`、`p0-latest-20261203`

日常同步：

```bash
cd ~/openflex_all/MRS_ROBOT_voice
git pull --ff-only
git push origin main
```

导航已通过 `nav_actions.py` 调用同级导航仓的 `openflex_nav_service`，
支持去命名地点、查询剩余距离、暂停/继续、取消导航和到达讲解；
`task_actions.py` 支持导航到点后执行动作/手势的多步任务。`start_voice.sh`
使用单实例锁，避免重复实例抢占 `voice-control.sock`。任务编排说明见
[任务编排器](docs/task-orchestrator.md)，导航接入见
[语音导航接入](docs/navigation-integration.md)。
