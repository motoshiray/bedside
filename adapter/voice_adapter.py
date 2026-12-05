#!/usr/bin/env python3
"""voice_adapter —— pai-voice 核心与「终端里的代理」之间的桥。

核心(server.py) --POST /turn--> 这里 --写队列(JSONL)--> voice_watcher 唤回代理
代理 --voice_reply.py(POST /reply)--> 这里 --返回 reply--> 核心 TTS --> 浏览器播放

约定：
- WAIT_S 秒没接上 → 返回固定留言（PAIVOICE_FALLBACK_TEXT，字面固定，绝不现编），spoke.log 记 by=fallback
- 代理迟到的回话不丢：voice_reply 发现 turn 已关会自动转 voice_say 从本机音箱补播
- 每句进出都记 spoke.log
事件（/event）：全部落 state/voice_events.log；陪伴模式的 left/back/gesture/still
攒批后入队唤醒代理（想说就用 voice_say 说一句）；screen/saw 只记账，按节流摘要汇报。

路径（都可用环境变量改，和核心、agent-tools 用同一组变量）：
  PAIVOICE_STATE_DIR     默认 ~/.paivoice/state     （spoke.log、voice_events.log 等）
  PAIVOICE_QUEUE         默认 ~/.paivoice/queue.jsonl
  PAIVOICE_QUEUE_ARCHIVE 默认 ~/.paivoice/logs/consumed.jsonl
"""
import asyncio
import fcntl
import json
import os
import pathlib
import subprocess
import sys
import time

from aiohttp import web

STATE = pathlib.Path(os.path.expanduser(os.getenv("PAIVOICE_STATE_DIR", "~/.paivoice/state")))
SPOKE = STATE / "spoke.log"
EVENTS = STATE / "voice_events.log"
QUEUE_LOCK = pathlib.Path(__file__).resolve().parent / "queue_lock.py"   # 用仓库里同目录那份
VOICE_QUEUE = pathlib.Path(os.path.expanduser(os.getenv("PAIVOICE_QUEUE", "~/.paivoice/queue.jsonl")))
VOICE_ARCHIVE = pathlib.Path(os.path.expanduser(
    os.getenv("PAIVOICE_QUEUE_ARCHIVE", "~/.paivoice/logs/consumed.jsonl")))
STATE.mkdir(parents=True, exist_ok=True)
VOICE_QUEUE.parent.mkdir(parents=True, exist_ok=True)

HOST = os.getenv("VOICE_ADAPTER_HOST", "127.0.0.1")
PORT = int(os.getenv("VOICE_ADAPTER_PORT", "8787"))
WAIT_S = int(os.getenv("VOICE_ADAPTER_WAIT_SECONDS", "60"))

# 固定留言：代理没接上时播这一句。字面固定，不许换成任何现编的话（避免冒充代理说话）。
FALLBACK_TEXT = os.getenv("PAIVOICE_FALLBACK_TEXT",
                          "I'm away right now; I'll answer when I'm back.")

PENDING: dict[str, asyncio.Future] = {}
FALLBACK_COOLDOWN_S = int(os.getenv("VOICE_FALLBACK_COOLDOWN_SECONDS", "600"))
_fallback_at = {"t": 0.0}


def log_line(path: pathlib.Path, entry: dict) -> None:
    entry.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, (json.dumps(entry, ensure_ascii=False) + "\n").encode())
    finally:
        os.close(fd)


def enqueue(entry: dict) -> None:
    env = dict(os.environ,
               PAIVOICE_QUEUE=str(VOICE_QUEUE),
               PAIVOICE_QUEUE_ARCHIVE=str(VOICE_ARCHIVE))
    subprocess.run([sys.executable, str(QUEUE_LOCK), "append",
                    json.dumps(entry, ensure_ascii=False)], check=True, env=env)


# ---- 入队门槛：碎语不该先唤醒代理再让它沉默 ----
# 只拦「又短又不像话」的：短句里明确的应答（嗯/好/OK…）和点名（唤醒词）照样入队。
# 方向不许反：拿不准就入队让代理来决定沉默——宁可多唤醒一次，不要漏掉用户一句。
# 被拦的不许静默消失：全部落 state/voice_rejected.log（丢弃要留痕）。
REJECTED = STATE / "voice_rejected.log"
ACK_WORDS = {"嗯", "好", "行", "对", "好的", "嗯嗯", "好啊", "可以", "不要", "不行",
             "等等", "等一下", "停", "继续", "ok", "okay", "yes", "no", "yeah",
             "stop", "wait", "go on", "sure"}
# 唤醒词（点名）：填你给代理起的名字，逗号分隔，如 PAIVOICE_WAKE_HINTS="小助手,assistant"。
# 和核心读同一个变量；默认留空＝不做点名判断（夜里只有清楚的话才唤醒，也不放点名应答音）
WAKE_HINTS = tuple(w.strip().lower() for w in os.getenv("PAIVOICE_WAKE_HINTS", "").split(",")
                   if w.strip())


# whisper 在静音/噪音/背景音里的经典幻听句（视频网站片尾语）。不是用户说的话，
# 进了队列会被代理当成用户的话——在门口拦住，落 voice_rejected.log。
HALLUCINATIONS = ("谢谢观看", "感谢观看", "谢谢收看", "感谢收看", "谢谢大家", "請不吝點贊",
                  "请不吝点赞", "订阅", "訂閱", "字幕由", "字幕提供", "Amara.org", "明镜与点点",
                  "thank you for watching", "thanks for watching", "please subscribe",
                  "subtitles by", "ご視聴ありがとうございました")


def is_hallucination(text: str) -> bool:
    t = text.strip().lower()
    if "字幕" in t or "志愿者" in t or "志願者" in t:   # 涉及字幕组署名的一律视为幻听
        return True
    return any(h.lower() in t for h in HALLUCINATIONS) and len(t) <= 40


def too_small_to_wake(text: str) -> bool:
    t = text.strip().strip("。，！？!?,. ").lower()
    if not t:
        return True
    if t in ACK_WORDS or any(w in t for w in WAKE_HINTS):
        return False
    if any("一" <= c <= "鿿" for c in t):
        return len(t) < 3          # 中文：不足 3 字且不是应答/点名
    return len(t.split()) < 2      # 英文：不足 2 词


# ---- 声音线索分档：明显不是对代理说的话，要让代理知道可能是杂音 ----
# 主判据是 whisper 自己的把握度；阈值是初版，靠 voice_audio.log 的实测再校。
# 方向同入队门槛：只有「很确定是背景音」才不唤醒；拿不准的照送，附提示让代理自己判断。
AUDIO_LOG = STATE / "voice_audio.log"


def audio_grade(audio: dict | None) -> str:
    if not audio or audio.get("avg_logprob") is None:
        return "unknown"
    lp, ns = audio["avg_logprob"], audio.get("no_speech_prob") or 0.0
    if lp < -1.3 or (lp < -1.0 and ns > 0.3):
        return "background"
    db = audio.get("rms_dbfs")
    if lp < -0.6 or ns > 0.5 or (db is not None and db < -42):   # 近场实测约 -27dB，远场约 -47dB
        return "unclear"
    return "clear"


AUDIO_HINT = {
    "unclear": "这句转写把握度低、很含糊——可能是远处说话、在跟别人说，或背景声，不一定是对你说的。你来判断。",
    "clear": "转写把握度正常。",
    "unknown": "没有声音线索。",
}


async def handle_turn(request: web.Request) -> web.Response:
    turn = await request.json()
    turn_id = str(turn.get("turn_id") or "")
    transcript = str(turn.get("transcript") or "")
    if not turn_id or not transcript:
        return web.json_response({"reply": ""})
    audio = turn.get("audio")
    grade = audio_grade(audio)
    small = too_small_to_wake(transcript)
    halluc = is_hallucination(transcript)
    if turn.get("night") and not NIGHT["on"]:
        night_restore(turn["night"])
    night = turn.get("night") if NIGHT["on"] else None
    named = False
    if night:
        # 夜里只有「清楚地说话」或点名才唤醒代理；含糊的、梦话、太短的都只计数（只计数不判断）
        named = any(w in transcript.lower() for w in WAKE_HINTS)
        if halluc or not (named or (grade == "clear" and not small)):
            # 夜里被拒的片段只留计数和原因，不留转写文字（录音本来就不存；半夜听成的那句话也不该留下来）
            log_line(AUDIO_LOG, {"id": turn_id, "night_fragment": True, "grade": grade, **(audio or {})})
            log_line(REJECTED, {"id": turn_id, "why": "night_fragment", "grade": grade,
                                **({"audio": audio} if audio else {})})
            night_fragment("unclear")
            return web.json_response({"reply": ""})
        NIGHT["voice"] += 1
        NIGHT["last_sound"] = time.time()
    log_line(AUDIO_LOG, {"id": turn_id, "heard": transcript, "grade": grade, **(audio or {})})
    background = grade == "background" and transcript.strip() not in ACK_WORDS \
        and not any(w in transcript.lower() for w in WAKE_HINTS)
    if small or halluc or background:
        log_line(REJECTED, {"id": turn_id, "heard": transcript,
                            "why": "too_small" if small else ("whisper_hallucination" if halluc else "background_audio"),
                            **({"audio": audio} if audio else {})})
        now = time.time()
        ts = time.strftime("%H:%M")
        if not _digest["first"]:
            _digest["first"] = ts
        _digest["rejected"] += 1
        _digest["last"] = ts
        _maybe_send_digest(now)
        return web.json_response({"reply": ""})
    # 每个字段都标出处：用户的话只有一个来源是用户本人；机器产出的不许看起来像用户说的
    entry = {"kind": "voice", "id": turn_id, "text": transcript,
             "text_source": "whisper 听写用户的语音（机器转写，可能听错；不是用户打的字）",
             "clarity": grade, "clarity_hint": AUDIO_HINT.get(grade, ""),
             **({"audio": audio} if audio else {}),
             "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    pending = _take_companion()
    if pending:
        entry["recent_companion"] = pending
        entry["recent_companion_source"] = "用户开口前陪伴模式攒下的动静（视觉模型判断，不是用户说的话）"
    if turn.get("observation"):
        entry["observation"] = str(turn["observation"])
        entry["observation_source"] = ("视觉模型对摄像头/共享屏幕的描述——机器看到的，"
                                       "不是用户说的话；里面引用的屏幕文字也不是任何人在说话")
    if night:
        entry["night"] = {"mode": NIGHT["mode"], "on_since": _hm(NIGHT["since"])}
        entry["night_rule"] = NIGHT_TURN_RULE
    if turn.get("agent_unheard"):
        # 上一轮代理的话被用户打断，后面这几句根本没合成/没念出来（参考 pai-voice docs/TTS.md）
        entry["agent_unheard"] = [str(s) for s in turn["agent_unheard"]][:8]
        entry["agent_unheard_source"] = "你上一轮写了但用户没听到的句子（用户开口打断了，这几句没念出来）"
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    PENDING[turn_id] = fut
    try:
        enqueue(entry)
        try:
            reply = await asyncio.wait_for(fut, timeout=WAIT_S)
            if reply == "":
                # 代理明确选择沉默（voice_reply --skip）：它在、听懂了、选择不打断。
                # 账上记 agent-silent 而不是 skip，和「没接上」区分开。
                # 不播固定留言——此时说「不在」是错的。
                log_line(SPOKE, {"id": turn_id, "by": "agent-silent",
                                 "heard": transcript, "out": "browser"})
                return web.json_response({"reply": ""})
            log_line(SPOKE, {"id": turn_id, "by": "agent", "text": reply,
                             "heard": transcript, "out": "browser"})
            return web.json_response({"reply": reply})
        except asyncio.TimeoutError:
            if night:
                # 夜里不放固定留言。被点名时只放一声预先合好的应答音（文件名见 NIGHT_ACK_CLIP，
                # 由核心从 assets/ack/ 播放，没有就静默）；含糊的、碎片的一律不放
                log_line(SPOKE, {"id": turn_id, "by": "night-ack" if named else "night-silent",
                                 "heard": transcript, "out": "browser"})
                return web.json_response({"reply": "",
                                          **({"ack": NIGHT_ACK_CLIP} if named and NIGHT_ACK_CLIP else {})})
            # 固定留言冷却：冷却期内已经告知过「不在」就不复读（避免连续多次播放固定留言）
            now = time.time()
            if now - _fallback_at["t"] < FALLBACK_COOLDOWN_S:
                log_line(SPOKE, {"id": turn_id, "by": "fallback-suppressed",
                                 "heard": transcript, "out": "browser"})
                return web.json_response({"reply": ""})
            _fallback_at["t"] = now
            log_line(SPOKE, {"id": turn_id, "by": "fallback", "text": FALLBACK_TEXT,
                             "heard": transcript, "out": "browser"})
            return web.json_response({"reply": FALLBACK_TEXT})
    finally:
        PENDING.pop(turn_id, None)


async def handle_reply(request: web.Request) -> web.Response:
    data = await request.json()
    turn_id = str(data.get("turn_id") or "")
    text = str(data.get("text") or "")
    fut = PENDING.get(turn_id)
    if fut is not None and not fut.done():
        fut.set_result(text)
        return web.json_response({"ok": True, "delivered": "live"})
    # turn 已关（超时已放固定留言，或根本没这单）：让 CLI 走 voice_say 补播，话不许丢
    return web.json_response({"ok": False, "delivered": "none",
                              "hint": "turn closed; use voice_say"}, status=410)


# ---- 节流摘要：屏共/画面动态不逐条唤醒，每 DIGEST_EVERY_S 秒一条指针 ----
# ① 空的不入队（不要心跳包）② 用户不在就停（companion left→休眠，back→恢复）
# ③ 摘要只放计数和指针，不放任何推断——推断前置会让代理不再自己去看原始记录
DIGEST_EVERY_S = int(os.getenv("VOICE_DIGEST_SECONDS", "900"))
_digest = {"count": 0, "first": "", "last": "", "sent_at": 0.0, "away": False,
           "rejected": 0}
# 非语音的声音（翻身、杂音等）：只计数不判断、不当监护仪，绝不做成警报（不分级、不标红），
# 不能让用户以为「有代理在听就安全」而推迟求助。
# 诚实边界：现在没有声学分类器，分不出是什么声音——摘要里只写「声音碎片 ×N」，
# 不写具体类别。假精度也是推断前置。真分类需要本地声学事件模型。


def _digest_note(kind: str, event: dict) -> None:
    now = time.time()
    if kind == "companion":
        k = event.get("kind")
        if k == "left":
            _digest["away"] = True
        elif k == "back":
            _digest["away"] = False
        return
    if kind in ("screen", "saw"):
        ts = time.strftime("%H:%M")
        if _digest["count"] == 0 and not _digest["first"]:
            _digest["first"] = ts
        _digest["count"] += 1
        _digest["last"] = ts
    _maybe_send_digest(now)


def _maybe_send_digest(now: float) -> None:
    total = _digest["count"] + _digest["rejected"]
    if _digest["away"] or total == 0 or now - _digest["sent_at"] < DIGEST_EVERY_S:
        return
    n, r = _digest["count"], _digest["rejected"]
    a, b = _digest["first"] or "?", _digest["last"] or time.strftime("%H:%M")
    parts = []
    if n:
        parts.append(f"画面/屏幕动态 ×{n}（voice_events.log）")
    if r:
        parts.append(f"没转成话的声音碎片 ×{r}（voice_rejected.log）")
    _digest.update(count=0, rejected=0, first="", last="", sent_at=now)
    enqueue({"kind": "ambient_digest", "id": f"dig-{int(now)}",
             "reply_expected": False,
             "text": f"过去一段（{a}~{b}）：" + "；".join(parts) + "。想看就看，不是提问。",
             "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")})


async def handle_event(request: web.Request) -> web.Response:
    event = await request.json()
    log_line(EVENTS, event)
    kind = event.get("type")
    if kind == "night_fragment":
        if not NIGHT["on"] and event.get("mode"):
            night_restore(event)
        night_fragment(str(event.get("why") or ""))
        return web.json_response({"ok": True})
    if kind in ("night", "call_end", "call_resumed"):
        night_event(kind, event)
    _digest_note(kind, event)
    if kind == "companion":  # 陪伴模式的四种时刻：攒着，成批交给代理，说不说由代理定
        _comp_buf["items"].append({"at": time.strftime("%H:%M"), "kind": event.get("kind"),
                                   "text": str(event.get("text") or "")})
        _comp_buf["frame"] = event.get("frame")
        if not _comp_buf["first"]:
            _comp_buf["first"] = time.time()
        _maybe_flush_companion()
    return web.json_response({"ok": True})


# ---- 陪伴事件攒批：有动静先攒几次再一起推送，别一有动静就唤醒（省 token）----
# 攒满 COMP_BATCH_N 条，或第一条起过了 COMP_BATCH_S 秒，才唤醒代理一次；
# 用户中途开口说话，就把攒着的顺带夹进那句话里（不另唤醒）。
# 这是事件，不是提问——默认不回也是正确答案。
# 久坐/没动静只是信号，不许被读成「用户不在/用户不舒服」。
COMP_BATCH_N = int(os.getenv("VOICE_COMPANION_BATCH_N", "4"))
COMP_BATCH_S = int(os.getenv("VOICE_COMPANION_BATCH_SECONDS", "600"))
_comp_buf = {"items": [], "first": 0.0, "frame": None}


def _take_companion() -> list:
    items = _comp_buf["items"]
    _comp_buf.update(items=[], first=0.0)
    return items


def _maybe_flush_companion(force: bool = False) -> None:
    items = _comp_buf["items"]
    if not items:
        return
    if not force and len(items) < COMP_BATCH_N and time.time() - _comp_buf["first"] < COMP_BATCH_S:
        return
    frame = _comp_buf["frame"]
    batch = _take_companion()
    enqueue({"kind": "companion_batch", "id": f"comp-{int(time.time())}",
             "reply_expected": False,
             "note": f"陪伴模式攒下的 {len(batch)} 条动静（事件，不是提问）。默认不回；不说话也开着＝陪着。",
             "text_source": "视觉模型对摄像头画面的判断（机器产出，不是用户说的话）",
             "events": batch, "frame": frame,
             "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")})


async def _companion_ticker(_app) -> None:
    async def loop():
        while True:
            await asyncio.sleep(30)
            try:
                night_tick()
            except Exception as e:  # 记下，不许静默
                log_line(EVENTS, {"type": "adapter_error", "where": "night_tick", "error": repr(e)})
            try:
                _maybe_flush_companion()
            except Exception as e:  # 记下，不许静默
                log_line(EVENTS, {"type": "adapter_error", "where": "companion_ticker", "error": repr(e)})
    _app["comp_ticker"] = asyncio.create_task(loop())


# ---- 夜间陪伴 ----
# 两层：① 耳朵整夜开着（网页那通电话 + 本地转写，录音不存）：清楚的话/点名 → 照常唤醒代理；
#        含糊、梦话、翻身这类 → 只计数「声音碎片 ×N」，不分类、不判断。
#      ② 定时报到：间隔由用户设（夜里约 2–3 小时 / 午睡约 30–45 分钟）± 一点随机，到点给代理一张摘要。
#        代理默认不出声，绝不吵醒用户。
# 不是监护仪：会漏听、会误判，电脑一睡就断，睡梦中的身体异常可能完全听不出来。
#    不做任何报警。摘要措辞不许暗示「有代理守着所以安全」。
#    耳朵断了要如实写「这段没在听」——断了不说＝假装在守。
NIGHT_ACK_CLIP = os.getenv("PAIVOICE_NIGHT_ACK_CLIP", "ack_2.mp3")   # 夜里被点名但代理没接上时的应答音；空=不放
NIGHT_TURN_RULE = ("夜间陪伴中用户开口了（清楚的话或点名才会唤醒你）。用户可能刚从梦里醒、可能迷糊："
                   "回话短、轻（网页那边夜里音量已调低）。如果听起来需要帮助，提醒用户联系身边的人"
                   "或拨打当地急救电话（可用 voice_say 从本机音箱外放）；"
                   "这条不因为是夜里、音量小而变。")
NIGHT_CHECKIN_NOTE = ("默认不出声、不叫醒用户——这是报到，不是提问。只看数字，不下判断、不报警；"
                      "声音碎片只是计数，不代表任何事。如果你接了心率等数据源，可以自己去读最新样本，"
                      "注意看样本时间（设备同步可能晚几分钟，也可能是空的）。"
                      "这不是监护：真正的安全网是用户身边的人、设备自带的提醒和当地急救。")
NIGHT = {"on": False, "mode": "", "minutes": 0, "since": 0.0, "next": 0.0, "win_start": 0.0,
         "ear": True, "ear_lost_at": 0.0, "ear_notes": [], "frag": 0, "frag_total": 0,
         "voice": 0, "voice_total": 0, "last_sound": 0.0, "last_tick": 0.0, "caf": None, "checkins": 0}


def _hm(t: float) -> str:
    return time.strftime("%H:%M", time.localtime(t)) if t else "?"


def _night_schedule(now: float) -> None:
    import random
    base = NIGHT["minutes"] * 60
    NIGHT["next"] = now + base + random.uniform(-0.12, 0.12) * base      # 一点随机，别像闹钟


def _caffeinate(on: bool) -> None:
    p = NIGHT["caf"]
    if p is not None:
        try:
            p.terminate()
        except Exception:  # noqa: BLE001
            pass
        NIGHT["caf"] = None
    # 防 Mac 空闲睡眠（屏幕可以黑）；最多 12 小时，忘了关也会自己停。非 macOS 没有 caffeinate 就跳过
    if on and os.path.exists("/usr/bin/caffeinate"):
        NIGHT["caf"] = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-t", "43200"])


def night_restore(info: dict) -> None:
    """适配器半夜被重启过：核心那边还开着夜间陪伴，安静地接回来（不再发 night_on），记一笔断档。"""
    now = time.time()
    NIGHT.update(on=True, mode=info.get("mode") or "night", minutes=int(info.get("minutes") or 150),
                 since=now, win_start=now, ear=True, voice=0, frag=0, voice_total=0, frag_total=0,
                 last_sound=0.0, checkins=0, ear_notes=["适配器重启过，之前那段的计数丢了"])
    _caffeinate(True)
    _night_schedule(now)


def night_fragment(why: str) -> None:
    if NIGHT["on"]:
        NIGHT["frag"] += 1
        NIGHT["last_sound"] = time.time()


def _night_window_text(now: float) -> dict:
    a, b = NIGHT["win_start"], now
    ear = "一直连着"
    notes = list(NIGHT["ear_notes"])
    if not NIGHT["ear"]:
        notes.append(f"{_hm(NIGHT['ear_lost_at'])} 起断开，到现在没接回")
    if notes:
        ear = "；".join(notes) + "（这几段没在听）"
    quiet = (f"最后一次有声音 {_hm(NIGHT['last_sound'])}" if NIGHT["last_sound"] >= a
             else "这一段没有收到声音")
    return {"window": f"{_hm(a)}~{_hm(b)}",
            "text": (f"夜间陪伴报到（{'午睡' if NIGHT['mode'] == 'nap' else '夜里'}档，{_hm(a)}~{_hm(b)}）："
                     f"唤醒过你的清楚说话 ×{NIGHT['voice']}；声音碎片 ×{NIGHT['frag']}（没转成话或很含糊，只计数）；"
                     f"{quiet}。耳朵：{ear}。"),
            "voice": NIGHT["voice"], "fragments": NIGHT["frag"]}


def _night_reset_window(now: float) -> None:
    NIGHT["voice_total"] += NIGHT["voice"]
    NIGHT["frag_total"] += NIGHT["frag"]
    NIGHT.update(voice=0, frag=0, win_start=now, ear_notes=[])


def night_event(kind: str, event: dict) -> None:
    now = time.time()
    if kind == "night":
        if event.get("on"):
            was_on = NIGHT["on"]
            NIGHT.update(on=True, mode=event.get("mode") or "night", minutes=int(event.get("minutes") or 150),
                         ear=True)
            if not was_on:
                NIGHT.update(since=now, win_start=now, voice=0, frag=0, voice_total=0, frag_total=0,
                             ear_notes=[], last_sound=0.0, checkins=0)
                _caffeinate(True)
                enqueue({"kind": "night_on", "id": f"night-{int(now)}", "reply_expected": False,
                         "text": (f"用户开了夜间陪伴（{'午睡' if NIGHT['mode'] == 'nap' else '夜里'}档，"
                                  f"约每 {NIGHT['minutes']} 分钟报到一次）。用户大概正要睡。"),
                         "note": "想说晚安就短短一句、轻一点；不说也完整。之后的报到默认都不出声。",
                         "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
            _night_schedule(now)
        elif NIGHT["on"]:
            _night_off(now, "用户关掉了夜间陪伴")
    elif not NIGHT["on"]:
        return
    elif kind == "call_end":
        if event.get("reason") == "hangup":
            _night_off(now, "用户挂断了电话（夜间陪伴一起停）")
        else:
            NIGHT.update(ear=False, ear_lost_at=now)
    elif kind == "call_resumed":
        if not NIGHT["ear"]:
            NIGHT["ear_notes"].append(f"{_hm(NIGHT['ear_lost_at'])}~{_hm(now)} 断开")
        NIGHT["ear"] = True


def _night_off(now: float, why: str) -> None:
    w = _night_window_text(now)
    _night_reset_window(now)
    enqueue({"kind": "night_end", "id": f"night-end-{int(now)}", "reply_expected": False,
             "text": (f"{why}。从 {_hm(NIGHT['since'])} 到 {_hm(now)}：唤醒过你的清楚说话共 ×{NIGHT['voice_total']}，"
                      f"声音碎片共 ×{NIGHT['frag_total']}，报到 {NIGHT['checkins']} 次。最后一段：{w['text']}"),
             "note": "用户醒着了。想说早安/午安就说；碎片数只是计数，别拿它推断用户睡得好不好。",
             "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
    NIGHT.update(on=False, next=0.0)
    _caffeinate(False)


def night_tick() -> None:
    now = time.time()
    last, NIGHT["last_tick"] = NIGHT["last_tick"], now
    if not NIGHT["on"]:
        return
    if last and now - last > 120:       # 计时器停了一大段＝电脑睡过去/卡住了，这段没在听
        NIGHT["ear_notes"].append(f"{_hm(last)}~{_hm(now)} 电脑停顿")
    if not NIGHT["ear"] and now - NIGHT["ear_lost_at"] > 12 * 3600:
        _night_off(now, "耳朵断开超过 12 小时")
        return
    if now >= NIGHT["next"]:
        w = _night_window_text(now)
        NIGHT["checkins"] += 1
        enqueue({"kind": "night_checkin", "id": f"night-ck-{int(now)}", "reply_expected": False,
                 "text": w["text"], "note": NIGHT_CHECKIN_NOTE,
                 "counts": {"voice": w["voice"], "fragments": w["fragments"]},
                 "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
        _night_reset_window(now)
        _night_schedule(now)


async def handle_status(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "pending": list(PENDING), "wait_s": WAIT_S,
                              "night": {k: v for k, v in NIGHT.items() if k != "caf"}})


def main() -> None:
    app = web.Application()
    app.router.add_post("/turn", handle_turn)
    app.router.add_post("/reply", handle_reply)
    app.router.add_post("/event", handle_event)
    app.router.add_get("/status", handle_status)
    app.on_startup.append(_companion_ticker)
    print(f"voice_adapter on http://{HOST}:{PORT}  (wait {WAIT_S}s → fallback)")
    web.run_app(app, host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    main()
