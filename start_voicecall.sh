#!/bin/bash
# 通话系统一键启停。用法: start_voicecall.sh [stop]
# 起三件（装了快速转写就是四件）：适配器(adapter/voice_adapter.py, 8787) + 核心(core/server.py, 8780) + 网页(web/ 静态目录, 8781)
# 环境变量可写在仓库根目录的 .env 里（启动时自动 source）。
set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# 可选：仓库根目录的 .env（API key、TTS 地址、唤醒词等都放这里，不要提交到 git）
if [ -f "$DIR/.env" ]; then
  set -a; source "$DIR/.env"; set +a
fi

PY="${PYTHON:-python3}"
ADAPTER_PORT="${VOICE_ADAPTER_PORT:-8787}"
CORE_PORT="${PAIVOICE_PORT:-8780}"        # web/ 里默认连 ws://127.0.0.1:8780，改了这里也要改网页
WEB_PORT="${PAIVOICE_WEB_PORT:-8781}"
ASR_PORT="${ASR_LOCAL_PORT:-8793}"
ASR_PY="${ASR_PYTHON:-$DIR/.venv-asr/bin/python}"   # 快速转写的独立环境；没有就只用 CPU 转写
LOG_DIR="${PAIVOICE_LOG_DIR:-$HOME/.paivoice/logs}"
mkdir -p "$LOG_DIR"

# ---- 只碰自己的进程 ----
# 端口上在监听的进程，命令行里带着本仓库的绝对路径（下面启动时都用绝对路径）才算 bedside 自己的；
# 别的程序占着同一个端口（8787 这类常见端口很容易撞），一律只报冲突、不动对方。
# 只看「在监听」的进程：lsof -ti :端口 会把连着的客户端（浏览器的网络进程等）也列出来。
listen_pids() { lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null; }
is_ours() { ps -o command= -p "$1" 2>/dev/null | grep -qF "$DIR/"; }
own_pids() {
  for port in "$CORE_PORT" "$ADAPTER_PORT" "$WEB_PORT" "$ASR_PORT"; do
    for pid in $(listen_pids "$port"); do is_ours "$pid" && echo "$pid"; done
  done
}
foreign_on() {   # 打印占着这个端口、但不是 bedside 的进程
  for pid in $(listen_pids "$1"); do
    is_ours "$pid" || echo "pid $pid（…$(ps -o command= -p "$pid" 2>/dev/null | rev | cut -c1-60 | rev)）"
  done
}
stop_own() {
  pids=$(own_pids | sort -u)
  [ -n "$pids" ] && kill $pids 2>/dev/null
  for i in 1 2 3 4 5; do [ -z "$(own_pids)" ] && return 0; sleep 1; done
}
# 两个终端同时跑本脚本会互相把对方刚起的服务停掉：加锁，后来的直接退出（超过 2 分钟的旧锁视为残留）
LOCK="${TMPDIR:-/tmp}/bedside_start.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +2 2>/dev/null)" ]; then rmdir "$LOCK"; mkdir "$LOCK"
  else echo "另一个进程正在启动，等它跑完再看。"; exit 0; fi
fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT

if [ "${1:-}" = "stop" ]; then
  stop_own; echo "已停（只停了 bedside 自己的进程）。"; exit 0
fi

# 重启：先停自己上一次起的；再看端口有没有被别人占着
stop_own
conflict=""
for pair in "核心:$CORE_PORT:PAIVOICE_PORT" "适配器:$ADAPTER_PORT:VOICE_ADAPTER_PORT" "网页:$WEB_PORT:PAIVOICE_WEB_PORT"; do
  name=${pair%%:*}; rest=${pair#*:}; port=${rest%%:*}; var=${rest#*:}
  f=$(foreign_on "$port")
  if [ -n "$f" ]; then
    echo "❌ $name 的端口 $port 被别的程序占着，没有动它：$f"
    echo "   换个端口：在 .env 里设 $var=别的端口"
    conflict=1
  fi
done
[ -n "$conflict" ] && exit 1
if [ -n "$(foreign_on "$ASR_PORT")" ]; then
  echo "⚠ 快速转写的端口 $ASR_PORT 被别的程序占着：这次不起快速转写，只用 CPU 转写（不会把录音发给那个程序）"
  echo "   想用快速转写：在 .env 里设 ASR_LOCAL_PORT=别的端口"
  ASR_SKIP=1
fi

# 视觉（可选）：key 填了才开视觉链；没填就纯语音，视频相关功能自动休眠
if [ -n "${PAIVOICE_VISION_QWEN_API_KEY:-}" ] && [ "${PAIVOICE_VISION_QWEN_API_KEY}" != "sk-填这里" ]; then
  export PAIVOICE_VISION_BACKENDS="${PAIVOICE_VISION_BACKENDS:-qwen}"
  export PAIVOICE_VISION_QWEN_BASE_URL="${PAIVOICE_VISION_QWEN_BASE_URL:-https://dashscope.aliyuncs.com/compatible-mode/v1}"
  # qwen3-vl-flash 已下架；qwen3-vl-plus 识别具体内容（作品、角色等）明显更准，速度相近，成本差可忽略
  export PAIVOICE_VISION_QWEN_MODEL="${PAIVOICE_VISION_QWEN_MODEL:-qwen3-vl-plus}"
  echo "视觉：qwen (${PAIVOICE_VISION_QWEN_MODEL})"
else
  echo "视觉：未配置（纯语音模式）"
fi

export PAIVOICE_ASR_PROVIDER="${PAIVOICE_ASR_PROVIDER:-local}"   # 默认本地 whisper，录音不出本机
# TTS：没指定时，配了 TTS 代理地址就用 voicemcp（key 只存在代理那边），否则交给核心的默认值
if [ -z "${PAIVOICE_TTS_PROVIDER:-}" ] && [ -n "${PAIVOICE_VOICEMCP_URL:-}" ]; then
  export PAIVOICE_TTS_PROVIDER=voicemcp
fi
export PAIVOICE_ADAPTER_URL="${PAIVOICE_ADAPTER_URL:-http://127.0.0.1:$ADAPTER_PORT}"
export VOICE_ADAPTER_PORT="$ADAPTER_PORT" PAIVOICE_PORT="$CORE_PORT"
export PAIVOICE_ASR_LOCAL_URL="${PAIVOICE_ASR_LOCAL_URL-http://127.0.0.1:$ASR_PORT/transcribe}"   # 设成空＝只用 CPU
if [ -n "${ASR_SKIP:-}" ] || [ ! -x "$ASR_PY" ]; then export PAIVOICE_ASR_LOCAL_URL=""; fi

cd "$DIR"
# detach：另起一个进程会话（setsid）。nohup 只防挂断信号，挡不住启动它的会话收尾时整组清进程——
# 那样三件服务会跟着一起没了
detach() { "$PY" -c 'import os,sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' "$@"; }
# 快速转写（可选）：先起，它要预热十来秒；没起来核心会自动退回 CPU 转写
if [ -x "$ASR_PY" ] && [ -z "${ASR_SKIP:-}" ]; then
  nohup bash -c "PY='$PY'; $(declare -f detach); ASR_LOCAL_PORT='$ASR_PORT' detach '$ASR_PY' '$DIR/asr/asr_local.py'" >> "$LOG_DIR/voicecall_asr.log" 2>&1 &
fi
nohup bash -c "PY='$PY'; $(declare -f detach); detach '$PY' '$DIR/adapter/voice_adapter.py'" >> "$LOG_DIR/voice_adapter.log" 2>&1 &
nohup bash -c "PY='$PY'; $(declare -f detach); detach '$PY' '$DIR/core/server.py'"           >> "$LOG_DIR/voicecall_core.log" 2>&1 &
# 网页也在这里起，独立于任何编辑器/预览面板，会话重启网页不会跟着没
nohup bash -c "PY='$PY'; $(declare -f detach); detach '$PY' -m http.server '$WEB_PORT' --bind 127.0.0.1 --directory '$DIR/web'" >> "$LOG_DIR/voicecall_web.log" 2>&1 &
sleep 2
curl -sf "http://127.0.0.1:$ADAPTER_PORT/status" >/dev/null && echo "适配器 ✅ $ADAPTER_PORT" || echo "适配器 ❌ 看 $LOG_DIR/voice_adapter.log"
ok=""; for i in 1 2 3 4 5 6 7 8; do lsof -nP -iTCP:"$CORE_PORT" -sTCP:LISTEN -t >/dev/null 2>&1 && { ok=1; break; }; sleep 1; done
[ -n "$ok" ] && echo "核心 ✅ $CORE_PORT" || echo "核心 ❌ 看 $LOG_DIR/voicecall_core.log"
curl -sf -o /dev/null --max-time 3 "http://127.0.0.1:$WEB_PORT/" && echo "网页 ✅ http://localhost:$WEB_PORT" || echo "网页 ❌ 看 $LOG_DIR/voicecall_web.log"
if [ -x "$ASR_PY" ] && [ -z "${ASR_SKIP:-}" ]; then
  ok=""; for i in $(seq 1 40); do curl -sf --max-time 2 "http://127.0.0.1:$ASR_PORT/health" >/dev/null && { ok=1; break; }; sleep 1; done
  [ -n "$ok" ] && echo "快速转写 ✅ $ASR_PORT" || echo "快速转写 ❌（核心会退回 CPU 转写）看 $LOG_DIR/voicecall_asr.log"
elif [ -z "${ASR_SKIP:-}" ]; then
  echo "快速转写：没装（只用 CPU 转写，见 README）"
fi
