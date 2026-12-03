"""Remove the wake phrase from the user message before LLM inference."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable

from loguru import logger

from pipecat.frames.frames import LLMContextFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor


_PREFIX_SEPARATORS = " \t\r\n,，。.!！?？、:：;；"
_STOP_SEPARATORS = re.compile(r"[\s，,。.!！?？、:：;；]+")
_STOP_TAILS = {"", "吧", "啊", "呀", "了", "下", "一下", "下来", "说话", "说", "讲话", "播报", "播放"}


def matches_exact_command(text: str, phrases: tuple[str, ...]) -> bool:
    compact = _STOP_SEPARATORS.sub("", text)
    if not compact:
        return False
    for phrase in phrases:
        target = _STOP_SEPARATORS.sub("", phrase)
        if not target:
            continue
        if compact == target or compact in {target + "吧", target + "啊", target + "呀", target + "了"}:
            return True
    return False


def is_stop_command(text: str, phrases: tuple[str, ...]) -> bool:
    """Return True only when the utterance is made of stop commands.

    The previous substring check treated "他现在就停了" as a stop command
    because it contains "停".  Strip punctuation, remove every configured
    stop phrase (longest first) and accept only a near-empty remainder.
    """
    compact = _STOP_SEPARATORS.sub("", text)
    if not compact or len(compact) > 20:
        return False
    ordered = sorted((p for p in phrases if p), key=len, reverse=True)
    residual = compact
    for phrase in ordered:
        residual = residual.replace(phrase, "")
    if residual in _STOP_TAILS:
        return True
    for phrase in ordered:
        if compact.startswith(phrase) and compact[len(phrase):] in _STOP_TAILS:
            return True
    return False


def strip_wake_prefix(text: str, phrases: list[str]) -> str:
    """Strip one or more wake phrases at the start of a transcript."""
    remaining = text.strip().lstrip(_PREFIX_SEPARATORS)
    normalized = sorted(
        (phrase.strip() for phrase in phrases if phrase.strip()),
        key=len,
        reverse=True,
    )
    while remaining:
        for phrase in normalized:
            # The upstream wake strategy permits whitespace between phrase
            # characters (Whisper may return ``天 智``). Consume the same
            # spelling here so the LLM never sees a stray wake word.
            compact = re.sub(r"\s+", "", phrase)
            if not compact:
                continue
            pattern = r"".join(f"{re.escape(char)}\\s*" for char in compact)
            match = re.match(pattern, remaining)
            if match:
                remaining = remaining[match.end():].lstrip(_PREFIX_SEPARATORS)
                break
        else:
            break
    return remaining


class WakePhraseFilter(FrameProcessor):
    """Keep the wake phrase out of the LLM context without changing STT."""

    def __init__(
        self,
        phrases: list[str],
        acknowledgement_done: asyncio.Event | None = None,
        end_phrases: list[str] | None = None,
        on_end_phrase: Callable[[str], Awaitable[None]] | None = None,
        on_stop_phrase: Callable[[str], Awaitable[None]] | None = None,
        pause_phrases: list[str] | None = None,
        resume_phrases: list[str] | None = None,
        on_pause_phrase: Callable[[str], Awaitable[None]] | None = None,
        on_resume_phrase: Callable[[str], Awaitable[None]] | None = None,
        stop_phrases: list[str] | None = None,
    ):
        super().__init__(name="WakePhraseFilter")
        self._phrases = phrases
        self._acknowledgement_done = acknowledgement_done
        self._end_phrases = tuple(p.strip() for p in (end_phrases or []) if p.strip())
        self._on_end_phrase = on_end_phrase
        self._on_stop_phrase = on_stop_phrase
        self._pause_phrases = tuple(p.strip() for p in (pause_phrases or []) if p.strip())
        self._resume_phrases = tuple(p.strip() for p in (resume_phrases or []) if p.strip())
        self._on_pause_phrase = on_pause_phrase
        self._on_resume_phrase = on_resume_phrase
        self._stop_phrases = tuple(p.strip() for p in (stop_phrases or []) if p.strip())

    async def _wait_for_acknowledgement(self) -> None:
        if self._acknowledgement_done is None or self._acknowledgement_done.is_set():
            return
        try:
            await asyncio.wait_for(
                asyncio.shield(self._acknowledgement_done.wait()), timeout=15.0,
            )
        except asyncio.TimeoutError:
            # A failed audio sink must not leave the conversation blocked forever.
            self._acknowledgement_done.set()

    async def process_frame(self, frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame) and direction == FrameDirection.DOWNSTREAM:
            await self._wait_for_acknowledgement()
            messages = frame.context.messages
            if messages and messages[-1].get("role") == "user":
                content = messages[-1].get("content")
                if isinstance(content, str):
                    cleaned = strip_wake_prefix(content, self._phrases)
                    if (cleaned and self._on_end_phrase is not None
                            and any(phrase in cleaned for phrase in self._end_phrases)):
                        updated = list(messages)
                        updated.pop()
                        frame.context.set_messages(updated)
                        await self._on_end_phrase(cleaned)
                        return
                    if (cleaned and self._stop_phrases
                            and is_stop_command(cleaned, self._stop_phrases)):
                        logger.info("停止播报，保持静默：{}", cleaned)
                        updated = list(messages)
                        updated.pop()
                        frame.context.set_messages(updated)
                        if self._on_stop_phrase is not None:
                            await self._on_stop_phrase(cleaned)
                        return
                    if (cleaned and self._pause_phrases
                            and matches_exact_command(cleaned, self._pause_phrases)):
                        logger.info("暂停命令：{}", cleaned)
                        updated = list(messages)
                        updated.pop()
                        frame.context.set_messages(updated)
                        if self._on_pause_phrase is not None:
                            await self._on_pause_phrase(cleaned)
                        return
                    if (cleaned and self._resume_phrases
                            and matches_exact_command(cleaned, self._resume_phrases)):
                        logger.info("继续命令：{}", cleaned)
                        updated = list(messages)
                        updated.pop()
                        frame.context.set_messages(updated)
                        if self._on_resume_phrase is not None:
                            await self._on_resume_phrase(cleaned)
                        return
                    if cleaned != content:
                        updated = list(messages)
                        if cleaned:
                            updated[-1] = {**messages[-1], "content": cleaned}
                        else:
                            updated.pop()
                        frame.context.set_messages(updated)
                        if not cleaned:
                            return
        await self.push_frame(frame, direction)
