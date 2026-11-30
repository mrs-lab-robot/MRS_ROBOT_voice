"""Pipecat tools for the main repository's local head-action bridge."""

import asyncio
import uuid

import aiohttp
from pipecat.frames.frames import FunctionCallResultProperties


CONTROL_UNAVAILABLE_REPLY = "整机控制还尚未启动。"
ACTION_ACKNOWLEDGEMENT = "好"


ACTION_INSTRUCTION = (
    "本体工具仅支持用户明确要求的点头、摇头、头部回正和停止当前头部动作。"
    "只有用户在当前轮明确下达动作指令时才调用工具；讨论、引用、否定、条件句和普通问候不执行。"
    "每轮至多执行一个头部动作。不要把同意、谢谢、你好等聊天自动变成动作。"
    "收到明确动作指令后调用工具，由工具先检查，再播报‘好’并执行；不要在工具调用前自行说话。"
    "动作成功、取消或已无当前动作时保持安静；普通问答照常回答。"
    f"任何动作未执行、失败、控制未就绪、控制权被占用或结果未知时，只回复‘{CONTROL_UNAVAILABLE_REPLY}’。"
    "不自动重试，不声称已经执行。"
    f"这些工具不能执行的挥手、手臂、夹爪、移动、导航、VLA 或系统启停请求，也只回复‘{CONTROL_UNAVAILABLE_REPLY}’。"
)


class HeadActions:
    def __init__(self, settings):
        self.socket_path = settings.socket_path
        self.timeout = settings.timeout_secs
        self.speak = None

    async def _say(self, text: str) -> bool:
        if self.speak is None:
            return False
        try:
            return bool(await self.speak(text))
        except Exception:
            return False

    async def _reply(self, params, result: dict) -> None:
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
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError):
            return {
                "status": "unavailable", "ready": False,
                "detail": "本体动作服务未连接。请先打开机器人控制台，确认整机控制已启动；"
                          "若仍不可用，请联系维护人员检查动作服务。",
            }

    async def _cancel(self, request_id: str | None) -> dict:
        return await self._request("POST", "/cancel", {"request_id": request_id}, timeout=4)

    async def perform(self, params) -> None:
        gesture = params.arguments.get("gesture")
        if set(params.arguments) != {"gesture"} or gesture not in ("nod", "shake", "home"):
            await self._reply(params, {"status": "rejected", "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        # Check current backend readiness for every request; the bridge checks again
        # when accepting it, so a successful check never reserves control authority.
        state = await self.status()
        if state.get("ready") is not True:
            await self._reply(params, {
                "status": "rejected", "gesture": gesture,
                "detail": CONTROL_UNAVAILABLE_REPLY,
            })
            return
        if not await self._say(ACTION_ACKNOWLEDGEMENT):
            await self._reply(params, {"status": "rejected", "gesture": gesture,
                                       "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        request_id = uuid.uuid5(uuid.NAMESPACE_OID, params.tool_call_id).hex
        try:
            result = await self._request(
                "POST", "/actions", {"request_id": request_id, "gesture": gesture},
            )
            if (result.get("request_id") != request_id or result.get("gesture") != gesture
                    or result["status"] not in {"completed", "cancelled", "failed", "rejected"}):
                raise ValueError("动作结果与请求不匹配")
        except asyncio.CancelledError:
            # Cancelling a Pipecat tool alone cannot stop a submitted ROS command.
            try:
                await asyncio.shield(self._cancel(request_id))
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError):
                pass
            raise
        except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError):
            result = {"status": "unknown", "detail": "动作结果未确认，不能声称已完成；不自动重试"}
            try:
                stopped = await self._cancel(request_id)
                if (stopped.get("request_id") == request_id
                        and stopped.get("gesture") == gesture
                        and stopped.get("status") in {"completed", "cancelled", "failed", "rejected"}):
                    result = stopped
            except (aiohttp.ClientError, OSError, ValueError, asyncio.TimeoutError):
                pass
        if result["status"] not in {"completed", "cancelled"}:
            await self._reply(params, {"status": result["status"], "gesture": gesture,
                                       "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        await params.result_callback(
            result,
            properties=FunctionCallResultProperties(
                run_llm=False,
            ),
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

        llm.register_function("perform_head_gesture", self.perform, timeout_secs=self.timeout + 5)
        llm.register_function("stop_head_gesture", self.stop, timeout_secs=5)
        return [
            FunctionSchema(
                name="perform_head_gesture",
                description="仅按用户当前明确指令做一次点头、摇头或头部回正。等待真实执行结果。",
                properties={"gesture": {
                    "type": "string", "enum": ["nod", "shake", "home"],
                    "description": "nod=点头，shake=摇头，home=头部回正",
                }},
                required=["gesture"],
            ),
            FunctionSchema(
                name="stop_head_gesture",
                description="取消本服务正在执行的头部动作并保持当前位置，不是整机急停。",
                properties={}, required=[],
            ),
        ]
