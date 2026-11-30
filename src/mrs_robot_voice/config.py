"""Read the small machine profile used to configure upstream Pipecat services."""

from pathlib import Path
import tomllib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, validate_default=True)


class Logging(Section):
    level: Literal["TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"] = "INFO"


class Audio(Section):
    input_device_index: int | None = Field(default=None, ge=0)
    output_device_index: int | None = Field(default=None, ge=0)
    input_device_name: str | None = Field(default=None, min_length=1)
    output_device_name: str | None = Field(default=None, min_length=1)
    mute_during_speech: bool = True
    turn_start: Literal["default", "transcription"] = "default"


class Wake(Section):
    phrases: list[str] = Field(default_factory=lambda: ["天智"], min_length=1)
    timeout_secs: float = Field(default=10.0, ge=1.0, le=60.0)
    # 命中这些说法就结束会话、回到待机
    end_phrases: list[str] = Field(
        default_factory=lambda: ["休息吧", "回头再聊", "再见", "拜拜", "不聊了"]
    )


class STT(Section):
    # qwen3 = 本地 sherpa-onnx Qwen3-ASR（支持热词偏置，中文更准，默认）
    # whisper = 官方 WhisperSTTService（原实现，保留以便回退）
    engine: Literal["qwen3", "whisper"] = "qwen3"
    model: str = "small"
    device: Literal["cpu", "cuda", "auto"] = "cpu"
    compute_type: str = "int8"
    model_dir: str = ""
    hotwords_json: str = ""
    num_threads: int = Field(default=4, ge=1, le=32)
    max_total_len: int = Field(default=1024, ge=256)
    max_new_tokens: int = Field(default=64, ge=8)
    normalize_level: bool = True


class LLM(Section):
    base_url: str = ""
    model: str = "qwen3:4b-instruct"
    # 系统提示词可以写在配置里，也可以指向独立文件（规划建议独立可配置）
    system_prompt_file: str = ""
    system_instruction: str = "你是一位中文语音助手。先直接回答问题，通常只说一两句，总计不超过五十个汉字。听不明白时简短询问，不猜测词义、不自行扩展话题。用户要求停止说话时只回答‘好的’。不使用 Markdown、列表或表情符号。"
    max_tokens: int = Field(default=160, ge=1)


class TTS(Section):
    # edge = 微软「晓晓」（原语音助手音色，需联网）；piper = 完全离线，音色不同
    engine: Literal["edge", "piper"] = "edge"
    voice: str = "zh-CN-XiaoxiaoNeural"        # edge 音色
    rate: str = "-8%"                          # edge 语速
    piper_voice: str = "zh_CN-huayan-medium"    # piper 音色
    download_dir: str = ""


class Actions(Section):
    enabled: bool = False
    socket_path: str = ""
    timeout_secs: float = Field(default=20.0, ge=18.0, le=60.0)
    # 直接走 ROS（手臂/夹爪/底盘/示教动作）。Pipecat 在 Python 3.11，
    # 无法 import rclpy，所以通过系统 Python 3.10 子进程执行。
    # 关闭时行为与原来一致（只有头部走主仓 Unix socket Bridge）。
    direct_ros: bool = False
    ros_python: str = "/usr/bin/python3"
    ros_script: str = ""
    ros_setup: str = (
        "source /opt/ros/humble/setup.bash >/dev/null 2>&1; "
        "source ~/openflex_all/openflex_ws/install/setup.bash >/dev/null 2>&1;"
    )


class Settings(Section):
    logging: Logging = Field(default_factory=Logging)
    audio: Audio = Field(default_factory=Audio)
    wake: Wake = Field(default_factory=Wake)
    stt: STT = Field(default_factory=STT)
    llm: LLM = Field(default_factory=LLM)
    tts: TTS = Field(default_factory=TTS)
    actions: Actions = Field(default_factory=Actions)

    def runtime_errors(self) -> list[str]:
        from pydantic import TypeAdapter, ValidationError
        errors = []
        try:
            url = TypeAdapter(HttpUrl).validate_python(self.llm.base_url)
            if url.username or url.password or url.query or url.fragment:
                raise ValueError("服务地址不能包含凭据、查询或片段")
        except (ValidationError, ValueError):
            errors.append("请在 llm.base_url 配置 Ollama 的 HTTP(S) /v1 服务地址")
        if not self.llm.model.strip():
            errors.append("llm.model 不能为空")
        if not self.tts.voice.strip():
            errors.append("tts.voice 不能为空")
        if not self.wake.phrases or any(not phrase.strip() for phrase in self.wake.phrases):
            errors.append("wake.phrases 至少需要一个非空唤醒词")
        if self.tts.download_dir and Path(self.tts.download_dir).exists() and not Path(self.tts.download_dir).is_dir():
            errors.append("tts.download_dir 必须是目录")
        if self.actions.enabled and not self.actions.socket_path.strip():
            errors.append("启用动作时必须配置 actions.socket_path，指向主仓动作 bridge 的 Unix socket")
        return errors


def load_settings(path: Path | None) -> Settings:
    if path is None:
        return Settings()
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    settings = Settings.model_validate(data)
    base = path.resolve().parent
    for attr in ("model_dir", "hotwords_json"):
        value = getattr(settings.stt, attr)
        if value:
            setattr(settings.stt, attr, str((base / Path(value).expanduser()).resolve()))
    if settings.tts.download_dir:
        settings.tts.download_dir = str((base / Path(settings.tts.download_dir).expanduser()).resolve())
    if settings.actions.socket_path:
        settings.actions.socket_path = str((base / Path(settings.actions.socket_path).expanduser()).resolve())
    if settings.actions.ros_script:
        settings.actions.ros_script = str((base / Path(settings.actions.ros_script).expanduser()).resolve())
    if settings.llm.system_prompt_file:
        prompt_path = (base / Path(settings.llm.system_prompt_file).expanduser()).resolve()
        try:
            settings.llm.system_instruction = prompt_path.read_text(encoding="utf-8").strip()
            settings.llm.system_prompt_file = str(prompt_path)
        except OSError:
            pass
    return settings
