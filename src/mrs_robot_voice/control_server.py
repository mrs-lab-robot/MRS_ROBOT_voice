"""Small Unix-socket control endpoint for the running voice session.

GUI uses it for standby/wake and enable/disable without restarting the voice
process.  The socket lives under the project's `.runtime` directory and only
accepts local JSON lines.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from loguru import logger


class VoiceControlServer:
    def __init__(self, path: Path | str, on_command):
        self._path = Path(path)
        self._on_command = on_command
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._path.unlink()
        except FileNotFoundError:
            pass
        self._server = await asyncio.start_unix_server(self._handle, path=str(self._path))
        logger.info("语音会话控制已就绪：{}", self._path)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        try:
            self._path.unlink()
        except FileNotFoundError:
            pass

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=2)
            message = json.loads(line.decode("utf-8")) if line else {}
            command = str(message.get("cmd", "")).strip().lower()
            result = await self._on_command(command)
            payload = {"ok": True, "result": result}
        except Exception as exc:  # noqa: BLE001
            logger.warning("语音会话控制失败：{}", exc)
            payload = {"ok": False, "error": str(exc)}
        try:
            writer.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
        except Exception:  # noqa: BLE001
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
