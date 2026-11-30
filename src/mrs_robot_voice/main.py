"""Minimal command entry point for configuration and the upstream service pipeline."""

import argparse
import asyncio
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
import json
from pathlib import Path
import platform
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description="MRS_ROBOT Pipecat 官方组件语音入口")
    parser.add_argument("--config", type=Path, help="本机 TOML 配置文件")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="检查 Python、Pipecat 版本和配置")
    check.add_argument("--runtime", action="store_true", help="另检查服务配置及官方语音组件能否导入；不加载模型")
    smoke = commands.add_parser("smoke", help="运行无需硬件和模型的官方 IdentityFilter 流水线")
    smoke.add_argument("--text", default="Pipecat 框架已就绪")
    commands.add_parser("devices", help="枚举 PortAudio 设备，不录音或播放")
    commands.add_parser("actions-status", help="只读检查主仓头部动作服务，不执行动作")
    commands.add_parser("run", help="启动由 Pipecat 官方服务组成的中文语音对话")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error("需要独立 Python 3.11 或更高版本")

    from .config import load_settings
    try:
        settings = load_settings(args.config)
        pipecat_version = version("pipecat-ai")
    except (OSError, ValueError, TypeError, PackageNotFoundError) as exc:
        parser.error(str(exc))
    if pipecat_version != "1.17.0":
        parser.error(f"需要 Pipecat 1.17.0，当前为 {pipecat_version}")

    from loguru import logger
    logger.remove()
    logger.add(sys.stderr, level=settings.logging.level)

    if args.command == "check":
        errors = []
        if args.runtime:
            errors.extend(settings.runtime_errors())
            modules = ["pipecat.services.whisper.stt",
                       "pipecat.services.ollama.llm",
                       "pipecat.turns.user_start", "mrs_robot_voice.pulse_transport",
                       "mrs_robot_voice.wake_filter", "mrs_robot_voice.wake_strategy",
                       "mrs_robot_voice.edgetts_service"]
            if settings.stt.engine == "qwen3":
                modules.append("mrs_robot_voice.qwen3_stt")
            if settings.tts.engine == "edge":
                modules.append("edge_tts")
            else:
                modules.append("pipecat.services.piper.tts")
            if settings.actions.enabled:
                modules.append("mrs_robot_voice.actions")
            if settings.wake.kws_enabled:
                modules.extend(["sherpa_onnx", "mrs_robot_voice.kws_wake"])
            for name in modules:
                try:
                    import_module(name)
                except (ImportError, OSError) as exc:
                    errors.append(f"{name}: {exc}")
        print(json.dumps({"python": platform.python_version(), "pipecat": pipecat_version,
                          "scope": "runtime-imports" if args.runtime else "config",
                          "ok": not errors, "errors": errors}, ensure_ascii=False))
        return 1 if errors else 0

    if args.command == "devices":
        import pyaudio
        audio = pyaudio.PyAudio()
        try:
            print(json.dumps([audio.get_device_info_by_index(i) for i in range(audio.get_device_count())], ensure_ascii=False))
        finally:
            audio.terminate()
        return 0

    if args.command == "actions-status":
        if not settings.actions.enabled or not settings.actions.socket_path:
            parser.error("请先配置 actions.enabled 和 actions.socket_path")
        from .actions import HeadActions
        state = asyncio.run(HeadActions(settings.actions).status())
        print(json.dumps(state, ensure_ascii=False))
        return 0 if state.get("ready") else 1

    if args.command == "smoke":
        from .pipeline import run_smoke
        asyncio.run(run_smoke(args.text))
        print(json.dumps({"type": "pipeline.smoke", "text": args.text, "ok": True}, ensure_ascii=False))
        return 0

    errors = settings.runtime_errors()
    if errors:
        parser.error("；".join(errors))
    from .pipeline import run_voice
    try:
        asyncio.run(run_voice(settings))
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        logger.error("官方语音链路运行失败：{}", exc)
        return 1
    return 0
