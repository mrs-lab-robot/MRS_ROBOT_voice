#!/usr/bin/env python3
"""语音底盘运动桥：把「前进/后退/左移/右移/左转/右转」变成 /cmd_vel 上的限速短脉冲。

为什么单独一个模块：
  - 语音助手跑在 /usr/bin/python3 下（系统 python，才能用 pyusb/sherpa/edge-tts），
    ROS 2 Humble 的 rclpy 恰好也在这个解释器里，但 rclpy 初始化、spin、发布
    都需要独立线程，塞进助手主循环会把录音流程搅乱。
  - 单独成类后，可以脱离语音助手单独测（见文件末尾的 __main__）。

安全设计（用户口头指令控制底盘，危险度高于按钮）：
  1. 速度硬上限：线速度 VOICE_ROS_MAX_VX（默认 0.12 m/s）、角速度 VOICE_ROS_MAX_WZ（0.5 rad/s）
  2. 单次指令最长 VOICE_ROS_MAX_DUR（默认 1.5 s），到点自动发零速度
  3. 任何异常、线程退出、进程收尾都发零速度
  4. 复用底盘已有的 cmd_vel_timeout（0.5~0.75s）：即使本进程被强杀，停发即停
  5. 与 VR 摇杆共用 /cmd_vel —— 因此默认只在「底盘静止」时接受语音移动指令，
     判断依据是订阅 /cmd_vel 观察到的最近一次非零速度是否来自其它发布者
"""
import collections
import os
import subprocess
import threading
import time

MAX_VX = float(os.environ.get("VOICE_ROS_MAX_VX", "0.12"))     # m/s
MAX_VY = float(os.environ.get("VOICE_ROS_MAX_VY", "0.10"))     # m/s（舵轮横移）
MAX_WZ = float(os.environ.get("VOICE_ROS_MAX_WZ", "0.5"))      # rad/s
MAX_DUR = float(os.environ.get("VOICE_ROS_MAX_DUR", "1.5"))    # 单次最长运动秒数
PUB_HZ = 20.0                                                  # 发布频率

# ── 头部 / 手臂 / 夹爪 ──────────────────────────────────────
HEAD_CMD_TOPIC = "/head_forward_position_controller/commands"
LEFT_ARM_CMD_TOPIC = "/left_forward_position_controller/commands"
RIGHT_ARM_CMD_TOPIC = "/right_forward_position_controller/commands"
LEFT_HAND_CMD_TOPIC = "/left_o6_position_controller/commands"
RIGHT_HAND_CMD_TOPIC = "/right_o6_position_controller/commands"
HEAD_YAW_JOINT = "openarmx_head_yaw_joint"
HEAD_PITCH_JOINT = "openarmx_head_pitch_joint"
HEAD_YAW_LIMIT = 1.5708
HEAD_PITCH_MIN, HEAD_PITCH_MAX = -1.086, 0.403
HEAD_STEP = 0.15                # 点头/摇头幅度（弧度，约 8.6°）
HEAD_SETTLE = 0.45              # 每个姿势停留秒数

ARM_JOINTS_PER_SIDE = 8        # joint1..7 + finger_joint1（夹爪是手臂控制器的第 8 个关节！）
ARM_ARM_JOINTS = 7             # 真正的机械臂关节数
ARM_FINGER_INDEX = 7           # 夹爪在命令数组里的下标
FINGER_OPEN = 0.044            # 夹爪全开（URDF limit upper，单位 m）
FINGER_CLOSE = 0.0             # 夹爪闭合（limit lower）
ARM_ZERO_STEP = 0.05            # 回零时每次最多移动 0.05 rad
ARM_ZERO_TICK = 0.1             # 每 100ms 一个 tick
ARM_ZERO_MAX_SECS = 6.0         # 回零最长耗时
ARM_LIFT_STEP = 0.20            # 语音「抬一下/放一下」的单次关节增量（rad）
# joint2 的旋转正方向在这个机型上是「向下压」，实测发正值时手臂顶在零位附近震动、抬不起来。
# 所以「抬起」统一走负方向；万一换机型/改装配方向，用 MRS_ARM_LIFT_SIGN=+1 翻转回来。
ARM_LIFT_SIGN = float(os.environ.get("MRS_ARM_LIFT_SIGN", "-1"))
# 各关节限位（取自 openarmx_description/config/arm/v10/joint_limits.yaml）
ARM_JOINT_LIMITS = {
    1: (-1.25, 3.00),
    2: (-1.70, 1.70),
    3: (-1.57, 1.57),
    4: (-1.57, 1.57),
    5: (-1.57, 1.57),
    6: (-1.57, 1.57),
    7: (-1.57, 1.57),
}

VR_LOCK_WINDOW = 1.0            # 最近 1 秒内有外部 /cmd_vel 发布者 → 认为 VR 在控
VR_LOCK_HOLD = 0.8              # 外部发布停止后再锁这么久
VR_LOCK_MIN_MSGS = 5            # 1 秒内至少这么多条才判定为"有发布者"
SELF_PUB_GRACE = 0.15           # 自己发出的消息回环回来时的时间窗，用于排除

ROS_SETUP = ("source /opt/ros/humble/setup.bash >/dev/null 2>&1; "
             "source ~/openflex_all/openflex_ws/install/setup.bash >/dev/null 2>&1; ")
# 只接管这些变量，绝不覆盖调用方显式设置的 ROS_DOMAIN_ID
_ROS_ENV_KEYS = ("PYTHONPATH", "LD_LIBRARY_PATH", "AMENT_PREFIX_PATH",
                 "COLCON_PREFIX_PATH", "ROS_DISTRO", "ROS_VERSION",
                 "ROS_PYTHON_VERSION", "ROS_LOCALHOST_ONLY")


def log(*a):
    print(time.strftime("[%H:%M:%S]"), "[ROS]", *a, flush=True)


def _ensure_ros_env():
    """让系统 python 能 import rclpy。

    GUI 启动时子进程已继承 source 过的环境，这一步会直接跳过；
    命令行手动启动时没有 source，这里补一次（结果缓存，只做一遍）。
    """
    if os.environ.get("_VOICE_ROS_ENV_OK") == "1":
        return True
    try:
        import rclpy  # noqa: F401
        os.environ["_VOICE_ROS_ENV_OK"] = "1"
        return True
    except Exception:
        pass
    try:
        r = subprocess.run(["bash", "-c", ROS_SETUP + "env"],
                           capture_output=True, text=True, timeout=15)
        for line in (r.stdout or "").splitlines():
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k in _ROS_ENV_KEYS:
                os.environ[k] = v
        # 关键：解释器启动后不再读 PYTHONPATH，必须手动补 sys.path
        import sys
        for p in os.environ.get("PYTHONPATH", "").split(":"):
            if p and p not in sys.path:
                sys.path.insert(0, p)
        # rclpy 的 C 扩展依赖 ROS 的 .so，先手动 dlopen 预加载
        try:
            import ctypes
            for lib in ("librcl.so", "librcl_action.so", "librcl_logging_interface.so",
                        "librcutils.so", "librmw.so"):
                try:
                    ctypes.CDLL(lib)
                except OSError:
                    pass
        except Exception:
            pass
        import rclpy  # noqa: F401
        os.environ["_VOICE_ROS_ENV_OK"] = "1"
        return True
    except Exception as e:  # noqa: BLE001
        log("补 ROS 环境失败: %s" % e)
        log("提示：从 GUI 启动会自动继承 source 过的 ROS 环境；"
            "命令行手动启动请先 source /opt/ros/humble/setup.bash")
        return False


class RosMoveBridge:
    """把限幅后的速度指令以固定频率发到 /cmd_vel，超时自动归零。"""

    def __init__(self, topic="/cmd_vel", domain_id=None, node_name="voice_cmd_bridge"):
        self.topic = topic
        self.node_name = node_name
        if domain_id is not None:
            os.environ.setdefault("ROS_DOMAIN_ID", str(domain_id))
        self._lock = threading.Lock()
        self._vx = self._vy = self._wz = 0.0
        self._deadline = 0.0          # monotonic 时刻，过了就发零
        self._stop = threading.Event()
        self._ready = threading.Event()
        self.ok = False               # rclpy 是否初始化成功
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="ros-move-bridge")
        # ── 关节状态 / 互锁状态 ──
        self._joints = {}                                   # 关节名 → 当前弧度
        self._ext_msgs = collections.deque()                # 外部 /cmd_vel 消息时刻
        self._last_self_pub = 0.0
        self._vr_lock_until = 0.0
        self._node = None
        self._pubs = {}                                     # 话题名 → publisher
        self._msg_types = None

    # ── 生命周期 ────────────────────────────────────────────
    def start(self, timeout=5.0):
        """启动后台节点并等待就绪；返回是否可用。"""
        self._thread.start()
        self._ready.wait(timeout)
        return self.ok

    def close(self):
        self.stop()
        self._stop.set()

    # ── 后台发布循环 ────────────────────────────────────────
    def _spin(self, node, rclpy):
        """独立线程里跑 executor，保证订阅回调不会被发布循环阻塞。"""
        try:
            rclpy.spin(node)
        except Exception as e:  # noqa: BLE001
            if not self._stop.is_set():
                log("ROS spin 线程退出: %s" % e)

    def _run(self):
        if not _ensure_ros_env():
            log("找不到 ROS 2 环境，底盘语音控制关闭")
            self._ready.set()
            return
        try:
            import rclpy
            from geometry_msgs.msg import Twist
        except Exception as e:  # noqa: BLE001
            log("rclpy 不可用，底盘语音控制关闭: %s" % e)
            self._ready.set()
            return
        node = None
        try:
            rclpy.init()
            node = rclpy.create_node(self.node_name)
            self._node = node
            from geometry_msgs.msg import Twist
            from sensor_msgs.msg import JointState
            from std_msgs.msg import Float64MultiArray
            # 传感器类话题必须用 sensor_data QoS（BEST_EFFORT）。
            # 默认的 RELIABLE 订阅与 joint_state_broadcaster 的 BEST_EFFORT 发布者
            # QoS 不兼容，消息会被静默丢弃 —— 表现为「ros2 topic echo 能收到，
            # 但桥里读不到关节状态」，手臂/夹爪因此时好时坏或直接拒绝执行。
            from rclpy.qos import qos_profile_sensor_data
            self._msg_types = Float64MultiArray

            pub = node.create_publisher(Twist, self.topic, 10)
            self._pubs[self.topic] = pub
            for topic in (HEAD_CMD_TOPIC, LEFT_ARM_CMD_TOPIC, RIGHT_ARM_CMD_TOPIC):
                self._pubs[topic] = node.create_publisher(Float64MultiArray, topic, 10)
            node.create_subscription(JointState, "/joint_states", self._joint_cb,
                                     qos_profile_sensor_data)
            node.create_subscription(Twist, self.topic, self._cmd_vel_cb,
                                     qos_profile_sensor_data)
            self.ok = True
            self._ready.set()
            # 回调必须独立线程 spin：主循环是 20Hz 定时发布，把 spin_once 混在里面
            # 会被 sleep 阻塞、且异常被吞掉，导致关节状态和 /cmd_vel 观察都收不到。
            self._spin_thread = threading.Thread(
                target=self._spin, args=(node, rclpy), daemon=True, name="ros-spin")
            self._spin_thread.start()
            log("底盘运动桥就绪 topic=%s 限速 vx<=%.2f wz<=%.2f 单次<=%.1fs" % (
                self.topic, MAX_VX, MAX_WZ, MAX_DUR))
            msg = Twist()
            period = 1.0 / PUB_HZ
            zero_sent = False
            while not self._stop.is_set():
                with self._lock:
                    expired = time.monotonic() > self._deadline
                    vx, vy, wz = (0.0, 0.0, 0.0) if expired else (self._vx, self._vy, self._wz)
                if vx == 0.0 and vy == 0.0 and wz == 0.0:
                    if zero_sent:
                        time.sleep(period)
                        continue
                    zero_sent = True
                else:
                    zero_sent = False
                msg.linear.x = float(vx)
                msg.linear.y = float(vy)
                msg.angular.z = float(wz)
                try:
                    pub.publish(msg)
                    if vx or vy or wz:
                        self._last_self_pub = time.monotonic()
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(period)
        except Exception as e:  # noqa: BLE001
            log("底盘运动桥异常退出: %s" % e)
            self._ready.set()
        finally:
            try:
                if node is not None:
                    node.destroy_node()
            except Exception:  # noqa: BLE001
                pass
            try:
                import rclpy
                rclpy.try_shutdown()
            except Exception:  # noqa: BLE001
                pass

    # ── 对外指令 ────────────────────────────────────────────
    # ── 关节状态 / VR 互锁 ──────────────────────────────────
    def _joint_cb(self, msg):
        try:
            for name, pos in zip(msg.name, msg.position):
                self._joints[name] = float(pos)
        except Exception:  # noqa: BLE001
            pass

    def _cmd_vel_cb(self, msg):
        """观察 /cmd_vel：别人在发（哪怕发的是 0）就说明有别的控制源在用底盘。

        VR 遥操作节点是持续发布的，即使静止也在发 0。所以不能只看非零值，
        否则语音发非零点会被 VR 的 0 覆盖，底盘看似"不动"却随时可能被顶掉。
        """
        now = time.monotonic()
        if now - self._last_self_pub < SELF_PUB_GRACE:
            return                                  # 自己发的回环，忽略
        self._ext_msgs.append(now)
        while self._ext_msgs and now - self._ext_msgs[0] > VR_LOCK_WINDOW:
            self._ext_msgs.popleft()
        if len(self._ext_msgs) >= VR_LOCK_MIN_MSGS:
            self._vr_lock_until = now + VR_LOCK_HOLD

    def vr_locked(self):
        """VR 遥操作（或其它节点）正在占用底盘时返回 True。"""
        return time.monotonic() < self._vr_lock_until

    def joint(self, name):
        return self._joints.get(name)

    # ── 头部 ────────────────────────────────────────────────
    def _pub_float_array(self, topic, values):
        pub = self._pubs.get(topic)
        if pub is None:
            return False
        msg = self._msg_types()
        msg.data = [float(v) for v in values]
        try:
            pub.publish(msg)
            return True
        except Exception:  # noqa: BLE001
            return False

    def send_arm(self, side, joints, gripper=0.0):
        """按 7 个臂关节 + 夹爪直接下发（回放示教动作时用）。

        控制器要 8 个值，顺序必须是 [joint1..joint7, finger_joint1]。
        互锁：VR 遥操作正在控制时直接拒绝——回放是 50Hz 连续下发，
        会和 VR 抢同一个控制器，必须让位。
        """
        if self.vr_locked():
            return False
        topic = LEFT_ARM_CMD_TOPIC if side == "left" else RIGHT_ARM_CMD_TOPIC
        if len(joints) != ARM_ARM_JOINTS:
            return False
        vals = [max(ARM_JOINT_LIMITS[i + 1][0], min(ARM_JOINT_LIMITS[i + 1][1], float(joints[i])))
                for i in range(ARM_ARM_JOINTS)]
        vals.append(max(FINGER_CLOSE, min(FINGER_OPEN, float(gripper))))
        return self._pub_float_array(topic, vals)

    def head_action(self, kind):
        """点头 / 摇头 / 回正：基于当前 yaw/pitch 做小幅增量，全程限位。"""
        if self.vr_locked():
            log("VR 遥操作正在控制头部，语音动作被拒绝")
            return False
        yaw = self.joint(HEAD_YAW_JOINT)
        pitch = self.joint(HEAD_PITCH_JOINT)
        if yaw is None or pitch is None:
            log("没有头部关节状态（整机控制未启动？），跳过 %s" % kind)
            return False
        yaw = max(-HEAD_YAW_LIMIT, min(HEAD_YAW_LIMIT, yaw))
        pitch = max(HEAD_PITCH_MIN, min(HEAD_PITCH_MAX, pitch))

        if kind == "head_nod":
            seq = [(yaw, pitch - HEAD_STEP), (yaw, pitch),
                   (yaw, pitch - HEAD_STEP), (yaw, pitch)]
        elif kind == "head_shake":
            seq = [(yaw - HEAD_STEP * 1.5, pitch), (yaw + HEAD_STEP * 1.5, pitch),
                   (yaw - HEAD_STEP * 1.5, pitch), (yaw, pitch)]
        elif kind == "head_home":
            seq = [(0.0, 0.0)]
        else:
            return False

        def _run_seq():
            for y, p in seq:
                y = max(-HEAD_YAW_LIMIT, min(HEAD_YAW_LIMIT, y))
                p = max(HEAD_PITCH_MIN, min(HEAD_PITCH_MAX, p))
                self._pub_float_array(HEAD_CMD_TOPIC, [y, p])
                time.sleep(HEAD_SETTLE)

        threading.Thread(target=_run_seq, daemon=True, name="head-act").start()
        log("头部动作 %s" % kind)
        return True

    # ── 手臂（分步，避免大幅甩动）──────────────────────────
    def _arm_joints(self, name):
        """读一侧 7 个臂关节 + 夹爪，共 8 个值。

        顺序必须与控制器 joints 参数完全一致：
        [joint1 … joint7, finger_joint1] —— 少一个控制器会直接丢弃整条消息，
        这正是之前「手臂和夹爪都不动」的根因。
        """
        vals = []
        for i in range(1, ARM_ARM_JOINTS + 1):
            v = self.joint("openarmx_%s_joint%d" % (name, i))
            if v is None:
                return None
            vals.append(v)
        finger = self.joint("openarmx_%s_finger_joint1" % name)
        vals.append(FINGER_CLOSE if finger is None else finger)
        return vals

    def _arm_march(self, targets, label):
        """把各话题的关节值按每步 ≤ARM_ZERO_STEP 慢慢推向目标。"""
        cur = {k: list(v) for k, v in targets.items()}

        def _run():
            t0 = time.time()
            while time.time() - t0 < ARM_ZERO_MAX_SECS:
                done = True
                for topic, vals in cur.items():
                    moved = False
                    for i in range(len(vals)):
                        d = targets[topic][i] - vals[i]
                        if abs(d) > ARM_ZERO_STEP:
                            vals[i] += ARM_ZERO_STEP if d > 0 else -ARM_ZERO_STEP
                            moved = True
                        else:
                            vals[i] = targets[topic][i]
                        done = done and not moved
                    self._pub_float_array(topic, vals)
                if done:
                    break
                time.sleep(ARM_ZERO_TICK)
            log("%s 结束" % label)

        threading.Thread(target=_run, daemon=True, name="arm-move").start()

    def arm_home(self, side="both", target=0.0):
        """把手臂关节逐步拉向 target（默认 0 位），每步 ≤0.05rad。"""
        if self.vr_locked():
            log("VR 遥操作正在控制手臂，拒绝语音归位")
            return False
        sides = {"left": [("left", LEFT_ARM_CMD_TOPIC)],
                 "right": [("right", RIGHT_ARM_CMD_TOPIC)]}.get(
            side, [("left", LEFT_ARM_CMD_TOPIC), ("right", RIGHT_ARM_CMD_TOPIC)])
        targets = {}
        for name, topic in sides:
            cur = self._arm_joints(name)
            if cur is None:
                log("缺少 %s 关节状态，拒绝手臂回零" % name)
                return False
            # 只把 7 个臂关节拉回 target，夹爪保持当前位置（避免归位时猛夹一下）
            targets[topic] = [target] * ARM_ARM_JOINTS + [cur[ARM_FINGER_INDEX]]
        if not targets:
            return False
        self._arm_march(targets, "手臂回零（%s）" % side)
        log("手臂回零开始（%s，分步限速）" % side)
        return True

    def arm_lift(self, up=True, side="both", delta=ARM_LIFT_STEP, joint_index=1):
        """手臂小幅抬/放：只动肩部关节（joint2，索引 1），带限位钳制。

        为什么只动一个关节：语音说"抬一下"期望的是小幅调整，
        动单关节最容易预测、最不容易撞到东西；真要大幅姿态请用归位或遥操作。
        """
        if self.vr_locked():
            log("VR 遥操作正在控制手臂，拒绝语音抬放")
            return False
        sides = {"left": [("left", LEFT_ARM_CMD_TOPIC)],
                 "right": [("right", RIGHT_ARM_CMD_TOPIC)]}.get(
            side, [("left", LEFT_ARM_CMD_TOPIC), ("right", RIGHT_ARM_CMD_TOPIC)])
        d = ARM_LIFT_STEP * ARM_LIFT_SIGN
        if not up:
            d = -d
        targets = {}
        for name, topic in sides:
            cur = self._arm_joints(name)
            if cur is None:
                log("缺少 %s 关节状态，拒绝手臂抬放" % name)
                return False
            tgt = list(cur)
            lo, hi = ARM_JOINT_LIMITS.get(joint_index + 1, (-3.0, 3.0))
            tgt[joint_index] = max(lo, min(hi, cur[joint_index] + d))
            targets[topic] = tgt
        if not targets:
            return False
        self._arm_march(targets, "手臂%s（%s）" % ("抬起" if up else "放下", side))
        log("手臂%s %.2frad（%s）" % ("抬起" if up else "放下", d, side))
        return True

    # ── 夹爪 / 灵巧手 ───────────────────────────────────────
    def gripper_action(self, opening, side="both"):
        """夹爪张开/闭合。

        夹爪是**手臂控制器的第 8 个关节**（openarmx_*_finger_joint1，prismatic 0~0.044m），
        不是独立的灵巧手话题。必须连 7 个臂关节一起发满 8 个值，否则控制器丢弃整条消息。
        """
        if self.vr_locked():
            log("VR 遥操作正在控制手臂，拒绝语音夹爪动作")
            return False
        sides = {"left": [("left", LEFT_ARM_CMD_TOPIC)],
                 "right": [("right", RIGHT_ARM_CMD_TOPIC)]}.get(
            side, [("left", LEFT_ARM_CMD_TOPIC), ("right", RIGHT_ARM_CMD_TOPIC)])
        want = FINGER_OPEN if opening else FINGER_CLOSE
        targets = {}
        for name, topic in sides:
            cur = self._arm_joints(name)
            if cur is None:
                log("缺少 %s 关节状态，拒绝夹爪动作" % name)
                return False
            tgt = list(cur)
            tgt[ARM_FINGER_INDEX] = want
            targets[topic] = tgt
        if not targets:
            return False
        self._arm_march(targets, "夹爪%s（%s）" % ("张开" if opening else "闭合", side))
        log("夹爪%s %.3fm（%s）" % ("张开" if opening else "闭合", want, side))
        return True

    def move(self, vx=0.0, vy=0.0, wz=0.0, duration=None):
        """下发一段限幅、限时的速度。返回 (vx, vy, wz, duration)；被互锁拒绝返回 None。"""
        if self.vr_locked():
            log("VR 遥操作正在占用底盘，语音移动被拒绝")
            return None
        vx = max(-MAX_VX, min(MAX_VX, float(vx)))
        vy = max(-MAX_VY, min(MAX_VY, float(vy)))
        wz = max(-MAX_WZ, min(MAX_WZ, float(wz)))
        dur = MAX_DUR if duration is None else float(duration)
        dur = max(0.1, min(MAX_DUR, dur))
        with self._lock:
            self._vx, self._vy, self._wz = vx, vy, wz
            self._deadline = time.monotonic() + dur
        log("运动 vx=%.2f vy=%.2f wz=%.2f %.1fs" % (vx, vy, wz, dur))
        return vx, vy, wz, dur

    def stop(self):
        with self._lock:
            self._vx = self._vy = self._wz = 0.0
            self._deadline = 0.0

    def moving(self):
        with self._lock:
            return time.monotonic() <= self._deadline and (
                self._vx or self._vy or self._wz)


# 语音 action → (vx, vy, wz, duration) 映射。速度留有余量，靠 MAX_* 再兜一次。
# step ≈ vx * duration：0.12 m/s × 1.2 s ≈ 14 cm 一步，适合近身微调。
ACTION_MOTION = {
    "move_forward":  (MAX_VX, 0.0, 0.0, 1.2),
    "move_backward": (-MAX_VX, 0.0, 0.0, 1.2),
    "move_left":     (0.0, MAX_VY, 0.0, 1.2),
    "move_right":    (0.0, -MAX_VY, 0.0, 1.2),
    "turn_left":     (0.0, 0.0, MAX_WZ, 1.0),
    "turn_right":    (0.0, 0.0, -MAX_WZ, 1.0),
    "move_stop":     (0.0, 0.0, 0.0, 0.0),
    # 走远一点：时长翻倍（仍受限 MAX_DUR）
    "move_forward_far":  (MAX_VX, 0.0, 0.0, 1.5),
    "move_backward_far": (-MAX_VX, 0.0, 0.0, 1.5),
}

# 非底盘动作（头部/手臂/夹爪）走 /joint_states 增量控制
ACTION_HEAD = {"head_nod", "head_shake", "head_home"}
ACTION_ARM = {"arm_home", "arm_home_left", "arm_home_right",
              "arm_up", "arm_down", "arm_up_left", "arm_down_left",
              "arm_up_right", "arm_down_right"}
ACTION_GRIPPER = {"gripper_open", "gripper_close",
                  "gripper_open_left", "gripper_close_left",
                  "gripper_open_right", "gripper_close_right"}

ROBOT_ACTIONS = set(ACTION_MOTION) | ACTION_HEAD | ACTION_ARM | ACTION_GRIPPER


def execute_action(bridge, action):
    """执行语音动作；不是可执行的机器人动作返回 False。

    返回 True 表示「这条动作由本桥处理了」，False 表示该交给 GUI 指令文件链路。
    """
    if bridge is None or not bridge.ok or action not in ROBOT_ACTIONS:
        return False

    if action in ACTION_MOTION:
        vx, vy, wz, dur = ACTION_MOTION[action]
        if action == "move_stop" or (vx == vy == wz == 0.0):
            bridge.stop()
            log("已停止底盘")
            return True
        # 互锁：VR 在控底盘时拒绝语音移动
        return bridge.move(vx, vy, wz, dur) is not None

    if action in ACTION_HEAD:
        return bridge.head_action(action)

    if action in ACTION_ARM:
        side = ("left" if action.endswith("_left")
                else "right" if action.endswith("_right") else "both")
        if action.startswith("arm_up"):
            return bridge.arm_lift(True, side)
        if action.startswith("arm_down"):
            return bridge.arm_lift(False, side)
        return bridge.arm_home(side)

    if action in ACTION_GRIPPER:
        opening = action.startswith("gripper_open")
        side = ("left" if action.endswith("_left")
                else "right" if action.endswith("_right") else "both")
        return bridge.gripper_action(opening, side)

    return False


if __name__ == "__main__":
    # 命令行入口：供 Pipecat（Python 3.11，无法 import rclpy）通过子进程调用。
    #   --list                     列出可用动作
    #   --action <name>            执行一个预定义动作
    #   --motion <key> [--speed]   回放动作库里的示教动作
    #   --status                   返回 ROS 就绪状态与关节位置
    import argparse
    import json
    import sys

    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--action", default="")
    ap.add_argument("--motion", default="")
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()

    if args.list:
        print(json.dumps(sorted(ROBOT_ACTIONS), ensure_ascii=False))
        sys.exit(0)

    bridge = RosMoveBridge()
    if not bridge.start(timeout=8):
        print(json.dumps({"ok": False, "reason": "ros_not_ready"}, ensure_ascii=False))
        sys.exit(2)
    try:
        if args.status:
            pos = {n: bridge.joint(n) for n in
                   ("openarmx_head_yaw_joint", "openarmx_left_joint2",
                    "openarmx_right_joint2")}
            # ok 只表示 ROS 桥起来了；ready 才表示整机控制已启动（有关节状态）。
            # 之前只看 ok，导致整机没开时也照样「好」然后动作被拒。
            ready = all(v is not None for v in pos.values())
            print(json.dumps({"ok": True, "ready": ready,
                              "vr_locked": bridge.vr_locked(),
                              "joints": pos}, ensure_ascii=False))
            sys.exit(0)

        if args.motion:
            import motion_lib
            ok = motion_lib.play_motion(bridge, args.motion, speed=args.speed)
            print(json.dumps({"ok": bool(ok), "motion": args.motion}, ensure_ascii=False))
            sys.exit(0 if ok else 3)

        if args.action:
            ok = execute_action(bridge, args.action)
            if not ok:
                print(json.dumps({"ok": False, "reason": "rejected_or_vr_locked",
                                  "action": args.action}, ensure_ascii=False))
                sys.exit(4)
            # 动作是后台线程逐步逼近的，等它走完再退出，避免子进程提前结束
            time.sleep(2.5)
            print(json.dumps({"ok": True, "action": args.action}, ensure_ascii=False))
            sys.exit(0)

        ap.print_help()
    finally:
        bridge.stop()
        bridge.close()
