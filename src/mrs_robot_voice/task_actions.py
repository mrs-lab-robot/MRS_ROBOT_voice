"""Sequential task orchestration across navigation and the action bridge.

The orchestrator is deliberately a *voice-layer* coordinator only.  Navigation
remains in ``openflex_nav_service`` and robot motion remains in the main
repository's ``openflex_action_bridge``; both run in separate processes and
can be reasoned about, stopped, and audited independently.

Safety rules implemented here:
- Never start machine control (CAN/bringup/controllers) implicitly.  If a task
  contains an action and the bridge is not ready, the whole task is rejected
  before the robot starts moving.
- Validate every place and taught-motion key before starting the first step.
- Confirm the robot's map pose is at the navigation target before running an
  action step.
- Fail closed on navigation/action failure, timeout, replacement, or cancel.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import difflib
import json
import math
import time
import uuid

import aiohttp
from loguru import logger
from pipecat.frames.frames import FunctionCallResultProperties


REPLY_TASK_BUSY = "现在已经有任务在执行，先等它完成或者停止。"
REPLY_TASK_INVALID = "这个任务我没听懂。"
REPLY_TASK_NOT_READY = "导航或整机控制还没准备好，任务没有开始。"
REPLY_TASK_NO_NAV = "导航服务没有启动，任务没有开始。"
REPLY_TASK_NO_ACTION = "整机控制还没准备好，任务没有开始。"
REPLY_TASK_PLACE_MISSING = "我还没有记住任务里的这个地方。"
REPLY_TASK_MOTION_MISSING = "动作库里没有任务里的这个动作。"
REPLY_TASK_DONE = "任务完成了。"
REPLY_TASK_FAILED = "任务没有完成，后面的步骤已经停止。"
REPLY_TASK_NAV_FAILED = "导航没有到达目标，后面的步骤已经停止。"
REPLY_TASK_NAV_REPLACED = "导航任务被其他目标替换，任务已经停止。"
REPLY_TASK_NAV_LOST = "导航状态查询不到，任务已经停止。"
REPLY_TASK_ARRIVAL_FAILED = "到达确认没有通过，后面的步骤没有执行。"
REPLY_TASK_ACTION_FAILED = "动作没有执行成功，任务已经停止。"
REPLY_TASK_CANCELLED = "任务已取消。"
REPLY_TASK_TIMEOUT = "任务等待超时，已经停止。"

TASK_INSTRUCTION = (
    "\n【组合任务规则（优先）】当前已经接通导航和动作库。只要用户在一句话里要求"
    "先导航到某个地点、到达后再执行一个动作（例如“去门口之后，抬起左臂”、"
    "“先到工作台再抬起左臂”、“去起点后点个头”），必须调用 run_task，把全部步骤"
    "放进同一个 steps 数组，禁止只调用 go_to 或 play_taught_motion。"
    "例如用户说“去门口之后，抬起左臂”时，调用 run_task，参数为 "
    "{\"steps\":[{\"type\":\"navigate\",\"place\":\"门口\"},"
    "{\"type\":\"motion\",\"motion\":\"抬起左臂\"}]}。"
    "只说去某地才用 go_to，只说做一个动作才用 perform_head_gesture 或 "
    "play_taught_motion。"
    "任务编排工具 run_task 只用于用户明确要求按顺序完成多个步骤的任务，"
    "steps 按顺序列出，最多 6 步。每一步 type 只能是 navigate（需要 place）、"
    "motion（需要动作库键名 motion）或 gesture（点头/摇头/头部回正）。"
    "地点和动作必须来自当前地点表与动作库，不能编造。任务编排不会自动启动"
    "整机控制：需要动作时，如果整机控制或动作服务没有启动，整个任务在开始前"
    "就会被拒绝。只有用户明确要求“先…再/然后…”时才调用 run_task；只去一个"
    "地点用 go_to，只做一个动作用 perform_head_gesture 或 play_taught_motion。"
    "用户没有说清楚顺序时先问清楚，不要自行推测。"
    "系统提示词中如果还提到导航尚未接入，以本规则和实际工具为准：导航与动作库"
    "均已接通。"
)

GESTURE_ALIASES = {
    "nod": "nod", "点头": "nod", "点个头": "nod",
    "shake": "shake", "摇头": "shake", "摇个头": "shake",
    "home": "home", "回正": "home", "头部回正": "home",
}
GESTURE_LABELS = {"nod": "点头", "shake": "摇头", "home": "头部回正"}


@dataclass(frozen=True)
class _Step:
    kind: str
    value: str
    label: str = ""
    duration: float = 0.0


class TaskActions:
    def __init__(self, settings):
        self.nav_socket = str(settings.navigation.socket_path or "")
        self.action_socket = str(settings.actions.socket_path or "")
        self.nav_timeout = float(getattr(settings.navigation, "timeout_secs", 5.0))
        self.action_timeout = float(getattr(settings.actions, "timeout_secs", 20.0))
        self.speak = None
        self._active = False
        self._paused = False
        self._cancel_requested = False
        self._task: asyncio.Task | None = None
        self._current: dict | None = None
        self._run_id = 0
        self._places: list[dict] = []
        self._motions: list[dict] = []

    @property
    def active(self) -> bool:
        return self._active

    @property
    def paused(self) -> bool:
        return self._paused

    async def _say(self, text: str) -> bool:
        if self.speak is None:
            return False
        try:
            return bool(await self.speak(text))
        except Exception:  # noqa: BLE001
            return False

    async def _request(self, socket_path: str, method: str, path: str,
                       payload=None, timeout: float = 3.0) -> tuple[int, dict]:
        if not socket_path:
            raise FileNotFoundError("socket path is not configured")
        connector = aiohttp.UnixConnector(path=socket_path)
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=timeout),
            trust_env=False,
        ) as session:
            async with session.request(
                    method, "http://localhost" + path, json=payload) as response:
                try:
                    result = await response.json()
                except Exception:  # noqa: BLE001
                    raise ValueError("响应不是 JSON") from None
                if not isinstance(result, dict):
                    raise ValueError("响应格式错误")
                return response.status, result

    # ── validation / name resolution ────────────────────────
    @staticmethod
    def _similar(text: str, candidates: list[str]) -> str | None:
        cleaned = text.strip()
        if not cleaned:
            return None
        best_name = None
        best_ratio = 0.0
        cleaned_key = "".join(sorted(cleaned))
        for name in candidates:
            if not name:
                continue
            if cleaned == name:
                return name
            if cleaned_key and cleaned_key == "".join(sorted(name)):
                return name
            ratio = difflib.SequenceMatcher(None, cleaned, name).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_name = name
        return best_name if best_ratio >= 0.6 else None

    def _resolve_place(self, text: str) -> str | None:
        text = str(text or "").strip()
        if not text:
            return None
        names: list[str] = []
        for place in self._places:
            name = str(place.get("name") or place.get("key") or "").strip()
            if not name:
                continue
            names.append(name)
            candidates = [name, str(place.get("key") or "").strip()]
            candidates.extend(
                str(alias).strip() for alias in (place.get("aliases") or []))
            for candidate in candidates:
                if candidate and text == candidate:
                    return name
        return self._similar(text, names)

    def _resolve_motion(self, text: str) -> dict | None:
        text = str(text or "").strip()
        if not text:
            return None
        candidates: list[str] = []
        by_label: dict[str, dict] = {}
        for motion in self._motions:
            key = str(motion.get("key") or "").strip()
            if not key:
                continue
            labels = [key, str(motion.get("name") or "").strip()]
            labels.extend(str(p).strip() for p in (motion.get("phrases") or []))
            for label in labels:
                if not label:
                    continue
                by_label.setdefault(label, motion)
                candidates.append(label)
        exact = by_label.get(text)
        if exact is not None:
            return exact
        matched = self._similar(text, candidates)
        return by_label.get(matched) if matched else None

    @staticmethod
    def _parse_gesture(text: str) -> str | None:
        return GESTURE_ALIASES.get(str(text or "").strip().lower())

    def _parse_steps(self, raw) -> tuple[list[_Step] | None, str]:
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError):
                return None, "steps 不是有效数组"
        if not isinstance(raw, list) or not raw:
            return None, "steps 必须是非空数组"
        if len(raw) > 6:
            return None, "steps 最多 6 步"
        steps: list[_Step] = []
        for item in raw:
            if isinstance(item, str):
                text = item.strip()
                if not text:
                    return None, "空步骤"
                kind_key = text.lower()
                gesture = self._parse_gesture(text)
                if gesture:
                    steps.append(_Step("gesture", gesture, GESTURE_LABELS[gesture]))
                    continue
                if self._resolve_place(text) is not None:
                    place = self._resolve_place(text)
                    steps.append(_Step("navigate", place, f"去{place}"))
                    continue
                motion = self._resolve_motion(text)
                if motion is not None:
                    key = str(motion.get("key") or "")
                    steps.append(_Step(
                        "motion", key,
                        f"执行{motion.get('name') or key}",
                        float(motion.get("duration") or 0.0)))
                    continue
                return None, f"无法识别步骤：{text}"
            if not isinstance(item, dict):
                return None, "步骤必须是对象或字符串"
            kind = str(item.get("type") or item.get("kind") or "").strip().lower()
            if kind in {"navigate", "goto", "nav"}:
                place_raw = item.get("place") or item.get("name")
                if not isinstance(place_raw, str) or not place_raw.strip():
                    return None, "navigate 步骤缺少 place"
                place = self._resolve_place(place_raw)
                if place is None:
                    return None, REPLY_TASK_PLACE_MISSING
                steps.append(_Step("navigate", place, f"去{place}"))
            elif kind in {"motion", "play", "action"}:
                motion_raw = item.get("motion") or item.get("name")
                if not isinstance(motion_raw, str) or not motion_raw.strip():
                    return None, "motion 步骤缺少 motion"
                motion = self._resolve_motion(motion_raw)
                if motion is None:
                    return None, REPLY_TASK_MOTION_MISSING
                key = str(motion.get("key") or "")
                steps.append(_Step(
                    "motion", key,
                    f"执行{motion.get('name') or key}",
                    float(motion.get("duration") or 0.0)))
            elif kind in {"gesture", "head"}:
                gesture = self._parse_gesture(
                    item.get("gesture") or item.get("action") or item.get("name") or "")
                if gesture is None:
                    return None, "gesture 只能是 nod/shake/home"
                steps.append(_Step("gesture", gesture, GESTURE_LABELS[gesture]))
            else:
                return None, f"未知步骤类型：{kind or '空'}"
        return steps, ""

    async def _validate_and_resolve(self, steps: list[_Step]) -> tuple[list[_Step] | None, str]:
        # We need catalogs before resolving.  Fetch both states for preflight;
        # only require the service used by the plan to be ready.
        nav_state = None
        action_state = None
        if any(step.kind == "navigate" for step in steps):
            try:
                _, nav_state = await self._request(
                    self.nav_socket, "GET", "/status", timeout=min(self.nav_timeout, 4.0))
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
                logger.info("任务编排读取导航状态失败：{}", exc)
                return None, REPLY_TASK_NO_NAV
            if not isinstance(nav_state, dict):
                return None, REPLY_TASK_NO_NAV
            if not nav_state.get("ready"):
                return None, REPLY_TASK_NOT_READY
            phase = str(nav_state.get("phase") or "idle")
            if phase in {"accepted", "navigating", "pausing", "paused", "cancelling"}:
                return None, REPLY_TASK_BUSY
            self._places = [
                p for p in (nav_state.get("places") or [])
                if isinstance(p, dict) and (p.get("name") or p.get("key"))
            ]
            if not self._places:
                try:
                    _, result = await self._request(
                        self.nav_socket, "GET", "/places",
                        timeout=min(self.nav_timeout, 4.0))
                    self._places = [
                        p for p in (result.get("places") or [])
                        if isinstance(p, dict) and (p.get("name") or p.get("key"))
                    ]
                except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError):
                    pass
        if any(step.kind in {"motion", "gesture"} for step in steps):
            try:
                _, action_state = await self._request(
                    self.action_socket, "GET", "/status",
                    timeout=min(self.action_timeout, 4.0))
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
                logger.info("任务编排读取动作服务状态失败：{}", exc)
                return None, REPLY_TASK_NO_ACTION
            if not isinstance(action_state, dict):
                return None, REPLY_TASK_NO_ACTION
            if not action_state.get("ready"):
                return None, REPLY_TASK_NO_ACTION
            if action_state.get("vr_locked"):
                return None, "VR 正在控制机器人，任务没有开始。"
            if action_state.get("active_request"):
                return None, REPLY_TASK_BUSY
            self._motions = [
                m for m in (action_state.get("motions") or [])
                if isinstance(m, dict) and m.get("key")
            ]
            capabilities = action_state.get("capabilities") or {}
            for step in steps:
                if step.kind == "motion" and not capabilities.get("motions"):
                    return None, REPLY_TASK_NOT_READY
                if step.kind == "gesture" and not capabilities.get("head"):
                    return None, REPLY_TASK_NOT_READY

        resolved: list[_Step] = []
        for step in steps:
            if step.kind == "navigate":
                place = self._resolve_place(step.value)
                if place is None:
                    return None, REPLY_TASK_PLACE_MISSING
                resolved.append(_Step("navigate", place, f"去{place}"))
            elif step.kind == "motion":
                motion = self._resolve_motion(step.value)
                if motion is None:
                    return None, REPLY_TASK_MOTION_MISSING
                key = str(motion.get("key") or "")
                resolved.append(_Step(
                    "motion", key,
                    f"执行{motion.get('name') or key}",
                    float(motion.get("duration") or 0.0)))
            else:
                resolved.append(step)
        return resolved, ""

    # ── tool entrypoints ────────────────────────────────────
    async def _reply(self, params, result: dict, text: str) -> None:
        logger.info("任务编排回复：{}；{}", result.get("status"), text)
        spoken = await self._say(text)
        await params.result_callback(
            {**result, "detail": text},
            properties=FunctionCallResultProperties(run_llm=not spoken),
        )

    async def _fail(self, params, result: dict, text: str) -> None:
        await self._reply(params, result, text)

    async def run_task(self, params) -> None:
        if self._active:
            await self._fail(params, {"status": "busy"}, REPLY_TASK_BUSY)
            return
        if set(params.arguments) != {"steps"}:
            await self._fail(params, {"status": "rejected"}, REPLY_TASK_INVALID)
            return
        raw = params.arguments.get("steps")
        # Resolve simple strings only after catalogs are loaded; for explicit
        # object steps, validation still needs the catalogs first.
        preliminary = raw
        if isinstance(preliminary, str):
            try:
                preliminary = json.loads(preliminary)
            except (TypeError, ValueError):
                pass
        if not isinstance(preliminary, list) or not preliminary or len(preliminary) > 6:
            await self._fail(params, {"status": "rejected"}, REPLY_TASK_INVALID)
            return
        # Load catalogs first so string/alias steps can be resolved safely.
        needs_nav = any(
            isinstance(item, str)
            or (isinstance(item, dict)
                and str(item.get("type") or item.get("kind") or "").strip().lower()
                in {"navigate", "goto", "nav"})
            for item in preliminary)
        needs_action = any(
            isinstance(item, str)
            or (isinstance(item, dict)
                and str(item.get("type") or item.get("kind") or "").strip().lower()
                in {"motion", "play", "action", "gesture", "head"})
            for item in preliminary)
        if needs_nav and not self._places:
            try:
                _, st = await self._request(
                    self.nav_socket, "GET", "/status", timeout=min(self.nav_timeout, 4.0))
                if not isinstance(st, dict):
                    raise ValueError("invalid status")
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError):
                await self._fail(params, {"status": "unavailable"}, REPLY_TASK_NO_NAV)
                return
            if not st.get("ready"):
                await self._fail(params, {"status": "rejected"}, REPLY_TASK_NOT_READY)
                return
            phase = str(st.get("phase") or "idle")
            if phase in {"accepted", "navigating", "pausing", "paused", "cancelling"}:
                await self._fail(params, {"status": "busy"}, REPLY_TASK_BUSY)
                return
            self._places = [
                p for p in (st.get("places") or [])
                if isinstance(p, dict) and (p.get("name") or p.get("key"))
            ]
        if needs_action and not self._motions:
            try:
                _, st = await self._request(
                    self.action_socket, "GET", "/status",
                    timeout=min(self.action_timeout, 4.0))
                if not isinstance(st, dict):
                    raise ValueError("invalid status")
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError):
                await self._fail(params, {"status": "unavailable"}, REPLY_TASK_NO_ACTION)
                return
            if not st.get("ready"):
                await self._fail(params, {"status": "rejected"}, REPLY_TASK_NO_ACTION)
                return
            if st.get("vr_locked"):
                await self._fail(params, {"status": "rejected"},
                                 "VR 正在控制机器人，任务没有开始。")
                return
            if st.get("active_request"):
                await self._fail(params, {"status": "busy"}, REPLY_TASK_BUSY)
                return
            self._motions = [
                m for m in (st.get("motions") or [])
                if isinstance(m, dict) and m.get("key")
            ]
        steps, error = self._parse_steps(preliminary)
        if steps is None:
            await self._fail(params, {"status": "rejected"}, error or REPLY_TASK_INVALID)
            return
        resolved, error = await self._validate_and_resolve(steps)
        if resolved is None:
            await self._fail(params, {"status": "rejected"}, error)
            return
        ack = "好的，" + "，然后".join(step.label for step in resolved) + "。"
        self._active = True
        self._paused = False
        self._cancel_requested = False
        self._current = None
        self._run_id += 1
        run_id = self._run_id
        spoken = await self._say(ack)
        if not self._active or self._cancel_requested:
            await params.result_callback(
                {"status": "cancelled", "detail": REPLY_TASK_CANCELLED},
                properties=FunctionCallResultProperties(run_llm=False),
            )
            return
        self._task = asyncio.create_task(self._run_mission(run_id, resolved))
        await params.result_callback(
            {
                "status": "accepted",
                "steps": [{"type": s.kind, "value": s.value} for s in resolved],
                "detail": ack,
            },
            properties=FunctionCallResultProperties(run_llm=not spoken),
        )

    async def cancel_task(self, params) -> None:
        if params.arguments:
            await self._fail(params, {"status": "rejected"}, REPLY_TASK_INVALID)
            return
        if not self._active:
            await self._reply(params, {"status": "not_running"},
                              "现在没有正在执行的任务。")
            return
        await self.cancel_current()
        await self._reply(params, {"status": "cancelled"}, REPLY_TASK_CANCELLED)

    async def pause_current(self) -> dict | None:
        if not self._active:
            return None
        current = self._current
        if not current:
            self._paused = True
            return {"status": "paused"}
        if current["kind"] == "navigate":
            try:
                _, result = await self._request(
                    self.nav_socket, "POST", "/pause",
                    {"request_id": current["request_id"]}, timeout=3.0)
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
                logger.warning("任务暂停导航失败：{}", exc)
                return None
            if result.get("status") in {"pausing", "paused"}:
                self._paused = True
            return result
        if current["kind"] in {"motion", "gesture"}:
            try:
                _, result = await self._request(
                    self.action_socket, "POST", "/pause",
                    {"request_id": current["request_id"]}, timeout=3.0)
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
                logger.warning("任务暂停动作失败：{}", exc)
                return None
            if result.get("status") == "paused":
                self._paused = True
            return result
        return {"status": "not_pausable"}

    async def resume_current(self) -> dict | None:
        if not self._active or not self._paused:
            return None
        current = self._current
        if not current:
            self._paused = False
            return {"status": "resumed"}
        if current["kind"] == "navigate":
            try:
                _, result = await self._request(
                    self.nav_socket, "POST", "/resume",
                    {"request_id": current["request_id"]}, timeout=3.0)
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
                logger.warning("任务继续导航失败：{}", exc)
                return None
            if result.get("status") in {"resumed", "accepted", "navigating"}:
                self._paused = False
            return result
        if current["kind"] in {"motion", "gesture"}:
            try:
                _, result = await self._request(
                    self.action_socket, "POST", "/resume",
                    {"request_id": current["request_id"]}, timeout=3.0)
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
                logger.warning("任务继续动作失败：{}", exc)
                return None
            if result.get("status") == "resumed":
                self._paused = False
            return result
        return {"status": "not_pausable"}

    async def cancel_current(self) -> dict | None:
        """Cancel the active mission and its current downstream operation."""
        if not self._active and self._current is None:
            return None
        self._cancel_requested = True
        self._paused = False
        current = dict(self._current) if self._current else None
        task = self._task
        self._active = False
        self._task = None
        self._current = None
        self._run_id += 1
        if task is not None and not task.done():
            task.cancel()
        result = {"status": "cancelled"}
        if current:
            try:
                if current["kind"] == "navigate":
                    _, result = await self._request(
                        self.nav_socket, "POST", "/cancel",
                        {"request_id": current["request_id"]}, timeout=3.0)
                elif current["kind"] in {"motion", "gesture"}:
                    _, result = await self._request(
                        self.action_socket, "POST", "/cancel",
                        {"request_id": current["request_id"]}, timeout=3.0)
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
                logger.info("任务取消请求未送达：{}", exc)
        return result

    # ── execution ───────────────────────────────────────────
    async def _wait_if_paused(self, run_id: int) -> bool:
        while self._paused and self._active and not self._cancel_requested:
            if run_id != self._run_id:
                return False
            await asyncio.sleep(0.1)
        return self._active and not self._cancel_requested and run_id == self._run_id

    async def _run_mission(self, run_id: int, steps: list[_Step]) -> None:
        try:
            for index, step in enumerate(steps):
                if not await self._wait_if_paused(run_id):
                    return
                if step.kind == "navigate":
                    ok, message = await self._run_navigate(run_id, index, step)
                elif step.kind == "motion":
                    ok, message = await self._run_motion(run_id, index, step)
                else:
                    ok, message = await self._run_gesture(run_id, index, step)
                if not ok:
                    if self._active and not self._cancel_requested and run_id == self._run_id:
                        await self._say(message or REPLY_TASK_FAILED)
                    return
            if self._active and not self._cancel_requested and run_id == self._run_id:
                await self._say(REPLY_TASK_DONE)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("任务执行异常：{}", exc)
            if self._active and not self._cancel_requested and run_id == self._run_id:
                await self._say(REPLY_TASK_FAILED)
        finally:
            if run_id == self._run_id:
                self._active = False
                self._paused = False
                self._current = None
                self._task = None

    async def _run_navigate(self, run_id: int, index: int, step: _Step) -> tuple[bool, str]:
        request_id = f"task-{run_id}-{index}-{uuid.uuid4().hex[:8]}"
        self._current = {"kind": "navigate", "request_id": request_id, "place": step.value}
        try:
            status, result = await self._request(
                self.nav_socket, "POST", "/goto",
                {"request_id": request_id, "place": step.value},
                timeout=min(self.nav_timeout, 5.0))
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            logger.warning("任务导航请求失败：{}", exc)
            return False, REPLY_TASK_NO_NAV
        if status != 200 or result.get("status") != "accepted":
            error = result.get("error")
            if error == "unknown_place":
                return False, REPLY_TASK_PLACE_MISSING
            if error == "not_ready":
                return False, REPLY_TASK_NOT_READY
            if error == "busy":
                return False, REPLY_TASK_BUSY
            return False, REPLY_TASK_NAV_FAILED
        place = str(result.get("place") or step.value)
        target = result.get("target") if isinstance(result.get("target"), dict) else None
        self._current = {
            "kind": "navigate", "request_id": request_id, "place": place, "target": target}
        deadline = time.monotonic() + 310.0
        missing_polls = 0
        while True:
            if self._cancel_requested or not self._active:
                return False, ""
            await asyncio.sleep(0.5)
            try:
                _, state = await self._request(
                    self.nav_socket, "GET", "/status",
                    timeout=min(self.nav_timeout, 3.0))
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError):
                return False, REPLY_TASK_NAV_LOST
            active = state.get("active_request")
            phase = str(state.get("phase") or "idle")
            if active == request_id:
                missing_polls = 0
                if phase == "completed":
                    ok, message = await self._confirm_arrival(
                        request_id, place, target)
                    if not ok:
                        return False, message
                    self._current = None
                    await self._say(f"已经到达{place}了，接下来继续执行下一步。")
                    return True, ""
                if phase == "failed":
                    return False, REPLY_TASK_NAV_FAILED
                if phase == "cancelled":
                    return False, REPLY_TASK_CANCELLED
            elif active is not None and active != request_id:
                return False, REPLY_TASK_NAV_REPLACED
            else:
                missing_polls += 1
                if missing_polls >= 8:
                    return False, REPLY_TASK_NAV_LOST
            if time.monotonic() > deadline:
                return False, REPLY_TASK_TIMEOUT

    async def _confirm_arrival(self, request_id: str, place: str,
                               target: dict | None) -> tuple[bool, str]:
        if not isinstance(target, dict) or target.get("x") is None or target.get("y") is None:
            return True, ""
        tolerance = max(0.35, float(target.get("tolerance", 0.30)) + 0.10)
        last_reason = "无法读取机器人位姿"
        for _ in range(4):
            if self._cancel_requested or not self._active:
                return False, ""
            try:
                _, state = await self._request(
                    self.nav_socket, "GET", "/status",
                    timeout=min(self.nav_timeout, 3.0))
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError):
                state = {}
            pose = state.get("robot_pose") if isinstance(state, dict) else None
            if isinstance(pose, dict):
                try:
                    distance = math.hypot(
                        float(pose["x"]) - float(target["x"]),
                        float(pose["y"]) - float(target["y"]))
                    yaw_delta = abs(math.atan2(
                        math.sin(float(pose.get("yaw", 0.0)) - float(target.get("yaw", 0.0))),
                        math.cos(float(pose.get("yaw", 0.0)) - float(target.get("yaw", 0.0)))))
                    if distance <= tolerance and yaw_delta <= 0.70:
                        logger.info(
                            "任务到达确认：{} 偏差 {:.2f}m / {:.0f}°",
                            place, distance, math.degrees(yaw_delta))
                        return True, ""
                    last_reason = (
                        f"位置偏差 {distance:.2f}m（允许 {tolerance:.2f}m），"
                        f"朝向偏差 {math.degrees(yaw_delta):.0f}°")
                except (KeyError, TypeError, ValueError):
                    last_reason = "位姿或目标坐标无效"
            await asyncio.sleep(0.5)
        logger.warning("任务到达确认失败：{} {}", place, last_reason)
        return False, REPLY_TASK_ARRIVAL_FAILED

    async def _run_motion(self, run_id: int, index: int, step: _Step) -> tuple[bool, str]:
        request_id = f"task-{run_id}-{index}-{uuid.uuid4().hex[:8]}"
        self._current = {
            "kind": "motion", "request_id": request_id, "label": step.value}
        timeout = min(105.0, max(30.0, float(step.duration) + 20.0,
                                 self.action_timeout + 15.0))
        try:
            _, result = await self._request(
                self.action_socket, "POST", "/motions",
                {"request_id": request_id, "motion": step.value,
                 "speed": 1.0, "wait": True},
                timeout=timeout)
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            logger.warning("任务动作请求异常：{}", exc)
            return False, REPLY_TASK_ACTION_FAILED
        status = str(result.get("status") or "")
        if status == "completed":
            self._current = None
            return True, ""
        if status in {"cancelled", "rejected", "failed", "unknown"}:
            logger.warning("任务动作未成功：{} {}", status, result.get("detail"))
            return False, REPLY_TASK_ACTION_FAILED
        return False, REPLY_TASK_ACTION_FAILED

    async def _run_gesture(self, run_id: int, index: int, step: _Step) -> tuple[bool, str]:
        request_id = f"task-{run_id}-{index}-{uuid.uuid4().hex[:8]}"
        self._current = {
            "kind": "gesture", "request_id": request_id, "label": step.value}
        timeout = max(25.0, self.action_timeout + 10.0)
        try:
            _, result = await self._request(
                self.action_socket, "POST", "/actions",
                {"request_id": request_id, "gesture": step.value},
                timeout=timeout)
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            logger.warning("任务头部动作请求异常：{}", exc)
            return False, REPLY_TASK_ACTION_FAILED
        status = str(result.get("status") or "")
        if status == "completed":
            self._current = None
            return True, ""
        if status in {"cancelled", "rejected", "failed", "unknown"}:
            logger.warning("任务头部动作未成功：{} {}", status, result.get("detail"))
            return False, REPLY_TASK_ACTION_FAILED
        return False, REPLY_TASK_ACTION_FAILED

    # ── tool schema ─────────────────────────────────────────
    def _motion_catalog_text(self) -> str:
        if not self._motions:
            return "当前动作库为空。"
        names = "、".join(str(m.get("key")) for m in self._motions if m.get("key"))
        return f"当前动作库键名：{names}。"

    def tools(self, llm) -> list:
        from pipecat.adapters.llm.schemas.function_schema import FunctionSchema

        llm.register_function("run_task", self.run_task,
                              timeout_secs=max(self.action_timeout, 30.0))
        llm.register_function("cancel_task", self.cancel_task, timeout_secs=8.0)
        catalog = " " + self._motion_catalog_text()
        return [
            FunctionSchema(
                name="run_task",
                description=(
                    "按顺序执行多步任务。用户在一句话里要求先导航到某地再执行动作时"
                    "（例如“去门口之后，抬起左臂”），必须调用本工具，不要只调用 go_to。"
                    "steps 是按顺序排列的对象数组，最多 6 步。"
                    "navigate 步骤需要 place；motion 步骤需要动作库键名 motion；"
                    "gesture 步骤需要 gesture（nod/shake/home）。"
                    "任务开始前会检查导航和整机控制是否就绪；不会自动启动整机控制。"
                    + catalog
                ),
                properties={
                    "steps": {
                        "type": "array",
                        "description": "按顺序执行的任务步骤",
                        "items": {
                            "type": "object",
                            "properties": {
                                "type": {
                                    "type": "string",
                                    "enum": ["navigate", "motion", "gesture"],
                                },
                                "place": {"type": "string"},
                                "motion": {"type": "string"},
                                "gesture": {
                                    "type": "string",
                                    "enum": ["nod", "shake", "home"],
                                },
                            },
                            "required": ["type"],
                        },
                    },
                },
                required=["steps"],
            ),
            FunctionSchema(
                name="cancel_task",
                description="取消当前正在执行的多步任务。用户明确说取消任务时调用。",
                properties={}, required=[],
            ),
        ]
