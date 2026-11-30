#!/usr/bin/env python3
"""动作库：保存/读取/回放示教录制的动作。

存储布局：
    ~/respeaker_fw/motions/
      index.json        # {"wave": {"name":"挥手","file":"wave.json","phrases":[...],...}}
      wave.json         # {"name","arm","duration","keyframes":[{"t","joints":[7],"gripper"}]}

回放 = 按时间在关键帧之间线性插值，50Hz 下发到对应手臂的
/left|right_forward_position_controller/commands（8 个值：7 关节 + 夹爪）。
"""
import json
import os
import time

MOTIONS_DIR = os.path.expanduser("~/respeaker_fw/motions")
INDEX_FILE = os.path.join(MOTIONS_DIR, "index.json")
ARM_JOINTS = 7
PLAY_HZ = 50.0


def ensure_dir():
    os.makedirs(MOTIONS_DIR, exist_ok=True)


def load_index():
    ensure_dir()
    try:
        with open(INDEX_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            return d
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001
        pass
    return {}


def save_index(idx):
    ensure_dir()
    tmp = INDEX_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=1)
    os.replace(tmp, INDEX_FILE)


def list_motions():
    """返回 [(key, 显示名, 触发词, 时长), ...]"""
    idx = load_index()
    out = []
    for key, meta in idx.items():
        out.append((key, meta.get("name", key), meta.get("phrases", []),
                    meta.get("duration", 0.0)))
    return out


def _safe_key(name):
    """把用户输入的名称转成安全文件名。"""
    keep = []
    for ch in name:
        if ch.isalnum() or ch in "-_":
            keep.append(ch)
        else:
            keep.append("_")
    key = "".join(keep).strip("_")
    return key or "motion"


def save_motion(name, payload, phrases=None, arm=None, overwrite=False):
    """把录制结果存成动作库条目。payload 是 daemon 给的 {duration, raw_frames, keyframes}。

    返回 (key, path)。name 重复且 overwrite=False 时抛 ValueError。
    """
    ensure_dir()
    idx = load_index()
    key = _safe_key(name)
    # 同名则加后缀
    base, n = key, 2
    while key in idx and not overwrite:
        key = "%s_%d" % (base, n)
        n += 1
        if n > 99:
            raise ValueError("同名动作太多")

    # 选活动幅度大的那条手臂
    kfs = payload["keyframes"]
    if arm not in ("left", "right"):
        spans = {}
        for side in ("left", "right"):
            vals = [k[side]["joints"] for k in kfs if side in k]
            if vals:
                spans[side] = sum(max(v[i] for v in vals) - min(v[i] for v in vals)
                                  for i in range(ARM_JOINTS))
        arm = max(spans, key=spans.get) if spans else "left"

    frames = []
    for k in kfs:
        if arm not in k:
            continue
        frames.append({"t": round(k["t"], 4),
                       "joints": k[arm]["joints"],
                       "gripper": k[arm]["gripper"]})
    if not frames:
        raise ValueError("这条手臂没有录到数据")

    data = {
        "name": name,
        "arm": arm,
        "duration": round(frames[-1]["t"], 3),
        "phrases": phrases or [name],
        "keyframes": frames,
    }
    path = os.path.join(MOTIONS_DIR, key + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)

    idx[key] = {"name": name, "file": key + ".json", "arm": arm,
                "duration": data["duration"], "phrases": data["phrases"]}
    save_index(idx)
    return key, path


def load_motion(key):
    idx = load_index()
    meta = idx.get(key)
    if not meta:
        return None
    path = os.path.join(MOTIONS_DIR, meta["file"])
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def match_phrase(text):
    """按触发词匹配动作 key（最长命中优先）。"""
    if not text:
        return None
    best, best_len = None, 0
    for key, meta in load_index().items():
        for p in meta.get("phrases", []) or []:
            if p and len(p) > best_len and p in text:
                best, best_len = key, len(p)
    return best


def _interp(kfs, t):
    """在关键帧序列里按时间 t 线性插值，返回 (joints, gripper)。"""
    if t <= kfs[0]["t"]:
        return kfs[0]["joints"], kfs[0]["gripper"]
    if t >= kfs[-1]["t"]:
        return kfs[-1]["joints"], kfs[-1]["gripper"]
    lo, hi = 0, len(kfs) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if kfs[mid]["t"] <= t:
            lo = mid
        else:
            hi = mid
    a, b = kfs[lo], kfs[hi]
    span = b["t"] - a["t"]
    w = 0.0 if span <= 1e-9 else (t - a["t"]) / span
    joints = [a["joints"][i] + (b["joints"][i] - a["joints"][i]) * w
              for i in range(ARM_JOINTS)]
    grip = a["gripper"] + (b["gripper"] - a["gripper"]) * w
    return joints, grip


def trim_static(kfs, eps=0.02, pad=0.3):
    """裁掉首尾的静止段，只保留真正在动的那部分（前后各留 pad 秒余量）。

    录制时点「开始」到真正动手之间常有几秒空档，点「结束」前也可能停一会儿。
    不裁的话回放会先干等、后干等，0.5 倍速下尤其明显。
    """
    if len(kfs) < 3:
        return kfs
    base = kfs[0]["joints"]
    first = last = None
    for i, k in enumerate(kfs):
        dev = max(abs(a - b) for a, b in zip(k["joints"], base))
        if dev > eps:
            if first is None:
                first = i
            last = i
    if first is None:
        return kfs          # 全程没动，原样返回
    t0 = max(0.0, kfs[first]["t"] - pad)
    t1 = kfs[last]["t"] + pad
    out = [k for k in kfs if t0 <= k["t"] <= t1]
    if not out:
        return kfs
    base_t = out[0]["t"]
    for k in out:
        k["t"] = round(k["t"] - base_t, 4)
    return out


def play_motion(bridge, key, speed=1.0, stop_event=None, on_progress=None,
                trim=True):
    """在 bridge 上回放动作（默认裁掉首尾静止段）。返回 True 播完，False 中断/失败。"""
    motion = load_motion(key)
    if not motion:
        return False
    arm = motion.get("arm", "left")
    kfs = motion["keyframes"]
    if not kfs:
        return False
    if trim:
        kfs = trim_static(kfs)
    duration = kfs[-1]["t"]
    t0 = time.time()
    period = 1.0 / PLAY_HZ
    while True:
        if stop_event is not None and stop_event.is_set():
            return False
        t = (time.time() - t0) * max(0.1, speed)
        done = t >= duration
        joints, grip = _interp(kfs, min(t, duration))
        if not bridge.send_arm(arm, joints, grip):
            return False
        if on_progress:
            on_progress(t, duration)
        if done:
            return True
        time.sleep(period)
