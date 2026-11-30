#!/usr/bin/env python3
"""常驻轨迹录制器：由 MRS 控制台的「开始/结束录制」按钮通过 stdin 控制。

协议（每行一条）：
  start       开始录制（清空缓冲）
  stop        结束录制，保存到临时文件并打印 SAVED <路径> <帧数> <时长>
  quit        退出

只用 stdout 打印状态；GUI 读 SAVED 行拿路径。
"""
import json
import sys
import threading
import time

import rclpy
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import JointState

ARMS = {"left": "openarmx_left", "right": "openarmx_right"}
ARM_JOINTS = 7
TMP_OUT = "/tmp/motion_rec_tmp.json"


class Daemon:
    def __init__(self):
        self.lock = threading.Lock()
        self.samples = []
        self.recording = False
        self.t_start = None

    def callback(self, msg):
        with self.lock:
            if not self.recording:
                return
            now = time.time()
            if self.t_start is None:
                self.t_start = now
            d = dict(zip(msg.name, msg.position))
            row = {"t": round(now - self.t_start, 4)}
            got = False
            for side, prefix in ARMS.items():
                joints, ok = [], True
                for i in range(1, ARM_JOINTS + 1):
                    v = d.get("%s_joint%d" % (prefix, i))
                    if v is None:
                        ok = False
                        break
                    joints.append(round(v, 5))
                if ok:
                    row[side] = {"joints": joints,
                                 "gripper": round(d.get("%s_finger_joint1" % prefix) or 0.0, 5)}
                    got = True
            if got:
                self.samples.append(row)

    def start(self):
        with self.lock:
            self.samples = []
            self.t_start = None
            self.recording = True

    def stop(self):
        with self.lock:
            self.recording = False
            samples = list(self.samples)
        if not samples:
            return None
        payload = {
            "duration": samples[-1]["t"],
            "raw_frames": len(samples),
            "keyframes": samples,
        }
        with open(TMP_OUT, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        return payload


def main():
    rclpy.init()
    node = rclpy.create_node("motion_recorder_daemon")
    d = Daemon()
    node.create_subscription(JointState, "/joint_states", d.callback,
                             qos_profile_sensor_data)
    spin = threading.Thread(target=rclpy.spin, args=(node,), daemon=True)
    spin.start()
    print("READY", flush=True)

    for line in sys.stdin:
        cmd = line.strip().lower()
        if cmd == "start":
            d.start()
            print("RECORDING", flush=True)
        elif cmd == "stop":
            p = d.stop()
            if p is None:
                print("EMPTY", flush=True)
            else:
                print("SAVED %s %d %.2f" % (TMP_OUT, p["raw_frames"], p["duration"]),
                      flush=True)
        elif cmd in ("quit", "exit"):
            break
    try:
        rclpy.shutdown()
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    main()
