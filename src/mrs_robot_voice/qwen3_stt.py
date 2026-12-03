"""基于 sherpa-onnx Qwen3-ASR 的 Pipecat STT 服务。

替换官方 `WhisperSTTService`，保留 Pipecat 的 `SegmentedSTTService` 契约
（VAD 切段 → run_stt → TranscriptionFrame），因此流水线其余部分不用改。

为什么用它：实测同一批中文指令，Whisper / SenseVoice / Paraformer 在
「夹爪」这个词上全错，而 Qwen3-ASR 支持**热词偏置**，加上领域词后能correct。

两个必须注意的实现细节：
  - `wants_wav_segments = False`：本地模型要原始 PCM，不要 WAV 容器
  - `max_total_len` 必须显式给足：热词占 prompt token，默认值太小会让
    decoder 直接返回空串（表现为「听不到用户说话」）
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Sequence

import numpy as np
from loguru import logger
from typing_extensions import override

from pipecat.frames.frames import ErrorFrame, Frame, TranscriptionFrame
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601
from pipecat.utils.tracing.service_decorators import traced_stt

from .text_fix import build_hotwords, clean, looks_like_hotword_spam


class Qwen3STTService(SegmentedSTTService):
    """本地 Qwen3-ASR-0.6B（ONNX / CPU），带热词偏置与文本清洗。"""

    def __init__(
        self,
        *,
        model_dir: str,
        hotwords_json: str | None = None,
        hotwords: str | None = None,
        num_threads: int = 4,
        max_total_len: int = 1024,
        max_new_tokens: int = 64,
        language: Language | None = Language.ZH,
        normalize_level: bool = True,
        end_phrases: Sequence[str] | None = None,
        on_end_phrase=None,
        **kwargs,
    ):
        # 本地模型自己处理 PCM，不要 WAV 容器；固定 16k
        self._wants_wav = False
        # Pipecat 1.17 要求所有 settings 字段显式初始化，否则启动时报 ERROR
        from pipecat.services.settings import STTSettings

        _kwargs = dict(kwargs)
        _kwargs.setdefault(
            "settings", STTSettings(model="qwen3-asr-0.6b", language=language)
        )
        super().__init__(sample_rate=16000, **_kwargs)

        import sherpa_onnx

        self._language = language
        self._normalize_level = normalize_level
        self._end_phrases = list(end_phrases or [])
        self._on_end_phrase = on_end_phrase
        self._hotwords = hotwords if hotwords is not None else build_hotwords(hotwords_json)
        # Set by the pipeline after TTS creation; returns recently spoken texts.
        self.tts_recent_texts = None
        self.tts_spoke_recently = None
        self.tts_is_playing = None
        self.command_phrases: tuple[str, ...] = ()
        self.on_barge_in = None

        logger.info(
            "加载 Qwen3-ASR：{}（热词 {} 个，max_total_len={}）",
            model_dir, len(self._hotwords.split()), max_total_len,
        )
        self._asr = sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
            conv_frontend=f"{model_dir}/conv_frontend.onnx",
            encoder=f"{model_dir}/encoder.int8.onnx",
            decoder=f"{model_dir}/decoder.int8.onnx",
            tokenizer=f"{model_dir}/tokenizer",
            num_threads=num_threads,
            sample_rate=16000,
            feature_dim=80,
            decoding_method="greedy_search",
            debug=False,
            provider="cpu",
            max_new_tokens=max_new_tokens,
            max_total_len=max_total_len,
            hotwords=self._hotwords,
        )
        logger.info("Qwen3-ASR 就绪；热词：{}", self._hotwords[:100])

    # ── SegmentedSTTService 契约 ────────────────────────────
    @property
    @override
    def wants_wav_segments(self) -> bool:
        return self._wants_wav

    @property
    @override
    def segment_sample_rate(self) -> int:
        return 16000

    @traced_stt
    async def _handle_transcription(
        self, transcript: str, is_final: bool, language: Language | None = None
    ):
        """Pipecat 的转写回调钩子（与官方 Whisper 同签名），这里只承载 tracing。"""

    def _transcribe_sync(self, audio_float: np.ndarray) -> str:
        """同步识别（在 worker 线程里跑，避免阻塞事件循环）。"""
        if self._normalize_level and audio_float.size:
            rms = float(np.sqrt(np.mean(audio_float ** 2)))
            # 远场/小声时先把电平抬到约 -24dBFS，上限 8 倍，避免把底噪放大
            if rms > 1e-4:
                gain = min(8.0, 0.06 / rms)
                if gain > 1.2:
                    audio_float = np.clip(audio_float * gain, -1.0, 1.0)
        stream = self._asr.create_stream()
        stream.accept_waveform(16000, audio_float)
        self._asr.decode_stream(stream)
        return (stream.result.text or "").strip()

    def _looks_like_echo(self, text: str) -> bool:
        recent = self.tts_recent_texts
        if recent is None:
            return False
        try:
            spoken = recent()
        except Exception:  # noqa: BLE001
            return False
        compact = text.replace(" ", "")
        if not compact:
            return False
        for item in spoken:
            item = item.replace(" ", "")
            if compact in item:
                return True
            if len(compact) >= 3:
                overlap = len(set(compact) & set(item))
                if overlap / len(set(compact)) >= 0.6:
                    return True
        return False

    @staticmethod
    def _looks_like_short_noise(text: str) -> bool:
        compact = text.replace("，", "").replace("。", "").replace(" ", "")
        return compact in {
            "这个", "就是", "对", "中", "重点", "就", "句",
            "整机感觉", "控制拍摄", "重点就", "就是就是",
        }

    @override
    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame, None]:
        """把一段 16-bit PCM（16k）转成文本帧。"""
        try:
            audio_float = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
            await self.start_processing_metrics()
            text = await asyncio.to_thread(self._transcribe_sync, audio_float)
            await self.stop_processing_metrics()

            if not text:
                return
            if looks_like_hotword_spam(text, self._hotwords):
                logger.warning("疑似复述热词表，丢弃本次结果：{}", text[:60])
                return
            fixed = clean(text)
            if fixed != text:
                logger.info("文本纠错：{} → {}", text, fixed)
            # 去掉句末标点，后续意图匹配更干净
            fixed = fixed.rstrip("。！？.!? ")
            if not fixed:
                return

            is_playing = self.tts_is_playing
            if is_playing is not None:
                try:
                    playback_active = is_playing()
                except Exception:  # noqa: BLE001
                    playback_active = False
                if playback_active:
                    is_command = any(
                        phrase in fixed for phrase in self.command_phrases
                    )
                    if not is_command:
                        if self._looks_like_echo(fixed) or self._looks_like_short_noise(fixed):
                            logger.info("忽略播放期间的疑似回声/噪声：{}", fixed)
                            return
                        # A real user barge-in: stop the current speech, then
                        # let the transcript continue into the user turn.
                        logger.info("播放期间识别到用户插话：{}", fixed)
                        if self.on_barge_in is not None:
                            try:
                                await self.on_barge_in(fixed)
                            except Exception:  # noqa: BLE001
                                logger.exception("播放期插话回调失败")

            recent = self.tts_recent_texts
            if recent is not None and len(fixed) >= 3:
                try:
                    spoken = recent()
                except Exception:  # noqa: BLE001
                    spoken = []
                compact = fixed.replace(" ", "")
                if any(compact in item.replace(" ", "") for item in spoken):
                    logger.info("忽略疑似机器人播报回声：{}", fixed)
                    return

            # Only reject a short, known ASR-noise token right after speech.
            # Do not drop every short utterance: "你好", "我是天智" and
            # "天之境"(->天智) are legitimate user turns.
            spoke_recently = self.tts_spoke_recently
            if spoke_recently is not None:
                compact_noise = (
                    fixed.replace("，", "").replace("。", "").replace(" ", "")
                )
                noise = {
                    "这个", "就是", "对", "中", "重点", "就", "句",
                    "整机感觉", "控制拍摄", "重点就", "就是就是",
                }
                if compact_noise in noise:
                    try:
                        recent_spoken = spoke_recently()
                    except Exception:  # noqa: BLE001
                        recent_spoken = False
                    if recent_spoken:
                        logger.info("忽略播报后的短噪声：{}", fixed)
                        return

            await self._handle_transcription(fixed, True, self._language)
            logger.info("识别：{}", fixed)

            # 结束词：命中就播放告别语并退出会话，不把这句话送进 LLM
            if self._end_phrases and any(p in fixed for p in self._end_phrases):
                logger.info("结束词命中：{}", fixed)
                if self._on_end_phrase is not None:
                    try:
                        await self._on_end_phrase(fixed)
                    except Exception as e:  # noqa: BLE001
                        logger.warning("结束会话失败：{}", e)
                return

            yield TranscriptionFrame(
                fixed, self._user_id, time_now_iso8601(), self._language
            )
        except Exception as e:  # noqa: BLE001
            logger.exception("Qwen3-ASR 识别失败")
            yield ErrorFrame(f"Qwen3-ASR 识别失败: {e}")
