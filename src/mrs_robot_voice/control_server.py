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
        self._identity: tuple[int, int] | None = None

    async def _is_live(self) -> bool:
        """Return True when another process is already serving this path."""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self._path)), timeout=0.5)
        except (OSError, asyncio.TimeoutError):
            return False
        try:
            writer.write(b'{"cmd":"ping"}\n')
            await writer.drain()
            await asyncio.wait_for(reader.readline(), timeout=0.5)
        except (OSError, asyncio.TimeoutError):
            # 能连上就说明有服务在监听；回包慢不影响判断。
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
        return True

    async def start(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if self._path.exists():
            if await self._is_live():
                raise RuntimeError(
                    f"语音会话控制 socket 已被另一个语音实例占用：{self._path}")
            # 只有连不上的残留 socket 才允许清理，避免旧实例删除新实例的
            # socket 后 GUI 无法控制语音。
            try:
                self._path.unlink()
            except FileNotFoundError:
                pass
        self._server = await asyncio.start_unix_server(self._handle, path=str(self._path))
        try:
            stat = self._path.stat()
            self._identity = (stat.st_dev, stat.st_ino)
        except OSError:
            self._identity = None
        logger.info("语音会话控制已就绪：{}", self._path)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self._identity is not None:
            try:
                stat = self._path.stat()
            except OSError:
                stat = None
            if stat is not None and (stat.st_dev, stat.st_ino) == self._identity:
                try:
                    self._path.unlink()
                except FileNotFoundError:
                    pass
            self._identity = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=2)
            message = json.loads(line.decode("utf-8")) if line else {}
            command = str(message.get("cmd", "")).strip().lower()
            text = str(message.get("text", "") or "")
            result = await self._on_command(command, text)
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
