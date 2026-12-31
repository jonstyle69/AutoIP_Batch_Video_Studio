#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoIP Batch Video Studio V1.1 模擬 API 測試。
本地 http.server 模擬 /me、/pricing、/openapi.yaml、/upload、
/image-to-video、/tasks/{id} 與影片下載；不連真實 API、不扣點。
執行：python tests/mock_test.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent.parent
MP4_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 20000
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 2000

OPENAPI = """
openapi: 3.0.0
info:
  title: AutoIP Mock
  version: "1.0"
paths:
  /me:
    get:
      responses: {'200': {description: ok}}
  /pricing:
    get:
      responses: {'200': {description: ok}}
  /upload:
    post:
      requestBody:
        content:
          multipart/form-data:
            schema:
              type: object
              properties:
                file: {type: string, format: binary}
      responses: {'200': {description: ok}}
  /image-to-video:
    post:
      requestBody:
        content:
          application/json:
            schema:
              type: object
              properties:
                prompt: {type: string}
                duration: {type: integer, enum: [5, 10]}
                resolution: {type: string, enum: ['768p', '1080p', '2k']}
                aspect_ratio: {type: string, enum: ['auto', '16:9', '9:16']}
                generate_audio: {type: boolean}
                model: {type: string, enum: ['auto']}
                image_url: {type: string}
      responses: {'200': {description: ok}}
  /tasks/{task_id}:
    get:
      parameters:
        - name: task_id
          in: path
          required: true
          schema: {type: string}
      responses: {'200': {description: ok}}
"""


class MockState:
    def __init__(self):
        self.reset()

    def reset(self):
        self.balance = 100000
        self.submits = 0
        self.uploads = 0
        self.tasks = {}
        self.prompts = []
        self.drop_first_poll = False
        self.drop_first_download = False
        self.never_complete = False
        self._poll_dropped = False
        self._dl_dropped = False
        self.lock = threading.Lock()


STATE = MockState()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _drop(self):
        try:
            self.connection.shutdown(1)
        except OSError:
            pass
        self.connection.close()

    def do_GET(self):
        path = self.path
        if path == "/api/v1/openapi.yaml":
            body = OPENAPI.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/yaml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/v1/me":
            self._json({"credits": STATE.balance, "max_concurrent_tasks": 2})
        elif path == "/api/v1/pricing":
            self._json({"models": [{"model": "auto", "type": "image-to-video",
                                    "resolution": "768p", "duration": 5,
                                    "credits": 10}]})
        elif path.startswith("/api/v1/tasks/"):
            task_id = path.rsplit("/", 1)[-1]
            with STATE.lock:
                if STATE.drop_first_poll and not STATE._poll_dropped:
                    STATE._poll_dropped = True
                    drop = True
                else:
                    drop = False
            if drop:
                self._drop()
                return
            task = STATE.tasks.get(task_id)
            if task is None:
                self._json({"error": "not found"}, 404)
                return
            task["polls"] += 1
            if STATE.never_complete or task["polls"] < 2:
                self._json({"task_uuid": task_id, "status": "running"})
            else:
                host = self.headers.get("Host", "127.0.0.1")
                self._json({"task_uuid": task_id, "status": "completed",
                            "video_url": f"http://{host}/download/{task_id}.mp4"})
        elif path.startswith("/download/"):
            with STATE.lock:
                if STATE.drop_first_download and not STATE._dl_dropped:
                    STATE._dl_dropped = True
                    drop = True
                else:
                    drop = False
            if drop:
                self._drop()
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(MP4_BYTES)))
            self.end_headers()
            self.wfile.write(MP4_BYTES)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""
        if self.path == "/api/v1/upload":
            with STATE.lock:
                STATE.uploads += 1
                n = STATE.uploads
            host = self.headers.get("Host", "127.0.0.1")
            self._json({"id": f"up-{n}", "url": f"http://{host}/files/{n}.png"})
        elif self.path == "/api/v1/image-to-video":
            with STATE.lock:
                STATE.submits += 1
                n = STATE.submits
                try:
                    payload = json.loads(body or b"{}")
                except ValueError:
                    payload = {}
                STATE.prompts.append(payload.get("prompt", ""))
                STATE.tasks[f"task-{n}"] = {"polls": 0}
            self._json({"task_uuid": f"task-{n}", "status": "queued"})
        else:
            self._json({"error": "not found"}, 404)


def make_tool_copy(base: Path, name: str) -> Path:
    dest = base / name
    dest.mkdir(parents=True)
    for f in ("batch_video.py", "prompt.txt"):
        shutil.copy(TOOL_DIR / f, dest / f)
    cfg = json.loads((TOOL_DIR / "config.json").read_text(encoding="utf-8"))
    cfg["poll_interval_seconds"] = 0.05
    cfg["max_wait_seconds"] = 30
    (dest / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    for d in ("INPUT", "OUTPUT", "LOGS"):
        (dest / d).mkdir()
    return dest


def run_tool(tool: Path, base_url: str, *args, timeout=300):
    env = dict(os.environ)
    env["AUTOIP_API_KEY"] = "mock-test-key-not-real"
    env["AUTOIP_BASE_URL"] = base_url
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, str(tool / "batch_video.py"), *args],
        cwd=str(tool), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout)
    return proc


def add_images(tool: Path, names):
    for name in names:
        (tool / "INPUT" / name).write_bytes(PNG_BYTES)


RESULTS = []


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    RESULTS.append((name, cond, detail))
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))
    return cond


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}/api/v1"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    tmp = Path(tempfile.mkdtemp(prefix="autoip_mock_test_"))
    print(f"Mock API: {base_url}\n測試目錄: {tmp}\n")

    try:
        # 1 張 + 專屬 Prompt + 跳過已完成
        STATE.reset()
        tool = make_tool_copy(tmp, "case1")
        add_images(tool, ["001.png"])
        (tool / "INPUT" / "001.txt").write_text("SPECIAL PROMPT FOR 001", encoding="utf-8")
        p = run_tool(tool, base_url, "--run", "--yes")
        check("1 張生成", p.returncode == 0 and (tool / "OUTPUT" / "001.mp4").exists()
              and STATE.submits == 1, f"submits={STATE.submits}")
        check("單張專屬 Prompt 優先", STATE.prompts == ["SPECIAL PROMPT FOR 001"],
              str(STATE.prompts))
        p2 = run_tool(tool, base_url, "--run", "--yes")
        check("已完成影片跳過不重送", p2.returncode == 0 and STATE.submits == 1,
              f"submits={STATE.submits}")

        # 10 張
        STATE.reset()
        tool = make_tool_copy(tmp, "case10")
        add_images(tool, [f"{i:03d}.png" for i in range(1, 11)])
        p = run_tool(tool, base_url, "--run", "--yes")
        outs = list((tool / "OUTPUT").glob("*.mp4"))
        check("10 張批次", p.returncode == 0 and len(outs) == 10 and STATE.submits == 10,
              f"outputs={len(outs)} submits={STATE.submits}")

        # 40 張
        STATE.reset()
        tool = make_tool_copy(tmp, "case40")
        add_images(tool, [f"{i:03d}.png" for i in range(1, 41)])
        p = run_tool(tool, base_url, "--run", "--yes")
        outs = list((tool / "OUTPUT").glob("*.mp4"))
        check("40 張批次", p.returncode == 0 and len(outs) == 40 and STATE.submits == 40,
              f"outputs={len(outs)} submits={STATE.submits}")

        # 編號不連續
        STATE.reset()
        tool = make_tool_copy(tmp, "case_gap")
        add_images(tool, ["001.png", "003.png", "010.png", "999.png"])
        p = run_tool(tool, base_url, "--run", "--yes")
        names = sorted(x.name for x in (tool / "OUTPUT").glob("*.mp4"))
        check("編號不連續", names == ["001.mp4", "003.mp4", "010.mp4", "999.mp4"], str(names))

        # 中文路徑與檔名
        STATE.reset()
        tool = make_tool_copy(tmp, "中文工具資料夾")
        add_images(tool, ["中文圖片001.png", "豪宅外觀002.jpg"])
        p = run_tool(tool, base_url, "--run", "--yes")
        names = sorted(x.name for x in (tool / "OUTPUT").glob("*.mp4"))
        check("中文路徑與檔名", p.returncode == 0 and len(names) == 2, str(names))

        # 重複主檔名
        STATE.reset()
        tool = make_tool_copy(tmp, "case_dup")
        add_images(tool, ["001.png", "001.jpg"])
        p = run_tool(tool, base_url, "--run", "--yes")
        names = sorted(x.name for x in (tool / "OUTPUT").glob("*.mp4"))
        check("重複主檔名不覆蓋", names == ["001__jpg.mp4", "001__png.mp4"], str(names))

        # 網路中斷：查詢與下載各斷一次，只重試查詢/下載不重送
        STATE.reset()
        STATE.drop_first_poll = True
        STATE.drop_first_download = True
        tool = make_tool_copy(tmp, "case_net")
        add_images(tool, ["001.png"])
        p = run_tool(tool, base_url, "--run", "--yes")
        check("網路中斷重試查詢/下載", p.returncode == 0
              and (tool / "OUTPUT" / "001.mp4").exists() and STATE.submits == 1,
              f"submits={STATE.submits}")

        # 斷點續傳：先逾時保留任務，再 resume，斷言不新增提交
        STATE.reset()
        STATE.never_complete = True
        tool = make_tool_copy(tmp, "case_resume")
        cfg = json.loads((tool / "config.json").read_text(encoding="utf-8"))
        cfg["max_wait_seconds"] = 1
        (tool / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        add_images(tool, ["001.png"])
        p = run_tool(tool, base_url, "--run", "--yes")
        state = json.loads((tool / "LOGS" / "state.json").read_text(encoding="utf-8"))
        entry = list(state["entries"].values())[0]
        check("逾時保留 Task ID 不重送", STATE.submits == 1
              and entry.get("task_id") == "task-1" and entry.get("status") == "submitted",
              str(entry.get("status")))
        STATE.never_complete = False
        cfg["max_wait_seconds"] = 30
        (tool / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = run_tool(tool, base_url, "--resume", "--yes")
        check("Resume 續查完成且不新增提交", p.returncode == 0
              and (tool / "OUTPUT" / "001.mp4").exists() and STATE.submits == 1,
              f"submits={STATE.submits}")

        # 點數不足：餘額 5 < 單支預估 10，不提交
        STATE.reset()
        STATE.balance = 5
        tool = make_tool_copy(tmp, "case_credits")
        add_images(tool, ["001.png", "002.png"])
        p = run_tool(tool, base_url, "--run", "--yes")
        check("點數不足停止新增任務", STATE.submits == 0
              and not list((tool / "OUTPUT").glob("*.mp4")),
              f"submits={STATE.submits}")

        # 日誌不得包含金鑰
        logs = ""
        for lf in tmp.rglob("*.log"):
            logs += lf.read_text(encoding="utf-8", errors="replace")
        check("日誌不含 API Key", "mock-test-key-not-real" not in logs)
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n結果：{passed}/{len(RESULTS)} 通過")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
