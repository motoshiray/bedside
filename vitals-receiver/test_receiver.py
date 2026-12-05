#!/usr/bin/env python3
"""最小自测：起一个真实进程（临时数据库 + 随机端口），跑 POST → latest → 去重。

数据全是手工构造的假数据，形状仿 Health Auto Export 的 REST 导出。
运行：python3 test_receiver.py
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True  # 不在仓库里留 __pycache__

import receiver  # noqa: E402

# 假数据：一段心率（Min/Avg/Max）、一条静息心率、一条 HRV，外加一个应被忽略的步数指标
FAKE_HAE_PAYLOAD = {
    "data": {
        "metrics": [
            {
                "name": "heart_rate",
                "units": "count/min",
                "data": [
                    {"date": "2030-01-02 08:00:00 +0000", "Min": 60, "Avg": 66.5, "Max": 73, "source": "Watch"},
                    {"date": "2030-01-02 08:01:00 +0000", "Min": 62, "Avg": 70, "Max": 78, "source": "Watch"},
                ],
            },
            {
                "name": "resting_heart_rate",
                "units": "count/min",
                "data": [{"date": "2030-01-02 00:00:00 +0000", "qty": 55, "source": "Watch"}],
            },
            {
                "name": "heart_rate_variability",
                "units": "ms",
                "data": [{"date": "2030-01-02 03:00:00 +0000", "qty": 41.2, "source": "Watch"}],
            },
            {
                "name": "step_count",
                "units": "count",
                "data": [{"date": "2030-01-02 08:00:00 +0000", "qty": 300}],
            },
        ],
        "workouts": [],
    }
}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ParserTests(unittest.TestCase):
    def test_hae_shape(self) -> None:
        now = receiver.parse_timestamp("2030-01-03T00:00:00Z", None)
        samples, skipped = receiver.extract_samples(FAKE_HAE_PAYLOAD, received_at=now, tz=receiver.load_tz("UTC"))
        self.assertEqual(skipped, 0)
        by_metric: dict[str, list[float]] = {}
        for s in samples:
            by_metric.setdefault(s["metric"], []).append(s["value"])
        self.assertEqual(sorted(by_metric["heart_rate"]), [66.5, 70.0])
        self.assertEqual(sorted(by_metric["heart_rate_min"]), [60.0, 62.0])
        self.assertEqual(sorted(by_metric["heart_rate_max"]), [73.0, 78.0])
        self.assertEqual(by_metric["resting_heart_rate"], [55.0])
        self.assertEqual(by_metric["hrv"], [41.2])
        self.assertNotIn("step_count", by_metric)
        self.assertTrue(all(s["unit"] in {"bpm", "ms"} for s in samples))

    def test_flat_shapes(self) -> None:
        now = receiver.parse_timestamp("2030-01-03T00:00:00Z", None)
        tz = receiver.load_tz("UTC")
        payload = [
            {"metric": "Heart Rate", "value": "72 bpm", "timestamp": "2030-01-02T09:00:00Z"},
            {"timestamp": "2030-01-02T09:05:00Z", "heart_rate": 75, "hrv": 38},
            {"metric": "heart_rate", "value": 80, "timestamp": "not-a-time"},  # 解析不了 → 跳过
            {"metric": "heart_rate", "value": None},  # 没数值 → 根本不算样本，不计入 skipped
            {"metric": "heart_rate", "value": "n/a", "timestamp": "2030-01-02T09:10:00Z"},  # 数值不是数 → 跳过
        ]
        samples, skipped = receiver.extract_samples(payload, received_at=now, tz=tz)
        got = sorted((s["time"], s["metric"], s["value"]) for s in samples)
        self.assertEqual(
            got,
            [("09:00:00", "heart_rate", 72.0), ("09:05:00", "heart_rate", 75.0), ("09:05:00", "hrv", 38.0)],
        )
        self.assertEqual(skipped, 2)

    def test_naive_time_uses_configured_tz(self) -> None:
        tz = receiver.load_tz("Asia/Singapore")
        dt = receiver.parse_timestamp("2030-01-02 09:00:00", tz)
        self.assertEqual(receiver.utc_iso(dt), "2030-01-02T01:00:00Z")


class ServerTests(unittest.TestCase):
    proc: subprocess.Popen
    tmpdir: str
    base: str
    token: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.mkdtemp(prefix="vitals-test-")
        cls.token = secrets.token_urlsafe(32)
        port = free_port()
        cls.base = f"http://127.0.0.1:{port}"
        env = dict(os.environ)
        env.update({
            "VITALS_TOKEN": cls.token,
            "VITALS_DB": str(Path(cls.tmpdir) / "vitals.sqlite"),
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "VITALS_TZ": "UTC",
            "VITALS_MAX_BODY": "65536",
        })
        cls.proc = subprocess.Popen(
            [sys.executable, str(HERE / "receiver.py")],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                urllib.request.urlopen(cls.base + "/health", timeout=1).read()
                return
            except (urllib.error.URLError, ConnectionError):
                time.sleep(0.1)
        cls.tearDownClass()
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.proc.poll() is None:
            cls.proc.terminate()
            try:
                cls.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
                cls.proc.wait()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def request(self, method: str, path: str, *, body: object = None, headers: dict | None = None,
                raw: bytes | None = None) -> tuple[int, dict]:
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers or {})
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def auth(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    def test_flow(self) -> None:
        # 1. 写入
        status, res = self.request("POST", "/api/vitals", body=FAKE_HAE_PAYLOAD, headers=self.auth())
        self.assertEqual(status, 200, res)
        self.assertEqual(res["inserted"], 8)  # 2×(avg/min/max) + 静息 + HRV，步数被忽略
        self.assertEqual(res["duplicates"], 0)

        # 2. 原样重发 → 全部去重
        status, res = self.request("POST", "/api/vitals", body=FAKE_HAE_PAYLOAD, headers=self.auth())
        self.assertEqual((status, res["inserted"], res["duplicates"]), (200, 0, 8))

        # 3. latest（默认 heart_rate）
        status, res = self.request("GET", "/api/vitals/latest", headers=self.auth())
        self.assertEqual(status, 200, res)
        self.assertEqual(res["sample"]["value"], 70.0)
        self.assertEqual(res["sample"]["ts_utc"], "2030-01-02T08:01:00Z")
        self.assertEqual(res["sample"]["unit"], "bpm")

        # 其他口令写法：X-Vitals-Token 头、?token=
        status, res = self.request("GET", "/api/vitals/latest?metric=hrv",
                                   headers={receiver.TOKEN_HEADER: self.token})
        self.assertEqual((status, res["sample"]["value"]), (200, 41.2))
        status, res = self.request("GET", f"/api/vitals/latest?metric=resting_heart_rate&token={self.token}")
        self.assertEqual((status, res["sample"]["value"]), (200, 55.0))

        # 4. health：带口令能看到数据流状态
        status, res = self.request("GET", "/health", headers=self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(res["stream"]["total_samples"], 8)
        self.assertIsNotNone(res["stream"]["last_push_at"])

    def test_auth_and_limits(self) -> None:
        status, _ = self.request("POST", "/api/vitals", body=FAKE_HAE_PAYLOAD)
        self.assertEqual(status, 401)
        status, _ = self.request("POST", "/api/vitals", body=FAKE_HAE_PAYLOAD,
                                 headers={"Authorization": "Bearer wrong"})
        self.assertEqual(status, 401)
        status, _ = self.request("GET", "/api/vitals/latest")
        self.assertEqual(status, 401)
        status, res = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertNotIn("stream", res)  # 不带口令只回存活
        status, _ = self.request("GET", "/api/vitals/latest?metric=step_count", headers=self.auth())
        self.assertEqual(status, 400)
        status, _ = self.request("POST", "/api/vitals", raw=b"{not json", headers=self.auth())
        self.assertEqual(status, 400)
        status, _ = self.request("POST", "/api/vitals", raw=b" " * 70000, headers=self.auth())
        self.assertEqual(status, 413)


class StartupTests(unittest.TestCase):
    def test_refuses_without_token(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "VITALS_TOKEN"}
        with tempfile.TemporaryDirectory() as tmp:
            env["VITALS_DB"] = str(Path(tmp) / "x.sqlite")
            env["PORT"] = str(free_port())
            proc = subprocess.run([sys.executable, str(HERE / "receiver.py")], env=env,
                                  capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, 2)
            self.assertFalse((Path(tmp) / "x.sqlite").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
