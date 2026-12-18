"""Pipecat tools for the main repository's navigation task service.

The voice application only sends a place name.  The main repository's
``openflex_nav_service`` owns the Nav2 action client; this module never imports
ROS or publishes velocity commands.
"""

from __future__ import annotations

import asyncio
import difflib
import uuid

import aiohttp
from loguru import logger
from pipecat.frames.frames import FunctionCallResultProperties

REPLY_NAV_UNAVAILABLE = "导航服务没有启动。"
REPLY_NAV_NOT_READY = "定位或地图还没准备好，现在不能导航。"
REPLY_NAV_UNKNOWN_PLACE = "我还没有记住这个地方。"
REPLY_NAV_BUSY = "现在已经有导航任务了，先等它完成或者取消。"
REPLY_NAV_FAILED = "导航没有完成，前面可能被挡住了。"
REPLY_NAV_CANCELLED = "导航已取消。"
REPLY_NAV_IDLE = "现在没有正在进行的导航。"
REPLY_NAV_INVALID = "这个导航请求我没听懂。"
REPLY_NAV_LOST = "导航状态暂时查询不到，我先停止跟踪这个任务。"
REPLY_NAV_PAUSED = "好的，已暂停导航。"
REPLY_NAV_RESUMED = "好的，继续导航。"
REPLY_NAV_NOT_PAUSED = "导航现在没有暂停。"

NAVIGATION_INSTRUCTION = (
    "导航工具只用于用户明确要求前往某个地点时。"
    "优先使用当前地点表里的地点名或别名，不要编造坐标。"
    "如果地点表还没加载出来，不要直接回答没有地点，仍然可以调用 go_to，"
    "由导航服务判断地点是否存在。"
    "用户说‘去拿水杯’但没有指定去哪里时，先问去哪个地点，不要直接调用导航。"
    "用户问‘到哪了/还有多远/到了吗’时调用 nav_status；"
    "用户说‘暂停导航/先停一下’时调用 nav_pause；"
    "用户说‘继续导航/接着走’时调用 nav_resume；"
    "用户说‘取消导航/别去了/不用去了’时调用 nav_cancel。"
    "导航是否到达以工具结果为准，不要自行声称已经到达。"
)


class NavActions:
    def __init__(self, settings):
        self.socket_path = settings.socket_path
        self.timeout = settings.timeout_secs
        self.speak = None
        self._request_id: str | None = None
        self._watch_task: asyncio.Task | None = None
        self._places: list[dict] = []

    @property
    def active(self) -> bool:
        return self._request_id is not None

    async def _say(self, text: str) -> bool:
        if self.speak is None:
            return False
        try:
            return bool(await self.speak(text))
        except Exception:  # noqa: BLE001
            return False

    async def _reply(self, params, result: dict, text: str) -> None:
        logger.info("导航工具回复：{}；{}", result.get("status"), text)
        spoken = await self._say(text)
        await params.result_callback(
            {**result, "detail": text},
            properties=FunctionCallResultProperties(run_llm=not spoken),
        )

    async def _request(self, method: str, path: str, payload=None,
                       timeout: float | None = None) -> tuple[int, dict]:
        connector = aiohttp.UnixConnector(path=self.socket_path)
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=timeout or self.timeout),
            trust_env=False,
        ) as session:
            async with session.request(
                    method, "http://localhost" + path, json=payload) as response:
                try:
                    result = await response.json()
                except Exception:  # noqa: BLE001
                    raise ValueError("导航服务响应不是 JSON") from None
                if not isinstance(result, dict):
                    raise ValueError("导航服务响应格式错误")
                return response.status, result

    def _update_places(self, state: dict) -> None:
        places = state.get("places")
        if not isinstance(places, list):
            return
        cleaned = []
        for place in places:
            if not isinstance(place, dict):
                continue
            if place.get("name") or place.get("key"):
                cleaned.append(place)
        self._places = cleaned

    async def status(self, *, quiet: bool = False) -> dict:
        try:
            _, result = await self._request("GET", "/status", timeout=min(self.timeout, 3.0))
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            if quiet:
                logger.debug("导航服务状态查询失败：{}", exc)
            else:
                logger.warning("导航服务状态查询失败：{}", exc)
            return {
                "status": "unavailable",
                "ready": False,
                "detail": "导航服务未连接",
                "places": [],
            }
        self._update_places(result)
        return result

    async def refresh_places(self, *, quiet: bool = False) -> list[dict]:
        await self.status(quiet=quiet)
        return self._places

    async def background_refresh(self, interval: float = 8.0, attempts: int = 30) -> None:
        """导航服务晚于语音启动时，后台补加载地点表。"""
        for _ in range(attempts):
            if self._places:
                return
            await self.refresh_places(quiet=True)
            if self._places:
                names = "、".join(
                    str(p.get("name") or p.get("key")) for p in self._places)
                logger.info("导航地点表已加载：{}", names)
                return
            await asyncio.sleep(interval)
        logger.warning("导航地点表在 {} 秒内仍未加载", int(interval * attempts))

    def _canonical_place(self, text: str) -> str:
        """把语音识别出的近似地点名对齐到地点表；不确定时保留原文。"""
        cleaned = text.strip()
        if not cleaned or not self._places:
            return cleaned
        best_ratio = 0.0
        best_name = cleaned
        for place in self._places:
            name = str(place.get("name") or place.get("key") or "").strip()
            if not name:
                continue
            candidates = [name, str(place.get("key") or "").strip()]
            candidates.extend(
                str(alias).strip() for alias in (place.get("aliases") or []))
            for candidate in candidates:
                if not candidate:
                    continue
                if cleaned == candidate:
                    return name
                ratio = difflib.SequenceMatcher(None, cleaned, candidate).ratio()
                if ratio > best_ratio:
                    best_ratio = ratio
                    best_name = name
        return best_name if best_ratio >= 0.6 else cleaned

    def place_catalog_text(self) -> str:
        if not self._places:
            return (
                "当前还没有从导航服务读到地点表；用户要求去某个地点时，仍然调用 go_to，"
                "让导航服务判断地点是否存在，不要直接回答没有配置地点。"
            )
        items = []
        for place in self._places:
            name = place.get("name") or place.get("key")
            aliases = [str(a) for a in (place.get("aliases") or []) if str(a)]
            text = str(name)
            if aliases:
                text += "（" + "、".join(aliases) + "）"
            description = str(place.get("description") or "").strip()
            if description:
                text += "：" + description
            items.append(text)
        return "当前地点：" + "、".join(items) + "。"

    def _place_description(self, name: str) -> str:
        for place in self._places:
            if str(place.get("name") or place.get("key")) == name:
                return str(place.get("description") or "").strip()
        return ""

    # ── tools ──────────────────────────────────────────────
    async def go_to(self, params) -> None:
        place = params.arguments.get("place")
        if (set(params.arguments) != {"place"}
                or not isinstance(place, str) or not place.strip()):
            await self._reply(params, {"status": "rejected"}, REPLY_NAV_INVALID)
            return
        if not self._places:
            await self.refresh_places()
        label_requested = self._canonical_place(place.strip())
        request_id = uuid.uuid5(uuid.NAMESPACE_OID, params.tool_call_id).hex
        try:
            status, result = await self._request(
                "POST", "/goto",
                {"request_id": request_id, "place": label_requested},
            )
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            logger.warning("导航请求失败：{}", exc)
            await self._reply(params, {"status": "unavailable", "detail": str(exc)},
                              REPLY_NAV_UNAVAILABLE)
            return
        if status == 200 and result.get("status") == "accepted":
            request_id = result.get("request_id") or request_id
            label = result.get("place") or label_requested
            self._request_id = request_id
            self._start_watch(request_id, label)
            await self._reply(params, result, f"好，正在去{label}。")
            return
        error = result.get("error")
        if error == "unknown_place":
            text = REPLY_NAV_UNKNOWN_PLACE
        elif error == "not_ready":
            text = REPLY_NAV_NOT_READY
        elif error == "busy":
            text = REPLY_NAV_BUSY
        elif result.get("status") == "unavailable":
            text = REPLY_NAV_UNAVAILABLE
        else:
            text = REPLY_NAV_FAILED
        await self._reply(params, result, text)

    async def nav_status(self, params) -> None:
        if params.arguments:
            await self._reply(params, {"status": "rejected"}, REPLY_NAV_INVALID)
            return
        state = await self.status()
        detail = str(state.get("detail") or "")
        if state.get("status") == "unavailable" and not state.get("ready"):
            if "未连接" in detail:
                text = REPLY_NAV_UNAVAILABLE
            else:
                text = REPLY_NAV_NOT_READY
        else:
            phase = str(state.get("phase") or "idle")
            place = state.get("place")
            distance = state.get("remaining_distance")
            if phase in {"accepted", "navigating"}:
                if place and distance is not None:
                    try:
                        meters = max(0.0, float(distance))
                        text = (f"正在去{place}，还剩大约 {meters:.1f} 米。"
                                if meters >= 0.5 else f"正在去{place}，马上到。")
                    except (TypeError, ValueError):
                        text = f"正在去{place}。"
                elif place:
                    text = f"正在去{place}。"
                else:
                    text = "正在导航。"
            elif phase == "pausing":
                text = "正在暂停导航。"
            elif phase == "paused":
                text = f"导航已暂停，目标还是{place}。" if place else "导航已暂停。"
            elif phase == "cancelling":
                text = "正在取消导航。"
            elif phase == "completed":
                text = f"已经到{place}了。" if place else "已经到达了。"
            elif phase == "failed":
                text = REPLY_NAV_FAILED
            elif phase == "cancelled":
                text = REPLY_NAV_CANCELLED
            else:
                text = REPLY_NAV_IDLE
        await self._reply(params, state, text)

    async def _resolve_active(self) -> tuple[str | None, bool]:
        """Return (request id, service reachable), including GUI-started nav."""
        if self._request_id:
            return self._request_id, True
        state = await self.status(quiet=True)
        if state.get("status") == "unavailable":
            return None, False
        phase = str(state.get("phase") or "idle")
        active = state.get("active_request")
        if (isinstance(active, str) and active
                and phase not in {"idle", "completed", "failed", "cancelled",
                                  "rejected", "unknown"}):
            self._request_id = active
            return active, True
        return None, True

    async def pause_current(self) -> dict | None:
        """Pause the active navigation without cancelling the logical task."""
        request_id, reachable = await self._resolve_active()
        if not reachable:
            return None
        if not request_id:
            return {"status": "not_running", "detail": "没有正在进行的导航任务"}
        try:
            _, result = await self._request(
                "POST", "/pause", {"request_id": request_id}, timeout=3.0)
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            logger.warning("暂停导航失败：{}", exc)
            return None
        status = str(result.get("status") or "")
        if status in {"pausing", "paused"}:
            self._request_id = str(result.get("request_id") or request_id)
        elif status == "not_running":
            self._request_id = None
        return result

    async def resume_current(self) -> dict | None:
        """Resume a paused navigation task, keeping the same request id."""
        request_id, reachable = await self._resolve_active()
        if not reachable:
            return None
        if not request_id:
            return {"status": "not_running", "detail": "没有可以继续的导航任务"}
        state = await self.status(quiet=True)
        place = str(state.get("place") or "")
        try:
            _, result = await self._request(
                "POST", "/resume", {"request_id": request_id}, timeout=3.0)
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            logger.warning("继续导航失败：{}", exc)
            return None
        status = str(result.get("status") or "")
        if status in {"resumed", "accepted", "navigating"}:
            self._request_id = str(result.get("request_id") or request_id)
            label = str(result.get("place") or place or "目标")
            self._start_watch(self._request_id, label)
        elif status == "not_running":
            self._request_id = None
        return result

    async def nav_pause(self, params) -> None:
        if params.arguments:
            await self._reply(params, {"status": "rejected"}, REPLY_NAV_INVALID)
            return
        result = await self.pause_current()
        if result is None:
            await self._reply(params, {"status": "unavailable"},
                              REPLY_NAV_UNAVAILABLE)
            return
        status = str(result.get("status") or "")
        if status in {"pausing", "paused"}:
            await self._reply(params, result, REPLY_NAV_PAUSED)
        elif status == "not_running":
            await self._reply(params, result, REPLY_NAV_IDLE)
        elif result.get("error") == "busy":
            await self._reply(params, result, REPLY_NAV_BUSY)
        else:
            await self._reply(params, result, REPLY_NAV_FAILED)

    async def nav_resume(self, params) -> None:
        if params.arguments:
            await self._reply(params, {"status": "rejected"}, REPLY_NAV_INVALID)
            return
        result = await self.resume_current()
        if result is None:
            await self._reply(params, {"status": "unavailable"},
                              REPLY_NAV_UNAVAILABLE)
            return
        status = str(result.get("status") or "")
        if status in {"resumed", "accepted", "navigating"}:
            await self._reply(params, result, REPLY_NAV_RESUMED)
        elif status == "not_paused":
            await self._reply(params, result, REPLY_NAV_NOT_PAUSED)
        elif status == "not_running":
            await self._reply(params, result, REPLY_NAV_IDLE)
        elif result.get("error") == "not_ready":
            await self._reply(params, result, REPLY_NAV_NOT_READY)
        elif result.get("error") == "busy":
            await self._reply(params, result, REPLY_NAV_BUSY)
        else:
            await self._reply(params, result, REPLY_NAV_FAILED)

    async def nav_cancel(self, params) -> None:
        if params.arguments:
            await self._reply(params, {"status": "rejected"}, REPLY_NAV_INVALID)
            return
        payload = {"request_id": self._request_id} if self._request_id else {}
        try:
            _, result = await self._request("POST", "/cancel", payload)
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            logger.warning("取消导航失败：{}", exc)
            self._request_id = None
            await self._reply(params, {"status": "unavailable", "detail": str(exc)},
                              REPLY_NAV_UNAVAILABLE)
            return
        if result.get("status") in {"cancelling", "cancelled"}:
            self._request_id = None
            text = REPLY_NAV_CANCELLED
        elif result.get("status") == "not_running":
            self._request_id = None
            text = REPLY_NAV_IDLE
        else:
            text = "取消请求已经发出。"
        await self._reply(params, result, text)

    async def cancel_current(self) -> dict | None:
        """Cancel the active navigation task without going through the LLM."""
        if not self._request_id:
            return None
        request_id = self._request_id
        self._request_id = None
        try:
            _, result = await self._request(
                "POST", "/cancel", {"request_id": request_id}, timeout=3.0)
            return result
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            logger.info("导航服务未连接，取消仅作用于本地状态：{}", exc)
            return None

    def _start_watch(self, request_id: str, label: str) -> None:
        if self._watch_task is not None and not self._watch_task.done():
            self._watch_task.cancel()
        self._watch_task = asyncio.create_task(self._watch(request_id, label))

    async def _watch(self, request_id: str, label: str) -> None:
        try:
            failures = 0
            while True:
                await asyncio.sleep(1.0)
                state = await self.status()
                if state.get("status") == "unavailable":
                    failures += 1
                    if failures >= 5:
                        if self._request_id == request_id:
                            self._request_id = None
                            await self._say(REPLY_NAV_LOST)
                        return
                    continue
                failures = 0
                active = state.get("active_request")
                phase = str(state.get("phase") or "idle")
                if active != request_id:
                    # Only this request may produce its arrival/failure
                    # announcement.  A replaced or restarted service must not
                    # let an old watcher report another task's terminal state.
                    if (active is not None
                            or phase in {"idle", "completed", "failed", "cancelled"}):
                        if self._request_id == request_id:
                            self._request_id = None
                        return
                    continue
                if phase == "completed":
                    self._request_id = None
                    description = self._place_description(label)
                    text = f"到{label}了。" + (f"{description}。" if description else "")
                    await self._say(text)
                    return
                if phase == "failed":
                    self._request_id = None
                    await self._say(REPLY_NAV_FAILED)
                    return
                if phase == "cancelled":
                    self._request_id = None
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("导航状态监听失败：{}", exc)

    def tools(self, llm) -> list:
        from pipecat.adapters.llm.schemas.function_schema import FunctionSchema

        llm.register_function("go_to", self.go_to, timeout_secs=max(self.timeout, 10.0))
        llm.register_function("nav_status", self.nav_status, timeout_secs=max(self.timeout, 5.0))
        llm.register_function("nav_pause", self.nav_pause, timeout_secs=max(self.timeout, 5.0))
        llm.register_function("nav_resume", self.nav_resume, timeout_secs=max(self.timeout, 5.0))
        llm.register_function("nav_cancel", self.nav_cancel, timeout_secs=max(self.timeout, 5.0))
        catalog = " " + self.place_catalog_text()
        return [
            FunctionSchema(
                name="go_to",
                description=(
                    "导航到地点表里的一个地点。仅在用户明确要求前往某个地点时调用；"
                    "place 必须是地点表中的名称或别名，不能编造地点。"
                    "用户只说‘去拿水杯’但没有指定地点时，先询问去哪个地点。" + catalog
                ),
                properties={"place": {
                    "type": "string",
                    "description": "地点表中的地点名或别名",
                }},
                required=["place"],
            ),
            FunctionSchema(
                name="nav_status",
                description="查询当前导航任务。用户问‘到了吗/到哪了/还有多远’时调用。",
                properties={}, required=[],
            ),
            FunctionSchema(
                name="nav_pause",
                description="暂停当前导航任务。用户明确说‘暂停导航/先停一下’时调用。",
                properties={}, required=[],
            ),
            FunctionSchema(
                name="nav_resume",
                description="继续已暂停的导航任务。用户明确说‘继续导航/接着走’时调用。",
                properties={}, required=[],
            ),
            FunctionSchema(
                name="nav_cancel",
                description="取消当前导航任务。用户明确说‘取消导航/别去了/不用去了’时调用。",
                properties={}, required=[],
            ),
        ]
