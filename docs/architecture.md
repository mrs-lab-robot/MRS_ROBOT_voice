# 官方组件与必要的应用入口

上游固定为 Pipecat `v1.17.0`，commit `218a7f83635639c6a36ed45747a6644fdc1eeeff`。核对副本位于 `.cache/pipecat`，保持上游源码不修改；应用安装官方发布包。

## 源码依据

| 本仓配置／连接 | 官方参考 |
| --- | --- |
| 整体流水线与本地 transport | [06a-voice-agent-local.py](https://github.com/pipecat-ai/pipecat/blob/v1.17.0/examples/getting-started/06a-voice-agent-local.py)，本仓的音频 I/O 由 `PulseAudioTransport` 适配 |
| Whisper 服务 | [transcription-whisper-local.py](https://github.com/pipecat-ai/pipecat/blob/v1.17.0/examples/transcription/transcription-whisper-local.py) |
| Ollama 服务与工具调用 | [function-calling-ollama.py](https://github.com/pipecat-ai/pipecat/blob/v1.17.0/examples/function-calling/function-calling-ollama.py)，使用官方工具 schema、注册和结果回填 |
| Piper 服务 | [官方 PiperTTSService](https://github.com/pipecat-ai/pipecat/blob/v1.17.0/src/pipecat/services/piper/tts.py)，仅在 profile 选择 `piper` 时使用 |
| Edge TTS | `edgetts_service.py` 使用 `edge-tts` 的 `zh-CN-XiaoxiaoNeural`，把合成结果转成官方 TTS 帧 |
| 唤醒门控 | 可选 `kws_wake.py`（Sherpa-onnx 流式 KWS）在 IDLE 时监听“天智”，命中后切换官方唤醒状态机；`wake_strategy.py` 保留官方状态机，并把 ASR 累计转写开头的唤醒词作为 fallback |
| 默认轮次策略 | 上游 `turns/user_turn_strategies.py`：本仓以唤醒策略作为唯一起始策略，默认 Smart Turn 结束 |
| 播报期间输入静音 | 上游 `turns/user_mute/always_user_mute_strategy.py`：`AlwaysUserMuteStrategy` |
| 本地 Smart Turn | 上游 `audio/turn/smart_turn/local_smart_turn_v3.py`：随包 ONNX 模型 |

官方本地语音示例使用云端语音服务。本仓沿用它的连接结构，将识别、LLM、聚合器和轮次选择为上游实现；Edge TTS、PulseAudio transport、Qwen3 识别和本体 bridge 是本仓的必要适配。没有声称这一组合是官方已验收的完整中文机器人方案。

```text
PulseAudioTransport (parec/paplay)
  → Qwen3STTService（正式）或 WhisperSTTService（回退）
  → 官方用户聚合器（WakePhrase + Silero VAD + Smart Turn + AlwaysUserMuteStrategy）
  → WakePhraseFilter
  → OLLamaLLMService
  → EdgeTTSService「晓晓」或 PiperTTSService
  → PulseAudioTransport.output
  → 官方助手聚合器
```

## 本仓保留的代码

- `main.py`：项目约定的命令入口、配置检查和设备枚举。
- `config.py`：TOML 读取、少量参数校验和配置文件相对路径解析。
- `pipeline.py`：创建 PulseAudio 输入输出、选择 Whisper/Qwen3 识别、连接官方聚合器与唤醒门控；唤醒命中后只切换灯环状态，不播放确认语音；DEBUG 模式挂载官方转写日志观察器。
- `pulse_transport.py`：用 `parec` 和 `paplay` 将现场 PulseAudio 设备接入 Pipecat，按 20 ms 推送 16 kHz 单声道帧。
- `wake_filter.py`：只修改送往 LLM 的最后一条用户消息，去除开头唤醒词；纯唤醒词不触发模型，不改变 STT 原始日志，并等待唤醒反馈结束后再放行同句内容。
- `wake_strategy.py`：只包装官方唤醒策略的匹配入口，避免普通句子中提到“天智”误触发；不替代 Pipecat 的轮次状态机。另提供 KWS 命中时的 `notify_keyword` 状态切换。
- `kws_wake.py`：可选的 Sherpa-onnx 流式 KWS FrameProcessor；只在 IDLE 时消费音频，命中“天智”后切到 AWAKE，ASR 文本门控继续作 fallback。KWS 模型加载失败只降级，不影响主链路。
- `edgetts_service.py`：调用 Edge TTS「晓晓」并转为 Pipecat PCM 帧；这是当前默认音色，不是 Piper 的音色。固定短反馈会按文本、音色和语速缓存到 `/tmp`，后台预热“好”和控制未启动提示。
- `actions.py`：统一的主仓动作 bridge 客户端，通过 aiohttp 的 UnixConnector 请求 `/status`、`/actions`、`/motions`、`/cancel`；不访问 ROS。语音直接工具只覆盖头部点头/摇头/回正和动作库回放（手臂、夹爪、底盘等只能作为已示教动作回放）。每次动作前查询就绪状态，通过后先用官方 `TTSSpeakFrame` 播报“好”，等待 transport 的播放结束帧后才提交动作。成功后静默，任何无法执行的情况统一回复“整机控制还尚未启动。”对连接失败和结果未知不自动重试执行，Pipecat 取消工具时另外通知执行端取消。

没有自写轮次状态机、LLM 子类或 GUI 服务。唤醒状态、超时和轮次仍由 Pipecat 官方策略管理，本仓只收紧匹配位置并串行化唤醒反馈；`WakePhraseFilter` 只做上下文清理和首帧等待。现场音量阈值和麦克风增益适配属于 PulseAudio/ReSpeaker 设备边界。

## 项目边界

本体控制不属于 Pipecat 通用语音示例。必要适配为官方工具调用 → 本地 HTTP/Unix socket → 主仓独立 ROS 包 → 对应执行器。`openflex_action_bridge` 在底层保留头部、手臂、夹爪、底盘短移和示教回放，但语音 profile 只直接暴露头部动作和动作库回放；手臂、夹爪、底盘等必须录制成动作库再回放。语音仓只处理请求与结果，不导入 ROS 或直接发送电机命令。VLA 和导航仍应由主仓分别实现闭环与 Nav2 执行器，再复用同一任务入口。

音频格式由 PulseAudio transport 固定为输入 16 kHz 单声道，输出按 TTS 音频帧采样率启动 `paplay`，并使用 `PULSE_SINK` 对应的 PulseAudio sink 名称。没有把旧版 ALSA 采集、临时命令文件或旧同步语音主循环带入新链路；KWS 模型只以独立 FrameProcessor 的形式复用。

## 交互契约

空闲时普通讲话不会进入 LLM。KWS 或 ASR 文本命中“天智”后只切换蓝色灯环，接下来默认 10 秒内可以连续说话；用户开始说话切换绿色，机器人播报切换黄色，播报完成后恢复唤醒前灯效；只说唤醒词时不调用模型。普通问答直接用当前 profile 的 TTS 回复。明确要求头部动作时，工具先查询 bridge 状态，检查通过后播报“好”，等待真实播放结束再提交动作；完成、取消和无当前动作保持静默。bridge 未就绪、控制权冲突、执行失败、结果未知或请求超出当前工具范围时，只回复“整机控制还尚未启动。”

当前语音直接开放头部点头/摇头/回正和动作库回放；手臂、夹爪、底盘等通过已示教动作回放。VLA 和导航应由主仓分别实现执行器，再复用同一任务入口的就绪检查、资源占用、取消和结果反馈；它们尚未接入当前语音 profile。
