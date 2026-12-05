#!/usr/bin/env python3
"""唤醒队列的共用文件锁。所有读写队列的进程都走这里（或自己用同一种 fcntl.flock）。

为什么需要：如果收端用「cat → 归档 → 清空」而写端不拿锁，恰好在 cat 和清空之间
追加的那一行会被吞掉。

协议（其他写队列的程序也按这个来）：
  - 锁的对象 = 队列文件本身，fcntl.flock(LOCK_EX)。
  - 写端：O_WRONLY|O_APPEND|O_CREAT|O_NOFOLLOW, 0600 打开 → 上锁 → 写一整行 → 解锁。
  - 收端：同样打开 → 上锁 → 读全部 → 归档 → truncate(0) → 解锁。
  - 原地截断，不 rename：所有人锁的始终是同一个 inode。
  - watcher 只用 [ -s ] 当触发器，不读内容，不需要锁。

用法：
  queue_lock.py append '<一行 JSON>'
  queue_lock.py consume
环境变量：
  PAIVOICE_QUEUE          队列文件，默认 ~/.paivoice/queue.jsonl
  PAIVOICE_QUEUE_ARCHIVE  归档文件，默认 ~/.paivoice/logs/consumed.jsonl
"""
import fcntl
import json
import os
import sys
from datetime import datetime

QUEUE = os.path.expanduser(os.environ.get("PAIVOICE_QUEUE", "~/.paivoice/queue.jsonl"))
ARCHIVE = os.path.expanduser(
    os.environ.get("PAIVOICE_QUEUE_ARCHIVE", "~/.paivoice/logs/consumed.jsonl")
)
FLAGS = os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)


def _open(mode_flags):
    os.makedirs(os.path.dirname(QUEUE) or ".", exist_ok=True)
    fd = os.open(QUEUE, mode_flags | FLAGS, 0o600)
    os.fchmod(fd, 0o600)
    return fd


def append(line):
    line = line.strip()
    if not line or "\n" in line:
        raise SystemExit("append: 需要恰好一行非空内容")
    json.loads(line)  # 只收合法 JSON,防止把半行垃圾写进队列
    fd = _open(os.O_WRONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        data = (line + "\n").encode("utf-8")
        if os.write(fd, data) != len(data):
            raise OSError("append 写入不完整")
        os.fsync(fd)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def consume():
    fd = _open(os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.lseek(fd, 0, os.SEEK_SET)
        chunks = []
        while True:
            b = os.read(fd, 65536)
            if not b:
                break
            chunks.append(b)
        content = b"".join(chunks).decode("utf-8", errors="replace")
        if not content.strip():
            print("(队列为空)")
            return
        # 先归档,归档成功才清空;归档失败就不动队列,下次还能再收
        os.makedirs(os.path.dirname(ARCHIVE), exist_ok=True)
        with open(ARCHIVE, "a", encoding="utf-8") as arch:
            arch.write(content if content.endswith("\n") else content + "\n")
            arch.flush()
            os.fsync(arch.fileno())
        os.ftruncate(fd, 0)
        os.fsync(fd)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    print("== 本次收到的队列内容 ==")
    print(content, end="" if content.endswith("\n") else "\n")
    n = sum(1 for l in content.splitlines() if l.strip())
    print("== %d 条,已归档并清空队列 (%s) ==" % (n, datetime.now().isoformat(timespec="seconds")))


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "consume":
        consume()
    elif len(sys.argv) == 3 and sys.argv[1] == "append":
        append(sys.argv[2])
    else:
        raise SystemExit(__doc__)
