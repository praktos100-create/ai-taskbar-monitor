from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
_CACHE: dict[str, Any] | None = None
_CACHE_AT = 0.0
REFRESH_SECONDS = 15
ERROR_RETRY_SECONDS = 30
RPC_TIMEOUT_SECONDS = 12.0

_SAFE_ENV_KEYS = frozenset({
    "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATH", "PATHEXT",
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "PUBLIC",
    "OS", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS",
    "USERNAME", "USERDOMAIN", "COMPUTERNAME",
    "LANG", "LC_ALL", "LC_CTYPE", "PYTHONUTF8", "PYTHONIOENCODING",
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS", "CODEX_HOME",
})


def _child_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.upper() in _SAFE_ENV_KEYS}


def find_codex() -> str | None:
    for env_key in ("CODEX_EXE", "EDITMAKER_CODEX_EXE"):
        override = os.environ.get(env_key, "").strip()
        if override and Path(override).is_file():
            return override

    candidates = ["codex.exe", "codex.cmd", "codex"] if os.name == "nt" else ["codex"]
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found

    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            base = Path(local_app) / "OpenAI" / "Codex"
            for pat in ("bin/*/codex.exe", "codex.exe"):
                matches = sorted(base.glob(pat), reverse=True)
                for m in matches:
                    if m.is_file():
                        return str(m)

        app_data = os.environ.get("APPDATA", "").strip()
        if app_data:
            npm_dir = Path(app_data) / "npm"
            for p in (npm_dir / "codex.cmd",):
                if p.is_file():
                    return str(p)
            openai_dir = npm_dir / "node_modules" / "@openai"
            if openai_dir.is_dir():
                for m in sorted(openai_dir.rglob("codex.exe"), reverse=True):
                    if m.is_file():
                        return str(m)

        ext_root = Path.home() / ".vscode" / "extensions"
        if ext_root.is_dir():
            for m in sorted(ext_root.glob("openai.chatgpt-*/bin/*/codex.exe"), reverse=True):
                if m.is_file():
                    return str(m)
    return None


def _parse_reset_ts(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        ts = float(value)
        ts = ts / 1000.0 if ts > 1e12 else ts
        return ts if ts > 0 else None
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            return None
    return None


def parse_rate_limits_result(
    result: Any, now_ts: float | None = None
) -> tuple[dict[str, float], dict[str, float], dict[str, str]]:
    now = now_ts if now_ts is not None else time.time()
    metrics: dict[str, float] = {}
    resets: dict[str, float] = {}
    labels: dict[str, str] = {}

    if not isinstance(result, dict):
        return metrics, resets, labels

    limit_obj = None
    by_id = result.get("rateLimitsByLimitId")
    if isinstance(by_id, dict) and by_id:
        if isinstance(by_id.get("codex"), dict):
            limit_obj = by_id["codex"]
        else:
            for val in by_id.values():
                if isinstance(val, dict):
                    limit_obj = val
                    break
    if not isinstance(limit_obj, dict):
        rl = result.get("rateLimits")
        if isinstance(rl, dict):
            limit_obj = rl
    if not isinstance(limit_obj, dict):
        return metrics, resets, labels

    for slot_name in ("primary", "secondary"):
        bucket = limit_obj.get(slot_name)
        if not isinstance(bucket, dict):
            continue
        used_raw = bucket.get("usedPercent")
        if used_raw is None:
            used_raw = bucket.get("used_percent")
        if isinstance(used_raw, bool) or not isinstance(used_raw, (int, float)) or not math.isfinite(used_raw):
            continue
        pct = max(0.0, min(100.0, float(used_raw)))

        win_raw = bucket.get("windowDurationMins")
        if win_raw is None:
            win_raw = bucket.get("window_minutes")
        try:
            win_min = max(0, int(win_raw or 0))
        except (TypeError, ValueError):
            win_min = 0

        r_ts = _parse_reset_ts(bucket.get("resetsAt") if bucket.get("resetsAt") is not None else bucket.get("resets_at"))
        if r_ts is not None and r_ts <= now:
            pct = 0.0

        slot_key = "7d" if (win_min >= 1440 or (win_min == 0 and slot_name == "secondary")) else "5h"
        metrics[slot_key] = pct
        if r_ts is not None:
            resets[slot_key] = r_ts
        if slot_key == "5h":
            if win_min >= 60 and win_min % 60 == 0:
                labels["5h"] = f"{win_min // 60}h 한도"
            elif win_min > 0:
                labels["5h"] = f"{win_min}m 한도"
            else:
                labels["5h"] = "5h 한도"
        else:
            labels["7d"] = "주간 한도"

    return metrics, resets, labels


def _read_json_response(proc: subprocess.Popen[str], target_id: int, deadline: float) -> dict[str, Any]:
    assert proc.stdout is not None
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                raise RuntimeError("Codex app-server exited")
            continue
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict) and msg.get("id") == target_id:
            if "error" in msg and msg["error"] is not None:
                raise RuntimeError("Codex RPC error")
            res = msg.get("result")
            if isinstance(res, dict):
                return res
            raise RuntimeError("Invalid Codex RPC result")
    raise TimeoutError("Codex RPC timeout")


def _query_codex_rpc(exe: str) -> dict[str, Any]:
    cmd = [exe, "app-server", "--listen", "stdio://"]
    if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        cmd = ["cmd", "/c", *cmd]

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    with tempfile.TemporaryDirectory(prefix="codex_usage_") as work:
        proc = subprocess.Popen(
            cmd,
            cwd=work,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
            env=_child_env(),
        )
        try:
            assert proc.stdin is not None
            deadline = time.monotonic() + RPC_TIMEOUT_SECONDS
            proc.stdin.write(
                json.dumps({
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {
                            "name": "ai_taskbar_monitor",
                            "title": "AI Taskbar Monitor",
                            "version": "1.0",
                        }
                    },
                }) + "\n"
            )
            proc.stdin.flush()
            _read_json_response(proc, 1, deadline)

            proc.stdin.write(json.dumps({"method": "initialized", "params": {}}) + "\n")
            proc.stdin.write(json.dumps({"id": 2, "method": "account/rateLimits/read"}) + "\n")
            proc.stdin.flush()
            return _read_json_response(proc, 2, deadline)
        finally:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()


def reset_cache() -> None:
    global _CACHE, _CACHE_AT
    with _LOCK:
        _CACHE = None
        _CACHE_AT = 0.0


def snapshot(force: bool = False) -> dict[str, Any]:
    global _CACHE, _CACHE_AT
    with _LOCK:
        if not force and _CACHE is not None:
            ttl = REFRESH_SECONDS if _CACHE.get("available") else ERROR_RETRY_SECONDS
            if time.monotonic() - _CACHE_AT < ttl:
                return deepcopy(_CACHE)

        try:
            exe = find_codex()
            if not exe:
                raise RuntimeError("codex not found")
            result = _query_codex_rpc(exe)
            metrics, resets, labels = parse_rate_limits_result(result)
            if not metrics:
                raise ValueError("empty rate limits")
            value: dict[str, Any] = {
                "engine": "codex",
                "metrics": metrics,
                "resets": resets,
                "labels": labels,
                "available": True,
                "stale": False,
                "checkedAt": datetime.now(timezone.utc).isoformat(),
            }
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError, TimeoutError, subprocess.SubprocessError):
            if _CACHE and _CACHE.get("available"):
                value = {**_CACHE, "stale": True}
            else:
                value = {
                    "engine": "codex",
                    "metrics": {},
                    "resets": {},
                    "labels": {},
                    "available": False,
                    "stale": True,
                }
        _CACHE, _CACHE_AT = value, time.monotonic()
        return deepcopy(value)
