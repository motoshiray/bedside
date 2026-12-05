#!/usr/bin/env python3
"""voice_say —— 把一句话用 TTS 从本机音箱（或外接设备）放出来，并记账。

用于代理不经网页、直接从本机外放说一句（迟到的回话补播、陪伴事件的回应等）。
回话必须是代理自己写的；固定留言之外不现编任何话。

用法（代理被唤回后）:
  voice_say.py "回复文本" --id <utterance_id> [--style sleepy] [--external]
哨兵（该 id 还没人回就播固定留言）:
  voice_say.py --check-and-fallback <utterance_id>

账本: $PAIVOICE_STATE_DIR/spoke.log（JSONL，flock 追加；和核心、适配器同一本）。
固定留言：优先播 PAIVOICE_FALLBACK_AUDIO（预先录好的音频）；没有就把 PAIVOICE_FALLBACK_TEXT 合成后播。
TTS 不可用（没配 PAIVOICE_VOICEMCP_URL 或请求失败）会降级到系统 `say`，账上 tts 字段写明，不冒充。

环境变量：
  PAIVOICE_STATE_DIR        状态目录，默认 ~/.paivoice/state
  PAIVOICE_VOICEMCP_URL     TTS 代理地址（GET ?text=...[&style=...][&raw_tags=true] → audio/*），默认空
  PAIVOICE_VOICEMCP_STYLE   默认 style，默认空
  PAIVOICE_SAY_VOICE        降级用的系统 say 声音名（如 Daniel），默认空=系统默认
  PAIVOICE_PLAYER           播放命令，音频路径追加在末尾；默认 macOS 用 "afplay -v <音量>"
  PAIVOICE_SAY_VOLUME       默认播放器的音量 0~1，默认 0.5（网页通话开着时外放容易突然很响）
  PAIVOICE_EXTERNAL_PLAYER  --external 时用的命令（如推给外接音箱/机器人的脚本），音频路径追加在末尾
  PAIVOICE_FALLBACK_AUDIO   固定留言音频，默认 $PAIVOICE_STATE_DIR/voice_fallback.mp3
  PAIVOICE_FALLBACK_TEXT    固定留言文字（和适配器同一个变量）
"""
import argparse
import fcntl
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

STATE = pathlib.Path(os.path.expanduser(os.getenv("PAIVOICE_STATE_DIR", "~/.paivoice/state")))
STATE.mkdir(parents=True, exist_ok=True)
SPOKE = STATE / "spoke.log"
FALLBACK_AUDIO = pathlib.Path(os.path.expanduser(
    os.getenv("PAIVOICE_FALLBACK_AUDIO", str(STATE / "voice_fallback.mp3"))))
FALLBACK_TEXT = os.getenv("PAIVOICE_FALLBACK_TEXT",
                          "I'm away right now; I'll answer when I'm back.")
SPEAK_URL = os.getenv("PAIVOICE_VOICEMCP_URL", "")
DEFAULT_STYLE = os.getenv("PAIVOICE_VOICEMCP_STYLE", "") or None
SAY_VOICE = os.getenv("PAIVOICE_SAY_VOICE", "")
PLAYER = os.getenv("PAIVOICE_PLAYER", "")
VOLUME = os.getenv("PAIVOICE_SAY_VOLUME", "0.5")
EXTERNAL_PLAYER = os.getenv("PAIVOICE_EXTERNAL_PLAYER", "")
TMP = pathlib.Path(tempfile.gettempdir())


def log_spoke(entry: dict) -> None:
    entry.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    fd = os.open(SPOKE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, (json.dumps(entry, ensure_ascii=False) + "\n").encode())
    finally:
        os.close(fd)


def spoke_has_reply(utt_id: str) -> bool:
    try:
        with open(SPOKE) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if e.get("id") == utt_id and e.get("by") in ("agent", "fallback"):
                    return True
    except FileNotFoundError:
        pass
    return False


def _system_say(text: str) -> tuple[pathlib.Path, str]:
    aiff = TMP / f"voice_say_{os.getpid()}.aiff"
    cmd = ["say"] + (["-v", SAY_VOICE] if SAY_VOICE else []) + ["-o", str(aiff), text]
    subprocess.run(cmd, check=True)
    return aiff, f"say-{SAY_VOICE or 'default'}"


def tts(text: str, style: str | None) -> tuple[pathlib.Path, str]:
    """返回 (音频路径, 引擎名)。TTS 代理不行就降级系统 say，账上写明。"""
    if not SPEAK_URL:
        print("[voice_say] 没配 PAIVOICE_VOICEMCP_URL（你的 TTS 代理地址），降级系统 say", file=sys.stderr)
        return _system_say(text)
    params = {"text": text}
    if style:
        params["style"] = style
    if "[" in text:  # 带情绪/语气标签才开 raw_tags
        params["raw_tags"] = "true"
    url = SPEAK_URL + ("&" if "?" in SPEAK_URL else "?") + urllib.parse.urlencode(params)
    try:
        # Cloudflare 会拦 "Python-urllib" 默认 UA（返回 403），报个正常名字
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Macintosh) voice-say/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
            ctype = r.headers.get_content_type()
        if not ctype.startswith("audio/") or len(data) < 1000:
            raise RuntimeError(f"not audio: {data[:120]!r}")
        ext = {"audio/wav": "wav", "audio/x-wav": "wav", "audio/ogg": "ogg"}.get(ctype, "mp3")
        out = TMP / f"voice_say_{os.getpid()}.{ext}"
        out.write_bytes(data)
        return out, "voicemcp"
    except Exception as e:
        print(f"[voice_say] TTS 降级系统 say: {e}", file=sys.stderr)
        return _system_say(text)


def play(path: pathlib.Path, external: bool) -> bool:
    if external:
        if not EXTERNAL_PLAYER:
            print("[voice_say] --external 需要设置 PAIVOICE_EXTERNAL_PLAYER（音频路径会追加在命令末尾）",
                  file=sys.stderr)
            return False
        r = subprocess.run(shlex.split(EXTERNAL_PLAYER) + [str(path)], capture_output=True, text=True)
        if r.returncode != 0:
            print(f"[voice_say] 外接设备播放失败: {r.stdout[-200:]} {r.stderr[-200:]}", file=sys.stderr)
        return r.returncode == 0
    # 默认音量减半：网页通话开着时这条路会突然很响
    cmd = shlex.split(PLAYER) if PLAYER else ["afplay", "-v", VOLUME]
    r = subprocess.run(cmd + [str(path)])
    return r.returncode == 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("text", nargs="?", help="要说的话（代理写的回复）")
    ap.add_argument("--id", default="", help="对应队列里的 utterance id")
    ap.add_argument("--style", default=DEFAULT_STYLE, help="TTS 代理的 style preset，如 sleepy")
    ap.add_argument("--external", action="store_true",
                    help="用 PAIVOICE_EXTERNAL_PLAYER 从外接设备放（默认本机音箱）")
    ap.add_argument("--check-and-fallback", metavar="UTT_ID",
                    help="哨兵模式：该 id 还没人回就播固定留言")
    a = ap.parse_args()

    if a.check_and_fallback:
        utt = a.check_and_fallback
        if spoke_has_reply(utt):
            return 0
        if FALLBACK_AUDIO.exists():
            audio, engine = FALLBACK_AUDIO, "fixed-audio"
        else:
            try:
                audio, engine = tts(FALLBACK_TEXT, None)
            except Exception as e:  # noqa: BLE001  连降级都失败：记账，不许静默
                log_spoke({"id": utt, "by": "fallback", "ok": False, "error": repr(e)})
                print(f"[voice_say] ⚠ 固定留言放不出来: {e}", file=sys.stderr)
                return 1
        ok = play(audio, external=False)
        log_spoke({"id": utt, "by": "fallback", "ok": ok, "tts": engine,
                   "text": FALLBACK_TEXT, "out": "local"})
        return 0

    if not a.text:
        ap.error("要么给 text，要么 --check-and-fallback")
    audio, engine = tts(a.text, a.style)
    out = "external" if a.external else "local"
    ok = play(audio, a.external)
    # 就算固定留言已经播过，代理的回话照播不误、照记账
    log_spoke({"id": a.id, "by": "agent", "text": a.text,
               "tts": engine, "out": out, "ok": ok})
    print(json.dumps({"ok": ok, "id": a.id, "tts": engine, "out": out},
                     ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
