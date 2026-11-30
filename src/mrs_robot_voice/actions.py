"""Pipecat tools for the main repository's local action bridge.

All body actions (head, arms, grippers, base, taught motions) are executed by
``openflex_action_bridge`` in the main repository. This application never
imports ROS and never publishes joint or velocity commands itself.
"""

import asyncio
import time
import uuid

import aiohttp
from loguru import logger
from pipecat.frames.frames import FunctionCallResultProperties


CONTROL_UNAVAILABLE_REPLY = "整机控制还尚未启动。"
ACTION_ACKNOWLEDGEMENT = "好"
MOTION_TIMEOUT_SECS = 90.0

# Actions implemented by the bridge's /actions endpoint. Head gestures use the
# dedicated perform_head_gesture tool; this list is for arms/grippers/base.
BODY_ACTION_ENUM = [
    # arms
    "arm_up", "arm_down", "arm_home",
    "arm_up_left", "arm_down_left", "arm_home_left",
    "arm_up_right", "arm_down_right", "arm_home_right",
    # grippers
    "gripper_open", "gripper_close",
    "gripper_open_left", "gripper_close_left",
    "gripper_open_right", "gripper_close_right",
    # base short moves
    "move_forward", "move_backward", "move_left", "move_right",
    "turn_left", "turn_right", "move_stop",
    "move_forward_far", "move_backward_far",
]

_TERMINAL_STATUSES = {"completed", "cancelled", "failed", "rejected", "unknown"}


ACTION_INSTRUCTION = (
    "本体工具支持：头部点头、摇头、回正；手臂抬起/放下/归位（分左右）；"
    "夹爪张开/闭合（分左右）；小幅前/后/左/右平移、左/右转和停下；"
    "以及动作库里已示教动作的回放。"
    "只有用户在当前轮明确下达动作指令时才调用工具；讨论、引用、否定、条件句和普通问候不执行。"
    "每轮至多执行一个动作。头部动作使用 perform_head_gesture，"
    "其余本体动作使用 perform_robot_action，动作库回放使用 play_taught_motion。"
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
    f"任何动作未执行、失败、控制未就绪、控制权被占用或结果未知时，只回复‘{CONTROL_UNAVAILABLE_REPLY}’。"
    "不自动重试，不声称已经执行。"
    "这些工具不能执行的导航、VLA、抓取或系统启停请求也只回复"
    f"‘{CONTROL_UNAVAILABLE_REPLY}’。"
)


class BridgeActions:
    def __init__(self, settings):
        self.socket_path = settings.socket_path
        self.timeout = settings.timeout_secs
        self.speak = None
        self._motions: list[dict] = []

    async def _say(self, text: str) -> bool:
        if self.speak is None:
            return False
        try:
            return bool(await self.speak(text))
        except Exception:  # noqa: BLE001
            return False

    async def _reply(self, params, result: dict) -> None:
        logger.warning("动作未执行，回复不可用：{}", result.get("status"))
        spoken = await self._say(CONTROL_UNAVAILABLE_REPLY)
        await params.result_callback(
            result,
            properties=FunctionCallResultProperties(run_llm=not spoken),
        )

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

    async def _submit(self, params, path: str, payload: dict, *, timeout: float | None = None) -> None:
        request_id = uuid.uuid5(uuid.NAMESPACE_OID, params.tool_call_id).hex
        payload = {**payload, "request_id": request_id}
        label = payload.get("action") or payload.get("motion") or "?"
        logger.info("动作请求：{} {} request={}", path, label, request_id)
        state = await self.status()
        if state.get("ready") is not True:
            logger.warning("动作未就绪：{}", state.get("detail"))
            await self._reply(params, {
                "status": "rejected", "request_id": request_id,
                "detail": CONTROL_UNAVAILABLE_REPLY,
            })
            return
        if not await self._say(ACTION_ACKNOWLEDGEMENT):
            logger.warning("动作确认播报未完成：{}", label)
            await self._reply(params, {
                "status": "rejected", "request_id": request_id,
                "detail": CONTROL_UNAVAILABLE_REPLY,
            })
            return
        started = time.monotonic()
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
        if result["status"] not in {"completed", "cancelled"}:
            logger.warning("动作未成功：{} {}", label, result["status"])
            await self._reply(params, {**result, "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        await params.result_callback(
            result,
            properties=FunctionCallResultProperties(run_llm=False),
        )

    async def perform_head_gesture(self, params) -> None:
        gesture = params.arguments.get("gesture")
        if set(params.arguments) != {"gesture"} or gesture not in ("nod", "shake", "home"):
            await self._reply(params, {"status": "rejected", "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        await self._submit(params, "/actions", {"action": "head_" + gesture})

    async def perform_robot_action(self, params) -> None:
        action = params.arguments.get("action")
        if set(params.arguments) != {"action"} or action not in BODY_ACTION_ENUM:
            await self._reply(params, {"status": "rejected", "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        await self._submit(params, "/actions", {"action": action})

    async def play_taught_motion(self, params) -> None:
        motion = params.arguments.get("motion")
        if (set(params.arguments) != {"motion"}
                or not isinstance(motion, str) or not motion.strip()):
            await self._reply(params, {"status": "rejected", "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        await self._submit(
            params, "/motions", {"motion": motion.strip(), "speed": 1.0},
            timeout=max(self.timeout, MOTION_TIMEOUT_SECS),
        )

    async def stop(self, params) -> None:
        if params.arguments:
            await self._reply(params, {"status": "rejected", "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        try:
            result = await self._cancel(None)
            if result["status"] not in {"completed", "cancelled", "not_running", "failed", "unknown"}:
                raise ValueError("停止结果未确认")
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError):
            result = {"status": "unknown", "detail": CONTROL_UNAVAILABLE_REPLY}
        if result["status"] not in {"completed", "cancelled", "not_running"}:
            await self._reply(params, result)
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
        llm.register_function("perform_robot_action", self.perform_robot_action,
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
                name="perform_robot_action",
                description="按用户当前明确指令执行一次手臂、夹爪或底盘动作。等待真实执行结果。",
                properties={"action": {
                    "type": "string", "enum": BODY_ACTION_ENUM,
                    "description": "动作名；左右用 _left/_right 后缀区分，底盘动作是限速短脉冲",
                }},
                required=["action"],
            ),
            FunctionSchema(
                name="play_taught_motion",
                description="回放动作库里已示教的动作（如挥手）。motion 使用动作库键名。" + catalog,
                properties={"motion": {
                    "type": "string",
                    "description": "动作库键名",
                }},
                required=["motion"],
            ),
            FunctionSchema(
                name="stop_head_gesture",
                description="取消当前动作（头部、手臂、夹爪、底盘或示教回放）并保持当前位置；不是整机急停。",
                properties={}, required=[],
            ),
        ]


# Backwards-compatible name for the existing pipeline and actions-status command.
HeadActions = BridgeActions
