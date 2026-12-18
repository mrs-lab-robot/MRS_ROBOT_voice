"""Wire upstream Pipecat services using the official local voice-agent example.

Adapted from Pipecat examples; see THIRD_PARTY_NOTICES.md for the BSD license.

References at v1.17.0:
  examples/getting-started/06a-voice-agent-local.py
  examples/transcription/transcription-whisper-local.py
  examples/function-calling/function-calling-ollama.py
  src/pipecat/services/piper/tts.py
"""

import asyncio
from pathlib import Path

from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    EndFrame,
    ErrorFrame,
    UserStartedSpeakingFrame,
    OutputAudioRawFrame,
    TextFrame,
    TTSSpeakFrame,
    InterruptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frame_processor import FrameDirection
from pipecat.workers.runner import WorkerRunner


def audio_device_indices(settings) -> tuple[int | None, int | None]:
    """Resolve configured PortAudio names and reject invalid indices before opening."""
    import pyaudio
    from loguru import logger

    audio = pyaudio.PyAudio()
    try:
        devices = [audio.get_device_info_by_index(i) for i in range(audio.get_device_count())]
        indices = []
        for direction, channels in (("input", "maxInputChannels"), ("output", "maxOutputChannels")):
            name = getattr(settings.audio, f"{direction}_device_name")
            index = getattr(settings.audio, f"{direction}_device_index")
            if name is not None:
                if index is not None:
                    raise ValueError(f"audio.{direction}_device_name 和 device_index 只能配置一个")
                matches = [i for i, device in enumerate(devices)
                           if device["name"] == name and device[channels] > 0]
                if len(matches) != 1:
                    raise ValueError(f"无法唯一匹配 {direction} 音频设备 {name!r}，请运行 devices 核对")
                index = matches[0]
            if index is not None:
                if index >= len(devices) or devices[index][channels] < 1:
                    raise ValueError(f"无效的 {direction} 音频设备索引 {index}，请运行 devices 核对")
                logger.info("{} 音频设备：{}（索引 {}）", direction, devices[index]["name"], index)
            indices.append(index)
        return indices[0], indices[1]
    finally:
        audio.terminate()


async def run_smoke(text: str) -> None:
    from pipecat.processors.filters.identity_filter import IdentityFilter
    worker = PipelineWorker(Pipeline([IdentityFilter()]))
    await worker.queue_frames([TextFrame(text=text), EndFrame()])
    runner = WorkerRunner()
    await runner.add_workers(worker)
    await runner.run()


async def run_voice(settings) -> None:
    from loguru import logger
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.audio.vad.vad_analyzer import VADParams

    # Pipecat 默认 min_volume=0.6（要 60% 满量程音量才认为在说话），正常说话
    # 只有 6~15%，所以默认值下永远检测不到语音——必须调低。stop_secs 也放宽，
    # 默认 0.2 秒会把句子切碎。
    idle_vad = VADParams(confidence=0.6, start_secs=0.15, stop_secs=0.6, min_volume=0.05)
    # 唤醒后的短会话内稍微降低门限，改善 2 米左右的距离识别；待机时保持
    # 严格，避免环境噪声误触发。播报期间再用更高的门限，防止回声占用 VAD。
    session_vad = VADParams(confidence=0.5, start_secs=0.2, stop_secs=0.5, min_volume=0.035)
    barge_in_vad = VADParams(confidence=0.8, start_secs=0.25, stop_secs=0.4, min_volume=0.18)
    vad_analyzer = SileroVADAnalyzer(params=idle_vad)
    from pipecat.observers.loggers.transcription_log_observer import TranscriptionLogObserver
    from pipecat.pipeline.worker import PipelineParams, ProcessorUnusablePolicy
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair,
        LLMUserAggregatorParams,
    )
    from pipecat.services.piper.tts import PiperTTSService
    from pipecat.services.ollama.llm import OLLamaLLMService
    from pipecat.services.whisper.stt import WhisperSTTService
    from pipecat.transcriptions.language import Language
    from pipecat.transports.local.audio import LocalAudioTransport, LocalAudioTransportParams
    from pipecat.turns.user_mute import AlwaysUserMuteStrategy
    from pipecat.turns.user_turn_strategies import UserTurnStrategies

    from .pulse_transport import PulseAudioParams, PulseAudioTransport
    from .wake_filter import WakePhraseFilter
    from .wake_strategy import PrefixWakePhraseUserTurnStartStrategy

    # 不用官方 LocalAudioTransport：PortAudio 在本机打不开 reSpeaker 的采集
    # 通道（被 PulseAudio 独占，录到全零），改用 parec/aplay 子进程。
    transport = PulseAudioTransport(PulseAudioParams(
        input_device=(settings.audio.input_device_name or "").strip() or None,
        output_device=(settings.audio.output_device_name or "").strip() or None,
        input_sample_rate=16000,
        dual_stream=settings.audio.dual_stream,
    ))
    audio_output = transport.output()

    async def on_stt_barge_in(text: str) -> None:
        logger.info("识别到用户插话，停止当前播报：{}", text)
        await transport.input().broadcast_frame(InterruptionFrame)

    async def on_barge_in():
        # R 通道（category 6）专门做打断评分；命中就广播打断帧，
        # observer 会终止当前 paplay，Pipecat 会清空未播的 TTS。
        logger.info("双流打断：停止当前播报")
        await transport.input().broadcast_frame(InterruptionFrame)

    if settings.audio.dual_stream:
        transport.input().set_barge_in_handler(on_barge_in)

    # 结束词处理：tts 和唤醒策略稍后才创建，这里用容器延迟引用
    _late = {}
    led_session = {"active": False}

    async def _end_session(_text: str) -> None:
        from pipecat.frames.frames import TTSSpeakFrame

        logger.info("结束会话，播放告别语")
        # 先清会话标志，避免告别语期间又被当成用户轮次。
        led_session["active"] = False
        vad_analyzer.set_params(idle_vad)
        try:
            speak = _late.get("speak")
            if speak is not None:
                await speak("好，有事叫我")
            else:
                tts_svc = _late.get("tts")
                if tts_svc is not None:
                    await tts_svc.queue_frame(
                        TTSSpeakFrame("好，有事叫我", append_to_context=False))
        except Exception as exc:  # noqa: BLE001
            logger.warning("告别语播放失败：{}", exc)
        from .led import restore_led, unmute_mic

        if settings.audio.mute_during_speech:
            await unmute_mic()
        await restore_led(clear_snapshot=True)
        wake_svc = _late.get("wake")
        if wake_svc is not None:
            try:
                from pipecat.turns.user_start.wake_phrase_user_turn_start_strategy import (
                    _WakeState,
                )

                wake_svc._state = _WakeState.IDLE
            except Exception:  # noqa: BLE001
                pass
    if settings.stt.engine == "qwen3" and settings.stt.model_dir:
        from .qwen3_stt import Qwen3STTService

        stt = Qwen3STTService(
            model_dir=settings.stt.model_dir,
            hotwords_json=settings.stt.hotwords_json or None,
            num_threads=settings.stt.num_threads,
            max_total_len=settings.stt.max_total_len,
            max_new_tokens=settings.stt.max_new_tokens,
            normalize_level=settings.stt.normalize_level,
            language=Language.ZH,
        )
    else:
        if settings.stt.engine == "qwen3":
            logger.warning("stt.engine=qwen3 但未配置 stt.model_dir，回退官方 Whisper")
        stt = WhisperSTTService(
            device=settings.stt.device,
            compute_type=settings.stt.compute_type,
            settings=WhisperSTTService.Settings(model=settings.stt.model, language=Language.ZH),
        )
    from .actions import (
        ACTION_INSTRUCTION, REPLY_NO_SERVICE, REPLY_NOT_READY, REPLY_NOT_TAUGHT,
        BridgeActions,
    )
    from .nav_actions import NAVIGATION_INSTRUCTION, NavActions
    from .task_actions import TASK_INSTRUCTION, TaskActions

    bridge_actions = BridgeActions(settings.actions) if settings.actions.enabled else None
    nav_actions = NavActions(settings.navigation) if settings.navigation.enabled else None
    task_actions = (TaskActions(settings)
                    if settings.navigation.enabled and settings.actions.enabled else None)
    instruction = settings.llm.system_instruction
    if bridge_actions:
        # The bridge owns the taught-motion catalog; read it once so the model
        # can use real keys instead of guessing.
        await bridge_actions.refresh_motions()
        instruction += ACTION_INSTRUCTION
        instruction += bridge_actions.motion_catalog_text()
    else:
        instruction += "当前未接通本体动作工具，不能声称已执行本体动作。"
    if nav_actions:
        await nav_actions.refresh_places()
        # 导航服务可能比语音晚启动；后台补加载地点表，避免模型一直认为
        # 地点表为空而拒绝导航请求。
        asyncio.create_task(nav_actions.background_refresh())
        instruction += NAVIGATION_INSTRUCTION
        instruction += nav_actions.place_catalog_text()
    else:
        instruction += "当前未接通导航工具，不能声称已经导航或到达。"
    if task_actions:
        instruction += TASK_INSTRUCTION
    else:
        instruction += "当前未启用任务编排，不能声称已经完成多步任务。"
    llm = OLLamaLLMService(
        base_url=settings.llm.base_url,
        run_in_parallel=False,
        settings=OLLamaLLMService.Settings(
            model=settings.llm.model,
            system_instruction=instruction,
            max_tokens=settings.llm.max_tokens,
        ),
    )
    if settings.tts.engine == "edge":
        from .edgetts_service import EdgeTTSService

        tts = EdgeTTSService(
            voice=settings.tts.voice,
            rate=settings.tts.rate,
            mute_mic_during_speech=settings.audio.mute_during_speech,
        )
    else:
        tts = PiperTTSService(
            download_dir=Path(settings.tts.download_dir) if settings.tts.download_dir else None,
            settings=PiperTTSService.Settings(voice=settings.tts.piper_voice),
        )
    stt.tts_recent_texts = getattr(tts, "recent_texts", None)
    stt.tts_spoke_recently = getattr(tts, "spoke_recently", None)
    stt.tts_is_playing = audio_output.is_playing
    stt.on_barge_in = on_stt_barge_in
    stt.command_phrases = tuple(
        list(settings.wake.stop_phrases) + list(settings.wake.end_phrases)
        + list(settings.wake.pause_phrases) + list(settings.wake.resume_phrases)
    )

    speech_lock = asyncio.Lock()
    speech_done = asyncio.Event()
    speech_done.set()
    speech_state = {"interrupted": False, "error": False}

    async def speak_and_wait(text: str) -> bool:
        """Speak ``text`` and wait until the output transport has really drained.

        Pipecat's ``queue_frame`` callback fires when a frame is accepted by the
        TTS processor, not when paplay finishes.  The downstream
        ``BotStoppedSpeakingFrame`` observer is the authoritative barrier; it
        waits for ``audio_output.wait_until_idle`` before signalling us.
        """
        try:
            async with speech_lock:
                # Never confuse a previous utterance's stop frame with ours.
                if not speech_done.is_set():
                    try:
                        await asyncio.wait_for(speech_done.wait(), timeout=30)
                    except asyncio.TimeoutError:
                        logger.warning("等待上一段播报结束超时，准备打断后继续")
                        audio_output.interrupt()
                await audio_output.wait_until_idle(timeout=30)
                speech_state["interrupted"] = False
                speech_state["error"] = False
                speech_done.clear()
                await tts.queue_frame(
                    TTSSpeakFrame(text=text, append_to_context=False))
                await asyncio.wait_for(speech_done.wait(), timeout=60)
                await audio_output.wait_until_idle(timeout=30)
                return not speech_state["interrupted"] and not speech_state["error"]
        except Exception as exc:  # noqa: BLE001
            logger.warning("动作语音反馈未能完成：{}", exc)
            return False

    async def on_pause_intent(source: str = "暂停") -> None:
        handled = False
        if task_actions and task_actions.active:
            result = await task_actions.pause_current()
            if isinstance(result, dict) and result.get("status") in {"pausing", "paused"}:
                handled = True
        if not handled and bridge_actions and bridge_actions.busy:
            result = await bridge_actions.pause_current()
            if isinstance(result, dict) and result.get("status") in {
                    "paused", "pausing"}:
                handled = True
            else:
                logger.warning("动作暂停未确认：{}", result)
        if not handled and nav_actions:
            result = await nav_actions.pause_current()
            if isinstance(result, dict) and result.get("status") in {"pausing", "paused"}:
                handled = True
        if not handled:
            logger.info("忽略无目标的暂停词：{}", source)
            return
        await speak_and_wait("好的，已暂停。")

    async def on_resume_intent(source: str = "继续") -> None:
        handled = False
        if task_actions and task_actions.active and task_actions.paused:
            result = await task_actions.resume_current()
            if isinstance(result, dict) and result.get("status") in {
                    "resumed", "accepted", "navigating"}:
                handled = True
        if not handled and bridge_actions and bridge_actions.busy:
            result = await bridge_actions.resume_current()
            if isinstance(result, dict) and result.get("status") in {
                    "resumed", "running", "accepted"}:
                handled = True
            else:
                logger.warning("动作继续未确认：{}", result)
        if not handled and nav_actions:
            result = await nav_actions.resume_current()
            if isinstance(result, dict) and result.get("status") in {
                    "resumed", "accepted", "navigating"}:
                handled = True
        if not handled:
            logger.info("忽略无目标的继续词：{}", source)
            return
        await speak_and_wait("好的，继续。")

    async def on_stop_intent(source: str = "停止") -> None:
        """Independent stop path: stop speech first, then cancel the action."""
        if (not audio_output.is_playing()
                and not (bridge_actions and bridge_actions.busy)
                and not (nav_actions and nav_actions.active)
                and not (task_actions and task_actions.active)):
            # A noise/tail transcript such as "停" must not create a stop
            # event when there is neither speech nor an action to stop.
            logger.info("忽略无目标的停止词：{}", source)
            return
        logger.info("独立停止意图：{}", source)
        await transport.input().broadcast_frame(InterruptionFrame)
        if task_actions:
            await task_actions.cancel_current()
        if bridge_actions:
            await bridge_actions.cancel_current()
        if nav_actions:
            await nav_actions.cancel_current()

    if bridge_actions:
        bridge_actions.speak = speak_and_wait
    if nav_actions:
        nav_actions.speak = speak_and_wait
    if task_actions:
        task_actions.speak = speak_and_wait
    if settings.tts.engine == "edge":
        asyncio.create_task(tts.prewarm(
            ("好", REPLY_NO_SERVICE, REPLY_NOT_READY, REPLY_NOT_TAUGHT)))
    _late["tts"] = tts
    _late["speak"] = speak_and_wait
    llm_tools = []
    if bridge_actions:
        llm_tools += bridge_actions.tools(llm)
    if nav_actions:
        llm_tools += nav_actions.tools(llm)
    if task_actions:
        llm_tools += task_actions.tools(llm)
    context = LLMContext(tools=llm_tools) if llm_tools else LLMContext()
    wake_strategy = PrefixWakePhraseUserTurnStartStrategy(
        phrases=settings.wake.phrases,
        timeout=settings.wake.timeout_secs,
        is_playback_active=audio_output.is_playing,
    )
    _late["wake"] = wake_strategy
    kws = None
    if settings.wake.kws_enabled:
        if settings.wake.kws_model_dir and settings.wake.kws_keywords_file:
            from .kws_wake import KwsWakeProcessor

            kws = KwsWakeProcessor(
                model_dir=settings.wake.kws_model_dir,
                keywords_file=settings.wake.kws_keywords_file,
                threshold=settings.wake.kws_threshold,
                score=settings.wake.kws_score,
                on_keyword=wake_strategy.notify_keyword,
                is_idle=wake_strategy.is_idle,
                is_action_active=lambda: (
                    bool(bridge_actions and bridge_actions.busy)
                    or bool(nav_actions and nav_actions.active)
                    or bool(task_actions and task_actions.active)
                ),
                on_stop_keyword=on_stop_intent,
                on_pause_keyword=on_pause_intent,
                on_resume_keyword=on_resume_intent,
            )
            logger.info("混合唤醒已启用：KWS + ASR 文本门控")
        else:
            logger.warning("wake.kws_enabled=true 但缺少 KWS 模型或关键词文件，继续只用 ASR 门控")
    async def on_voice_control(command: str, text: str = "") -> str:
        from .led import restore_led, wake_led

        if command == "standby":
            led_session["active"] = False
            vad_analyzer.set_params(idle_vad)
            wake_strategy.force_idle()
            await transport.input().broadcast_frame(InterruptionFrame)
            await restore_led(clear_snapshot=True)
            return "standby"
        if command == "wake":
            led_session["active"] = True
            vad_analyzer.set_params(session_vad)
            wake_strategy.set_enabled(True)
            if kws is not None:
                kws.set_enabled(True)
            wake_strategy.force_awake("手动唤醒")
            await wake_led()
            return "awake"
        if command == "disable":
            led_session["active"] = False
            vad_analyzer.set_params(idle_vad)
            wake_strategy.set_enabled(False)
            if kws is not None:
                kws.set_enabled(False)
            await transport.input().broadcast_frame(InterruptionFrame)
            await restore_led(clear_snapshot=True)
            return "disabled"
        if command == "enable":
            wake_strategy.set_enabled(True)
            if kws is not None:
                kws.set_enabled(True)
            wake_strategy.force_idle()
            return "enabled"
        if command == "status":
            if not wake_strategy.enabled:
                return "disabled"
            return "idle" if wake_strategy.is_idle() else "awake"
        if command == "speak":
            text = str(text or "").strip()
            if not text:
                return "empty"
            # Wait until playback actually drains so the caller (tour card)
            # can use this response as the dwell-time barrier.
            ok = await speak_and_wait(text)
            return "spoken" if ok else "failed"
        return "unknown"

    user, assistant = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=vad_analyzer,
            user_mute_strategies=[AlwaysUserMuteStrategy()] if settings.audio.mute_during_speech else [],
            user_turn_strategies=UserTurnStrategies(start=[wake_strategy]),
        ),
    )
    stages = [transport.input()]
    if kws is not None:
        stages.append(kws)
    stages.extend([
        stt, user,
        WakePhraseFilter(
            settings.wake.phrases,
            end_phrases=settings.wake.end_phrases,
            stop_phrases=settings.wake.stop_phrases,
            pause_phrases=settings.wake.pause_phrases,
            resume_phrases=settings.wake.resume_phrases,
            on_end_phrase=_end_session,
            on_stop_phrase=on_stop_intent,
            on_pause_phrase=on_pause_intent,
            on_resume_phrase=on_resume_intent,
        ),
        llm, tts, audio_output, assistant,
    ])
    pipeline = Pipeline(stages)

    class LedStateObserver(BaseObserver):
        _bot_speaking = False

        async def on_push_frame(self, data: FramePushed):
            if not data.first_push:
                return
            from .led import LED_LISTEN, LED_SPEAK, restore_led, set_led

            if isinstance(data.frame, InterruptionFrame):
                # Pipecat clears its queued TTS frames; paplay may still hold
                # buffered audio, so terminate it for an immediate barge-in.
                logger.info("打断帧：停止当前播报")
                audio_output.interrupt()
                speech_state["interrupted"] = True
                speech_done.set()
            if isinstance(data.frame, VADUserStartedSpeakingFrame):
                logger.info("VAD 开口（会话{}，播报{}）",
                            "中" if led_session["active"] else "待机",
                            "中" if self._bot_speaking else "否")
            elif isinstance(data.frame, VADUserStoppedSpeakingFrame):
                logger.info("VAD 静音（会话{}，播报{}）",
                            "中" if led_session["active"] else "待机",
                            "中" if self._bot_speaking else "否")
            elif isinstance(data.frame, UserStartedSpeakingFrame):
                logger.info("用户开始说话（会话{}）", "中" if led_session["active"] else "待机")
                if led_session["active"]:
                    await set_led(LED_LISTEN)
            elif isinstance(data.frame, BotStartedSpeakingFrame):
                if data.direction == FrameDirection.DOWNSTREAM:
                    speech_state["interrupted"] = False
                    speech_state["error"] = False
                    speech_done.clear()
                if not self._bot_speaking:
                    self._bot_speaking = True
                    vad_analyzer.set_params(barge_in_vad)
                transport.input().set_bot_speaking(True)
                logger.info("机器人开始播报")
                await set_led(LED_SPEAK)
            elif isinstance(data.frame, BotStoppedSpeakingFrame):
                if self._bot_speaking:
                    self._bot_speaking = False
                    transport.input().set_bot_speaking(False)
                    # BotStopped is emitted when TTS finishes producing
                    # frames, not when paplay has drained them.  Keep the VAD
                    # state aligned with real playback so the tail cannot be
                    # mistaken for a new user turn.
                    await audio_output.wait_until_idle(timeout=30)
                    vad_analyzer.set_params(session_vad if led_session["active"] else idle_vad)
                else:
                    transport.input().set_bot_speaking(False)
                logger.info("机器人播报结束")
                if settings.audio.mute_during_speech:
                    await audio_output.wait_until_idle(timeout=30)
                    from .led import unmute_mic
                    await unmute_mic()
                await restore_led()
                if data.direction == FrameDirection.DOWNSTREAM:
                    await audio_output.wait_until_idle(timeout=30)
                    speech_done.set()
            elif isinstance(data.frame, ErrorFrame):
                speech_state["error"] = True
                speech_done.set()
                if settings.audio.mute_during_speech:
                    from .led import unmute_mic
                    await unmute_mic()
                await restore_led()

    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
        idle_timeout_secs=None,
        processor_unusable_policy=ProcessorUnusablePolicy.END,
        observers=([
            *([TranscriptionLogObserver()] if settings.logging.level in ("TRACE", "DEBUG") else []),
            LedStateObserver(),
        ]),
    )

    @worker.event_handler("on_pipeline_started")
    async def on_started(worker, frame):
        mode = "播报期间暂停收听，请等播报结束再说话"
        if not settings.audio.mute_during_speech:
            mode = "播报期间保持收听；唤醒词门控仍然生效"
        logger.info("语音流水线已就绪；唤醒词：{}；唤醒后 {} 秒内可连续对话；{}",
                    "、".join(settings.wake.phrases), settings.wake.timeout_secs, mode)
        if bridge_actions:
            state = await bridge_actions.status()
            logger.info("动作服务：ready={} detail={} 动作库={}",
                        state.get("ready"), state.get("detail") or "-",
                        len(state.get("motions") or []))

    @wake_strategy.event_handler("on_wake_phrase_detected")
    async def on_wake_phrase_detected(strategy, phrase):
        logger.info("已识别唤醒词：{}；短会话开始", phrase)
        from .led import wake_led
        led_session["active"] = True
        vad_analyzer.set_params(session_vad)
        await wake_led()

    @wake_strategy.event_handler("on_wake_phrase_timeout")
    async def on_wake_phrase_timeout(strategy):
        logger.info("唤醒短会话已超时，等待下一次唤醒词")
        from .led import restore_led
        led_session["active"] = False
        vad_analyzer.set_params(idle_vad)
        await restore_led(clear_snapshot=True)

    @worker.event_handler("on_pipeline_finished")
    async def on_finished(worker, frame):
        logger.info("语音流水线已结束：{}", type(frame).__name__)
        from .led import restore_led
        await restore_led(clear_snapshot=True)
        if settings.audio.mute_during_speech:
            from .led import unmute_mic
            await unmute_mic()

    runner = WorkerRunner(handle_sigterm=True)
    await runner.add_workers(worker)
    from .control_server import VoiceControlServer

    control_server = VoiceControlServer(
        Path(__file__).resolve().parents[2] / ".runtime" / "voice-control.sock",
        on_voice_control,
    )
    await control_server.start()
    try:
        await runner.run()
    finally:
        await control_server.stop()
