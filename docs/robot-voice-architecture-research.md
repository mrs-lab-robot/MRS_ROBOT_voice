# 机器人语音交互架构调研

调研日期：2026-11-26。本文是候选架构与源码依据，不是实施方案，也不改变当前应用架构。

后续用户已收敛范围：当前只推进预定义动作；系统启停由控制台承担，不纳入部署阶段语音工具；跟随、VLA 与导览等列为未来工作。最新需求边界见 [当前范围](current-scope.md)，本文保留作为架构调研资料。

通过 GitHub 仓库搜索、README、目录树及下列源码进行静态核对。没有安装或运行这些项目，没有测试它们在本机的中文效果、实时性、本体兼容性或声学效果。上游效果描述不等同于本项目验收结果。

## 调研对象与适用范围

| 项目 | 核对到的结构 | 可借鉴之处 | 尚需核对的适用条件 |
| --- | --- | --- | --- |
| [Reachy Mini Conversation App](https://github.com/pollen-robotics/reachy_mini_conversation_app) | 实时会话后端、工具、动作管理器、机器人 SDK；有本地 VAD、待机动作和说话动作 | 最接近“与本体聊天，同时转头、做动作”的应用 | 使用 Reachy 专用 SDK、姿态和动作库；不能直接控制另一台本体 |
| [RobotecAI RAI](https://github.com/RobotecAI/rai) | ASR/TTS agent、ROS 2 消息、LLM agent、ROS 工具、导航与感知扩展 | 将语音、任务推理、执行和状态反馈拆开 | 当前 README 目标平台包含 ROS 2 Jazzy / Ubuntu 24.04 / Python 3.12；语音示例注明临时代码，不能当作完整交互产品 |
| [NASA JPL ROSA](https://github.com/nasa-jpl/rosa) | LangChain agent、机器人说明、可扩展 ROS 工具、工具排除列表 | 自然语言查询状态、诊断系统、调用指定能力 | 主要解决 ROS agent 问题；本次未发现可直接替代当前声学前端的完整方案 |
| [ROS MCP Server](https://github.com/robotmcp/ros-mcp-server) | MCP client → MCP server → rosbridge WebSocket → ROS；支持 topic、service、action | 提供已有的跨进程工具接口，语音应用可以不导入 ROS | 通用 ROS 工具不等于本体技能；ROS action 依赖 rosbridge 支持，需核对版本和实际接口 |
| [小智 ESP32](https://github.com/78/xiaozhi-esp32) | 终端离线唤醒与音频前端、音频传输、后端模型、设备端 MCP 工具 | 唤醒与设备能力可以留在终端，模型服务可独立替换 | 这是 ESP32 固件体系；AEC 与芯片、codec、播放参考通道有关，不能把其能力直接套到桌面 USB 音频 |
| [Hugging Face speech-to-speech](https://github.com/huggingface/speech-to-speech) | 可替换 VAD/STT/LLM/TTS，独立实时后端，WebSocket/WebRTC 与工具调用 | 以统一会话接口分离语音模型后端与本体应用；Reachy 当前应用文档指向它 | 默认模型组合的语言覆盖、内存和加速器要求需单独核对；协议支持的是核心子集 |
| [Pipecat](https://github.com/pipecat-ai/pipecat) | 音频流水线、轮次策略、工具调用、MCP client、实时服务连接 | 当前框架已经具备连接工具服务的官方机制 | 官方示例不提供本体专用技能或控制器 |

补充浏览了 [LiveKit Agents](https://github.com/livekit/agents) 和 [Seeed 的本地 Reachy 对话示例](https://github.com/Seeed-Projects/reachy-mini-loacl-conversation)。前者是另一种会话框架；后者 README 包含 FunASR/Ollama/TTS 和动作，但使用按键录音，ROS/ROS2 集成仍标记为计划。暂不将它们作为已验证的完整替换方案。

## 从源码归纳的层次

下面是用于讨论的功能分层。不同项目会合并其中部分模块，不要求部署成同样数量的进程。

```mermaid
flowchart TB
    Human[用户] --> Front[音频前端：采集、唤醒、VAD、回声处理]
    Front --> Session[会话层：识别、轮次、上下文、模型响应]
    Session --> Speech[语音输出与播放]
    Speech --> Human
    Speech -. 播放参考 .-> Front
    Session --> Tools[工具接口：明确的能力及参数]
    Tools --> Executor[主仓执行层：任务、互斥、取消、状态]
    Executor --> Control[本体控制器或已有导航与规划能力]
    Control --> Body[本体]
    Body --> State[真实状态与执行结果]
    State --> Executor
    Executor --> Session
    Session -. 听、想、说等事件 .-> Behavior[交互动作：注视、待机、说话动作]
    Behavior --> Executor
```

- ASR 模型与部署位置是会话层的选择。更换 Whisper/千问不需要重做本体控制层，也不会自动增加本体能力。
- 模型可选择“点头”“查询电量”等有限工具，工具负责转交请求；本体执行层负责真实执行。是否采用 MCP、已有 API 或另一种连接方式，仍需比较。
- “点一下头”的明确指令与“倾听时注视、说话时轻微运动”的交互动作有不同触发来源，但需要共享执行层，处理头部等同一资源的冲突。
- 点头等短动作与导航等长任务需要不同的结果语义：收到请求、排队、执行中、完成、失败、取消不能混成一个“成功”。
- 本仓继续只负责语音、会话和工具请求；本体动作通过主仓 bridge 执行。如何实现 bridge 尚未确定。

## 有实质参考价值的实现细节

### Reachy：动作与会话分别管理

- `MoveHead` 暴露方向枚举和工具描述，读取当前姿态后生成插值动作，交给 `movement_manager.queue_move()`。
- `moves.py` 用命令队列连接其他线程与动作线程，集中向 SDK 下发目标；主动作顺序运行，叠加说话反应。倾听时限制部分运动，以减少近麦克风电机噪声。
- 文件开头说明称约 100 Hz，但当前常量是 60 Hz；本文不将其当作本机或上游实测频率。
- `BackgroundToolManager` 管理后台任务、进度、完成通知、超时和 Python task 取消。取消 Python task 不自动证明已提交给本体的运动已停止。
- `MoveHead` 返回的状态发生在动作入队后，不能从它的文本推断动作已物理完成。

源码：

- [头部工具](https://github.com/pollen-robotics/reachy_mini_conversation_app/blob/622a3a67582a1eb45c82b51251fa9f61a999b51d/src/reachy_mini_conversation_app/tools/move_head.py)
- [动作管理](https://github.com/pollen-robotics/reachy_mini_conversation_app/blob/622a3a67582a1eb45c82b51251fa9f61a999b51d/src/reachy_mini_conversation_app/moves.py)
- [后台任务](https://github.com/pollen-robotics/reachy_mini_conversation_app/blob/622a3a67582a1eb45c82b51251fa9f61a999b51d/src/reachy_mini_conversation_app/tools/background_tool_manager.py)

### RAI / ROS MCP：执行结果和取消是接口的一部分

RAI 的 Nav2 工具分别提供发目标、读反馈、读结果和取消。ROS MCP Server 的 action 工具接收 feedback/result 并报告超时，另有取消工具。

静态核对还发现两个需要谨慎解释的细节：ROS MCP 的取消响应明确只表示“请求已发出，本体可能仍在执行”；其发目标工具收到 `action_result` 后返回的 `success=True` 也仍要结合 ROS `status` 和具体结果判断任务是否真正成功。适配时不能直接把这些布尔值读成“动作已完成／已停下”。

源码：

- [RAI 导航工具](https://github.com/RobotecAI/rai/blob/93b231013f5cf7b268539481351832fa4d074ef0/src/rai_core/rai/tools/ros2/navigation/nav2.py)
- [ROS MCP 架构](https://github.com/robotmcp/ros-mcp-server/blob/476591ac058f58cae810cc775e50b51f8d3d757c/docs/architecture.md)
- [ROS MCP action 工具](https://github.com/robotmcp/ros-mcp-server/blob/476591ac058f58cae810cc775e50b51f8d3d757c/ros_mcp/tools/actions.py)
- [ROSA agent 与工具配置](https://github.com/nasa-jpl/rosa/blob/ec777da5905aa1d6f78dda92cdc0b8172a328445/src/rosa/rosa.py)

### 声学前端不能由工具协议替代

- Reachy 当前 README 将本地插话标为实验性：本地 Silero 候选先降低后续播放音量，服务端 VAD 确认后才停播；明确仍需测试音箱回声、运动噪声、可闻延迟与 CPU 开销。
- Hugging Face 的可选客户端 AEC 使用 WebRTC AEC3 包装和独立音频进程；文档明确不修正独立输入、输出设备的时钟漂移，并可能同时压低用户人声。因此它提供了可研究的实现，不能由此承诺当前 USB 麦克风与独立 USB 音箱已经能够可靠插话。
- 小智的支持 AFE 的芯片把唤醒、VAD、AEC 接在音频前端。播放参考通道必须是真实播放参考，不能用第二路麦克风冒充；不同芯片和板卡支持不同。

依据：

- [Reachy 插话说明](https://github.com/pollen-robotics/reachy_mini_conversation_app/blob/622a3a67582a1eb45c82b51251fa9f61a999b51d/README.md#configuration)
- [HF AEC 实现与限制说明](https://github.com/huggingface/speech-to-speech/blob/8e48e04f3d1b0acd964bfbdab3b788a57006a80a/docs/echo-cancellation.md)
- [小智音频架构](https://github.com/78/xiaozhi-esp32/blob/9f0dafb2b802bcefcda95ade15c1da41d1f91e27/main/audio/README.md)

## 保留比较的三类方案

| 方向 | 大体结构 | 可能收益 | 主要待核对事项 |
| --- | --- | --- | --- |
| 保留 Pipecat，连接有限本体技能 | 当前会话流水线 → 官方工具调用 → 主仓 bridge | 延续已有验证，改动范围较小，工具清单容易对应现有能力 | 主仓已有哪些稳定接口；状态、取消与执行互斥如何返回 |
| Pipecat 连接现成 ROS 工具服务 | 当前会话流水线 → 官方 MCP client → ROS MCP/rosbridge | 可复用通用状态查询和 ROS 接口调用 | 是否仍需封装本体技能；协议与 ROS 版本；工具数量及选择准确性 |
| 独立实时语音后端与交互应用 | 音频与交互应用 → 实时会话服务；工具 → 主仓执行层 | 模型服务与交互应用分开，便于替换本地或云端服务 | 是否值得改变现有会话边界；中文、资源、协议兼容与声学效果 |

这些方向可以组合，不是必须三选一。RAI/ROSA 也可以作为复杂任务推理层的候选，但目前没有证据表明简单点头、移动就需要再增加一套 agent 框架。MCP 是候选连接协议，不是机器人控制器。

## 后续调研需要回答的问题

1. 主仓是否已有可复用的点头、底盘短移、电量查询、停止接口，以及真实完成反馈？只核对接口，不执行动作。
2. 显式动作指令与自主交互动作各需要多少能力？是否允许聊天时主动点头／转头，尚未由用户确定。
3. 长任务中继续聊天、取消任务与暂停播报分别需要什么行为？停止播报、取消生成、取消工具和本体停稳必须分开定义。
4. 哪些通用 ROS 工具值得暴露，哪些应收敛成本体技能？是否采用 MCP，需要由实际接口和维护成本决定。
5. 若考虑另一种语音后端，先核对中文模型覆盖和资源要求，再决定是否值得做独立验证。目前不进行录音对照或切换服务。

## 版本记录

以下是调研时 GitHub 默认分支的固定提交，不是安装版本；Pipecat 本仓仍固定使用 `v1.17.0`。

| 项目 | 调研提交 |
| --- | --- |
| Reachy Mini Conversation App | `622a3a67582a1eb45c82b51251fa9f61a999b51d` |
| Reachy Mini SDK | `a4e5fcac1ef000889386309bd4e23693f9366ba5` |
| RAI | `93b231013f5cf7b268539481351832fa4d074ef0` |
| ROSA | `ec777da5905aa1d6f78dda92cdc0b8172a328445` |
| ROS MCP Server | `476591ac058f58cae810cc775e50b51f8d3d757c` |
| 小智 ESP32 | `9f0dafb2b802bcefcda95ade15c1da41d1f91e27` |
| HF speech-to-speech | `8e48e04f3d1b0acd964bfbdab3b788a57006a80a` |
| Pipecat 默认分支 | `08ebe185cb77b1ace3214edcee23480b588c8618` |
| LiveKit Agents | `b9b50f2c8cc0b2f5d9d6930649df603a269a73c6` |

Pipecat 本仓版本已有 [Ollama 工具调用示例](https://github.com/pipecat-ai/pipecat/blob/v1.17.0/examples/function-calling/function-calling-ollama.py) 和 [MCP client 示例](https://github.com/pipecat-ai/pipecat/blob/v1.17.0/examples/mcp/mcp-streamable-http.py)。这说明接入机制可复用，不代表本体技能已经实现。
