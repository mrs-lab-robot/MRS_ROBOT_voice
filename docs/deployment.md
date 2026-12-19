# 官方组件部署

## 依赖环境

使用 Python >=3.11，与 ROS 的系统 Python 隔离。所有 Python 依赖和入口在 `pyproject.toml`，完整版本在 `uv.lock`。

`local` 可选依赖安装官方 Pipecat 的 `local`、`whisper`、`ollama`、`piper` extras、Edge TTS 客户端，以及本地 Qwen3-ASR 需要的 `sherpa-onnx`、`pypinyin`。不复用旧助手的 ASR 模型。正式机器 profile 使用本地 Qwen3-ASR；`stt.engine = "whisper"` 保留为回退。

Linux 本地音频需要 PortAudio 开发库和编译工具。本机已有被忽略的 `.cache/portaudio/root` 库副本，之前编译的 PyAudio 使用该本地库；没有安装系统包或修改系统服务。新机器应准备相应发行版依赖后使用 `uv sync --locked --extra local`。不要直接搬运虚拟环境。

## Ollama

语音入口直接使用 Pipecat 的 `OLLamaLLMService`。运行时需要本地 [Ollama](https://github.com/ollama/ollama) 服务，地址写在本机 profile 的 `llm.base_url` 中，使用 `/v1` 接口。默认模型为官方非思考版 `qwen3:4b-instruct`；它是本次新方案的模型，不是旧助手服务。现场服务由 GUI launcher 统一管理。

Ollama 由 GUI 语音入口按需启动。首次部署或维护模型时，按 Ollama 官方说明准备模型；不要把 `ollama serve` 加入登录自启动或与 GUI 并行常驻：

```bash
ollama pull qwen3:4b-instruct
```

这只是模型准备命令。现场不要另外执行 `ollama serve` 或 `ollama run`，由 GUI 调用的 `start_voice.sh` 统一检查、启动和停止项目内服务。

模型加载、思考模式和显存策略使用 Ollama 官方配置。本仓没有新增自写模型服务、HTTP 兼容层或超时重试子类。服务未启动时，不能把组件导入检查通过当作模型可用。

本机已将完整官方发行版解压到被忽略的 `.cache/ollama`，模型位于 `models/ollama`，没有注册系统服务。GUI 调用 `start_voice.sh` 后会检查本地 Ollama；没有服务时由该入口启动并托管，停止语音或关闭 GUI 时一并停止本次启动的服务。需要单独排查 Ollama 时，可在维护终端前台运行：

```bash
OLLAMA_MODELS="$PWD/models/ollama" OLLAMA_CONTEXT_LENGTH=4096 OLLAMA_NO_CLOUD=1 \
  .cache/ollama/bin/ollama serve
```

地址使用 Ollama 默认的本地监听设置，与本机 profile 对应。`4096` 是当前短语音验证使用的上下文长度，避免按显存自动分配过大的上下文；长会话策略尚未验证。已采用非思考版本降低模型正文等待，但真人语音端到端延迟仍需实测。

## Qwen3-ASR（正式）

正式 profile 使用 `stt.engine = "qwen3"`，`model_dir` 指向本地 sherpa-onnx Qwen3-ASR-0.6B 模型目录（本机为 `models/qwen3-asr-0.6B`），CPU 推理。`sherpa-onnx` 与 `pypinyin` 已写入 `pyproject.toml` 的 `local` extras。

热词由 `text_fix.py` 的 `build_hotwords()` 控制，当前只偏置“夹爪”；`hotwords_json` 仍保留在配置中供后续调整。不要一次加入大量动作词：实测热词较多时 Qwen3-ASR 容易复述词表，表现为输出一串动作词或空结果。

## Whisper（回退）

把 `stt.engine` 改回 `whisper` 即恢复官方 `WhisperSTTService`。默认 `small` 多语言模型并配置中文，CPU / int8；确认 GPU 依赖后可通过 `[stt]` 设置 `device` 和 `compute_type`，无需修改服务代码。

模型由 Faster Whisper 按自身规则下载与缓存。也可将 `stt.model` 设置为它支持的本地 CTranslate2 模型目录；本地目录请在机器 profile 中填写绝对路径。不要指向旧 Paraformer / SenseVoice 模型，也不要使用 `.en` 英文专用模型。

## TTS

默认使用 Edge TTS 的微软中文「晓晓」（`zh-CN-XiaoxiaoNeural`），语速 `-8%`，与旧助手使用的 Edge 音色一致。该服务需要网络，输出由本仓 Edge TTS service 转成 Pipecat 音频帧。配置 `[tts] engine = "edge"`、`voice` 和 `rate`。

未命中缓存时使用 edge-tts 的流式音频 + ffmpeg 管道：第一块音频到达就开始输出，不再等整句 mp3 下载和转码完。这台机器实测首块约 1.7 秒（受 Edge 服务器网络影响），完整句不会再额外增加等待；固定短句命中运行时缓存时仍是即时播放。

离线时可设置 `[tts] engine = "piper"` 使用官方 `PiperTTSService` 和 `zh_CN-huayan-medium`，音色与「晓晓」不同。

Piper 使用 `zh_CN-huayan-medium`，默认使用 CPU。`tts.download_dir` 留空时使用上游缓存目录和下载行为；指定目录时相对 TOML 文件解析。

在可直连 Hugging Face 的机器上，也可以使用 Piper 官方工具准备文件：

```bash
.venv/bin/python -m piper.download_voices zh_CN-huayan-medium --download-dir models/piper
```

目录需包含匹配的 `zh_CN-huayan-medium.onnx` 与 `zh_CN-huayan-medium.onnx.json`。Pipecat 官方服务负责模型加载、合成与输出重采样，本仓没有添加发音转换或合成适配器。配置检查不会实际加载模型或确认发音效果。

两段合成音频已回送 Whisper 验证，短句识别正确，长句仍有一处明显错字；样音及具体数值见 [开发记录](development.md)。最终听感、真人识别与自然对话仍需现场验收。

## 音频与实际启动

音频通过本仓 `PulseAudioTransport` 运行 `parec` / `paplay`，输入固定为 16 kHz 单声道，输出按 TTS 帧采样率播放。它是为了适配现场 PulseAudio 独占 reSpeaker 的情况；不走旧版 ALSA 采集，也不把 PortAudio 索引当作现场配置。

`mrs-robot-voice devices` 仅用于 PortAudio 诊断。现场设备由 PulseAudio 默认源/汇或 `PULSE_SOURCE` / `PULSE_SINK` 选择，实际系统名称只保存在被忽略的 `.env`；不要把原始 USB 设备的 48 kHz 双声道直接当作 16 kHz 单声道输入。

本机 `.env` 另外设置标准 `PULSE_PROP=module-stream-restore.id=mrs-robot-voice`，给当前应用独立的音频状态标识，避免沿用其他 Python 测试流的静音记录。它不会强制取消用户之后主动设置的静音；排查无声时仍需查看本应用流的 mute 状态。

在仓库根目录，导入本机音频配置后可执行以下检查：

```bash
set -a
. ./.env
set +a
.venv/bin/python -m mrs_robot_voice --config config/voice.local.toml check --runtime
.venv/bin/python -m mrs_robot_voice --config config/voice.local.toml run
```

应用不会自动加载 `.env`；GUI launcher 会为语音子进程导入该文件。开发者直接运行命令时，需要在启动它的终端或进程环境中导入。上述变量只作用于子进程，不改变系统默认设备。完整流水线启动时已核对实际 PulseAudio 路由。

当前正式输出是 **XVF3800 板载 3.5mm 接口**，不再使用独立 USB2.0 音箱。XVF3800 的 USB 音频播放硬件音量默认是 `PCM Playback Volume = 0/60`（约 -60 dB），PulseAudio 的音量不会自动调整它；`start_voice.sh` 在每次启动语音前会把 `numid=5`、`numid=6` 设为 48/48（PCM -6 dB），把 AIC3104 headphone/line-out 设为 0 dB，并把对应 sink 设为未静音、80%（约 -5.8 dB）。`PulseAudioOutputTransport` 在每次启动 `paplay` 前会再次设置 sink 音量并取消静音，避免 `module-stream-restore` 把设备音量恢复成 10%/-60 dB，出现“TTS 合成正常但音箱没有声音”。`start_voice.sh` 优先使用 `~/respeaker_44mm_firmware/xvf_host_v211.py`（Seeed 官方 `python_control/xvf_host.py`，支持固件 2.1.x 的 AIC3104 电平命令）；不存在时回退旧脚本，AIC3104 设置会被跳过。同时它会强制 card profile 为 `output:analog-stereo+input:analog-stereo`；如果 PulseAudio 自动切到 `iec958-stereo`，`.env` 里的 `analog-stereo` sink 会消失，`paplay` 将持续 Broken pipe、TTS 无声。AIC3104 的 headphone/line-out 模拟增益默认 8 dB，一般无需改动。

## GUI 语音卡片状态

实体机只从主仓控制台控制页的语音卡片启动和停止语音：

- 语音由 GUI 启动时卡片显示“运行中”，停止按钮结束 GUI 子进程；
- 如果语音已在外部启动（例如维护终端运行了 `start_voice.sh`），卡片显示“运行中（外部启动）”，停止按钮也能结束该外部语音进程；
- 导航启动不会自动启动语音，语音启动也不会自动启动导航；需要时分别启动。

## 硬件 AEC 播报打断

现场 profile 的 `[audio] mute_during_speech = false` 时，播报期间不再使用 `AlwaysUserMuteStrategy`，Edge TTS 也不再调用 XVF3800 硬件关麦；麦克风保持开启，靠 XVF3800 硬件 AEC 抵消板载 3.5mm 播放。`start_voice.sh` 每次启动都会写入一组双讲配置：

- `AUDIO_MGR_OP_L/R = [7,3]`：category 7 的自动选择波束是 ASR 路径，播报中保留近端人声；category 6 是语音通信路径，会在双讲时把近端一起压掉。实测原配置停在 `[6,3]`，是“播报中说停完全检测不到”的主要原因。
- `AUDIO_MGR_REF_GAIN = 1.0`、`AEC_FAR_EXTGAIN = 12 dB`：厂商默认的线性 8 倍参考增益约等于 +18 dB，容易把播放链路推到非线性区，AEC 无法建模，后级回声抑制只能连近端一起压。
- `PP_DTSENSITIVE = 15`：两位数范围 10–15 中最偏好双讲的一档，带额外近端检测器。
- `AUDIO_MGR_MIC_GAIN = 90`、`AIC3104_HP/LINEOUT = 0 dB`、PCM -6 dB：给 AEC 留 headroom。
- `AUDIO_MGR_SYS_DELAY = 12`：参考对齐，沿用 48 kHz USB 固件的现场值。

这组值参考了社区现场调优记录（`Kyzcreig/pipecat-esp32-xvf3800` 的 `XVF3800_REGISTER_COOKBOOK.md` 与 `AEC_GAIN_STAGING_POSTMORTEM.md`），仍需在本机声学条件下用双讲测试确认；每次只改一个变量，先测“播报不产生第二轮”，再测“播报中人声仍被检测到”。`PulseAudioOutputTransport` 在收到 `InterruptionFrame` 时会终止当前 `paplay`，避免队列已清空但音箱里还残留缓冲。

连续会话超时为 10 秒。待机 VAD 使用 `confidence=0.6`、`start_secs=0.15`、`stop_secs=0.6`、`min_volume=0.05`；会话 VAD 使用 `confidence=0.5`、`start_secs=0.2`、`stop_secs=0.5`、`min_volume=0.035`，改善 2 米左右的距离识别。播报期间主 VAD 切到 `confidence=0.8`、`start_secs=0.25`、`stop_secs=0.4`、`min_volume=0.18`，双流 R 通道另有独立 VAD：`confidence=0.8`、`start_secs=0.2`、`stop_secs=0.4`、`min_volume=0.06`，播报开始 0.8 秒内忽略、1 秒内去重，避免机器自己的回声把 VAD 长期占在 SPEAKING。播报中只要 VAD 检测到开口，唤醒策略会直接切 AWAKE 并启动用户轮次，不再等完整 ASR 转写。命中 `stop_phrases`（停/停下/停止/别说了/不要说了/安静/闭嘴/住嘴/住口/不说了）时直接丢弃该用户消息并保持静默，不再让模型回“好，我不说了”。KWS 停止词和双流 R 通道命中后走统一的停止意图：广播 `InterruptionFrame`、调用 bridge `/cancel` 取消当前动作，不经过 LLM；长动作回放期间说“暂停/先暂停/暂停一下”和“继续/继续吧/接着来”会直接调用 bridge 的 `/pause`、`/resume`；KWS 也会在动作执行中监听“暂停/继续”，保持或恢复示教回放，不进入 LLM；这些命令即使落在播报期间也会穿透“忽略播放期间转写”的过滤。输出端在打断后丢弃当前句剩余的 TTS 音频帧，直到新的 `BotStartedSpeakingFrame`，防止长句在“停止”后又被重新打开 `paplay`。GUI 语音卡片的“进入待机/恢复唤醒”和“禁用语音/启用语音”通过 `.runtime/voice-control.sock` 控制运行中的语音会话。KWS 在 IDLE 时只处理唤醒词；播报期间也消费音频，但忽略“天智”，只匹配停止词并直接打断；这样 TTS 里的唤醒词不会造成自唤醒。

如果播报中仍然没有 `用户开始说话`，先读 `AEC_SPENERGY_VALUES` 和 `DOA_VALUE` 判断硬件是否检测到近端，再按 `FAR_EXTGAIN` → `SYS_DELAY` → `MIC_GAIN` 的顺序调，不要退回 category 6；category 6 虽然回声小，但会把双讲人声一起压掉，不能作为单一 STT 通道。当前已启用两条独立打断路径：

- **双流采集**：`[audio] dual_stream = true`，`AUDIO_MGR_OP_L=[7,3]` 给 STT，`AUDIO_MGR_OP_R=[6,3]` 给独立的 R 通道 VAD。`PulseAudioInputTransport` 用 `parec --channels=2` 采集，L 进入主流水线，R 只在播报期间做打断评分；R 通道 VAD 命中开口就广播 `InterruptionFrame`。
- **流式 KWS 停止词**：`kws_keywords.txt` 同时包含“天智”“停止/停下/停一下/安静/住手”以及长动作用的“暂停/继续”。实测“不要说了/别说了”在播报回声下容易误命中，已从 KWS 词表移除；这两句仍可由 ASR 停止词路径处理。KWS 在播报期间也消费音频，命中停止词直接广播 `InterruptionFrame`，不等 VAD 状态机或 ASR 整段转写。

两条路径互补：R 通道回声抑制强，适合检测一般插话；KWS 对短停止词的召回更直接，适合“停/安静”这类命令。

## 混合唤醒（KWS + ASR）

`[wake]` 支持可选的 Sherpa-onnx 流式 KWS：

```toml
kws_enabled = true
kws_model_dir = "/home/.../sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01"
kws_keywords_file = "/home/.../sherpa/kws_keywords.txt"
kws_threshold = 0.06
kws_score = 3.5
```

KWS 在会话 IDLE 时读取麦克风音频，命中“天智”后切到 AWAKE；ASR 文本前缀门控继续作为 fallback，KWS 漏掉时仍可由“天智/前置/签字…”文本唤醒。播报期间 KWS 仍消费音频，但忽略“天智”，只匹配停止词并直接打断，因此 TTS 里的唤醒词不会造成自唤醒；动作执行期间也监听“暂停/继续”。模型缺失或加载失败只记录错误，不影响 ASR 门控。

实体机现场只从 GUI 控制页启动语音。GUI 调用 `start_voice.sh`，脚本在需要时启动项目内 Ollama 并托管其生命周期；如果此前已启动的是项目内同一个 Ollama 二进制，launcher 会接管并在停止语音或关闭 GUI 时关闭它。系统或其他目录启动的 Ollama 会被复用但不会停止。不要再从 `.runtime/console/voice.sh` 或独立终端启动第二个语音实例。`run` 命令仅用于开发调试，`check` 与 `smoke` 不会打开声卡。

`llm.max_tokens` 直接传给官方服务，当前默认 128，计量单位是 token，不是汉字数，达到上限可能截断回答。系统提示要求通常用一两句话回答，听不清先询问；这是模型提示，不能保证每次都遵循，也不是播报期间的语音停止功能。

现场 profile 为 `audio.mute_during_speech=false`：播报期间麦克风保持开启，依赖 XVF3800 硬件 AEC、双流 R 通道和 KWS 停止词处理插话。只有把该字段设为 `true` 时才回到官方 `AlwaysUserMuteStrategy`，播报期间忽略用户输入。硬件 AEC 是否有效仍需专门的现场对照，不能仅凭“同一块板”就认为回声已解决。

## 可选插话现场对照

示例配置默认 `audio.mute_during_speech=true` 保持播报期间静音；现场 profile 已设为 `false` 并启用 `dual_stream = true`。插话测试可在独立本机 profile 中改为 false；必须先确认回声控制，避免把音箱声音当作用户输入。无论该设置如何，`[wake]` 唤醒词门控始终生效；短会话超时后同样需要先唤醒。`audio.turn_start` 是旧 profile 字段，当前唤醒模式不使用它。

如果需要软件 AEC 对照，当前 XVF3800 3.5mm 输出与 XVF3800 麦克风可尝试系统已有的 PulseAudio WebRTC AEC，无需改接模拟线或新增处理器。仅现场临时加载模块，不改系统服务、默认输入输出或持久配置。在停止现有语音会话、导入本机 `.env` 后，命令结构如下：

```bash
pactl load-module module-echo-cancel \
  source_master="$PULSE_SOURCE" sink_master="$PULSE_SINK" \
  source_name=mrs_voice_aec_source sink_name=mrs_voice_aec_sink \
  aec_method=webrtc rate=48000 channels=1 channel_map=mono \
  'aec_args="analog_gain_control=0 digital_gain_control=0"'
```

记录返回的模块编号。仅该测试进程改用 `PULSE_SOURCE=mrs_voice_aec_source`、`PULSE_SINK=mrs_voice_aec_sink`，同时让其 PortAudio 输入输出选择 PulseAudio 入口。播放必须经过虚拟输出，不能绕过它直送物理音箱，否则 AEC 没有该播放的参考信号。模块加载成功不等于回声质量通过。

先请求现场安静，用固定样音检查是否产生误轮次，再做人声插话。停止测试进程后用 `pactl unload-module 模块编号` 清理本次模块；恢复原 `.env` 和播报静音 profile 即回到基础模式。不要同时开启两个语音会话。软件 AEC 的效果需要验证近端人声保留、音量与位置变化；不能保证独立设备时钟和本机声学条件下都能稳定工作。

实体机只通过 GUI 控制页启停语音。`run`、Ollama 前台命令仅用于维护和开发排查，不作为第二个现场入口；开始测试前先停止已有的手动语音或 Ollama 进程，避免重复占用音频设备或端口。
