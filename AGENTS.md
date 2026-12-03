# MRS_ROBOT_voice 协作约定

## 项目边界

- 本仓是基于 Pipecat 的独立语音应用，使用独立 Python 环境，最低 Python 3.11。
- 本仓当前位于主仓目录下的 `openflex_all/MRS_ROBOT_voice/`，但保留自己的 `.git`；业务代码不能依赖这个物理路径。
- 当前正式 profile 使用本地 Qwen3-ASR / 官方 Ollama、Edge「晓晓」、本地 PulseAudio 双流 transport、VAD、KWS+ASR 混合唤醒、播报期 AEC 打断和 GUI 唯一入口；所有动作工具统一经主仓 `openflex_action_bridge` 执行，长动作非阻塞受理并支持 `/pause`、`/resume`。`patches/openflex-head-actions.patch` 已应用到主仓并完成构建安装，实际状态与现场验收范围见 `docs/development.md`。
- 以 Pipecat 官方组件、示例和默认行为为主，非必要不自写实现；需要新增设备或本体适配代码时先说明必要性并询问用户。
- 新的语音链路以 Pipecat 为基础；不要把旧语音主循环、临时文件协议或机器路径复制进来。
- 语音仓负责音频、对话和工具请求。语音直连工具只开放头部点头/摇头/回正；手臂、夹爪、底盘等动作只能通过动作库回放。所有执行仍经主仓 `openflex_action_bridge`，不在本仓导入 rclpy 或直接发送电机/速度命令。
- 正式 profile 使用本地 Qwen3-ASR；Whisper 仅作为回退。热词只偏置“夹爪”，不要批量加入动作词，避免模型复述词表。
- 不因本仓开发顺手修改主仓、仿真仓或系统服务；跨仓改动需在任务中明确范围。

## 配置与依赖

- Python 依赖和命令入口统一放在 `pyproject.toml`；保持 Pipecat 版本与已核对 API 一致。
- 只有 `config/*.example.toml` 示例配置入仓；真实配置、凭据、模型、录音和运行时产物不提交。
- 机器路径、设备名称和服务地址通过配置提供；不写入通用代码或文档。
- 先读取现有源码和文档，只实现当前任务涉及的功能；不提前增加多套 provider、兼容层或抽象框架。

## 开发与验证

- 应用入口为 `mrs-robot-voice` 或 `python -m mrs_robot_voice`；流水线入口为 `src/mrs_robot_voice/pipeline.py`。
- 默认不新增测试。优先做语法检查、配置检查、`check` 和无需硬件的 `smoke` 验证。
- 麦克风、播放、模型下载和本体动作按任务需要执行，不把它们当作默认检查步骤。
- 交付时说明实际修改、验证范围与未验证事项。不要把最小流水线通过描述为完整语音功能通过。
- 未经明确要求，不执行 git add、commit、push，也不创建 GitHub 远程仓库。
- 项目术语使用“本体”；“环境”包含背景、台面和灯光。
