#!/usr/bin/env python3
"""voice_reply —— 代理在通话模式(pai-voice)下的回话命令。

用法:  voice_reply.py "回复文本" --id <turn_id>
       voice_reply.py --skip --id <turn_id>      # 看到了、选择不说

先投给适配器（活着的 turn → 浏览器端用 TTS 播出）；
turn 已经超时关单的话自动转 voice_say 从本机音箱补播——
固定留言播过也照播不误：宁可听到两遍，不要漏掉一遍。
没跑适配器时，这条命令也会自动落到 voice_say，所以统一用它即可。

环境变量：PAIVOICE_ADAPTER_URL（默认 http://127.0.0.1:8787，和核心同一个变量）
"""
import argparse
import json
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.request

ADAPTER = os.getenv("PAIVOICE_ADAPTER_URL", "http://127.0.0.1:8787").rstrip("/") + "/reply"
VOICE_SAY = pathlib.Path(__file__).resolve().parent / "voice_say.py"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("text", nargs="?", default="")
    ap.add_argument("--id", default="", help="队列里那条的 id / turn_id")
    ap.add_argument("--skip", action="store_true",
                    help="看到了、选择不说（碎语/自言自语）。沉默是合法回答，还能拦住固定留言误报「不在」")
    a = ap.parse_args()
    if not a.skip and not a.text:
        ap.error("要么给 text，要么 --skip")

    try:
        req = urllib.request.Request(
            ADAPTER, data=json.dumps({"turn_id": a.id,
                                      "text": "" if a.skip else a.text}).encode(),
            headers={"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            out = json.loads(r.read())
        if out.get("delivered") == "live":
            print(json.dumps({"ok": True, "via": "browser"}, ensure_ascii=False))
            return 0
    except urllib.error.HTTPError as e:
        if e.code != 410:  # 410 = turn 已关，走补播；其他错也走补播但说明原因
            print(f"[voice_reply] adapter HTTP {e.code}，转 voice_say 补播", file=sys.stderr)
    except Exception as e:
        print(f"[voice_reply] adapter 不在（{e.__class__.__name__}），转 voice_say", file=sys.stderr)

    if a.skip:
        return 0  # 本来就是沉默，没有可补播的
    r = subprocess.run([sys.executable, str(VOICE_SAY), a.text, "--id", a.id])
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
