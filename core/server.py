#!/usr/bin/env python3
"""PaiVoice realtime core.

This is the model-neutral part of a call: PCM16 audio comes from the web
client, the selected ASR transcribes it, an Adapter returns text, and the
selected TTS turns reply sentences into audio.  It deliberately contains no
personal prompt, memory, voice ID, server address, or provider credential.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import time
import uuid
import wave
from dataclasses import dataclass, field

import aiohttp

from vision import DIFF_THRESHOLD, Eyes
import numpy as np
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

SAMPLE_RATE = 16_000
HOST = os.getenv("PAIVOICE_HOST", "127.0.0.1")
PORT = int(os.getenv("PAIVOICE_PORT", "8780"))
TOKEN = os.getenv("PAIVOICE_TOKEN", "")
ASR_PROVIDER = os.getenv("PAIVOICE_ASR_PROVIDER", "mock")
TTS_PROVIDER = os.getenv("PAIVOICE_TTS_PROVIDER", "mock")
ASR_KEY = os.getenv("PAIVOICE_ASR_API_KEY") or os.getenv("GROQ_API_KEY", "")
TTS_KEY = os.getenv("PAIVOICE_TTS_API_KEY") or os.getenv("ELEVENLABS_API_KEY", "")
GROQ_MODEL = os.getenv("PAIVOICE_GROQ_ASR_MODEL", "whisper-large-v3-turbo")
ELEVEN_VOICE = os.getenv("PAIVOICE_ELEVEN_VOICE_ID", "")
ADAPTER_URL = os.getenv("PAIVOICE_ADAPTER_URL", "")
ADAPTER_TOKEN = os.getenv("PAIVOICE_ADAPTER_TOKEN", "")
# ---- ASR=local：本地 faster-whisper（录音不出本机）----
# 可以填模型名（第一次用时自动下载，如 large-v3-turbo）或本地模型目录。
LOCAL_ASR_MODEL = os.path.expanduser(os.getenv("PAIVOICE_LOCAL_ASR_MODEL", "large-v3-turbo"))
LOCAL_ASR_LANG = os.getenv("PAIVOICE_LOCAL_ASR_LANG", "zh")  # turbo 钉 zh 时中英混说也能转对；auto = 自动识别

# ---- 状态目录：日志（spoke.log / voice_gate.log / voice_timing.log）都写在这里，不存在就建 ----
STATE_DIR = os.path.expanduser(os.getenv("PAIVOICE_STATE_DIR", "~/.paivoice/state"))
try:
    os.makedirs(STATE_DIR, exist_ok=True)
except OSError:
    pass
_local_asr = None


# ---- 快速转写：asr/asr_local.py 常驻在本机（Apple 芯片上用 MLX 跑同一个 large-v3-turbo，走 GPU）----
# 实测一句 0.7–0.9 秒，CPU 上的 faster-whisper 是 5–6 秒；输出的 avg_logprob / no_speech_prob 一致，闸门不用重调。
# 服务没起或出错就自动退回下面的 faster-whisper（CPU），不会听不见。设成空字符串＝只用 CPU。
ASR_LOCAL_URL = os.getenv("PAIVOICE_ASR_LOCAL_URL", "http://127.0.0.1:8793/transcribe")
LAST_ASR: dict = {}            # 上一句用的哪个引擎、多少毫秒（写进 voice_timing.log）


class _Seg:
    __slots__ = ("start", "end", "avg_logprob", "no_speech_prob")

    def __init__(self, d: dict):
        self.start, self.end = float(d["start"]), float(d["end"])
        self.avg_logprob, self.no_speech_prob = float(d["avg_logprob"]), float(d["no_speech_prob"])


def _vad_trim(samples: "np.ndarray") -> "np.ndarray | None":
    """和 faster-whisper 的 vad_filter=True 一样：Silero VAD 剪掉静音，只把说话的部分交给快速转写。"""
    from faster_whisper.vad import VadOptions, collect_chunks, get_speech_timestamps
    ts = get_speech_timestamps(samples, VadOptions())
    if not ts:
        return None
    chunks, _ = collect_chunks(samples, ts)
    return np.concatenate(chunks) if chunks else None


def _fast_transcribe(pcm: bytes):
    import urllib.request
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    speech = _vad_trim(samples)
    if speech is None:
        return "", []
    body = json.dumps({"pcm_b64": base64.b64encode((speech * 32767).astype("<i2").tobytes()).decode(),
                       "language": "" if LOCAL_ASR_LANG == "auto" else LOCAL_ASR_LANG}).encode()
    req = urllib.request.Request(ASR_LOCAL_URL, data=body, headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        d = json.loads(r.read())
    if not d.get("ok"):
        raise RuntimeError(d.get("error") or "asr_local failed")
    return str(d.get("text") or "").strip(), [_Seg(x) for x in d.get("segments") or []]


def _local_transcribe(pcm: bytes) -> str:
    global _local_asr
    t0 = time.time()
    segs, engine, text = None, "fast", ""
    if ASR_LOCAL_URL:
        try:
            text, segs = _fast_transcribe(pcm)
        except Exception as e:  # noqa: BLE001 —— 记下来，退回 CPU
            segs, engine = None, f"cpu(fast failed: {type(e).__name__})"
    else:
        engine = "cpu"
    if segs is None:
        if engine == "fast":
            engine = "cpu"
        if _local_asr is None:
            from faster_whisper import WhisperModel
            _local_asr = WhisperModel(LOCAL_ASR_MODEL, device="cpu", compute_type="int8")
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            tf.write(wav(pcm))
            path = tf.name
        try:
            kw = {} if LOCAL_ASR_LANG == "auto" else {"language": LOCAL_ASR_LANG}
            segments, _info = _local_asr.transcribe(path, vad_filter=True, **kw)
            segs = list(segments)
            text = "".join(s.text for s in segs).strip()
        finally:
            os.unlink(path)
    LAST_ASR.clear()
    LAST_ASR.update({"engine": engine, "ms": int((time.time() - t0) * 1000)})
    # 声音线索：远处别人说话也会被收进来，要让回复端知道哪些可能是杂音。
    # whisper 自己知道它有多没把握：avg_logprob 越低越含糊，no_speech_prob 越高越像不是人声。
    # 浏览器开着自动增益，所以音量只作参考，主判据是 whisper 的把握度。
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(samples ** 2))) if samples.size else 0.0
    dur = sum(max(0.0, s.end - s.start) for s in segs)
    LAST_AUDIO.clear()
    LAST_AUDIO.update({
        "avg_logprob": round(sum(s.avg_logprob * (s.end - s.start) for s in segs) / dur, 3) if dur else None,
        "no_speech_prob": round(max((s.no_speech_prob for s in segs), default=1.0), 3),
        "rms_dbfs": round(float(20 * np.log10(rms)), 1) if rms > 0 else None,
        "speech_s": round(dur, 1), "turn_s": round(len(pcm) / 2 / SAMPLE_RATE, 1),
    })
    return text


LAST_AUDIO: dict = {}        # 上一轮的声音线索；核心一次只处理一轮，随 turn 交给适配器
LAST_REPLY_META: dict = {}   # 适配器回复的附加信息（目前只有夜里的 ack 文件名）


# ---- TTS=voicemcp：走你自己部署的 TTS 代理（如 Cloudflare worker，key 存在 worker 里不落本地）----
# 接口约定：GET <URL>?text=...[&style=...][&raw_tags=true]，返回 audio/*。没配 URL 就报错。
VOICEMCP_URL = os.getenv("PAIVOICE_VOICEMCP_URL", "")
VOICEMCP_STYLE = os.getenv("PAIVOICE_VOICEMCP_STYLE", "")
MAX_TURN_SECONDS = int(os.getenv("PAIVOICE_MAX_TURN_SECONDS", "60"))
# 断线接回：连接断了先不算挂，这么多秒内带着 call_session_id 连回来就接着同一通（手机切网络、锁屏常这样）
RESUME_WINDOW = float(os.getenv("PAIVOICE_RESUME_SECONDS", "60"))


def wav(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SAMPLE_RATE)
        out.writeframes(pcm)
    return buffer.getvalue()


async def transcribe(http: aiohttp.ClientSession, pcm: bytes) -> str:
    """Return text only. Provider errors are intentionally safe to show."""
    if ASR_PROVIDER == "mock":
        return ""
    if ASR_PROVIDER == "local":
        return await asyncio.get_running_loop().run_in_executor(None, _local_transcribe, pcm)
    if ASR_PROVIDER != "groq" or not ASR_KEY:
        raise RuntimeError("ASR provider is not configured")
    form = aiohttp.FormData()
    form.add_field("file", wav(pcm), filename="turn.wav", content_type="audio/wav")
    form.add_field("model", GROQ_MODEL)
    form.add_field("language", "zh")
    headers = {"Authorization": f"Bearer {ASR_KEY}"}
    async with http.post("https://api.groq.com/openai/v1/audio/transcriptions", data=form, headers=headers) as response:
        if response.status != 200:
            raise RuntimeError(f"ASR request failed ({response.status})")
        return str((await response.json()).get("text", "")).strip()


async def request_reply(http: aiohttp.ClientSession, turn: dict) -> str:
    """Call any PaiVoice Adapter HTTP endpoint.

    It receives {call_session_id, turn_id, transcript} and returns
    {reply: string}.  A production adapter may queue terminal output before
    returning; this core does not need to know which model sits behind it.
    """
    if not ADAPTER_URL:
        return f"我听见了：{turn['transcript']}" if turn["transcript"] else "我没有听清楚。"
    headers = {"content-type": "application/json"}
    if ADAPTER_TOKEN:
        headers["authorization"] = f"Bearer {ADAPTER_TOKEN}"
    async with http.post(ADAPTER_URL.rstrip("/") + "/turn", json=turn, headers=headers,
                         timeout=aiohttp.ClientTimeout(total=120)) as response:
        if response.status != 200:
            raise RuntimeError(f"Adapter request failed ({response.status})")
        result = await response.json()
    LAST_REPLY_META.clear()
    if result.get("ack"):
        LAST_REPLY_META["ack"] = str(result["ack"])     # 夜里代理没接上：适配器指定放哪一条预先合好的应答音
    return str(result.get("reply", "")).strip()


async def synthesize(http: aiohttp.ClientSession, text: str) -> bytes | None:
    """ElevenLabs is optional. Without a TTS provider, the client still gets text."""
    if TTS_PROVIDER == "mock" or not text:
        return None
    if TTS_PROVIDER == "voicemcp":
        if not VOICEMCP_URL:
            raise RuntimeError("TTS provider 'voicemcp' needs PAIVOICE_VOICEMCP_URL (your TTS proxy endpoint)")
        params = {"text": text}
        if VOICEMCP_STYLE:
            params["style"] = VOICEMCP_STYLE
        if "[" in text:
            params["raw_tags"] = "true"
        # Cloudflare 会拦 Python 默认 UA（返回 403），报一个正常的 UA
        async with http.get(VOICEMCP_URL, params=params,
                            headers={"User-Agent": "Mozilla/5.0 (Macintosh) voicecall/1.0"}) as response:
            if response.status != 200 or "audio" not in (response.headers.get("content-type") or ""):
                raise RuntimeError(f"voicemcp TTS failed ({response.status})")
            return await response.read()
    if TTS_PROVIDER != "elevenlabs" or not TTS_KEY or not ELEVEN_VOICE:
        raise RuntimeError("TTS provider is not configured")
    headers = {"xi-api-key": TTS_KEY, "accept": "audio/mpeg", "content-type": "application/json"}
    body = {"text": text, "model_id": "eleven_multilingual_v2"}
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVEN_VOICE}/stream"
    async with http.post(url, headers=headers, json=body) as response:
        if response.status != 200:
            raise RuntimeError(f"TTS request failed ({response.status})")
        return await response.read()


EYE_FILE = os.getenv("PAIVOICE_EYE_FILE", "/tmp/paivoice-eye-latest.jpg")   # 对方摄像头最新一帧；关摄像头/挂断时删

# 陪伴模式：对方在工作学习时挂着摄像头，核心不再逐帧描述，只在离开/回来/小动作/太久没动静时给适配器一条 companion 事件
COMP_ABSENT_SECS = int(os.getenv("PAIVOICE_COMPANION_ABSENT_SECONDS", "120"))      # 走开多久算离开
COMP_NUDGE_COOLDOWN = int(os.getenv("PAIVOICE_COMPANION_NUDGE_SECONDS", "120"))    # 离开/回来/小动作共用的冷却
COMP_STILL_SECS = int(os.getenv("PAIVOICE_COMPANION_STILL_SECONDS", "1800"))       # 多久没动静提醒一次（喝水/站起来轮流）
COMP_ASSESS_MIN = int(os.getenv("PAIVOICE_COMPANION_ASSESS_MIN_SECONDS", "60"))    # 模型最少隔多久问一次
COMP_ASSESS_MAX = int(os.getenv("PAIVOICE_COMPANION_ASSESS_MAX_SECONDS", "300"))   # 没动静也保底问一次
COMP_DIFF_MULT = float(os.getenv("PAIVOICE_COMPANION_DIFF_MULT", "2"))            # 像素差门槛倍数

# 屏幕共享：前端约 2 秒一帧（画面或字幕变了才发），核心攒着，每 SCREEN_STORY_SECS 秒把这几帧按顺序一起交给模型串一次
SCREEN_STORY_SECS = float(os.getenv("PAIVOICE_SCREEN_STORY_SECONDS", "10"))
SCREEN_STORY_FRAMES = int(os.getenv("PAIVOICE_SCREEN_STORY_FRAMES", "5"))
# 一起看电影（前端 setWatchTitle 告诉了片名）：一分钟一段、多挑几帧、剧情讲足，但每段控字数，省回复端的上下文
FILM_STORY_SECS = float(os.getenv("PAIVOICE_FILM_STORY_SECONDS", "60"))
FILM_STORY_FRAMES = int(os.getenv("PAIVOICE_FILM_STORY_FRAMES", "8"))
FILM_MAX_CHARS = int(os.getenv("PAIVOICE_FILM_MAX_CHARS", "400"))


def save_eye_file(jpeg: bytes) -> None:
    try:
        with open(EYE_FILE + ".tmp", "wb") as f:
            f.write(jpeg)
        os.replace(EYE_FILE + ".tmp", EYE_FILE)
    except OSError:
        pass


def remove_eye_file() -> None:
    for path in (EYE_FILE, EYE_FILE + ".tmp"):
        try:
            os.unlink(path)
        except OSError:
            pass


async def notify_adapter(http: aiohttp.ClientSession, event: dict) -> None:
    """可选：把摄像头开关 / 画面描述这类不是"一轮话"的事件 POST 到适配器的 /event。适配器没实现就当没这回事。"""
    if not ADAPTER_URL:
        return
    headers = {"content-type": "application/json"}
    if ADAPTER_TOKEN:
        headers["authorization"] = f"Bearer {ADAPTER_TOKEN}"
    try:
        async with http.post(ADAPTER_URL.rstrip("/") + "/event", json=event, headers=headers,
                             timeout=aiohttp.ClientTimeout(total=10)) as response:
            await response.read()
    except Exception:  # noqa: BLE001
        pass


@dataclass
class Call:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    audio: bytearray = field(default_factory=bytearray)
    active: bool = False
    generation: int = 0
    video: bool = False                       # 对方开着摄像头（通话中可随时开关，和语音并行）
    video_mode: str = "live"                  # live 画面变就描述 / companion 陪伴：只在离开、回来、小动作、太久没动静时开口
                                              # / screen 屏幕共享：每几秒把几帧串成一段（看剧、打游戏）
    eyes: Eyes = field(default_factory=Eyes)
    comp: dict = field(default_factory=dict)
    screen_buf: list = field(default_factory=list)   # 屏幕共享：上次串完之后攒的 (时间, jpeg)
    screen_story_at: float = 0.0
    camera_mode: str = "live"                 # 切到屏幕共享前摄像头用的模式，关屏幕共享后回到它
    ws: object = None                         # 现在挂在这一通上的连接；断线等接回时是 None
    detached_at: float = 0.0                  # 连接断开的时间（等接回中）
    end_task: object = None                   # 等接回的倒计时
    ended: bool = False
    watch_title: str = ""                     # 一起看电影：前端告诉的片名；空 = 普通屏幕共享
    unheard: list = field(default_factory=list)   # 上一轮被打断、没念出来的句子，下一轮交给回复端
    night: dict = field(default_factory=dict)     # 夜间陪伴：{"mode": "night"|"nap", "minutes": N}；空 = 没开

    def companion_reset(self) -> None:
        self.comp = {"present": None, "absent_since": 0.0, "left_reported": False,
                     "last_nudge": 0.0, "last_assess": 0.0, "still_since": time.time(), "reminders": 0}

    def begin_turn(self) -> None:
        self.active = True
        self.audio.clear()

    def end_turn(self) -> bytes:
        self.active = False
        max_bytes = SAMPLE_RATE * 2 * MAX_TURN_SECONDS
        return bytes(self.audio[-max_bytes:])


SCREEN_INTRO = ("对方共享了屏幕，可能在看剧、玩游戏或看网页，想和你一起看。大约每 {secs} 秒来一条 screen 事件："
                "把这几秒的几帧串起来说了什么、发生了什么。想接话就自然地接一句，不用每条都回，也别逐条复述画面")
FILM_INTRO = ("对方共享屏幕和你一起看《{title}》。大约每 {secs} 秒来一条 screen 事件：这段的字幕原文 + 三到五句剧情。"
              "像坐在旁边一起看那样，想接话就接一句，不用每条都回，也别复述剧情")


def clip_text(text: str, limit: int) -> str:
    """超了就在最近的句末截断；句末离得太远就硬截加省略号。"""
    if len(text) <= limit:
        return text
    cut = max(text.rfind(p, 0, limit) for p in "。！？”」")
    return text[:cut + 1] if cut > limit // 2 else text[:limit] + "…"


async def screen_frame(ws, call: Call, http: aiohttp.ClientSession, jpeg: bytes) -> None:
    """屏幕共享：先攒帧（模型在串上一段时来的帧也留着），到点、模型空闲时把这段挑几帧一起交出去。"""
    now = time.time()
    film = call.watch_title
    every, frames = (FILM_STORY_SECS, FILM_STORY_FRAMES) if film else (SCREEN_STORY_SECS, SCREEN_STORY_FRAMES)
    call.screen_buf = [*call.screen_buf[-59:], (now, jpeg)]
    if not call.eyes.enabled or call.eyes.busy or now - call.screen_story_at < every:
        return
    buf, call.screen_buf = call.screen_buf, []
    if len(buf) > frames:                         # 多了就均匀挑，首尾都留
        step = (len(buf) - 1) / (frames - 1)
        buf = [buf[round(i * step)] for i in range(frames)]
    call.screen_story_at = now
    desc = await call.eyes.story(http, [j for _, j in buf], buf[-1][0] - buf[0][0], title=film or None)
    if desc and film:
        desc = clip_text(desc, FILM_MAX_CHARS)
    if desc and call.video and call.video_mode == "screen":
        await send(ws, {"type": "observation", "content": desc})
        await notify_adapter(http, {"type": "screen", "call_session_id": call.id, "text": desc, "frame": EYE_FILE})


def companion_intro(mode: str, title: str = "") -> str:
    if mode == "screen":
        return FILM_INTRO.format(title=title, secs=round(FILM_STORY_SECS)) if title else SCREEN_INTRO.format(secs=round(SCREEN_STORY_SECS))
    if mode != "companion":
        return "对方把摄像头切回实时模式：画面有变化会来 saw 事件"
    return (f"对方开的是陪伴模式：在工作或学习，别主动评论画面。只有离开座位 {COMP_ABSENT_SECS // 60} 分钟、回来了、"
            f"有值得搭话的小动作，或 {COMP_STILL_SECS // 60} 分钟没动静时才会来 companion 事件")


async def companion_frame(ws, call: Call, http: aiohttp.ClientSession, jpeg: bytes) -> None:
    """陪伴模式的状态机：每帧算一次，需要时才问模型；开口只走 nudge()。"""
    c = call.comp
    now = time.time()

    async def nudge(kind: str, text: str) -> None:
        c["last_nudge"] = now
        c["still_since"] = now
        await notify_adapter(http, {"type": "companion", "kind": kind, "call_session_id": call.id, "text": text, "frame": EYE_FILE})

    moved = call.eyes.changed(jpeg, threshold=DIFF_THRESHOLD * COMP_DIFF_MULT)
    since = now - c["last_assess"]
    want = (since >= COMP_ASSESS_MAX
            or (moved and since >= COMP_ASSESS_MIN)
            or (c["present"] is False and since >= COMP_ASSESS_MIN)   # 人不在时盯紧点，好确认离开/回来
            or c["present"] is None)
    if want and call.eyes.enabled and not call.eyes.busy:
        c["last_assess"] = now
        d = await call.eyes.assess(http, jpeg)
        if not d or not call.video or call.video_mode != "companion":
            return
        was = c["present"]
        c["present"] = d["present"]
        if not d["present"]:
            if not c["absent_since"]:
                c["absent_since"] = now
            elif not c["left_reported"] and now - c["absent_since"] >= COMP_ABSENT_SECS:
                c["left_reported"] = True
                mins = int((now - c["absent_since"]) // 60)
                await nudge("left", f"对方离开座位 {mins} 分钟了，画面里没人")
            return
        if was is False and c["left_reported"]:
            c["absent_since"] = 0.0; c["left_reported"] = False
            await nudge("back", f"对方回来了{('，' + d['activity']) if d['activity'] else ''}")
            return
        c["absent_since"] = 0.0; c["left_reported"] = False
        if d["notable"] and now - c["last_nudge"] >= COMP_NUDGE_COOLDOWN:
            await nudge("gesture", f"对方{d['notable']}{('，现在' + d['activity']) if d['activity'] else ''}")
            return
    if c["present"] and now - c["still_since"] >= COMP_STILL_SECS and now - c["last_nudge"] >= COMP_NUDGE_COOLDOWN:
        c["reminders"] += 1
        tip = "喝口水" if c["reminders"] % 2 else "站起来活动一下"
        await nudge("still", f"对方已经 {COMP_STILL_SECS // 60} 分钟没什么动静了，一直在座位上；提醒{tip}")


# 正在进行的通话：call_session_id → Call。断线后留 RESUME_WINDOW 秒等接回
CALLS: dict[str, "Call"] = {}


async def send(ws, message: dict) -> None:
    """连接已经断了（等接回中）就丢掉这条：回复端的话在断线那几秒里说不出去，不该让整轮报错。"""
    if ws is None:
        return
    try:
        await ws.send(json.dumps(message, ensure_ascii=False))
    except Exception:  # noqa: BLE001 —— ConnectionClosed 之类
        pass


async def end_call(call: "Call", http: aiohttp.ClientSession | None, reason: str) -> None:
    """真挂了：挂断键，或者断线后 RESUME_WINDOW 秒没接回。只走一次。"""
    if call.ended:
        return
    call.ended = True
    CALLS.pop(call.id, None)
    if call.end_task and call.end_task is not asyncio.current_task():
        call.end_task.cancel()
    remove_eye_file()
    try:
        if http is not None and not http.closed:
            await notify_adapter(http, {"type": "call_end", "call_session_id": call.id, "reason": reason})
        else:
            async with aiohttp.ClientSession() as h:
                await notify_adapter(h, {"type": "call_end", "call_session_id": call.id, "reason": reason})
    except Exception:  # noqa: BLE001
        pass


async def end_later(call: "Call") -> None:
    try:
        await asyncio.sleep(RESUME_WINDOW)
    except asyncio.CancelledError:
        return
    if call.ws is None and not call.ended:
        await end_call(call, None, "disconnected")


# ---- 显示前的门：whisper 静音段常幻听出视频片尾语，外放的回复也会被麦克风收回来 ----
# 三种不是用户在跟代理说话的东西，在转写显示到页面之前就拦下（不显示、不唤醒，只落账）：
#   幻听句｜背景音（把握度<-1.0 且音量<-35dB；正常对着麦克风说话一般在 -0.35 / -21dB 左右）｜代理自己外放的回声
import collections as _collections, difflib as _difflib, re as _re
HALLUCINATIONS = ("谢谢观看", "感谢观看", "谢谢收看", "感谢收看", "谢谢大家", "请不吝点赞", "請不吝點贊",
                  "订阅", "訂閱", "字幕由", "字幕提供", "amara.org", "明镜与点点", "yoyo television",
                  "thank you for watching", "thanks for watching", "please subscribe",
                  "subtitles by", "ご視聴ありがとうございました")
# 唤醒词：填你给代理起的名字 / 常用称呼（逗号分隔，不分大小写）。转写里带了这些词就不按背景音拦。
WAKE_HINTS = tuple(w.strip().lower() for w in os.getenv("PAIVOICE_WAKE_HINTS", "").split(",") if w.strip())
RECENT_REPLIES = _collections.deque(maxlen=6)   # (时间, 规整后的回复文字)
GATE_LOG = os.path.join(STATE_DIR, "voice_gate.log")
# spoke.log：代理 / 适配器直接从本机音箱放出去的话的账本（JSONL，每行 {ts, by, text, ...}），用来认回声
SPOKE_LOG = os.path.join(STATE_DIR, "spoke.log")
# spoke.log 里哪些 by 值算「真的念出来了」（逗号分隔）；要和写账的那一端（适配器 / voice_say）一致
SPOKE_BY = tuple(w.strip() for w in os.getenv("PAIVOICE_SPOKE_BY", "agent,fallback").split(",") if w.strip())


def _norm(t: str) -> str:
    t = _re.sub(r"\[[^\]]*\]", " ", t.lower())          # 去掉 [softly] 这类语气标签
    return _re.sub(r"[^0-9a-z\u4e00-\u9fff\u3040-\u30ff]+", "", t)


# 只要沾「字幕」一律屏蔽（「字幕志愿者 某某某」之类的幻听变体太多，列不全）
ALWAYS_BLOCK = ("字幕", "志愿者", "志願者")


def gate_reason(transcript: str, audio: dict | None) -> str | None:
    low = transcript.strip().lower()
    if any(h in low for h in ALWAYS_BLOCK):
        return "hallucination"
    if any(h in low for h in HALLUCINATIONS) and len(low) <= 40:
        return "hallucination"
    # 幻听的指纹：只录到一两秒，whisper 却声称听到了一整段（实测「感谢观看」「字幕志愿者」都是录 1.x 秒、自称 30 秒）
    if audio and audio.get("speech_s") and audio.get("turn_s") is not None \
            and audio["speech_s"] > audio["turn_s"] + 2:
        return "hallucination"
    n = _norm(transcript)
    now = time.time()
    recent = list(RECENT_REPLIES) + _recent_spoken(now)
    for t, r in recent:
        if now - t < 90 and len(n) >= 2 and (n in r or _difflib.SequenceMatcher(None, n, r).ratio() > 0.75):
            return "echo"
    if any(w in low for w in WAKE_HINTS):
        return None
    if audio and audio.get("avg_logprob") is not None:
        lp, db = audio["avg_logprob"], audio.get("rms_dbfs")
        if lp < -1.0 and (db is None or db < -35):
            return "background"
    return None


def _recent_spoken(now: float) -> list:
    """不经网页、直接从本机音箱放出去的话（如陪伴事件的回话走 voice_say）也算回声来源。"""
    out = []
    try:
        with open(SPOKE_LOG, "rb") as f:
            f.seek(0, 2); f.seek(max(0, f.tell() - 6000))
            lines = f.read().decode("utf-8", "ignore").splitlines()[-12:]
        import datetime as _dt
        for ln in lines:
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if e.get("by") not in SPOKE_BY or not e.get("text"):
                continue
            ts = _dt.datetime.strptime(e["ts"], "%Y-%m-%dT%H:%M:%S%z").timestamp()
            if now - ts < 90:
                out.append((ts, _norm(e["text"])))
    except (OSError, KeyError, ValueError):
        pass
    return out


def gate_log(reason: str, transcript: str, audio: dict | None) -> None:
    try:
        with open(GATE_LOG, "a") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "why": reason,
                                **({"heard": transcript} if transcript else {}), **(audio or {})},
                               ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---- 流式合成：回话是回复端写完的整段，只把「合成」按句子流出去 ----
# 做法参考上游 pai-voice docs/TTS.md（只借思路）：
#   切句只在句末标点；第一句攒够字数遇逗号就先放；不切进 [标签]；
#   「说话的样子」标签往后句继承、「一下子的动作」不继承；（神态动作）不念；
#   全局一个合成通道、按顺序；第一句不等，后面跟着播放进度走（快播完才合下一句），被打断就收手；
#   没念出来的句子记下，下一轮告诉回复端。
_SENT_END = set("。！？!?；;…\n")
_FIRST_SOFT = set("，,、")
STREAM_MIN_CHARS = int(os.getenv("PAIVOICE_STREAM_MIN_CHARS", "8"))      # 太短的句子并到下一句，免得一字一顿
STREAM_FIRST_CHARS = int(os.getenv("PAIVOICE_STREAM_FIRST_CHARS", "12"))  # 第一句攒到这么多字遇逗号就先放
_ACTION_TAG = re.compile(r"laugh|giggl|chuckl|sigh|kiss|mwah|breath\b|inhal|exhal|gasp|cough|yawn|sniff|gulp|hum|笑|叹|亲|咳|哈欠", re.I)
_TAG = re.compile(r"\[[^\[\]]{1,40}\]")
_STAGE = re.compile(r"（[^（）]{0,40}）")


def split_sentences(text: str) -> list[str]:
    text = _STAGE.sub("", text)
    out, buf, depth = [], "", 0
    for i, ch in enumerate(text):
        buf += ch
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth = max(0, depth - 1)
        elif depth:
            continue
        elif ch in _SENT_END:
            if ch == "…" and i + 1 < len(text) and text[i + 1] == "…":
                continue                                   # 「……」等它写完
            if len(_TAG.sub("", buf).strip()) >= STREAM_MIN_CHARS:
                out.append(buf.strip()); buf = ""
        elif ch in _FIRST_SOFT and not out and len(_TAG.sub("", buf).strip()) >= STREAM_FIRST_CHARS:
            out.append(buf.strip()); buf = ""              # 第一句早点出声
    tail = buf.strip()
    if tail:
        if out and len(_TAG.sub("", tail)) < STREAM_MIN_CHARS:
            out[-1] += tail                                # 尾巴太短：并回上一句
        else:
            out.append(tail)
    out = [x for x in out if _TAG.sub("", x).strip("。！？!?；;…，,、 \n")]
    # 标签继承：没自带「说话样子」标签的句子，补上这一轮最近一个
    style, res = "", []
    for x in out:
        tags = _TAG.findall(x)
        styles = [t for t in tags if not _ACTION_TAG.search(t)]
        if styles:
            style = styles[-1]
        elif style:
            x = style + " " + x
        res.append(x)
    return res


def mp3_seconds(data: bytes) -> float:
    """按第一帧的码率估时长（CBR）；估不出来按 32kbps 算。"""
    i = 0
    if data[:3] == b"ID3" and len(data) > 10:
        i = 10 + ((data[6] & 0x7F) << 21 | (data[7] & 0x7F) << 14 | (data[8] & 0x7F) << 7 | (data[9] & 0x7F))
    kbps = 32
    for j in range(i, min(len(data) - 4, i + 4096)):
        if data[j] == 0xFF and (data[j + 1] & 0xE0) == 0xE0:
            ver, idx = (data[j + 1] >> 3) & 3, (data[j + 2] >> 4) & 0xF
            t1 = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0]
            t2 = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0]
            k = (t1 if ver == 3 else t2)[idx]
            if k:
                kbps = k; i = j
                break
    return max(0.3, (len(data) - i) * 8 / (kbps * 1000))


_TTS_LANE: asyncio.Semaphore | None = None
_SYNTH_TIMES: list = []
TIMING_LOG = os.path.join(STATE_DIR, "voice_timing.log")


async def speak_streamed(call: "Call", http: aiohttp.ClientSession, reply: str, generation: int) -> None:
    global _TTS_LANE
    if _TTS_LANE is None:
        _TTS_LANE = asyncio.Semaphore(1)
    parts = split_sentences(reply)
    play_end = 0.0                 # 估计网页那边念到什么时候
    t0, first_ms, idx = time.time(), None, 0
    try:
        for idx, s in enumerate(parts):
            if idx:
                lead = 1.5 * max(_SYNTH_TIMES[-5:] or [1.5]) + 0.5
                while generation == call.generation and play_end - time.time() > lead:
                    await asyncio.sleep(0.1)
            if generation != call.generation:
                break
            async with _TTS_LANE:
                if generation != call.generation:
                    break
                ts = time.time()
                audio = await synthesize(http, s)
                _SYNTH_TIMES.append(time.time() - ts); del _SYNTH_TIMES[:-10]
            if generation != call.generation:
                break
            if audio:
                await send(call.ws, {"type": "audio", "generation_id": generation,
                                     "data": base64.b64encode(audio).decode("ascii")})
                await send(call.ws, {"type": "audio_sentence_end", "generation_id": generation})
                if first_ms is None:
                    first_ms = int((time.time() - t0) * 1000)
                play_end = max(play_end, time.time()) + mp3_seconds(audio)
        else:
            idx = len(parts)
    finally:
        if idx < len(parts):
            call.unheard = parts[idx:]
        try:
            with open(TIMING_LOG, "a") as f:
                f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "sentences": len(parts),
                                    "spoken": idx, "first_audio_ms": first_ms, "asr": dict(LAST_ASR),
                                    "synth_s": [round(x, 2) for x in _SYNTH_TIMES[-idx:]] if idx else []}) + "\n")
        except OSError:
            pass


# ---- 应答音：转写一出来先轻轻应一声，再等回复端的正文 ----
# 素材不随仓库发布：自己用 TTS 合成几段很短的应答音（零点几秒到一秒，语气轻），放进 ACK_DIR。
# 别用固定整句，听几回就像口令；几条轮着随机、按权重，不连着放同一条。预先合好，不花每轮的合成钱。
# PAIVOICE_ACK_CLIPS 格式：「文件名:权重[:文字]」逗号分隔。文字可省，填了会算进回声比对，免得应答音被麦克风收回来当成用户的话。
# 文件不存在就静默跳过。PAIVOICE_ACK=0 关掉。
ACK_ON = os.getenv("PAIVOICE_ACK", "1") != "0"
ACK_DIR = os.path.expanduser(os.getenv(
    "PAIVOICE_ACK_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "ack")))


def _parse_ack_clips(spec: str) -> list[tuple[str, str, float]]:
    clips = []
    for item in spec.split(","):
        parts = item.strip().split(":", 2)
        if not parts[0]:
            continue
        try:
            weight = float(parts[1]) if len(parts) > 1 and parts[1] else 1.0
        except ValueError:
            weight = 1.0
        clips.append((os.path.basename(parts[0]), parts[2].strip() if len(parts) > 2 else "", max(weight, 0.0)))
    return clips


_ACK_CLIPS = _parse_ack_clips(os.getenv("PAIVOICE_ACK_CLIPS", "ack_1.mp3:3,ack_2.mp3:3,ack_3.mp3:2"))
_ack_cache: dict = {}
_ack_last = ""


async def send_ack(call: "Call", only: str = "") -> None:
    global _ack_last
    if only:                                   # 适配器指定某一条（如夜里代理没接上时）；不受 ACK 开关影响
        fn = os.path.basename(only)
        match = [c for c in _ACK_CLIPS if c[0] == fn]
        text = match[0][1] if match else ""
    else:
        if not ACK_ON or not _ACK_CLIPS:
            return
        import random
        pool = [c for c in _ACK_CLIPS if c[0] != _ack_last] or _ACK_CLIPS
        weights = [c[2] for c in pool]
        fn, text, _w = random.choices(pool, weights=weights if sum(weights) > 0 else None)[0]
    if fn not in _ack_cache:
        try:
            with open(os.path.join(ACK_DIR, fn), "rb") as f:
                _ack_cache[fn] = base64.b64encode(f.read()).decode("ascii")
        except OSError:
            return
    _ack_last = fn
    if text:
        RECENT_REPLIES.append((time.time(), _norm(text)))  # 算代理说过的，免得被当成用户说话的回声
    await send(call.ws, {"type": "audio", "kind": "ack", "generation_id": call.generation, "data": _ack_cache[fn]})


async def answer_turn(ws, call: Call, http: aiohttp.ClientSession, pcm: bytes, supplied_text: str = "") -> None:
    # 发给 call.ws 而不是 ws：这一轮还在想的时候断线接回了，回复要送到新连接上
    if not pcm and not supplied_text:
        await send(call.ws, {"type": "nothing_heard"})
        return
    night = bool(call.night) and not supplied_text
    turn_id = uuid.uuid4().hex
    try:
        transcript = supplied_text or await transcribe(http, pcm)
        if not transcript:
            await send(call.ws, {"type": "nothing_heard"})
            if night:
                await notify_adapter(http, {"type": "night_fragment", "call_session_id": call.id, **call.night, "why": "no_words"})
            return
        if not supplied_text:
            why = gate_reason(transcript, LAST_AUDIO)
            if why:
                gate_log(why, "" if night else transcript, LAST_AUDIO)   # 夜里被拦的只留原因，不留文字
                if night:
                    await notify_adapter(http, {"type": "night_fragment", "call_session_id": call.id, **call.night, "why": why})
                return                      # 静默：不显示、不交给回复端
        await send(call.ws, {"type": "transcript", "call_session_id": call.id, "turn_id": turn_id, "text": transcript})
        if not supplied_text and not night:      # 夜里不放应答音：多半是梦话，清楚的话由适配器决定叫不叫醒代理
            await send_ack(call)
        turn = {"call_session_id": call.id, "turn_id": turn_id, "transcript": transcript}
        if not supplied_text and LAST_AUDIO:
            turn["audio"] = dict(LAST_AUDIO)
        if call.unheard:
            turn["agent_unheard"], call.unheard = call.unheard, []   # 上一轮被打断、没念出来的句子
        if night:
            turn["night"] = dict(call.night)
        if call.video and call.eyes.last_observation:
            turn["observation"] = call.eyes.last_observation      # 最近一次看到的画面，随这轮一起给回复端
        reply = await request_reply(http, turn)
        if not reply:
            if LAST_REPLY_META.get("ack"):
                await send_ack(call, LAST_REPLY_META["ack"])
            return
        call.generation += 1
        generation = call.generation
        await send(call.ws, {"type": "reply_text", "generation_id": generation, "turn_id": turn_id, "text": reply})
        RECENT_REPLIES.append((time.time(), _norm(reply)))
        await speak_streamed(call, http, reply, generation)
        await send(call.ws, {"type": "generation_end", "generation_id": generation})
    except Exception as error:  # do not serialize credentials or provider bodies
        await send(call.ws, {"type": "error", "error": str(error)})


async def session(ws) -> None:
    call = Call()
    explicit = False
    async with aiohttp.ClientSession() as http:
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    if call.active:
                        call.audio.extend(raw)
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                kind = event.get("type")
                if kind == "start":
                    if TOKEN and event.get("token") != TOKEN:
                        await send(ws, {"type": "error", "error": "Unauthorized"})
                        return
                    old = CALLS.get(str(event.get("resume") or ""))
                    if old is not None and not old.ended:
                        # 断线接回：接着同一通，摄像头 / 屏幕共享 / 片名这些状态都在 old 上。
                        # 旧连接还挂着（手机先连上新的、旧的还没断）：新连接接管，旧连接关掉、不算挂断
                        gap = round(time.time() - old.detached_at, 1) if old.ws is None else 0.0
                        prev, old.ws = old.ws, ws
                        if old.end_task:
                            old.end_task.cancel()
                            old.end_task = None
                        old.active, old.audio = False, bytearray()
                        call = old
                        if prev is not None and prev is not ws:
                            try:
                                await prev.close(code=4000, reason="replaced by a new connection")
                            except Exception:  # noqa: BLE001
                                pass
                        await send(ws, {"type": "state", "call_session_id": call.id, "mode": "listening", "resumed": True,
                                        "video": call.video, "video_mode": call.video_mode, "watch_title": call.watch_title})
                        await notify_adapter(http, {"type": "call_resumed", "call_session_id": call.id, "gap_s": gap})
                    else:
                        call.ws = ws
                        CALLS[call.id] = call
                        await send(ws, {"type": "state", "call_session_id": call.id, "mode": "listening"})
                elif kind == "speech_start":
                    call.begin_turn()
                elif kind == "speech_end":
                    pcm = call.end_turn()
                    await send(ws, {"type": "state", "mode": "thinking"})
                    await answer_turn(ws, call, http, pcm)
                    await send(ws, {"type": "state", "mode": "listening"})
                elif kind == "text":
                    await send(ws, {"type": "state", "mode": "thinking"})
                    await answer_turn(ws, call, http, b"", str(event.get("text", "")))
                    await send(ws, {"type": "state", "mode": "listening"})
                elif kind == "interrupt":
                    call.generation += 1
                    await send(ws, {"type": "interrupted"})
                elif kind == "video":
                    on = bool(event.get("on"))
                    source = "screen" if event.get("source") == "screen" else "camera"
                    if on and source == "screen" and call.video_mode != "screen":     # 开屏幕共享：记下摄像头原来的模式
                        call.camera_mode, call.video_mode = call.video_mode, "screen"
                        call.screen_buf, call.screen_story_at = [], 0.0
                    elif not on and call.video_mode == "screen":                     # 关屏幕共享：回到摄像头原来的模式
                        call.video_mode = call.camera_mode
                    if on != call.video or source == "screen":
                        call.video = on
                        call.companion_reset()
                        if not on:
                            remove_eye_file()
                        await send(ws, {"type": "video", "on": on, "source": source, "eyes": call.eyes.enabled, "mode": call.video_mode})
                        await notify_adapter(http, {"type": "camera", "call_session_id": call.id, "on": on, "source": source,
                                                    "mode": call.video_mode, "frame": EYE_FILE if on else None,
                                                    **({"text": companion_intro(call.video_mode, call.watch_title)} if on and call.video_mode in ("companion", "screen") else {})})
                elif kind == "watch":
                    # 一起看电影：{"type":"watch","title":"片名"}；title 空 = 不看了，回到普通屏幕共享
                    title = str(event.get("title") or "").strip()[:60]
                    if title != call.watch_title:
                        call.watch_title = title
                        call.screen_buf, call.screen_story_at = [], 0.0
                        await send(ws, {"type": "watch", "title": title})
                        if call.video and call.video_mode == "screen":
                            await notify_adapter(http, {"type": "camera", "call_session_id": call.id, "on": True, "source": "screen",
                                                        "mode": "screen", "frame": EYE_FILE, "text": companion_intro("screen", title)})
                elif kind == "video_mode":
                    mode = "companion" if event.get("mode") == "companion" else "live"
                    if call.video_mode == "screen":           # 屏幕共享中切的是摄像头模式：记下，关了屏幕共享再用
                        call.camera_mode = mode
                        await send(ws, {"type": "video_mode", "mode": "screen", "camera_mode": mode})
                    elif mode != call.video_mode:
                        call.video_mode = mode
                        call.companion_reset()
                        await send(ws, {"type": "video_mode", "mode": mode})
                        if call.video:
                            await notify_adapter(http, {"type": "camera", "call_session_id": call.id, "on": True, "mode": mode,
                                                        "frame": EYE_FILE, "text": companion_intro(mode)})
                elif kind == "frame":
                    if not call.video:
                        continue
                    try:
                        jpeg = base64.b64decode(event.get("data", ""))
                    except Exception:  # noqa: BLE001
                        continue
                    save_eye_file(jpeg)                                # 原画面永远留最新一帧给回复端自己看
                    if call.video_mode == "screen":
                        await screen_frame(ws, call, http, jpeg)
                    elif call.video_mode == "companion":
                        await companion_frame(ws, call, http, jpeg)
                    elif call.eyes.should_describe(jpeg):
                        desc = await call.eyes.describe(http, jpeg)
                        if desc and call.video:
                            await send(ws, {"type": "observation", "content": desc})
                            await notify_adapter(http, {"type": "saw", "call_session_id": call.id, "text": desc, "frame": EYE_FILE})
                elif kind == "night":
                    # 夜间陪伴开关：{"type":"night","on":true,"mode":"night"|"nap","minutes":150}
                    # 核心只转写、过闸门、把碎片计数交给适配器，不做任何判断；这不是医疗监护，会漏听。
                    # 紧急情况请直接联系身边的人或当地急救电话。
                    if event.get("on"):
                        mode = "nap" if event.get("mode") == "nap" else "night"
                        try:
                            minutes = max(10, min(360, int(event.get("minutes") or (40 if mode == "nap" else 150))))
                        except (TypeError, ValueError):
                            minutes = 40 if mode == "nap" else 150
                        call.night = {"mode": mode, "minutes": minutes}
                    else:
                        call.night = {}
                    await send(ws, {"type": "night", "on": bool(call.night), **call.night})
                    await notify_adapter(http, {"type": "night", "call_session_id": call.id, "on": bool(call.night), **call.night})
                elif kind == "hangup":
                    explicit = True
                    return
        except ConnectionClosed:
            pass                                  # 断线 / 被新连接接管：下面按情况留着等接回或什么都不做
        finally:
            if explicit:
                await end_call(call, http, "hangup")
            elif call.ws is ws and not call.ended and call.id in CALLS:
                # 连接断了、不是挂断键：先留着这一通等接回
                call.ws, call.detached_at, call.active = None, time.time(), False
                call.end_task = asyncio.create_task(end_later(call))
            # call.ws 已经是别的连接：被新连接接管了，什么都不做


async def main() -> None:
    async with serve(session, HOST, PORT, max_size=None):
        print(f"PaiVoice listening on ws://{HOST}:{PORT}")
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
