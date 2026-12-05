# vitals-receiver：最小心率接收服务

一个独立的小服务：接收 iPhone 上 Health Auto Export（或任何能发 HTTP 请求的 App / 快捷指令）
通过 REST API 推来的健康数据，**只解析和存储心率类指标**，再给终端里的代理提供一个「读最新心率」的接口。

- 只用 Python 标准库（`http.server` + `sqlite3` + `json`），一个文件 `receiver.py`。
- 只收这几种指标，其他（步数、睡眠等）收到也直接丢掉，不落盘：

  | 指标 | 含义 | 默认单位 |
  |---|---|---|
  | `heart_rate` | 心率（Health Auto Export 的分段平均值 Avg） | bpm |
  | `heart_rate_min` / `heart_rate_max` | 同一分段的最低 / 最高 | bpm |
  | `resting_heart_rate` | 静息心率 | bpm |
  | `hrv` | 心率变异性（SDNN） | ms |

> ⚠ **这不是医疗监护。** 数据会延迟几分钟到几小时，会整段断档，不能用它做报警，也不能替代急救。
> 身体不对劲时，请直接联系身边的人或拨打当地急救电话。

---

## 1. 怎么跑

需要 Python 3.9+。

```bash
cd vitals-receiver

# 生成一个长随机口令（至少 32 字节），自己存好
export VITALS_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

python3 receiver.py
# vitals-receiver: http://127.0.0.1:8795  db=vitals.sqlite  tz=系统本地时区
```

没设 `VITALS_TOKEN` 会直接拒绝启动（退出码 2）。

### 环境变量

| 变量 | 默认值 | 作用 |
|---|---|---|
| `VITALS_TOKEN` | （必填） | 读写共用的口令。没设就拒绝启动。 |
| `VITALS_DB` | `./vitals.sqlite` | SQLite 数据库路径（相对路径按启动时的当前目录算）。 |
| `HOST` | `127.0.0.1` | 监听地址。默认只听本机，靠反向代理对外。 |
| `PORT` | `8795` | 监听端口。 |
| `VITALS_TZ` | 空 = 系统本地时区 | IANA 时区名，如 `Asia/Shanghai`、`Europe/Berlin`。用来解释**不带时区**的时间戳，以及决定库里 `date` / `time` 两列按哪个时区写。排序和去重一律用 UTC，不受它影响。 |
| `VITALS_MAX_BODY` | `5242880`（5 MiB） | 单次请求体上限，超了返回 413。一次导出很多天分钟级心率时可以调大。 |

### 自测

```bash
python3 test_receiver.py
```

用临时数据库和随机端口起一个真实进程，喂一份手工构造的假数据（仿 Health Auto Export 形状），
测 POST → latest、重发去重、口令校验、请求体上限、没口令拒绝启动。跑完自动关进程、删临时库。

---

## 2. 接口

三种口令写法任选其一（推荐第一种）：

- `Authorization: Bearer <token>`
- `X-Vitals-Token: <token>`
- `?token=<token>` 查询参数——只给没法自定义请求头的客户端用。它会出现在反向代理的访问日志里，能用头就别用这个。

### `POST /api/vitals` — 写入

请求体是 JSON。支持这些形状（可以混在一起、可以是列表）：

```jsonc
// Health Auto Export 的 REST 导出
{"data": {"metrics": [
  {"name": "heart_rate", "units": "count/min",
   "data": [{"date": "2030-01-02 08:00:00 +0000", "Min": 60, "Avg": 66, "Max": 73}]},
  {"name": "resting_heart_rate", "units": "count/min",
   "data": [{"date": "2030-01-02 00:00:00 +0000", "qty": 55}]}
]}}

// 扁平一条
{"metric": "heart_rate", "value": 72, "timestamp": "2030-01-02T09:00:00Z"}

// 以指标名为键（时间可以放在同一层）
{"timestamp": "2030-01-02T09:05:00Z", "heart_rate": 75, "hrv": 38}
```

- 时间字段认 `timestamp` / `date` / `datetime` / `startDate` / `start` / `endDate` 等；数值认 `value` / `qty` / `avg` 等（大小写不敏感）。
- 不带时间戳的样本按**服务器收到的时间**记；带了但解析不了的跳过，不瞎猜。
- 顶层可以带 `"source": "..."` 标记来源，默认 `health_auto_export`。
- 去重：`(样本时间, 指标, 数值, 单位, 来源)` 唯一，`INSERT OR IGNORE`。手机重发重叠时间段不会产生重复行。

返回：

```json
{"ok": true, "inserted": 8, "accepted": 8, "duplicates": 0, "skipped": 0}
```

payload 里一条心率都没有时也返回 200，`inserted` 为 0 并带 `note`，避免 App 那边因为勾了别的指标而一直报错重试。

### `GET /api/vitals/latest?metric=heart_rate` — 读最新一条（给代理用）

`metric` 默认 `heart_rate`，可选上表五种。

```json
{"ok": true, "metric": "heart_rate", "sample": {
  "metric": "heart_rate", "value": 70.0, "unit": "bpm",
  "ts_utc": "2030-01-02T08:01:00Z", "date": "2030-01-02", "time": "08:01:00",
  "source": "health_auto_export", "received_at": "2030-01-02T08:20:13Z",
  "age_seconds": 1140}}
```

还没有数据时 `sample` 为 `null`。**代理读到值以后一定要看 `age_seconds`**：几十分钟前的心率不是「现在」的心率。

### `GET /health` — 存活与数据流状态

- 不带口令：只返回 `{"ok": true, "service": "vitals-receiver"}`，给反向代理 / 监控探活用。
- 带对口令：额外返回 `stream`——总样本数、各指标条数和最新时间、最新一条样本（含 `age_seconds`）、
  `last_push_at`（最后一次收到推送的时间，哪怕全是重复样本）。

用 `last_push_at` 和最新样本时间对照着看：

| 现象 | 大概是 |
|---|---|
| `last_push_at` 很久没更新 | 手机没在推（锁屏、App 被系统挂起、网络、URL / 口令配错） |
| `last_push_at` 是新的，但最新样本时间很旧 | 手机在推，但手表那段时间没有数据（没戴、没电、没同步） |

---

## 3. iPhone 上 Health Auto Export 怎么配

> 以下按功能描述，**具体菜单名和位置以 App 当前版本的界面为准**；REST API 自动化可能需要 App 的付费功能。

1. 打开 Health Auto Export，进入 **Automations**（自动化），新建一个自动化，类型选 **REST API**。
2. **URL**：`https://你的域名/api/vitals`（必须是 HTTPS，见下一节）。
3. **Headers**：加一条 `Authorization`，值为 `Bearer <你的 VITALS_TOKEN>`。
4. **格式**：选 JSON。
5. **数据类型 / 指标**：只勾 **Heart Rate**；需要的话再加 **Resting Heart Rate**、**Heart Rate Variability**。
   不要勾无关指标——服务端会丢掉它们，但它们照样走网络、占请求体。
6. **时间范围 / 聚合**：按需选择。分钟级聚合的心率一天约一千多条，一次推太多天会变大，必要时调大 `VITALS_MAX_BODY`。
7. **同步周期**：按需设置（例如每 5–15 分钟）。周期越短越接近实时，但受下面第 5 节的限制，锁屏时并不会真的按这个周期送达。
8. 保存后可以先手动触发一次导出，然后用带口令的 `GET /health` 看 `last_push_at` 是否更新。

用「快捷指令」或别的 App 也一样：对同一个 URL 发 `POST`，带上口令头，body 用上面任意一种 JSON 形状即可。

---

## 4. 公网暴露时

- **务必走 HTTPS 反向代理**，服务本身只听 `127.0.0.1`，不要把 `HOST` 改成 `0.0.0.0` 直接裸露在公网上。常见做法：
  - [Caddy](https://caddyserver.com/)：`your.domain { reverse_proxy 127.0.0.1:8795 }`，证书自动签。
  - Cloudflare Tunnel：把隧道指向 `http://127.0.0.1:8795`，本机不用开入站端口。
  - 只在自己的内网 / VPN 里用也可以，但手机离开那张网就推不进来。
- **口令要长、要随机**（上面 `secrets.token_urlsafe(32)` 那种），不要用短词或复用别处的密码。泄露了就换一个、重启服务、更新手机里的 Header。
- 心率属于健康数据：数据库文件只放在自己的机器上，注意备份和权限；`*.sqlite` 已在仓库 `.gitignore` 里，别手动提交。
- 如果确实要用 `?token=`，记得反向代理那边关掉或脱敏查询串日志。本服务自己的访问日志已经去掉了查询串。

---

## 5. 两个坑（一定要知道）

1. **iPhone 锁屏时读不到健康数据。** iOS 在设备锁定时不允许第三方 App 和快捷指令读取健康数据，
   所以锁屏期间不会有推送；**数据会等下一次解锁后才一起补送**。结果就是：**夜里睡觉时基本拿不到实时心率**，
   早上解锁后才会一下子补进来一整夜的数据。这是系统限制，不是服务坏了。
2. **手表没戴就没有数据。** 摘表、充电、手表没电、手表与手机没同步时，那段时间就是空的。
   **断档不等于坏了**——判断时看样本时间（`ts_utc` / `age_seconds`）和 `last_push_at`，不要只看「有没有新值」。

---

## 6. 这不是医疗监护

- 它只是把手机已经记录的数据转存一份，**会延迟、会漏、会断**，精度取决于手表本身。
- **不要用它做报警**，也不要让任何人因为「代理在看着心率」而推迟求助。
- 代理读到心率后可以作为聊天时的参考，但不应据此做医疗判断。
- 紧急情况请直接联系身边的人或拨打当地急救电话。
