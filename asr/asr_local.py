#!/usr/bin/env python3
"""本机快速转写服务：whisper-large-v3-turbo 跑在 Apple 芯片 GPU 上（MLX）。

思路参考 pai-voice packages/asr-local：常驻、启动先预热、一次只转一句、只开 127.0.0.1。
和 CPU 上的 faster-whisper 是同一个模型，一句从 5–6 秒降到 0.7–0.9 秒（M3 Pro 实测）；
输出的 avg_logprob / no_speech_prob 一样，核心的幻听/背景音闸门照用。

建议用独立环境跑（见 README）：.venv-asr/bin/python asr/asr_local.py
  POST /transcribe  {"pcm_b64": 16k 单声道 int16 小端, "language": "zh"}
        → {"ok", "text", "segments": [{start,end,avg_logprob,no_speech_prob}], "ms"}
  GET  /health
不记录说了什么：不打访问日志、不落盘（录音只在内存里）。
非 Apple 芯片：照这个接口换成任何本地模型都行，核心只认 {"text", "segments"}。
"""
import base64
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mlx_whisper
import numpy as np

MODEL = os.getenv("ASR_LOCAL_MODEL", "mlx-community/whisper-large-v3-turbo")
PORT = int(os.getenv("ASR_LOCAL_PORT", "8793"))
# 一句简体提示：不加的话短句常出繁体（「有點累」），加了还会带标点；速度不变
PROMPT = os.getenv("ASR_LOCAL_PROMPT", "以下是普通话的句子。")
lock = threading.Lock()


def run(pcm: np.ndarray, language: str = "zh") -> dict:
    t = time.time()
    kw = {} if language in ("", "auto") else {"language": language}
    with lock:
        r = mlx_whisper.transcribe(pcm, path_or_hf_repo=MODEL, condition_on_previous_text=False,
                                   verbose=None, initial_prompt=PROMPT or None, **kw)
    segs = [{"start": float(s["start"]), "end": float(s["end"]),
             "avg_logprob": float(s["avg_logprob"]), "no_speech_prob": float(s["no_speech_prob"])}
            for s in r.get("segments", [])]
    text = (r.get("text") or "").strip()
    if PROMPT and PROMPT.strip("。.") in text:     # 杂音里把提示原样吐出来＝幻听，当没听到
        text, segs = "", []
    return {"ok": True, "text": text, "segments": segs,
            "ms": int((time.time() - t) * 1000)}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):   # 不记录说了什么
        pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True, "model": MODEL})
        self._send(404, {"ok": False})

    def do_POST(self):
        if self.path != "/transcribe":
            return self._send(404, {"ok": False})
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
            pcm = np.frombuffer(base64.b64decode(d["pcm_b64"]), dtype="<i2").astype(np.float32) / 32768.0
            self._send(200, run(pcm, str(d.get("language") or "zh")))
        except Exception as e:  # noqa: BLE001 —— 只回错误类型，不回内容
            self._send(500, {"ok": False, "error": type(e).__name__})


if __name__ == "__main__":
    print("预热", MODEL, flush=True)
    run(np.zeros(16000, dtype=np.float32))
    print(f"就绪 http://127.0.0.1:{PORT}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
