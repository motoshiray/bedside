#!/bin/bash
# 收语音队列：锁内"读全部→归档→清空"，归档到 PAIVOICE_QUEUE_ARCHIVE。
# 收完立刻重新上膛 voice_watcher.sh，再去想怎么回话（顺序见 voice_watcher.sh 头注）。
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PAIVOICE_QUEUE="${PAIVOICE_QUEUE:-$HOME/.paivoice/queue.jsonl}"
export PAIVOICE_QUEUE_ARCHIVE="${PAIVOICE_QUEUE_ARCHIVE:-$HOME/.paivoice/logs/consumed.jsonl}"
exec "${PYTHON:-python3}" "$HERE/../adapter/queue_lock.py" consume
