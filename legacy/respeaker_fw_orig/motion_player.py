#!/usr/bin/env python3
"""独立回放示教动作（供 MRS 控制台的「回放」按钮调用，不依赖语音助手）。

用法：
    python3 motion_player.py --name 抬起左臂 --speed 0.5
"""
import argparse
import os
import signal
import sys

sys.path.insert(0, os.path.expanduser("~/respeaker_fw"))


def _on_term(signum, frame):
    """收到 SIGTERM 转成 KeyboardInterrupt，保证 finally 里能把速度归零。"""
    raise KeyboardInterrupt


signal.signal(signal.SIGTERM, _on_term)
signal.signal(signal.SIGINT, _on_term)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True, help="动作 key（motions/index.json 里的键）")
    ap.add_argument("--speed", type=float, default=1.0, help="回放速度倍率")
    ap.add_argument("--no-trim", action="store_true", help="不裁剪首尾静止段")
    args = ap.parse_args()

    import motion_lib
    import voice_ros

    motion = motion_lib.load_motion(args.name)
    if not motion:
        print("ERROR 动作库里找不到 %s" % args.name, flush=True)
        return 2

    bridge = voice_ros.RosMoveBridge()
    if not bridge.start(timeout=8):
        print("ERROR ROS 桥启动失败（检查 ROS 环境）", flush=True)
        return 3

    try:
        # 互锁检查：VR 遥操作（或其它节点）正在占用底盘/手臂时，回放会和它抢控制器
        import time as _t
        _t.sleep(0.8)          # 给 /cmd_vel 订阅一点时间收消息
        if bridge.vr_locked():
            print("ERROR VR 遥操作正在运行，回放被拒绝。"
                  "请先在控制台停止 VR 遥操作，再回放。", flush=True)
            return 5
        speed = max(0.25, min(3.0, args.speed))
        print("PLAYING %s %.2fx" % (motion.get("name", args.name), speed), flush=True)
        ok = motion_lib.play_motion(bridge, args.name, speed=speed,
                                    trim=not args.no_trim)
        if not ok and bridge.vr_locked():
            print("ERROR 回放中途被 VR 互锁打断", flush=True)
        print("PLAYED" if ok else "FAILED", flush=True)
        return 0 if ok else 4
    finally:
        try:
            bridge.stop()
            bridge.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main())
