"""Small policy wrapper around Pipecat's wake phrase strategy.

Pipecat owns the turn state machine.  This wrapper only narrows matching to the
start of the accumulated transcription and exposes a synchronous hook for
wake feedback.
"""

from __future__ import annotations

from collections.abc import Callable
import time

from loguru import logger

from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.turns.user_start import WakePhraseUserTurnStartStrategy
from pipecat.turns.user_start.wake_phrase_user_turn_start_strategy import _WakeState


class PrefixWakePhraseUserTurnStartStrategy(WakePhraseUserTurnStartStrategy):
    """Use the upstream wake strategy with a strict utterance-prefix match."""

    def is_idle(self) -> bool:
        return self._state is _WakeState.IDLE

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        if not self._enabled:
            self._accumulated_text = ""
            self.force_idle()

    def force_idle(self) -> None:
        if self._state is not _WakeState.IDLE:
            self._transition_to_idle()

    def force_awake(self, phrase: str = "手动唤醒") -> None:
        if self._state is not _WakeState.AWAKE:
            self._transition_to_awake(phrase)

    def notify_keyword(self, phrase: str = "天智") -> bool:
        """External KWS hook; must be called on the event-loop thread."""
        if not self._enabled:
            return False
        if self._state is not _WakeState.IDLE:
            return False
        self._transition_to_awake(phrase)
        return True

    def __init__(
        self,
        *,
        on_wake_detected: Callable[[str], None] | None = None,
        is_playback_active=None,
        **kwargs,
    ):
        self._on_wake_detected = on_wake_detected
        self._is_playback_active = is_playback_active or (lambda: False)
        self._bot_speaking = False
        self._bot_started_at = 0.0
        self._enabled = True
        super().__init__(**kwargs)

    async def process_frame(self, frame):
        if not self._enabled:
            return None
        if isinstance(frame, BotStartedSpeakingFrame):
            self._bot_speaking = True
            self._bot_started_at = time.monotonic()
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._bot_speaking = False
            self._bot_started_at = 0.0
        if (isinstance(frame, VADUserStartedSpeakingFrame)
                and self._is_playback_active()):
            # The speaker is still draining audio.  The main (L/category-7)
            # VAD hears too much of the robot's own tail here; rely on the
            # R-channel VAD and KWS stop words for barge-in instead.
            return None
        if (isinstance(frame, VADUserStartedSpeakingFrame)
                and self._bot_speaking
                and time.monotonic() - self._bot_started_at < 0.8):
            # 忽略播报起始阶段的回声；真实插话在 0.8 秒后仍可打断。
            return None
        if (isinstance(frame, VADUserStartedSpeakingFrame)
                and self._bot_speaking
                and self._state is _WakeState.IDLE):
            # Fast barge-in path: while the bot is speaking, a VAD onset is
            # enough to interrupt. Waiting for the final ASR transcript makes
            # short stop words ("停") arrive only after several utterances.
            logger.info("播报中检测到开口：立即打断并开启会话")
            self._transition_to_awake("打断")
            await self.report_user_turn_started()
            return None
        return await super().process_frame(frame)

    def _check_wake_phrase(self, text: str) -> bool:
        # Keep the upstream accumulation and phrase patterns, but match only
        # from the first non-whitespace character.  A later mention such as
        # "你好，天智" must not open a voice session.
        self._accumulated_text += " " + self._strip_punctuation(text)
        if len(self._accumulated_text) > 250:
            self._accumulated_text = self._accumulated_text[-250:]

        candidate = self._accumulated_text.lstrip()
        for phrase, pattern in self._patterns:
            if pattern.match(candidate):
                self._transition_to_awake(phrase)
                return True
        # A final transcript is a complete utterance.  Reset here, otherwise
        # one non-wake sentence ("啊，一个") poisons every later wake attempt
        # and "天智，你好" can never match the accumulated prefix again.
        self._accumulated_text = ""
        return False

    def _transition_to_awake(self, phrase: str):
        if self._on_wake_detected is not None:
            self._on_wake_detected(phrase)
        super()._transition_to_awake(phrase)
