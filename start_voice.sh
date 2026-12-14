#!/usr/bin/env bash
# GUI「启动语音控制」唯一入口。
# 本脚本负责项目内 Ollama 的生命周期；系统或其他目录的服务不会被触碰。

set -u

PROJ="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# GUI 启动时把完整日志同时写入磁盘，验收时可以直接读文件。
LOG_DIR="$PROJ/.runtime/acceptance"
mkdir -p "$LOG_DIR"
VOICE_LOG="$LOG_DIR/voice-$(date +%Y%m%d-%H%M%S).log"
exec > >(tee -a "$VOICE_LOG") 2>&1
echo "[voice] 日志：$VOICE_LOG"

# 单实例锁：GUI、桌面入口和终端同时启动时只允许一个语音进程，避免第二个
# 实例抢占 control socket 后让 GUI 的待机/暂停按钮失效。
mkdir -p "$PROJ/.runtime"
VOICE_LOCK="$PROJ/.runtime/voice.lock"
if command -v flock >/dev/null 2>&1; then
    exec 9>"$VOICE_LOCK"
    if ! flock -n 9; then
        echo "[voice] 已有语音实例在运行（锁：$VOICE_LOCK），本次启动取消" >&2
        exit 1
    fi
    echo "[voice] 单实例锁：$VOICE_LOCK"
fi
OLLAMA_BIN="$PROJ/.cache/ollama/bin/ollama"
OLLAMA_BIN_REAL="$(readlink -f "$OLLAMA_BIN" 2>/dev/null || printf '%s' "$OLLAMA_BIN")"
OLLAMA_PID=""
VOICE_PID=""
BRIDGE_PID=""
BRIDGE_SOCKET="$HOME/openflex_all/.runtime/head-actions/socket/bridge.sock"

if [ -f "$PROJ/.env" ]; then
    set -a
    # The local file contains process-level PulseAudio routing only.
    . "$PROJ/.env"
    set +a
fi
export PULSE_PROP='module-stream-restore.id=mrs-robot-voice'

# XVF3800 3.5mm output: the USB Audio class hardware playback volume defaults
# to -60 dB (0/60) and PulseAudio does not move it. Set it before every start.
case "${PULSE_SINK:-}" in
    *XVF3800*)
        # PulseAudio may auto-select the iec958 output profile, which makes the
        # analog-stereo sink (used by PULSE_SINK) disappear and paplay fail.
        CARD="$(pactl list cards short 2>/dev/null | awk '/XVF3800/ {print $2; exit}')"
        if [ -n "$CARD" ]; then
            pactl set-card-profile "$CARD" "output:analog-stereo+input:analog-stereo" \
                >/dev/null 2>&1 || true
            sleep 0.3
        fi
        # XVF3800 AEC profile (firmware v2.1.1):
        # - category 7 auto-select beam keeps near-end double talk; category 6
        #   is the voice-communication path and suppresses it during playback.
        # - reference gain 1.0 + 12 dB far-end trim avoids the vendor linear 8x
        #   (+18 dB) overdrive that makes the AEC model non-linear.
        # - DTSENSITIVE 15 is the strongest double-talk preference in the
        #   two-digit 10..15 range (extra near-end detector).
        # - AIC3104 0 dB and -6 dB PCM playback leave headroom for the AEC.
        # These are field-tuning start values; re-run the double-talk test
        # after changing any of them.
        XVF_HOST="$HOME/respeaker_44mm_firmware/xvf_host_v211.py"
        [ -f "$XVF_HOST" ] || XVF_HOST="$HOME/respeaker_44mm_firmware/xvf_host.py"
        xvf_set() { /usr/bin/python3 "$XVF_HOST" "$@" >/dev/null 2>&1 || true; }
        xvf_set AUDIO_MGR_OP_L --values 7 3
        xvf_set AUDIO_MGR_OP_R --values 6 3
        xvf_set AEC_ASROUTONOFF --values 1
        xvf_set AUDIO_MGR_REF_GAIN --values 1.0
        xvf_set AEC_FAR_EXTGAIN --values 12
        xvf_set PP_DTSENSITIVE --values 15
        xvf_set AUDIO_MGR_MIC_GAIN --values 90
        xvf_set AUDIO_MGR_SYS_DELAY --values 12
        if [ -f "$HOME/respeaker_44mm_firmware/xvf_host_v211.py" ]; then
            xvf_set AIC3104_HP_LEVEL --values 0
            xvf_set AIC3104_LINEOUT_LEVEL --values 0
        fi
        amixer -c Array cset numid=5 48,48 >/dev/null 2>&1 || true
        amixer -c Array cset numid=6 48 >/dev/null 2>&1 || true
        pactl set-sink-mute "$PULSE_SINK" 0 >/dev/null 2>&1 || true
        pactl set-sink-volume "$PULSE_SINK" 80% >/dev/null 2>&1 || true
        echo "[voice] XVF3800 profile=analog-stereo，3.5mm 输出已启用（PCM -6 dB、sink 80%、AIC3104 0 dB、AEC 双讲配置）"
        ;;
esac

cleanup() {
    local status=$?
    trap - EXIT INT TERM
    if [ -n "$VOICE_PID" ] && kill -0 "$VOICE_PID" 2>/dev/null; then
        # 先结束 paplay/arecord 等子进程，避免它们留在音频设备上。
        pkill -TERM -P "$VOICE_PID" 2>/dev/null || true
        kill -TERM "$VOICE_PID" 2>/dev/null || true
        for _ in $(seq 1 30); do
            kill -0 "$VOICE_PID" 2>/dev/null || break
            sleep 0.1
        done
        kill -KILL "$VOICE_PID" 2>/dev/null || true
        wait "$VOICE_PID" 2>/dev/null || true
    fi
    if [ -n "$BRIDGE_PID" ] && kill -0 "$BRIDGE_PID" 2>/dev/null; then
        pkill -TERM -P "$BRIDGE_PID" 2>/dev/null || true
        kill -TERM "$BRIDGE_PID" 2>/dev/null || true
        wait "$BRIDGE_PID" 2>/dev/null || true
    fi
    if [ -n "$OLLAMA_PID" ] && kill -0 "$OLLAMA_PID" 2>/dev/null \
        && [ "$(readlink -f "/proc/$OLLAMA_PID/exe" 2>/dev/null || true)" = "$OLLAMA_BIN_REAL" ]; then
        kill -TERM "$OLLAMA_PID" 2>/dev/null || true
        wait "$OLLAMA_PID" 2>/dev/null || true
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# Ollama：没在跑就由本入口前台托管（模型和二进制都在项目目录内）。
if ! curl -s --max-time 2 http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    if [ ! -x "$OLLAMA_BIN" ]; then
        echo "[voice] 未找到项目内 Ollama：$OLLAMA_BIN" >&2
        exit 1
    fi
    echo "[voice] Ollama 未运行，正在由 GUI 入口启动…"
    OLLAMA_MODELS="$PROJ/models/ollama" \
        OLLAMA_CONTEXT_LENGTH=4096 OLLAMA_NO_CLOUD=1 OLLAMA_KEEP_ALIVE=30m \
        "$OLLAMA_BIN" serve > /tmp/ollama_serve.log 2>&1 &
    OLLAMA_PID=$!
    for _ in $(seq 1 20); do
        sleep 1
        curl -s --max-time 1 http://127.0.0.1:11434/api/tags >/dev/null 2>&1 && break
    done
    if curl -s --max-time 2 http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
        echo "[voice] Ollama 已就绪"
    else
        echo "[voice] Ollama 启动失败，详见 /tmp/ollama_serve.log" >&2
        exit 1
    fi
else
    # Adopt an existing server only when it is this project's bundled binary.
    for proc_exe in /proc/[0-9]*/exe; do
        if [ "$(readlink -f "$proc_exe" 2>/dev/null || true)" = "$OLLAMA_BIN_REAL" ]; then
            OLLAMA_PID="${proc_exe#/proc/}"
            OLLAMA_PID="${OLLAMA_PID%/exe}"
            break
        fi
    done
    if [ -n "$OLLAMA_PID" ]; then
        echo "[voice] 接管项目内已运行的 Ollama，停止语音时一并关闭"
    else
        echo "[voice] 复用外部 Ollama（不停止其他目录或系统服务启动的实例）"
    fi
fi

# Load the chat model before opening the microphone.  Otherwise the first
# request pays the full model load (observed ~15 s) and can exceed the wake
# session timeout, so the user hears the reply only after the session ends.
warm_ollama() {
    local model="${OLLAMA_MODEL:-qwen3:4b-instruct}"
    echo "[voice] 预热 Ollama 模型：$model"
    if curl -s --max-time 90 http://127.0.0.1:11434/v1/chat/completions \
        -H "Content-Type: application/json" \
        -d "{\"model\":\"$model\",\"messages\":[{\"role\":\"user\",\"content\":\"你好\"}],\"max_tokens\":1,\"stream\":false}" \
        > /tmp/ollama_warmup.log 2>&1; then
        echo "[voice] Ollama 模型已预热"
    else
        echo "[voice] Ollama 模型预热失败，首次回复可能较慢，见 /tmp/ollama_warmup.log" >&2
    fi
}

start_action_bridge() {
    if command -v curl >/dev/null 2>&1 \
        && curl -s --max-time 1 --unix-socket "$BRIDGE_SOCKET" http://localhost/status >/dev/null 2>&1; then
        echo "[voice] 复用已运行的动作 bridge"
        return
    fi
    if ! command -v ros2 >/dev/null 2>&1 && [ ! -x /opt/ros/humble/bin/ros2 ]; then
        echo "[voice] 未找到 ros2，跳过动作 bridge；语音动作将不可用" >&2
        return
    fi
    mkdir -p "$(dirname "$BRIDGE_SOCKET")" "$PROJ/.runtime/acceptance"
    chmod 700 "$(dirname "$BRIDGE_SOCKET")" 2>/dev/null || true
    if [ -S "$BRIDGE_SOCKET" ] && pgrep -f "[a]ction_bridge" >/dev/null 2>&1; then
        # socket 还在但 HTTP 检查失败：旧 bridge 可能卡住。先结束旧进程，
        # 避免两个 bridge 抢同一个 socket。
        echo "[voice] 动作 bridge 无响应，先停止旧进程再启动"
        pkill -TERM -f "[a]ction_bridge" 2>/dev/null || true
        sleep 1
    fi
    rm -f "$BRIDGE_SOCKET"
    local bridge_log="$PROJ/.runtime/acceptance/bridge-voice-$(date +%Y%m%d-%H%M%S).log"
    (
        # The parent script runs with `set -u`; ROS setup scripts reference
        # optional variables and abort under nounset.  Disable it only here.
        set +u
        source /opt/ros/humble/setup.bash || exit 1
        source "$HOME/openflex_all/openflex_ws/install/setup.bash" || exit 1
        while true; do
            rm -f "$BRIDGE_SOCKET"
            ros2 run openflex_action_bridge action_bridge \
                --ros-args -p socket_path:="$BRIDGE_SOCKET"
            echo "[voice] 动作 bridge 已退出，2 秒后重启" >&2
            sleep 2
        done
    ) > "$bridge_log" 2>&1 &
    BRIDGE_PID=$!
    sleep 3
    if ! kill -0 "$BRIDGE_PID" 2>/dev/null; then
        echo "[voice] 动作 bridge 守护进程启动失败，见 $bridge_log" >&2
        BRIDGE_PID=""
        return
    fi
    if [ ! -S "$BRIDGE_SOCKET" ]; then
        echo "[voice] 动作 bridge 尚未创建 socket，见 $bridge_log" >&2
    fi
    echo "[voice] 动作 bridge 守护进程 pid=$BRIDGE_PID ROS_DOMAIN_ID=${ROS_DOMAIN_ID:-<unset>} log=$bridge_log"
}

cd "$PROJ" || exit 1
CONFIG="${MRS_VOICE_CONFIG:-config/voice.local.toml}"
echo "[voice] 配置：$CONFIG"
warm_ollama
start_action_bridge
"$PROJ/.venv/bin/python" -m mrs_robot_voice --config "$CONFIG" run &
VOICE_PID=$!
wait "$VOICE_PID"
