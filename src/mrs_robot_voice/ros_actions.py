"""Pipecat 工具：直接通过 ROS 执行手臂/头部/夹爪/底盘动作。

为什么用子进程而不是直接 import rclpy：
    本项目跑在 Python 3.11，而 ROS 2 Humble 的 rclpy 只提供 3.10 的绑定，
    3.11 里 `import rclpy` 会直接失败。所以把 ROS 调用放到系统 Python
    （3.10）的子进程里执行，结果按 JSON 回传。

和主仓 Bridge 的关系：
    主仓 Bridge 走 Unix socket，带控制权仲裁，是更完整的方案，但当前只接了
    头部动作。手臂/夹爪/底盘这边沿用已验证的 `_ros_exec.py`（限位、VR 互锁、
    8 关节数组都踩过坑），通过配置 `[actions] direct_ros = true` 启用，
    默认关闭——不启用时行为与原来完全一致，随时可回退。
"""

from __future__ import annotations

import asyncio
import json
import uuid

from pipecat.frames.frames import FunctionCallResultProperties

from .actions import ACTION_ACKNOWLEDGEMENT, CONTROL_UNAVAILABLE_REPLY

# 动作白名单（与 _ros_exec.ROBOT_ACTIONS 保持一致）
ROBOT_ACTION_ENUM = [
    # 底盘
    "move_forward", "move_backward", "move_left", "move_right",
    "turn_left", "turn_right", "move_stop",
    "move_forward_far", "move_backward_far",
    # 头部
    "head_nod", "head_shake", "head_home",
    # 手臂
    "arm_up", "arm_down", "arm_up_left", "arm_down_left",
    "arm_up_right", "arm_down_right",
    "arm_home", "arm_home_left", "arm_home_right",
    # 夹爪
    "gripper_open", "gripper_close", "gripper_open_left",
    "gripper_close_left", "gripper_open_right", "gripper_close_right",
]

ACTION_INSTRUCTION = (
    "本体工具支持：点头、摇头、头部回正；手臂抬起/放下/归位（分左右）；"
    "夹爪张开/闭合（分左右）；小幅前/后/左/右平移与左/右转、停下。"
    "只有用户当前轮明确下达动作指令时才调用工具；讨论、引用、否定、条件句、"
    "普通问候不执行。每轮至多执行一个动作。"
    "收到明确动作指令后调用工具，由工具先检查，再播报‘好’并执行；不要在工具调用前自行说话。"
    "动作成功后保持安静，不要再补充说明。"
    f"任何动作未执行、失败、控制未就绪、VR 占用或结果未知时，只回复‘{CONTROL_UNAVAILABLE_REPLY}’。"
    "不自动重试，不声称已经执行。"
    f"不支持的动作、导航或 VLA 请求也只回复‘{CONTROL_UNAVAILABLE_REPLY}’。"
)


class RosActions:
    """通过系统 Python 子进程调用 `_ros_exec.py` 执行 ROS 动作。"""

    def __init__(self, settings):
        self.python = settings.ros_python
        self.script = settings.ros_script
        self.timeout = settings.timeout_secs
        self.ros_setup = settings.ros_setup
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

    async def _run(self, *args: str, timeout: float | None = None) -> dict:
        cmd = f"{self.ros_setup} {self.python} {self.script} " + " ".join(args)
        proc = await asyncio.create_subprocess_exec(
            "bash", "-lc", cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout or self.timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise
        text = (out or b"").decode(errors="replace").strip()
        # 子进程可能打印多行，最后一行是 JSON
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue
        return {"ok": False, "reason": "no_output",
                "detail": (err or b"").decode(errors="replace")[:200]}

    async def status(self) -> dict:
        try:
            return await self._run("--status", timeout=12)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "reason": "unavailable", "detail": str(e)[:120]}

    async def perform(self, params) -> None:
        action = params.arguments.get("action")
        if set(params.arguments) != {"action"} or action not in ROBOT_ACTION_ENUM:
            await self._reply(params, {"status": "rejected", "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        state = await self.status()
        if not state.get("ok") or not state.get("ready"):
            await self._reply(params, {"status": "rejected", "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        if state.get("vr_locked"):
            await self._reply(params, {"status": "rejected", "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        if not await self._say(ACTION_ACKNOWLEDGEMENT):
            await self._reply(params, {"status": "rejected", "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        try:
            result = await self._run("--action", action)
        except asyncio.TimeoutError:
            result = {"ok": False, "reason": "timeout"}
        except Exception as e:  # noqa: BLE001
            result = {"ok": False, "reason": "error", "detail": str(e)[:120]}
        status = "completed" if result.get("ok") else "failed"
        if status != "completed":
            await self._reply(params, {"status": status, "action": action,
                                       "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        await params.result_callback(
            {"status": status, "action": action, **result},
            properties=FunctionCallResultProperties(run_llm=False),
        )

    async def perform_motion(self, params) -> None:
        motion = params.arguments.get("motion")
        if set(params.arguments) != {"motion"} or not motion:
            await self._reply(params, {"status": "rejected", "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        state = await self.status()
        if not state.get("ok") or not state.get("ready") or state.get("vr_locked"):
            await self._reply(params, {"status": "rejected", "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        if not await self._say(ACTION_ACKNOWLEDGEMENT):
            await self._reply(params, {"status": "rejected", "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        try:
            result = await self._run("--motion", motion)
        except asyncio.TimeoutError:
            result = {"ok": False, "reason": "timeout"}
        except Exception as e:  # noqa: BLE001
            result = {"ok": False, "reason": "error", "detail": str(e)[:120]}
        status = "completed" if result.get("ok") else "failed"
        if status != "completed":
            await self._reply(params, {"status": status, "motion": motion,
                                       "detail": CONTROL_UNAVAILABLE_REPLY})
            return
        await params.result_callback(
            {"status": status, "motion": motion, **result},
            properties=FunctionCallResultProperties(run_llm=False),
        )

    def tools(self, llm) -> list:
        from pipecat.adapters.llm.schemas.function_schema import FunctionSchema

        llm.register_function("perform_robot_action", self.perform,
                              timeout_secs=self.timeout + 5)
        llm.register_function("perform_taught_motion", self.perform_motion,
                              timeout_secs=self.timeout + 10)
        return [
            FunctionSchema(
                name="perform_robot_action",
                description="按用户当前明确指令执行一次本体动作（底盘/头部/手臂/夹爪）。等待真实执行结果。",
                properties={"action": {
                    "type": "string", "enum": ROBOT_ACTION_ENUM,
                    "description": "动作名；左右用 _left/_right 后缀区分",
                }},
                required=["action"],
            ),
            FunctionSchema(
                name="perform_taught_motion",
                description="回放用户事先示教录制好的动作（如挥手）。motion 传动作库里的键名。",
                properties={"motion": {
                    "type": "string",
                    "description": "动作库键名，例如 抬起左臂",
                }},
                required=["motion"],
            ),
        ]
