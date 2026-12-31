#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoIP Batch Video Studio V1.1
Windows 一鍵批次圖片轉影片工具。

設計重點（防重複扣點）：
- 已完成且驗證有效的影片自動跳過。
- 每張圖片以「相對檔名 + SHA256 + 生成設定 + Prompt 雜湊」記錄狀態。
- API 任務建立後立即把 Task ID 寫入 LOGS/state.json，之後只查詢/下載，絕不重送。
- 等待逾時、網路中斷：只重試查詢與下載，不重新提交付費任務。
- 失敗任務列入 LOGS/failed.json，不自動重送；需在選單明確確認才重送。
- 點數不足（HTTP 402 或餘額低於單支預估）停止新增任務。
- 鎖檔防止重複啟動；Ctrl+C 安全中止，狀態已保存可續跑。
- API Key 只存在本機 .env 或環境變數 AUTOIP_API_KEY，永不寫入日誌。

API 適配：官方 OpenAPI 需要金鑰才能讀取，因此本工具在首次設定（SETUP）
時以使用者本機金鑰抓取 openapi.yaml，自動探索點數/報價/上傳/圖生影片/
任務查詢端點與請求欄位，並快取到 LOGS/api_profile.json（不含金鑰）。
若探索失敗，退回公開已知慣例（GET /me、GET /pricing、POST /upload、
POST /image-to-video、GET /tasks/{id}）。
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import mimetypes
import os
import re
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urljoin

try:
    import requests
except ImportError:  # pragma: no cover
    print("缺少 requests 套件，請先執行 SETUP.bat 安裝。")
    sys.exit(1)

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

VERSION = "V1.1"
BASE_DIR = Path(__file__).resolve().parent
INPUT_DIR = BASE_DIR / "INPUT"
OUTPUT_DIR = BASE_DIR / "OUTPUT"
LOGS_DIR = BASE_DIR / "LOGS"
CONFIG_PATH = BASE_DIR / "config.json"
PROMPT_PATH = BASE_DIR / "prompt.txt"
ENV_PATH = BASE_DIR / ".env"
STATE_PATH = LOGS_DIR / "state.json"
FAILED_PATH = LOGS_DIR / "failed.json"
PROFILE_PATH = LOGS_DIR / "api_profile.json"
LOCK_PATH = LOGS_DIR / ".lock"

DEFAULT_BASE_URL = "https://autoip.app/api/v1"
SUPPORTED_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

DEFAULT_CONFIG = {
    "model": "auto",
    "resolution": "2k",
    "duration": 8,
    "generate_audio": False,
    "aspect_ratio": "16:9",
    "concurrency": 1,
    "off_peak_only": False,
    "budget_limit": 0,
    "poll_interval_seconds": 10,
    "max_wait_seconds": 3600,
    "base_url": DEFAULT_BASE_URL,
}

DEFAULT_PROMPT = (
    "Cinematic image-to-video animation. Preserve the original subject, facial identity, "
    "clothing, composition, environment and visual style. Introduce subtle natural motion "
    "appropriate to the scene, gentle cinematic camera movement, realistic lighting and "
    "smooth motion. Maintain consistent anatomy and object geometry. Avoid facial changes, "
    "deformation, morphing, flickering, sudden camera movements and unwanted objects. "
    "Stationary vehicles, buildings and products must remain stationary unless movement is "
    "explicitly requested. No added text, subtitles or watermarks."
)

# ---------------------------------------------------------------------------
# 基礎工具
# ---------------------------------------------------------------------------

_api_key_cache: str | None = None
_log_lock = threading.Lock()
_stop_event = threading.Event()


def ensure_dirs() -> None:
    for d in (INPUT_DIR, OUTPUT_DIR, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def redact(text: str) -> str:
    key = _api_key_cache
    if key and len(key) >= 6:
        text = text.replace(key, "***REDACTED***")
    # 額外遮蔽疑似 Bearer token
    text = re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1***REDACTED***", text)
    return text


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {redact(str(msg))}"
    with _log_lock:
        print(line, flush=True)
        try:
            ensure_dirs()
            logfile = LOGS_DIR / f"batch_{datetime.now().strftime('%Y%m%d')}.log"
            with open(logfile, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    saved = load_json(CONFIG_PATH, {})
    if isinstance(saved, dict):
        cfg.update({k: v for k, v in saved.items() if k in DEFAULT_CONFIG})
    # 環境變數覆寫（測試/進階用途，不寫回 config）
    if os.environ.get("AUTOIP_BASE_URL"):
        cfg["base_url"] = os.environ["AUTOIP_BASE_URL"].rstrip("/")
    if os.environ.get("AUTOIP_POLL_INTERVAL"):
        try:
            cfg["poll_interval_seconds"] = float(os.environ["AUTOIP_POLL_INTERVAL"])
        except ValueError:
            pass
    return cfg


def save_config(cfg: dict) -> None:
    out = {k: cfg.get(k, DEFAULT_CONFIG[k]) for k in DEFAULT_CONFIG}
    atomic_write_json(CONFIG_PATH, out)


def load_api_key() -> str | None:
    global _api_key_cache
    key = os.environ.get("AUTOIP_API_KEY", "").strip()
    if not key and ENV_PATH.exists():
        try:
            for raw in ENV_PATH.read_text(encoding="utf-8").splitlines():
                raw = raw.strip()
                if raw.startswith("AUTOIP_API_KEY="):
                    key = raw.split("=", 1)[1].strip().strip('"').strip("'")
                    break
        except OSError:
            key = ""
    _api_key_cache = key or None
    return _api_key_cache


def save_api_key(key: str) -> None:
    # 只寫本機 .env，永不印出、永不進日誌
    ENV_PATH.write_text(f"AUTOIP_API_KEY={key}\n", encoding="utf-8")
    try:
        os.chmod(ENV_PATH, 0o600)
    except OSError:
        pass
    global _api_key_cache
    _api_key_cache = key


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def natural_key(name: str):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", name)]


def is_valid_mp4(path: Path) -> bool:
    try:
        if not path.exists() or path.stat().st_size <= 10 * 1024:
            return False
        with open(path, "rb") as f:
            head = f.read(64)
        return b"ftyp" in head[:16]
    except OSError:
        return False


# ---------------------------------------------------------------------------
# 狀態（防重複扣點核心）
# ---------------------------------------------------------------------------

class State:
    def __init__(self):
        self.lock = threading.Lock()
        data = load_json(STATE_PATH, {})
        self.entries: dict = data.get("entries", {}) if isinstance(data, dict) else {}

    def _save_locked(self) -> None:
        atomic_write_json(STATE_PATH, {"version": VERSION, "entries": self.entries})
        failed = [e for e in self.entries.values() if e.get("status") == "failed"]
        atomic_write_json(FAILED_PATH, {"updated": datetime.now().isoformat(), "failed": failed})

    def get(self, key: str):
        with self.lock:
            e = self.entries.get(key)
            return dict(e) if e else None

    def upsert(self, key: str, **fields) -> dict:
        with self.lock:
            e = self.entries.get(key, {})
            e.update(fields)
            e["updated_at"] = datetime.now().isoformat(timespec="seconds")
            self.entries[key] = e
            self._save_locked()
            return dict(e)

    def all_entries(self):
        with self.lock:
            return {k: dict(v) for k, v in self.entries.items()}


def settings_signature(cfg: dict) -> str:
    relevant = {k: cfg.get(k) for k in
                ("model", "resolution", "duration", "generate_audio", "aspect_ratio")}
    return sha256_text(json.dumps(relevant, sort_keys=True))[:16]

def duration_from_prompt(prompt: str):
    """從 Prompt 讀秒數（about 8 seconds / 8 seconds / 8 秒），沒有則 None。"""
    m = re.search(r"(?:about\s+)?(\d+(?:\.\d+)?)\s*(?:seconds?|secs?|秒)", prompt, re.I)
    if not m:
        return None
    v = float(m.group(1))
    return int(v) if v == int(v) else v


def effective_cfg(cfg: dict, prompt: str) -> dict:
    """單張有效設定：Prompt 有寫秒數/解析度指令就以 Prompt 為準。
    解析度指令寫在 Prompt 開頭，如 [2k] 或 [768p]，送出前會移除。"""
    c = dict(cfg)
    d = duration_from_prompt(prompt)
    if d:
        c["duration"] = d
    m = re.match(r"\s*\[(2k|768p|480p|1080p)\]", prompt, re.I)
    if m:
        c["resolution"] = m.group(1).lower()
    return c


def strip_directives(prompt: str) -> str:
    return re.sub(r"^\s*\[(?:2k|768p|480p|1080p)\]\s*", "", prompt, flags=re.I)

# ---------------------------------------------------------------------------
# 鎖檔（防止重複啟動）
# ---------------------------------------------------------------------------

class AlreadyRunning(Exception):
    pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, timeout=10)
            return str(pid) in out.stdout
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_lock() -> None:
    ensure_dirs()
    if LOCK_PATH.exists():
        try:
            info = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
            pid = int(info.get("pid", 0))
        except Exception:
            pid = 0
        if pid and pid != os.getpid() and _pid_alive(pid):
            raise AlreadyRunning(
                f"另一個批次程序正在執行（PID {pid}），為防止重複扣點，本次不啟動。")
        # 殘留鎖（上次異常結束）：清除後接管，任務狀態仍由 state.json 保護
        log("偵測到殘留鎖檔（上次可能異常結束），已清除並接管；已提交任務將以 Task ID 續查，不會重送。")
    LOCK_PATH.write_text(json.dumps(
        {"pid": os.getpid(), "started": datetime.now().isoformat()}), encoding="utf-8")


def release_lock() -> None:
    try:
        if LOCK_PATH.exists():
            info = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
            if int(info.get("pid", 0)) == os.getpid():
                LOCK_PATH.unlink()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# API 用戶端（自適應 OpenAPI 探索）
# ---------------------------------------------------------------------------

class InsufficientCredits(Exception):
    pass


class ApiError(Exception):
    pass


FALLBACK_PROFILE = {
    "credits_path": "/me",
    "pricing_path": "/pricing",
    "upload_path": "/upload",
    "generate_path": "/videos/image-to-video",
    "task_path": "/tasks/{task_id}",
    "generate_content_type": "application/json",
    "generate_properties": {},
    "upload_file_field": "file",
    "source": "fallback",
}


def _resolve_ref(spec: dict, node):
    seen = 0
    while isinstance(node, dict) and "$ref" in node and seen < 10:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            break
        cur = spec
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(cur, dict) or part not in cur:
                return {}
            cur = cur[part]
        node = cur
        seen += 1
    return node if isinstance(node, dict) else {}


def _request_schema(spec: dict, operation: dict):
    """回傳 (content_type, properties dict)。"""
    body = _resolve_ref(spec, operation.get("requestBody", {}) or {})
    content = body.get("content", {}) or {}
    for ctype in ("multipart/form-data", "application/json"):
        if ctype in content:
            schema = _resolve_ref(spec, (content[ctype] or {}).get("schema", {}) or {})
            props = {}
            for name, pschema in (schema.get("properties", {}) or {}).items():
                pschema = _resolve_ref(spec, pschema or {})
                props[name] = {
                    "type": pschema.get("type"),
                    "format": pschema.get("format"),
                    "enum": pschema.get("enum"),
                }
            return ctype, props
    return "application/json", {}


def discover_profile(base_url: str, api_key: str) -> dict:
    """以本機金鑰抓官方 OpenAPI，探索端點。失敗時回傳 fallback。"""
    profile = dict(FALLBACK_PROFILE)
    if yaml is None:
        profile["source"] = "fallback (PyYAML 未安裝)"
        return profile
    try:
        resp = requests.get(
            f"{base_url}/openapi.yaml",
            headers={"Authorization": f"Bearer {api_key}"}, timeout=30)
        if resp.status_code != 200:
            log(f"OpenAPI 抓取回應 HTTP {resp.status_code}，改用預設端點慣例。")
            profile["source"] = f"fallback (openapi HTTP {resp.status_code})"
            return profile
        spec = yaml.safe_load(resp.text)
        if not isinstance(spec, dict) or "paths" not in spec:
            profile["source"] = "fallback (openapi 格式無法解析)"
            return profile
    except Exception as exc:
        log(f"OpenAPI 抓取失敗（{type(exc).__name__}），改用預設端點慣例。")
        profile["source"] = "fallback (openapi 連線失敗)"
        return profile

    paths = spec.get("paths", {}) or {}

    def score_credits(p):
        lp = p.lower()
        if lp in ("/me", "/credits", "/account", "/balance", "/profile", "/user"):
            return 100
        if "credit" in lp or "balance" in lp:
            return 80
        if lp.endswith("/me"):
            return 70
        return -1

    def score_generate(p):
        lp = p.lower()
        if any(bad in lp for bad in ("lip", "dance", "multi", "keyframe",
                                     "text-to-video", "text_to_video", "tts", "audio")):
            return -1
        if "image-to-video" in lp or "image_to_video" in lp:
            return 100
        if "i2v" in lp:
            return 90
        if "image" in lp and "video" in lp:
            return 60
        return -1

    best = {}
    for path, ops in paths.items():
        if not isinstance(ops, dict):
            continue
        for method, op in ops.items():
            method = method.lower()
            if not isinstance(op, dict):
                continue
            lp = path.lower()
            candidates = []
            if method == "get":
                candidates.append(("credits_path", score_credits(path)))
                candidates.append(("pricing_path",
                                   100 if ("pricing" in lp or "price" in lp) else -1))
                candidates.append(("task_path",
                                   100 if ("task" in lp and "{" in path) else -1))
            if method == "post":
                candidates.append(("upload_path", 100 if "upload" in lp else -1))
                candidates.append(("generate_path", score_generate(path)))
            for field, sc in candidates:
                if sc > 0 and sc > best.get(field, (-1, None))[0]:
                    best[field] = (sc, path, op)

    for field, (_sc, path, _op) in best.items():
        profile[field] = path

    if "generate_path" in best:
        ctype, props = _request_schema(spec, best["generate_path"][2])
        profile["generate_content_type"] = ctype
        profile["generate_properties"] = props
    if "upload_path" in best:
        _ct, uprops = _request_schema(spec, best["upload_path"][2])
        for name, ps in uprops.items():
            if ps.get("format") == "binary" or name.lower() in (
                    "file", "image", "upload", "media"):
                profile["upload_file_field"] = name
                break
    profile["source"] = "openapi"
    profile["discovered_at"] = datetime.now().isoformat(timespec="seconds")
    return profile


def find_recursive(obj, key_names, prefer_contains=None):
    """遞迴找第一個符合 key 名稱的值。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower() in key_names and v not in (None, "", {}, []):
                if prefer_contains is None or prefer_contains in str(v):
                    return v
        for v in obj.values():
            r = find_recursive(v, key_names, prefer_contains)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for item in obj:
            r = find_recursive(item, key_names, prefer_contains)
            if r is not None:
                return r
    return None



def find_mp4_url(obj):
    """遞迴找任何 .mp4 網址字串（欄位名不拘）。"""
    if isinstance(obj, str):
        return obj if ".mp4" in obj.lower() and obj.startswith("http") else None
    if isinstance(obj, dict):
        for v in obj.values():
            r = find_mp4_url(v)
            if r: return r
    if isinstance(obj, (list, tuple)):
        for v in obj:
            r = find_mp4_url(v)
            if r: return r
    return None

class ApiClient:
    def __init__(self, cfg: dict, api_key: str):
        self.cfg = cfg
        self.base_url = str(cfg.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        self.api_key = api_key
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {api_key}"})
        self.profile = self._load_profile()

    def _load_profile(self) -> dict:
        cached = load_json(PROFILE_PATH, None)
        if isinstance(cached, dict) and cached.get("generate_path"):
            merged = dict(FALLBACK_PROFILE)
            merged.update(cached)
            return merged
        return dict(FALLBACK_PROFILE)

    def refresh_profile(self) -> dict:
        self.profile = discover_profile(self.base_url, self.api_key)
        ensure_dirs()
        atomic_write_json(PROFILE_PATH, self.profile)
        log(f"API 端點探索完成（來源：{self.profile.get('source')}）")
        log(f"  點數={self.profile.get('credits_path')} 報價={self.profile.get('pricing_path')} "
            f"上傳={self.profile.get('upload_path')} 生成={self.profile.get('generate_path')} "
            f"查詢={self.profile.get('task_path')}")
        return self.profile

    def ensure_profile(self) -> None:
        if self.profile.get("source") == "fallback" and not PROFILE_PATH.exists():
            self.refresh_profile()

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return self.base_url + (path if path.startswith("/") else "/" + path)

    def get_json(self, path: str, timeout=30):
        resp = self.session.get(self._url(path), timeout=timeout)
        return resp

    # ---- 點數 / 報價 -------------------------------------------------------
    def get_credits(self):
        """回傳 (餘額 or None, max_concurrent or None)。不扣點。"""
        tried = []
        for path in [self.profile.get("credits_path"), "/me", "/credits",
                     "/account", "/balance"]:
            if not path or path in tried:
                continue
            tried.append(path)
            try:
                resp = self.get_json(path)
            except requests.RequestException:
                continue
            if resp.status_code == 401:
                raise ApiError("API Key 認證失敗（HTTP 401），請執行 SETTINGS.bat 更換金鑰。")
            if resp.status_code != 200:
                continue
            try:
                data = resp.json()
            except ValueError:
                continue
            balance = find_recursive(data, {
                "credits", "credit_balance", "balance", "remaining_credits",
                "remaining", "available_credits", "points", "credit"})
            max_conc = find_recursive(data, {
                "max_concurrent_tasks", "max_concurrency", "concurrency_limit"})
            if isinstance(balance, (int, float)):
                return balance, (int(max_conc) if isinstance(max_conc, (int, float)) else None)
            if isinstance(balance, str):
                try:
                    return float(balance), None
                except ValueError:
                    pass
        return None, None

    def estimate_cost(self, cfg: dict):
        """回傳單支預估點數 or None（未知）。不扣點。"""
        path = self.profile.get("pricing_path")
        if not path:
            return None
        try:
            resp = self.get_json(path)
            if resp.status_code != 200:
                return None
            data = resp.json()
        except (requests.RequestException, ValueError):
            return None

        candidates = []

        def walk(node, context=""):
            if isinstance(node, dict):
                price = None
                per_second = False
                for k, v in node.items():
                    lk = k.lower()
                    if lk in ("credits", "cost", "price", "credit_cost",
                              "points", "amount") and isinstance(v, (int, float)):
                        price = v
                    if "per_second" in lk and isinstance(v, (int, float)):
                        price = v
                        per_second = True
                if price is not None:
                    blob = (context + " " + json.dumps(node, ensure_ascii=False)).lower()
                    score = 0
                    if str(cfg.get("model", "")).lower() in blob:
                        score += 3
                    if str(cfg.get("resolution", "")).lower() in blob:
                        score += 3
                    if str(cfg.get("duration", "")) in blob:
                        score += 2
                    if "image" in blob and "video" in blob:
                        score += 2
                    candidates.append((score, price * (cfg.get("duration", 5) if per_second else 1)))
                for k, v in node.items():
                    walk(v, context + " " + str(k))
            elif isinstance(node, list):
                for item in node:
                    walk(item, context)

        walk(data)
        if not candidates:
            return None
        candidates.sort(key=lambda x: -x[0])
        # 至少要有部分對應（模型/解析度/圖生影片）才採信，避免誤報
        if candidates[0][0] < 2:
            return None
        return candidates[0][1]

    # ---- 上傳 / 生成 / 查詢 / 下載 ----------------------------------------
    def upload_image(self, image_path: Path) -> dict:
        path = self.profile.get("upload_path")
        if not path:
            raise ApiError("API 未提供圖片上傳端點。")
        field = self.profile.get("upload_file_field") or "file"
        mime = mimetypes.guess_type(image_path.name)[0] or "application/octet-stream"
        with open(image_path, "rb") as f:
            resp = self.session.post(
                self._url(path),
                files={field: (image_path.name, f, mime)}, timeout=300)
        if resp.status_code == 402:
            raise InsufficientCredits("點數不足（上傳回應 HTTP 402）。")
        if resp.status_code not in (200, 201):
            raise ApiError(f"圖片上傳失敗 HTTP {resp.status_code}：{resp.text[:300]}")
        try:
            data = resp.json()
        except ValueError:
            raise ApiError("圖片上傳回應不是 JSON，無法取得圖片網址/ID。")
        url = find_recursive(data, {"url", "image_url", "file_url", "download_url"})
        uid = find_recursive(data, {"id", "file_id", "upload_id", "image_id", "media_id"})
        if url is None and uid is None:
            raise ApiError(f"上傳回應缺少 url/id：{str(data)[:300]}")
        return {"url": url, "id": uid, "raw": data}

    def _build_payload(self, image_path: Path, prompt: str, cfg: dict):
        props = self.profile.get("generate_properties") or {}
        ctype = self.profile.get("generate_content_type") or "application/json"

        field_map = [
            (("prompt", "text_prompt", "description"), prompt),
            (("duration", "duration_seconds", "seconds", "length"), cfg.get("duration")),
            (("resolution", "quality", "size"), cfg.get("resolution")),
            (("aspect_ratio", "ratio", "aspect"), cfg.get("aspect_ratio")),
            (("generate_audio", "audio", "with_audio", "sound", "enable_audio"),
             bool(cfg.get("generate_audio"))),
            (("model", "model_name", "version"), cfg.get("model")),
        ]
        image_fields = ("image", "image_url", "start_image", "first_frame",
                        "start_frame", "input_image", "image_id", "upload_id",
                        "file_id", "media_id", "source_image", "init_image")

        payload = {}
        if props:
            for names, value in field_map:
                for n in names:
                    if n in props:
                        # 模型 auto / 比例 auto：若 enum 不含 auto 就不送，交給 API 預設
                        enum = props[n].get("enum")
                        if value == "auto" and enum and "auto" not in enum:
                            break
                        if enum and value not in enum:
                            # 大小寫/格式對齊（如 2k→2K、16:9）
                            match = next((e for e in enum
                                          if str(e).lower() == str(value).lower()), None)
                            if match is None and isinstance(value, (int, float)) \
                                    and all(isinstance(e, (int, float)) for e in enum):
                                match = min(enum, key=lambda e: abs(e - value))
                            if match is not None:
                                value = match
                        payload[n] = value
                        break
            image_field = next((n for n in image_fields if n in props), None)
        else:
            # 無 schema 資訊時的標準慣例
            payload = {
                "prompt": prompt,
                "duration": cfg.get("duration"),
                "resolution": cfg.get("resolution"),
                "aspect_ratio": cfg.get("aspect_ratio"),
                "generate_audio": bool(cfg.get("generate_audio")),
                "model": cfg.get("model"),
            }
            image_field = "image_url"

        if ctype == "multipart/form-data":
            data = {k: (str(v).lower() if isinstance(v, bool) else str(v))
                    for k, v in payload.items()}
            return ("multipart", data, image_field or "image")

        # JSON：需要圖片 url/id
        if image_field is None:
            raise ApiError("生成端點 schema 中找不到圖片欄位，無法送出（未扣點）。")
        if self.profile.get("upload_path"):
            up = self.upload_image(image_path)
            if image_field.endswith("_id") or image_field == "id":
                value = up["id"] if up["id"] is not None else up["url"]
            else:
                value = up["url"] if up["url"] is not None else up["id"]
            payload[image_field] = value
        elif any(t in image_field for t in ("url", "base64", "image")):
            mime = mimetypes.guess_type(image_path.name)[0] or "image/png"
            b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
            payload[image_field] = f"data:{mime};base64,{b64}"
        else:
            raise ApiError("API 無上傳端點且圖片欄位不接受 URL/base64（未扣點）。")
        return ("json", payload, image_field)

    def submit(self, image_path: Path, prompt: str, cfg: dict) -> dict:
        """提交生成任務。回傳 {task_id, video_url}（可能直接完成）。"""
        kind, payload, image_field = self._build_payload(image_path, prompt, cfg)
        path = self.profile.get("generate_path") or "/videos/image-to-video"
        if kind == "multipart":
            mime = mimetypes.guess_type(image_path.name)[0] or "application/octet-stream"
            with open(image_path, "rb") as f:
                resp = self.session.post(
                    self._url(path), data=payload,
                    files={image_field: (image_path.name, f, mime)}, timeout=300)
        else:
            resp = self.session.post(self._url(path), json=payload, timeout=300)
        if resp.status_code == 402:
            raise InsufficientCredits("點數不足（生成回應 HTTP 402），已停止新增任務。")
        if resp.status_code == 401:
            raise ApiError("API Key 認證失敗（HTTP 401）。")
        if resp.status_code not in (200, 201, 202):
            raise ApiError(f"生成任務提交失敗 HTTP {resp.status_code}：{resp.text[:300]}")
        try:
            data = resp.json()
        except ValueError:
            raise ApiError("生成回應不是 JSON，無法取得 Task ID。")
        task_id = find_recursive(data, {"task_uuid", "task_id", "uuid", "id", "job_id"})
        video_url = find_recursive(
            data, {"video_url", "download_url", "output_url", "result_url", "url"},
            prefer_contains=".mp4")
        if task_id is None and not video_url:
            raise ApiError(f"生成回應缺少 Task ID：{str(data)[:300]}")
        return {"task_id": str(task_id) if task_id is not None else None,
                "video_url": video_url}

    def poll_once(self, task_id: str) -> dict:
        """查詢一次任務。回傳 {status: pending|completed|failed, video_url, error}。"""
        template = self.profile.get("task_path") or "/tasks/{task_id}"
        path = re.sub(r"\{[^}]+\}", quote(str(task_id), safe=""), template)
        resp = self.session.get(self._url(path), timeout=60)
        if resp.status_code == 401:
            raise ApiError("API Key 認證失敗（HTTP 401）。")
        if resp.status_code != 200:
            raise ApiError(f"任務查詢失敗 HTTP {resp.status_code}：{resp.text[:200]}")
        data = resp.json()
        status_raw = find_recursive(data, {"status", "state", "task_status"})
        status = str(status_raw or "").lower()
        video_url = find_mp4_url(data) or find_recursive(
            data, {"video_url", "download_url", "output_url", "result_url", "url"},
            prefer_contains=".mp4")
        if status in ("completed", "complete", "succeeded", "succeed", "success",
                      "done", "finished", "ready", "ok", "2") or \
                (video_url and status not in
                 ("pending", "running", "processing", "queued", "in_progress",
                  "waiting", "generating", "1", "0")):
            if video_url:
                return {"status": "completed", "video_url": video_url}
            return {"status": "pending", "video_url": None}
        if status in ("failed", "failure", "error", "cancelled", "canceled",
                      "rejected"):
            err = find_recursive(data, {"error", "error_message", "message", "reason"})
            return {"status": "failed", "video_url": None, "error": str(err or status)}
        return {"status": "pending", "video_url": None, "raw_status": status_raw}

    def download(self, url: str, dest: Path) -> None:
        """串流下載到 .part，驗證後改名。失敗拋例外，由呼叫端重試下載（不重送任務）。"""
        full = urljoin(self.base_url + "/", url)
        part = dest.with_suffix(dest.suffix + ".part")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self.session.get(full, stream=True, timeout=600) as resp:
            if resp.status_code != 200:
                raise ApiError(f"下載失敗 HTTP {resp.status_code}")
            with open(part, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1024 * 256):
                    if chunk:
                        f.write(chunk)
        if not is_valid_mp4(part):
            size = part.stat().st_size if part.exists() else 0
            raise ApiError(f"下載檔案驗證失敗（{size} bytes，非有效 MP4），保留 .part 供檢查。")
        os.replace(part, dest)


# ---------------------------------------------------------------------------
# 掃描與批次處理
# ---------------------------------------------------------------------------

def shared_prompt() -> str:
    if PROMPT_PATH.exists():
        text = PROMPT_PATH.read_text(encoding="utf-8").strip()
        if text:
            return text
    return DEFAULT_PROMPT


def scan_images() -> list[dict]:
    ensure_dirs()
    files = [p for p in INPUT_DIR.iterdir()
             if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS]
    files.sort(key=lambda p: natural_key(p.name))
    # 重複主檔名（001.png + 001.jpg）→ 輸出加副檔名區分，避免互相覆蓋
    stems: dict[str, int] = {}
    for p in files:
        stems[p.stem.lower()] = stems.get(p.stem.lower(), 0) + 1
    used: set[str] = set()
    items = []
    prompt_default = shared_prompt()
    for p in files:
        if stems[p.stem.lower()] > 1:
            out_name = f"{p.stem}__{p.suffix.lower().lstrip('.')}.mp4"
        else:
            out_name = f"{p.stem}.mp4"
        n = 2
        base_out = out_name
        while out_name.lower() in used:
            out_name = f"{Path(base_out).stem}__{n}.mp4"
            n += 1
        used.add(out_name.lower())
        sidecar = p.with_suffix(".txt")
        if sidecar.exists() and sidecar.read_text(encoding="utf-8").strip():
            prompt = sidecar.read_text(encoding="utf-8").strip()
            prompt_source = sidecar.name
        else:
            prompt = prompt_default
            prompt_source = "prompt.txt"
        items.append({
            "image": p,
            "output": OUTPUT_DIR / out_name,
            "prompt": prompt,
            "prompt_source": prompt_source,
        })
    return items


def item_key(item: dict, cfg: dict) -> str:
    rel = item["image"].name
    return "|".join([
        rel,
        sha256_file(item["image"]),
        settings_signature(effective_cfg(cfg, item["prompt"])),
        sha256_text(item["prompt"])[:16],
    ])



def in_off_peak(now=None) -> bool:
    """AutoIP API 離峰半價：台灣時間 03:00–09:00。"""
    from datetime import datetime, timezone, timedelta
    t = now or datetime.now(timezone(timedelta(hours=8)))
    return 3 <= t.hour < 9


def wait_for_off_peak():
    import time as _t
    while not in_off_peak() and not _stop_event.is_set():
        log("離峰模式：等待台灣時間 03:00–09:00 半價時段再提交（Ctrl+C 可中止）…")
        _t.sleep(60)

class BatchRunner:
    def __init__(self, client: ApiClient, cfg: dict, state: State):
        self.client = client
        self.cfg = cfg
        self.state = state
        self.insufficient = threading.Event()

    def process(self, item: dict, allow_failed_resubmit: bool = False) -> str:
        """回傳 completed/skipped/failed/pending/stopped。絕不重送已提交任務。"""
        image: Path = item["image"]
        output: Path = item["output"]
        cfg = effective_cfg(self.cfg, item["prompt"])
        key = item_key(item, self.cfg)
        entry = self.state.get(key) or {}
        if not entry.get("task_id"):
            # 設定改過導致 key 不同時，仍以檔名找回既有任務，絕不重送
            for k, v in self.state.all_entries().items():
                if v.get("image") == image.name and v.get("task_id") \
                        and v.get("status") in ("submitted", "pending"):
                    key, entry = k, v
                    break

        # 已完成且有效的影片 → 跳過（不扣點）
        if is_valid_mp4(output):
            if entry.get("status") != "completed":
                self.state.upsert(key, image=image.name, output=output.name,
                                  status="completed", note="既有有效影片，跳過")
            log(f"跳過（已完成）：{image.name} → {output.name}")
            return "skipped"

        # 失敗任務不自動重送
        if entry.get("status") == "failed" and not allow_failed_resubmit:
            log(f"跳過（先前失敗，未自動重送）：{image.name}。如要重送請用選單 [7] 並明確確認。")
            return "failed"

        # 提交結果不明（提交當下斷線/當機，可能已扣點）：絕不自動重送，
        # 需使用者先到 AutoIP 後台確認，再由選單 [7] 明確確認重送。
        if entry.get("status") in ("submit_unknown", "submitting") \
                and not entry.get("task_id") and not allow_failed_resubmit:
            log(f"跳過（上次提交結果不明，可能已扣點，未自動重送）：{image.name}。"
                "請先到 AutoIP 後台確認是否有此任務，再用選單 [7] 明確確認。")
            return "failed"

        task_id = entry.get("task_id")
        video_url = entry.get("video_url")

        if not task_id and not video_url:
            if self.insufficient.is_set() or _stop_event.is_set():
                return "stopped"
            if self.cfg.get("off_peak_only"):
                wait_for_off_peak()
                if _stop_event.is_set():
                    return "stopped"
            log(f"提交生成：{image.name}（{cfg.get('resolution')}／{cfg.get('duration')} 秒／{cfg.get('aspect_ratio')}，Prompt 來源：{item['prompt_source']}）")
            # 先記錄意圖（尚無 Task ID），提交成功後立刻補 Task ID
            self.state.upsert(key, image=image.name, output=output.name,
                              status="submitting", task_id=None,
                              settings={k: cfg.get(k) for k in
                                        ("model", "resolution", "duration",
                                         "generate_audio", "aspect_ratio")})
            try:
                result = self.client.submit(image, strip_directives(item["prompt"]), cfg)
            except InsufficientCredits as exc:
                self.insufficient.set()
                self.state.upsert(key, status="pending", error=str(exc))
                log(f"點數不足，停止新增任務：{exc}")
                return "stopped"
            except Exception as exc:
                # 提交結果不明（可能已扣點）：標記待確認，絕不自動重送
                self.state.upsert(key, status="submit_unknown", error=str(exc))
                log(f"提交異常（結果不明，不自動重送以防重複扣點）：{image.name}：{exc}")
                return "failed"
            task_id = result.get("task_id")
            video_url = result.get("video_url")
            # 立即保存 Task ID（在任何等待之前）
            self.state.upsert(key, status="submitted", task_id=task_id,
                              video_url=video_url, error=None)
            log(f"已提交：{image.name} Task ID={task_id}")
        else:
            log(f"續查既有任務（不重送）：{image.name} Task ID={task_id}")

        # 輪詢（網路中斷只重試查詢；逾時保留 pending，不重送）
        deadline = time.time() + float(self.cfg.get("max_wait_seconds", 3600))
        interval = float(self.cfg.get("poll_interval_seconds", 10))
        backoff = interval
        last_log = 0.0
        while not video_url:
            if _stop_event.is_set():
                self.state.upsert(key, status="submitted", task_id=task_id)
                log(f"安全中止：{image.name} 任務已保存（Task ID={task_id}），下次選 [7] 續查。")
                return "pending"
            if time.time() > deadline:
                self.state.upsert(key, status="submitted", task_id=task_id,
                                  error="等待逾時，保留任務待續查（未重送）")
                log(f"等待逾時：{image.name} 任務保留待續查（未重送、不重複扣點）。")
                return "pending"
            try:
                res = self.client.poll_once(task_id)
                backoff = interval
            except (requests.RequestException, ApiError) as exc:
                log(f"查詢暫時失敗，稍後重試查詢（不重送任務）：{image.name}：{exc}")
                time.sleep(min(backoff, 60))
                backoff = min(backoff * 2, 60)
                continue
            if res["status"] == "completed":
                video_url = res["video_url"]
                self.state.upsert(key, status="submitted", task_id=task_id,
                                  video_url=video_url)
                break
            if time.time() - last_log >= 60:
                last_log = time.time()
                log(f"等待生成中：{image.name}（API 狀態：{res.get('raw_status') or 'pending'}）")
            if res["status"] == "failed":
                self.state.upsert(key, status="failed", task_id=task_id,
                                  error=res.get("error"))
                log(f"生成失敗：{image.name}：{res.get('error')}")
                return "failed"
            time.sleep(interval)

        # 下載（失敗只重試下載，不重送任務）
        last_exc = None
        for attempt in range(1, 6):
            try:
                self.client.download(video_url, output)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                log(f"下載失敗（第 {attempt}/5 次），重試下載（不重送任務）：{image.name}：{exc}")
                time.sleep(min(5 * attempt, 30) if interval >= 1 else interval * attempt)
        if last_exc is not None:
            self.state.upsert(key, status="submitted", task_id=task_id,
                              video_url=video_url, error=f"下載失敗待續傳：{last_exc}")
            log(f"下載多次失敗，任務與下載連結已保存，下次選 [7] 續傳：{image.name}")
            return "pending"

        self.state.upsert(key, status="completed", task_id=task_id,
                          video_url=video_url, error=None)
        log(f"完成：{image.name} → {output.name}")
        return "completed"


def confirm(prompt_text: str) -> bool:
    try:
        ans = input(prompt_text).strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return ans in ("y", "yes", "是", "確定")


def run_batch(client: ApiClient, cfg: dict, state: State, *,
              resume_only: bool = False, assume_yes: bool = False) -> int:
    items = scan_images()
    if not items:
        print("INPUT 資料夾內沒有受支援的圖片（jpg/jpeg/png/webp/bmp）。")
        print(f"請把圖片放入：{INPUT_DIR}")
        return 0

    # 分類：已完成 / 待生成 / 失敗 / 已提交待續查
    pending_items, failed_items, submitted_items, done_count = [], [], [], 0
    for item in items:
        if is_valid_mp4(item["output"]):
            done_count += 1
            continue
        entry = state.get(item_key(item, cfg)) or {}
        status = entry.get("status")
        if status == "failed" or (status in ("submit_unknown", "submitting")
                                  and not entry.get("task_id")):
            failed_items.append(item)
        elif status == "submitted" or entry.get("task_id"):
            submitted_items.append(item)
        else:
            pending_items.append(item)

    allow_failed = False
    if resume_only:
        todo = submitted_items + pending_items
        if failed_items:
            print(f"有 {len(failed_items)} 個先前失敗的任務（不自動重送，避免重複扣點）。")
            if assume_yes:
                print("（--yes 模式仍不自動重送失敗任務。）")
            elif confirm("是否明確確認重送這些失敗任務？這會再次扣點 [y/N]："):
                todo += failed_items
                allow_failed = True
    else:
        todo = submitted_items + pending_items
        if failed_items:
            print(f"注意：{len(failed_items)} 個先前失敗任務本次不自動重送（選單 [7] 可確認重送）。")

    new_submits = [i for i in todo
                   if not (state.get(item_key(i, cfg)) or {}).get("task_id")
                   and not (state.get(item_key(i, cfg)) or {}).get("video_url")]
    print(f"圖片總數：{len(items)}　已完成：{done_count}　待處理：{len(todo)}"
          f"（其中新提交 {len(new_submits)}、續查既有任務 {len(todo) - len(new_submits)}）")
    if not todo:
        print("沒有待處理的任務。")
        return 0

    # 點數與預估（不扣點查詢）
    balance, max_conc = (None, None)
    estimate = None
    try:
        balance, max_conc = client.get_credits()
        estimate = client.estimate_cost(cfg)
    except ApiError as exc:
        print(str(exc))
        return 1
    if balance is not None:
        print(f"目前點數餘額：{balance:g}")
    else:
        print("目前點數餘額：無法取得")
    if estimate is not None and new_submits:
        total = estimate * len(new_submits)
        print(f"預估消耗點數：每支約 {estimate:g}，新提交 {len(new_submits)} 支共約 {total:g}")
        if balance is not None and balance < estimate:
            print("點數不足以生成任何一支新影片，已停止（未提交、未扣點）。續查既有任務不受影響。")
            todo = [i for i in todo if i not in new_submits]
            if not todo:
                return 1
        elif balance is not None and balance < total:
            print("警告：餘額可能不足以完成全部新提交，點數不足時將自動停止新增任務。")
    elif new_submits:
        print("預估消耗點數：未知（無法取得官方報價），請確認後再生成。")

    concurrency = max(1, int(cfg.get("concurrency", 1)))
    if max_conc and concurrency > max_conc:
        print(f"注意：帳號同時任務上限為 {max_conc}，本次同時執行數由 {concurrency} 調降為 {max_conc}。")
        concurrency = max_conc

    if not assume_yes:
        if not confirm(f"確認開始處理 {len(todo)} 支影片？（只確認這一次，之後自動依序完成）[y/N]："):
            print("已取消，未提交任何任務、未扣點。")
            return 0

    acquire_lock()
    runner = BatchRunner(client, cfg, state)
    results: dict[str, int] = {}
    try:
        if concurrency == 1:
            for item in todo:
                if _stop_event.is_set():
                    break
                r = runner.process(item, allow_failed_resubmit=allow_failed)
                results[r] = results.get(r, 0) + 1
                if r == "stopped" and runner.insufficient.is_set():
                    # 點數不足：只續查已提交任務，不再新增
                    remaining = [i for i in todo if i is not item]
                    for rest in remaining:
                        entry = state.get(item_key(rest, cfg)) or {}
                        if entry.get("task_id") or entry.get("video_url"):
                            r2 = runner.process(rest)
                            results[r2] = results.get(r2, 0) + 1
                    break
        else:
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futures = {pool.submit(runner.process, item,
                                       allow_failed_resubmit=allow_failed): item
                           for item in todo}
                for fut in as_completed(futures):
                    try:
                        r = fut.result()
                    except Exception as exc:
                        log(f"處理異常：{futures[fut]['image'].name}：{exc}")
                        r = "failed"
                    results[r] = results.get(r, 0) + 1
    except KeyboardInterrupt:
        _stop_event.set()
        print("\n已安全中止：已提交任務的 Task ID 都已保存，下次選 [7] 繼續未完成任務（不重複扣點）。")
    finally:
        release_lock()

    print("=" * 40)
    print(f"本次結果：完成 {results.get('completed', 0)}、跳過已完成 {results.get('skipped', 0)}、"
          f"失敗 {results.get('failed', 0)}、待續查/續傳 {results.get('pending', 0)}、"
          f"停止新增 {results.get('stopped', 0)}")
    print(f"影片輸出資料夾：{OUTPUT_DIR}")
    if results.get("failed"):
        print(f"失敗清單：{FAILED_PATH}")
    return 0


# ---------------------------------------------------------------------------
# 設定選單
# ---------------------------------------------------------------------------

def enum_options(profile: dict, names, defaults):
    props = profile.get("generate_properties") or {}
    for n in names:
        enum = (props.get(n) or {}).get("enum")
        if enum:
            return list(enum)
    return list(defaults)


def choose_number(title: str, options, current):
    print(f"\n{title}（目前：{current}）")
    opts = list(options)
    if current not in opts:
        opts.insert(0, current)
    for i, o in enumerate(opts, 1):
        mark = " ← 目前" if o == current else ""
        print(f"  [{i}] {o}{mark}")
    print("  [0] 不修改")
    try:
        raw = input("請輸入數字：").strip()
    except (EOFError, KeyboardInterrupt):
        return current
    if raw.isdigit() and 1 <= int(raw) <= len(opts):
        return opts[int(raw) - 1]
    return current


def settings_menu(client: ApiClient, cfg: dict) -> dict:
    while True:
        print("\n===== 修改影片生成設定 =====")
        print(f"[1] 影片生成模型：{cfg['model']}")
        print(f"[2] 解析度：{cfg['resolution']}")
        print(f"[3] 影片秒數：{cfg['duration']}")
        print(f"[4] 是否生成音訊：{'是' if cfg['generate_audio'] else '否'}")
        print(f"[5] 畫面比例：{cfg['aspect_ratio']}")
        print(f"[6] 同時執行任務數量：{cfg['concurrency']}")
        print(f"[7] 只在離峰半價時段提交（台灣 03:00–09:00）：{'是' if cfg.get('off_peak_only') else '否'}")
        print(f"[8] 本批預算上限點數（0=不限）：{cfg.get('budget_limit', 0)}")
        print("[0] 返回（自動儲存）")
        try:
            choice = input("請輸入數字：").strip()
        except (EOFError, KeyboardInterrupt):
            break
        p = client.profile
        if choice == "1":
            cfg["model"] = choose_number(
                "影片生成模型",
                enum_options(p, ("model", "model_name", "version"), ["auto"]),
                cfg["model"])
        elif choice == "2":
            cfg["resolution"] = choose_number(
                "解析度",
                enum_options(p, ("resolution", "quality", "size"),
                             ["768p", "1080p", "2k", "720p", "480p"]),
                cfg["resolution"])
        elif choice == "3":
            val = choose_number(
                "影片秒數",
                enum_options(p, ("duration", "duration_seconds", "seconds"), [5, 10]),
                cfg["duration"])
            try:
                cfg["duration"] = int(val)
            except (TypeError, ValueError):
                cfg["duration"] = val
        elif choice == "4":
            val = choose_number("是否生成音訊", ["否", "是"],
                                "是" if cfg["generate_audio"] else "否")
            cfg["generate_audio"] = (val == "是")
        elif choice == "5":
            cfg["aspect_ratio"] = choose_number(
                "畫面比例",
                enum_options(p, ("aspect_ratio", "ratio", "aspect"),
                             ["auto", "16:9", "9:16", "1:1", "4:3", "3:4"]),
                cfg["aspect_ratio"])
        elif choice == "6":
            val = choose_number("同時執行任務數量（預設 1，逐張生成最安全）",
                                [1, 2, 3, 4, 5], cfg["concurrency"])
            cfg["concurrency"] = int(val)
        elif choice == "7":
            val = choose_number("只在離峰半價時段提交", ["否", "是"],
                                "是" if cfg.get("off_peak_only") else "否")
            cfg["off_peak_only"] = (val == "是")
        elif choice == "8":
            try:
                raw = input("預算上限點數（0=不限）：").strip()
                cfg["budget_limit"] = max(0, int(raw)) if raw else cfg.get("budget_limit", 0)
            except (EOFError, KeyboardInterrupt, ValueError):
                pass
        elif choice == "0":
            break
        else:
            print("請輸入 0–8。")
            continue
        save_config(cfg)
        print("設定已儲存至 config.json，下次執行自動沿用。")
    save_config(cfg)
    return cfg


def open_folder(path: Path) -> None:
    ensure_dirs()
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
        print(f"已開啟：{path}")
    except Exception:
        print(f"請手動開啟資料夾：{path}")


def edit_prompt() -> None:
    if not PROMPT_PATH.exists():
        PROMPT_PATH.write_text(DEFAULT_PROMPT + "\n", encoding="utf-8")
    print(f"共用 Prompt 檔案：{PROMPT_PATH}")
    print("提示：單張專屬 Prompt 請在 INPUT 放同名 .txt（例如 001.txt 對應 001.png），優先於共用 Prompt。")
    try:
        if os.name == "nt":
            subprocess.Popen(["notepad.exe", str(PROMPT_PATH)])
        elif os.environ.get("EDITOR"):
            subprocess.call([os.environ["EDITOR"], str(PROMPT_PATH)])
        else:
            print("請用文字編輯器開啟上述檔案修改，存檔後下次生成自動生效。")
    except Exception:
        print("請手動開啟上述檔案修改。")


# ---------------------------------------------------------------------------
# 主選單 / 設定流程
# ---------------------------------------------------------------------------

def require_client(cfg: dict) -> ApiClient | None:
    key = load_api_key()
    if not key:
        print("尚未設定 API Key，請先執行 SETUP.bat（首次設定）或 SETTINGS.bat。")
        return None
    client = ApiClient(cfg, key)
    client.ensure_profile()
    return client


def setup_flow(cfg: dict, force_new_key: bool = False) -> int:
    ensure_dirs()
    key = None if force_new_key else load_api_key()
    if not key:
        print("請輸入你的 AutoIP API Key（輸入時不會顯示，僅儲存在本機 .env）：")
        try:
            key = getpass.getpass("API Key：").strip()
        except (EOFError, KeyboardInterrupt):
            print("已取消。")
            return 1
        if not key:
            print("未輸入 API Key，已取消。")
            return 1
        save_api_key(key)
        print("API Key 已儲存在本機 .env（不會寫入日誌或交付檔案）。")
    client = ApiClient(cfg, key)
    print("正在以你的金鑰讀取官方 OpenAPI 並探索端點（不扣點）…")
    client.refresh_profile()
    print("正在執行認證測試與點數餘額查詢（不扣點）…")
    try:
        balance, max_conc = client.get_credits()
    except ApiError as exc:
        print(f"認證測試失敗：{exc}")
        return 1
    if balance is None:
        print("認證可能成功，但無法解析點數餘額（端點回應格式與預期不同）。")
        print("工具仍可使用；生成前會標示預估點數未知並請你確認。")
    else:
        print(f"認證成功。目前點數餘額：{balance:g}"
              + (f"，同時任務上限：{max_conc}" if max_conc else ""))
    estimate = client.estimate_cost(cfg)
    if estimate is not None:
        print(f"目前設定（{cfg['resolution']}／{cfg['duration']} 秒）每支預估約 {estimate:g} 點。")
    else:
        print("目前無法取得官方報價，生成前將標示預估點數未知。")
    print("設定完成。把圖片放入 INPUT 資料夾，雙擊 START.bat 即可批次生成。")
    return 0


def main_menu(cfg: dict) -> int:
    client = require_client(cfg)
    if client is None:
        return 1
    state = State()
    while True:
        items = scan_images()
        done = sum(1 for i in items if is_valid_mp4(i["output"]))
        balance, _mc = (None, None)
        estimate = None
        try:
            balance, _mc = client.get_credits()
            estimate = client.estimate_cost(cfg)
        except ApiError as exc:
            print(str(exc))
        pending_new = len(items) - done
        print("\n====================================")
        print(f" AUTOIP BATCH VIDEO STUDIO {VERSION}")
        print("====================================")
        print(f"目前點數餘額：{('%g' % balance) if balance is not None else '無法取得'}")
        print(f"圖片總數：{len(items)}")
        print(f"已完成影片：{done}")
        print(f"待生成影片：{pending_new}")
        print(f"目前模型：{cfg['model']}")
        print(f"目前解析度：{cfg['resolution']}")
        print(f"目前影片秒數：{cfg['duration']}")
        if estimate is not None:
            print(f"預估消耗點數：每支約 {estimate:g}，待生成共約 {estimate * pending_new:g}")
        else:
            print("預估消耗點數：未知（無法取得官方報價）")
        print("\n[1] 開始批次生成")
        print("[2] 修改影片生成設定")
        print("[3] 修改共用 Prompt")
        print("[4] 開啟圖片資料夾")
        print("[5] 開啟影片資料夾")
        print("[6] 查詢點數餘額")
        print("[7] 繼續未完成任務")
        print("[0] 離開")
        try:
            choice = input("請輸入數字：").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n再見。")
            return 0
        try:
            if choice == "1":
                run_batch(client, cfg, state)
            elif choice == "2":
                cfg = settings_menu(client, cfg)
            elif choice == "3":
                edit_prompt()
            elif choice == "4":
                open_folder(INPUT_DIR)
            elif choice == "5":
                open_folder(OUTPUT_DIR)
            elif choice == "6":
                bal, mc = client.get_credits()
                print(f"目前點數餘額：{('%g' % bal) if bal is not None else '無法取得'}"
                      + (f"，同時任務上限：{mc}" if mc else ""))
            elif choice == "7":
                run_batch(client, cfg, state, resume_only=True)
            elif choice == "0":
                print("再見。")
                return 0
            else:
                print("請輸入 0–7。")
        except AlreadyRunning as exc:
            print(str(exc))
        except KeyboardInterrupt:
            _stop_event.set()
            print("\n已安全中止，已提交任務可由選單 [7] 續查。")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=f"AutoIP Batch Video Studio {VERSION}")
    parser.add_argument("--setup", action="store_true", help="首次設定：輸入 Key、探索 API、認證測試")
    parser.add_argument("--setup-key", action="store_true", help="更換 API Key 並重新測試")
    parser.add_argument("--settings", action="store_true", help="修改生成設定（可更換 Key）")
    parser.add_argument("--menu", action="store_true", help="主選單（預設）")
    parser.add_argument("--balance", action="store_true", help="查詢點數餘額（不扣點）")
    parser.add_argument("--run", action="store_true", help="直接開始批次生成")
    parser.add_argument("--resume", action="store_true", help="繼續未完成任務")
    parser.add_argument("--yes", action="store_true", help="跳過開始前確認（自動化用途）")
    parser.add_argument("--discover", action="store_true", help="重新探索官方 OpenAPI 端點")
    args = parser.parse_args(argv)

    ensure_dirs()
    if not PROMPT_PATH.exists():
        PROMPT_PATH.write_text(DEFAULT_PROMPT + "\n", encoding="utf-8")
    if not CONFIG_PATH.exists():
        save_config(load_config())
    cfg = load_config()

    def _sigint(_sig, _frame):
        _stop_event.set()
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _sigint)

    try:
        if args.setup:
            return setup_flow(cfg)
        if args.setup_key:
            return setup_flow(cfg, force_new_key=True)
        if args.settings:
            print("===== SETTINGS =====")
            print("[1] 更換 API Key")
            print("[2] 修改影片生成設定")
            print("[0] 離開")
            choice = input("請輸入數字：").strip()
            if choice == "1":
                return setup_flow(cfg, force_new_key=True)
            if choice == "2":
                client = require_client(cfg)
                if client is None:
                    return 1
                settings_menu(client, cfg)
                return 0
            return 0
        if args.discover:
            client = require_client(cfg)
            if client is None:
                return 1
            client.refresh_profile()
            return 0
        if args.balance:
            client = require_client(cfg)
            if client is None:
                return 1
            bal, mc = client.get_credits()
            print(f"目前點數餘額：{('%g' % bal) if bal is not None else '無法取得'}"
                  + (f"，同時任務上限：{mc}" if mc else ""))
            return 0
        if args.run or args.resume:
            client = require_client(cfg)
            if client is None:
                return 1
            return run_batch(client, cfg, State(),
                             resume_only=args.resume, assume_yes=args.yes)
        return main_menu(cfg)
    except AlreadyRunning as exc:
        print(str(exc))
        return 1
    except KeyboardInterrupt:
        print("\n已安全中止，已提交任務的 Task ID 已保存，下次選 [7] 繼續（不重複扣點）。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
