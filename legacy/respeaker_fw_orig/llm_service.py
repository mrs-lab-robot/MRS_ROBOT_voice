#!/usr/bin/env python3
"""MRS 语音助手 - 本地大模型服务（Qwen2.5-7B-Instruct，4bit 量化 + 按需加载）

设计目标：平时不占显存。
  - 启动时不加载模型，只开 HTTP 服务（显存 0）
  - 收到 /warmup 或 /chat 时才加载（4bit 约 6GB / 12 秒）
  - 空闲 IDLE_UNLOAD 秒后自动卸载，释放显存
  - 语音助手在唤醒瞬间调用 /warmup，用「我在」+ 5 秒录音的时间完成加载，用户无感

接口（127.0.0.1:8765）：
  POST /chat   {"text": "..."}  -> {"reply": "...", "action": "..."}
  POST /warmup                  -> {"ok": true, "loading": true}（后台预热，立即返回）
  POST /unload                  -> 立即卸载模型
  POST /reset                   -> 清空对话历史
  GET  /health                  -> {"ok": true, "loaded": false/true, "model": "..."}
"""
import json, os, re, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 本机 conda 环境里的 flash_attn 与 torch ABI 不匹配
# （flash_attn_2_cuda...so: undefined symbol ...c10_cuda_check_implementation），
# 而 transformers 在 import qwen2 时就会探测它，探测失败会连带整个模型导入报错。
# 这里在 import transformers 之前把 flash_attn 屏蔽掉，让它走 torch 自带的 SDPA。
# 纯 Python 层拦截，不改动环境、可随时通过 MRS_LLM_BLOCK_FLASH_ATTN=0 关闭。
if os.environ.get("MRS_LLM_BLOCK_FLASH_ATTN", "1") != "0":
    for _m in ("flash_attn", "flash_attn_2_cuda", "flash_attn.bert_padding"):
        sys.modules.setdefault(_m, None)

_MODEL_BASE = "/home/1024201092WYH/openflex_all/openflex_models/Qwen2.5-7B-Instruct"
# 优先用预量化目录（加载 3s vs 14s）；不存在则回退原始 fp16 权重
_PREQUANT = _MODEL_BASE + "-4bit"
MODEL_PATH = os.environ.get(
    "MRS_LLM_MODEL",
    _PREQUANT if os.path.isdir(_PREQUANT) else _MODEL_BASE)
HOST, PORT = "127.0.0.1", 8765
MAX_HISTORY_TURNS = 6
IDLE_UNLOAD = int(os.environ.get("MRS_LLM_IDLE_UNLOAD", "180"))   # 空闲多久卸载（秒）
LOAD_4BIT = os.environ.get("MRS_LLM_4BIT", "1") != "0"

ACTIONS = {
    # 整机 / CAN / VR
    "none", "enable_can", "disable_can", "bringup_start", "bringup_stop",
    "vr_start", "vr_stop", "status",
    # 底盘移动（语音直接发 /cmd_vel，助手侧还有限速/限时/VR互锁兜底）
    "move_forward", "move_backward", "move_left", "move_right",
    "turn_left", "turn_right", "move_stop",
    "move_forward_far", "move_backward_far",
    # 头部 / 手臂 / 夹爪（基于 /joint_states 的增量控制）
    "head_nod", "head_shake", "head_home",
    "arm_home", "arm_home_left", "arm_home_right",
    "arm_up", "arm_down", "arm_up_left", "arm_down_left",
    "arm_up_right", "arm_down_right",
    "gripper_open", "gripper_close",
    "gripper_open_left", "gripper_close_left",
    "gripper_open_right", "gripper_close_right",
    # 麦克风阵列灯
    "led_off", "led_breath", "led_rainbow", "led_single", "led_doa", "led_ring",
    "led_bright", "led_dim",
    # 传感启动页
    "camera_start", "camera_stop", "lidar_start", "lidar_stop",
    "tactile_start", "tactile_stop", "video_start", "video_stop",
    "locate_start", "locate_stop",
    # 数据采集页
    "collect_start", "collect_stop", "shutdown_all",
    # 模型推理页
    "infer_start", "infer_pause", "infer_resume", "infer_stop", "infer_takeover",
    # 模型训练页
    "train_start", "train_stop", "train_env",
}

SYSTEM = """你是「小助手」，MRS 机器人控制台的中文语音助手，声音温柔体贴。
用户用口语和你对话，你的回答会被语音合成朗读出来，因此：
1. 回答要简短、口语化，不超过 50 个字；不要使用 markdown、列表、表情符号或括号补充。
2. 如果用户表达了控制机器人的意图，在 action 字段给出指令；否则 action 为 "none"。
3. 不要编造你看不到的信息（比如具体电量、温度数值），可以引导用户去控制台查看。

可用 action：
【整机/CAN/VR】enable_can 启用CAN / disable_can 禁用CAN / bringup_start 启动整机 /
  bringup_stop 停止整机 / vr_start 启动VR / vr_stop 停止VR / status 检查状态
【底盘移动】move_forward 前进 / move_backward 后退 / move_left 向左平移 /
  move_right 向右平移 / turn_left 左转 / turn_right 右转 / move_stop 立即停下 /
  move_forward_far 往前多走一点 / move_backward_far 往后退多一点
  （只有用户明确要求"往前走/后退/左转/右转/停下"时才用；底盘每个动作只持续 1~1.5 秒，
  不需要问用户走多远。用户说"停下/别动/不要动"一律给 move_stop）
【头部】head_nod 点头（同意）/ head_shake 摇头（不同意）/ head_home 头部回正
【手臂】arm_home 双臂回到初始位置 / arm_home_left 左臂归位 / arm_home_right 右臂归位 /
  arm_up 手臂抬起一点 / arm_down 手臂放低一点 /
  arm_up_left 左臂抬起 / arm_down_left 左臂放低 /
  arm_up_right 右臂抬起 / arm_down_right 右臂放低
【夹爪】gripper_open 双手张开 / gripper_close 双手闭合 /
  gripper_open_left 左手张开 / gripper_close_left 左手闭合 /
  gripper_open_right 右手张开 / gripper_close_right 右手闭合
【灯效】led_off 关灯 / led_breath 呼吸 / led_rainbow 彩虹 / led_single 单色 /
  led_doa 跟随说话方向 / led_ring 环形 / led_bright 调亮 / led_dim 调暗
【传感器】camera_start 启动相机 / camera_stop 停止相机 / lidar_start 启动雷达 /
  lidar_stop 停止雷达 / tactile_start 启动触觉 / tactile_stop 停止触觉 /
  video_start 启动图传 / video_stop 停止图传 / locate_start 启动定位 / locate_stop 停止定位
【数据采集】collect_start 开始采集 / collect_stop 停止采集 / shutdown_all 全部关闭
【模型推理】infer_start 开始推理 / infer_pause 暂停推理 / infer_resume 继续推理 /
  infer_stop 停止推理 / infer_takeover 遥操作接管
【模型训练】train_start 开始训练 / train_stop 停止训练 / train_env 检查训练环境
none         无控制意图

必须严格只输出一个 JSON 对象，形如 {"reply":"...","action":"..."}，不要输出任何 JSON 之外的文字。

重要：只有当 action 为 "none" 时，才可以在 reply 里说做不到。
如果 action 有具体值，reply 必须是表示"已经执行/马上执行"的肯定答复，不能自相矛盾。

示例：
用户：你好
{"reply":"你好呀，我在呢。","action":"none"}

用户：帮我启动整机控制
{"reply":"好，这就启动整机控制。","action":"bringup_start"}

用户：把灯换成彩虹色
{"reply":"好的，灯换成彩虹色啦。","action":"led_rainbow"}

用户：抬一下左边胳膊
{"reply":"好的，左臂抬起来。","action":"arm_up_left"}

用户：手松开
{"reply":"好的，双手张开了。","action":"gripper_open"}

用户：往前挪一点
{"reply":"好的，往前走了。","action":"move_forward"}

用户：点个头
{"reply":"好的。","action":"head_nod"}

用户：把爪子合上
{"reply":"好的，双手闭合了。","action":"gripper_close"}"""

# 规则兜底：模型没给出 action 时，用关键词再匹配一次（保证控制指令可靠）
RULE_ACTIONS = [
    # 全局（最先判断）
    (r"(全部|所有).*(关闭|停止|关掉|关机)", "shutdown_all"),
    (r"检查.*状态|设备.*状态|状态.*检查|看看.*状态", "status"),
    (r"启动.*整机|整机.*启动|开始.*整机", "bringup_start"),
    (r"停止.*整机|关闭.*整机|整机.*停止|整机.*关闭", "bringup_stop"),
    (r"启用.*(can|总线)|打开.*(can|总线)", "enable_can"),
    (r"禁用.*(can|总线)|关闭.*(can|总线)", "disable_can"),
    (r"(启动|打开|开).*vr|vr.*(启动|打开)", "vr_start"),
    (r"(停止|关闭|关).*vr|vr.*(停止|关闭)", "vr_stop"),
    # 底盘移动（"停下/别动"优先，避免被后面的规则抢走）
    (r"别动|不要动|停下|先停|停一下|停住", "move_stop"),
    # "多走/走远"要在普通前进之前判断，否则会被 move_forward 抢走
    (r"(往前|向前).{0,4}(多|远|再).{0,4}(走|移|挪)", "move_forward_far"),
    (r"(往后|向后|后退).{0,4}(多|远|再).{0,4}(走|移|挪)", "move_backward_far"),
    (r"往前走|向前走|前进|往前|向前", "move_forward"),
    (r"往后退|向后退|后退|倒退|往后|向后", "move_backward"),
    (r"左转|向左转|往左转|左拐", "turn_left"),
    (r"右转|向右转|往右转|右拐", "turn_right"),
    (r"左移|向左移|往左移|左边挪", "move_left"),
    (r"右移|向右移|往右移|右边挪", "move_right"),
    # 头部
    (r"点(个|一下)?头|点头|同意|收到吗", "head_nod"),
    (r"摇(个|一下)?头|摇头|不同意|不行吗", "head_shake"),
    (r"头.*(回正|转回来|归位)|回正头", "head_home"),
    # 手臂抬/放（必须放在夹爪之前：手臂/胳膊里也有「手」字）
    # 两种语序都要覆盖：「抬起左臂」和「左臂抬起」
    (r"左臂.*(抬起|抬一下|抬高|举高|抬起来)", "arm_up_left"),
    (r"(抬起|抬一下|抬高|举高).*左臂", "arm_up_left"),
    (r"左臂.*(放下|放低|降低|降下来)", "arm_down_left"),
    (r"(放下|放低|降低|降下来).*左臂", "arm_down_left"),
    (r"右臂.*(抬起|抬一下|抬高|举高|抬起来)", "arm_up_right"),
    (r"(抬起|抬一下|抬高|举高).*右臂", "arm_up_right"),
    (r"右臂.*(放下|放低|降低|降下来)", "arm_down_right"),
    (r"(放下|放低|降低|降下来).*右臂", "arm_down_right"),
    (r"(手臂|双臂|胳膊|左上肢|右上肢).*(抬起|抬一下|抬高|举高|抬起来)", "arm_up"),
    (r"(抬起|抬一下|抬高|举高).*(手臂|双臂|胳膊)", "arm_up"),
    (r"(手臂|双臂|胳膊|左上肢|右上肢).*(放下|放低|降低|降下来)", "arm_down"),
    (r"(放下|放低|降低|降下来).*(手臂|双臂|胳膊)", "arm_down"),
    (r"左臂.*(归位|回零|复位|收起来)", "arm_home_left"),
    (r"右臂.*(归位|回零|复位|收起来)", "arm_home_right"),
    (r"(手臂|双臂|胳膊).*(归位|回零|复位|收起来)", "arm_home"),
    # 夹爪（放在手臂之后，锚点覆盖「夹爪/爪子/手爪/假爪」等口语和误识别写法）
    (r"左(手|爪|边).*(张开|打开|松开|撑开|开开)", "gripper_open_left"),
    (r"左(手|爪|边).*(闭合|关闭|合上|收拢|握紧|抓住|关上|夹紧)", "gripper_close_left"),
    (r"右(手|爪|边).*(张开|打开|松开|撑开|开开)", "gripper_open_right"),
    (r"右(手|爪|边).*(闭合|关闭|合上|收拢|握紧|抓住|关上|夹紧)", "gripper_close_right"),
    (r"(夹爪|爪子|手爪|夹子|机械手|假爪|加爪|双爪|手).*(关|闭合|合上|收拢|握紧|夹紧)",
     "gripper_close"),
    (r"(夹爪|爪子|手爪|夹子|机械手|假爪|加爪|双爪|手).*(开|张开|打开|松开|撑开)",
     "gripper_open"),
    (r"(关|关闭|闭合|握紧|合上|夹紧).*(夹爪|爪子|手爪|夹子|机械手|假爪|加爪|双爪|手)",
     "gripper_close"),
    (r"(开|打开|张开|松开|撑开).*(夹爪|爪子|手爪|夹子|机械手|假爪|加爪|双爪|手)",
     "gripper_open"),
    (r"(双手|两只手|两手).*(张开|打开|松开|撑开)", "gripper_open"),
    (r"(张开|打开|松开|撑开).*(双手|两只手|两手|巴掌)", "gripper_open"),
    (r"(双手|两只手|两手).*(闭合|握紧|抓住|合上|收拢)", "gripper_close"),
    (r"(握紧|闭合|合上|收拢|抓住).*(双手|两只手|两手)", "gripper_close"),
    (r"左臂.*(归位|回零|复位|收起来)", "arm_home_left"),
    (r"右臂.*(归位|回零|复位|收起来)", "arm_home_right"),
    (r"(手臂|双臂|胳膊).*(归位|回零|复位|收起来)", "arm_home"),
    # 灯效
    (r"彩虹", "led_rainbow"),
    (r"呼吸", "led_breath"),
    (r"(灯|灯环).*(跟随|指向|对.*方向)|doa", "led_doa"),
    (r"环形", "led_ring"),
    (r"关灯|灯.*关掉|灯.*关闭|把灯关", "led_off"),
    (r"调亮|亮一点|更亮", "led_bright"),
    (r"调暗|暗一点|更暗", "led_dim"),
    (r"单色|常亮", "led_single"),
    # 推理（比"训练"更具体，放前面）
    (r"暂停.*推理", "infer_pause"),
    (r"(继续|恢复).*推理", "infer_resume"),
    (r"(停止|结束|关闭|关).*推理", "infer_stop"),
    (r"(开始|启动).*推理", "infer_start"),
    (r"(接管|人工接管)", "infer_takeover"),
    # 训练
    (r"(检查|查看).*(训练)?环境", "train_env"),
    (r"(停止|结束|中断|停).*训练", "train_stop"),
    (r"(开始|启动).*训练", "train_start"),
    # 采集
    (r"(停止|结束|关闭|停).*采集", "collect_stop"),
    (r"(开始|启动).*采集", "collect_start"),
]

# 设备类：支持「启动相机」「把雷达关掉」「相机开一下」等双向说法
DEVICE_ACTIONS = [
    (r"相机|摄像头", "camera_start", "camera_stop"),
    (r"雷达|激光", "lidar_start", "lidar_stop"),
    (r"触觉", "tactile_start", "tactile_stop"),
    (r"图传|视频流", "video_start", "video_stop"),
    (r"定位|建图|slam", "locate_start", "locate_stop"),
]
STOP_RE = r"关闭|关掉|关|停止|停|结束|断开"
START_RE = r"启动|打开|开启|开|开始|连接"


def rule_action(text):
    t = text.lower()
    for pat, act in RULE_ACTIONS:
        if re.search(pat, t, re.I):
            return act
    for name_pat, start_act, stop_act in DEVICE_ACTIONS:
        if re.search(name_pat, t, re.I):
            if re.search(STOP_RE, t):
                return stop_act
            if re.search(START_RE, t):
                return start_act
    return "none"


# ── ASR 近音纠错 ────────────────────────────────────────────
# 实际语音日志里高频出现的听错（左边是 ASR 输出，右边是用户真正说的）。
# 规则匹配和喂给大模型之前都先过一遍，能救回相当一部分指令。
ASR_FIXES = [
    (r"抬启|台起|抬其|太起", "抬起"),
    # "夹爪"是低频词，SenseVoice 几乎必错（实测连清晰音频都认成"家长/家掌"），
    # 把已知变体全列上。这个词在这一行里几乎不可能是别的意思，改写风险很低。
    (r"夹爪|假爪|加爪|家装|家口|家抓|甲爪|夹找|假找|家长|家掌|夹掌|家帐", "夹爪"),
    (r"洗胳膊|细胳膊|西胳膊", "抬胳膊"),
    (r"其用|起用", "启用"),
    (r"住首|驻守", "住手"),
    (r"挺直|听止|亭止", "停止"),
    (r"必紧|壁紧|毕紧", "闭紧"),
    (r"必合|壁合", "闭合"),
    (r"底牌|底盘儿", "底盘"),
]


def fix_asr(text):
    """把常见的近音误识别纠正成用户真正说的词。"""
    if not text:
        return text
    out = text
    for pat, rep in ASR_FIXES:
        out = re.sub(pat, rep, out)
    return out


# ── 热词表 ──────────────────────────────────────────────────
# 每个动作对应一组「用户可能怎么说」。匹配时取最长命中，所以「关闭夹爪」不会被
# 「夹爪」抢走。改这个文件（~/respeaker_fw/hotwords.json）就能加新说法，不用改代码。
HOTWORDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hotwords.json")

DEFAULT_HOTWORDS = {
    "head_nod":     ["点头", "点个头", "点一下头", "同意吗"],
    "head_shake":   ["摇头", "摇个头", "摇一下头", "不同意"],
    "head_home":    ["头部回正", "头回正", "头转回来", "头归位"],

    "arm_up":       ["抬起手臂", "手臂抬起", "抬一下手臂", "手臂抬高", "抬起胳膊", "抬高胳膊"],
    "arm_down":     ["放下手臂", "手臂放下", "放低手臂", "手臂放低", "放下胳膊"],
    "arm_up_left":  ["抬起左臂", "左臂抬起", "抬一下左臂", "左臂抬高", "抬起左边手臂"],
    "arm_down_left": ["放下左臂", "左臂放下", "放低左臂", "左臂放低"],
    "arm_up_right": ["抬起右臂", "右臂抬起", "抬一下右臂", "右臂抬高", "抬起右边手臂"],
    "arm_down_right": ["放下右臂", "右臂放下", "放低右臂", "右臂放低"],
    "arm_home":     ["手臂归位", "双臂归位", "手臂回零", "手臂复位", "胳膊收起来"],
    "arm_home_left": ["左臂归位", "左臂回零", "左臂复位"],
    "arm_home_right": ["右臂归位", "右臂回零", "右臂复位"],

    "gripper_open":  ["张开夹爪", "打开夹爪", "松开夹爪", "手松开", "张开手", "把手打开",
                      "爪子打开", "把爪子打开", "双手张开", "双手打开", "打开手"],
    "gripper_close": ["闭合夹爪", "关上夹爪", "关闭夹爪", "握紧夹爪", "把爪子合上", "爪子合上",
                      "双手闭合", "合上手", "握紧手", "把手合上", "夹紧"],
    "gripper_open_left":  ["张开左手", "左手张开", "打开左夹爪", "左边夹爪打开"],
    "gripper_close_left": ["闭合左手", "左手闭合", "关上左夹爪", "左边夹爪合上"],
    "gripper_open_right":  ["张开右手", "右手张开", "打开右夹爪", "右边夹爪打开"],
    "gripper_close_right": ["闭合右手", "右手闭合", "关上右夹爪", "右边夹爪合上"],

    "move_forward":  ["往前走", "向前走", "前进", "往前一点", "向前一点", "往前挪"],
    "move_backward": ["往后退", "向后退", "后退", "倒退", "往后一点"],
    "move_left":     ["向左移动", "往左移", "左边挪", "左平移"],
    "move_right":    ["向右移动", "往右移", "右边挪", "右平移"],
    "turn_left":     ["左转", "向左转", "往左转", "左拐"],
    "turn_right":    ["右转", "向右转", "往右转", "右拐"],
    "move_stop":     ["停下", "别动", "不要动", "停一下", "停住", "停"],

    "led_rainbow":   ["彩虹灯", "彩虹色", "换成彩虹"],
    "led_off":       ["关灯", "灯关掉", "把灯关"],
    "led_breath":    ["呼吸灯", "呼吸效果"],
    "led_doa":       ["跟随声音", "跟随说话方向", "跟着声音"],
    "led_ring":      ["环形灯", "环形"],
}


def load_hotwords():
    """读外部热词表；读不到就用内置默认。

    注意：这里在模块导入期执行，此时 log() 还没定义，所以直接用 print。
    """
    try:
        with open(HOTWORDS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data:
            print("[热词] 已加载 %s（%d 个动作）" % (HOTWORDS_FILE, len(data)), flush=True)
            return data
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        print("[热词] 读取失败，用内置默认: %s" % e, flush=True)
    return DEFAULT_HOTWORDS


HOTWORDS = load_hotwords()


# ── 示教动作库动态接入 ──────────────────────────────────────
# 控制台「开始/结束录制」录下来的动作存在 ~/respeaker_fw/motions/，
# 启动时把每个动作注册成一个 action（motion_<key>）和一组热词，
# 语音助手收到 motion_ 开头的动作就调 motion_lib 回放。
MOTIONS_INDEX_FILE = os.path.expanduser("~/respeaker_fw/motions/index.json")


def load_motion_actions():
    try:
        with open(MOTIONS_INDEX_FILE, encoding="utf-8") as f:
            idx = json.load(f)
        if isinstance(idx, dict):
            return {("motion_" + k): v for k, v in idx.items() if isinstance(v, dict)}
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        print("[动作库] 读取失败: %s" % e, flush=True)
    return {}


MOTION_ACTIONS = load_motion_actions()

if MOTION_ACTIONS:
    ACTIONS |= set(MOTION_ACTIONS)
    for _act, _meta in MOTION_ACTIONS.items():
        _ph = [p for p in (_meta.get("phrases") or []) if p]
        if _ph:
            HOTWORDS.setdefault(_act, []).extend(_ph)
    _lines = ["", "【示教动作】以下是用户自己示教录制的动作，说到对应说法就播放："]
    for _act, _meta in MOTION_ACTIONS.items():
        _lines.append("  %s 播放「%s」" % (_act, _meta.get("name", _act)))
    SYSTEM = SYSTEM + "\n".join(_lines) + "\n"
    print("[动作库] 已接入 %d 个示教动作: %s" % (
        len(MOTION_ACTIONS),
        "、".join(m.get("name", k) for k, m in MOTION_ACTIONS.items())), flush=True)


def match_hotword(text):
    """按热词表匹配动作，取最长命中的说法（避免「关闭夹爪」被「夹爪」抢走）。

    示教动作（motion_*）优先级更高：用户自己录的「抬起左臂」应该播放示教轨迹，
    而不是走预编程的 arm_up_left（那个只会小幅抬 0.2 rad）。
    """
    if not text:
        return None
    best_motion, best_motion_len = None, 0
    best_other, best_other_len = None, 0
    for action, phrases in HOTWORDS.items():
        for p in phrases:
            if not p or p not in text:
                continue
            if action.startswith("motion_"):
                if len(p) > best_motion_len:
                    best_motion, best_motion_len = action, len(p)
            else:
                if len(p) > best_other_len:
                    best_other, best_other_len = action, len(p)
    return best_motion or best_other


# 规则回复：命中就用固定答复（覆盖模型回答），保持演示效果稳定
RULE_REPLIES = [
    (r"天气|气温|下雨|晴天|阴天", "今天是晴天，阳光很好，适合出门呢。"),
]


def rule_reply(text):
    for pat, rep in RULE_REPLIES:
        if re.search(pat, text):
            return rep
    return None


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


# ── 动作库热加载 ────────────────────────────────────────────
_motion_mtime = 0.0


def reload_motions_if_changed():
    """每次请求前检查 motions/index.json 是否变化，变了就重新注册。

    这样在控制台录完新动作后，不用重启 LLM 服务，下一句话就能触发。
    """
    global _motion_mtime
    try:
        mtime = os.path.getmtime(MOTIONS_INDEX_FILE)
    except OSError:
        return
    if mtime <= _motion_mtime:
        return
    _motion_mtime = mtime
    new = load_motion_actions()
    for k in [k for k in HOTWORDS if k.startswith("motion_")]:
        del HOTWORDS[k]
    for a in [a for a in ACTIONS if a.startswith("motion_")]:
        ACTIONS.discard(a)
    for act, meta in new.items():
        ACTIONS.add(act)
        ph = [p for p in (meta.get("phrases") or []) if p]
        if ph:
            HOTWORDS[act] = ph
    log("动作库已热更新：%d 个示教动作（%s）" % (
        len(new), "、".join(m.get("name", k) for k, m in new.items()) or "无"))


_motion_mtime = 0.0
try:
    _motion_mtime = os.path.getmtime(MOTIONS_INDEX_FILE)
except OSError:
    pass


class Brain:
    """懒加载 + 空闲自动卸载的模型封装"""

    def __init__(self):
        self.model = None
        self.tok = None
        self.lock = threading.Lock()          # 保护模型加载/卸载
        self.gen_lock = threading.Lock()      # 保护生成（单请求串行）
        self.history = []
        self.last_used = 0.0
        self.load_seconds = 0.0
        threading.Thread(target=self._idle_watch, daemon=True).start()

    # ── 加载 / 卸载 ──────────────────────────────────────────
    def ensure_loaded(self):
        if self.model is not None:
            self.last_used = time.time()
            return
        with self.lock:
            if self.model is not None:
                return
            import torch
            from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
            t0 = time.time()
            log("加载 tokenizer…")
            self.tok = AutoTokenizer.from_pretrained(MODEL_PATH)
            # 已经是预量化权重就直接加载；否则现场量化
            cfg_file = os.path.join(MODEL_PATH, "config.json")
            prequant = False
            try:
                with open(cfg_file, encoding="utf-8") as f:
                    cfg = json.load(f)
                prequant = bool(cfg.get("quantization_config", {}).get("quant_method"))
            except Exception:
                pass
            kw = {}
            # 环境里装的 flash_attn 与本机 torch 版本不匹配（undefined symbol），
            # transformers 自动探测到它就会在 import qwen2 时崩掉。
            # 强制用 PyTorch 自带的 SDPA，绕开 flash_attn，速度差异在 7B/4bit 上很小。
            kw["attn_implementation"] = os.environ.get("MRS_LLM_ATTN", "sdpa")
            if prequant:
                log("加载预量化 4bit 模型（约 6GB 显存）…")
            elif LOAD_4BIT:
                kw["quantization_config"] = BitsAndBytesConfig(
                    load_in_4bit=True,
                    bnb_4bit_compute_dtype=torch.float16,
                    bnb_4bit_quant_type="nf4")
                log("加载模型（现场 4bit 量化，约 6GB 显存）…")
            else:
                kw["torch_dtype"] = torch.float16
                log("加载模型（fp16，约 15GB 显存）…")
            self.model = AutoModelForCausalLM.from_pretrained(
                MODEL_PATH, device_map="cuda:0", **kw)
            self.model.eval()
            self.load_seconds = time.time() - t0
            self.last_used = time.time()
            log("模型就绪 %.1fs，显存 %.2fGB" % (
                self.load_seconds, torch.cuda.memory_allocated() / 1e9))

    def unload(self, reason=""):
        with self.lock:
            if self.model is None:
                return False
            self.model = None
            self.tok = None
            self.history.clear()
            used = 0.0
            try:
                import gc, torch
                for _ in range(3):
                    gc.collect()
                torch.cuda.synchronize()
                torch.cuda.empty_cache()
                try:
                    torch.cuda.ipc_collect()
                except Exception:
                    pass
                torch.cuda.empty_cache()
                free, total = torch.cuda.mem_get_info()
                used = (total - free) / 1e9
            except Exception as e:
                log("清理显存出错: %s" % e)
            log("模型已卸载%s，残留显存 %.2fGB" % (
                ("（%s）" % reason) if reason else "", used))
            # bitsandbytes 4bit 的显存无法完全归还，残留超过 1GB 就重启自身进程彻底释放
            if used > 1.0:
                log("显存残留过多，重启服务进程以彻底释放…")
                try:
                    import sys as _sys
                    _sys.stdout.flush()
                    _sys.stderr.flush()
                    os.execv(_sys.executable, [_sys.executable] + _sys.argv)
                except Exception as e:
                    log("自动重启失败: %s（可手动 systemctl --user restart xvf3800-llm）" % e)
            return True

    def _idle_watch(self):
        while True:
            time.sleep(10)
            if self.model is not None and IDLE_UNLOAD > 0:
                if time.time() - self.last_used > IDLE_UNLOAD:
                    self.unload("空闲 %ds" % IDLE_UNLOAD)

    def warm(self):
        if self.model is not None:
            self.last_used = time.time()
            return
        if self.lock.locked():
            return
        threading.Thread(target=self.ensure_loaded, daemon=True).start()

    # ── 推理 ────────────────────────────────────────────────
    @staticmethod
    def parse(raw):
        s = raw.strip()
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.M).strip()
        m = re.search(r"\{.*\}", s, re.S)
        if m:
            try:
                d = json.loads(m.group(0))
                reply = str(d.get("reply", "")).strip()
                action = str(d.get("action", "none")).strip()
                if action not in ACTIONS:
                    action = "none"
                if reply:
                    return reply, action
            except Exception:
                pass
        # 兜底：模型把 action 写在 JSON 外面 / JSON 残缺时，单独抠 action 并清理 reply
        action = "none"
        ma = re.search(r'"action"\s*:\s*"([a-z_]+)"', s)
        if ma and ma.group(1) in ACTIONS:
            action = ma.group(1)
        reply = re.sub(r'\{?\s*"action"\s*:\s*"[a-z_]+"\s*\}?', "", s)
        reply = re.sub(r'\{?\s*"reply"\s*:\s*"', "", reply)
        reply = reply.strip(' "{},\n')
        return (reply[:120] or "我在"), action

    def chat(self, text):
        self.ensure_loaded()
        import torch
        # 先纠正 ASR 近音错字（「抬启左臂」→「抬起左臂」、「开假爪」→「开夹爪」），
        # 让大模型和关键词规则都拿到更接近用户原意的文本。
        fixed = fix_asr(text)
        if fixed != text:
            log("ASR 纠错: %r -> %r" % (text, fixed))
            text = fixed
        with self.gen_lock:
            msgs = [{"role": "system", "content": SYSTEM}]
            for u, a in self.history[-MAX_HISTORY_TURNS:]:
                msgs.append({"role": "user", "content": u})
                msgs.append({"role": "assistant", "content": a})
            msgs.append({"role": "user", "content": text})
            prompt = self.tok.apply_chat_template(
                msgs, tokenize=False, add_generation_prompt=True)
            inp = self.tok(prompt, return_tensors="pt").to("cuda:0")
            t0 = time.time()
            with torch.no_grad():
                out = self.model.generate(
                    **inp, max_new_tokens=128, do_sample=True,
                    temperature=0.35, top_p=0.85,
                    repetition_penalty=1.05,
                    pad_token_id=self.tok.eos_token_id)
            raw = self.tok.decode(out[0][inp.input_ids.shape[1]:],
                                  skip_special_tokens=True).strip()
            reply, action = self.parse(raw)
            # 示教动作优先：命中 motion_* 热词时直接覆盖，
            # 否则「抬起左臂」会被预编程的 arm_up_left（只抬 0.2rad）截胡
            _hw = match_hotword(text)
            if _hw and _hw.startswith("motion_") and action != _hw:
                log("示教动作优先: %s -> %s" % (action, _hw))
                action = _hw
            forced = rule_reply(text)
            if forced:
                reply = forced
                log("规则回复命中: %s" % reply)
            if action == "none":
                hw = match_hotword(text)
                if hw:
                    action = hw
                    log("热词命中: %s -> %s" % (text, hw))
                else:
                    ra = rule_action(text)
                    if ra != "none":
                        action = ra
                        log("规则兜底命中: %s -> %s" % (text, ra))
            # 一致性兜底：模型偶尔会一边给出动作、一边说"我没有这个动作"
            if action != "none" and re.search(r"没有这个动作|做不到|无法执行|不支持|抱歉",
                                              reply or ""):
                reply = "好的。"
                log("修正自相矛盾的回复（action=%s 但回复说做不到）" % action)
            self.history.append((text, reply))
            if len(self.history) > MAX_HISTORY_TURNS * 2:
                self.history = self.history[-MAX_HISTORY_TURNS:]
            self.last_used = time.time()
            log("问: %s | 答: %s | action=%s | %.2fs" % (
                text, reply, action, time.time() - t0))
            return reply, action, raw

    def reset(self):
        self.history.clear()


BRAIN = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/health"):
            self._send(200, {
                "ok": True,
                "loaded": BRAIN.model is not None,
                "loading": BRAIN.lock.locked(),
                "model": os.path.basename(MODEL_PATH),
                "quant": "4bit" if LOAD_4BIT else "fp16",
                "load_seconds": round(BRAIN.load_seconds, 1),
                "idle_unload": IDLE_UNLOAD,
            })
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            payload = {}
        if self.path.startswith("/warmup"):
            BRAIN.warm()
            self._send(200, {"ok": True, "loading": True}); return
        if self.path.startswith("/unload"):
            self._send(200, {"ok": True, "unloaded": BRAIN.unload("手动")}); return
        if self.path.startswith("/reset"):
            BRAIN.reset(); self._send(200, {"ok": True}); return
        if not self.path.startswith("/chat"):
            self._send(404, {"error": "not found"}); return
        reload_motions_if_changed()      # 新录的动作不用重启服务就能用
        text = (payload.get("text") or "").strip()
        if not text:
            self._send(400, {"error": "empty text"}); return
        try:
            reply, action, raw = BRAIN.chat(text)
            self._send(200, {"reply": reply, "action": action, "raw": raw})
        except Exception as e:
            log("推理出错: %s" % e)
            self._send(500, {"error": str(e)})

    def log_message(self, fmt, *args):
        pass


def main():
    global BRAIN
    log("启动 LLM 服务（4bit=%s，空闲卸载=%ds）…" % (LOAD_4BIT, IDLE_UNLOAD))
    BRAIN = Brain()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    log("HTTP 已就绪 http://%s:%d（模型未加载，收到请求/预热时才加载）" % (HOST, PORT))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("退出")


if __name__ == "__main__":
    main()
