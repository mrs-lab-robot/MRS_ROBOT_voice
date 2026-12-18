"""Pipecat tools for the main repository's local action bridge.

The voice application directly exposes only head gestures and taught-motion
playback. Arm, gripper and base motion must be recorded into the motion library
and replayed via ``play_taught_motion``. This application never imports ROS or
publishes joint/velocity commands itself.
"""

import asyncio
import time
import uuid

import aiohttp
from loguru import logger
from pipecat.frames.frames import FunctionCallResultProperties


# Short spoken failure replies.  The tool speaks the reason itself; the model
# only sees the same sentence in the tool result and should not invent another.
REPLY_NOT_TAUGHT = "这个动作我还没有学会。"
REPLY_ACTION_INVALID = "这个动作现在执行不了。"
REPLY_NO_SERVICE = "现在不能动：动作控制没有启动。"
REPLY_NOT_READY = "现在不能动：整机控制还没准备好。"
REPLY_VR_LOCKED = "现在不能动：VR 正在控制机器人。"
REPLY_BUSY = "现在不能动：还有动作没做完。"
REPLY_FAILED = "动作没有执行成功，请稍后再试。"
REPLY_UNKNOWN = "动作结果没有确认，我先不继续了。"
REPLY_INVALID = "这个动作我没听懂，请换个说法。"
REPLY_STOP_FAILED = "停止没有确认，请检查机器人。"
ACTION_ACKNOWLEDGEMENT = "好"
MOTION_TIMEOUT_SECS = 90.0

# Direct body commands are intentionally limited to head gestures. Arm,
# gripper and base motion must be recorded into the taught-motion library and
# replayed through play_taught_motion.
_TERMINAL_STATUSES = {"completed", "cancelled", "failed", "rejected", "unknown"}


ACTION_INSTRUCTION = (
    "本体工具只直接开放头部动作：点头、摇头、头部回正，以及取消当前动作。"
    "手臂、夹爪、底盘等其他本体动作不再提供直接指令；它们只能通过动作库里已示教的动作回放。"
    "只有用户在当前轮明确下达动作指令时才调用工具；讨论、引用、否定、条件句和普通问候不执行。"
    "每轮至多执行一个动作。头部动作使用 perform_head_gesture，"
    "动作库回放使用 play_taught_motion；用户要求手臂等非头部动作时，"
    "如果动作库里有对应动作就回放，否则说明当前没有这个已示教动作。"
    "收到明确动作指令后必须实际调用对应工具，由工具先检查，再播报‘好’并执行；"
    "只回复‘好’或‘好的’而不调用工具是错误的，系统不会因为一句口头确认就执行动作。"
    "示例（只学意图，不逐字复读）：用户说‘点一下头/点个头/点点头/给我点个头看看’时，"
    "必须调用 perform_head_gesture，gesture=nod；‘摇一下头/摇摇头’时 gesture=shake；"
    "‘头回正/头部回正’时 gesture=home。不要因为习惯用‘好’表示同意就跳过工具调用。"
    "用户说‘再来一次/再点一次’且上下文表明上一个动作已执行时，再次调用同一工具。"
    "不要把‘调用’‘工具’‘perform_head_gesture’‘调用头部动作’等内部词作为语音回复；"
    "这些词只用于内部决策，用户不应听到。能力询问只回答会不会，不调用工具。"
    "不要在工具调用前自行说话。"
    "动作成功、取消或已无当前动作时保持安静；普通问答照常回答。"
    "动作未执行时，工具会自己播报简短原因（不会做、整机未就绪、VR 占用、执行失败等）；"
    "不要替工具编造原因，也不要在工具结果之外重复长解释。"
    "用户要求导航、抓取、VLA 或系统启停时，不要调用头部或动作回放工具；"
    "单纯导航使用导航工具，先导航再执行动作等多步任务使用任务编排工具。"
    "不自动重试，不声称已经执行。"
)


class BridgeActions:
    def __init__(self, settings):
        self.socket_path = settings.socket_path
        self.timeout = settings.timeout_secs
        self.speak = None
        self._motions: list[dict] = []
        self._busy = False
        self._active_request: str | None = None


    @property
    def busy(self) -> bool:
        """Whether a bridge action is currently executing."""
        return self._busy

    async def _say(self, text: str) -> bool:
        if self.speak is None:
            return False
        try:
            return bool(await self.speak(text))
        except Exception:  # noqa: BLE001
            return False

    async def _fail(self, params, result: dict, reply: str) -> None:
        """Speak a short reason and expose the same reason to the model."""
        logger.warning("动作未执行：{}；回复：{}", result.get("status"), reply)
        spoken = await self._say(reply)
        await params.result_callback(
            {**result, "detail": reply},
            properties=FunctionCallResultProperties(run_llm=not spoken),
        )

    @staticmethod
    def _status_reply(state: dict) -> str:
        detail = str(state.get("detail") or "")
        if "未连接" in detail or "未启动" in detail:
            return REPLY_NO_SERVICE
        if "VR" in detail:
            return REPLY_VR_LOCKED
        if "已有动作" in detail:
            return REPLY_BUSY
        return REPLY_NOT_READY

    @staticmethod
    def _result_reply(result: dict) -> str:
        status = str(result.get("status") or "")
        detail = str(result.get("detail") or "")
        if status == "rejected":
            if any(key in detail for key in ("找不到", "未知", "不存在", "没有对应")):
                return REPLY_NOT_TAUGHT
            if any(key in detail for key in ("限位", "时长为零", "夹爪值", "校验")):
                return REPLY_ACTION_INVALID
            if "VR" in detail:
                return REPLY_VR_LOCKED
            if "已有动作" in detail:
                return REPLY_BUSY
            if any(key in detail for key in ("关节状态", "控制器", "控制权", "整机控制")):
                return REPLY_NOT_READY
            return REPLY_FAILED
        if status == "failed":
            if any(key in detail for key in ("找不到", "未知", "不存在", "没有对应")):
                return REPLY_NOT_TAUGHT
            if "VR" in detail:
                return REPLY_VR_LOCKED
            return REPLY_FAILED
        return REPLY_UNKNOWN

    async def _request(self, method: str, path: str, payload=None, *, timeout=None) -> dict:
        connector = aiohttp.UnixConnector(path=self.socket_path)
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=timeout or self.timeout),
            trust_env=False,
        ) as session:
            # The HTTP authority is a placeholder; UnixConnector never opens TCP.
            async with session.request(method, "http://localhost" + path, json=payload) as response:
                response.raise_for_status()
                result = await response.json()
        if not isinstance(result, dict) or not isinstance(result.get("status"), str):
            raise ValueError("动作服务响应格式错误")
        return result

    async def status(self) -> dict:
        try:
            return await self._request("GET", "/status", timeout=3)
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            logger.warning("动作服务状态查询失败：{}", exc)
            return {
                "status": "unavailable", "ready": False,
                "detail": "本体动作服务未连接。请先打开机器人控制台，确认整机控制已启动；"
                          "若仍不可用，请联系维护人员检查动作服务。",
                "motions": [],
            }

    async def refresh_motions(self) -> list[dict]:
        """Read the bridge's taught-motion catalog for the LLM prompt."""
        state = await self.status()
        motions = state.get("motions")
        if isinstance(motions, list):
            self._motions = [m for m in motions if isinstance(m, dict) and m.get("key")]
        else:
            self._motions = []
        return self._motions

    def motion_catalog_text(self) -> str:
        if not self._motions:
            return "当前动作库为空；用户要求回放示教动作时，先说明动作库没有可用动作。"
        items = []
        for motion in self._motions:
            key = motion.get("key")
            name = motion.get("name") or key
            items.append(f"{key}（{name}）" if name != key else str(key))
        return "当前动作库：" + "、".join(items) + "。回放时 motion 参数使用括号前的键名。"

    async def _cancel(self, request_id: str | None) -> dict:
        return await self._request("POST", "/cancel", {"request_id": request_id}, timeout=4)

    async def cancel_current(self) -> dict | None:
        """Cancel the active bridge request without going through the LLM.

        This is the execution half of the independent stop path used by KWS
        stop words and by the ASR stop-phrase filter.
        """
        try:
            result = await self._cancel(None)
            logger.info("独立停止：{}", result.get("status"))
            return result
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            # The bridge is often intentionally not running during voice-only
            # testing.  Stopping speech still worked; do not make this look
            # like an audio/voice failure.
            logger.info("动作服务未连接，停止仅作用于播报：{}", exc)
            return None

    async def pause_current(self) -> dict | None:
        """Pause the active taught-motion replay without going through the LLM."""
        try:
            result = await self._request("POST", "/pause", {"request_id": None}, timeout=4)
            logger.info("暂停回放：{}", result.get("status"))
            return result
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            logger.info("暂停请求失败：{}", exc)
            return None

    async def resume_current(self) -> dict | None:
        """Resume a paused taught-motion replay."""
        try:
            result = await self._request("POST", "/resume", {"request_id": None}, timeout=4)
            logger.info("继续回放：{}", result.get("status"))
            return result
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            logger.info("继续请求失败：{}", exc)
            return None

    async def _submit(self, params, path: str, payload: dict, *, timeout: float | None = None) -> None:
        request_id = uuid.uuid5(uuid.NAMESPACE_OID, params.tool_call_id).hex
        payload = {**payload, "request_id": request_id}
        label = payload.get("action") or payload.get("motion") or "?"
        logger.info("动作请求：{} {} request={}", path, label, request_id)
        state = await self.status()
        if state.get("ready") is not True:
            logger.warning("动作未就绪：{}", state.get("detail"))
            await self._fail(params, {
                "status": "rejected", "request_id": request_id,
                "detail": state.get("detail", ""),
            }, self._status_reply(state))
            return
        if not await self._say(ACTION_ACKNOWLEDGEMENT):
            logger.warning("动作确认播报未完成，未执行：{}", label)
            await params.result_callback(
                {"status": "rejected", "request_id": request_id,
                 "detail": "动作确认播报失败，未执行"},
                properties=FunctionCallResultProperties(run_llm=False),
            )
            return
        started = time.monotonic()
        self._busy = True
        try:
            result = await self._request("POST", path, payload, timeout=timeout)
            if (result.get("request_id") != request_id
                    or result["status"] not in _TERMINAL_STATUSES):
                raise ValueError("动作结果与请求不匹配")
            logger.info("动作结果：{} {} {:.2f}s", label, result.get("status"),
                        time.monotonic() - started)
        except asyncio.CancelledError:
            logger.info("动作被取消：{} request={}", label, request_id)
            # Cancelling a Pipecat tool alone cannot stop a submitted ROS command.
            try:
                await asyncio.shield(self._cancel(request_id))
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError):
                pass
            raise
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            logger.warning("动作请求异常：{} {}（{:.2f}s）", label, exc,
                           time.monotonic() - started)
            result = {"status": "unknown", "request_id": request_id,
                      "detail": "动作结果未确认，不能声称已完成；不自动重试"}
            try:
                stopped = await self._cancel(request_id)
                if (stopped.get("request_id") == request_id
                        and stopped.get("status") in _TERMINAL_STATUSES):
                    result = stopped
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError):
                pass
        finally:
            self._busy = False
        if result["status"] not in {"completed", "cancelled"}:
            logger.warning("动作未成功：{} {} {}", label, result["status"],
                           result.get("detail"))
            await self._fail(params, result, self._result_reply(result))
            return
        await params.result_callback(
            result,
            properties=FunctionCallResultProperties(run_llm=False),
        )

    async def perform_head_gesture(self, params) -> None:
        gesture = params.arguments.get("gesture")
        if set(params.arguments) != {"gesture"} or gesture not in ("nod", "shake", "home"):
            await self._fail(params, {"status": "rejected", "detail": "invalid gesture"},
                             REPLY_INVALID)
            return
        await self._submit(params, "/actions", {"action": "head_" + gesture})

    async def _watch_motion(self, request_id: str) -> None:
        """Keep busy state in sync after a non-blocking motion submission."""
        deadline = time.monotonic() + MOTION_TIMEOUT_SECS + 15
        while time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            state = await self.status()
            if state.get("status") == "unavailable":
                continue
            if state.get("active_request") != request_id:
                logger.info("长动作已结束：request={}", request_id)
                break
        if self._active_request == request_id:
            self._active_request = None
            self._busy = False
            logger.warning("长动作状态确认超时：request={}", request_id)

    async def play_taught_motion(self, params) -> None:
        motion = params.arguments.get("motion")
        if (set(params.arguments) != {"motion"}
                or not isinstance(motion, str) or not motion.strip()):
            await self._fail(params, {"status": "rejected", "detail": "invalid motion"},
                             REPLY_INVALID)
            return
        label = motion.strip()
        request_id = uuid.uuid5(uuid.NAMESPACE_OID, params.tool_call_id).hex
        known = {str(item.get("key")) for item in self._motions if item.get("key")}
        if known and label not in known:
            await self._fail(params, {
                "status": "rejected", "request_id": request_id,
                "detail": f"动作库里找不到 {label}",
            }, REPLY_NOT_TAUGHT)
            return
        state = await self.status()
        if state.get("ready") is not True:
            logger.warning("动作未就绪：{}", state.get("detail"))
            await self._fail(params, {
                "status": "rejected", "request_id": request_id,
                "detail": state.get("detail", ""),
            }, self._status_reply(state))
            return
        if not await self._say(ACTION_ACKNOWLEDGEMENT):
            logger.warning("动作确认播报未完成，未执行：{}", label)
            await params.result_callback(
                {"status": "rejected", "request_id": request_id,
                 "detail": "动作确认播报失败，未执行"},
                properties=FunctionCallResultProperties(run_llm=False),
            )
            return
        # Long motions must not block the LLM tool turn.  Otherwise a user
        # pause/resume (which produces an interruption) cancels the tool task
        # and cancels the motion itself.
        self._busy = True
        self._active_request = request_id
        try:
            result = await self._request(
                "POST", "/motions",
                {"request_id": request_id, "motion": label, "speed": 1.0, "wait": False},
                timeout=self.timeout,
            )
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError) as exc:
            self._busy = False
            self._active_request = None
            logger.warning("长动作提交失败：{}（{}）", label, exc)
            if isinstance(exc, (aiohttp.ClientConnectorError, ConnectionError,
                                FileNotFoundError)):
                reply = REPLY_NO_SERVICE
            else:
                reply = REPLY_UNKNOWN
            await self._fail(params, {
                "status": "unknown", "request_id": request_id,
                "detail": str(exc),
            }, reply)
            return
        if result.get("request_id") != request_id or result.get("status") != "accepted":
            self._busy = False
            self._active_request = None
            logger.warning("长动作未受理：{} {} {}", label, result.get("status"),
                           result.get("detail"))
            await self._fail(params, result, self._result_reply(result))
            return
        logger.info("长动作已受理：{} request={}", label, request_id)
        asyncio.create_task(self._watch_motion(request_id))
        await params.result_callback(
            result,
            properties=FunctionCallResultProperties(run_llm=False),
        )

    async def stop(self, params) -> None:
        if params.arguments:
            await self._fail(params, {"status": "rejected", "detail": "invalid stop arguments"},
                             REPLY_INVALID)
            return
        try:
            result = await self._cancel(None)
            if result["status"] not in {"completed", "cancelled", "not_running", "failed", "unknown"}:
                raise ValueError("停止结果未确认")
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError):
            result = {"status": "unknown", "detail": "停止请求未确认"}
        if result["status"] not in {"completed", "cancelled", "not_running"}:
            await self._fail(params, result, REPLY_STOP_FAILED)
            return
        await params.result_callback(
            result,
            properties=FunctionCallResultProperties(
                run_llm=result["status"] not in {"completed", "cancelled", "not_running"},
            ),
        )

    def tools(self, llm) -> list:
        from pipecat.adapters.llm.schemas.function_schema import FunctionSchema

        llm.register_function("perform_head_gesture", self.perform_head_gesture,
                              timeout_secs=self.timeout + 5)
        llm.register_function("play_taught_motion", self.play_taught_motion,
                              timeout_secs=max(self.timeout, MOTION_TIMEOUT_SECS) + 5)
        llm.register_function("stop_head_gesture", self.stop, timeout_secs=5)
        catalog = ""
        if self._motions:
            names = "、".join(str(m.get("key")) for m in self._motions if m.get("key"))
            catalog = f" 动作库键名：{names}。"
        return [
            FunctionSchema(
                name="perform_head_gesture",
                description="仅按用户当前明确指令做一次点头、摇头或头部回正。"
                            "用户明确要求动作时必须调用本工具，不能只回复‘好’。等待真实执行结果。",
                properties={"gesture": {
                    "type": "string", "enum": ["nod", "shake", "home"],
                    "description": "nod=点头，shake=摇头，home=头部回正",
                }},
                required=["gesture"],
            ),
            FunctionSchema(
                name="play_taught_motion",
                description="回放动作库里已示教的动作（如挥手、抬起左臂）。motion 使用动作库键名。" + catalog,
                properties={"motion": {
                    "type": "string",
                    "description": "动作库键名",
                }},
                required=["motion"],
            ),
            FunctionSchema(
                name="stop_head_gesture",
                description="取消当前动作（头部或示教回放）并保持当前位置；不是整机急停。",
                properties={}, required=[],
            ),
        ]


# Backwards-compatible name for the existing pipeline and actions-status command.
HeadActions = BridgeActions
