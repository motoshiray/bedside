#!/usr/bin/env python3
"""最小心率接收服务。

接收 iPhone 上 Health Auto Export（或任何能发 HTTP 请求的 App / 快捷指令）
通过 REST API 推来的健康数据 JSON，只解析、存储心率类指标：
heart_rate / heart_rate_min / heart_rate_max / resting_heart_rate / hrv。
其他指标（步数、睡眠等）直接忽略，不落盘。

只依赖 Python 标准库。配置全部走环境变量，见 README.md。

⚠ 这不是医疗监护：数据会延迟、会断档，不能用来报警或替代急救。
"""
from __future__ import annotations

import hmac
import json
import math
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone, tzinfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8795
DEFAULT_DB = "./vitals.sqlite"
DEFAULT_MAX_BODY = 5 * 1024 * 1024  # 一次导出多天分钟级心率时 JSON 会比较大
DEFAULT_SOURCE = "health_auto_export"
TOKEN_HEADER = "X-Vitals-Token"
MAX_NEST_DEPTH = 32  # 防止恶意深层嵌套把递归打爆


def load_tz(name: str) -> tzinfo | None:
    """VITALS_TZ 为空 → None，表示用系统本地时区。"""
    name = name.strip()
    if not name:
        return None
    from zoneinfo import ZoneInfo  # 标准库，3.9+

    return ZoneInfo(name)


class Config:
    def __init__(self) -> None:
        self.token = os.environ.get("VITALS_TOKEN", "").strip()
        self.db_path = Path(os.environ.get("VITALS_DB", DEFAULT_DB)).expanduser()
        self.host = os.environ.get("HOST", DEFAULT_HOST).strip() or DEFAULT_HOST
        self.port = int(os.environ.get("PORT", str(DEFAULT_PORT)))
        self.max_body = int(os.environ.get("VITALS_MAX_BODY", str(DEFAULT_MAX_BODY)))
        self.tz = load_tz(os.environ.get("VITALS_TZ", ""))


# ---------------------------------------------------------------------------
# 指标名与单位
# ---------------------------------------------------------------------------

# 只认心率类指标。键是规范化后的名字（小写、非字母数字转下划线），
# 另收几个常见的日文 / 中文显示名，方便非英文系统的快捷指令直接用。
METRIC_ALIASES = {
    "heart_rate": "heart_rate",
    "heartrate": "heart_rate",
    "heart_rate_bpm": "heart_rate",
    "hr": "heart_rate",
    "心拍数": "heart_rate",
    "心率": "heart_rate",
    "heart_rate_min": "heart_rate_min",
    "heartratemin": "heart_rate_min",
    "heart_rate_max": "heart_rate_max",
    "heartratemax": "heart_rate_max",
    "resting_heart_rate": "resting_heart_rate",
    "restingheartrate": "resting_heart_rate",
    "resting_hr": "resting_heart_rate",
    "安静時心拍数": "resting_heart_rate",
    "静息心率": "resting_heart_rate",
    "hrv": "hrv",
    "heart_rate_variability": "hrv",
    "heart_rate_variability_sdnn": "hrv",
    "心拍変動": "hrv",
    "心率变异性": "hrv",
}

METRICS = ("heart_rate", "heart_rate_min", "heart_rate_max", "resting_heart_rate", "hrv")

DEFAULT_UNITS = {
    "heart_rate": "bpm",
    "heart_rate_min": "bpm",
    "heart_rate_max": "bpm",
    "resting_heart_rate": "bpm",
    "hrv": "ms",
}

# 同一个量的不同写法统一一下，否则去重索引会把它们当成两条
UNIT_ALIASES = {
    "count/min": "bpm",
    "bpm": "bpm",
    "beats/min": "bpm",
    "次/分": "bpm",
    "ms": "ms",
}

METRIC_KEYS = ("metric", "type", "name", "identifier", "key")
VALUE_KEYS = ("value", "qty", "quantity", "avg", "average")
TIME_KEYS = ("timestamp", "date", "datetime", "startDate", "start_date", "start", "endDate", "end_date")
UNIT_KEYS = ("unit", "units")
CONTAINER_KEYS = ("data", "samples", "records", "values", "metrics", "items")


def normalize_metric(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    normalized = re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_")
    return (
        METRIC_ALIASES.get(normalized)
        or METRIC_ALIASES.get(normalized.replace("_", ""))
        or METRIC_ALIASES.get(raw.lower())
        or ""
    )


def normalize_unit(value: Any, metric: str) -> str:
    raw = str(value or "").strip()[:40]
    if not raw:
        return DEFAULT_UNITS.get(metric, "")
    return UNIT_ALIASES.get(raw.lower(), raw)


def numeric_value(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        match = re.search(r"-?\d+(?:\.\d+)?", str(value))
        if not match:
            return None
        number = float(match.group(0))
    return number if math.isfinite(number) else None


# ---------------------------------------------------------------------------
# 时间
# ---------------------------------------------------------------------------

_FALLBACK_FORMATS = (
    "%Y-%m-%d %H:%M:%S %z",
    "%Y-%m-%d %H:%M %z",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
)


def localize(dt: datetime, tz: tzinfo | None) -> datetime:
    """把不带时区的时间当作配置时区（或系统本地时区）的时间。"""
    if dt.tzinfo is not None:
        return dt
    if tz is not None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone()  # naive → 按系统本地时区解释


def to_local(dt: datetime, tz: tzinfo | None) -> datetime:
    return dt.astimezone(tz) if tz is not None else dt.astimezone()


def parse_timestamp(raw: Any, tz: tzinfo | None) -> datetime | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        seconds = raw / 1000 if raw > 1e12 else raw  # 毫秒时间戳也认
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(raw).strip()[:80]
    if not text:
        return None
    try:
        return localize(datetime.fromisoformat(text.replace("Z", "+00:00")), tz)
    except ValueError:
        pass
    for fmt in _FALLBACK_FORMATS:  # 老版本 Python 的 fromisoformat 不认 "… +hhmm"
        try:
            return localize(datetime.strptime(text, fmt), tz)
        except ValueError:
            continue
    return None


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# 解析：把各种 JSON 形状摊平成 (时间, 指标, 数值, 单位)
# ---------------------------------------------------------------------------

def first_present(data: dict[str, Any], keys: tuple[str, ...]) -> Any:
    """按顺序取第一个非空字段，键名大小写不敏感（Health Auto Export 用 Avg / Min / Max）。"""
    lower_keys = {str(key).lower(): key for key in data}
    for key in keys:
        actual = key if key in data else lower_keys.get(key.lower())
        if actual is not None and data[actual] not in (None, ""):
            return data[actual]
    return None


def collect_raw(
    value: Any, *, metric: str = "", unit: str = "", timestamp: Any = None, depth: int = 0
) -> list[dict[str, Any]]:
    """递归遍历 payload，收集候选样本。

    支持的形状（可混用）：
      - Health Auto Export：{"data": {"metrics": [{"name": "heart_rate", "units": "count/min",
        "data": [{"date": "...", "Min": .., "Avg": .., "Max": ..}]}]}}
      - 扁平对象：{"metric": "heart_rate", "value": 72, "timestamp": "..."}
      - 以指标名为键：{"heart_rate": 72} 或 {"heart_rate": [{"date": .., "qty": ..}]}
      - 以上任意一种组成的列表
    """
    if depth > MAX_NEST_DEPTH:
        return []
    if isinstance(value, list):
        out: list[dict[str, Any]] = []
        for item in value:
            out.extend(collect_raw(item, metric=metric, unit=unit, timestamp=timestamp, depth=depth + 1))
        return out
    if not isinstance(value, dict):
        return [{"metric": metric, "value": value, "timestamp": timestamp, "unit": unit}] if metric else []

    own_metric = normalize_metric(first_present(value, METRIC_KEYS)) or metric
    own_unit = str(first_present(value, UNIT_KEYS) or "").strip() or unit
    own_ts = first_present(value, TIME_KEYS)
    if own_ts is None or isinstance(own_ts, (dict, list)):
        own_ts = timestamp  # {"timestamp": .., "heart_rate": 72} 这种，时间在父层
    results: list[dict[str, Any]] = []

    scalar = first_present(value, VALUE_KEYS)
    if own_metric and scalar is not None and not isinstance(scalar, (dict, list)):
        results.append({"metric": own_metric, "value": scalar, "timestamp": own_ts, "unit": own_unit})

    # Health Auto Export 的心率是分段聚合：Min / Avg / Max 同在一条里
    if own_metric == "heart_rate":
        for key, target in (("min", "heart_rate_min"), ("max", "heart_rate_max")):
            extra = first_present(value, (key,))
            if extra is not None and not isinstance(extra, (dict, list)):
                results.append({"metric": target, "value": extra, "timestamp": own_ts, "unit": own_unit})

    for key, child in value.items():
        child_metric = normalize_metric(key)
        if child_metric:
            results.extend(collect_raw(child, metric=child_metric, unit=own_unit, timestamp=own_ts, depth=depth + 1))

    for key in CONTAINER_KEYS:
        if key in value:
            results.extend(
                collect_raw(value[key], metric=own_metric, unit=own_unit, timestamp=own_ts, depth=depth + 1)
            )
    return results


def extract_samples(payload: Any, *, received_at: datetime, tz: tzinfo | None) -> tuple[list[dict[str, Any]], int]:
    """返回 (规范化后的样本, 被跳过的条数)。

    没带时间戳的样本按接收时间记；带了但解析不了的跳过，不瞎猜。
    """
    samples: list[dict[str, Any]] = []
    seen: set[tuple[str, str, float]] = set()
    skipped = 0
    for raw in collect_raw(payload):
        metric = normalize_metric(raw.get("metric"))
        if not metric:
            continue
        value = numeric_value(raw.get("value"))
        if value is None:
            skipped += 1
            continue
        if raw.get("timestamp") in (None, ""):
            when = received_at
        else:
            parsed = parse_timestamp(raw.get("timestamp"), tz)
            if parsed is None:
                skipped += 1
                continue
            when = parsed
        ts = utc_iso(when)
        key = (ts, metric, value)
        if key in seen:
            continue
        seen.add(key)
        local = to_local(when, tz)
        samples.append({
            "ts_utc": ts,
            "date": local.strftime("%Y-%m-%d"),
            "time": local.strftime("%H:%M:%S"),
            "metric": metric,
            "value": value,
            "unit": normalize_unit(raw.get("unit"), metric),
        })
    return samples, skipped


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS vitals_samples (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_utc TEXT NOT NULL,        -- 样本时间（UTC），排序和去重都用它
  date TEXT NOT NULL,          -- 本地日期，方便人看
  time TEXT NOT NULL,          -- 本地时间 HH:MM:SS
  metric TEXT NOT NULL,
  value REAL NOT NULL,
  unit TEXT NOT NULL,
  source TEXT NOT NULL,
  received_at TEXT NOT NULL    -- 服务端收到的时间（UTC）
);

-- 手机会重发重叠时间段的数据，靠唯一索引 + INSERT OR IGNORE 去重
CREATE UNIQUE INDEX IF NOT EXISTS idx_vitals_samples_identity
ON vitals_samples (ts_utc, metric, value, unit, source);

CREATE INDEX IF NOT EXISTS idx_vitals_samples_metric_ts
ON vitals_samples (metric, ts_utc);

-- 记录最后一次成功推送的时间（哪怕全是重复样本），
-- 用来区分「手机没在推」和「推了但手表没数据」
CREATE TABLE IF NOT EXISTS receiver_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(db_path)) as conn:
        conn.executescript(SCHEMA)


def store_samples(db_path: Path, samples: list[dict[str, Any]], *, source: str, received_at: datetime) -> int:
    received = utc_iso(received_at)
    inserted = 0
    with closing(connect(db_path)) as conn:
        with conn:
            for s in samples:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO vitals_samples
                      (ts_utc, date, time, metric, value, unit, source, received_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (s["ts_utc"], s["date"], s["time"], s["metric"], s["value"], s["unit"], source, received),
                )
                inserted += cur.rowcount or 0
            conn.execute(
                "INSERT OR REPLACE INTO receiver_state (key, value) VALUES ('last_push_at', ?)",
                (received,),
            )
    return inserted


def row_to_sample(row: sqlite3.Row, now: datetime) -> dict[str, Any]:
    ts = datetime.strptime(row["ts_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return {
        "metric": row["metric"],
        "value": row["value"],
        "unit": row["unit"],
        "ts_utc": row["ts_utc"],
        "date": row["date"],
        "time": row["time"],
        "source": row["source"],
        "received_at": row["received_at"],
        "age_seconds": int((now - ts).total_seconds()),
    }


def latest_sample(db_path: Path, metric: str) -> dict[str, Any] | None:
    with closing(connect(db_path)) as conn:
        row = conn.execute(
            "SELECT * FROM vitals_samples WHERE metric = ? ORDER BY ts_utc DESC, id DESC LIMIT 1",
            (metric,),
        ).fetchone()
    return row_to_sample(row, datetime.now(timezone.utc)) if row else None


def stream_health(db_path: Path) -> dict[str, Any]:
    """数据流是否在流入：最新样本时间、最后一次推送时间、各指标条数。

    只报事实，不做「正常 / 异常」的判断——没戴手表、手机锁屏都会造成断档。
    """
    now = datetime.now(timezone.utc)
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT metric, COUNT(*) AS n, MAX(ts_utc) AS latest
            FROM vitals_samples GROUP BY metric ORDER BY metric
            """
        ).fetchall()
        newest = conn.execute(
            "SELECT * FROM vitals_samples ORDER BY ts_utc DESC, id DESC LIMIT 1"
        ).fetchone()
        push = conn.execute("SELECT value FROM receiver_state WHERE key = 'last_push_at'").fetchone()
    last_push = push["value"] if push else None
    push_age = None
    if last_push:
        pushed = datetime.strptime(last_push, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        push_age = int((now - pushed).total_seconds())
    return {
        "total_samples": sum(r["n"] for r in rows),
        "metrics": {r["metric"]: {"count": r["n"], "latest_ts_utc": r["latest"]} for r in rows},
        "latest_sample": row_to_sample(newest, now) if newest else None,
        "last_push_at": last_push,
        "last_push_age_seconds": push_age,
    }


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def bearer_token(value: str) -> str:
    if value[:7].lower() == "bearer ":
        return value[7:].strip()
    return ""


class VitalsHandler(BaseHTTPRequestHandler):
    server_version = "VitalsReceiver/0.1"
    config: Config  # 由 make_server 注入

    # --- 鉴权 ---

    def provided_token(self, query: dict[str, list[str]]) -> str:
        token = bearer_token(self.headers.get("Authorization", ""))
        if not token:
            token = self.headers.get(TOKEN_HEADER, "").strip()
        if not token:
            # 给没法自定义请求头的客户端留的后门；会进访问日志，能用头就别用这个
            token = (query.get("token") or [""])[0].strip()
        return token

    def check_token(self, query: dict[str, list[str]], *, respond: bool = True) -> bool:
        expected = self.config.token
        if not expected:
            if respond:
                self.send_error_json(503, "VITALS_TOKEN is not configured")
            return False
        provided = self.provided_token(query)
        if provided and hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            return True
        if respond:
            self.send_error_json(401, "invalid or missing token")
        return False

    # --- 路由 ---

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            if parsed.path == "/health":
                # 不带口令只回存活；带对口令才给数据流状态（样本时间也算健康数据）
                payload: dict[str, Any] = {"ok": True, "service": "vitals-receiver"}
                if self.check_token(query, respond=False):
                    payload["stream"] = stream_health(self.config.db_path)
                return self.send_json(payload)
            if parsed.path == "/api/vitals/latest":
                if not self.check_token(query):
                    return
                metric = normalize_metric((query.get("metric") or ["heart_rate"])[0])
                if metric not in METRICS:
                    return self.send_error_json(400, f"metric must be one of: {', '.join(METRICS)}")
                sample = latest_sample(self.config.db_path, metric)
                return self.send_json({"ok": True, "metric": metric, "sample": sample})
            return self.send_error_json(404, "not found")
        except Exception as exc:  # noqa: BLE001
            return self.send_error_json(500, f"internal error: {type(exc).__name__}")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path != "/api/vitals":
            return self.send_error_json(404, "not found")
        if not self.check_token(query):
            return
        try:
            body = self.read_json()
        except ValueError as exc:
            return self.send_error_json(400, str(exc))
        except OverflowError as exc:
            return self.send_error_json(413, str(exc))
        try:
            received_at = datetime.now(timezone.utc)
            source = DEFAULT_SOURCE
            if isinstance(body, dict) and isinstance(body.get("source"), str) and body["source"].strip():
                source = body["source"].strip()[:80]
            samples, skipped = extract_samples(body, received_at=received_at, tz=self.config.tz)
            inserted = store_samples(self.config.db_path, samples, source=source, received_at=received_at)
            result: dict[str, Any] = {
                "ok": True,
                "inserted": inserted,
                "accepted": len(samples),
                "duplicates": len(samples) - inserted,
                "skipped": skipped,
            }
            if not samples:
                result["note"] = "no supported heart-rate samples found in payload"
            return self.send_json(result)
        except Exception as exc:  # noqa: BLE001
            return self.send_error_json(500, f"internal error: {type(exc).__name__}")

    # --- 工具 ---

    def read_json(self) -> Any:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise ValueError("Content-Length is required")
        try:
            length = int(length_header)
        except ValueError:
            raise ValueError("invalid Content-Length") from None
        if length > self.config.max_body:
            raise OverflowError(f"request body too large (limit {self.config.max_body} bytes)")
        if length <= 0:
            raise ValueError("request body is empty; JSON body is required")
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise ValueError("body is not valid UTF-8 JSON") from None

    def send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status: int, message: str) -> None:
        self.send_json({"ok": False, "error": message}, status=status)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass  # 默认日志会带上 ?token=，统一走 log_request

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        path = urlparse(self.path).path  # 去掉查询串，避免口令进日志
        sys.stderr.write(f"{self.log_date_time_string()} {self.command} {path} {code}\n")


def make_server(config: Config) -> ThreadingHTTPServer:
    init_db(config.db_path)
    handler = type("ConfiguredVitalsHandler", (VitalsHandler,), {"config": config})
    return ThreadingHTTPServer((config.host, config.port), handler)


def main() -> int:
    try:
        config = Config()
    except Exception as exc:  # noqa: BLE001 - 配置错误要说清楚再退出
        print(f"配置错误: {exc}", file=sys.stderr)
        return 2
    if not config.token:
        print("拒绝启动：没有设置 VITALS_TOKEN（请设一个足够长的随机口令）。", file=sys.stderr)
        return 2
    server = make_server(config)
    tz_label = os.environ.get("VITALS_TZ", "").strip() or "系统本地时区"
    print(f"vitals-receiver: http://{config.host}:{config.port}  db={config.db_path}  tz={tz_label}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
