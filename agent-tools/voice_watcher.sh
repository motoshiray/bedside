#!/bin/bash
# 守语音队列：登记 pid，队列一有内容就打印并退出（=唤回代理所在的终端会话）。
# 用法：在代理的会话里作为【后台任务】运行（如 Claude Code 的 run_in_background）。
#
# 队列和状态文件与其他自动化分开（PAIVOICE_QUEUE / $PAIVOICE_STATE_DIR/voice_watcher.json），
# 避免多个 watcher 共用同一个 pid 文件互相覆盖。
#
# 被唤回后的顺序（很重要）：
#    ① voice_consume.sh 收队列 → ② 立刻重新跑本脚本上膛 → ③ 然后才去想怎么回话。
#    先想再上膛的话，用户连说两句，第二句就没人守了。
#
# 回话：python3 <仓库>/agent-tools/voice_reply.py "回复" --id <队列行里的id>
set -u
QUEUE="${PAIVOICE_QUEUE:-$HOME/.paivoice/queue.jsonl}"
STATE="${PAIVOICE_STATE_DIR:-$HOME/.paivoice/state}"
mkdir -p "$STATE" "$(dirname "$QUEUE")"

printf '{"pid": %d, "armed_at": "%s"}\n' $$ "$(date '+%Y-%m-%dT%H:%M:%S%z')" > "$STATE/voice_watcher.json"
echo "[voice_watcher] 已上膛 pid=$$，守着 $QUEUE"

cleanup() { rm -f "$STATE/voice_watcher.json"; }
trap cleanup EXIT

# 有些代理的后台任务有时长上限（如 2h）：到点前主动退出（不写队列）。看到 REARM 直接重新上膛，无需 consume。
DEADLINE=$(( $(date +%s) + ${WATCHER_MAX_SEC:-6900} ))

while true; do
  if [ -s "$QUEUE" ]; then
    echo "[voice_watcher] 🎙 有新消息！队列内容："
    cat "$QUEUE"
    echo "[voice_watcher] 退出→唤回。顺序：voice_consume.sh → 立刻重新上膛 → 再回话(voice_reply.py)。"
    exit 0
  fi
  if [ "$(date +%s)" -ge "$DEADLINE" ]; then
    echo "[voice_watcher] REARM: 接近时长上限，主动退出。队列是空的，直接重新上膛即可。"
    exit 0
  fi
  sleep "${WATCHER_POLL_SEC:-1}"   # 轮询间隔越短，用户说完越快唤醒代理
done
