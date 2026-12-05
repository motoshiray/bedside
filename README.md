Required Notice: Copyright (c) 2026 tianyupaipai-cmd (https://github.com/tianyupaipai-cmd/pai-voice)

# bedside

在浏览器里和**终端里的 AI 代理**（比如 Claude Code 的一个会话）打电话，也可以整夜开着，陪在床边。

基于 [pai-voice](https://github.com/tianyupaipai-cmd/pai-voice) 改出来（通话核心和浏览器引擎来自它，许可也沿用它的）。思路沿用上游：本地转写 → 交给回复端 → 合成语音播回浏览器。在此基础上加了几样东西：

- 接电话的是一个**真正在终端里干活的代理**本人，带着它自己的记忆、上下文和工具；
- 转写跑在 Apple 芯片的 GPU 上，一句不到 1 秒；
- 回话之后按句子流式合成、念出来；
- 一个可以整夜开着的「夜间陪伴」模式；
- 一个最小的手表心率接收服务。

> **先说清楚这里的「流式」是什么。** 回复端想好怎么回的那段（常常要 20–60 秒）**不是流式的**：话必须由代理本人完整写完，这是这套设计的出发点，也就是不让一个小模型替代理接话。流式只做两头：①代理写完后，第一句合成好就先念，后面边念边合成；②用户说完先放一段很短的应答音（「嗯」），表示听到了。加上快速转写，每轮能省下 5–8 秒，但代理想的那段时间还在。想要亚秒级接话，请直接用实时语音模型。

## 结构

```
浏览器 web/ ──WebSocket──▶ core/server.py ──HTTP /turn──▶ adapter/voice_adapter.py ──写队列──▶ ~/.paivoice/queue.jsonl
  麦克风/摄像头/屏幕          本地转写 · 闸门 · 流式TTS          入队门槛 · 超时留言 · 陪伴攒批        │
                             · 应答音 · 视觉               · 夜间陪伴（计数/报到）              ▼
                                                                                   agent-tools/voice_watcher.sh
                                                                                   （在代理会话里后台运行，队列有东西就退出＝唤醒代理）
                                     ◀──HTTP /reply── agent-tools/voice_reply.py ◀── 代理写好回话
```

| 目录 | 是什么 |
|---|---|
| `core/` | 通话核心（上游 pai-voice 的 server.py + vision.py 改版） |
| `asr/` | 快速转写服务（MLX 版 whisper，可选；不装就用 CPU 转写） |
| `adapter/` | 核心与「终端代理」之间的桥：JSONL 队列、等回话、超时留言、陪伴/夜间逻辑 |
| `agent-tools/` | 代理那一侧用的四个小工具：守队列、收队列、回话、直接从本机外放说一句 |
| `web/` | 通话页面（`index.html` 完整版，`plain.html` 简版）和浏览器端引擎 `voice-call.js` |
| `vitals-receiver/` | 独立的心率接收服务（Health Auto Export 等 App 推送 → SQLite），见它自己的 README |

## 相对上游加了什么

**快速转写**（`asr/asr_local.py`，思路参考上游 `packages/asr-local`）
- 在本机常驻一个小服务，用 MLX 在 Apple 芯片的 GPU 上跑 whisper-large-v3-turbo。和 CPU 上的 faster-whisper 是同一个模型，转出来的字和把握度数字一样，闸门不用重调。
- 实测（M3 Pro）：

  | 一句话多长 | CPU（faster-whisper） | GPU（MLX） |
  |---|---|---|
  | 3.4 秒 | 5.4 秒 | 0.7 秒 |
  | 6.9 秒 | 5.8 秒 | 0.8 秒 |
  | 11.8 秒 | 5.8 秒 | 0.9 秒 |

- 核心先用 Silero VAD 剪掉静音，再交给它。它没起或出错，核心会自动退回 CPU 转写，不会听不见。每轮用的哪个引擎、多少毫秒，记在 `voice_timing.log` 里。
- 默认带一句简体提示（`ASR_LOCAL_PROMPT`）：不加的话短句常出繁体，加了还会带标点。输出里原样出现这句提示的，当幻听丢掉。

**流式合成**（`core/server.py` `split_sentences` / `speak_streamed`；上游 `docs/TTS.md` 只写了做法、没附实现，这里是按那些思路写的实现）
- 只在句末标点切；第一句攒够约 12 字遇到逗号就先放；不切进 `[标签]`。
- 「说话的样子」类标签（`[softly]` 等）往后面的句子继承；「一下子的动作」（笑、叹气、亲……）不继承；全角括号里的神态描写不念。
- 全局只用一个合成通道。第一句不等；后面的句子跟着播放进度走，估计快播完了才合成下一句。时长按 mp3 帧头估算，被打断时后面的就不白合。
- 被打断后没念出来的句子，下一轮作为 `agent_unheard` 交给代理，由它自己决定补不补。
- 每轮写一行 `voice_timing.log`：句数、念了几句、首音毫秒、每句合成秒数。

**应答音**：用户的话一过闸门，就从 `core/assets/ack/` 里随机放一段预先合好的短应答，不连着放同一段。素材自己用 TTS 合成，几段很短的就够。`PAIVOICE_ACK_CLIPS` 配文件和权重，`PAIVOICE_ACK=0` 关掉。

**闸门与清晰度**：Whisper 幻听黑名单（片尾语、字幕组署名）、代理自己声音的回声、低把握度且低音量的背景音，都在显示之前静默拦下，并记进 `voice_gate.log`。适配器再按把握度分出 clear / unclear / background 三档，拿不准的照送，附提示让代理自己判断。

**陪伴事件攒批**：陪伴模式本身来自上游（开着摄像头做自己的事时，核心只在离开、回来、小动作、太久没动静时产生事件）。这里加的是适配器那头：攒够几条或过了一段时间才唤醒代理一次，默认不回；用户中途开口时顺带夹进那句话里。

**夜间陪伴**（本仓库新做的，上游没有；网页第六张模式卡）：
- 耳朵整夜开着，录音不落盘。用户**清楚地说话或点名**（`PAIVOICE_WAKE_HINTS`）→ 唤醒代理；含糊的、梦话、太短的、没转出字的 → 只记成「声音碎片 ×N」，**不分类、不判断**。
- **夜里被拒的片段只留计数和原因，不留文字**：本机的日志（`voice_audio.log` / `voice_rejected.log` / `voice_gate.log`）里也只有「night_fragment + 把握度/音量」，不记那句被听成了什么。被点名或清楚说话、真正唤醒了代理的那句是对话，照常记。（通话页面上会临时显示转写，不存，关掉页面就没了。）
- 按用户设的间隔（± 一点随机）给代理一张摘要，只有数字，写着「默认不出声」。
- 耳朵断过（断线、电脑睡眠）要如实写「这几段没在听」。
- 夜里代理没接上时不放固定留言；只有被点名时才放一声应答音。网页那边音量自动调低。
- macOS 上用 `caffeinate -i` 防空闲睡眠，最多 12 小时。

> ⚠️ **夜间陪伴和心率接收都不是医疗监护。** 会漏听、会误判，电脑一睡就断，睡梦中的身体状况它听不出来。不要用它报警，也不要因为「它开着」就晚一步找身边的人或打当地急救电话。

## 快速开始

依赖：Python 3.11+（`aiohttp`、`websockets`、`faster-whisper`；视觉另需能访问你配置的多模态模型），macOS 或 Linux，一个现代浏览器。

```bash
cp .env.example .env        # 什么都不填也能先跑通（代理的回话只出文字）；要听声音再填 TTS 地址
pip install aiohttp websockets faster-whisper
# 可选，Apple 芯片强烈建议：快速转写装在独立环境里（第一次运行会下载约 1.6GB 模型）
python3 -m venv .venv-asr && .venv-asr/bin/pip install -r asr/requirements.txt
./start_voicecall.sh        # 起适配器 8787、核心 8780、网页 8781（装了快速转写还有 8793）
open http://localhost:8781  # 点「开始通话」，允许麦克风
./start_voicecall.sh stop
```

启动脚本只管 bedside 自己起的进程（认命令行里的仓库路径）。端口被别的程序占着时，它只报冲突、不会去关对方，按提示在 `.env` 里换个端口就行。

### 让终端里的代理接电话

在代理的会话里**后台**运行守队列脚本（以 Claude Code 为例，就是 run_in_background）：

```bash
agent-tools/voice_watcher.sh
```

队列里一有东西，脚本就打印出来并退出，代理被唤醒。之后的顺序很重要：

1. `agent-tools/voice_consume.sh`：收走队列（存档）；
2. **立刻**再跑一次 `voice_watcher.sh` 守着，否则用户连说两句，第二句就没人守了；
3. 然后再想怎么回：`agent-tools/voice_reply.py "回话" --id <队列行的 id>`；看到了但选择不说，用 `--skip`。

队列每行是一条 JSON，`kind` 有这几种：

| kind | 什么时候来 | 要回吗 |
|---|---|---|
| `voice` | 用户说了一句话（带 `text`、`clarity`，可能带 `observation` / `recent_companion` / `agent_unheard` / `night_rule`） | 用 voice_reply 回，或 `--skip` |
| `companion_batch` | 陪伴模式攒下的几条动静 | 默认不回；想说就 `voice_say.py` |
| `ambient_digest` | 画面/屏幕动态、被拦下的声音碎片的节流摘要 | 不是提问 |
| `night_on` / `night_checkin` / `night_end` | 夜间陪伴开、定时报到、结束 | 报到默认不出声 |

每个机器产出的字段都带 `*_source` 说明出处（例如「机器转写，可能听错」），让代理分得清哪句是用户说的、哪句是机器看到或听到的。

**60 秒没回**：适配器返回固定留言 `PAIVOICE_FALLBACK_TEXT`（10 分钟内不重复）。代理迟到的回话不会丢，`voice_reply.py` 会自动改从本机外放补播。

## 环境变量

常用项见 `.env.example`。全部可调参数：

| 变量 | 默认 | 作用 |
|---|---|---|
| `PAIVOICE_ASR_PROVIDER` | `mock` | `local` / `groq` / `mock` |
| `PAIVOICE_LOCAL_ASR_MODEL` / `_LANG` | `large-v3-turbo` / `zh` | 本地 whisper（CPU 兜底那条） |
| `PAIVOICE_ASR_LOCAL_URL` | `http://127.0.0.1:8793/transcribe` | 快速转写服务地址；设成空＝只用 CPU |
| `ASR_LOCAL_PORT` / `ASR_LOCAL_MODEL` / `ASR_LOCAL_PROMPT` / `ASR_PYTHON` | `8793` / `mlx-community/whisper-large-v3-turbo` / `以下是普通话的句子。` / `.venv-asr/bin/python` | 快速转写服务本身 |
| `PAIVOICE_TTS_PROVIDER` | `mock` | `voicemcp` / `elevenlabs` / `mock` |
| `PAIVOICE_VOICEMCP_URL` / `_STYLE` | 空 | 你的 TTS 代理地址（GET `?text=`，返回音频） |
| `PAIVOICE_STREAM_FIRST_CHARS` / `_MIN_CHARS` | `12` / `8` | 第一句提前放的字数 / 太短的句子并入下一句 |
| `PAIVOICE_ACK` / `PAIVOICE_ACK_DIR` / `PAIVOICE_ACK_CLIPS` | `1` / `core/assets/ack` / `ack_1.mp3:3,ack_2.mp3:3,ack_3.mp3:2` | 应答音 |
| `PAIVOICE_WAKE_HINTS` | 空 | 唤醒词（逗号分隔）；带了就不按背景音拦，夜里靠它判断「被点名」 |
| `PAIVOICE_FALLBACK_TEXT` | `I'm away right now; I'll answer when I'm back.` | 超时留言；网页 `FALLBACK` 要一致 |
| `PAIVOICE_NIGHT_ACK_CLIP` | `ack_2.mp3` | 夜里被点名但没接上时放的那一声；留空就不放 |
| `PAIVOICE_STATE_DIR` | `~/.paivoice/state` | 各种日志 |
| `PAIVOICE_QUEUE` / `PAIVOICE_QUEUE_ARCHIVE` | `~/.paivoice/queue.jsonl` / `~/.paivoice/logs/consumed.jsonl` | 唤醒队列 |
| `PAIVOICE_LOG_DIR` | `~/.paivoice/logs` | 三个服务的输出 |
| `PAIVOICE_PORT` / `VOICE_ADAPTER_PORT` / `PAIVOICE_WEB_PORT` | `8780` / `8787` / `8781` | 端口（改核心端口要同时改网页里的 ws 地址） |
| `VOICE_ADAPTER_WAIT_SECONDS` | `60` | 等代理回话多久 |
| `VOICE_FALLBACK_COOLDOWN_SECONDS` | `600` | 固定留言冷却 |
| `VOICE_COMPANION_BATCH_N` / `_SECONDS` | `4` / `600` | 陪伴事件攒批 |
| `VOICE_DIGEST_SECONDS` | `900` | 节流摘要间隔 |
| `PAIVOICE_RESUME_SECONDS` | `60` | 断线后等接回 |
| `PAIVOICE_VISION_*` | — | 视觉链（见 `core/vision.py` 开头） |
| `PAIVOICE_PLAYER` / `PAIVOICE_SAY_VOLUME` / `PAIVOICE_SAY_VOICE` / `PAIVOICE_EXTERNAL_PLAYER` | — | `voice_say.py` 本机外放 |

## 隐私

- 转写默认在本机做，录音不落盘（临时文件转写完即删）。
- 视觉、云端 TTS / ASR 会把画面或文字送给你配置的服务商。
- 日志只在本机，记的是转写文字和声音指标，不存音频。

## 许可

本仓库基于 pai-voice，沿用 **[PolyForm Noncommercial 1.0.0](LICENSE)**：可以自用、学习、研究、修改，**不能商用**。分发时请保留 `LICENSE` 和文首那一行 `Required Notice`。改动部分同样按此许可发布。
