#!/usr/bin/env python3
"""Colab Pro Multi-Account & Multi-GPU Real-Time Dashboard — White Liquid Glass v5.6.

Features:
  - Dynamic 1–5 Colab Pro accounts management (OAuth2 / ADC, add/edit/enable/remove)
  - Concurrent Multi-GPU Auto-Requester (run multiple independent GPU request tasks simultaneously)
  - Idle GPU Auto-Stop Guard (default 30 min): auto-releases idle GPUs after pre-stop live verification
  - One-click per-GPU & Release-All manual GPU release controls on both Live & Request views
  - Windows Desktop Notification + concise 3x Chinese TTS voice broadcast (no session name)
    for both GPU acquired and GPU released events
  - Zero-freeze local 127.0.0.1 HTTP architecture + responsive narrow-window layout
"""

from __future__ import annotations

import base64
import collections
import concurrent.futures
import csv
import ctypes
import hashlib
import http.server
import json
import os
import queue
import random
import re
import shutil
import socket
import shutil
import socketserver
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import webview

APP_TITLE = "Colab Pro 算力监控看板"
APP_VERSION = "5.6"
WINDOW_TITLE = f"{APP_TITLE} · {APP_VERSION}"
GITHUB_REPO = "qiyue9400/colab-monitor-dashboard"
GITHUB_RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases"
GITHUB_LATEST_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_LATEST_WEB_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"
ALLOWED_UPDATE_HOSTS = ("github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com")
MUTEX_NAME = "Local\\ColabProMonitorDashboard_SingleInstance_v2"
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
RELEASE_CONFIRM_MISSES = 2
FAST_RECHECK_SEC = 4.0
DEFAULT_AUTO_STOP_IDLE_MINUTES = 30
AUTO_STOP_WARN_BEFORE_SEC = 180.0
AUTO_STOP_GPU_BUSY_PCT = 5.0
AUTO_STOP_CPU_BUSY_PCT = 25.0
AUTO_STOP_BG_PROBE_SEC = 60.0
ACCELERATOR_SPECS: dict[str, dict] = {
    "H100": {"kind": "gpu", "label": "H100", "vram": "80G", "high_mem": "optional", "voice": "H100 显卡"},
    "G4":   {"kind": "gpu", "label": "PRO 6000", "vram": "96G", "high_mem": "optional", "voice": "PRO 6000 显卡"},
    "A100": {"kind": "gpu", "label": "A100", "vram": "40G", "high_mem": "yes", "voice": "A100 显卡"},
    "L4":   {"kind": "gpu", "label": "L4", "vram": "24G", "high_mem": "no", "voice": "L4 显卡"},
    "T4":   {"kind": "gpu", "label": "T4", "vram": "16G", "high_mem": "yes", "voice": "T4 显卡"},
    "V6E1": {"kind": "tpu", "label": "TPU v6e", "vram": "32G", "high_mem": "no", "voice": "TPU v6e"},
    "V5E1": {"kind": "tpu", "label": "TPU v5e", "vram": "16G", "high_mem": "no", "voice": "TPU v5e"},
}
SUPPORTED_GPUS = tuple(ACCELERATOR_SPECS.keys())
MAX_ACCOUNTS = 5
PREFERRED_PORT = 17865


_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


def _mask_email_in_text(text: str) -> str:
    """Mask email digits/middle chars for compact privacy-safe display on dashboard cards."""
    def _sub(m: re.Match) -> str:
        local, dom = m.group(1), m.group(2)
        short_dom = re.sub(r"\.(com|cn|net|org|edu)$", "", dom, flags=re.I)
        prefix = local[:3] if len(local) > 3 else local[:1]
        return f"{prefix}***@{short_dom}"
    return _EMAIL_RE.sub(_sub, str(text or ""))


def _accel_label(code: str, high_mem: bool = False) -> str:
    key = str(code or "").strip().upper()
    spec = ACCELERATOR_SPECS.get(key)
    base = spec["label"] if spec else (str(code or "GPU").strip() or "GPU")
    if high_mem and spec and spec.get("high_mem") != "no":
        return f"{base} 高内存"
    return base


def _accel_voice(code: str, high_mem: bool = False) -> str:
    key = str(code or "").strip().upper()
    spec = ACCELERATOR_SPECS.get(key)
    base = spec["voice"] if spec else f"{code or 'GPU'} 显卡"
    if high_mem and spec and spec.get("high_mem") != "no":
        return f"高内存 {base}"
    return base

REMOTE_TELEMETRY_SCRIPT = r"""
import glob, json, os, shutil, subprocess, time

def _read_cpu_pct():
    def _snap():
        with open("/proc/stat", "r") as f:
            parts = [int(x) for x in f.readline().split()[1:9]]
        idle = parts[3] + parts[4]
        total = sum(parts)
        return idle, total
    try:
        i1, t1 = _snap()
        time.sleep(0.2)
        i2, t2 = _snap()
        dt = max(t2 - t1, 1)
        return round(100.0 * (1.0 - (i2 - i1) / dt), 1)
    except Exception:
        return None

def _read_mem():
    info = {}
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                k, v = line.split(":", 1)
                info[k.strip()] = int(v.strip().split()[0])
        total_gb = info.get("MemTotal", 0) / (1024 * 1024)
        avail_gb = info.get("MemAvailable", info.get("MemFree", 0)) / (1024 * 1024)
        used_gb = max(total_gb - avail_gb, 0.0)
        return {"used_gb": round(used_gb, 2), "total_gb": round(total_gb, 2)}
    except Exception:
        return {"used_gb": 0.0, "total_gb": 0.0}

def _read_gpu():
    fields = [
        "name", "driver_version", "memory.used", "memory.total",
        "utilization.gpu", "utilization.memory", "power.draw", "power.limit",
        "temperature.gpu", "clocks.current.graphics", "clocks.current.memory",
        "pstate", "fan.speed"
    ]
    try:
        out = subprocess.check_output(
            ["nvidia-smi", f"--query-gpu={','.join(fields)}", "--format=csv,noheader,nounits"],
            stderr=subprocess.DEVNULL, text=True, timeout=6
        ).strip()
        if not out:
            return None
        row = [x.strip() for x in out.splitlines()[0].split(",")]
        def _f(v):
            try:
                return float(v)
            except Exception:
                return None
        return {
            "name": row[0],
            "driver": row[1],
            "mem_used_mib": _f(row[2]),
            "mem_total_mib": _f(row[3]),
            "util_gpu": _f(row[4]),
            "util_mem": _f(row[5]),
            "power_draw_w": _f(row[6]),
            "power_limit_w": _f(row[7]),
            "temp_c": _f(row[8]),
            "clock_gpu_mhz": _f(row[9]),
            "clock_mem_mhz": _f(row[10]),
            "pstate": row[11] if len(row) > 11 else "",
            "fan_pct": _f(row[12]) if len(row) > 12 else None,
        }
    except Exception as e:
        return {"error": str(e)}

def _read_progress():
    default_path = "/content/task_progress.json"
    chosen = ""
    if os.path.isfile(default_path):
        chosen = default_path
    else:
        cands = [
            p for p in glob.glob("/content/*/task_progress.json") + glob.glob("/content/*/*/task_progress.json")
            if os.path.isfile(p)
        ]
        if cands:
            cands.sort(key=lambda p: os.path.getmtime(p), reverse=True)
            chosen = cands[0]

    if not chosen:
        return {"found": False, "path": default_path}

    try:
        st = os.stat(chosen)
        mtime_str = time.strftime("%H:%M:%S", time.localtime(st.st_mtime))
    except Exception:
        mtime_str = ""

    try:
        with open(chosen, "r", encoding="utf-8", errors="replace") as f:
            raw = json.load(f)
    except Exception as e:
        return {"found": True, "path": chosen, "file_mtime": mtime_str, "error": f"进度文件读取/解析失败: {e}"}

    if not isinstance(raw, dict):
        return {"found": True, "path": chosen, "file_mtime": mtime_str, "error": "进度文件根对象必须是 JSON dict"}

    def _to_int(v):
        if v is None or v == "":
            return None
        try:
            return int(float(v))
        except Exception:
            return None

    running = []
    raw_run = raw.get("running")
    if isinstance(raw_run, dict):
        raw_run = [raw_run]
    elif isinstance(raw_run, list):
        pass
    elif raw.get("current_task") or raw.get("task_name"):
        raw_run = [{
            "name": raw.get("current_task") or raw.get("task_name"),
            "epoch": raw.get("epoch") if raw.get("epoch") is not None else raw.get("current_epoch"),
            "total_epochs": raw.get("total_epochs") if raw.get("total_epochs") is not None else raw.get("epochs"),
            "metric": raw.get("metric") or "",
            "note": raw.get("note") or "",
        }]
    else:
        raw_run = []

    for it in raw_run[:20]:
        if isinstance(it, str):
            running.append({"name": it[:120], "epoch": None, "total_epochs": None, "metric": "", "note": ""})
        elif isinstance(it, dict):
            nm = str(it.get("name") or it.get("task") or it.get("task_name") or "未命名任务")[:120]
            ep = _to_int(it.get("epoch") if it.get("epoch") is not None else it.get("current_epoch"))
            tot_ep = _to_int(it.get("total_epochs") if it.get("total_epochs") is not None else it.get("epochs"))
            metric = str(it.get("metric") or it.get("metrics") or "")[:120]
            note = str(it.get("note") or it.get("status") or "")[:120]
            running.append({"name": nm, "epoch": ep, "total_epochs": tot_ep, "metric": metric, "note": note})

    completed = []
    raw_done = raw.get("completed")
    if raw_done is None:
        raw_done = raw.get("completed_list") if raw.get("completed_list") is not None else raw.get("done")
    if isinstance(raw_done, list):
        for it in raw_done[:100]:
            if isinstance(it, str):
                completed.append({"name": it[:120], "metric": "", "finished_at": ""})
            elif isinstance(it, dict):
                nm = str(it.get("name") or it.get("task") or it.get("task_name") or "已完成任务")[:120]
                metric = str(it.get("metric") or it.get("metrics") or "")[:120]
                fin = str(it.get("finished_at") or it.get("time") or "")[:32]
                completed.append({"name": nm, "metric": metric, "finished_at": fin})

    comp_cnt = _to_int(raw.get("completed_tasks"))
    if comp_cnt is None:
        comp_cnt = len(completed)
    tot_cnt = _to_int(raw.get("total_tasks"))
    if tot_cnt is None:
        tot_cnt = max(comp_cnt + len(running), comp_cnt)

    return {
        "found": True,
        "path": chosen,
        "suite_name": str(raw.get("suite_name") or raw.get("title") or raw.get("experiment") or "")[:100],
        "total_tasks": max(0, tot_cnt),
        "completed_tasks": max(0, comp_cnt),
        "running": running,
        "completed": completed,
        "updated_at": str(raw.get("updated_at") or "")[:32],
        "file_mtime": mtime_str,
    }

def _read_activity_signals(chosen_log, progress_info, log_candidates, recent_files):
    latest_log_mtime = None
    for fp in ([chosen_log] if chosen_log else []) + list(log_candidates or []):
        if fp and os.path.isfile(fp):
            try:
                mt = float(os.stat(fp).st_mtime)
                if latest_log_mtime is None or mt > latest_log_mtime:
                    latest_log_mtime = mt
            except Exception:
                pass

    latest_artifact_mtime = None
    if recent_files:
        try:
            latest_artifact_mtime = float(recent_files[0][0])
        except Exception:
            latest_artifact_mtime = None

    progress_mtime = None
    p_path = (progress_info or {}).get("path") if isinstance(progress_info, dict) else ""
    if p_path and (progress_info or {}).get("found") and os.path.isfile(p_path):
        try:
            progress_mtime = float(os.stat(p_path).st_mtime)
        except Exception:
            progress_mtime = None

    gpu_procs = None
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader,nounits"],
            stderr=subprocess.DEVNULL, text=True, timeout=5
        ).strip()
        gpu_procs = len([ln for ln in out.splitlines() if ln.strip()]) if out else 0
    except Exception:
        gpu_procs = None

    return {
        "latest_log_mtime": latest_log_mtime,
        "latest_artifact_mtime": latest_artifact_mtime,
        "progress_mtime": progress_mtime,
        "progress_running": bool((progress_info or {}).get("running")),
        "gpu_procs": gpu_procs,
    }


def _read_logs(requested_log):
    skip_dirs = {
        ".git", ".config", ".cache", ".ipynb_checkpoints", "__pycache__",
        "node_modules", "sample_data", "data", "datasets", "dataset",
        "weights", "checkpoints", "venv", ".venv", "drive",
    }
    artifact_dir_hints = ("/outputs/", "/results/", "/zips/", "/exports/", "/artifacts/")
    noise_names = {"manifest.json", "package.json", "package-lock.json", "tsconfig.json"}

    log_hits = []
    recent_files = []
    visited_dirs = 0
    base_dir = "/content"

    if os.path.isdir(base_dir):
        for root, dirs, files in os.walk(base_dir):
            visited_dirs += 1
            rel_root = os.path.relpath(root, base_dir)
            depth = 0 if rel_root == "." else rel_root.count(os.sep) + 1
            if depth >= 6 or visited_dirs > 400:
                dirs[:] = []
            else:
                dirs[:] = [
                    d for d in dirs
                    if not d.startswith(".") and d.lower() not in skip_dirs
                ]
            norm_root = root.replace("\\", "/") + "/"
            in_artifact_dir = any(h in norm_root for h in artifact_dir_hints)
            for fn in files:
                if fn.startswith(".") or fn.endswith(".flag"):
                    continue
                low = fn.lower()
                fp = os.path.join(root, fn)
                if low.endswith((".log", ".out")) or low == "nohup.out":
                    try:
                        st = os.stat(fp)
                        log_hits.append((st.st_mtime, fp))
                    except Exception:
                        pass
                elif low.endswith((".zip", ".tar", ".tar.gz", ".tgz")):
                    try:
                        st = os.stat(fp)
                        recent_files.append((st.st_mtime, os.path.relpath(fp, base_dir), round(st.st_size / 1024.0, 1)))
                    except Exception:
                        pass
                elif (in_artifact_dir or depth == 0) and low.endswith((".csv", ".json", ".jsonl")) and low not in noise_names and not low.endswith("_cache.json"):
                    try:
                        st = os.stat(fp)
                        recent_files.append((st.st_mtime, os.path.relpath(fp, base_dir), round(st.st_size / 1024.0, 1)))
                    except Exception:
                        pass

    for fp in glob.glob("/tmp/*.log") + glob.glob("/tmp/*.out"):
        if os.path.isfile(fp):
            try:
                st = os.stat(fp)
                if st.st_size > 0:
                    log_hits.append((st.st_mtime, fp))
            except Exception:
                pass

    log_hits.sort(reverse=True)
    candidates = [p for _, p in log_hits[:15]]
    recent_files.sort(reverse=True)
    zips = [
        {
            "name": rel,
            "size_kb": sz,
            "mtime": time.strftime("%H:%M:%S", time.localtime(mt)),
        }
        for mt, rel, sz in recent_files[:10]
    ]

    req = (requested_log or "").strip()
    if req and req.lower() != "auto" and os.path.isfile(req):
        chosen = req
    else:
        chosen = candidates[0] if candidates else ""

    tail_lines = []
    if chosen and os.path.isfile(chosen):
        try:
            with open(chosen, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(size - 24576, 0), os.SEEK_SET)
                data = f.read().decode("utf-8", errors="replace")
            tail_lines = data.splitlines()[-55:]
        except Exception as e:
            tail_lines = [f"[读取日志失败: {e}]"]
    elif zips:
        tail_lines = [
            "[未检测到 .log / .out 训练日志文件]",
            "提示：若当前训练输出走管道/内核未落盘，建议下次启动时用无缓冲方式重定向到 /content/<任务名>.log",
            "",
            "最近产出的结果文件（按时间倒序）：",
        ] + [f"  {z['mtime']}  {z['name']}  ({z['size_kb']} KB)" for z in zips[:8]]

    return {
        "candidates": ["auto"] + candidates,
        "chosen": chosen,
        "tail": tail_lines,
        "zips": zips,
        "_log_candidates": candidates,
        "_recent_files": recent_files,
    }

disk = shutil.disk_usage("/content")
try:
    with open("/proc/uptime", "r") as f:
        uptime_s = float(f.read().split()[0])
except Exception:
    uptime_s = 0.0
try:
    load1, load5, load15 = os.getloadavg()
except Exception:
    load1 = load5 = load15 = 0.0

_progress_info = _read_progress()
_logs_raw = _read_logs(__LOG_PATH__)
_activity_info = _read_activity_signals(
    _logs_raw.get("chosen", ""),
    _progress_info,
    _logs_raw.pop("_log_candidates", []),
    _logs_raw.pop("_recent_files", []),
)

payload = {
    "ts": time.time(),
    "gpu": _read_gpu(),
    "host": {
        "cpu_pct": _read_cpu_pct(),
        "cpu_count": os.cpu_count() or 0,
        "mem": _read_mem(),
        "disk_used_gb": round(disk.used / (1024 ** 3), 2),
        "disk_total_gb": round(disk.total / (1024 ** 3), 2),
        "disk_free_gb": round(disk.free / (1024 ** 3), 2),
        "loadavg": [round(load1, 2), round(load5, 2), round(load15, 2)],
        "uptime_sec": int(uptime_s),
    },
    "progress": _progress_info,
    "logs": _logs_raw,
    "activity": _activity_info,
}
print("__TELEMETRY_JSON__" + json.dumps(payload, ensure_ascii=False), flush=True)
"""

WIN_ALERT_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$title = $env:COLAB_ALERT_TITLE
$body = $env:COLAB_ALERT_BODY
$voice = $env:COLAB_ALERT_VOICE
$doNotify = ($env:COLAB_ALERT_NOTIFY -eq '1')
$doVoice = ($env:COLAB_ALERT_VOICE_ON -eq '1')

$ni = $null
if ($doNotify) {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    $ni = New-Object System.Windows.Forms.NotifyIcon
    $ni.Icon = [System.Drawing.SystemIcons]::Information
    $ni.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Info
    $ni.BalloonTipTitle = $title
    $ni.BalloonTipText = $body
    $ni.Visible = $true
    $ni.ShowBalloonTip(8000)
}

if ($doVoice -and $voice) {
    [System.Media.SystemSounds]::Asterisk.Play()
    Start-Sleep -Milliseconds 180
    Add-Type -AssemblyName System.Speech
    $synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
    $zhVoice = $synth.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name -like 'zh*' } | Select-Object -First 1
    if ($zhVoice) {
        $synth.SelectVoice($zhVoice.VoiceInfo.Name)
    }
    $synth.Volume = 100
    $synth.Rate = 0
    for ($i = 0; $i -lt 3; $i++) {
        $synth.Speak($voice)
        if ($i -lt 2) {
            Start-Sleep -Milliseconds 450
        }
    }
    $synth.Dispose()
} elseif ($doNotify) {
    Start-Sleep -Seconds 6
}

if ($ni -ne $null) {
    Start-Sleep -Seconds 2
    $ni.Visible = $false
    $ni.Dispose()
}
"""


def _config_dir() -> Path:
    return Path.home() / ".config" / "colab-monitor"


def _settings_file() -> Path:
    return _config_dir() / "settings.json"


def _history_file() -> Path:
    return _config_dir() / "usage_history.json"


def _cache_file() -> Path:
    return _config_dir() / "last_accounts_cache.json"


def _default_accounts(acc2_adc: str | None = None, acc2_cfg: str | None = None) -> list[dict]:
    home = Path.home()
    accounts = [
        {
            "id": "acc1",
            "name": "账号 1 · 主号",
            "short_name": "账号1",
            "auth_type": "oauth2",
            "adc_path": "",
            "config_path": "",
            "enabled": True,
        },
    ]
    if acc2_adc:
        accounts.append({
            "id": "acc2",
            "name": "账号 2 · 副号",
            "short_name": "账号2",
            "auth_type": "adc",
            "adc_path": acc2_adc,
            "config_path": acc2_cfg or str(home / ".config" / "colab-cli" / "sessions_account2.json"),
            "enabled": True,
        })
    return accounts


def _default_colab_exe() -> str:
    import shutil
    found = shutil.which("colab")
    if found:
        return found
    home = Path.home()
    cand = home / ".local" / "bin" / ("colab.exe" if sys.platform == "win32" else "colab")
    return str(cand)


def _default_settings() -> dict:
    return {
        "colab_exe": _default_colab_exe(),
        "refresh_sec": 20,
        "log_path": "auto",
        "voice_enabled": True,
        "notify_enabled": True,
        "auto_stop_idle_enabled": True,
        "auto_stop_idle_minutes": DEFAULT_AUTO_STOP_IDLE_MINUTES,
        "req_account": "acc1",
        "req_gpu": "A100",
        "req_high_mem": False,
        "req_interval_sec": 120,
        "req_session_name": "colab_a100",
        "req_mode": "loop",
        "req_agg_enabled": False,
        "req_agg_accounts": [],
        "accounts": _default_accounts(),
    }


def _normalize_accounts(raw_list: list) -> list[dict]:
    out: list[dict] = []
    seen_ids: set[str] = set()
    home = Path.home()
    for idx, item in enumerate(raw_list[:MAX_ACCOUNTS], 1):
        if not isinstance(item, dict):
            continue
        aid = re.sub(r"[^A-Za-z0-9_-]+", "", str(item.get("id") or f"acc{idx}"))[:20] or f"acc{idx}"
        while aid in seen_ids:
            aid = f"{aid}_{idx}"
        seen_ids.add(aid)
        auth_type = "oauth2" if str(item.get("auth_type", "adc")).lower() == "oauth2" else "adc"
        name = str(item.get("name") or f"账号 {idx}").strip()[:64] or f"账号 {idx}"
        short = str(item.get("short_name") or name.split("·")[0].replace(" ", "")).strip()[:16] or f"账号{idx}"
        adc_path = str(item.get("adc_path") or "").strip()
        cfg_path = str(item.get("config_path") or "").strip()
        if auth_type == "adc" and not cfg_path:
            cfg_path = str(home / ".config" / "colab-cli" / f"sessions_{aid}.json")
        out.append({
            "id": aid,
            "name": name,
            "short_name": short,
            "auth_type": auth_type,
            "adc_path": adc_path,
            "config_path": cfg_path,
            "enabled": bool(item.get("enabled", True)),
        })
    return out or _default_accounts()


def _clamp_idle_minutes(val, default: int = DEFAULT_AUTO_STOP_IDLE_MINUTES) -> int:
    try:
        m = int(round(float(val)))
    except Exception:
        m = default
    return max(5, min(720, m))


def load_settings() -> dict:
    cfg = _default_settings()
    p = _settings_file()
    if p.is_file():
        try:
            saved = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k in cfg:
                    if k == "accounts":
                        continue
                    if k in saved and saved[k] is not None:
                        cfg[k] = saved[k]
                if isinstance(saved.get("accounts"), list) and saved["accounts"]:
                    cfg["accounts"] = _normalize_accounts(saved["accounts"])
                else:
                    # Migrate legacy v2/v3 acc2_adc & acc2_config cleanly
                    cfg["accounts"] = _default_accounts(
                        acc2_adc=saved.get("acc2_adc"),
                        acc2_cfg=saved.get("acc2_config"),
                    )
        except Exception:
            pass
    cfg["auto_stop_idle_enabled"] = bool(cfg.get("auto_stop_idle_enabled", True))
    cfg["auto_stop_idle_minutes"] = _clamp_idle_minutes(cfg.get("auto_stop_idle_minutes", DEFAULT_AUTO_STOP_IDLE_MINUTES))
    return cfg


def save_settings(cfg: dict) -> None:
    p = _settings_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _find_account(cfg: dict, account_id: str) -> dict | None:
    for a in cfg.get("accounts", []):
        if a.get("id") == account_id:
            return a
    return None


def _account_short(cfg: dict, account_id: str) -> str:
    acc = _find_account(cfg, account_id)
    if acc:
        return str(acc.get("short_name") or acc.get("name") or account_id)
    return "账号1" if account_id == "acc1" else ("账号2" if account_id == "acc2" else account_id)


def _account_title(acc: dict) -> str:
    nm = _mask_email_in_text(str(acc.get("name") or acc.get("id")))
    return nm


def _default_timestamp_session_name(gpu: str) -> str:
    g = re.sub(r"[^a-z0-9]+", "", str(gpu or "gpu").lower()) or "gpu"
    return f"colab_{g}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"


def _sanitize_session_name(name: str, gpu: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", (name or "").strip()).strip("_-")
    if not cleaned:
        cleaned = _default_timestamp_session_name(gpu)
    return cleaned[:48]


@dataclass
class SessionInfo:
    account_id: str
    account_short: str
    name: str
    endpoint: str
    hardware: str
    shape: str
    variant: str

    @property
    def key(self) -> str:
        return f"{self.account_id}:{self.name}"

    @property
    def label(self) -> str:
        return f"{self.account_short} · {self.name} ({self.hardware})"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["key"] = self.key
        d["label"] = self.label
        return d


@dataclass
class AccountSnapshot:
    account_id: str
    title: str
    short_name: str
    auth_type: str = "adc"
    enabled: bool = True
    ok: bool = False
    balance: float | None = None
    usage_rate: float | None = None
    active_assignments: int = 0
    sessions: list[SessionInfo] = field(default_factory=list)
    error: str = ""
    updated_at: str = ""
    sessions_ok: bool = False
    stale: bool = False
    stale_reason: str = ""
    consecutive_errors: int = 0

    def to_dict(self) -> dict:
        return {
            "account_id": self.account_id,
            "title": self.title,
            "short_name": self.short_name,
            "auth_type": self.auth_type,
            "enabled": self.enabled,
            "ok": self.ok,
            "balance": self.balance,
            "usage_rate": self.usage_rate,
            "active_assignments": self.active_assignments,
            "sessions": [s.to_dict() for s in self.sessions],
            "error": self.error,
            "updated_at": self.updated_at,
            "sessions_ok": self.sessions_ok,
            "stale": self.stale,
            "stale_reason": self.stale_reason,
            "consecutive_errors": self.consecutive_errors,
        }

    def clone(self) -> "AccountSnapshot":
        return AccountSnapshot(
            account_id=self.account_id,
            title=self.title,
            short_name=self.short_name,
            auth_type=self.auth_type,
            enabled=self.enabled,
            ok=self.ok,
            balance=self.balance,
            usage_rate=self.usage_rate,
            active_assignments=self.active_assignments,
            sessions=[SessionInfo(**asdict(s)) for s in self.sessions],
            error=self.error,
            updated_at=self.updated_at,
            sessions_ok=self.sessions_ok,
            stale=self.stale,
            stale_reason=self.stale_reason,
            consecutive_errors=self.consecutive_errors,
        )


class UsageLedger:
    """Persistent GPU session usage & compute-unit billing history across up to 5 accounts."""

    def __init__(self) -> None:
        self.records: list[dict] = []
        self._load()

    def _load(self) -> None:
        p = _history_file()
        if not p.is_file():
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self.records = [r for r in data if isinstance(r, dict) and r.get("endpoint")]
        except Exception:
            self.records = []

    def _save(self) -> None:
        p = _history_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, p)

    @staticmethod
    def _fmt_ts(ts: float | None) -> str:
        if not ts:
            return "--"
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")

    def update(
        self,
        snapshots: dict[str, AccountSnapshot],
        target_session: SessionInfo | None,
        telemetry: dict | None,
    ) -> None:
        now = time.time()
        changed = False
        by_endpoint = {r["endpoint"]: r for r in self.records}

        for acc_id, snap in snapshots.items():
            if not snap.ok:
                continue
            active_eps = {s.endpoint for s in snap.sessions}
            n_active = max(len(snap.sessions), 1)
            per_sess_rate = (snap.usage_rate or 0.0) / n_active if snap.usage_rate is not None else 0.0

            for sess in snap.sessions:
                rec = by_endpoint.get(sess.endpoint)
                if rec is None:
                    rec = {
                        "endpoint": sess.endpoint,
                        "account_id": acc_id,
                        "account_label": snap.short_name,
                        "session_name": sess.name,
                        "hardware": sess.hardware,
                        "gpu_model": sess.hardware,
                        "shape": sess.shape,
                        "status": "running",
                        "start_ts": now,
                        "last_seen_ts": now,
                        "end_ts": None,
                        "duration_sec": 0,
                        "rate_per_hr": round(per_sess_rate, 3),
                        "start_balance": snap.balance,
                        "last_balance": snap.balance,
                        "credits_used": 0.0,
                        "credits_mode": "est",
                        "peak_vram_mib": 0.0,
                        "peak_power_w": 0.0,
                        "uptime_synced": False,
                    }
                    self.records.append(rec)
                    by_endpoint[sess.endpoint] = rec
                    changed = True
                else:
                    rec["status"] = "running"
                    rec["account_label"] = snap.short_name
                    rec["session_name"] = sess.name
                    rec["last_seen_ts"] = now
                    rec["end_ts"] = None
                    if per_sess_rate > 0:
                        rec["rate_per_hr"] = round(per_sess_rate, 3)
                    if snap.balance is not None:
                        if rec.get("start_balance") is None:
                            rec["start_balance"] = snap.balance
                        rec["last_balance"] = snap.balance
                    changed = True

                if target_session and target_session.endpoint == sess.endpoint and telemetry:
                    gpu = telemetry.get("gpu") or {}
                    host = telemetry.get("host") or {}
                    if gpu.get("name"):
                        rec["gpu_model"] = gpu["name"]
                    mu = gpu.get("mem_used_mib")
                    if mu is not None:
                        rec["peak_vram_mib"] = max(float(rec.get("peak_vram_mib") or 0.0), float(mu))
                    pw = gpu.get("power_draw_w")
                    if pw is not None:
                        rec["peak_power_w"] = max(float(rec.get("peak_power_w") or 0.0), float(pw))
                    up_s = host.get("uptime_sec")
                    if up_s and up_s > 0:
                        inferred_start = now - float(up_s)
                        if not rec.get("uptime_synced") or inferred_start < float(rec["start_ts"]) - 15:
                            rec["start_ts"] = inferred_start
                            rec["uptime_synced"] = True
                            if snap.balance is not None and rec["rate_per_hr"] > 0:
                                est_so_far = rec["rate_per_hr"] * (float(up_s) / 3600.0)
                                obs_drop = max(0.0, float(rec["start_balance"] or snap.balance) - float(snap.balance))
                                if est_so_far > obs_drop + 0.05:
                                    rec["start_balance"] = round(float(snap.balance) + est_so_far, 2)

                dur = max(0.0, now - float(rec["start_ts"]))
                rec["duration_sec"] = int(round(dur))
                est_cu = float(rec["rate_per_hr"] or 0.0) * (dur / 3600.0)
                obs_cu = None
                if n_active == 1 and rec.get("start_balance") is not None and rec.get("last_balance") is not None:
                    diff = float(rec["start_balance"]) - float(rec["last_balance"])
                    if diff >= 0:
                        obs_cu = diff
                if obs_cu is not None and obs_cu > 0 and abs(obs_cu - est_cu) <= max(0.6, est_cu * 0.5):
                    rec["credits_used"] = round(obs_cu, 3)
                    rec["credits_mode"] = "actual"
                else:
                    rec["credits_used"] = round(max(est_cu, obs_cu or 0.0), 3)
                    rec["credits_mode"] = "est"

            billing_still_active = (
                snap.active_assignments > len(snap.sessions)
                or (len(snap.sessions) == 0 and (snap.usage_rate or 0.0) > 0.01)
            )
            if snap.sessions_ok and not snap.stale and not billing_still_active:
                for rec in self.records:
                    if rec.get("account_id") == acc_id and rec.get("status") == "running":
                        if rec["endpoint"] not in active_eps:
                            rec["status"] = "ended"
                            rec["end_ts"] = now
                            dur = max(0.0, now - float(rec["start_ts"]))
                            rec["duration_sec"] = int(round(dur))
                            if snap.balance is not None:
                                rec["last_balance"] = snap.balance
                            est_cu = float(rec["rate_per_hr"] or 0.0) * (dur / 3600.0)
                            if rec.get("start_balance") is not None and rec.get("last_balance") is not None:
                                diff = max(0.0, float(rec["start_balance"]) - float(rec["last_balance"]))
                                if diff > 0:
                                    rec["credits_used"] = round(diff, 3)
                                    rec["credits_mode"] = "actual"
                                else:
                                    rec["credits_used"] = round(est_cu, 3)
                            else:
                                rec["credits_used"] = round(est_cu, 3)
                            changed = True

        if changed:
            self._save()

    def clear_ended(self) -> int:
        before = len(self.records)
        self.records = [r for r in self.records if r.get("status") == "running"]
        removed = before - len(self.records)
        if removed:
            self._save()
        return removed

    def export_csv(self, dst_path: Path) -> int:
        rows = sorted(self.records, key=lambda r: float(r.get("start_ts") or 0), reverse=True)
        headers = [
            "状态", "账号", "会话名", "显卡型号", "硬件规格", "节点",
            "开始时间", "结束时间", "使用时长(分钟)", "计费速率(CU/hr)",
            "消耗积分(CU)", "起始余额", "结束/当前余额", "峰值显存(MiB)", "峰值功耗(W)"
        ]
        with dst_path.open("w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(headers)
            for r in rows:
                w.writerow([
                    "运行中" if r.get("status") == "running" else "已结束",
                    r.get("account_label", ""),
                    r.get("session_name", ""),
                    r.get("gpu_model") or r.get("hardware", ""),
                    r.get("shape", ""),
                    r.get("endpoint", ""),
                    self._fmt_ts(r.get("start_ts")),
                    "运行中" if r.get("status") == "running" else self._fmt_ts(r.get("end_ts")),
                    round(float(r.get("duration_sec") or 0) / 60.0, 1),
                    r.get("rate_per_hr", 0.0),
                    round(float(r.get("credits_used") or 0.0), 3),
                    "" if r.get("start_balance") is None else f"{r['start_balance']:.2f}",
                    "" if r.get("last_balance") is None else f"{r['last_balance']:.2f}",
                    round(float(r.get("peak_vram_mib") or 0.0), 0),
                    round(float(r.get("peak_power_w") or 0.0), 1),
                ])
        return len(rows)

    def payload(self, accounts_cfg: list[dict]) -> dict:
        ordered = sorted(self.records, key=lambda r: float(r.get("start_ts") or 0), reverse=True)
        tot_sec = sum(int(r.get("duration_sec") or 0) for r in ordered)
        tot_cu = sum(float(r.get("credits_used") or 0.0) for r in ordered)
        by_hw: dict[str, dict] = {}
        by_acc: dict[str, dict] = {
            a["id"]: {"id": a["id"], "label": a.get("short_name") or a["id"], "count": 0, "duration_sec": 0, "credits": 0.0}
            for a in accounts_cfg
        }
        items = []
        for r in ordered:
            hw = str(r.get("hardware") or r.get("gpu_model") or "GPU")
            if hw not in by_hw:
                by_hw[hw] = {"hardware": hw, "count": 0, "duration_sec": 0, "credits": 0.0}
            by_hw[hw]["count"] += 1
            by_hw[hw]["duration_sec"] += int(r.get("duration_sec") or 0)
            by_hw[hw]["credits"] += float(r.get("credits_used") or 0.0)

            aid = str(r.get("account_id") or "")
            if aid not in by_acc and aid:
                by_acc[aid] = {"id": aid, "label": r.get("account_label") or aid, "count": 0, "duration_sec": 0, "credits": 0.0}
            if aid in by_acc:
                by_acc[aid]["count"] += 1
                by_acc[aid]["duration_sec"] += int(r.get("duration_sec") or 0)
                by_acc[aid]["credits"] += float(r.get("credits_used") or 0.0)

            items.append({
                "endpoint": r.get("endpoint", ""),
                "account_id": aid,
                "account_label": r.get("account_label", ""),
                "session_name": r.get("session_name", ""),
                "hardware": hw,
                "gpu_model": r.get("gpu_model") or hw,
                "shape": r.get("shape", ""),
                "status": r.get("status", "ended"),
                "start_str": self._fmt_ts(r.get("start_ts")),
                "end_str": "运行中" if r.get("status") == "running" else self._fmt_ts(r.get("end_ts")),
                "duration_sec": int(r.get("duration_sec") or 0),
                "rate_per_hr": float(r.get("rate_per_hr") or 0.0),
                "credits_used": round(float(r.get("credits_used") or 0.0), 3),
                "credits_mode": r.get("credits_mode", "est"),
                "start_balance": r.get("start_balance"),
                "last_balance": r.get("last_balance"),
                "peak_vram_mib": round(float(r.get("peak_vram_mib") or 0.0), 0),
                "peak_power_w": round(float(r.get("peak_power_w") or 0.0), 1),
            })

        hw_list = sorted(by_hw.values(), key=lambda x: x["credits"], reverse=True)
        for h in hw_list:
            h["credits"] = round(h["credits"], 3)
        for a in by_acc.values():
            a["credits"] = round(a["credits"], 3)

        return {
            "total_sessions": len(ordered),
            "total_duration_sec": tot_sec,
            "total_credits": round(tot_cu, 3),
            "by_hardware": hw_list,
            "by_account": by_acc,
            "records": items,
        }


def _kill_process_tree(pid: int) -> None:
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )
            return
        except Exception:
            pass
    try:
        os.kill(pid, 9)
    except Exception:
        pass


def _clean_env(env_extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for k in ("_MEIPASS", "_MEIPASS2", "PYTHONHOME", "PYTHONPATH", "TCL_LIBRARY", "TK_LIBRARY"):
        env.pop(k, None)
    env["PYTHONIOENCODING"] = "utf-8"
    if env_extra:
        env.update(env_extra)
    return env


def _run_cli(args: list[str], env_extra: dict[str, str] | None = None, timeout: int = 16) -> tuple[int, str, str]:
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_clean_env(env_extra),
        creationflags=CREATE_NO_WINDOW,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc.pid)
        try:
            proc.wait(timeout=1)
        except Exception:
            pass
        return -1, "", f"命令超时 ({timeout}s)"
    except Exception as exc:
        _kill_process_tree(proc.pid)
        return -1, "", str(exc)


def _account_prefix(cfg: dict, account_id: str) -> tuple[list[str], dict[str, str], str]:
    exe = cfg["colab_exe"]
    if not Path(exe).is_file():
        return [], {}, f"未找到 colab.exe: {exe}"
    acc = _find_account(cfg, account_id)
    if acc is None:
        return [], {}, f"未找到账号配置: {account_id}"
    if acc.get("auth_type") == "oauth2":
        cmd = [exe, "--auth=oauth2"]
        if acc.get("config_path"):
            cmd.extend(["--config", acc["config_path"]])
        return cmd, {}, ""
    adc_path = acc.get("adc_path") or ""
    if not adc_path or not Path(adc_path).is_file():
        return [], {}, f"未找到 ADC 凭据文件: {adc_path or '(空)'}"
    cmd = [exe, "--auth=adc"]
    if acc.get("config_path"):
        cmd.extend(["--config", acc["config_path"]])
    return cmd, {"GOOGLE_APPLICATION_CREDENTIALS": adc_path}, ""


def _extract_error(out: str, err: str, rc: int) -> str:
    combined = err + "\n" + out
    if "Service Unavailable" in combined or "503" in combined:
        return "503 当前暂无空闲显卡"
    if "TooManyAssignmentsError" in combined or "412" in combined:
        return "412 该账号并发会话已达上限"
    if "No valid default credentials" in combined or "Failed to refresh token" in combined:
        return "凭据刷新波动（网络抖动或凭据过期）"
    lines = [
        ln.strip()
        for ln in combined.splitlines()
        if ln.strip() and not set(ln.strip()).issubset(set("─┌┐└┘│ "))
    ]
    return (lines[-1] if lines else f"rc={rc}")[:140]


_TRANSIENT_CLI_HINTS = (
    "命令超时",
    "timeout",
    "timed out",
    "ssleof",
    "sslerror",
    "ssl:",
    "unexpected_eof",
    "eof occurred",
    "connection",
    "remotedisconnected",
    "proxy",
    "reset by peer",
    "broken pipe",
    "max retries",
    "chunkedencoding",
    "incompleteread",
    "temporarily unavailable",
    "500 ",
    "502 ",
    "503 ",
    "504 ",
    "429 ",
    "bad gateway",
    "gateway timeout",
    "service unavailable",
)


def _is_transient_cli_error(out: str, err: str, rc: int, is_adc: bool = False) -> bool:
    if rc in (-1, -2):
        return True
    low = (out + "\n" + err).lower()
    if any(h in low for h in _TRANSIENT_CLI_HINTS) or "failed to refresh" in low:
        return True
    # colab-cli swallows SSLEOFError during ADC token refresh into colab.log and prints
    # "No valid default credentials found..." on stderr with exit(1).
    if is_adc and "no valid default credentials" in low:
        return True
    return False


def _sessions_output_has_error(out_s: str, err_s: str) -> bool:
    """Detect colab-cli's silent auth/network failure where sync_sessions catches SystemExit and returns rc=0."""
    low = (err_s + "\n" + out_s).lower()
    for pat in (
        "no valid default credentials",
        "failed to refresh",
        "traceback (most recent call last)",
        "ssleoferror",
        "connectionerror",
        "proxyerror",
        "maxretryerror",
    ):
        if pat in low:
            return True
    return False


def _parse_sessions_output(account_id: str, account_short: str, out_s: str) -> list[SessionInfo]:
    sessions: list[SessionInfo] = []
    for line in out_s.splitlines():
        m = re.match(
            r"^\[([^\]]+)\]\s+(\S+)\s+\|\s+Hardware:\s*([^|]+?)\s*\|\s+Shape:\s*([^|]+?)\s*\|\s+Variant:\s*(.+)$",
            line.strip(),
        )
        if m:
            sessions.append(
                SessionInfo(
                    account_id=account_id,
                    account_short=account_short,
                    name=m.group(1).strip(),
                    endpoint=m.group(2).strip(),
                    hardware=m.group(3).strip(),
                    shape=m.group(4).strip(),
                    variant=m.group(5).strip(),
                )
            )
    return sessions


def fetch_account_snapshot(cfg: dict, acc: dict, stagger_sec: float = 0.0) -> AccountSnapshot:
    acc_id = acc["id"]
    short = str(acc.get("short_name") or acc_id)
    auth_type = str(acc.get("auth_type", "adc"))
    is_adc = auth_type.lower() == "adc"
    snap = AccountSnapshot(
        account_id=acc_id,
        title=_account_title(acc),
        short_name=short,
        auth_type=auth_type,
        enabled=bool(acc.get("enabled", True)),
        updated_at=datetime.now().strftime("%H:%M:%S"),
    )
    if not snap.enabled:
        snap.error = "已停用"
        return snap

    prefix, env_extra, err_msg = _account_prefix(cfg, acc_id)
    if err_msg:
        snap.error = err_msg
        return snap

    if stagger_sec > 0:
        time.sleep(stagger_sec)

    def _run_with_retry(subcmd: str, initial_delay: float = 0.0, max_attempts: int = 3) -> tuple[int, str, str]:
        if initial_delay > 0:
            time.sleep(initial_delay)
        rc, out, err = -1, "", ""
        for attempt in range(max_attempts):
            rc, out, err = _run_cli(prefix + [subcmd], env_extra=env_extra, timeout=14)
            silent_sess_err = (subcmd == "sessions" and rc == 0 and _sessions_output_has_error(out, err))
            if rc == 0 and not silent_sess_err:
                break
            if silent_sess_err:
                rc = -2
            if attempt + 1 < max_attempts and _is_transient_cli_error(out, err, rc, is_adc=is_adc):
                time.sleep(0.45 * (attempt + 1) + random.uniform(0.05, 0.25))
                continue
            break
        return rc, out, err

    # Slightly stagger ADC sessions call so usage & sessions don't burst oauth2 /token at the exact same ms
    sess_delay = 0.14 if is_adc else 0.0
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        fu = ex.submit(_run_with_retry, "usage", 0.0, 3)
        fs = ex.submit(_run_with_retry, "sessions", sess_delay, 3)
        rc_u, out_u, err_u = fu.result()
        rc_s, out_s, err_s = fs.result()

    def _eval_sessions(rc_val: int, out_val: str, err_val: str) -> tuple[bool, list[SessionInfo], str]:
        if rc_val != 0 or _sessions_output_has_error(out_val, err_val):
            return False, [], f"sessions 失败: {_extract_error(out_val, err_val, rc_val)}"
        parsed = _parse_sessions_output(acc_id, short, out_val)
        low_out = out_val.lower()
        if parsed or ("no active session" in low_out) or ("no session" in low_out):
            return True, parsed, ""
        return False, [], f"sessions 输出异常: {_extract_error(out_val, err_val, rc_val)}"

    sess_ok, parsed_sessions, sess_err = _eval_sessions(rc_s, out_s, err_s)

    if rc_u != 0:
        snap.error = f"usage 失败: {_extract_error(out_u, err_u, rc_u)}"
        if sess_ok:
            snap.sessions = parsed_sessions
            snap.sessions_ok = True
        return snap

    m_bal = re.search(r"Current balance:\s*([0-9.]+)", out_u)
    m_rate = re.search(r"Usage rate:\s*([0-9.]+)", out_u)
    m_act = re.search(r"Active assignments:\s*(\d+)", out_u)
    snap.balance = float(m_bal.group(1)) if m_bal else None
    snap.usage_rate = float(m_rate.group(1)) if m_rate else None
    snap.active_assignments = int(m_act.group(1)) if m_act else 0

    def _contradicts_billing(s_list: list[SessionInfo]) -> bool:
        return (
            snap.active_assignments > len(s_list)
            or (len(s_list) == 0 and (snap.usage_rate or 0.0) > 0.01)
        )

    # Cross-check: if usage shows active billing/assignments while sessions failed or missed them,
    # do one extra confirmation retry of sessions before marking sessions_ok=False.
    if (not sess_ok or _contradicts_billing(parsed_sessions)) and (
        snap.active_assignments > 0 or (snap.usage_rate or 0.0) > 0.01
    ):
        rc_s2, out_s2, err_s2 = _run_with_retry("sessions", initial_delay=0.65, max_attempts=2)
        sess_ok2, parsed2, sess_err2 = _eval_sessions(rc_s2, out_s2, err_s2)
        if sess_ok2 and not _contradicts_billing(parsed2):
            sess_ok, parsed_sessions, sess_err = sess_ok2, parsed2, ""
        else:
            sess_ok = False
            if parsed2 and len(parsed2) > len(parsed_sessions):
                parsed_sessions = parsed2
            sess_err = sess_err2 or sess_err or "计费仍活跃但会话列表同步波动，等待重连校验"

    if sess_ok and _contradicts_billing(parsed_sessions):
        sess_ok = False
        sess_err = sess_err or "计费仍活跃但会话列表同步波动，等待重连校验"

    snap.sessions = parsed_sessions
    snap.sessions_ok = sess_ok
    if not sess_ok:
        snap.error = sess_err or "会话列表同步波动"

    snap.ok = True
    snap.updated_at = datetime.now().strftime("%H:%M:%S")
    return snap


_TELEMETRY_KERNEL_LOCK = threading.Lock()
_TELEMETRY_KERNELS: dict[str, str] = {}  # runtime url -> dedicated telemetry kernel_id
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _load_session_runtime_info(cfg: dict, session: SessionInfo) -> tuple[str, str, str] | None:
    """Read (runtime_url, proxy_token, user_kernel_id) from colab-cli sessions JSON."""
    acc = _find_account(cfg, session.account_id)
    if acc is None:
        return None
    cfg_path_raw = str(acc.get("config_path") or "").strip()
    sess_file = Path(cfg_path_raw) if cfg_path_raw else (Path.home() / ".config" / "colab-cli" / "sessions.json")
    if not sess_file.is_file():
        return None
    try:
        data = json.loads(sess_file.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    entry = data.get(session.name)
    if not isinstance(entry, dict) and session.endpoint:
        for val in data.values():
            if isinstance(val, dict) and val.get("endpoint") == session.endpoint:
                entry = val
                break
    if not isinstance(entry, dict):
        return None
    url = str(entry.get("url") or "").strip().rstrip("/")
    token = str(entry.get("token") or "").strip()
    user_kid = str(entry.get("kernel_id") or "").strip()
    if not url or not token:
        return None
    return url, token, user_kid


def _jupyter_http_json(
    url: str,
    token: str,
    method: str = "GET",
    body: dict | None = None,
    timeout: float = 8.0,
):
    headers = {
        "X-Colab-Runtime-Proxy-Token": token,
        "X-Colab-Client-Agent": "colab-cli",
        "Accept": "application/json",
    }
    raw_body = None
    if body is not None:
        raw_body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=raw_body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else None


def _pick_telemetry_kernel(
    runtime_url: str,
    token: str,
    user_kernel_id: str,
    timeout: float = 8.0,
) -> tuple[str | None, str, bool]:
    """Select or create an isolated idle kernel for telemetry.

    Returns (kernel_id, mode, user_kernel_busy).
    Never blocks on the user's training kernel when it is busy.
    """
    kernels = _jupyter_http_json(f"{runtime_url}/api/kernels", token, method="GET", timeout=timeout)
    if not isinstance(kernels, list):
        kernels = []
    by_id = {str(k.get("id")): k for k in kernels if isinstance(k, dict) and k.get("id")}
    user_k = by_id.get(user_kernel_id) if user_kernel_id else None
    user_busy = bool(user_k and str(user_k.get("execution_state") or "").lower() == "busy")

    with _TELEMETRY_KERNEL_LOCK:
        cached_kid = _TELEMETRY_KERNELS.get(runtime_url)

    # 1. Reuse cached dedicated telemetry kernel if still alive and not busy
    if cached_kid and cached_kid != user_kernel_id and cached_kid in by_id:
        st = str(by_id[cached_kid].get("execution_state") or "").lower()
        if st in ("idle", "starting"):
            return cached_kid, "dedicated", user_busy

    # 2. Reuse any existing idle auxiliary Python kernel (never the user's primary kernel)
    for k in kernels:
        if not isinstance(k, dict):
            continue
        kid = str(k.get("id") or "")
        if not kid or kid == user_kernel_id:
            continue
        st = str(k.get("execution_state") or "").lower()
        kname = str(k.get("name") or "python3").lower()
        if st == "idle" and "python" in kname:
            with _TELEMETRY_KERNEL_LOCK:
                _TELEMETRY_KERNELS[runtime_url] = kid
            return kid, "idle_aux", user_busy

    # 3. Spawn one dedicated lightweight telemetry kernel (bounded so kernels never leak)
    if len(by_id) < 4:
        try:
            created = _jupyter_http_json(
                f"{runtime_url}/api/kernels",
                token,
                method="POST",
                body={"name": "python3"},
                timeout=timeout,
            )
            if isinstance(created, dict) and created.get("id"):
                kid = str(created["id"])
                with _TELEMETRY_KERNEL_LOCK:
                    _TELEMETRY_KERNELS[runtime_url] = kid
                return kid, "spawned", user_busy
        except Exception:
            pass

    # 4. Fallback to user kernel ONLY if it is explicitly idle
    if user_k and str(user_k.get("execution_state") or "").lower() == "idle":
        return user_kernel_id, "user_idle", False

    return None, "all_busy", user_busy


class _SimpleWSSClient:
    """Minimal stdlib RFC 6455 WebSocket client with TLS & HTTP CONNECT proxy support."""

    def __init__(self, ws_url: str, headers: dict[str, str], timeout: float = 12.0) -> None:
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._connect(ws_url, headers, timeout)

    def _connect(self, ws_url: str, headers: dict[str, str], timeout: float) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        scheme = parsed.scheme.lower()
        use_tls = scheme == "wss"
        host = parsed.hostname or ""
        port = parsed.port or (443 if use_tls else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        host_hdr = host if ((use_tls and port == 443) or (not use_tls and port == 80)) else f"{host}:{port}"

        proxies = urllib.request.getproxies()
        proxy_url = None
        if not urllib.request.proxy_bypass(host):
            proxy_url = proxies.get("https" if use_tls else "http") or proxies.get("all")

        sock: socket.socket | None = None
        try:
            if proxy_url and proxy_url.lower().startswith(("http://", "https://")):
                pp = urllib.parse.urlparse(proxy_url)
                p_host = pp.hostname or ""
                p_port = pp.port or (443 if pp.scheme.lower() == "https" else 8080)
                sock = socket.create_connection((p_host, p_port), timeout=timeout)
                if pp.scheme.lower() == "https":
                    sock = ssl.create_default_context().wrap_socket(sock, server_hostname=p_host)
                connect_lines = [
                    f"CONNECT {host}:{port} HTTP/1.1",
                    f"Host: {host}:{port}",
                ]
                if pp.username is not None:
                    creds = f"{urllib.parse.unquote(pp.username)}:{urllib.parse.unquote(pp.password or '')}"
                    b64 = base64.b64encode(creds.encode("utf-8")).decode("ascii")
                    connect_lines.append(f"Proxy-Authorization: Basic {b64}")
                sock.sendall(("\r\n".join(connect_lines) + "\r\n\r\n").encode("ascii"))
                resp_buf = bytearray()
                while b"\r\n\r\n" not in resp_buf:
                    chunk = sock.recv(4096)
                    if not chunk:
                        raise ConnectionError("Proxy closed during CONNECT")
                    resp_buf.extend(chunk)
                    if len(resp_buf) > 65536:
                        raise ConnectionError("Proxy response too large")
                status_line = resp_buf.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
                if " 200 " not in status_line:
                    raise ConnectionError(f"Proxy CONNECT failed: {status_line}")
            else:
                sock = socket.create_connection((host, port), timeout=timeout)

            if use_tls:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
            sock.settimeout(timeout)

            ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
            req_lines = [
                f"GET {path} HTTP/1.1",
                f"Host: {host_hdr}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {ws_key}",
                "Sec-WebSocket-Version: 13",
            ]
            for k, v in headers.items():
                req_lines.append(f"{k}: {v}")
            sock.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("utf-8"))

            hdr_buf = bytearray()
            while b"\r\n\r\n" not in hdr_buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("WebSocket closed during handshake")
                hdr_buf.extend(chunk)
                if len(hdr_buf) > 65536:
                    raise ConnectionError("WebSocket handshake header too large")

            sep = hdr_buf.index(b"\r\n\r\n")
            hdr_text = hdr_buf[:sep].decode("latin1", errors="replace")
            self._buf = bytearray(hdr_buf[sep + 4:])
            first_line = hdr_text.splitlines()[0] if hdr_text else ""
            if " 101 " not in first_line:
                raise ConnectionError(f"WebSocket handshake failed: {first_line}")

            expected_accept = base64.b64encode(
                hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()
            ).decode("ascii")
            accept_ok = False
            for ln in hdr_text.splitlines()[1:]:
                if ":" in ln:
                    hk, hv = ln.split(":", 1)
                    if hk.strip().lower() == "sec-websocket-accept" and hv.strip() == expected_accept:
                        accept_ok = True
                        break
            if not accept_ok:
                raise ConnectionError("Invalid Sec-WebSocket-Accept header")
            self._sock = sock
        except Exception:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            raise

    def _recv_exact(self, n: int, deadline: float) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("WebSocket read timeout")
            self._sock.settimeout(min(1.0, left))
            try:
                chunk = self._sock.recv(max(4096, n - len(self._buf)))
            except socket.timeout:
                continue
            if not chunk:
                raise ConnectionError("WebSocket connection closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self, deadline: float) -> str | None:
        fragments: list[bytes] = []
        frag_opcode: int | None = None
        while True:
            b0, b1 = self._recv_exact(2, deadline)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2, deadline))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8, deadline))[0]
            mask_key = self._recv_exact(4, deadline) if masked else b""
            payload = self._recv_exact(length, deadline) if length else b""
            if masked and payload:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # Close
                try:
                    self._send_frame(0x8, b"")
                except Exception:
                    pass
                return None
            if opcode == 0x9:  # Ping
                try:
                    self._send_frame(0xA, payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x1, 0x2):
                frag_opcode = opcode
                fragments = [payload]
            elif opcode == 0x0 and frag_opcode is not None:
                fragments.append(payload)
            if fin and frag_opcode is not None:
                data = b"".join(fragments)
                if frag_opcode == 0x1:
                    return data.decode("utf-8", errors="replace")
                # Ignore binary frames (only JSON text messages are expected)
                fragments = []
                frag_opcode = None

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._send_frame(0x8, b"")
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None


def _ws_execute_python(
    runtime_url: str,
    token: str,
    kernel_id: str,
    code: str,
    timeout: float = 14.0,
) -> tuple[str, str]:
    """Execute Python snippet on a specific Jupyter kernel over WSS and return (stdout, err)."""
    session_id = uuid.uuid4().hex
    msg_id = uuid.uuid4().hex
    ws_base = re.sub(r"^http", "ws", runtime_url, count=1)
    qs = urllib.parse.urlencode({"session_id": session_id, "colab-runtime-proxy-token": token})
    ws_url = f"{ws_base}/api/kernels/{kernel_id}/channels?{qs}"
    headers = {
        "X-Colab-Runtime-Proxy-Token": token,
        "X-Colab-Client-Agent": "colab-cli",
    }
    exec_msg = {
        "channel": "shell",
        "header": {
            "msg_id": msg_id,
            "username": "colab_monitor",
            "session": session_id,
            "msg_type": "execute_request",
            "version": "5.3",
            "date": datetime.now(timezone.utc).isoformat(),
        },
        "parent_header": {},
        "metadata": {},
        "content": {
            "code": code,
            "silent": False,
            "store_history": False,
            "user_expressions": {},
            "allow_stdin": False,
            "stop_on_error": True,
        },
        "buffers": [],
    }

    deadline = time.monotonic() + timeout
    client = _SimpleWSSClient(ws_url, headers, timeout=min(8.0, timeout))
    stdout_parts: list[str] = []
    err_msg = ""
    try:
        client.send_text(json.dumps(exec_msg))
        while True:
            raw = client.recv_text(deadline)
            if raw is None:
                raise ConnectionError("WebSocket closed before kernel finished")
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            header = msg.get("header") or {}
            parent = msg.get("parent_header") or {}
            content = msg.get("content") or {}
            mtype = header.get("msg_type")

            if mtype == "status" and content.get("execution_state") in ("dead", "restarting"):
                raise RuntimeError(f"Kernel {content.get('execution_state')}")

            if parent.get("msg_id") != msg_id:
                continue

            if mtype == "stream" and content.get("name") == "stdout":
                stdout_parts.append(str(content.get("text") or ""))
            elif mtype == "error":
                ename = content.get("ename") or "Error"
                evalue = content.get("evalue") or ""
                err_msg = f"{ename}: {evalue}"
            elif mtype == "status" and content.get("execution_state") == "idle":
                break
    finally:
        client.close()

    return "".join(stdout_parts), err_msg


def _parse_telemetry_stdout(out: str) -> tuple[dict | None, str]:
    for line in out.splitlines():
        if "__TELEMETRY_JSON__" in line:
            raw = line.split("__TELEMETRY_JSON__", 1)[1].strip()
            try:
                return json.loads(raw), ""
            except Exception as exc:
                return None, f"JSON 解析失败: {exc}"
    return None, "远端未返回遥测数据"


def _fetch_telemetry_direct(
    cfg: dict, session: SessionInfo, code: str
) -> tuple[dict | None, str, bool]:
    """Collect telemetry directly via an isolated Jupyter kernel (never blocked by busy training kernel).

    Returns (payload_or_None, error_message, allow_cli_fallback).
    """
    info = _load_session_runtime_info(cfg, session)
    if info is None:
        return None, "", True
    runtime_url, token, user_kid = info

    last_err = ""
    user_busy = False
    for attempt in range(2):
        try:
            kid, mode, user_busy = _pick_telemetry_kernel(runtime_url, token, user_kid, timeout=7.0)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return None, f"遥测凭据已过期 ({exc.code})", True
            if exc.code == 404:
                return None, "远端会话已结束 (404)", False
            last_err = f"遥测内核查询失败: HTTP {exc.code}"
            continue
        except Exception as exc:
            last_err = f"遥测内核查询失败: {exc}"
            continue

        if not kid:
            return None, "遥测失败: 远端内核均繁忙，无法分配独立遥测内核", False

        try:
            out, k_err = _ws_execute_python(runtime_url, token, kid, code, timeout=14.0)
            if k_err:
                last_err = f"遥测脚本异常: {k_err}"
                break
            payload, parse_err = _parse_telemetry_stdout(out)
            if payload is not None:
                return payload, "", False
            last_err = parse_err
        except TimeoutError:
            # Evict possibly wedged dedicated kernel and retry once
            with _TELEMETRY_KERNEL_LOCK:
                if _TELEMETRY_KERNELS.get(runtime_url) == kid:
                    _TELEMETRY_KERNELS.pop(runtime_url, None)
            last_err = "遥测超时 (14s)"
            if attempt == 0:
                continue
        except Exception as exc:
            with _TELEMETRY_KERNEL_LOCK:
                if _TELEMETRY_KERNELS.get(runtime_url) == kid:
                    _TELEMETRY_KERNELS.pop(runtime_url, None)
            last_err = f"遥测连接失败: {exc}"
            if attempt == 0:
                continue

    # Never fall back to `colab exec` if the user's primary kernel is known to be busy
    return None, last_err, (not user_busy)


def fetch_session_telemetry(cfg: dict, session: SessionInfo, log_path: str) -> tuple[dict | None, str]:
    code = REMOTE_TELEMETRY_SCRIPT.replace("__LOG_PATH__", json.dumps(log_path))

    # Primary fast path: isolated Jupyter kernel over direct REST + WSS
    direct_payload, direct_err, allow_fallback = _fetch_telemetry_direct(cfg, session, code)
    if direct_payload is not None:
        return direct_payload, ""
    if not allow_fallback:
        return None, direct_err or "遥测采集失败"

    # Legacy fallback via colab CLI (only when direct runtime metadata is unavailable or token needs refresh)
    prefix, env_extra, err_msg = _account_prefix(cfg, session.account_id)
    if err_msg:
        return None, direct_err or err_msg
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".py", prefix="colab_tel_", encoding="utf-8", delete=False
        ) as tf:
            tf.write(code)
            tmp_path = tf.name

        last_err = direct_err
        for _ in range(2):
            rc, out, err = _run_cli(
                prefix + ["exec", "-s", session.name, "--timeout", "18", "-f", tmp_path],
                env_extra=env_extra,
                timeout=22,
            )
            if rc == 0:
                payload, parse_err = _parse_telemetry_stdout(out)
                if payload is not None:
                    return payload, ""
                last_err = parse_err
            else:
                last_err = f"遥测失败: {_extract_error(out, err, rc)}"
                if "Connection was lost" in (out + err) or "SSLEOF" in (out + err):
                    continue
                break
        return None, last_err
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


def stop_remote_session(cfg: dict, session: SessionInfo) -> tuple[bool, str]:
    info = _load_session_runtime_info(cfg, session)
    if info is not None:
        with _TELEMETRY_KERNEL_LOCK:
            _TELEMETRY_KERNELS.pop(info[0], None)
    prefix, env_extra, err_msg = _account_prefix(cfg, session.account_id)
    if err_msg:
        return False, err_msg
    rc, out, err = _run_cli(prefix + ["stop", "-s", session.name], env_extra=env_extra, timeout=24)
    text = (out + "\n" + err).strip()
    return rc == 0, text or ("已停止并释放 GPU" if rc == 0 else f"停止失败 rc={rc}")


def _parse_iso_ts(val: str | None) -> float | None:
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return float(dt.timestamp())
    except Exception:
        return None


def _inspect_remote_kernel_activity(
    cfg: dict, session: SessionInfo, timeout: float = 7.0
) -> dict:
    """Inspect non-telemetry Jupyter kernels via REST API.

    Returns dict with keys:
      has_runtime_info (bool), ok (bool), gone (bool),
      any_busy (bool), last_activity_ts (float | None), error (str)
    """
    info = _load_session_runtime_info(cfg, session)
    if info is None:
        return {
            "has_runtime_info": False,
            "ok": False,
            "gone": False,
            "any_busy": False,
            "last_activity_ts": None,
            "error": "",
        }
    runtime_url, token, _user_kid = info
    with _TELEMETRY_KERNEL_LOCK:
        tel_kid = _TELEMETRY_KERNELS.get(runtime_url)
    try:
        kernels = _jupyter_http_json(f"{runtime_url}/api/kernels", token, method="GET", timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {
                "has_runtime_info": True,
                "ok": False,
                "gone": True,
                "any_busy": False,
                "last_activity_ts": None,
                "error": "远端会话已结束 (404)",
            }
        return {
            "has_runtime_info": True,
            "ok": False,
            "gone": False,
            "any_busy": False,
            "last_activity_ts": None,
            "error": f"内核查询 HTTP {exc.code}",
        }
    except Exception as exc:
        return {
            "has_runtime_info": True,
            "ok": False,
            "gone": False,
            "any_busy": False,
            "last_activity_ts": None,
            "error": f"内核查询失败: {exc}",
        }

    if not isinstance(kernels, list):
        kernels = []
    any_busy = False
    latest_ts: float | None = None
    for k in kernels:
        if not isinstance(k, dict):
            continue
        kid = str(k.get("id") or "")
        if tel_kid and kid == tel_kid:
            continue
        st = str(k.get("execution_state") or "").lower()
        if st == "busy":
            any_busy = True
        ts = _parse_iso_ts(k.get("last_activity"))
        if ts is not None and (latest_ts is None or ts > latest_ts):
            latest_ts = ts
    return {
        "has_runtime_info": True,
        "ok": True,
        "gone": False,
        "any_busy": any_busy,
        "last_activity_ts": latest_ts,
        "error": "",
    }


_CLI_HISTORY_CACHE_LOCK = threading.Lock()
_CLI_HISTORY_CACHE: dict[str, tuple[int, float, float | None, str]] = {}


def _cli_history_dir() -> Path:
    return Path.home() / ".config" / "colab-cli" / "history"


def _read_cli_history_activity(
    session_name: str, history_dir: Path | None = None
) -> tuple[float | None, str]:
    """Read latest non-telemetry user action timestamp from colab-cli history JSONL."""
    safe_name = os.path.basename(str(session_name or "").strip())
    if not safe_name:
        return None, ""
    base = history_dir if history_dir is not None else _cli_history_dir()
    fp = base / f"{safe_name}.jsonl"
    if not fp.is_file():
        return None, ""
    try:
        st = fp.stat()
        sig_size = int(st.st_size)
        sig_mtime = float(st.st_mtime)
    except Exception:
        return None, ""

    cache_key = str(fp)
    with _CLI_HISTORY_CACHE_LOCK:
        cached = _CLI_HISTORY_CACHE.get(cache_key)
        if cached and cached[0] == sig_size and cached[1] == sig_mtime:
            return cached[2], cached[3]

    latest_ts: float | None = None
    latest_reason = ""
    op_map = {
        "upload": "CLI 上传文件",
        "download": "CLI 下载文件",
        "ls": "CLI 查看文件",
        "rm": "CLI 删除文件",
        "edit": "CLI 编辑文件",
    }
    try:
        with fp.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                et = str(obj.get("event_type") or "")
                if et == "execution":
                    code = str(obj.get("code") or "")
                    if "__TELEMETRY_JSON__" in code:
                        continue
                    reason = "CLI 执行代码"
                elif et == "file_operation":
                    op = str(obj.get("op") or "").lower()
                    reason = op_map.get(op, "CLI 文件操作")
                else:
                    continue
                ts = _parse_iso_ts(obj.get("timestamp"))
                if ts is not None and (latest_ts is None or ts > latest_ts):
                    latest_ts = ts
                    latest_reason = reason
    except Exception:
        return None, ""

    with _CLI_HISTORY_CACHE_LOCK:
        _CLI_HISTORY_CACHE[cache_key] = (sig_size, sig_mtime, latest_ts, latest_reason)
    return latest_ts, latest_reason


class IdleAutoStopTracker:
    """Tracks per-session idleness and guards against stopping active training or blind offline stops."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, dict] = {}
        self._last_auto_stop_info: dict | None = None

    @staticmethod
    def _track_id(session: SessionInfo) -> str:
        return session.endpoint if session.endpoint else f"key:{session.key}"

    def _new_entry(self, session: SessionInfo, now: float, reason: str) -> dict:
        return {
            "track_id": self._track_id(session),
            "session_key": session.key,
            "endpoint": session.endpoint,
            "account_id": session.account_id,
            "account_short": session.account_short,
            "name": session.name,
            "hardware": session.hardware,
            "first_seen_ts": now,
            "last_active_ts": now,
            "last_active_reason": reason,
            "seen_log_mtime": None,
            "seen_artifact_mtime": None,
            "seen_progress_mtime": None,
            "last_probe_ts": 0.0,
            "last_verify_ok": False,
            "last_verify_ts": 0.0,
            "last_gpu_util": None,
            "last_cpu_pct": None,
            "last_kernel_busy": False,
            "warned": False,
            "stopping": False,
            "blocked_reason": "",
            "triggered_stop": False,
        }

    def note_acquired(
        self,
        account_id: str,
        account_short: str,
        session_name: str,
        hardware: str,
        endpoint: str = "",
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        sess = SessionInfo(account_id, account_short, session_name, endpoint, hardware, "", "")
        tid = self._track_id(sess)
        with self._lock:
            entry = self._entries.get(tid)
            if entry is None:
                entry = self._new_entry(sess, ts, "刚申请上线")
                self._entries[tid] = entry
            else:
                entry["session_key"] = sess.key
                entry["last_active_ts"] = ts
                entry["last_active_reason"] = "刚申请上线"
                entry["warned"] = False
                entry["stopping"] = False
                entry["blocked_reason"] = ""
                entry["triggered_stop"] = False

    def sync_sessions(self, sessions: list[SessionInfo], now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        live_ids: set[str] = set()
        with self._lock:
            for s in sessions:
                tid = self._track_id(s)
                live_ids.add(tid)
                entry = self._entries.get(tid)
                if entry is None:
                    self._entries[tid] = self._new_entry(s, ts, "开始计时")
                else:
                    entry["session_key"] = s.key
                    entry["account_id"] = s.account_id
                    entry["account_short"] = s.account_short
                    entry["name"] = s.name
                    entry["hardware"] = s.hardware
                    entry["endpoint"] = s.endpoint
            for tid in list(self._entries.keys()):
                if tid not in live_ids:
                    self._entries.pop(tid, None)

    def _bump_active_locked(self, entry: dict, ts: float, reason: str) -> None:
        if ts >= float(entry["last_active_ts"]):
            entry["last_active_ts"] = ts
            entry["last_active_reason"] = reason
            entry["warned"] = False
            entry["blocked_reason"] = ""
            entry["triggered_stop"] = False

    def record_cli_activity(
        self, session: SessionInfo, cli_ts: float | None, cli_reason: str, now: float | None = None
    ) -> bool:
        if cli_ts is None:
            return False
        cur = time.time() if now is None else float(now)
        eff_ts = min(float(cli_ts), cur)
        with self._lock:
            entry = self._entries.get(self._track_id(session))
            if entry is None:
                entry = self._new_entry(session, cur, "开始计时")
                self._entries[self._track_id(session)] = entry
            if eff_ts > float(entry["last_active_ts"]):
                self._bump_active_locked(entry, eff_ts, cli_reason or "CLI 操作")
                return True
        return False

    def record_kernel_activity(
        self, session: SessionInfo, k_info: dict, now: float | None = None
    ) -> bool:
        cur = time.time() if now is None else float(now)
        tid = self._track_id(session)
        active = False
        with self._lock:
            entry = self._entries.get(tid)
            if entry is None:
                entry = self._new_entry(session, cur, "开始计时")
                self._entries[tid] = entry
            entry["last_probe_ts"] = cur
            if k_info.get("ok"):
                entry["last_verify_ok"] = True
                entry["last_verify_ts"] = cur
                busy = bool(k_info.get("any_busy"))
                entry["last_kernel_busy"] = busy
                if busy:
                    self._bump_active_locked(entry, cur, "内核执行中")
                    active = True
                else:
                    kts = k_info.get("last_activity_ts")
                    if kts is not None:
                        eff_ts = min(float(kts), cur)
                        if eff_ts > float(entry["last_active_ts"]) and eff_ts >= float(entry["first_seen_ts"]):
                            self._bump_active_locked(entry, eff_ts, "内核/网页操作")
                            active = True
            elif not k_info.get("has_runtime_info"):
                # Never connected via local sessions.json
                entry["last_verify_ok"] = True
                entry["last_verify_ts"] = cur
                entry["last_kernel_busy"] = False
            else:
                entry["last_verify_ok"] = False
                entry["last_kernel_busy"] = False
        return active

    def record_telemetry(
        self,
        session: SessionInfo,
        telemetry: dict | None,
        timeout_sec: float,
        now: float | None = None,
    ) -> bool:
        if not telemetry or not isinstance(telemetry, dict):
            return False
        cur = time.time() if now is None else float(now)
        tid = self._track_id(session)
        gpu = telemetry.get("gpu") if isinstance(telemetry.get("gpu"), dict) else {}
        host = telemetry.get("host") if isinstance(telemetry.get("host"), dict) else {}
        act = telemetry.get("activity") if isinstance(telemetry.get("activity"), dict) else {}
        prog = telemetry.get("progress") if isinstance(telemetry.get("progress"), dict) else {}

        gpu_util = gpu.get("util_gpu") if not gpu.get("error") else None
        cpu_pct = host.get("cpu_pct")
        log_mt = act.get("latest_log_mtime")
        art_mt = act.get("latest_artifact_mtime")
        prog_mt = act.get("progress_mtime")
        prog_running = bool(act.get("progress_running") or prog.get("running"))

        # Use remote timestamp skew protection: compare remote mtimes against remote ts when available
        remote_now = telemetry.get("ts")
        ref_now = float(remote_now) if isinstance(remote_now, (int, float)) else cur
        fresh_window = 120.0

        active = False
        with self._lock:
            entry = self._entries.get(tid)
            if entry is None:
                entry = self._new_entry(session, cur, "开始计时")
                self._entries[tid] = entry
            entry["last_probe_ts"] = cur
            entry["last_verify_ok"] = True
            entry["last_verify_ts"] = cur
            entry["last_gpu_util"] = float(gpu_util) if isinstance(gpu_util, (int, float)) else None
            entry["last_cpu_pct"] = float(cpu_pct) if isinstance(cpu_pct, (int, float)) else None

            reasons: list[str] = []
            if isinstance(gpu_util, (int, float)) and float(gpu_util) >= AUTO_STOP_GPU_BUSY_PCT:
                reasons.append(f"GPU 计算中 ({float(gpu_util):.0f}%)")
            if isinstance(cpu_pct, (int, float)) and float(cpu_pct) >= AUTO_STOP_CPU_BUSY_PCT:
                reasons.append(f"CPU 忙碌 ({float(cpu_pct):.0f}%)")

            if isinstance(log_mt, (int, float)):
                prev_log = entry.get("seen_log_mtime")
                if prev_log is not None and float(log_mt) > float(prev_log) + 0.5:
                    reasons.append("训练日志写入中")
                elif prev_log is None and (ref_now - float(log_mt)) <= fresh_window:
                    reasons.append("近期日志更新")
                if prev_log is None or float(log_mt) > float(prev_log):
                    entry["seen_log_mtime"] = float(log_mt)

            if isinstance(art_mt, (int, float)):
                prev_art = entry.get("seen_artifact_mtime")
                if prev_art is not None and float(art_mt) > float(prev_art) + 0.5:
                    reasons.append("训练产物更新中")
                elif prev_art is None and (ref_now - float(art_mt)) <= fresh_window:
                    reasons.append("近期产物更新")
                if prev_art is None or float(art_mt) > float(prev_art):
                    entry["seen_artifact_mtime"] = float(art_mt)

            if isinstance(prog_mt, (int, float)):
                prev_prog = entry.get("seen_progress_mtime")
                if prev_prog is not None and float(prog_mt) > float(prev_prog) + 0.5:
                    reasons.append("任务进度更新中")
                elif prog_running and (ref_now - float(prog_mt)) <= min(timeout_sec, 900.0):
                    reasons.append("任务运行中")
                if prev_prog is None or float(prog_mt) > float(prev_prog):
                    entry["seen_progress_mtime"] = float(prog_mt)

            if reasons:
                self._bump_active_locked(entry, cur, reasons[0])
                active = True
            else:
                entry["blocked_reason"] = ""
        return active

    def reset_timer(self, session_key: str = "", now: float | None = None) -> int:
        cur = time.time() if now is None else float(now)
        count = 0
        with self._lock:
            for entry in self._entries.values():
                if not session_key or entry["session_key"] == session_key:
                    self._bump_active_locked(entry, cur, "手动重置计时")
                    entry["stopping"] = False
                    count += 1
        return count

    def on_timeout_changed(self, old_minutes: int, new_minutes: int, now: float | None = None) -> None:
        """Clear stale warning flags when timeout is extended beyond the warn window."""
        if int(new_minutes) <= int(old_minutes):
            return
        cur = time.time() if now is None else float(now)
        timeout_sec = float(_clamp_idle_minutes(new_minutes) * 60)
        warn_before = AUTO_STOP_WARN_BEFORE_SEC if new_minutes >= 6 else 0.0
        with self._lock:
            for entry in self._entries.values():
                if entry.get("triggered_stop") or entry.get("stopping"):
                    continue
                rem = timeout_sec - (cur - float(entry["last_active_ts"]))
                if rem > warn_before:
                    entry["warned"] = False

    def needs_bg_probe(
        self, session: SessionInfo, timeout_sec: float, now: float | None = None
    ) -> bool:
        cur = time.time() if now is None else float(now)
        with self._lock:
            entry = self._entries.get(self._track_id(session))
            if entry is None:
                return True
            if entry.get("stopping") or entry.get("triggered_stop"):
                return False
            idle_sec = cur - float(entry["last_active_ts"])
            if idle_sec >= max(0.0, timeout_sec - AUTO_STOP_WARN_BEFORE_SEC):
                return True
            interval = min(AUTO_STOP_BG_PROBE_SEC, max(20.0, timeout_sec / 10.0))
            return (cur - float(entry.get("last_probe_ts") or 0.0)) >= interval

    def evaluate(
        self, enabled: bool, timeout_minutes: int, now: float | None = None
    ) -> tuple[list[dict], list[dict]]:
        """Return (warn_targets, stop_candidates) without mutating remote state."""
        if not enabled:
            return [], []
        cur = time.time() if now is None else float(now)
        timeout_sec = float(_clamp_idle_minutes(timeout_minutes) * 60)
        warn_before = AUTO_STOP_WARN_BEFORE_SEC if timeout_minutes >= 6 else 0.0
        warn_list: list[dict] = []
        stop_list: list[dict] = []
        with self._lock:
            for entry in self._entries.values():
                if entry.get("stopping") or entry.get("triggered_stop"):
                    continue
                idle_sec = cur - float(entry["last_active_ts"])
                rem = timeout_sec - idle_sec
                if rem <= 0:
                    entry["stopping"] = True
                    stop_list.append(dict(entry))
                elif warn_before > 0 and rem <= warn_before and not entry.get("warned"):
                    entry["warned"] = True
                    warn_list.append({**dict(entry), "remaining_sec": rem})
        return warn_list, stop_list

    def mark_stop_aborted(self, session: SessionInfo, blocked_reason: str = "") -> None:
        with self._lock:
            entry = self._entries.get(self._track_id(session))
            if entry is not None:
                entry["stopping"] = False
                if blocked_reason:
                    entry["blocked_reason"] = blocked_reason

    def mark_stop_completed(
        self, session: SessionInfo, timeout_minutes: int, now: float | None = None
    ) -> None:
        cur = time.time() if now is None else float(now)
        with self._lock:
            entry = self._entries.get(self._track_id(session))
            if entry is not None:
                entry["stopping"] = False
                entry["triggered_stop"] = True
            self._last_auto_stop_info = {
                "time": datetime.fromtimestamp(cur).strftime("%H:%M:%S"),
                "account_short": session.account_short,
                "session_name": session.name,
                "hardware": session.hardware,
                "timeout_minutes": _clamp_idle_minutes(timeout_minutes),
            }

    def snapshot(
        self, enabled: bool, timeout_minutes: int, now: float | None = None
    ) -> dict:
        cur = time.time() if now is None else float(now)
        mins = _clamp_idle_minutes(timeout_minutes)
        timeout_sec = float(mins * 60)
        sessions_out: dict[str, dict] = {}
        min_rem: float | None = None
        with self._lock:
            for entry in self._entries.values():
                idle_sec = max(0.0, cur - float(entry["last_active_ts"]))
                rem_sec = max(0.0, timeout_sec - idle_sec)
                if min_rem is None or rem_sec < min_rem:
                    min_rem = rem_sec
                busy_now = bool(
                    entry.get("last_kernel_busy")
                    or (entry.get("last_gpu_util") is not None and entry["last_gpu_util"] >= AUTO_STOP_GPU_BUSY_PCT)
                    or (entry.get("last_cpu_pct") is not None and entry["last_cpu_pct"] >= AUTO_STOP_CPU_BUSY_PCT)
                )
                sessions_out[entry["session_key"]] = {
                    "session_key": entry["session_key"],
                    "account_short": entry["account_short"],
                    "name": entry["name"],
                    "hardware": entry["hardware"],
                    "idle_sec": round(idle_sec, 1),
                    "remaining_sec": round(rem_sec, 1),
                    "deadline_ts": float(entry["last_active_ts"]) + timeout_sec,
                    "last_active_ts": float(entry["last_active_ts"]),
                    "last_active_reason": str(entry.get("last_active_reason") or "开始计时"),
                    "busy": busy_now,
                    "warned": bool(entry.get("warned")),
                    "stopping": bool(entry.get("stopping")),
                    "blocked_reason": str(entry.get("blocked_reason") or ""),
                    "verified": bool(entry.get("last_verify_ok")),
                }
            last_info = dict(self._last_auto_stop_info) if self._last_auto_stop_info else None
        return {
            "enabled": bool(enabled),
            "timeout_minutes": mins,
            "timeout_sec": int(timeout_sec),
            "now_ts": cur,
            "min_remaining_sec": round(min_rem, 1) if min_rem is not None else None,
            "sessions": sessions_out,
            "last_stopped": last_info,
        }


class AlertDispatcher:
    """Non-blocking serialized Windows desktop notification + 3x Chinese TTS broadcaster."""

    def __init__(self) -> None:
        self._q: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._seq = 0
        self._history: collections.deque[dict] = collections.deque(maxlen=40)
        self._worker = threading.Thread(target=self._run, daemon=True)
        self._worker.start()

    def shutdown(self) -> None:
        self._stop.set()
        self._q.put(None)

    def emit(
        self,
        *,
        kind: str,
        title: str,
        body: str,
        voice_text: str,
        enable_notify: bool,
        enable_voice: bool,
    ) -> dict:
        with self._lock:
            self._seq += 1
            entry = {
                "id": self._seq,
                "time": datetime.now().strftime("%H:%M:%S"),
                "kind": kind,
                "title": title,
                "body": body,
                "voice_text": voice_text,
                "notified": bool(enable_notify),
                "voiced": bool(enable_voice),
            }
            self._history.appendleft(entry)
        if enable_notify or enable_voice:
            self._q.put((title, body, voice_text, bool(enable_notify), bool(enable_voice)))
        return entry

    def snapshot(self) -> list[dict]:
        with self._lock:
            return list(self._history)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            title, body, voice_text, do_notify, do_voice = item
            if sys.platform != "win32":
                continue
            try:
                env = _clean_env({
                    "COLAB_ALERT_TITLE": title,
                    "COLAB_ALERT_BODY": body,
                    "COLAB_ALERT_VOICE": voice_text,
                    "COLAB_ALERT_NOTIFY": "1" if do_notify else "0",
                    "COLAB_ALERT_VOICE_ON": "1" if do_voice else "0",
                })
                proc = subprocess.Popen(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", WIN_ALERT_PS],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    creationflags=CREATE_NO_WINDOW,
                )
                try:
                    proc.wait(timeout=35)
                except subprocess.TimeoutExpired:
                    _kill_process_tree(proc.pid)
            except Exception:
                pass


class GpuRequestTask:
    """One independent GPU auto-request job (multiple can run in parallel)."""

    def __init__(
        self,
        manager: "MultiGpuRequester",
        *,
        task_id: str,
        account_id: str,
        account_short: str,
        gpu: str,
        high_mem: bool = False,
        interval_sec: int,
        session_name: str,
        mode: str,
    ) -> None:
        self.manager = manager
        self.task_id = task_id
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._active_proc: subprocess.Popen | None = None
        self._logs: collections.deque[dict] = collections.deque(maxlen=40)
        spec = ACCELERATOR_SPECS.get(gpu, {"kind": "gpu", "high_mem": "no"})
        eff_hm = bool(high_mem) and spec.get("high_mem") != "no"
        disp = _accel_label(gpu, eff_hm)
        self.state: dict = {
            "task_id": task_id,
            "active": True,
            "is_aggregate": False,
            "phase": "checking",
            "account_id": account_id,
            "account_ids": [account_id],
            "account_shorts": [account_short],
            "account_short": account_short,
            "gpu": gpu,
            "gpu_label": disp,
            "high_mem": eff_hm,
            "interval_sec": interval_sec,
            "session_name": session_name,
            "mode": mode,
            "attempt_count": 0,
            "started_at": datetime.now().strftime("%H:%M:%S"),
            "last_attempt_at": "",
            "last_result": f"已启动：{account_short} · {disp} · 每 {interval_sec}s",
            "next_attempt_ts": 0.0,
        }
        self._log_task("info", f"创建任务：{account_short} · {disp} · 每 {interval_sec}s")
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _log_task(self, level: str, text: str) -> None:
        entry = {"time": datetime.now().strftime("%H:%M:%S"), "level": level, "text": text}
        with self._lock:
            self._logs.appendleft(entry)

    def start(self) -> None:
        self._thread.start()

    def snapshot(self) -> dict:
        with self._lock:
            d = dict(self.state)
            d["logs"] = list(self._logs)
            return d

    def retry_now(self) -> bool:
        with self._lock:
            if not self.state["active"]:
                return False
            self.state["next_attempt_ts"] = 0.0
        self._log_task("info", "收到手动立即重试指令")
        self.manager.add_log("info", f"[{self.state['account_short']}·{self.state['gpu']}·{self.state['session_name']}] 收到立即重试指令")
        self._wake_event.set()
        return True

    def stop(self, silent: bool = False) -> None:
        self._stop_event.set()
        self._wake_event.set()
        with self._lock:
            proc = self._active_proc
        if proc is not None and proc.poll() is None:
            _kill_process_tree(proc.pid)
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=2.5)
        with self._lock:
            was_active = self.state["active"]
            self.state["active"] = False
            self.state["next_attempt_ts"] = 0.0
            if self.state["phase"] != "acquired":
                self.state["phase"] = "stopped"
            if was_active and not silent:
                self.state["last_result"] = "已手动停止"
                self._logs.appendleft({"time": datetime.now().strftime("%H:%M:%S"), "level": "warn", "text": "已手动停止"})
                self.manager.add_log(
                    "warn",
                    f"[{self.state['account_short']}·{self.state['gpu']}·{self.state['session_name']}] 已手动停止",
                )

    def _run_cancellable_cli(self, args: list[str], env_extra: dict[str, str], timeout: int) -> tuple[int, str, str]:
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_clean_env(env_extra),
            creationflags=CREATE_NO_WINDOW,
        )
        with self._lock:
            self._active_proc = proc
        try:
            out, err = proc.communicate(timeout=timeout)
            return proc.returncode, out, err
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc.pid)
            try:
                proc.wait(timeout=1)
            except Exception:
                pass
            return -1, "", f"请求超时 ({timeout}s)"
        except Exception as exc:
            _kill_process_tree(proc.pid)
            return -1, "", str(exc)
        finally:
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                acc_id = self.state["account_id"]
                acc_s = self.state["account_short"]
                gpu = self.state["gpu"]
                disp = self.state.get("gpu_label") or _accel_label(gpu, bool(self.state.get("high_mem")))
                high_mem = bool(self.state.get("high_mem", False))
                sname = self.state["session_name"]
                interval = int(self.state["interval_sec"])
                mode = self.state["mode"]
                self.state["attempt_count"] += 1
                n = self.state["attempt_count"]
                self.state["phase"] = "checking"
                self.state["last_attempt_at"] = datetime.now().strftime("%H:%M:%S")
                self.state["next_attempt_ts"] = 0.0
                self.state["last_result"] = f"第 {n} 轮：检查现有会话..."

            tag = f"[{acc_s}·{disp}·{sname}]"
            with self.manager.backend.lock:
                cfg_copy = json.loads(json.dumps(self.manager.backend.cfg, ensure_ascii=False))

            prefix, env_extra, err_msg = _account_prefix(cfg_copy, acc_id)
            if err_msg:
                with self._lock:
                    self.state["active"] = False
                    self.state["phase"] = "failed"
                    self.state["last_result"] = err_msg
                self._log_task("err", err_msg)
                self.manager.add_log("err", f"{tag} {err_msg}")
                return

            # Pre-check existing session with exact same name
            rc_s, out_s, _ = self._run_cancellable_cli(prefix + ["sessions"], env_extra=env_extra, timeout=16)
            if self._stop_event.is_set():
                return
            if rc_s == 0:
                existing = _parse_sessions_output(acc_id, acc_s, out_s)
                matched = next((s for s in existing if s.name == sname), None)
                if matched is not None:
                    hw_disp = _accel_label(matched.hardware or gpu, high_mem)
                    with self._lock:
                        self.state["active"] = False
                        self.state["phase"] = "acquired"
                        self.state["last_result"] = f"会话 {sname} ({hw_disp}) 已在线"
                    self._log_task("ok", f"第 {n} 轮检测到会话已在线 ({hw_disp})，自动停止")
                    self.manager.add_log("ok", f"{tag} 第 {n} 轮检测到会话已在线 ({hw_disp})，自动停止")
                    self.manager.backend.on_gpu_acquired(acc_id, sname, matched.hardware or gpu, endpoint=matched.endpoint)
                    return

            with self._lock:
                self.state["phase"] = "requesting"
                self.state["last_result"] = f"第 {n} 轮：正在向 Colab 申请 {disp}..."
            self._log_task("info", f"第 {n} 轮发起申请 {disp}")
            self.manager.add_log("info", f"{tag} 第 {n} 轮发起申请")

            spec = ACCELERATOR_SPECS.get(gpu, {"kind": "gpu", "high_mem": "no"})
            cli_cmd = prefix + ["new", "-s", sname]
            if spec["kind"] == "tpu":
                cli_cmd += ["--tpu", gpu]
            else:
                cli_cmd += ["--gpu", gpu]
            if high_mem and spec.get("high_mem") != "no":
                cli_cmd.append("--high-mem")

            req_env = dict(env_extra)
            req_env["COLAB_CLI_ASSIGN_RETRIES"] = "0"
            rc, out, err = self._run_cancellable_cli(
                cli_cmd,
                env_extra=req_env,
                timeout=75,
            )
            if self._stop_event.is_set():
                return

            if rc == 0:
                with self._lock:
                    self.state["active"] = False
                    self.state["phase"] = "acquired"
                    self.state["last_result"] = f"申请成功！已分配 {disp}"
                self._log_task("ok", f"第 {n} 轮申请成功！已分配 {disp}")
                self.manager.add_log("ok", f"{tag} 第 {n} 轮申请成功！")
                self.manager.backend.on_gpu_acquired(acc_id, sname, gpu, endpoint="")
                return

            reason = _extract_error(out, err, rc)
            if mode == "once":
                with self._lock:
                    self.state["active"] = False
                    self.state["phase"] = "failed"
                    self.state["last_result"] = f"失败：{reason}"
                self._log_task("err", f"第 {n} 轮失败：{reason}")
                self.manager.add_log("err", f"{tag} 第 {n} 轮失败：{reason}")
                return

            next_ts = time.time() + interval
            with self._lock:
                self.state["phase"] = "waiting"
                self.state["next_attempt_ts"] = next_ts
                self.state["last_result"] = f"第 {n} 轮未分配（{reason}），{interval}s 后重试"
            self._log_task("warn", f"第 {n} 轮未分配：{reason} -> 等 {interval}s")
            self.manager.add_log("warn", f"{tag} 第 {n} 轮未分配：{reason} -> 等 {interval}s")

            self._wake_event.clear()
            self._wake_event.wait(timeout=interval)


class AggregateGpuRequestTask:
    """Multi-account race GPU auto-request job.

    Multiple accounts request the same target GPU/TPU concurrently:
      - As soon as one account acquires a GPU, the remaining accounts cancel.
      - If 2+ accounts acquire in the same round/window, 1 winner is kept at
        random and all surplus GPUs are automatically stopped/released.
      - Any force-killed in-flight loser gets an asynchronous sessions check
        and automatic stop if Colab's backend finished allocating a GPU anyway.
    """

    def __init__(
        self,
        manager: "MultiGpuRequester",
        *,
        task_id: str,
        account_ids: list[str],
        account_shorts: list[str],
        gpu: str,
        high_mem: bool = False,
        interval_sec: int,
        session_name: str,
        mode: str,
    ) -> None:
        self.manager = manager
        self.task_id = task_id
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._active_procs: dict[str, subprocess.Popen] = {}
        self._settle_window_sec: float = 3.0
        self._logs: collections.deque[dict] = collections.deque(maxlen=60)
        spec = ACCELERATOR_SPECS.get(gpu, {"kind": "gpu", "high_mem": "no"})
        eff_hm = bool(high_mem) and spec.get("high_mem") != "no"
        disp = _accel_label(gpu, eff_hm)
        joined = "+".join(account_shorts)
        self.state: dict = {
            "task_id": task_id,
            "active": True,
            "is_aggregate": True,
            "phase": "checking",
            "account_id": account_ids[0],
            "account_ids": list(account_ids),
            "account_shorts": list(account_shorts),
            "account_short": f"聚合({len(account_ids)}号)",
            "winner_account_id": "",
            "winner_account_short": "",
            "gpu": gpu,
            "gpu_label": disp,
            "high_mem": eff_hm,
            "interval_sec": interval_sec,
            "session_name": session_name,
            "mode": mode,
            "attempt_count": 0,
            "started_at": datetime.now().strftime("%H:%M:%S"),
            "last_attempt_at": "",
            "last_result": f"已启动聚合竞速：{joined} · {disp} · 每 {interval_sec}s",
            "next_attempt_ts": 0.0,
        }
        self._log_task("info", f"创建聚合任务：{joined} · {disp} · 每 {interval_sec}s")
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _log_task(self, level: str, text: str) -> None:
        entry = {"time": datetime.now().strftime("%H:%M:%S"), "level": level, "text": text}
        with self._lock:
            self._logs.appendleft(entry)

    def start(self) -> None:
        self._thread.start()

    def snapshot(self) -> dict:
        with self._lock:
            d = dict(self.state)
            d["logs"] = list(self._logs)
            return d

    def retry_now(self) -> bool:
        with self._lock:
            if not self.state["active"]:
                return False
            self.state["next_attempt_ts"] = 0.0
        self._log_task("info", "收到手动立即重试指令")
        self.manager.add_log("info", f"[{self.state['account_short']}·{self.state['gpu']}·{self.state['session_name']}] 收到立即重试指令")
        self._wake_event.set()
        return True

    def _kill_procs(self, exclude_acc_ids: set[str] | None = None) -> list[str]:
        killed: list[str] = []
        with self._lock:
            items = list(self._active_procs.items())
        for aid, proc in items:
            if exclude_acc_ids and aid in exclude_acc_ids:
                continue
            if proc is not None and proc.poll() is None:
                _kill_process_tree(proc.pid)
                killed.append(aid)
        return killed

    def stop(self, silent: bool = False) -> None:
        self._stop_event.set()
        self._wake_event.set()
        self._kill_procs()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=3.0)
        with self._lock:
            was_active = self.state["active"]
            self.state["active"] = False
            self.state["next_attempt_ts"] = 0.0
            if self.state["phase"] != "acquired":
                self.state["phase"] = "stopped"
            if was_active and not silent:
                self.state["last_result"] = "已手动停止"
                self._logs.appendleft({"time": datetime.now().strftime("%H:%M:%S"), "level": "warn", "text": "已手动停止"})
                self.manager.add_log(
                    "warn",
                    f"[{self.state['account_short']}·{self.state['gpu']}·{self.state['session_name']}] 已手动停止",
                )

    def _run_account_cli(
        self,
        acc_id: str,
        args: list[str],
        env_extra: dict[str, str],
        timeout: int,
    ) -> tuple[int, str, str]:
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_clean_env(env_extra),
            creationflags=CREATE_NO_WINDOW,
        )
        with self._lock:
            self._active_procs[acc_id] = proc
        try:
            out, err = proc.communicate(timeout=timeout)
            return proc.returncode, out, err
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc.pid)
            try:
                proc.wait(timeout=1)
            except Exception:
                pass
            return -1, "", f"请求超时 ({timeout}s)"
        except Exception as exc:
            _kill_process_tree(proc.pid)
            return -1, "", str(exc)
        finally:
            with self._lock:
                if self._active_procs.get(acc_id) is proc:
                    self._active_procs.pop(acc_id, None)

    def _release_surplus_session(
        self,
        cfg_copy: dict,
        acc_id: str,
        acc_short: str,
        sname: str,
        gpu: str,
        tag: str,
        reason: str,
    ) -> bool:
        self.manager.backend.suppress_session_alerts(acc_id, sname)
        sess = SessionInfo(acc_id, acc_short, sname, "", gpu, "", "")
        ok = False
        msg = ""
        for _ in range(2):
            ok, msg = stop_remote_session(cfg_copy, sess)
            if ok:
                break
        if ok:
            self._log_task("warn", f"{reason}：已自动释放 {acc_short} 的多余会话 {sname}")
            self.manager.add_log("warn", f"{tag} {reason}：已自动释放 {acc_short} 的多余会话 {sname}")
        else:
            self._log_task("err", f"{reason}：释放 {acc_short} 多余会话 {sname} 失败（{msg[:80]}），请手动确认")
            self.manager.add_log("err", f"{tag} {reason}：释放 {acc_short} 多余会话失败（{msg[:80]}）")
        return ok

    def _orphan_cleanup_check(
        self,
        cfg_copy: dict,
        acc_id: str,
        acc_short: str,
        sname: str,
        gpu: str,
        tag: str,
    ) -> None:
        """Check whether a force-cancelled loser actually got assigned on Colab and release it."""
        prefix, env_extra, err_msg = _account_prefix(cfg_copy, acc_id)
        if err_msg:
            return
        time.sleep(1.5)
        rc_s, out_s, _ = _run_cli(prefix + ["sessions"], env_extra=env_extra, timeout=16)
        if rc_s != 0:
            return
        existing = _parse_sessions_output(acc_id, acc_short, out_s)
        matched = next((s for s in existing if s.name == sname), None)
        if matched is not None:
            self._release_surplus_session(
                cfg_copy, acc_id, acc_short, sname, matched.hardware or gpu, tag, "取消兜底清理"
            )

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                acc_ids = list(self.state["account_ids"])
                acc_shorts = list(self.state["account_shorts"])
                gpu = self.state["gpu"]
                disp = self.state.get("gpu_label") or _accel_label(gpu, bool(self.state.get("high_mem")))
                high_mem = bool(self.state.get("high_mem", False))
                sname = self.state["session_name"]
                interval = int(self.state["interval_sec"])
                mode = self.state["mode"]
                self.state["attempt_count"] += 1
                n = self.state["attempt_count"]
                self.state["phase"] = "requesting"
                self.state["last_attempt_at"] = datetime.now().strftime("%H:%M:%S")
                self.state["next_attempt_ts"] = 0.0
                self.state["last_result"] = f"第 {n} 轮：{' + '.join(acc_shorts)} 并发申请 {disp}..."

            short_map = dict(zip(acc_ids, acc_shorts))
            tag = f"[聚合({len(acc_ids)}号)·{disp}·{sname}]"
            with self.manager.backend.lock:
                cfg_copy = json.loads(json.dumps(self.manager.backend.cfg, ensure_ascii=False))

            spec = ACCELERATOR_SPECS.get(gpu, {"kind": "gpu", "high_mem": "no"})
            valid_entries: list[tuple[str, str, list[str], dict[str, str]]] = []
            config_errors: list[str] = []
            for aid in acc_ids:
                if self.manager._account_is_zero_balance(aid):
                    config_errors.append(f"{short_map[aid]}: 无积分 (0 CU)")
                    continue
                prefix, env_extra, err_msg = _account_prefix(cfg_copy, aid)
                if err_msg:
                    config_errors.append(f"{short_map[aid]}: {err_msg}")
                else:
                    valid_entries.append((aid, short_map[aid], prefix, env_extra))

            if not valid_entries:
                err_txt = "; ".join(config_errors) or "无可用账号凭据"
                with self._lock:
                    self.state["active"] = False
                    self.state["phase"] = "failed"
                    self.state["last_result"] = err_txt
                self._log_task("err", err_txt)
                self.manager.add_log("err", f"{tag} {err_txt}")
                return

            self._log_task("info", f"第 {n} 轮并发发起申请：{' + '.join(s for _, s, _, _ in valid_entries)} -> {disp}")
            self.manager.add_log("info", f"{tag} 第 {n} 轮并发发起申请（{len(valid_entries)} 账号）")

            round_lock = threading.Lock()
            first_win_event = threading.Event()
            round_cancel_event = threading.Event()
            winners: list[dict] = []
            failures: dict[str, str] = {}
            inflight_new_accs: set[str] = set()

            def _worker(aid: str, ashort: str, prefix: list[str], env_extra: dict[str, str]) -> None:
                if self._stop_event.is_set() or round_cancel_event.is_set():
                    return
                # Pre-check existing session with same name
                rc_s, out_s, _ = self._run_account_cli(aid, prefix + ["sessions"], env_extra=env_extra, timeout=16)
                if self._stop_event.is_set() or round_cancel_event.is_set():
                    return
                if rc_s == 0:
                    existing = _parse_sessions_output(aid, ashort, out_s)
                    matched = next((s for s in existing if s.name == sname), None)
                    if matched is not None:
                        with round_lock:
                            winners.append({
                                "account_id": aid,
                                "account_short": ashort,
                                "hw": matched.hardware or gpu,
                                "endpoint": matched.endpoint,
                                "newly_created": False,
                            })
                        first_win_event.set()
                        return

                if self._stop_event.is_set() or round_cancel_event.is_set():
                    return

                cli_cmd = prefix + ["new", "-s", sname]
                if spec["kind"] == "tpu":
                    cli_cmd += ["--tpu", gpu]
                else:
                    cli_cmd += ["--gpu", gpu]
                if high_mem and spec.get("high_mem") != "no":
                    cli_cmd.append("--high-mem")

                req_env = dict(env_extra)
                req_env["COLAB_CLI_ASSIGN_RETRIES"] = "0"
                with round_lock:
                    inflight_new_accs.add(aid)
                rc, out, err = self._run_account_cli(aid, cli_cmd, env_extra=req_env, timeout=75)
                if rc == 0:
                    with round_lock:
                        winners.append({
                            "account_id": aid,
                            "account_short": ashort,
                            "hw": gpu,
                            "endpoint": "",
                            "newly_created": True,
                        })
                    first_win_event.set()
                    return

                if not self._stop_event.is_set() and not round_cancel_event.is_set():
                    reason = _extract_error(out, err, rc)
                    with round_lock:
                        failures[ashort] = reason

            threads: list[tuple[str, threading.Thread]] = []
            for aid, ashort, prefix, env_extra in valid_entries:
                th = threading.Thread(target=_worker, args=(aid, ashort, prefix, env_extra), daemon=True)
                th.start()
                threads.append((aid, th))

            # Wait until all workers finish OR first win triggers cancellation
            while any(th.is_alive() for _, th in threads):
                if self._stop_event.is_set():
                    round_cancel_event.set()
                    self._kill_procs()
                    break
                if first_win_event.is_set():
                    round_cancel_event.set()
                    # Brief settle window to catch true simultaneous wins before killing stragglers
                    settle_deadline = time.monotonic() + self._settle_window_sec
                    while time.monotonic() < settle_deadline and any(th.is_alive() for _, th in threads):
                        if self._stop_event.is_set():
                            break
                        time.sleep(0.1)
                    break
                time.sleep(0.1)

            with round_lock:
                win_ids_now = {w["account_id"] for w in winners}
            killed_accs = self._kill_procs(exclude_acc_ids=win_ids_now)
            for _, th in threads:
                th.join(timeout=3.5)

            if self._stop_event.is_set():
                return

            with round_lock:
                round_winners = list(winners)
                round_failures = dict(failures)
                had_inflight_new = set(inflight_new_accs)

            if round_winners:
                if len(round_winners) == 1:
                    chosen = round_winners[0]
                    surplus: list[dict] = []
                else:
                    chosen = random.choice(round_winners)
                    surplus = [w for w in round_winners if w["account_id"] != chosen["account_id"]]
                    all_w_names = "、".join(w["account_short"] for w in round_winners)
                    drop_names = "、".join(w["account_short"] for w in surplus)
                    tie_msg = f"第 {n} 轮有 {len(round_winners)} 个账号同时抢到（{all_w_names}），随机保留 {chosen['account_short']}，自动放弃 {drop_names}"
                    self._log_task("warn", tie_msg)
                    self.manager.add_log("warn", f"{tag} {tie_msg}")

                # Immediately release surplus GPUs from simultaneous tie-break wins
                if surplus:
                    drop_threads: list[threading.Thread] = []
                    for sw in surplus:
                        if sw.get("newly_created", True):
                            dt = threading.Thread(
                                target=self._release_surplus_session,
                                args=(cfg_copy, sw["account_id"], sw["account_short"], sname, sw["hw"], tag, "同时命中随机放弃"),
                                daemon=True,
                            )
                            dt.start()
                            drop_threads.append(dt)
                    for dt in drop_threads:
                        dt.join(timeout=26.0)

                # Safety sweep: verify any force-killed in-flight `colab new` loser didn't allocate on server
                win_all_ids = {w["account_id"] for w in round_winners}
                orphan_candidates = [
                    aid for aid in killed_accs
                    if aid not in win_all_ids and aid in had_inflight_new
                ]
                for o_aid in orphan_candidates:
                    threading.Thread(
                        target=self._orphan_cleanup_check,
                        args=(cfg_copy, o_aid, short_map[o_aid], sname, gpu, tag),
                        daemon=True,
                    ).start()

                cancelled_others = [short_map[aid] for aid in acc_ids if aid != chosen["account_id"] and aid not in {w["account_id"] for w in surplus}]
                extra_note = ""
                if surplus:
                    extra_note = f"（同时命中，已随机放弃 {'、'.join(w['account_short'] for w in surplus)}）"
                elif cancelled_others:
                    extra_note = f"（已取消 {'、'.join(cancelled_others)}）"

                win_short = chosen["account_short"]
                win_hw = chosen["hw"]
                win_disp = _accel_label(win_hw, high_mem)
                res_txt = f"聚合抢卡成功！{win_short} 已获得 {win_disp}{extra_note}"
                with self._lock:
                    self.state["active"] = False
                    self.state["phase"] = "acquired"
                    self.state["account_id"] = chosen["account_id"]
                    self.state["account_short"] = f"聚合→{win_short}"
                    self.state["winner_account_id"] = chosen["account_id"]
                    self.state["winner_account_short"] = win_short
                    self.state["last_result"] = res_txt
                self._log_task("ok", f"第 {n} 轮{res_txt}")
                self.manager.add_log("ok", f"{tag} 第 {n} 轮{res_txt}")
                self.manager.backend.on_gpu_acquired(chosen["account_id"], sname, win_hw, endpoint=chosen["endpoint"])
                return

            # No winner in this round
            fail_parts = [f"{k}: {v}" for k, v in round_failures.items()]
            fail_parts.extend(config_errors)
            summary = "；".join(fail_parts[:4]) or "本轮全部未分配"
            if mode == "once":
                with self._lock:
                    self.state["active"] = False
                    self.state["phase"] = "failed"
                    self.state["last_result"] = f"失败：{summary}"
                self._log_task("err", f"第 {n} 轮全部失败：{summary}")
                self.manager.add_log("err", f"{tag} 第 {n} 轮全部失败：{summary}")
                return

            next_ts = time.time() + interval
            with self._lock:
                self.state["phase"] = "waiting"
                self.state["next_attempt_ts"] = next_ts
                self.state["last_result"] = f"第 {n} 轮未分配（{summary}），{interval}s 后重试"
            self._log_task("warn", f"第 {n} 轮未分配：{summary} -> 等 {interval}s")
            self.manager.add_log("warn", f"{tag} 第 {n} 轮未分配：{summary} -> 等 {interval}s")

            self._wake_event.clear()
            self._wake_event.wait(timeout=interval)


class MultiGpuRequester:
    """Manages multiple concurrent GPU auto-request tasks across 1–5 accounts."""

    def __init__(self, backend: "MonitorBackend") -> None:
        self.backend = backend
        self._lock = threading.Lock()
        self._tasks: dict[str, GpuRequestTask] = {}
        self._order: list[str] = []
        self._logs: collections.deque[dict] = collections.deque(maxlen=80)

    def add_log(self, level: str, text: str) -> None:
        with self._lock:
            self._logs.appendleft({
                "time": datetime.now().strftime("%H:%M:%S"),
                "level": level,
                "text": text,
            })

    def clear_logs(self) -> dict:
        with self._lock:
            self._logs.clear()
        return {"ok": True}

    def _account_is_zero_balance(self, account_id: str) -> bool:
        """True when latest known balance for account_id is <= 0 CU."""
        with self.backend.lock:
            sp = getattr(self.backend, "latest_snaps", {}).get(account_id)
            if sp is not None and getattr(sp, "ok", False) and getattr(sp, "balance", None) is not None:
                return float(sp.balance) <= 0.0
            st_acc = (self.backend.state.get("accounts") or {}).get(account_id)
            if isinstance(st_acc, dict) and st_acc.get("ok") and st_acc.get("balance") is not None:
                try:
                    return float(st_acc["balance"]) <= 0.0
                except Exception:
                    return False
        return False

    def add_task(
        self,
        account_id: str,
        gpu: str,
        interval_sec: int,
        session_name: str,
        mode: str = "loop",
        high_mem: bool = False,
        aggregate: bool = False,
        account_ids: list[str] | None = None,
    ) -> dict:
        gpu_u = str(gpu or "A100").strip().upper()
        if gpu_u not in SUPPORTED_GPUS:
            return {"ok": False, "message": f"不支持的算力型号: {gpu_u}"}
        spec = ACCELERATOR_SPECS[gpu_u]
        eff_hm = bool(high_mem) and spec.get("high_mem") != "no"
        disp = _accel_label(gpu_u, eff_hm)
        interval = max(5, min(3600, int(interval_sec or 120)))
        req_mode = "once" if mode == "once" else "loop"
        use_agg = bool(aggregate)

        raw_session_name = (session_name or "").strip()
        with self.backend.lock:
            def _is_zero_bal_locked(aid: str) -> bool:
                sp = getattr(self.backend, "latest_snaps", {}).get(aid)
                if sp is not None and getattr(sp, "ok", False) and getattr(sp, "balance", None) is not None:
                    return float(sp.balance) <= 0.0
                st_acc = (self.backend.state.get("accounts") or {}).get(aid)
                if isinstance(st_acc, dict) and st_acc.get("ok") and st_acc.get("balance") is not None:
                    try:
                        return float(st_acc["balance"]) <= 0.0
                    except Exception:
                        return False
                return False

            if use_agg:
                raw_ids = [str(x).strip() for x in (account_ids or []) if str(x).strip()]
                dedup_ids: list[str] = []
                for aid in raw_ids:
                    if aid not in dedup_ids:
                        dedup_ids.append(aid)
                if len(dedup_ids) < 2:
                    return {"ok": False, "message": "聚合申请请至少选择 2 个有积分的启用账号"}
                agg_shorts: list[str] = []
                for aid in dedup_ids:
                    acc = _find_account(self.backend.cfg, aid)
                    if acc is None:
                        return {"ok": False, "message": f"账号不存在: {aid}"}
                    if not acc.get("enabled", True):
                        return {"ok": False, "message": f"账号 {acc.get('name')} 已停用，请先在设置中启用"}
                    if _is_zero_bal_locked(aid):
                        return {"ok": False, "message": f"账号 {acc.get('short_name') or aid} 当前无积分 (0.00 CU)，不能参与聚合申请"}
                    agg_shorts.append(str(acc.get("short_name") or aid))
                target_ids = dedup_ids
                acc_short = f"聚合({len(dedup_ids)}号)"
            else:
                acc = _find_account(self.backend.cfg, account_id)
                if acc is None:
                    return {"ok": False, "message": f"账号不存在: {account_id}"}
                if not acc.get("enabled", True):
                    return {"ok": False, "message": f"账号 {acc.get('name')} 已停用，请先在设置中启用"}
                if _is_zero_bal_locked(account_id):
                    return {"ok": False, "message": f"账号 {acc.get('short_name') or account_id} 当前无积分 (0.00 CU)，不能申请算力"}
                acc_short = str(acc.get("short_name") or account_id)
                target_ids = [account_id]
                agg_shorts = [acc_short]

            sname = _sanitize_session_name(raw_session_name, gpu_u)
            live_names = {
                s.name for s in self.backend.sessions_by_key.values() if s.account_id in target_ids
            }

            # Persist last-used defaults
            if not use_agg:
                self.backend.cfg["req_account"] = account_id
            self.backend.cfg["req_gpu"] = gpu_u
            self.backend.cfg["req_high_mem"] = eff_hm
            self.backend.cfg["req_interval_sec"] = interval
            self.backend.cfg["req_session_name"] = sname
            self.backend.cfg["req_mode"] = req_mode
            self.backend.cfg["req_agg_enabled"] = use_agg
            if use_agg:
                self.backend.cfg["req_agg_accounts"] = list(target_ids)
            self.backend.state["settings"] = json.loads(json.dumps(self.backend.cfg, ensure_ascii=False))
            save_settings(self.backend.cfg)

        with self._lock:
            active_names: set[str] = set()
            for t in self._tasks.values():
                st = t.snapshot()
                if not st["active"]:
                    continue
                t_accs = set(st.get("account_ids") or [st.get("account_id")])
                if t_accs & set(target_ids):
                    active_names.add(st["session_name"])
            used_names = active_names | live_names
            is_auto_ts = (not raw_session_name) or bool(re.search(r"_\d{8}_\d{6}$", sname))
            if sname in used_names:
                if is_auto_ts:
                    base = sname[:44]
                    idx = 2
                    while f"{base}_{idx}" in used_names:
                        idx += 1
                    sname = f"{base}_{idx}"
                elif sname in active_names:
                    return {"ok": False, "message": f"{acc_short} 已有同名会话 {sname} 正在申请中，请换个会话名"}
            tid = uuid.uuid4().hex[:8]
            if use_agg:
                task: GpuRequestTask | AggregateGpuRequestTask = AggregateGpuRequestTask(
                    self,
                    task_id=tid,
                    account_ids=target_ids,
                    account_shorts=agg_shorts,
                    gpu=gpu_u,
                    high_mem=eff_hm,
                    interval_sec=interval,
                    session_name=sname,
                    mode=req_mode,
                )
            else:
                task = GpuRequestTask(
                    self,
                    task_id=tid,
                    account_id=account_id,
                    account_short=acc_short,
                    gpu=gpu_u,
                    high_mem=eff_hm,
                    interval_sec=interval,
                    session_name=sname,
                    mode=req_mode,
                )
            self._tasks[tid] = task
            self._order.insert(0, tid)
            # Prune old inactive tasks beyond 16
            if len(self._order) > 16:
                for old_id in list(self._order)[16:]:
                    old_t = self._tasks.get(old_id)
                    if old_t and not old_t.snapshot()["active"]:
                        self._tasks.pop(old_id, None)
                        self._order.remove(old_id)

        mode_cn = "循环抢卡" if req_mode == "loop" else "单次申请"
        if use_agg:
            self.add_log("info", f"[{acc_short}·{disp}·{sname}] 加入聚合竞速（{'+'.join(agg_shorts)} · 每 {interval}s · {mode_cn}）")
        else:
            self.add_log("info", f"[{acc_short}·{disp}·{sname}] 加入队列（每 {interval}s · {mode_cn}）")
        task.start()
        return {"ok": True, "task_id": tid, "session_name": sname, "is_aggregate": use_agg}

    def stop_task(self, task_id: str) -> dict:
        with self._lock:
            t = self._tasks.get(task_id)
        if not t:
            return {"ok": False, "message": "任务不存在"}
        t.stop(silent=False)
        return {"ok": True}

    def retry_task(self, task_id: str) -> dict:
        with self._lock:
            t = self._tasks.get(task_id)
        if not t:
            return {"ok": False, "message": "任务不存在"}
        ok = t.retry_now()
        return {"ok": ok, "message": "" if ok else "该任务未在运行"}

    def remove_task(self, task_id: str) -> dict:
        with self._lock:
            t = self._tasks.get(task_id)
        if t:
            t.stop(silent=True)
        with self._lock:
            self._tasks.pop(task_id, None)
            if task_id in self._order:
                self._order.remove(task_id)
        return {"ok": True}

    def stop_all(self, silent: bool = False) -> dict:
        with self._lock:
            tasks = list(self._tasks.values())
        for t in tasks:
            if t.snapshot()["active"]:
                t.stop(silent=silent)
        return {"ok": True}

    def snapshot(self) -> dict:
        with self._lock:
            tasks = [self._tasks[tid].snapshot() for tid in self._order if tid in self._tasks]
            logs = list(self._logs)
        active_count = sum(1 for t in tasks if t["active"])
        return {
            "now_ts": time.time(),
            "active_count": active_count,
            "tasks": tasks,
            "logs": logs,
        }


def _parse_version_tuple(raw: str) -> tuple[int, ...]:
    s = str(raw or "").strip()
    s = re.sub(r"^[vV]\s*", "", s)
    m = re.match(r"^(\d+(?:\.\d+)*)", s)
    if not m:
        return (0,)
    return tuple(int(p) for p in m.group(1).split("."))


def _compare_versions(latest: str, current: str) -> int:
    a = list(_parse_version_tuple(latest))
    b = list(_parse_version_tuple(current))
    n = max(len(a), len(b))
    a += [0] * (n - len(a))
    b += [0] * (n - len(b))
    return 1 if a > b else (-1 if a < b else 0)


def _extract_sha256_from_text(text: str) -> str:
    m = re.search(r"SHA256[^0-9A-Fa-f]{0,12}([0-9A-Fa-f]{64})", str(text or ""), re.I)
    return m.group(1).upper() if m else ""


def _is_allowed_update_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
    except Exception:
        return False
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in ALLOWED_UPDATE_HOSTS


def _pick_windows_exe_asset(assets: list[dict]) -> dict | None:
    if not isinstance(assets, list):
        return None
    exes = [
        a for a in assets
        if isinstance(a, dict)
        and str(a.get("name") or "").lower().endswith(".exe")
        and _is_allowed_update_url(str(a.get("browser_download_url") or ""))
    ]
    if not exes:
        return None
    for a in exes:
        nm = str(a.get("name") or "").lower()
        if "colabmonitordashboard" in nm and "win-x64" in nm:
            return a
    return exes[0]


def _format_bytes_mb(num: int) -> str:
    n = max(0, int(num or 0))
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class AppUpdater:
    """Checks GitHub Releases for newer versions and safely self-updates on Windows."""

    def __init__(self, backend: "MonitorBackend") -> None:
        self.backend = backend
        self._lock = threading.Lock()
        self._state: dict = {
            "phase": "idle",
            "current_version": APP_VERSION,
            "latest_version": "",
            "latest_tag": "",
            "release_url": GITHUB_RELEASES_URL,
            "release_name": "",
            "release_notes": "",
            "published_at": "",
            "asset_name": "",
            "asset_url": "",
            "asset_size": 0,
            "expected_sha256": "",
            "source": "",
            "is_frozen": bool(getattr(sys, "frozen", False)),
            "checked_at": "",
            "download_bytes": 0,
            "download_total": 0,
            "progress_pct": 0,
            "message": "尚未检查更新",
            "error": "",
        }

    def status(self) -> dict:
        with self._lock:
            return dict(self._state)

    def _set_state(self, **kwargs) -> dict:
        with self._lock:
            self._state.update(kwargs)
            return dict(self._state)

    def _ua(self) -> str:
        return f"ColabMonitorDashboard/{APP_VERSION}"

    def _fetch_latest_via_api(self) -> dict:
        req = urllib.request.Request(
            GITHUB_LATEST_API_URL,
            headers={
                "User-Agent": self._ua(),
                "Accept": "application/vnd.github+json",
            },
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tag = str(data.get("tag_name") or "").strip()
        if not tag:
            raise RuntimeError("GitHub API 未返回有效版本号")
        asset = _pick_windows_exe_asset(data.get("assets") or [])
        body = str(data.get("body") or "").strip()
        return {
            "source": "api",
            "latest_tag": tag,
            "latest_version": re.sub(r"^[vV]\s*", "", tag),
            "release_name": str(data.get("name") or tag),
            "release_url": str(data.get("html_url") or f"{GITHUB_RELEASES_URL}/tag/{tag}"),
            "release_notes": body[:800],
            "published_at": str(data.get("published_at") or "")[:10],
            "asset_name": str(asset.get("name") or "") if asset else "",
            "asset_url": str(asset.get("browser_download_url") or "") if asset else "",
            "asset_size": int(asset.get("size") or 0) if asset else 0,
            "expected_sha256": _extract_sha256_from_text(body),
        }

    def _fetch_latest_via_web(self) -> dict:
        opener = urllib.request.build_opener(_NoRedirectHandler())
        req = urllib.request.Request(
            GITHUB_LATEST_WEB_URL,
            headers={"User-Agent": self._ua()},
        )
        loc = ""
        try:
            with opener.open(req, timeout=12) as resp:
                loc = str(resp.geturl() or "")
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                loc = str(e.headers.get("Location") or "")
            else:
                raise
        m = re.search(r"/releases/tag/([^/?#]+)", loc)
        if not m:
            raise RuntimeError("无法从 GitHub 发布页获取最新版本号")
        tag = urllib.parse.unquote(m.group(1)).strip()
        tag_url = f"{GITHUB_RELEASES_URL}/tag/{urllib.parse.quote(tag)}"
        ea_url = f"{GITHUB_RELEASES_URL}/expanded_assets/{urllib.parse.quote(tag)}"

        asset_name = ""
        asset_url = ""
        asset_size = 0
        ea_req = urllib.request.Request(ea_url, headers={"User-Agent": self._ua()})
        with urllib.request.urlopen(ea_req, timeout=12) as resp:
            ea_html = resp.read().decode("utf-8", errors="replace")
        prefix = f"/{GITHUB_REPO}/releases/download/"
        exe_paths = [
            p for p in re.findall(r'href="([^"]+\.exe)"', ea_html, re.I)
            if p.startswith(prefix)
        ]
        if exe_paths:
            chosen = next(
                (p for p in exe_paths if "colabmonitordashboard" in p.lower() and "win-x64" in p.lower()),
                exe_paths[0],
            )
            asset_url = "https://github.com" + chosen
            asset_name = chosen.rsplit("/", 1)[-1]
            try:
                head_req = urllib.request.Request(asset_url, headers={"User-Agent": self._ua()}, method="HEAD")
                with urllib.request.urlopen(head_req, timeout=10) as hresp:
                    cl = hresp.headers.get("Content-Length")
                    if cl and cl.isdigit():
                        asset_size = int(cl)
            except Exception:
                pass

        expected_sha = ""
        notes_snippet = ""
        try:
            tag_req = urllib.request.Request(tag_url, headers={"User-Agent": self._ua()})
            with urllib.request.urlopen(tag_req, timeout=12) as tresp:
                tag_html = tresp.read().decode("utf-8", errors="replace")
            plain_tag_txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", tag_html)).strip()
            expected_sha = _extract_sha256_from_text(plain_tag_txt)
            bm = re.search(r'<div[^>]*class="[^"]*markdown-body[^"]*"[^>]*>(.*?)</div>', tag_html, re.S)
            if bm:
                txt = re.sub(r"<[^>]+>", " ", bm.group(1))
                txt = re.sub(r"\s+", " ", txt).strip()
                notes_snippet = txt[:600]
                sha_in_notes = _extract_sha256_from_text(txt)
                if sha_in_notes:
                    expected_sha = sha_in_notes
        except Exception:
            pass

        return {
            "source": "web",
            "latest_tag": tag,
            "latest_version": re.sub(r"^[vV]\s*", "", tag),
            "release_name": f"{tag} - {APP_TITLE}",
            "release_url": tag_url,
            "release_notes": notes_snippet,
            "published_at": "",
            "asset_name": asset_name,
            "asset_url": asset_url,
            "asset_size": asset_size,
            "expected_sha256": expected_sha,
        }

    def check_for_update(self) -> dict:
        with self._lock:
            if self._state["phase"] in ("downloading", "applying"):
                return dict(self._state)
            self._state["phase"] = "checking"
            self._state["error"] = ""
            self._state["message"] = "正在连接 GitHub 检查最新版本..."

        now_str = datetime.now().strftime("%H:%M:%S")
        info = None
        api_err = ""
        try:
            info = self._fetch_latest_via_api()
        except Exception as exc:
            api_err = str(exc)

        if info is None:
            try:
                info = self._fetch_latest_via_web()
            except Exception as web_exc:
                err_msg = f"检查更新失败：{web_exc}"
                if api_err:
                    err_msg = f"检查更新失败（API：{api_err[:80]}；网页：{str(web_exc)[:80]}）"
                return self._set_state(
                    phase="error",
                    checked_at=now_str,
                    error=err_msg,
                    message=err_msg,
                )

        cmp = _compare_versions(info["latest_version"], APP_VERSION)
        if cmp > 0:
            size_txt = f" · {_format_bytes_mb(info['asset_size'])}" if info["asset_size"] > 0 else ""
            msg = f"发现新版本 v{info['latest_version']}{size_txt}"
            if not info["asset_url"]:
                msg += "（未找到 Windows .exe 资产，请打开发布页下载）"
            return self._set_state(
                phase="update_available",
                checked_at=now_str,
                error="",
                message=msg,
                download_bytes=0,
                download_total=info["asset_size"],
                progress_pct=0,
                **info,
            )

        return self._set_state(
            phase="up_to_date",
            checked_at=now_str,
            error="",
            message=f"当前已是最新版本 v{APP_VERSION}（远端最新：{info['latest_tag']}）",
            download_bytes=0,
            download_total=0,
            progress_pct=0,
            **info,
        )

    def start_download_and_apply(self) -> dict:
        with self._lock:
            st = dict(self._state)
            if st["phase"] in ("downloading", "applying"):
                return {"ok": True, "message": "更新正在进行中"}
            if st["phase"] != "update_available":
                return {"ok": False, "message": "当前没有可安装的新版本，请先点击「检查更新」"}
            if not st["asset_url"] or not _is_allowed_update_url(st["asset_url"]):
                return {"ok": False, "message": "未找到受信任的 Windows 安装包地址，请打开发布页手动下载"}
            if not getattr(sys, "frozen", False):
                return {"ok": False, "message": "当前为源码运行模式，无法直接覆盖 exe；请使用 git pull 或打开发布页下载"}
            self._state["phase"] = "downloading"
            self._state["error"] = ""
            self._state["download_bytes"] = 0
            self._state["download_total"] = int(st["asset_size"] or 0)
            self._state["progress_pct"] = 0
            self._state["message"] = f"正在下载 v{st['latest_version']}..."

        threading.Thread(target=self._download_and_apply_worker, args=(st,), daemon=True).start()
        return {"ok": True}

    def _download_with_retry(self, url: str, dest: Path, expected_size: int) -> tuple[int, str]:
        last_err = ""
        for attempt in range(2):
            try:
                if dest.exists():
                    dest.unlink(missing_ok=True)
                req = urllib.request.Request(url, headers={"User-Agent": self._ua()})
                sha = hashlib.sha256()
                received = 0
                with urllib.request.urlopen(req, timeout=60) as resp:
                    cl = resp.headers.get("Content-Length")
                    total = expected_size if expected_size > 0 else (int(cl) if cl and cl.isdigit() else 0)
                    with open(dest, "wb") as f:
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            f.write(chunk)
                            sha.update(chunk)
                            received += len(chunk)
                            pct = min(99, int(received * 100 / total)) if total > 0 else 0
                            self._set_state(
                                download_bytes=received,
                                download_total=total,
                                progress_pct=pct,
                                message=(
                                    f"正在下载：{_format_bytes_mb(received)} / {_format_bytes_mb(total)} ({pct}%)"
                                    if total > 0
                                    else f"正在下载：{_format_bytes_mb(received)}"
                                ),
                            )
                return received, sha.hexdigest().upper()
            except Exception as exc:
                last_err = str(exc)
                if attempt == 0:
                    self._set_state(message="下载中断，正在重试...")
                    time.sleep(1.0)
        raise RuntimeError(last_err or "下载失败")

    def _write_and_launch_updater_ps1(self, tmp_dir: Path, new_exe: Path, target_exe: Path) -> None:
        ps1_path = tmp_dir / "apply_update.ps1"
        pid = os.getpid()
        def _ps_quote(s: str) -> str:
            return "'" + str(s).replace("'", "''") + "'"
        ps_script = f"""$ErrorActionPreference = 'Stop'
$targetPid = {pid}
$newExe = {_ps_quote(str(new_exe))}
$targetExe = {_ps_quote(str(target_exe))}
$tmpDir = {_ps_quote(str(tmp_dir))}
$bakExe = $targetExe + '.upd_bak'
$errLog = Join-Path $env:TEMP 'colab_monitor_update_error.log'

# Wait for running Python child process and any bootloader sharing targetExe path
for ($i = 0; $i -lt 60; $i++) {{
    $p1 = Get-Process -Id $targetPid -ErrorAction SilentlyContinue
    $p2 = Get-Process -ErrorAction SilentlyContinue | Where-Object {{ $_.Path -eq $targetExe }}
    if (-not $p1 -and -not $p2) {{ break }}
    Start-Sleep -Milliseconds 500
}}

try {{
    if (Test-Path -LiteralPath $targetExe) {{
        Copy-Item -LiteralPath $targetExe -Destination $bakExe -Force -ErrorAction SilentlyContinue
    }}
    $copied = $false
    $lastErr = ''
    for ($i = 0; $i -lt 20; $i++) {{
        try {{
            Copy-Item -LiteralPath $newExe -Destination $targetExe -Force -ErrorAction Stop
            $copied = $true
            break
        }} catch {{
            $lastErr = $_.Exception.Message
            Start-Sleep -Milliseconds 500
        }}
    }}
    if (-not $copied) {{
        throw "Failed to overwrite executable: $lastErr"
    }}
    Remove-Item -LiteralPath $bakExe -Force -ErrorAction SilentlyContinue
    Start-Process -FilePath $targetExe
}} catch {{
    $msg = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $($_.Exception.Message)"
    Set-Content -LiteralPath $errLog -Value $msg -Encoding UTF8 -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $bakExe) {{
        Copy-Item -LiteralPath $bakExe -Destination $targetExe -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $bakExe -Force -ErrorAction SilentlyContinue
    }}
    try {{
        Add-Type -AssemblyName System.Windows.Forms
        [System.Windows.Forms.MessageBox]::Show("自动更新失败：$($_.Exception.Message)`n日志：$errLog", "Colab 监控看板更新失败") | Out-Null
    }} catch {{}}
}} finally {{
    Start-Sleep -Milliseconds 800
    Remove-Item -LiteralPath $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
}}
"""
        ps1_path.write_text(ps_script, encoding="utf-8-sig")
        flags = CREATE_NO_WINDOW
        if sys.platform == "win32":
            flags |= 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", str(ps1_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )

    def _download_and_apply_worker(self, st: dict) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="colab_monitor_upd_"))
        new_exe = tmp_dir / "update.exe"
        target_exe = Path(sys.executable).resolve()
        try:
            url = str(st["asset_url"])
            expected_size = int(st.get("asset_size") or 0)
            expected_sha = str(st.get("expected_sha256") or "").strip().upper()
            received, actual_sha = self._download_with_retry(url, new_exe, expected_size)

            if received < 1_000_000:
                raise RuntimeError(f"下载文件异常偏小（{_format_bytes_mb(received)}），已取消更新")
            if expected_size > 0 and received != expected_size:
                raise RuntimeError(f"文件大小不匹配（实际 {received} 字节，预期 {expected_size} 字节）")
            with open(new_exe, "rb") as f:
                magic = f.read(2)
            if magic != b"MZ":
                raise RuntimeError("下载文件不是有效的 Windows 可执行程序（PE 校验失败）")
            if expected_sha and actual_sha != expected_sha:
                raise RuntimeError("SHA256 校验不匹配，已中止更新以防文件损坏")

            self._set_state(
                phase="applying",
                progress_pct=100,
                message="校验通过，正在退出并自动替换重启...",
            )
            self._write_and_launch_updater_ps1(tmp_dir, new_exe, target_exe)
            time.sleep(0.8)
            win = getattr(self.backend, "window", None)
            if win is not None:
                try:
                    win.destroy()
                except Exception:
                    os._exit(0)
            else:
                os._exit(0)
        except Exception as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            self._set_state(
                phase="error",
                error=str(exc),
                message=f"更新失败：{exc}",
            )

    def open_release_page(self) -> dict:
        with self._lock:
            url = str(self._state.get("release_url") or GITHUB_RELEASES_URL)
        if not url.startswith("https://github.com/"):
            url = GITHUB_RELEASES_URL
        try:
            webbrowser.open(url)
            return {"ok": True, "url": url}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}


class MonitorBackend:
    """Thread-safe multi-account collector with progressive updates, alerts & multi-GPU requester."""

    def __init__(self) -> None:
        self.cfg = load_settings()
        self.ledger = UsageLedger()
        self.alerts = AlertDispatcher()
        self.idle_guard = IdleAutoStopTracker()
        self.lock = threading.Lock()
        self.window: webview.Window | None = None
        self.server_url: str = ""
        self.selected_session_key: str | None = None
        self.sessions_by_key: dict[str, SessionInfo] = {}
        self.latest_snaps: dict[str, AccountSnapshot] = {}
        for a in self.cfg["accounts"]:
            self.latest_snaps[a["id"]] = AccountSnapshot(
                a["id"], _account_title(a), str(a.get("short_name") or a["id"]), str(a.get("auth_type", "adc")), bool(a.get("enabled", True))
            )

        self._seen_accounts: set[str] = set()
        self._known_sessions: dict[str, dict[str, SessionInfo]] = {}
        self._last_good_snaps: dict[str, AccountSnapshot] = {}
        self._acc_fail_streak: dict[str, int] = {}
        self._missing_session_streaks: dict[str, dict[str, int]] = {}
        self._manually_stopped_eps: dict[str, float] = {}
        self._pending_confirm_needed: bool = False
        self._telemetry_session_key: str | None = None
        self._dedup_acquired: dict[str, float] = {}
        self._dedup_released: dict[str, float] = {}

        self.histories: dict[str, dict[str, collections.deque]] = {}
        cached_accs = self._load_accounts_cache()
        init_accounts = {}
        for a in self.cfg["accounts"]:
            aid = a["id"]
            base = dict(cached_accs.get(aid) or self.latest_snaps[aid].to_dict())
            base["title"] = _account_title(a)
            base["short_name"] = str(a.get("short_name") or aid)
            init_accounts[aid] = base

        self.state: dict = {
            "loading": True,
            "paused": False,
            "updated_at": cached_accs.get("_updated_at", "--:--:--"),
            "status_level": "busy",
            "status_text": "正在刷新多账号余额与会话...",
            "settings": json.loads(json.dumps(self.cfg, ensure_ascii=False)),
            "account_order": [a["id"] for a in self.cfg["accounts"]],
            "accounts": init_accounts,
            "all_sessions": [],
            "selected_session_key": None,
            "telemetry": None,
            "telemetry_error": "",
            "history": self._history_snapshot(None),
            "ledger": self.ledger.payload(self.cfg["accounts"]),
        }
        self.requester = MultiGpuRequester(self)
        self.updater = AppUpdater(self)
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._refresh_in_flight = False
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _load_accounts_cache(self) -> dict:
        p = _cache_file()
        if not p.is_file():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_accounts_cache(self, accounts_dict: dict[str, dict], updated_at: str) -> None:
        try:
            p = _cache_file()
            p.parent.mkdir(parents=True, exist_ok=True)
            payload = dict(accounts_dict)
            payload["_updated_at"] = updated_at
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)
        except Exception:
            pass

    def _get_hist_buf(self, key: str) -> dict[str, collections.deque]:
        if key not in self.histories:
            self.histories[key] = {
                "labels": collections.deque(maxlen=60),
                "gpu_util": collections.deque(maxlen=60),
                "vram_pct": collections.deque(maxlen=60),
                "power_w": collections.deque(maxlen=60),
                "temp_c": collections.deque(maxlen=60),
            }
        return self.histories[key]

    def _history_snapshot(self, key: str | None = None) -> dict:
        k = key if key is not None else self.selected_session_key
        if not k or k not in self.histories:
            return {"labels": [], "gpu_util": [], "vram_pct": [], "power_w": [], "temp_c": []}
        return {m: list(dq) for m, dq in self.histories[k].items()}

    def shutdown(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        self.requester.stop_all(silent=True)
        self.alerts.shutdown()

    def _should_announce(self, cache: dict[str, float], keys: list[str], ttl: float = 150.0) -> bool:
        now = time.time()
        expired = [k for k, ts in cache.items() if now - ts > ttl]
        for k in expired:
            cache.pop(k, None)
        for k in keys:
            if k and k in cache:
                return False
        for k in keys:
            if k:
                cache[k] = now
        return True

    def _emit_acquired_alert(self, account_id: str, session_name: str, hardware: str, endpoint: str = "") -> None:
        with self.lock:
            en_n = bool(self.cfg.get("notify_enabled", True))
            en_v = bool(self.cfg.get("voice_enabled", True))
            acc = _account_short(self.cfg, account_id)
            dedup_keys = [f"ep:{endpoint}" if endpoint else "", f"nm:{account_id}:{session_name}"]
            if not self._should_announce(self._dedup_acquired, dedup_keys):
                return
        hw_lbl = _accel_label(hardware or "GPU")
        hw_voice = _accel_voice(hardware or "GPU")
        self.alerts.emit(
            kind="acquired",
            title="Colab 算力已申请成功",
            body=f"{acc} 已申请到 {hw_lbl}。",
            voice_text=f"{acc}，{hw_voice}申请成功",
            enable_notify=en_n,
            enable_voice=en_v,
        )

    def _emit_released_alert(self, account_id: str, session_name: str, hardware: str, endpoint: str = "") -> None:
        with self.lock:
            en_n = bool(self.cfg.get("notify_enabled", True))
            en_v = bool(self.cfg.get("voice_enabled", True))
            acc = _account_short(self.cfg, account_id)
            dedup_keys = [f"ep:{endpoint}" if endpoint else "", f"nm:{account_id}:{session_name}"]
            if not self._should_announce(self._dedup_released, dedup_keys):
                return
        hw_lbl = _accel_label(hardware or "GPU")
        hw_voice = _accel_voice(hardware or "GPU")
        self.alerts.emit(
            kind="released",
            title="Colab 算力已释放停用",
            body=f"{acc} 的 {hw_lbl} 已释放，不再计费。",
            voice_text=f"{acc}，{hw_voice}已释放",
            enable_notify=en_n,
            enable_voice=en_v,
        )

    def suppress_session_alerts(self, account_id: str, session_name: str, endpoint: str = "") -> None:
        """Suppress acquired/released alerts for surplus sessions auto-dropped in aggregate races."""
        now = time.time()
        keys = [f"nm:{account_id}:{session_name}"]
        if endpoint:
            keys.append(f"ep:{endpoint}")
        with self.lock:
            for k in keys:
                self._dedup_acquired[k] = now
                self._dedup_released[k] = now

    def on_gpu_acquired(self, account_id: str, session_name: str, hardware: str, endpoint: str = "") -> None:
        with self.lock:
            acc_short = _account_short(self.cfg, account_id)
        self.idle_guard.note_acquired(account_id, acc_short, session_name, hardware, endpoint=endpoint)
        self._emit_acquired_alert(account_id, session_name, hardware, endpoint=endpoint)
        with self.lock:
            self.selected_session_key = f"{account_id}:{session_name}"
        self.trigger_refresh()

    def _emit_idle_warning_alert(self, entry: dict, timeout_minutes: int) -> None:
        with self.lock:
            en_n = bool(self.cfg.get("notify_enabled", True))
            en_v = bool(self.cfg.get("voice_enabled", True))
        acc = str(entry.get("account_short") or entry.get("account_id") or "")
        hw_code = str(entry.get("hardware") or "GPU")
        hw_lbl = _accel_label(hw_code)
        hw_voice = _accel_voice(hw_code)
        rem_min = max(1, int(round(float(entry.get("remaining_sec") or 0) / 60.0)))
        self.alerts.emit(
            kind="idle_warn",
            title="Colab 算力即将闲置自动释放",
            body=f"{acc} 的 {hw_lbl} 已接近 {timeout_minutes} 分钟无操作，约 {rem_min} 分钟后自动关闭释放。如仍需使用请执行操作或在看板点击「重置计时」。",
            voice_text=f"{acc}，{hw_voice}即将闲置自动释放",
            enable_notify=en_n,
            enable_voice=en_v,
        )

    def _emit_idle_stopped_alert(self, session: SessionInfo, timeout_minutes: int) -> None:
        with self.lock:
            en_n = bool(self.cfg.get("notify_enabled", True))
            en_v = bool(self.cfg.get("voice_enabled", True))
            dedup_keys = [f"ep:{session.endpoint}" if session.endpoint else "", f"nm:{session.account_id}:{session.name}"]
            if not self._should_announce(self._dedup_released, dedup_keys):
                return
        hw_lbl = _accel_label(session.hardware or "GPU")
        hw_voice = _accel_voice(session.hardware or "GPU")
        self.alerts.emit(
            kind="released",
            title="Colab 闲置超时已自动释放",
            body=f"{session.account_short} 的 {hw_lbl}（{session.name}）连续 {timeout_minutes} 分钟无操作，已自动关闭并停止计费。",
            voice_text=f"{session.account_short}，{hw_voice}闲置自动释放",
            enable_notify=en_n,
            enable_voice=en_v,
        )

    def _verify_and_auto_stop_session(
        self,
        cfg_copy: dict,
        session: SessionInfo,
        timeout_minutes: int,
        log_path: str,
        already_verified_tel: dict | None = None,
    ) -> None:
        timeout_sec = float(_clamp_idle_minutes(timeout_minutes) * 60)
        cli_ts, cli_reason = _read_cli_history_activity(session.name)
        if self.idle_guard.record_cli_activity(session, cli_ts, cli_reason):
            self.idle_guard.mark_stop_aborted(session)
            return

        k_info = _inspect_remote_kernel_activity(cfg_copy, session, timeout=7.0)
        if k_info.get("gone"):
            self.idle_guard.mark_stop_aborted(session, "远端会话已结束")
            self.trigger_refresh()
            return
        if self.idle_guard.record_kernel_activity(session, k_info):
            self.idle_guard.mark_stop_aborted(session)
            return

        has_rt = bool(k_info.get("has_runtime_info"))
        if has_rt:
            if not k_info.get("ok"):
                self.idle_guard.mark_stop_aborted(session, f"复核失败已暂缓：{k_info.get('error') or '连接异常'}")
                return
            tel = already_verified_tel
            if tel is None:
                tel, tel_err = fetch_session_telemetry(cfg_copy, session, log_path)
                if tel is None:
                    self.idle_guard.mark_stop_aborted(session, f"复核失败已暂缓：{tel_err or '遥测异常'}")
                    return
            if self.idle_guard.record_telemetry(session, tel, timeout_sec):
                self.idle_guard.mark_stop_aborted(session)
                return

        cli_ts2, cli_reason2 = _read_cli_history_activity(session.name)
        if self.idle_guard.record_cli_activity(session, cli_ts2, cli_reason2):
            self.idle_guard.mark_stop_aborted(session)
            return

        with self.lock:
            still_enabled = bool(self.cfg.get("auto_stop_idle_enabled", True))
            cur_mins = _clamp_idle_minutes(self.cfg.get("auto_stop_idle_minutes", DEFAULT_AUTO_STOP_IDLE_MINUTES))
            still_live = session.key in self.sessions_by_key
        if not still_enabled or not still_live:
            self.idle_guard.mark_stop_aborted(session)
            return

        snap = self.idle_guard.snapshot(enabled=True, timeout_minutes=cur_mins)
        s_info = snap["sessions"].get(session.key)
        if not s_info or float(s_info["remaining_sec"]) > 0:
            self.idle_guard.mark_stop_aborted(session)
            return

        ok, msg = stop_remote_session(cfg_copy, session)
        if ok:
            self._mark_manual_stop(session)
            self.idle_guard.mark_stop_completed(session, cur_mins)
            self._emit_idle_stopped_alert(session, cur_mins)
            with self.lock:
                self.state["status_level"] = "warn"
                self.state["status_text"] = f"已自动释放闲置算力：{session.account_short} · {session.name}（连续 {cur_mins} 分钟无操作）"
            self.trigger_refresh()
        else:
            self.idle_guard.mark_stop_aborted(session, f"自动释放失败：{msg[:80]}")

    def _run_idle_guard_cycle(
        self,
        cfg_copy: dict,
        all_sessions: list[SessionInfo],
        selected_session: SessionInfo | None,
        selected_telemetry: dict | None,
        log_path: str,
    ) -> None:
        enabled = bool(cfg_copy.get("auto_stop_idle_enabled", True))
        timeout_mins = _clamp_idle_minutes(cfg_copy.get("auto_stop_idle_minutes", DEFAULT_AUTO_STOP_IDLE_MINUTES))
        timeout_sec = float(timeout_mins * 60)

        self.idle_guard.sync_sessions(all_sessions)
        if not all_sessions or not enabled:
            return

        by_key = {s.key: s for s in all_sessions}
        for s in all_sessions:
            cli_ts, cli_reason = _read_cli_history_activity(s.name)
            self.idle_guard.record_cli_activity(s, cli_ts, cli_reason)

            is_selected = bool(selected_session and s.key == selected_session.key)
            if is_selected:
                k_info = _inspect_remote_kernel_activity(cfg_copy, s, timeout=6.0)
                if not k_info.get("gone"):
                    self.idle_guard.record_kernel_activity(s, k_info)
                if selected_telemetry is not None:
                    self.idle_guard.record_telemetry(s, selected_telemetry, timeout_sec)
            elif self.idle_guard.needs_bg_probe(s, timeout_sec):
                k_info = _inspect_remote_kernel_activity(cfg_copy, s, timeout=6.0)
                if not k_info.get("gone"):
                    k_active = self.idle_guard.record_kernel_activity(s, k_info)
                    if not k_active and k_info.get("has_runtime_info") and k_info.get("ok"):
                        bg_tel, _ = fetch_session_telemetry(cfg_copy, s, log_path)
                        if bg_tel is not None:
                            self.idle_guard.record_telemetry(s, bg_tel, timeout_sec)

        warn_list, stop_list = self.idle_guard.evaluate(enabled=enabled, timeout_minutes=timeout_mins)
        for w in warn_list:
            self._emit_idle_warning_alert(w, timeout_mins)
        for st_entry in stop_list:
            sess = by_key.get(st_entry["session_key"])
            if not sess:
                continue
            pre_tel = selected_telemetry if (selected_session and sess.key == selected_session.key) else None
            threading.Thread(
                target=self._verify_and_auto_stop_session,
                args=(cfg_copy, sess, timeout_mins, log_path, pre_tel),
                daemon=True,
            ).start()

    def _mark_manual_stop(self, sess: SessionInfo) -> None:
        now = time.time()
        with self.lock:
            expired = [ep for ep, ts in self._manually_stopped_eps.items() if now - ts > 180.0]
            for ep in expired:
                self._manually_stopped_eps.pop(ep, None)
            if sess.endpoint:
                self._manually_stopped_eps[sess.endpoint] = now
                self._missing_session_streaks.get(sess.account_id, {}).pop(sess.endpoint, None)

    def _reconcile_account_snapshot(
        self, raw: AccountSnapshot
    ) -> tuple[AccountSnapshot, list[SessionInfo], list[SessionInfo], bool]:
        """Stabilize raw account snapshot against transient connection blips and debounce GPU releases.

        Returns (effective_snap, acquired_events, released_events, need_fast_recheck).
        """
        acc_id = raw.account_id
        acquired_events: list[SessionInfo] = []
        released_events: list[SessionInfo] = []
        need_fast_recheck = False
        now = time.time()

        with self.lock:
            # Purge expired manual-stop markers
            expired = [ep for ep, ts in self._manually_stopped_eps.items() if now - ts > 180.0]
            for ep in expired:
                self._manually_stopped_eps.pop(ep, None)

            if not raw.enabled:
                self._acc_fail_streak.pop(acc_id, None)
                self._missing_session_streaks.pop(acc_id, None)
                self._known_sessions.pop(acc_id, None)
                self._last_good_snaps.pop(acc_id, None)
                self._seen_accounts.discard(acc_id)
                return raw, acquired_events, released_events, False

            prev_good = self._last_good_snaps.get(acc_id)
            prev_known = self._known_sessions.get(acc_id, {})

            # Case 1: Both usage AND sessions succeeded cleanly (authoritative snapshot)
            if raw.ok and raw.sessions_ok:
                self._acc_fail_streak[acc_id] = 0
                cur_map = {s.endpoint: s for s in raw.sessions}
                miss_map = self._missing_session_streaks.setdefault(acc_id, {})

                if acc_id not in self._seen_accounts:
                    self._seen_accounts.add(acc_id)
                    self._known_sessions[acc_id] = dict(cur_map)
                    miss_map.clear()
                    self._last_good_snaps[acc_id] = raw.clone()
                    return raw, acquired_events, released_events, False

                for ep, sess in cur_map.items():
                    miss_map.pop(ep, None)
                    if ep not in prev_known:
                        acquired_events.append(sess)

                held_sessions: list[SessionInfo] = []
                new_known = dict(cur_map)
                billing_active = (
                    raw.active_assignments > len(cur_map)
                    or (len(cur_map) == 0 and (raw.usage_rate or 0.0) > 0.01)
                )

                for ep, prev_sess in prev_known.items():
                    if ep in cur_map:
                        continue
                    if ep in self._manually_stopped_eps:
                        miss_map.pop(ep, None)
                        self._manually_stopped_eps.pop(ep, None)
                        continue
                    if billing_active:
                        # Billing/assignments still active: never treat as released
                        held_sessions.append(prev_sess)
                        new_known[ep] = prev_sess
                        need_fast_recheck = True
                        continue
                    misses = miss_map.get(ep, 0) + 1
                    miss_map[ep] = misses
                    if misses < RELEASE_CONFIRM_MISSES:
                        held_sessions.append(prev_sess)
                        new_known[ep] = prev_sess
                        need_fast_recheck = True
                    else:
                        miss_map.pop(ep, None)
                        released_events.append(prev_sess)

                self._known_sessions[acc_id] = new_known
                if held_sessions:
                    eff = raw.clone()
                    eff.sessions = list(raw.sessions) + held_sessions
                    eff.sessions_ok = False
                    eff.stale = True
                    eff.stale_reason = (
                        "计费仍活跃，正在重新同步会话列表..."
                        if billing_active
                        else "检测到短暂离线波动，正在二次确认..."
                    )
                    # Keep fresh balance/rate while preserving active sessions in last_good
                    lg = eff.clone()
                    lg.stale = False
                    lg.stale_reason = ""
                    self._last_good_snaps[acc_id] = lg
                    return eff, acquired_events, released_events, need_fast_recheck

                self._last_good_snaps[acc_id] = raw.clone()
                return raw, acquired_events, released_events, False

            # Case 2: usage succeeded, but sessions failed or contradicted active billing
            if raw.ok and not raw.sessions_ok:
                streak = self._acc_fail_streak.get(acc_id, 0) + 1
                self._acc_fail_streak[acc_id] = streak
                eff = raw.clone()
                carried = list(prev_known.values()) if prev_known else (
                    list(prev_good.sessions) if (prev_good and prev_good.sessions) else []
                )
                if carried:
                    # Merge any newly parsed sessions with carried-forward ones (dedup by endpoint)
                    merged_by_ep = {s.endpoint: s for s in carried}
                    for s in raw.sessions:
                        merged_by_ep[s.endpoint] = s
                    eff.sessions = list(merged_by_ep.values())
                eff.sessions_ok = False
                eff.stale = True
                eff.consecutive_errors = streak
                eff.stale_reason = raw.error or "会话查询短暂波动，已保留在线状态并自动重连"
                has_active_gpu = bool(eff.sessions) or raw.active_assignments > 0 or (raw.usage_rate or 0.0) > 0.01
                need_fast_recheck = has_active_gpu and (streak <= 2)
                # Keep fresh balance/rate in last_good while preserving sessions
                lg = eff.clone()
                lg.stale = False
                lg.stale_reason = ""
                lg.consecutive_errors = 0
                self._last_good_snaps[acc_id] = lg
                return eff, acquired_events, released_events, need_fast_recheck

            # Case 3: usage failed (transient proxy/TLS/timeout error)
            streak = self._acc_fail_streak.get(acc_id, 0) + 1
            self._acc_fail_streak[acc_id] = streak
            if prev_good is not None:
                eff = prev_good.clone()
                if prev_known:
                    eff.sessions = list(prev_known.values())
                elif raw.sessions_ok and raw.sessions:
                    eff.sessions = list(raw.sessions)
                eff.ok = True
                eff.sessions_ok = False
                eff.stale = True
                eff.consecutive_errors = streak
                eff.error = raw.error
                eff.stale_reason = raw.error or "连接短暂波动，已保留上次状态并自动重连"
                need_fast_recheck = (streak == 1) and bool(eff.sessions)
                return eff, acquired_events, released_events, need_fast_recheck

            eff = raw.clone()
            eff.consecutive_errors = streak
            return eff, acquired_events, released_events, False

    def _loop(self) -> None:
        time.sleep(0.35)
        while not self._stop_event.is_set():
            with self.lock:
                paused = bool(self.state["paused"])
                interval = max(8, int(self.cfg.get("refresh_sec", 20)))
            if not paused:
                self._do_refresh()
            with self.lock:
                fast_recheck = self._pending_confirm_needed
                self._pending_confirm_needed = False
            wait_sec = min(float(interval), FAST_RECHECK_SEC) if fast_recheck else float(interval)
            self._wake_event.clear()
            self._wake_event.wait(timeout=wait_sec)

    def _apply_partial_account(self, raw_snap: AccountSnapshot, account_order: list[str]) -> tuple[AccountSnapshot, bool]:
        eff_snap, acquired_events, released_events, need_fast = self._reconcile_account_snapshot(raw_snap)
        with self.lock:
            self.latest_snaps[eff_snap.account_id] = eff_snap
            self.state["accounts"][eff_snap.account_id] = eff_snap.to_dict()
            all_sess: list[SessionInfo] = []
            for aid in account_order:
                sp = self.latest_snaps.get(aid)
                if sp and sp.enabled:
                    all_sess.extend(sp.sessions)
            self.sessions_by_key = {s.key: s for s in all_sess}
            self.state["all_sessions"] = [s.to_dict() for s in all_sess]
            self.state["updated_at"] = datetime.now().strftime("%H:%M:%S")
        for s in acquired_events:
            self._emit_acquired_alert(s.account_id, s.name, s.hardware, endpoint=s.endpoint)
        for s in released_events:
            self._emit_released_alert(s.account_id, s.name, s.hardware, endpoint=s.endpoint)
        return eff_snap, need_fast

    def _do_refresh(self) -> None:
        with self.lock:
            if self._refresh_in_flight:
                return
            self._refresh_in_flight = True
            self.state["loading"] = True
            self.state["status_level"] = "busy"
            cfg_copy = json.loads(json.dumps(self.cfg, ensure_ascii=False))
            accs = list(cfg_copy.get("accounts", []))
            enabled_accs = [a for a in accs if a.get("enabled", True)]
            account_order = [a["id"] for a in accs]
            self.state["account_order"] = account_order
            # Remove deleted accounts from live map & stabilization state
            for stale in list(self.state["accounts"].keys()):
                if stale not in account_order:
                    self.state["accounts"].pop(stale, None)
                    self.latest_snaps.pop(stale, None)
                    self._last_good_snaps.pop(stale, None)
                    self._acc_fail_streak.pop(stale, None)
                    self._missing_session_streaks.pop(stale, None)
                    self._known_sessions.pop(stale, None)
                    self._seen_accounts.discard(stale)
            self.state["status_text"] = f"正在并发同步 {len(enabled_accs)} 个账号状态..."
            prev_key = self.selected_session_key
            log_path = str(cfg_copy.get("log_path") or "auto")

        t0 = time.monotonic()
        try:
            raw_results: dict[str, AccountSnapshot] = {}
            results: dict[str, AccountSnapshot] = {}
            any_fast_recheck = False
            for a in accs:
                if not a.get("enabled", True):
                    sp = AccountSnapshot(a["id"], _account_title(a), str(a.get("short_name") or a["id"]), str(a.get("auth_type", "adc")), False, error="已停用")
                    raw_results[a["id"]] = sp
                    eff, _ = self._apply_partial_account(sp, account_order)
                    results[a["id"]] = eff

            if enabled_accs:
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(MAX_ACCOUNTS, len(enabled_accs))) as ex:
                    fut_map = {}
                    adc_idx = 0
                    for a in enabled_accs:
                        # Gently stagger ADC accounts to avoid simultaneous oauth2 /token TLS bursts
                        stagger = 0.0
                        if str(a.get("auth_type", "adc")).lower() == "adc":
                            stagger = adc_idx * 0.18
                            adc_idx += 1
                        fut_map[ex.submit(fetch_account_snapshot, cfg_copy, a, stagger)] = a
                    for fut in concurrent.futures.as_completed(fut_map):
                        a = fut_map[fut]
                        aid = a["id"]
                        try:
                            snap = fut.result()
                        except Exception as exc:
                            snap = AccountSnapshot(aid, _account_title(a), str(a.get("short_name") or aid), ok=False, error=str(exc))
                        raw_results[aid] = snap
                        eff, need_fast = self._apply_partial_account(snap, account_order)
                        results[aid] = eff
                        if need_fast:
                            any_fast_recheck = True

            all_sessions: list[SessionInfo] = []
            for aid in account_order:
                sp = results.get(aid)
                if sp and sp.enabled:
                    all_sessions.extend(sp.sessions)

            target = None
            if prev_key:
                for s in all_sessions:
                    if s.key == prev_key:
                        target = s
                        break
            if target is None and all_sessions:
                target = all_sessions[0]

            now_str = datetime.now().strftime("%H:%M:%S")
            with self.lock:
                self._pending_confirm_needed = any_fast_recheck
                self.selected_session_key = target.key if target else None
                self.state["selected_session_key"] = self.selected_session_key
                self.state["history"] = self._history_snapshot(self.selected_session_key)
                self.state["updated_at"] = now_str
                # Only persist genuinely fresh (non-stale) snapshots to cache
                fresh_ok_snaps = {
                    aid: sp.to_dict()
                    for aid, sp in results.items()
                    if sp.ok and raw_results.get(aid) and raw_results[aid].ok
                }
                if fresh_ok_snaps:
                    self._save_accounts_cache(fresh_ok_snaps, now_str)
                if target is None:
                    self.state["telemetry"] = None
                    self._telemetry_session_key = None
                    self.state["telemetry_error"] = ""
                    raw_ok_cnt = sum(1 for sp in raw_results.values() if sp.enabled and sp.ok)
                    any_stale_ok = any(sp.enabled and sp.ok and sp.stale for sp in results.values())
                    max_err_streak = max((sp.consecutive_errors for sp in results.values() if sp.enabled), default=0)
                    dt = time.monotonic() - t0
                    if raw_ok_cnt > 0:
                        self.state["status_level"] = "warn" if any_stale_ok else "ok"
                        self.state["status_text"] = (
                            f"{raw_ok_cnt}/{len(enabled_accs)} 账号在线 · 部分账号连接波动重连中 ({dt:.1f}s)"
                            if any_stale_ok
                            else f"{raw_ok_cnt}/{len(enabled_accs)} 账号在线 · 当前无运行中的 GPU 会话 ({dt:.1f}s)"
                        )
                    elif any_stale_ok and max_err_streak < 3:
                        self.state["status_level"] = "warn"
                        self.state["status_text"] = f"连接短暂波动，已保留上次状态并自动重连 ({dt:.1f}s)"
                    else:
                        self.state["status_level"] = "err"
                        self.state["status_text"] = "账号查询失败，请检查代理或凭据路径"
                    self.ledger.update(results, None, None)
                    self.state["ledger"] = self.ledger.payload(accs)
                else:
                    if self._telemetry_session_key != target.key:
                        self.state["telemetry"] = None
                    self.state["status_text"] = f"账号已更新 · 正在采集 {target.label} 遥测..."

            if target is not None:
                telemetry, tel_err = fetch_session_telemetry(cfg_copy, target, log_path)
                now_str = datetime.now().strftime("%H:%M:%S")
                dt = time.monotonic() - t0
                with self.lock:
                    self.state["updated_at"] = now_str
                    self.state["telemetry_error"] = tel_err
                    target_acc_snap = results.get(target.account_id)
                    target_stale = bool(target_acc_snap and target_acc_snap.stale)
                    if telemetry:
                        # Live telemetry proves the remote runtime is alive: clear any pending release miss counter
                        self._missing_session_streaks.get(target.account_id, {}).pop(target.endpoint, None)
                        self.state["telemetry"] = telemetry
                        self._telemetry_session_key = target.key
                        gpu = telemetry.get("gpu") or {}
                        ug = gpu.get("util_gpu")
                        mu = gpu.get("mem_used_mib")
                        mt = gpu.get("mem_total_mib")
                        vram_pct = round(100.0 * mu / mt, 1) if (mu is not None and mt) else None
                        pw = gpu.get("power_draw_w")
                        tc = gpu.get("temp_c")
                        hbuf = self._get_hist_buf(target.key)
                        hbuf["labels"].append(now_str)
                        hbuf["gpu_util"].append(ug if ug is not None else 0.0)
                        hbuf["vram_pct"].append(vram_pct if vram_pct is not None else 0.0)
                        hbuf["power_w"].append(pw if pw is not None else 0.0)
                        hbuf["temp_c"].append(tc if tc is not None else 0.0)
                        self.state["status_level"] = "warn" if (target_stale and target_acc_snap.consecutive_errors >= 2) else "ok"
                        self.state["status_text"] = (
                            f"监控正常 (连接波动校验中) · {target.label} ({dt:.1f}s)"
                            if target_stale
                            else f"监控正常 · {target.label} ({dt:.1f}s)"
                        )
                    else:
                        self.state["status_level"] = "warn"
                        if target_stale:
                            self.state["status_text"] = f"连接短暂波动，已保留上次监控数据并自动重连 ({tel_err or '遥测重试中'})"
                        else:
                            self.state["status_text"] = tel_err or "遥测超时，下轮自动重试"
                    self.ledger.update(results, target, telemetry)
                    self.state["history"] = self._history_snapshot(target.key)
                    self.state["ledger"] = self.ledger.payload(accs)

            self._run_idle_guard_cycle(
                cfg_copy,
                all_sessions,
                target,
                telemetry if target is not None else None,
                log_path,
            )
        finally:
            with self.lock:
                self.state["loading"] = False
                self._refresh_in_flight = False

    def get_state(self) -> dict:
        with self.lock:
            snap = json.loads(json.dumps(self.state, ensure_ascii=False))
            snap["server_url"] = self.server_url
            snap["app_version"] = APP_VERSION
            auto_en = bool(self.cfg.get("auto_stop_idle_enabled", True))
            auto_min = _clamp_idle_minutes(self.cfg.get("auto_stop_idle_minutes", DEFAULT_AUTO_STOP_IDLE_MINUTES))
        snap["requester"] = self.requester.snapshot()
        snap["alerts"] = self.alerts.snapshot()
        snap["auto_stop"] = self.idle_guard.snapshot(enabled=auto_en, timeout_minutes=auto_min)
        return snap

    def trigger_refresh(self) -> dict:
        self._wake_event.set()
        threading.Thread(target=self._do_refresh, daemon=True).start()
        return {"ok": True}

    def toggle_pause(self) -> dict:
        with self.lock:
            self.state["paused"] = not bool(self.state["paused"])
            paused = self.state["paused"]
            if paused:
                self.state["status_level"] = "warn"
                self.state["status_text"] = "已暂停自动刷新"
        if not paused:
            self._wake_event.set()
        return {"paused": paused}

    def set_interval(self, seconds: int) -> dict:
        sec = max(8, min(300, int(seconds)))
        with self.lock:
            self.cfg["refresh_sec"] = sec
            self.state["settings"] = json.loads(json.dumps(self.cfg, ensure_ascii=False))
            save_settings(self.cfg)
        self._wake_event.set()
        return {"refresh_sec": sec}

    def set_log_path(self, log_path: str) -> dict:
        lp = (log_path or "auto").strip() or "auto"
        with self.lock:
            self.cfg["log_path"] = lp
            self.state["settings"] = json.loads(json.dumps(self.cfg, ensure_ascii=False))
            save_settings(self.cfg)
        self.trigger_refresh()
        return {"log_path": lp}

    def set_alert_config(self, voice_enabled: bool | None = None, notify_enabled: bool | None = None) -> dict:
        with self.lock:
            if voice_enabled is not None:
                self.cfg["voice_enabled"] = bool(voice_enabled)
            if notify_enabled is not None:
                self.cfg["notify_enabled"] = bool(notify_enabled)
            self.state["settings"] = json.loads(json.dumps(self.cfg, ensure_ascii=False))
            save_settings(self.cfg)
            return {
                "ok": True,
                "voice_enabled": self.cfg["voice_enabled"],
                "notify_enabled": self.cfg["notify_enabled"],
            }

    def set_auto_stop_config(
        self,
        enabled: bool | None = None,
        minutes: int | float | None = None,
        reset_timer: bool = False,
    ) -> dict:
        just_enabled = False
        prev_mins = DEFAULT_AUTO_STOP_IDLE_MINUTES
        new_mins = DEFAULT_AUTO_STOP_IDLE_MINUTES
        with self.lock:
            prev_enabled = bool(self.cfg.get("auto_stop_idle_enabled", True))
            prev_mins = _clamp_idle_minutes(self.cfg.get("auto_stop_idle_minutes", DEFAULT_AUTO_STOP_IDLE_MINUTES))
            new_mins = prev_mins
            if enabled is not None:
                self.cfg["auto_stop_idle_enabled"] = bool(enabled)
                just_enabled = (not prev_enabled) and bool(enabled)
            if minutes is not None:
                new_mins = _clamp_idle_minutes(minutes)
                self.cfg["auto_stop_idle_minutes"] = new_mins
            self.state["settings"] = json.loads(json.dumps(self.cfg, ensure_ascii=False))
            save_settings(self.cfg)
            res = {
                "ok": True,
                "auto_stop_idle_enabled": self.cfg["auto_stop_idle_enabled"],
                "auto_stop_idle_minutes": self.cfg["auto_stop_idle_minutes"],
            }
        reset_count = 0
        if just_enabled or reset_timer:
            reset_count = self.idle_guard.reset_timer("")
        elif new_mins != prev_mins:
            self.idle_guard.on_timeout_changed(prev_mins, new_mins)
        if reset_timer:
            res["reset_count"] = reset_count
        return res

    def reset_auto_stop_timer(self, session_key: str = "") -> dict:
        count = self.idle_guard.reset_timer(str(session_key or "").strip())
        return {"ok": True, "reset_count": count}

    def test_alert(self, kind: str = "acquired", account_id: str | None = None, gpu: str | None = None) -> dict:
        with self.lock:
            en_n = bool(self.cfg.get("notify_enabled", True))
            en_v = bool(self.cfg.get("voice_enabled", True))
            acc = _account_short(self.cfg, account_id or self.cfg.get("req_account", "acc1"))
            hw_code = str(gpu or self.cfg.get("req_gpu", "A100")).upper()
        hw_lbl = _accel_label(hw_code)
        hw_voice = _accel_voice(hw_code)
        if kind == "released":
            self.alerts.emit(
                kind="released",
                title="Colab 算力已释放停用",
                body=f"{acc} 的 {hw_lbl} 已释放，不再计费。",
                voice_text=f"{acc}，{hw_voice}已释放",
                enable_notify=en_n,
                enable_voice=en_v,
            )
        else:
            self.alerts.emit(
                kind="acquired",
                title="Colab 算力已申请成功",
                body=f"{acc} 已申请到 {hw_lbl}。",
                voice_text=f"{acc}，{hw_voice}申请成功",
                enable_notify=en_n,
                enable_voice=en_v,
            )
        return {"ok": True}

    def open_in_browser(self) -> dict:
        if self.server_url:
            try:
                webbrowser.open(self.server_url)
                return {"ok": True, "url": self.server_url}
            except Exception as exc:
                return {"ok": False, "message": str(exc)}
        return {"ok": False, "message": "本地服务未就绪"}

    def select_session(self, key: str) -> dict:
        with self.lock:
            if key in self.sessions_by_key and key != self.selected_session_key:
                self.selected_session_key = key
                self.state["selected_session_key"] = key
                self.state["history"] = self._history_snapshot(key)
        self.trigger_refresh()
        return {"selected": key}

    def save_user_settings(self, updated: dict) -> dict:
        just_enabled = False
        prev_mins = DEFAULT_AUTO_STOP_IDLE_MINUTES
        new_mins = DEFAULT_AUTO_STOP_IDLE_MINUTES
        with self.lock:
            prev_enabled = bool(self.cfg.get("auto_stop_idle_enabled", True))
            prev_mins = _clamp_idle_minutes(self.cfg.get("auto_stop_idle_minutes", DEFAULT_AUTO_STOP_IDLE_MINUTES))
            new_mins = prev_mins
            for k in ("colab_exe", "log_path"):
                if k in updated and isinstance(updated[k], str) and updated[k].strip():
                    self.cfg[k] = updated[k].strip()
            if "auto_stop_idle_enabled" in updated and updated["auto_stop_idle_enabled"] is not None:
                new_en = bool(updated["auto_stop_idle_enabled"])
                just_enabled = (not prev_enabled) and new_en
                self.cfg["auto_stop_idle_enabled"] = new_en
            if "auto_stop_idle_minutes" in updated and updated["auto_stop_idle_minutes"] is not None:
                new_mins = _clamp_idle_minutes(updated["auto_stop_idle_minutes"])
                self.cfg["auto_stop_idle_minutes"] = new_mins
            if isinstance(updated.get("accounts"), list) and len(updated["accounts"]) > 0:
                norm_accs = _normalize_accounts(updated["accounts"])
                self.cfg["accounts"] = norm_accs
                self.state["account_order"] = [a["id"] for a in norm_accs]
                for a in norm_accs:
                    if a["id"] not in self.state["accounts"]:
                        sp = AccountSnapshot(a["id"], _account_title(a), a["short_name"], a["auth_type"], a["enabled"])
                        self.latest_snaps[a["id"]] = sp
                        self.state["accounts"][a["id"]] = sp.to_dict()
            self.state["settings"] = json.loads(json.dumps(self.cfg, ensure_ascii=False))
            self.state["ledger"] = self.ledger.payload(self.cfg["accounts"])
            save_settings(self.cfg)
        if just_enabled:
            self.idle_guard.reset_timer("")
        elif new_mins != prev_mins:
            self.idle_guard.on_timeout_changed(prev_mins, new_mins)
        self.trigger_refresh()
        return {"ok": True, "settings": self.state["settings"]}

    def stop_session(self, key: str) -> dict:
        with self.lock:
            sess = self.sessions_by_key.get(key)
            cfg_copy = json.loads(json.dumps(self.cfg, ensure_ascii=False))
        if not sess:
            return {"ok": False, "message": "未找到对应的活跃会话"}
        ok, msg = stop_remote_session(cfg_copy, sess)
        if ok:
            self._mark_manual_stop(sess)
            self._emit_released_alert(sess.account_id, sess.name, sess.hardware, endpoint=sess.endpoint)
        self.trigger_refresh()
        return {"ok": ok, "message": msg, "label": sess.label}

    def stop_all_sessions(self) -> dict:
        with self.lock:
            sessions = list(self.sessions_by_key.values())
            cfg_copy = json.loads(json.dumps(self.cfg, ensure_ascii=False))
        if not sessions:
            return {"ok": True, "stopped": 0, "failed": 0}
        stopped = 0
        failed = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(sessions))) as ex:
            futs = [(ex.submit(stop_remote_session, cfg_copy, s), s) for s in sessions]
            for fut, s in futs:
                try:
                    ok, _ = fut.result()
                except Exception:
                    ok = False
                if ok:
                    stopped += 1
                    self._mark_manual_stop(s)
                    self._emit_released_alert(s.account_id, s.name, s.hardware, endpoint=s.endpoint)
                else:
                    failed += 1
        self.trigger_refresh()
        return {"ok": failed == 0, "stopped": stopped, "failed": failed}

    def clear_ended_history(self) -> dict:
        with self.lock:
            removed = self.ledger.clear_ended()
            self.state["ledger"] = self.ledger.payload(self.cfg["accounts"])
        return {"ok": True, "removed": removed}

    def browse_file(self) -> str:
        if self.window is None:
            return ""
        try:
            res = self.window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False)
            if res and len(res) > 0:
                return str(res[0])
        except Exception:
            pass
        return ""

    def export_history_csv(self) -> dict:
        if self.window is None:
            return {"ok": False, "message": "窗口未就绪"}
        try:
            default_name = f"colab_usage_history_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
            res = self.window.create_file_dialog(
                webview.SAVE_DIALOG,
                save_filename=default_name,
                file_types=("CSV 表格 (*.csv)",),
            )
            if not res:
                return {"ok": False, "cancelled": True}
            dst = Path(res[0] if isinstance(res, (list, tuple)) else res)
            if dst.suffix.lower() != ".csv":
                dst = dst.with_suffix(".csv")
            with self.lock:
                n = self.ledger.export_csv(dst)
            return {"ok": True, "path": str(dst), "rows": n}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}


class DialogBridge:
    """Minimal js_api used ONLY for native OS open/save file dialogs (zero polling traffic)."""

    def __init__(self, backend: MonitorBackend) -> None:
        self._b = backend

    def browse_file(self) -> str:
        return self._b.browse_file()

    def export_history_csv(self) -> dict:
        return self._b.export_history_csv()


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_local_server(backend: MonitorBackend) -> tuple[ThreadedHTTPServer, int]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, obj: dict, status: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                val = json.loads(raw)
                return val if isinstance(val, dict) else {}
            except Exception:
                return {}

        def do_GET(self):
            if self.path == "/" or self.path.startswith("/?"):
                body = HTML_UI.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/state"):
                self._send_json(backend.get_state())
            elif self.path.startswith("/api/update/status"):
                self._send_json(backend.updater.status())
            else:
                self.send_error(404)

        def do_POST(self):
            data = self._read_json()
            if self.path == "/api/refresh":
                self._send_json(backend.trigger_refresh())
            elif self.path == "/api/toggle_pause":
                self._send_json(backend.toggle_pause())
            elif self.path == "/api/set_interval":
                self._send_json(backend.set_interval(int(data.get("seconds", 20))))
            elif self.path == "/api/set_log_path":
                self._send_json(backend.set_log_path(str(data.get("log_path", "auto"))))
            elif self.path == "/api/select_session":
                self._send_json(backend.select_session(str(data.get("key", ""))))
            elif self.path == "/api/save_settings":
                self._send_json(backend.save_user_settings(data))
            elif self.path == "/api/stop_session":
                self._send_json(backend.stop_session(str(data.get("key", ""))))
            elif self.path == "/api/stop_all_sessions":
                self._send_json(backend.stop_all_sessions())
            elif self.path == "/api/clear_ended":
                self._send_json(backend.clear_ended_history())
            elif self.path == "/api/open_browser":
                self._send_json(backend.open_in_browser())
            elif self.path == "/api/alerts/config":
                self._send_json(
                    backend.set_alert_config(
                        voice_enabled=data.get("voice_enabled"),
                        notify_enabled=data.get("notify_enabled"),
                    )
                )
            elif self.path == "/api/auto_stop/config":
                self._send_json(
                    backend.set_auto_stop_config(
                        enabled=data.get("enabled"),
                        minutes=data.get("minutes"),
                        reset_timer=bool(data.get("reset_timer", False)),
                    )
                )
            elif self.path == "/api/auto_stop/reset":
                self._send_json(backend.reset_auto_stop_timer(str(data.get("key", ""))))
            elif self.path == "/api/alerts/test":
                self._send_json(
                    backend.test_alert(
                        kind=str(data.get("kind", "acquired")),
                        account_id=data.get("account_id"),
                        gpu=data.get("gpu"),
                    )
                )
            elif self.path == "/api/requester/add":
                self._send_json(
                    backend.requester.add_task(
                        account_id=str(data.get("account_id", "acc1")),
                        gpu=str(data.get("gpu", "A100")),
                        interval_sec=int(data.get("interval_sec", 120)),
                        session_name=str(data.get("session_name", "")),
                        mode=str(data.get("mode", "loop")),
                        high_mem=bool(data.get("high_mem", False)),
                        aggregate=bool(data.get("aggregate", False)),
                        account_ids=data.get("account_ids") if isinstance(data.get("account_ids"), list) else None,
                    )
                )
            elif self.path == "/api/requester/stop_task":
                self._send_json(backend.requester.stop_task(str(data.get("task_id", ""))))
            elif self.path == "/api/requester/retry_task":
                self._send_json(backend.requester.retry_task(str(data.get("task_id", ""))))
            elif self.path == "/api/requester/remove_task":
                self._send_json(backend.requester.remove_task(str(data.get("task_id", ""))))
            elif self.path == "/api/requester/stop_all":
                self._send_json(backend.requester.stop_all(silent=False))
            elif self.path == "/api/requester/clear_logs":
                self._send_json(backend.requester.clear_logs())
            elif self.path == "/api/update/check":
                self._send_json(backend.updater.check_for_update())
            elif self.path == "/api/update/apply":
                self._send_json(backend.updater.start_download_and_apply())
            elif self.path == "/api/update/open_page":
                self._send_json(backend.updater.open_release_page())
            else:
                self.send_error(404)

    try:
        srv = ThreadedHTTPServer(("127.0.0.1", PREFERRED_PORT), Handler)
    except OSError:
        srv = ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    backend.server_url = f"http://127.0.0.1:{port}/"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


HTML_UI = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Colab Pro 算力监控看板</title>
<style>
  :root {
    --bg-canvas: linear-gradient(145deg, #F5F7FB 0%, #EDF2F8 52%, #F3F6FA 100%);
    --glass-surface: rgba(255, 255, 255, 0.80);
    --glass-surface-strong: rgba(255, 255, 255, 0.96);
    --glass-sub: rgba(241, 245, 249, 0.74);
    --glass-pill: rgba(255, 255, 255, 0.90);
    --glass-rim: linear-gradient(135deg, rgba(255,255,255,1) 0%, rgba(255,255,255,0.68) 45%, rgba(203,213,225,0.45) 100%);
    --glass-shadow: 0 8px 26px rgba(15, 23, 42, 0.055), 0 1px 2px rgba(15, 23, 42, 0.04), inset 0 1px 0 rgba(255, 255, 255, 0.96);
    --divider: rgba(15, 23, 42, 0.075);

    --text-1: #0F172A;
    --text-2: #475569;
    --text-3: #8A99AE;

    --ios-blue: #007AFF;
    --ios-indigo: #5856D6;
    --ios-green: #16A34A;
    --ios-amber: #D97706;
    --ios-red: #E11D48;
    --ios-teal: #0891B2;

    --radius-card: 22px;
    --radius-pill: 999px;
    --font-ui: "SF Pro Display", "SF Pro Text", "PingFang SC", "Microsoft YaHei UI", -apple-system, sans-serif;
    --font-mono: "SF Mono", "Cascadia Code", "Consolas", monospace;
  }

  * { box-sizing: border-box; margin: 0; padding: 0; user-select: none; }
  html, body {
    width: 100%; height: 100%;
    background: var(--bg-canvas);
    color: var(--text-1);
    font-family: var(--font-ui);
    overflow: hidden;
    -webkit-font-smoothing: antialiased;
  }

  .aurora-bg { position: fixed; inset: 0; z-index: 0; overflow: hidden; pointer-events: none; }
  .orb { position: absolute; border-radius: 50%; filter: blur(110px); }
  .orb-1 { width: 520px; height: 520px; top: -180px; left: -120px; background: rgba(56, 189, 248, 0.15); }
  .orb-2 { width: 540px; height: 540px; top: -140px; right: -120px; background: rgba(129, 140, 248, 0.13); }
  .orb-3 { width: 460px; height: 460px; bottom: -200px; left: 32%; background: rgba(52, 211, 153, 0.11); }

  .app-shell {
    position: relative; z-index: 2;
    height: 100vh; width: 100vw;
    display: flex; flex-direction: column;
    padding: 14px 18px 16px;
    gap: 12px;
    overflow-y: auto;
  }

  .glass {
    position: relative;
    background: var(--glass-surface);
    backdrop-filter: blur(26px) saturate(160%);
    -webkit-backdrop-filter: blur(26px) saturate(160%);
    border-radius: var(--radius-card);
    box-shadow: var(--glass-shadow);
    overflow: hidden;
  }
  .glass::before {
    content: "";
    position: absolute; inset: 0; border-radius: inherit; padding: 1px;
    background: var(--glass-rim);
    -webkit-mask: linear-gradient(#fff 0 0) content-box, linear-gradient(#fff 0 0);
    -webkit-mask-composite: xor;
    mask-composite: exclude;
    pointer-events: none;
    z-index: 3;
  }
  .glass > * { position: relative; z-index: 2; }

  .topbar {
    display: flex; flex-direction: column; gap: 7px;
    padding: 10px 15px 9px; border-radius: 20px; flex-shrink: 0;
  }
  .topbar-main {
    display: flex; align-items: center; justify-content: space-between;
    flex-wrap: wrap; gap: 8px 12px; width: 100%;
  }
  .topbar-sub {
    display: flex; align-items: center; justify-content: space-between;
    flex-wrap: wrap; gap: 6px 12px; width: 100%;
    padding-top: 7px; border-top: 1px solid var(--divider);
  }
  .topbar-status-left { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; min-width: 0; }
  .brand-left { display: flex; align-items: center; flex-wrap: wrap; gap: 9px; min-width: 0; }
  .status-orb {
    width: 10px; height: 10px; border-radius: 50%; flex-shrink: 0;
    background: var(--ios-green); box-shadow: 0 0 0 4px rgba(22, 163, 74, 0.16);
    transition: all 0.3s ease;
  }
  .status-orb.busy { background: var(--ios-blue); box-shadow: 0 0 0 4px rgba(0, 122, 255, 0.18); }
  .status-orb.warn { background: var(--ios-amber); box-shadow: 0 0 0 4px rgba(217, 119, 6, 0.18); }
  .status-orb.err { background: var(--ios-red); box-shadow: 0 0 0 4px rgba(225, 29, 72, 0.18); }

  .brand-title { font-size: 14.5px; font-weight: 700; letter-spacing: -0.2px; white-space: nowrap; }
  .status-chip {
    font-size: 11.5px; color: var(--text-2);
    background: var(--glass-sub); border: 1px solid var(--divider);
    padding: 3.5px 11px; border-radius: var(--radius-pill);
    line-height: 1.35; word-break: break-word;
  }
  .req-live-pill {
    display: none; align-items: center; gap: 6px;
    font-size: 11.5px; font-weight: 600; color: var(--ios-blue);
    background: rgba(0, 122, 255, 0.10); border: 1px solid rgba(0, 122, 255, 0.25);
    padding: 3.5px 11px; border-radius: var(--radius-pill);
    cursor: pointer; white-space: nowrap;
  }
  .req-live-pill.show { display: inline-flex; }
  .pulse-dot {
    width: 7px; height: 7px; border-radius: 50%; background: var(--ios-blue);
    animation: pulseDot 1.4s ease-in-out infinite;
  }
  @keyframes pulseDot {
    0%, 100% { transform: scale(1); opacity: 1; }
    50% { transform: scale(1.45); opacity: 0.45; }
  }

  .controls-right { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
  .ts-label { font-size: 11.5px; color: var(--text-3); font-family: var(--font-mono); white-space: nowrap; }

  .segmented {
    display: inline-flex; align-items: center; flex-wrap: wrap;
    background: rgba(15, 23, 42, 0.055); border: 1px solid rgba(15, 23, 42, 0.06);
    border-radius: var(--radius-pill); padding: 2.5px; gap: 2px;
  }
  .seg-btn {
    border: none; background: transparent; color: var(--text-2);
    font-family: inherit; font-size: 11.5px; font-weight: 600;
    padding: 4.5px 11px; border-radius: var(--radius-pill);
    cursor: pointer; transition: all 0.2s ease; white-space: nowrap;
    display: inline-flex; align-items: center; gap: 5px;
  }
  .seg-btn:hover { color: var(--text-1); }
  .seg-btn.active { background: #FFFFFF; color: var(--text-1); box-shadow: 0 2px 8px rgba(15, 23, 42, 0.09); }

  .pill-btn {
    border: 1px solid rgba(15, 23, 42, 0.09); background: var(--glass-pill);
    color: var(--text-1); font-family: inherit; font-size: 12px; font-weight: 600;
    padding: 5.5px 11px; border-radius: var(--radius-pill);
    cursor: pointer; transition: all 0.2s ease; white-space: nowrap;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
  }
  .pill-btn:hover:not(:disabled) { background: #FFFFFF; transform: translateY(-0.5px); box-shadow: 0 4px 12px rgba(15, 23, 42, 0.08); }
  .pill-btn:disabled { opacity: 0.42; cursor: not-allowed; }
  .pill-btn.primary {
    background: linear-gradient(180deg, #1E88FF 0%, #007AFF 100%);
    border-color: rgba(0, 122, 255, 0.35); color: #FFFFFF;
    box-shadow: 0 4px 12px rgba(0, 122, 255, 0.24);
  }
  .pill-btn.danger { background: rgba(225, 29, 72, 0.08); border-color: rgba(225, 29, 72, 0.22); color: var(--ios-red); }
  .pill-btn.danger:hover:not(:disabled) { background: rgba(225, 29, 72, 0.16); }
  .pill-btn.voice-on { background: rgba(22, 163, 74, 0.09); border-color: rgba(22, 163, 74, 0.26); color: var(--ios-green); }
  .pill-btn.voice-off { background: rgba(100, 116, 139, 0.08); border-color: rgba(100, 116, 139, 0.22); color: var(--text-3); }
  .pill-btn.xs { padding: 2.5px 8px; font-size: 11px; }

  .hidden { display: none !important; }
  .view-pane { display: flex; flex-direction: column; gap: 12px; flex: 1; min-height: 0; }
  .view-pane.hidden { display: none !important; }

  .accounts-band {
    display: flex; align-items: stretch; gap: 12px; flex-shrink: 0; min-width: 0;
  }
  .accounts-scroll-shell {
    flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 5px;
  }
  .accounts-scroll-head {
    display: flex; align-items: center; justify-content: space-between;
    padding: 0 4px; font-size: 11px; color: var(--text-3);
  }
  .accounts-track {
    display: flex; flex-wrap: nowrap; gap: 12px;
    overflow-x: auto; overflow-y: hidden;
    padding: 1px 2px 10px 2px;
    scroll-behavior: smooth;
  }
  .accounts-track::-webkit-scrollbar { height: 9px; }
  .accounts-track::-webkit-scrollbar-track {
    background: rgba(15, 23, 42, 0.06); border-radius: 99px;
  }
  .accounts-track::-webkit-scrollbar-thumb {
    background: rgba(0, 122, 255, 0.34); border-radius: 99px;
    border: 2px solid transparent; background-clip: content-box;
  }
  .accounts-track::-webkit-scrollbar-thumb:hover {
    background: rgba(0, 122, 255, 0.58); background-clip: content-box;
  }
  .accounts-track .acc-card { flex: 1 0 285px; min-width: 280px; }
  .global-summary-wrap { flex: 0 0 328px; display: flex; flex-direction: column; }
  .global-summary-wrap .acc-card { flex: 1; }
  .acc-card { padding: 14px 16px 13px; display: flex; flex-direction: column; gap: 7px; min-width: 0; overflow: hidden; }

  .gpu-switch-strip {
    display: flex; flex-wrap: wrap; align-items: center; gap: 6px;
    padding: 7px 10px; border-radius: 13px;
    background: var(--glass-sub); border: 1px solid var(--divider);
  }
  .gpu-switch-pill {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 8px 4px 10px; border-radius: 99px;
    background: rgba(255, 255, 255, 0.90); border: 1px solid rgba(15, 23, 42, 0.09);
    font-size: 11.5px; font-weight: 700; color: var(--text-2);
    cursor: pointer; transition: all 0.18s ease;
  }
  .gpu-switch-pill:hover { border-color: rgba(0, 122, 255, 0.45); color: var(--text-1); }
  .gpu-switch-pill.active {
    background: rgba(0, 122, 255, 0.12); border-color: var(--ios-blue); color: var(--ios-blue);
    box-shadow: 0 0 0 2px rgba(0, 122, 255, 0.12);
  }

  /* Browser-style Request Tab Strip */
  .req-tabbar {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 7px 12px; border-radius: 18px; flex-shrink: 0;
  }
  .req-tabs-scroll {
    display: flex; align-items: center; gap: 6px; overflow-x: auto; flex: 1; min-width: 0;
    padding-bottom: 2px;
  }
  .req-tab {
    display: inline-flex; align-items: center; gap: 6px; flex-shrink: 0;
    padding: 6px 10px 6px 12px; border-radius: 12px;
    background: rgba(15, 23, 42, 0.045); border: 1px solid transparent;
    font-size: 12px; font-weight: 600; color: var(--text-2);
    cursor: pointer; transition: all 0.16s ease; white-space: nowrap;
  }
  .req-tab:hover { background: rgba(255, 255, 255, 0.78); color: var(--text-1); }
  .req-tab.active {
    background: #FFFFFF; color: var(--text-1);
    border-color: rgba(0, 122, 255, 0.28);
    box-shadow: 0 2px 10px rgba(15, 23, 42, 0.08);
  }
  .req-tab-close {
    border: none; background: transparent; color: var(--text-3);
    font-size: 13px; line-height: 1; width: 18px; height: 18px;
    border-radius: 50%; cursor: pointer; display: inline-flex; align-items: center; justify-content: center;
  }
  .req-tab-close:hover { background: rgba(225, 29, 72, 0.14); color: var(--ios-red); }
  .req-tab-new {
    border: 1px dashed rgba(0, 122, 255, 0.42); background: rgba(0, 122, 255, 0.06);
    color: var(--ios-blue); font-family: inherit; font-size: 12px; font-weight: 700;
    padding: 6px 12px; border-radius: 12px; cursor: pointer; flex-shrink: 0; white-space: nowrap;
  }
  .req-tab-new.active {
    background: var(--ios-blue); color: #FFFFFF; border-style: solid;
  }
  .req-hero {
    background: var(--glass-sub); border: 1px solid rgba(255, 255, 255, 0.92);
    border-radius: 18px; padding: 15px 17px; display: flex; flex-direction: column; gap: 8px;
  }
  .req-countdown {
    font-size: 30px; font-weight: 800; font-family: var(--font-mono);
    letter-spacing: -1px; color: var(--ios-blue); line-height: 1.08;
  }
  .req-countdown.ok { color: var(--ios-green); }
  .req-countdown.idle { color: var(--text-3); }
  .card-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; min-width: 0; }
  .card-title { font-size: 13px; font-weight: 700; color: var(--text-1); min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

  .badge {
    font-size: 11px; font-weight: 600; padding: 3px 9px; border-radius: var(--radius-pill);
    background: rgba(15, 23, 42, 0.055); color: var(--text-2); white-space: nowrap;
  }
  .badge.ok { background: rgba(22, 163, 74, 0.11); color: var(--ios-green); }
  .badge.burn, .badge.warn { background: rgba(217, 119, 6, 0.13); color: var(--ios-amber); }
  .badge.err { background: rgba(225, 29, 72, 0.11); color: var(--ios-red); }
  .badge.blue { background: rgba(0, 122, 255, 0.11); color: var(--ios-blue); }

  .balance-row { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
  .balance-num { font-size: 28px; font-weight: 800; letter-spacing: -1px; font-variant-numeric: tabular-nums; line-height: 1.05; }
  .balance-unit { font-size: 12px; color: var(--text-3); font-weight: 600; margin-left: 4px; }
  .rate-val { font-size: 12.5px; font-weight: 700; font-family: var(--font-mono); }
  .meta-line { display: flex; justify-content: space-between; font-size: 11.5px; color: var(--text-2); }

  .sess-pills { display: flex; flex-wrap: wrap; gap: 6px; min-height: 26px; align-items: center; }
  .sess-chip-group {
    display: inline-flex; align-items: center; gap: 2px;
    background: rgba(0, 122, 255, 0.09); border: 1px solid rgba(0, 122, 255, 0.22);
    border-radius: var(--radius-pill); padding: 2px 3px 2px 9px;
  }
  .sess-chip-group.selected { background: rgba(0, 122, 255, 0.16); border-color: var(--ios-blue); }
  .sess-chip-lbl {
    font-size: 11px; font-weight: 700; color: var(--ios-blue); cursor: pointer; padding-right: 4px;
  }
  .sess-chip-stop {
    border: none; background: rgba(225, 29, 72, 0.12); color: var(--ios-red);
    font-size: 10.5px; font-weight: 700; padding: 2px 7px; border-radius: 99px; cursor: pointer;
    font-family: inherit;
  }
  .sess-chip-stop:hover { background: var(--ios-red); color: #FFFFFF; }
  .empty-hint { font-size: 11.5px; color: var(--text-3); }

  .ctrl-row { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
  .glass-select, .glass-input {
    width: 100%; background: rgba(255, 255, 255, 0.90);
    border: 1px solid rgba(15, 23, 42, 0.11); color: var(--text-1);
    font-family: inherit; font-size: 12px; padding: 6.5px 11px;
    border-radius: 12px; outline: none; transition: border-color 0.2s ease, box-shadow 0.2s ease;
    user-select: text;
  }
  .glass-select { flex: 1; min-width: 140px; }
  .glass-select:focus, .glass-input:focus { border-color: var(--ios-blue); box-shadow: 0 0 0 3px rgba(0, 122, 255, 0.14); }
  .segmented.compact .seg-btn { padding: 3px 8px; font-size: 11px; }
  .idle-inline-row {
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
    padding-top: 6px; border-top: 1px solid var(--divider); min-width: 0;
  }
  .idle-inline-controls { display: flex; align-items: center; gap: 5px; flex: none; min-width: 0; }
  .glass-select.idle-select {
    flex: none; width: auto; min-width: 84px; max-width: 118px;
    padding: 3px 8px; font-size: 11px; font-weight: 700; border-radius: 10px;
  }
  .glass-input.idle-min-input {
    width: 72px; flex: none; padding: 4px 8px; font-size: 12px;
    text-align: center; font-family: var(--font-mono); font-weight: 700;
  }
  .glass-input.idle-modal-input {
    width: 120px; flex: none; padding: 8px 12px; font-size: 18px;
    text-align: center; font-family: var(--font-mono); font-weight: 800; border-radius: 14px;
  }
  .update-notes {
    font-size: 11.5px; color: var(--text-2); line-height: 1.5;
    background: rgba(255, 255, 255, 0.72); border: 1px solid var(--divider);
    border-radius: 10px; padding: 7px 10px; max-height: 110px; overflow-y: auto;
    white-space: pre-wrap; word-break: break-word; user-select: text;
  }
  .update-prog-track {
    height: 6px; border-radius: 999px; background: rgba(15, 23, 42, 0.08); overflow: hidden;
  }
  .update-prog-fill {
    height: 100%; border-radius: 999px;
    background: linear-gradient(90deg, var(--ios-blue), var(--ios-indigo));
    transition: width 0.25s ease;
  }

  .row-gpu { display: grid; grid-template-columns: 1.08fr 1fr; gap: 12px; flex-shrink: 0; }
  .gpu-card { padding: 15px 18px; display: flex; flex-direction: column; gap: 12px; }
  .rings-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
  .ring-box {
    display: flex; flex-direction: column; align-items: center; gap: 5px;
    padding: 10px 6px; border-radius: 16px;
    background: var(--glass-sub); border: 1px solid rgba(255, 255, 255, 0.9);
  }
  .ring-wrap { position: relative; width: 84px; height: 84px; }
  .ring-svg { width: 84px; height: 84px; transform: rotate(-90deg); }
  .ring-track { fill: none; stroke: rgba(15, 23, 42, 0.08); stroke-width: 7.5; }
  .ring-fill { fill: none; stroke-width: 7.5; stroke-linecap: round; transition: stroke-dashoffset 0.55s cubic-bezier(0.22, 1, 0.36, 1); }
  .ring-center {
    position: absolute; inset: 0; display: flex; flex-direction: column;
    align-items: center; justify-content: center; text-align: center;
  }
  .ring-val { font-size: 16px; font-weight: 800; font-variant-numeric: tabular-nums; line-height: 1.1; }
  .ring-sub { font-size: 9.5px; color: var(--text-3); margin-top: 2px; font-family: var(--font-mono); }
  .ring-name { font-size: 11.5px; font-weight: 600; color: var(--text-2); }

  .host-bars { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .bar-box {
    background: var(--glass-sub); border: 1px solid rgba(255, 255, 255, 0.85);
    border-radius: 13px; padding: 9px 11px; display: flex; flex-direction: column; gap: 6px;
  }
  .bar-head { display: flex; justify-content: space-between; font-size: 11.5px; color: var(--text-2); }
  .bar-head strong { color: var(--text-1); font-family: var(--font-mono); font-weight: 700; }
  .bar-track { height: 6px; border-radius: 99px; background: rgba(15, 23, 42, 0.08); overflow: hidden; }
  .bar-fill { height: 100%; border-radius: 99px; width: 0%; transition: width 0.5s ease; }

  .specs-strip { display: flex; flex-wrap: wrap; gap: 6px; }
  .spec-pill {
    font-size: 11px; color: var(--text-2); background: var(--glass-sub);
    border: 1px solid var(--divider); border-radius: 10px; padding: 4px 9px; font-family: var(--font-mono);
  }
  .spec-pill b { color: var(--text-1); }

  .charts-card { padding: 14px 16px; display: flex; flex-direction: column; gap: 10px; }
  .chart-panel {
    flex: 1; background: var(--glass-sub); border: 1px solid rgba(255, 255, 255, 0.9);
    border-radius: 16px; padding: 10px 12px 8px; display: flex; flex-direction: column; gap: 6px; min-height: 112px;
  }
  .chart-top { display: flex; align-items: center; justify-content: space-between; }
  .chart-title { font-size: 12px; font-weight: 700; color: var(--text-1); }
  .chart-legend { display: flex; gap: 12px; font-size: 11px; font-family: var(--font-mono); color: var(--text-2); }
  .chart-canvas { width: 100%; height: 86px; display: block; }

  .row-bottom { display: grid; grid-template-columns: 1.04fr 1fr; gap: 12px; flex: 1; min-height: 210px; }
  .panel-card { padding: 14px 16px; display: flex; flex-direction: column; gap: 9px; min-height: 0; }
  .table-wrap {
    flex: 1; min-height: 0; overflow: auto;
    border-radius: 14px; background: rgba(255, 255, 255, 0.65); border: 1px solid var(--divider);
  }
  table { width: 100%; border-collapse: collapse; font-size: 11.5px; }
  thead th {
    position: sticky; top: 0; z-index: 2;
    background: rgba(248, 250, 252, 0.96); color: var(--text-2);
    font-weight: 700; text-align: left; padding: 8px 10px;
    border-bottom: 1px solid var(--divider); white-space: nowrap;
  }
  tbody td {
    padding: 7.5px 10px; border-bottom: 1px solid rgba(15, 23, 42, 0.045);
    font-family: var(--font-mono); color: var(--text-1); white-space: nowrap;
  }
  tbody tr:hover { background: rgba(0, 122, 255, 0.045); }
  .td-cmd { max-width: 280px; overflow: hidden; text-overflow: ellipsis; color: var(--text-2); }
  .vram-tag {
    display: inline-block; padding: 2px 7px; border-radius: 8px;
    background: rgba(88, 86, 214, 0.11); color: var(--ios-indigo); font-weight: 700;
  }

  .artifacts-bar {
    font-size: 11px; color: var(--text-2); font-family: var(--font-mono);
    background: var(--glass-sub); border: 1px solid var(--divider);
    border-radius: 10px; padding: 5.5px 10px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .log-box {
    flex: 1; min-height: 0; overflow: auto;
    background: rgba(248, 250, 252, 0.88); border: 1px solid var(--divider);
    border-radius: 14px; padding: 10px 12px;
    font-family: var(--font-mono); font-size: 11px; line-height: 1.52;
    color: #1E293B; white-space: pre-wrap; word-break: break-all; user-select: text;
  }

  /* Multi-GPU Auto-Requester View */
  .req-grid { display: grid; grid-template-columns: 1fr 1.08fr; gap: 12px; flex: 1; min-height: 0; }
  .req-card { padding: 16px 18px; display: flex; flex-direction: column; gap: 12px; min-height: 0; overflow-y: auto; }
  .field-block { display: flex; flex-direction: column; gap: 6px; }
  .field-label { font-size: 12px; font-weight: 700; color: var(--text-2); display: flex; justify-content: space-between; align-items: center; gap: 6px; }
  .field-hint { font-size: 11px; font-weight: 500; color: var(--text-3); }

  .choice-grid { display: grid; gap: 7px; }
  .choice-grid.cols-acc { grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); }
  .choice-grid.cols-2 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .choice-grid.cols-5 { grid-template-columns: repeat(5, minmax(0, 1fr)); }

  .choice-tile {
    border: 1.5px solid rgba(15, 23, 42, 0.09);
    background: rgba(255, 255, 255, 0.86);
    border-radius: 14px; padding: 9px 11px;
    cursor: pointer; text-align: left; font-family: inherit;
    transition: all 0.18s ease; display: flex; flex-direction: column; gap: 2px;
  }
  .choice-tile:hover { background: #FFFFFF; border-color: rgba(0, 122, 255, 0.35); }
  .choice-tile.active {
    background: rgba(0, 122, 255, 0.08);
    border-color: var(--ios-blue);
    box-shadow: 0 0 0 3px rgba(0, 122, 255, 0.12);
  }
  .choice-tile .ct-main { font-size: 12.5px; font-weight: 800; color: var(--text-1); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .choice-tile.active .ct-main { color: var(--ios-blue); }
  .choice-tile .ct-sub { font-size: 10.5px; color: var(--text-3); font-family: var(--font-mono); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .choice-tile.tpu-tile { border-style: dashed; }
  .choice-tile.tpu-tile.active { border-style: solid; background: rgba(88, 86, 214, 0.08); border-color: var(--ios-indigo); box-shadow: 0 0 0 3px rgba(88, 86, 214, 0.12); }
  .choice-tile.tpu-tile.active .ct-main { color: var(--ios-indigo); }
  .choice-tile.zero-bal, .choice-tile:disabled {
    opacity: 0.45; cursor: not-allowed; background: rgba(148, 163, 184, 0.08);
    border-color: rgba(148, 163, 184, 0.25); box-shadow: none;
  }
  .choice-grid.dimmed { opacity: 0.52; }
  .high-mem-box {
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
    margin-top: 2px; padding: 8px 11px; border-radius: 13px;
    background: var(--glass-sub); border: 1px solid var(--divider);
  }
  .high-mem-box.disabled { opacity: 0.62; }
  .agg-box {
    display: flex; flex-direction: column; gap: 8px;
    padding: 9px 11px; border-radius: 13px;
    background: var(--glass-sub); border: 1px solid var(--divider);
  }
  .agg-acc-list { display: flex; flex-wrap: wrap; gap: 7px; }
  .agg-acc-chip {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 6px 10px; border-radius: 11px;
    background: rgba(255, 255, 255, 0.78); border: 1px solid var(--divider);
    font-size: 11.5px; font-weight: 600; color: var(--text-1); cursor: pointer;
    transition: all 0.15s;
  }
  .agg-acc-chip input { width: 14px; height: 14px; accent-color: var(--ios-blue); cursor: pointer; }
  .agg-acc-chip.checked {
    background: rgba(0, 122, 255, 0.10); border-color: var(--ios-blue); color: var(--ios-blue);
  }
  .agg-acc-chip.disabled {
    opacity: 0.46; cursor: not-allowed; background: rgba(148, 163, 184, 0.10); color: var(--text-3);
  }
  .agg-acc-chip.disabled input { cursor: not-allowed; }
  .agg-acc-sub { font-size: 10.5px; font-family: var(--font-mono); color: var(--text-3); font-weight: 500; }
  .agg-acc-chip.checked .agg-acc-sub { color: var(--ios-blue); }

  /* Real-time Training Task Progress Panel (replaces process table) */
  .tp-body { display: flex; flex-direction: column; gap: 10px; min-height: 0; overflow-y: auto; flex: 1; padding-right: 2px; }
  .tp-overall {
    background: var(--glass-sub); border: 1px solid var(--divider);
    border-radius: 13px; padding: 9px 12px; display: flex; flex-direction: column; gap: 6px;
  }
  .tp-overall-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 12px; }
  .tp-overall-stat { font-weight: 700; color: var(--text-1); }
  .tp-overall-meta { font-size: 11px; color: var(--text-3); font-family: var(--font-mono); }
  .tp-bar-track {
    height: 7px; border-radius: 999px; background: rgba(15, 23, 42, 0.08); overflow: hidden;
  }
  .tp-bar-fill {
    height: 100%; border-radius: 999px;
    background: linear-gradient(90deg, var(--ios-blue), var(--ios-indigo));
    transition: width 0.35s ease;
  }
  .tp-bar-fill.done { background: linear-gradient(90deg, #16A34A, #22C55E); }
  .tp-sec-head {
    font-size: 11.5px; font-weight: 700; color: var(--text-2);
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
  }
  .tp-run-list { display: flex; flex-direction: column; gap: 7px; }
  .tp-run-item {
    background: rgba(255, 255, 255, 0.84); border: 1px solid rgba(0, 122, 255, 0.18);
    border-radius: 12px; padding: 8px 11px; display: flex; flex-direction: column; gap: 5px;
  }
  .tp-run-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .tp-run-name {
    display: inline-flex; align-items: center; gap: 6px; min-width: 0;
    font-size: 12.5px; font-weight: 700; color: var(--text-1);
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .tp-epoch-pill {
    flex: none; font-family: var(--font-mono); font-size: 11.5px; font-weight: 800;
    color: var(--ios-blue); background: rgba(0, 122, 255, 0.10);
    padding: 2px 8px; border-radius: 999px;
  }
  .tp-run-sub {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    font-size: 11px; color: var(--text-3); font-family: var(--font-mono);
  }
  .tp-ep-track { height: 5px; border-radius: 999px; background: rgba(0, 122, 255, 0.12); overflow: hidden; }
  .tp-ep-fill { height: 100%; border-radius: 999px; background: var(--ios-blue); transition: width 0.3s ease; }
  .tp-done-list {
    display: flex; flex-wrap: wrap; gap: 6px; max-height: 120px; overflow-y: auto;
    padding: 2px 0;
  }
  .tp-done-chip {
    display: inline-flex; align-items: center; gap: 5px;
    padding: 4px 9px; border-radius: 10px;
    background: rgba(22, 163, 74, 0.08); border: 1px solid rgba(22, 163, 74, 0.22);
    font-size: 11.5px; font-weight: 600; color: #15803D; max-width: 100%;
  }
  .tp-done-chip .tp-done-nm { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 200px; }
  .tp-done-chip .tp-done-meta { font-size: 10.5px; font-family: var(--font-mono); color: var(--text-3); font-weight: 500; }
  .tp-empty {
    text-align: center; color: var(--text-3); font-size: 12px;
    padding: 22px 12px; background: var(--glass-sub); border-radius: 13px; border: 1px dashed var(--divider);
    line-height: 1.6;
  }

  /* AI Collaboration Prompt Tab */
  .prompt-card { flex: 1; min-height: 0; padding: 16px 18px; display: flex; flex-direction: column; gap: 11px; }
  .prompt-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
  .prompt-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .btn-copy-xl {
    padding: 11px 24px !important;
    font-size: 14px !important;
    font-weight: 800 !important;
    border-radius: 14px !important;
    letter-spacing: 0.2px;
    box-shadow: 0 6px 18px rgba(0, 122, 255, 0.28);
    transition: transform 0.12s ease, box-shadow 0.15s ease, background 0.15s ease;
  }
  .btn-copy-xl:hover { transform: translateY(-1px); box-shadow: 0 8px 22px rgba(0, 122, 255, 0.36); }
  .btn-copy-xl.copied {
    background: linear-gradient(135deg, #16A34A, #22C55E) !important;
    border-color: #16A34A !important;
    color: #FFFFFF !important;
    box-shadow: 0 6px 18px rgba(22, 163, 74, 0.32);
  }
  .prompt-textarea {
    flex: 1; min-height: 360px; width: 100%; resize: none;
    border-radius: 14px; padding: 14px 16px;
    background: rgba(255, 255, 255, 0.88);
    border: 1px solid rgba(15, 23, 42, 0.11);
    color: var(--text-1); font-family: var(--font-mono);
    font-size: 12.2px; line-height: 1.62;
    outline: none; overflow-y: auto;
  }
  .prompt-textarea:focus {
    border-color: var(--ios-blue);
    box-shadow: 0 0 0 3px rgba(0, 122, 255, 0.12);
    background: #FFFFFF;
  }

  .interval-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .interval-custom { width: 86px; flex: none; text-align: center; font-family: var(--font-mono); font-weight: 700; }

  .alert-panel-box {
    background: var(--glass-sub); border: 1px solid var(--divider);
    border-radius: 15px; padding: 11px 13px; display: flex; flex-direction: column; gap: 8px;
  }
  .switch-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  .toggle-pill { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; font-weight: 600; color: var(--text-1); cursor: pointer; }
  .toggle-pill input { width: 15px; height: 15px; accent-color: var(--ios-blue); cursor: pointer; }

  .btn-lg { padding: 9.5px 18px; font-size: 12.5px; border-radius: 14px; }

  .task-list { display: flex; flex-direction: column; gap: 8px; max-height: 245px; overflow-y: auto; }
  .task-row {
    background: rgba(255, 255, 255, 0.88); border: 1px solid var(--divider);
    border-radius: 14px; padding: 10px 12px; display: flex; flex-direction: column; gap: 6px;
  }
  .task-row-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  .task-title { display: flex; align-items: center; gap: 6px; font-size: 12.5px; font-weight: 700; }
  .task-cd { font-family: var(--font-mono); font-size: 12px; font-weight: 800; color: var(--ios-blue); }
  .task-sub { font-size: 11.5px; color: var(--text-2); display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  .task-btns { display: flex; gap: 5px; align-items: center; }

  .active-gpu-box {
    background: rgba(255, 255, 255, 0.78); border: 1px solid var(--divider);
    border-radius: 15px; padding: 10px 12px; display: flex; flex-direction: column; gap: 7px;
  }
  .active-gpu-row {
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
    background: var(--glass-sub); border: 1px solid rgba(15, 23, 42, 0.05);
    border-radius: 11px; padding: 7px 10px; font-size: 12px;
  }

  .feed-list {
    flex: 1; min-height: 110px; overflow-y: auto;
    background: rgba(255, 255, 255, 0.72); border: 1px solid var(--divider);
    border-radius: 14px; padding: 8px 10px; display: flex; flex-direction: column; gap: 5px;
  }
  .feed-item {
    display: flex; align-items: flex-start; gap: 7px;
    font-size: 11.5px; line-height: 1.42; padding: 5.5px 8px;
    border-radius: 10px; background: rgba(248, 250, 252, 0.9);
    border: 1px solid rgba(15, 23, 42, 0.045); user-select: text;
  }
  .feed-time { font-family: var(--font-mono); color: var(--text-3); flex-shrink: 0; font-size: 11px; }
  .feed-tag { font-size: 10.5px; font-weight: 700; padding: 1px 7px; border-radius: 99px; flex-shrink: 0; }
  .feed-tag.ok, .feed-tag.acquired { background: rgba(22, 163, 74, 0.12); color: var(--ios-green); }
  .feed-tag.warn, .feed-tag.released { background: rgba(217, 119, 6, 0.13); color: var(--ios-amber); }
  .feed-tag.err { background: rgba(225, 29, 72, 0.11); color: var(--ios-red); }
  .feed-tag.info { background: rgba(0, 122, 255, 0.11); color: var(--ios-blue); }

  /* Ledger History View */
  .ledger-kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; flex-shrink: 0; }
  .lkpi { padding: 14px 16px; display: flex; flex-direction: column; gap: 5px; }
  .lkpi-label { font-size: 11.5px; font-weight: 600; color: var(--text-2); }
  .lkpi-val { font-size: 26px; font-weight: 800; letter-spacing: -0.8px; font-variant-numeric: tabular-nums; }
  .lkpi-sub { font-size: 11px; color: var(--text-3); font-family: var(--font-mono); }
  .hw-chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 2px; }
  .hw-chip {
    font-size: 11px; font-weight: 600; padding: 3px 9px; border-radius: 99px;
    background: var(--glass-sub); border: 1px solid var(--divider); color: var(--text-1); font-family: var(--font-mono);
  }
  .ledger-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }

  .toast-bar {
    position: fixed; right: 22px; bottom: 22px; z-index: 40;
    background: rgba(15, 23, 42, 0.92); color: #FFFFFF;
    padding: 11px 16px; border-radius: 14px; font-size: 12.5px; font-weight: 600;
    box-shadow: 0 12px 30px rgba(15, 23, 42, 0.22); max-width: 440px;
    opacity: 0; transform: translateY(10px); pointer-events: none; transition: all 0.25s ease;
  }
  .toast-bar.show { opacity: 1; transform: translateY(0); }

  .modal-backdrop {
    position: fixed; inset: 0; z-index: 50;
    background: rgba(15, 23, 42, 0.26); backdrop-filter: blur(8px);
    display: none; align-items: center; justify-content: center;
  }
  .modal-backdrop.open { display: flex; }
  .modal-card {
    width: 680px; max-width: 94vw; max-height: 88vh; overflow-y: auto;
    padding: 20px 22px; background: var(--glass-surface-strong); border-radius: 24px;
    display: flex; flex-direction: column; gap: 12px;
  }
  .modal-card.modal-fixed-head { overflow: hidden; }
  .modal-head-bar {
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    flex-shrink: 0; padding-bottom: 10px; border-bottom: 1px solid var(--divider);
  }
  .modal-scroll-body {
    flex: 1; min-height: 0; overflow-y: auto;
    display: flex; flex-direction: column; gap: 12px; padding-right: 4px;
  }
  .modal-title { font-size: 16px; font-weight: 800; }
  .form-group { display: flex; flex-direction: column; gap: 5px; }
  .form-group label { font-size: 11.5px; color: var(--text-2); font-weight: 600; }
  .form-row { display: flex; gap: 7px; align-items: center; }
  .acc-edit-card {
    background: var(--glass-sub); border: 1px solid var(--divider);
    border-radius: 16px; padding: 12px 13px; display: flex; flex-direction: column; gap: 8px;
  }
  .acc-edit-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  .modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 4px; }
  .confirm-text { font-size: 13px; color: var(--text-2); line-height: 1.65; white-space: pre-line; }

  ::-webkit-scrollbar { width: 6px; height: 6px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: rgba(15, 23, 42, 0.16); border-radius: 99px; }
  ::-webkit-scrollbar-thumb:hover { background: rgba(15, 23, 42, 0.28); }

  @media (max-width: 1120px) {
    .accounts-band { flex-direction: column; }
    .global-summary-wrap { flex: 1 1 auto; }
    .row-gpu, .row-bottom, .req-grid { grid-template-columns: 1fr; }
    .view-pane { flex: 1 0 auto; }
    .row-bottom { min-height: 440px; }
    .panel-card { min-height: 220px; }
    .ledger-kpis { grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); }
  }
  @media (max-width: 820px) {
    .app-shell { padding: 10px 12px 14px; }
    .rings-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .host-bars { grid-template-columns: 1fr; }
    .choice-grid.cols-5 { grid-template-columns: repeat(auto-fit, minmax(92px, 1fr)); }
    .choice-grid.cols-2 { grid-template-columns: 1fr; }
  }
</style>
</head>
<body>
  <div class="aurora-bg">
    <div class="orb orb-1"></div>
    <div class="orb orb-2"></div>
    <div class="orb orb-3"></div>
  </div>

  <div class="app-shell">
    <header class="glass topbar">
      <div class="topbar-main">
        <div class="brand-left">
          <span id="statusOrb" class="status-orb busy"></span>
          <span class="brand-title">Colab Pro 算力监控看板</span>
          <div class="segmented" id="viewNav">
            <button class="seg-btn active" data-view="live">实时监控</button>
            <button class="seg-btn" data-view="request" id="tabReqBtn">显卡申请</button>
            <button class="seg-btn" data-view="history" id="tabHistoryBtn">历史账单 (0)</button>
            <button class="seg-btn" data-view="prompt" id="tabPromptBtn">AI 提示词</button>
          </div>
        </div>
        <div class="controls-right">
          <button id="btnQuickVoice" class="pill-btn voice-on" title="点击切换语音播报开关">🔊 语音开</button>
          <div class="segmented" id="intervalSeg">
            <button class="seg-btn" data-sec="10">10s</button>
            <button class="seg-btn active" data-sec="20">20s</button>
            <button class="seg-btn" data-sec="30">30s</button>
            <button class="seg-btn" data-sec="60">60s</button>
          </div>
          <button id="btnPause" class="pill-btn">暂停</button>
          <button id="btnRefresh" class="pill-btn primary">↻ 刷新</button>
          <button id="btnBrowser" class="pill-btn" title="在默认浏览器中打开本网页">🌐 网页</button>
          <button id="btnSettings" class="pill-btn">⚙ 账号/设置</button>
        </div>
      </div>
      <div class="topbar-sub">
        <div class="topbar-status-left">
          <span id="statusChip" class="status-chip">正在连接本机服务...</span>
          <span id="reqLivePill" class="req-live-pill" title="点击切换到显卡申请面板">
            <span class="pulse-dot"></span>
            <span id="reqLivePillText">正在抢卡...</span>
          </span>
        </div>
        <span id="updatedLabel" class="ts-label">更新 --:--:--</span>
      </div>
    </header>

    <!-- VIEW 1: LIVE MONITOR -->
    <div id="viewLive" class="view-pane">
      <section class="accounts-band">
        <div class="accounts-scroll-shell">
          <div class="accounts-scroll-head">
            <span id="accountsScrollHint">账号额度一览（支持底部拖动条或滚轮左右滑动查看多账号）</span>
            <div style="display:flex;gap:5px">
              <button type="button" class="pill-btn xs" onclick="scrollAccountsTrack(-300)" title="向左查看">◀</button>
              <button type="button" class="pill-btn xs" onclick="scrollAccountsTrack(300)" title="向右查看">▶</button>
            </div>
          </div>
          <div class="accounts-track" id="accountsTrack"></div>
        </div>
        <div class="global-summary-wrap" id="globalSummaryWrap"></div>
      </section>

      <section class="row-gpu" id="gpuTelemetrySection">
        <article class="glass gpu-card">
          <div class="card-head">
            <span id="gpuName" class="card-title">GPU 硬件实时遥测</span>
            <span id="gpuDriver" class="badge">闲置</span>
          </div>
          <div class="gpu-switch-strip">
            <span class="empty-hint" style="white-space:nowrap">切换监控显卡：</span>
            <select id="gpuTelemetrySelect" class="glass-select" style="padding:4.5px 10px" onchange="jumpToGpuMonitor(this.value)">
              <option value="">无活跃会话</option>
            </select>
          </div>

          <div class="rings-grid">
            <div class="ring-box">
              <div class="ring-wrap">
                <svg class="ring-svg" viewBox="0 0 88 88">
                  <circle class="ring-track" cx="44" cy="44" r="35"/>
                  <circle id="ringGpu" class="ring-fill" cx="44" cy="44" r="35" stroke="#007AFF" stroke-dasharray="219.91" stroke-dashoffset="219.91"/>
                </svg>
                <div class="ring-center">
                  <div id="valGpu" class="ring-val">--</div>
                  <div id="subGpu" class="ring-sub">带宽 --</div>
                </div>
              </div>
              <div class="ring-name">GPU 核心</div>
            </div>

            <div class="ring-box">
              <div class="ring-wrap">
                <svg class="ring-svg" viewBox="0 0 88 88">
                  <circle class="ring-track" cx="44" cy="44" r="35"/>
                  <circle id="ringVram" class="ring-fill" cx="44" cy="44" r="35" stroke="#5856D6" stroke-dasharray="219.91" stroke-dashoffset="219.91"/>
                </svg>
                <div class="ring-center">
                  <div id="valVram" class="ring-val">--</div>
                  <div id="subVram" class="ring-sub">-- GB</div>
                </div>
              </div>
              <div class="ring-name">显存占用</div>
            </div>

            <div class="ring-box">
              <div class="ring-wrap">
                <svg class="ring-svg" viewBox="0 0 88 88">
                  <circle class="ring-track" cx="44" cy="44" r="35"/>
                  <circle id="ringPower" class="ring-fill" cx="44" cy="44" r="35" stroke="#D97706" stroke-dasharray="219.91" stroke-dashoffset="219.91"/>
                </svg>
                <div class="ring-center">
                  <div id="valPower" class="ring-val">--</div>
                  <div id="subPower" class="ring-sub">上限 --W</div>
                </div>
              </div>
              <div class="ring-name">实时功耗</div>
            </div>

            <div class="ring-box">
              <div class="ring-wrap">
                <svg class="ring-svg" viewBox="0 0 88 88">
                  <circle class="ring-track" cx="44" cy="44" r="35"/>
                  <circle id="ringTemp" class="ring-fill" cx="44" cy="44" r="35" stroke="#E11D48" stroke-dasharray="219.91" stroke-dashoffset="219.91"/>
                </svg>
                <div class="ring-center">
                  <div id="valTemp" class="ring-val">--</div>
                  <div id="subTemp" class="ring-sub">档位 --</div>
                </div>
              </div>
              <div class="ring-name">核心温度</div>
            </div>
          </div>

          <div class="host-bars">
            <div class="bar-box">
              <div class="bar-head"><span>主机 CPU / 核数</span><strong id="hostCpuTxt">--</strong></div>
              <div class="bar-track"><div id="barCpu" class="bar-fill" style="background:#007AFF"></div></div>
            </div>
            <div class="bar-box">
              <div class="bar-head"><span>磁盘 (/content)</span><strong id="hostDiskTxt">--</strong></div>
              <div class="bar-track"><div id="barDisk" class="bar-fill" style="background:#0891B2"></div></div>
            </div>
          </div>

          <div class="specs-strip">
            <span class="spec-pill">频率 <b id="spClocks">--</b></span>
            <span class="spec-pill">内存 <b id="spRam">--</b></span>
            <span class="spec-pill">负载 <b id="spLoad">--</b></span>
            <span class="spec-pill">VM 运行 <b id="spUptime">--</b></span>
          </div>
        </article>

        <article class="glass charts-card">
          <div class="chart-panel">
            <div class="chart-top">
              <span class="chart-title">GPU 核心 & 显存占用趋势</span>
              <div class="chart-legend">
                <span style="color:var(--ios-blue)">● 核心 <b id="legGpu">--%</b></span>
                <span style="color:var(--ios-indigo)">● 显存 <b id="legVram">--%</b></span>
              </div>
            </div>
            <canvas id="canvasUtil" class="chart-canvas"></canvas>
          </div>

          <div class="chart-panel">
            <div class="chart-top">
              <span class="chart-title">GPU 功耗 (W) & 温度 (°C) 趋势</span>
              <div class="chart-legend">
                <span style="color:var(--ios-amber)">● 功耗 <b id="legPower">--W</b></span>
                <span style="color:var(--ios-red)">● 温度 <b id="legTemp">--°C</b></span>
              </div>
            </div>
            <canvas id="canvasPower" class="chart-canvas"></canvas>
          </div>
        </article>
      </section>

      <section class="row-bottom">
        <article class="glass panel-card">
          <div class="card-head">
            <span id="progCardTitle" class="card-title">训练任务实时进度</span>
            <span id="progCountBadge" class="badge">任务 0/0</span>
          </div>
          <div id="taskProgressBody" class="tp-body">
            <div class="tp-empty">当前无活跃 GPU 会话</div>
          </div>
        </article>

        <article class="glass panel-card">
          <div class="card-head">
            <span class="card-title">实时日志与产物追踪</span>
            <select id="logSelect" class="glass-select" style="width:210px;padding:4px 10px;flex:none">
              <option value="auto">auto (自动最新日志)</option>
            </select>
          </div>
          <div id="artifactsBar" class="artifacts-bar">当前无活跃 GPU 会话</div>
          <pre id="logBox" class="log-box">启动任意 Colab GPU 会话后将自动追踪远端日志与产物</pre>
        </article>
      </section>
    </div>

    <!-- VIEW 2: TABBED MULTI-GPU AUTO-REQUESTER (PINNED HOME + TASK TABS + NEW TAB) -->
    <div id="viewRequest" class="view-pane hidden">
      <div class="glass req-tabbar">
        <div class="req-tabs-scroll" id="reqTabBar">
          <div class="req-tab active" onclick="selectReqTab('home')">🏠 首页</div>
          <button type="button" class="req-tab-new" onclick="selectReqTab('new')">＋ 新建任务</button>
        </div>
        <div style="display:flex;gap:6px;flex-shrink:0">
          <button type="button" id="btnReqStopAll" class="pill-btn danger xs" disabled>⏹ 全部停止</button>
          <button type="button" class="pill-btn xs" onclick="openSettingsModal()">＋ 管理账号 (最多5个)</button>
        </div>
      </div>

      <!-- TAB A: PINNED HOME (Global overview + GPU release + All logs) -->
      <section class="req-grid" id="reqHomePane">
        <article class="glass req-card">
          <div class="card-head">
            <span class="card-title" style="font-size:14.5px">当前在线显卡 · 手动释放与监控跳转</span>
            <button type="button" id="btnReleaseAllTop" class="pill-btn danger xs" disabled>⏹ 释放全部显卡</button>
          </div>
          <div id="activeGpuReleaseList" class="active-gpu-box">
            <span class="empty-hint">当前所有账号均无运行中的 GPU 会话</span>
          </div>

          <div class="card-head">
            <span class="card-title" style="font-size:14.5px">并发抢卡任务总览</span>
            <div style="display:flex;gap:6px;align-items:center">
              <span id="reqHomeQueueBadge" class="badge">0 个运行中</span>
              <button type="button" class="pill-btn primary xs" onclick="selectReqTab('new')">＋ 新建任务</button>
            </div>
          </div>
          <div id="reqHomeTaskList" class="task-list">
            <div class="empty-hint" style="padding:12px;text-align:center">暂无抢卡任务，点击上方「＋ 新建任务」即可申请一张或多张显卡</div>
          </div>
        </article>

        <article class="glass req-card">
          <div class="alert-panel-box">
            <div class="switch-row">
              <label class="toggle-pill"><input id="chkAutoStopIdleHome" type="checkbox" checked /> 闲置自动释放</label>
              <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap">
                <div class="segmented compact" id="idleHomePresetSeg">
                  <button type="button" class="seg-btn" data-min="15">15m</button>
                  <button type="button" class="seg-btn active" data-min="30">30m</button>
                  <button type="button" class="seg-btn" data-min="60">60m</button>
                  <button type="button" class="seg-btn" data-min="120">120m</button>
                </div>
                <button type="button" id="btnHomeCustomIdle" class="pill-btn xs" onclick="openIdleCustomModal()">自定义…</button>
              </div>
            </div>
            <div class="switch-row">
              <span id="idleHomeStatusHint" class="field-hint">默认 30 分钟无操作自动释放（提前 3 分钟提醒）</span>
              <button type="button" id="btnHomeResetIdle" class="pill-btn xs" onclick="resetIdleTimer('')" title="重置所有在线显卡的闲置计时">↺ 重置计时</button>
            </div>
          </div>

          <div class="alert-panel-box">
            <div class="switch-row">
              <label class="toggle-pill"><input id="chkNotify" type="checkbox" checked /> 桌面通知</label>
              <label class="toggle-pill"><input id="chkVoice" type="checkbox" checked /> 中文语音播报（精简3遍，不读会话名）</label>
            </div>
            <div class="switch-row">
              <span class="field-hint">抢到卡与释放卡均自动弹窗 + 语音连播 3 遍</span>
              <div style="display:flex;gap:6px">
                <button type="button" id="btnTestAcq" class="pill-btn xs">🔊 测试抢到卡</button>
                <button type="button" id="btnTestRel" class="pill-btn xs">🔔 测试释放卡</button>
              </div>
            </div>
          </div>

          <div class="card-head">
            <span class="card-title">全部任务与通知汇总日志</span>
            <button type="button" id="btnReqClearLogs" class="pill-btn xs">清空日志</button>
          </div>
          <div id="reqLogFeed" class="feed-list">
            <div class="empty-hint" style="padding:12px;text-align:center">暂无申请日志</div>
          </div>
        </article>
      </section>

      <!-- TAB B: WORK PANE (used for 'New Task' tab AND individual Task tabs: Left=Config, Right=Progress+Log) -->
      <section class="req-grid hidden" id="reqTaskWorkPane">
        <article class="glass req-card">
          <div class="card-head">
            <span id="reqFormHeading" class="card-title" style="font-size:15px">新建显卡申请任务</span>
            <span id="reqFormBadge" class="badge blue">配置参数</span>
          </div>

          <div class="field-block">
            <div class="field-label">
              <span>1. 选择申请账号</span>
              <span id="reqAccHint" class="field-hint">支持在「⚙ 账号/设置」中增删至最多 5 个账号（无积分账号不可选）</span>
            </div>
            <div class="choice-grid cols-acc" id="reqAccChoices"></div>
          </div>

          <div class="field-block">
            <div class="field-label">
              <span>2. 选择目标算力（GPU / TPU）</span>
              <span class="field-hint">含显存标注 · 点击切换 GPU 或 TPU</span>
            </div>
            <div id="reqGpuChoices" style="display:flex;flex-direction:column;gap:7px">
              <div class="choice-grid cols-5">
                <button type="button" class="choice-tile" data-gpu="H100">
                  <span class="ct-main">H100</span>
                  <span class="ct-sub">80G 显存</span>
                </button>
                <button type="button" class="choice-tile" data-gpu="G4">
                  <span class="ct-main">PRO 6000</span>
                  <span class="ct-sub">96G · G4</span>
                </button>
                <button type="button" class="choice-tile active" data-gpu="A100">
                  <span class="ct-main">A100</span>
                  <span class="ct-sub">40G · 可高内存</span>
                </button>
                <button type="button" class="choice-tile" data-gpu="L4">
                  <span class="ct-main">L4</span>
                  <span class="ct-sub">24G · 单规格</span>
                </button>
                <button type="button" class="choice-tile" data-gpu="T4">
                  <span class="ct-main">T4</span>
                  <span class="ct-sub">16G · 可高内存</span>
                </button>
              </div>
              <div class="choice-grid cols-2">
                <button type="button" class="choice-tile tpu-tile" data-gpu="V6E1">
                  <span class="ct-main">TPU v6e (V6E1)</span>
                  <span class="ct-sub">32G HBM · 新一代单核 TPU</span>
                </button>
                <button type="button" class="choice-tile tpu-tile" data-gpu="V5E1">
                  <span class="ct-main">TPU v5e (V5E1)</span>
                  <span class="ct-sub">16G HBM · 经济单核 TPU</span>
                </button>
              </div>
            </div>
            <div id="reqHighMemBox" class="high-mem-box">
              <label class="toggle-pill"><input id="chkReqHighMem" type="checkbox" /> 高内存版（<code>--high-mem</code>）</label>
              <span id="reqHighMemHint" class="field-hint">A100 / T4 支持高内存；H100 / PRO 6000 可尝试；L4 / TPU 仅单规格</span>
            </div>
          </div>

          <div class="field-block">
            <div class="field-label">
              <span>3. 每隔多久申请一次</span>
              <span class="field-hint">每个标签页任务独立倒计时并发重试</span>
            </div>
            <div class="interval-row">
              <div class="segmented" id="reqIntervalSeg">
                <button type="button" class="seg-btn" data-sec="5">5s</button>
                <button type="button" class="seg-btn" data-sec="10">10s</button>
                <button type="button" class="seg-btn" data-sec="15">15s</button>
                <button type="button" class="seg-btn" data-sec="30">30s</button>
                <button type="button" class="seg-btn" data-sec="60">1m</button>
                <button type="button" class="seg-btn active" data-sec="120">2m</button>
                <button type="button" class="seg-btn" data-sec="180">3m</button>
                <button type="button" class="seg-btn" data-sec="300">5m</button>
              </div>
              <input id="inReqInterval" class="glass-input interval-custom" type="number" min="5" max="3600" value="120" />
              <span class="field-hint">秒</span>
            </div>
          </div>

          <div class="choice-grid cols-2">
            <div class="field-block">
              <div class="field-label"><span>4. 会话名称（精确到秒自动生成，可手动改）</span></div>
              <div class="form-row">
                <input id="inReqSession" class="glass-input" type="text" value="" placeholder="留空按秒生成，如 colab_a100_20261129_160215" />
                <button type="button" id="btnGenSessionName" class="pill-btn xs" title="按当前时间（精确到秒）重新生成会话名">🕒 时间名</button>
              </div>
            </div>
            <div class="field-block">
              <div class="field-label"><span>5. 申请模式</span></div>
              <select id="selReqMode" class="glass-select">
                <option value="loop" selected>持续循环，直到申请成功</option>
                <option value="once">仅申请一次</option>
              </select>
            </div>
          </div>

          <div class="field-block">
            <div class="field-label">
              <span>6. 聚合申请（可选 · 多账号同时抢一张卡）</span>
              <span class="field-hint">谁先抢到就用谁并取消其余；若同时抢到则随机保留 1 个并释放多余卡；无积分账号自动不可选</span>
            </div>
            <div class="agg-box">
              <div class="switch-row">
                <label class="toggle-pill"><input id="chkReqAgg" type="checkbox" /> 启用聚合申请（多账号同时竞速）</label>
                <span id="reqAggCountHint" class="field-hint">未启用</span>
              </div>
              <div id="reqAggAccChoices" class="agg-acc-list hidden"></div>
            </div>
          </div>

          <div class="ctrl-row" style="margin-top:4px">
            <button type="button" id="btnReqAdd" class="pill-btn primary btn-lg">▶ 开始申请</button>
            <button type="button" class="pill-btn btn-lg" onclick="selectReqTab('home')">🏠 回到首页</button>
          </div>
        </article>

        <article class="glass req-card">
          <div class="req-hero">
            <div class="card-head">
              <span id="tdTitle" class="card-title" style="font-size:15px">待启动的新任务</span>
              <span id="tdPhaseBadge" class="badge">未启动</span>
            </div>
            <div id="tdCountdown" class="req-countdown idle">未启动</div>
            <div id="tdLastResult" class="empty-hint" style="font-size:12.5px;color:var(--text-2)">请在左侧选好账号、显卡型号和间隔后，点击「▶ 开始申请」。</div>
            <div class="specs-strip">
              <span class="spec-pill">会话 <b id="tdSession">--</b></span>
              <span class="spec-pill">轮次 <b id="tdAttempts">0 次</b></span>
              <span class="spec-pill">间隔 <b id="tdInterval">--</b></span>
              <span class="spec-pill">最近尝试 <b id="tdLastAt">--</b></span>
            </div>
            <div class="ctrl-row" style="margin-top:4px">
              <button type="button" id="tdBtnRetry" class="pill-btn primary" disabled>⚡ 立即试一次</button>
              <button type="button" id="tdBtnStop" class="pill-btn danger" disabled>⏹ 停止任务</button>
              <button type="button" id="tdBtnClose" class="pill-btn" disabled>✕ 关闭标签</button>
              <button type="button" class="pill-btn" onclick="selectReqTab('new')">＋ 再新建任务</button>
            </div>
          </div>
          <div class="card-head">
            <span class="card-title">当前标签页申请日志</span>
          </div>
          <div id="tdLogFeed" class="feed-list">
            <div class="empty-hint" style="padding:14px;text-align:center">启动后将在此实时显示本任务的每轮申请记录</div>
          </div>
        </article>
      </section>
    </div>

    <!-- VIEW 3: LEDGER HISTORY -->
    <div id="viewHistory" class="view-pane hidden">
      <section class="ledger-kpis">
        <article class="glass lkpi">
          <span class="lkpi-label">累计消耗积分</span>
          <span id="hTotCredits" class="lkpi-val">0.00 CU</span>
          <span id="hAccSplit" class="lkpi-sub">--</span>
        </article>
        <article class="glass lkpi">
          <span class="lkpi-label">累计使用显卡时长</span>
          <span id="hTotDuration" class="lkpi-val">0m</span>
          <span id="hAccDur" class="lkpi-sub">--</span>
        </article>
        <article class="glass lkpi">
          <span class="lkpi-label">历史会话总计</span>
          <span id="hTotSessions" class="lkpi-val">0 次</span>
          <span class="lkpi-sub">自动持久化保存于本机</span>
        </article>
        <article class="glass lkpi">
          <span class="lkpi-label">按显卡型号消耗分布</span>
          <div id="hHwChips" class="hw-chips"><span class="empty-hint">暂无历史记录</span></div>
        </article>
      </section>

      <article class="glass panel-card" style="flex:1;min-height:0">
        <div class="ledger-toolbar">
          <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
            <span class="card-title">GPU 使用历史与积分消费明细</span>
            <div class="segmented" id="histAccFilter"></div>
          </div>
          <div style="display:flex;gap:8px">
            <button id="btnExportCsv" class="pill-btn primary">⬇ 导出 CSV 账单</button>
            <button id="btnClearEnded" class="pill-btn danger">清理已结束记录</button>
          </div>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>状态</th>
                <th>账号</th>
                <th>会话名</th>
                <th>显卡型号</th>
                <th>开始时间</th>
                <th>结束时间</th>
                <th>使用时长</th>
                <th>计费速率</th>
                <th>消耗积分 (CU)</th>
                <th>余额变化</th>
                <th>峰值显存 / 功耗</th>
              </tr>
            </thead>
            <tbody id="historyBody">
              <tr><td colspan="11" style="text-align:center;color:var(--text-3);padding:26px">暂无历史使用记录</td></tr>
            </tbody>
          </table>
        </div>
      </article>
    </div>

    <!-- VIEW 4: AI COLLABORATION PROMPT -->
    <div id="viewPrompt" class="view-pane hidden">
      <article class="glass prompt-card">
        <div class="prompt-toolbar">
          <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
            <span class="card-title">AI 编程助手协作提示词（根据本机配置自动生成）</span>
            <span id="promptSyncBadge" class="badge blue">已同步账号</span>
          </div>
          <div class="prompt-actions">
            <div class="segmented" id="promptShellSeg">
              <button type="button" class="seg-btn active" data-shell="powershell">PowerShell</button>
              <button type="button" class="seg-btn" data-shell="bash">Bash</button>
            </div>
            <label class="toggle-pill" title="开启后把本机路径替换为通用占位符，方便截图或分享">
              <input id="chkPromptSanitize" type="checkbox" /> 脱敏分享版
            </label>
            <button type="button" id="btnPromptReset" class="pill-btn">↺ 重新生成</button>
            <button type="button" id="btnPromptCopy" class="pill-btn primary btn-copy-xl">📋 一键复制完整提示词</button>
          </div>
        </div>
        <div class="specs-strip">
          <span class="spec-pill">日志路径 <b>/content/&lt;任务名&gt;.log</b></span>
          <span class="spec-pill">进度文件 <b>/content/task_progress.json</b></span>
          <span class="spec-pill">看板地址 <b id="promptServerUrl">http://127.0.0.1:17865/</b></span>
          <span class="spec-pill">当前在线 <b id="promptOnlineSess">0 个会话</b></span>
        </div>
        <textarea id="aiPromptBox" class="prompt-textarea" spellcheck="false" placeholder="正在根据本机账号配置生成协作提示词..."></textarea>
      </article>
    </div>
  </div>

  <div id="toastBar" class="toast-bar"></div>

  <!-- SETTINGS & MULTI-ACCOUNT MODAL (UP TO 5 ACCOUNTS) -->
  <div id="settingsModal" class="modal-backdrop">
    <div class="glass modal-card modal-fixed-head">
      <div class="modal-head-bar">
        <div class="modal-title">账号管理（最多 5 个）与全局设置</div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <button type="button" class="pill-btn primary" style="padding:7.5px 15px;font-size:12.5px" onclick="saveSettingsModal()">💾 保存配置并刷新</button>
          <button id="btnAddAccount" type="button" class="pill-btn" style="padding:7.5px 14px;font-size:12.5px">＋ 新增账号</button>
          <button type="button" class="pill-btn" style="padding:7.5px 14px;font-size:12.5px" onclick="closeModal('settingsModal')">取消</button>
        </div>
      </div>

      <div class="modal-scroll-body">
        <div class="alert-panel-box" id="updatePanelBox">
          <div class="switch-row">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              <span class="badge blue" id="updCurVerBadge">当前版本 v5.6</span>
              <span class="field-hint" id="updStatusText">尚未检查更新</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <button type="button" id="btnCheckUpdate" class="pill-btn xs" onclick="checkForAppUpdate()">🔄 检查更新</button>
              <button type="button" id="btnApplyUpdate" class="pill-btn primary xs hidden" onclick="promptApplyAppUpdate()">⬇ 立即更新</button>
              <button type="button" id="btnOpenReleasePage" class="pill-btn xs hidden" onclick="openAppReleasePage()">🌐 发布页</button>
            </div>
          </div>
          <div id="updProgWrap" class="hidden" style="display:flex;flex-direction:column;gap:4px">
            <div class="update-prog-track"><div id="updProgFill" class="update-prog-fill" style="width:0%"></div></div>
          </div>
          <div id="updNotesBox" class="update-notes hidden"></div>
        </div>

        <div class="choice-grid cols-2">
          <div class="form-group">
            <label>Colab CLI 路径 (colab.exe)</label>
            <div class="form-row">
              <input id="inColabExe" class="glass-input" type="text" />
              <button type="button" class="pill-btn xs" onclick="browseInto('inColabExe')">浏览</button>
            </div>
          </div>
          <div class="form-group">
            <label>默认日志路径（auto 自动追踪最新 .log）</label>
            <input id="inLogPath" class="glass-input" type="text" />
          </div>
        </div>

        <div class="alert-panel-box">
          <div class="switch-row">
            <label class="toggle-pill"><input id="chkAutoStopIdle" type="checkbox" checked /> 申请到卡后无操作自动释放（闲置保护）</label>
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <div class="segmented compact" id="idleModalPresetSeg">
                <button type="button" class="seg-btn" data-min="15">15m</button>
                <button type="button" class="seg-btn active" data-min="30">30m</button>
                <button type="button" class="seg-btn" data-min="45">45m</button>
                <button type="button" class="seg-btn" data-min="60">60m</button>
                <button type="button" class="seg-btn" data-min="120">120m</button>
              </div>
              <span class="field-hint">无操作时长</span>
              <input id="inAutoStopMinutes" class="glass-input idle-min-input" type="number" min="5" max="720" value="30" />
              <span class="field-hint">分钟</span>
            </div>
          </div>
          <div class="field-hint">默认 30 分钟，可自行调整（5–720 分钟）。仅在 GPU 低负载 (&lt;5%)、CPU 低负载 (&lt;25%)、无活跃内核且无新日志/CLI 操作达到设定时长后自动停止释放；断网或复核失败时暂缓释放，避免误杀训练。提前 3 分钟弹窗与语音提醒。</div>
        </div>

        <div id="accountsEditorList" style="display:flex;flex-direction:column;gap:9px"></div>
      </div>
    </div>
  </div>

  <!-- CUSTOM IDLE AUTO-STOP MODAL -->
  <div id="idleCustomModal" class="modal-backdrop" style="z-index:65">
    <div class="glass modal-card" style="width:400px">
      <div class="modal-title">自定义闲置自动释放时长</div>
      <div class="confirm-text" style="font-size:12px;color:var(--text-2)">连续无操作达到设定分钟数后自动停止并释放显卡（默认 30 分钟，可填 5–720 分钟）。确认后会保存设置并立即重置闲置计时。</div>
      <div class="segmented compact" id="idleCustomPresetSeg" style="justify-content:center">
        <button type="button" class="seg-btn" data-min="15">15m</button>
        <button type="button" class="seg-btn" data-min="20">20m</button>
        <button type="button" class="seg-btn" data-min="30">30m</button>
        <button type="button" class="seg-btn" data-min="45">45m</button>
        <button type="button" class="seg-btn" data-min="60">60m</button>
        <button type="button" class="seg-btn" data-min="120">120m</button>
      </div>
      <div style="display:flex;align-items:center;justify-content:center;gap:8px;padding:4px 0">
        <input id="inIdleCustomMinutes" class="glass-input idle-modal-input" type="number" min="5" max="720" value="30" />
        <span style="font-size:13px;font-weight:700;color:var(--text-2)">分钟</span>
      </div>
      <div class="modal-actions">
        <button type="button" class="pill-btn" onclick="closeIdleCustomModal()">取消</button>
        <button type="button" id="btnIdleCustomConfirm" class="pill-btn primary">✓ 确认并重置计时</button>
      </div>
    </div>
  </div>

  <!-- UNIFIED SAFETY CONFIRMATION MODAL (supports optional typed confirmation) -->
  <div id="confirmModal" class="modal-backdrop" style="z-index:60">
    <div class="glass modal-card" style="width:460px">
      <div id="confirmModalTitle" class="modal-title" style="color:var(--ios-red)">确认操作？</div>
      <div id="confirmModalText" class="confirm-text"></div>
      <div id="confirmGuardWrap" class="form-group hidden" style="margin-top:4px">
        <label id="confirmGuardLabel" style="color:var(--ios-red);font-weight:700">请输入「确认删除」以解锁删除按钮</label>
        <input id="confirmGuardInput" class="glass-input" type="text" autocomplete="off" placeholder="请输入：确认删除" />
      </div>
      <div class="modal-actions">
        <button type="button" class="pill-btn" onclick="closeConfirmModal()">取消</button>
        <button type="button" id="btnConfirmAction" class="pill-btn danger">确认</button>
      </div>
    </div>
  </div>

<script>
const CIRC = 2 * Math.PI * 35;
const MAX_ACCOUNTS = 5;
let latestState = null;
let currentView = "live";
let histFilterAcc = "all";
let toastTimer = null;
let pollingBusy = false;
let reqFormInitialized = false;
let lastSeenAlertId = 0;

let formReqAcc = "acc1";
let formReqGpu = "A100";
let formReqAggEnabled = false;
let formReqAggAccounts = [];
let activeReqTab = "home"; // "home" | "new" | task_id

function isZeroBalanceSnap(sp) {
  return Boolean(sp && sp.ok && sp.balance != null && Number(sp.balance) <= 0);
}
let lastAccountsTrackSig = "";
let pendingStopAction = null; // { mode: "single", key } | { mode: "all" }
let editingAccounts = [];

async function apiPost(path, payload) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload || {}),
  });
  return res.json();
}

function showToast(msg, ms) {
  const el = document.getElementById("toastBar");
  el.textContent = msg;
  el.classList.add("show");
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), ms || 3200);
}

function switchView(viewName) {
  currentView = viewName;
  document.querySelectorAll("#viewNav .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.view === currentView));
  document.getElementById("viewLive").classList.toggle("hidden", currentView !== "live");
  document.getElementById("viewRequest").classList.toggle("hidden", currentView !== "request");
  document.getElementById("viewHistory").classList.toggle("hidden", currentView !== "history");
  document.getElementById("viewPrompt").classList.toggle("hidden", currentView !== "prompt");
  if (currentView === "live" && latestState) setTimeout(() => renderState(latestState), 30);
  if (currentView === "prompt" && latestState) renderAiPromptPanel(latestState);
}

function fmtDuration(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
  if (m > 0) return `${m}m ${String(r).padStart(2, "0")}s`;
  return `${r}s`;
}

function fmtMMSS(sec) {
  const s = Math.max(0, Math.ceil(Number(sec) || 0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function maskEmailInText(s) {
  return String(s || "").replace(/([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})/g, (_, local, dom) => {
    const shortDom = dom.replace(/\.(com|cn|net|org|edu)$/i, "");
    const prefix = local.length > 3 ? local.slice(0, 3) : local.slice(0, 1);
    return `${prefix}***@${shortDom}`;
  });
}

const ACCEL_META = {
  H100: { label: "H100", highMem: "optional", hint: "H100 可尝试高内存（若仅单规格，Colab 将自动忽略）" },
  G4:   { label: "PRO 6000", highMem: "optional", hint: "PRO 6000 (96G) 可尝试高内存（若仅单规格，Colab 将自动忽略）" },
  A100: { label: "A100", highMem: "yes", hint: "A100 支持高内存版（系统内存约 83GB → 167GB）" },
  L4:   { label: "L4", highMem: "no", hint: "L4 仅提供单一内存规格，不支持 --high-mem（已禁用）" },
  T4:   { label: "T4", highMem: "yes", hint: "T4 支持高内存版（系统内存约 12.7GB → 51GB）" },
  V6E1: { label: "TPU v6e", highMem: "no", hint: "TPU v6e (32G HBM) 仅单一规格，不支持 --high-mem（已禁用）" },
  V5E1: { label: "TPU v5e", highMem: "no", hint: "TPU v5e (16G HBM) 仅单一规格，不支持 --high-mem（已禁用）" },
};

function accelDisplay(code, highMem) {
  const k = String(code || "").trim().toUpperCase();
  const meta = ACCEL_META[k];
  const base = meta ? meta.label : (String(code || "GPU").trim() || "GPU");
  if (highMem && meta && meta.highMem !== "no") return `${base} 高内存`;
  return base;
}

function setRing(id, ratio) {
  const el = document.getElementById(id);
  const clamped = Math.max(0, Math.min(1, Number.isFinite(ratio) ? ratio : 0));
  el.style.strokeDashoffset = (CIRC * (1 - clamped)).toFixed(2);
}

function drawChart(canvasId, sA, sB, colA, colB, yMax, refLine) {
  const canvas = document.getElementById(canvasId);
  if (!canvas) return;
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  const w = Math.max(rect.width, 200);
  const h = Math.max(rect.height, 80);
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  const gridCol = "rgba(15, 23, 42, 0.07)";
  const txtCol = "#94A3B8";
  const padL = 34, padR = 10, padT = 8, padB = 10;
  const pw = w - padL - padR, ph = h - padT - padB;

  let maxVal = yMax;
  if (maxVal === "auto") {
    const all = [...sA, ...sB];
    if (refLine) all.push(refLine);
    maxVal = all.length ? Math.max(Math.max(...all) * 1.15, 60) : 120;
  }

  ctx.font = "10px Consolas, monospace";
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (let i = 0; i <= 4; i++) {
    const frac = i / 4;
    const y = padT + ph * (1 - frac);
    ctx.strokeStyle = gridCol;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(w - padR, y);
    ctx.stroke();
    if (i === 0 || i === 2 || i === 4) {
      ctx.fillStyle = txtCol;
      ctx.fillText(Math.round(maxVal * frac), padL - 6, y);
    }
  }

  if (refLine && maxVal > 0) {
    const ry = padT + ph * (1 - Math.min(refLine / maxVal, 1));
    ctx.save();
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = "rgba(217, 119, 6, 0.45)";
    ctx.beginPath();
    ctx.moveTo(padL, ry);
    ctx.lineTo(w - padR, ry);
    ctx.stroke();
    ctx.restore();
  }

  function plotSeries(arr, color, fillAlpha) {
    if (!arr || !arr.length) return;
    const n = arr.length;
    const step = pw / Math.max(59, n - 1);
    const startX = w - padR - step * (n - 1);
    const pts = arr.map((v, i) => [
      startX + i * step,
      padT + ph * (1 - Math.max(0, Math.min(v / maxVal, 1)))
    ]);

    if (pts.length >= 2) {
      const grad = ctx.createLinearGradient(0, padT, 0, padT + ph);
      grad.addColorStop(0, color + fillAlpha);
      grad.addColorStop(1, color + "00");
      ctx.beginPath();
      ctx.moveTo(pts[0][0], padT + ph);
      pts.forEach(([x, y]) => ctx.lineTo(x, y));
      ctx.lineTo(pts[pts.length - 1][0], padT + ph);
      ctx.closePath();
      ctx.fillStyle = grad;
      ctx.fill();

      ctx.beginPath();
      pts.forEach(([x, y], i) => i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y));
      ctx.strokeStyle = color;
      ctx.lineWidth = 2;
      ctx.lineJoin = "round";
      ctx.stroke();
    }
    const [lx, ly] = pts[pts.length - 1];
    ctx.beginPath();
    ctx.arc(lx, ly, 3.2, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
  }

  if (!sA.length && !sB.length) {
    ctx.fillStyle = txtCol;
    ctx.textAlign = "center";
    ctx.font = "12px 'Microsoft YaHei UI', sans-serif";
    ctx.fillText("当前无活跃 GPU 采样", padL + pw / 2, padT + ph / 2);
    return;
  }

  plotSeries(sA, colA, "26");
  plotSeries(sB, colB, "1F");
}

let pendingConfirmHandler = null;
let pendingConfirmRequiredText = "";

function closeConfirmModal() {
  pendingConfirmHandler = null;
  pendingConfirmRequiredText = "";
  const modal = document.getElementById("confirmModal");
  if (modal) modal.classList.remove("open");
}

function openConfirmModal({ title, text, confirmText = "确认", requireText = "", onConfirm }) {
  pendingConfirmHandler = onConfirm;
  pendingConfirmRequiredText = String(requireText || "");
  document.getElementById("confirmModalTitle").textContent = title || "确认操作？";
  document.getElementById("confirmModalText").textContent = text || "";
  const btn = document.getElementById("btnConfirmAction");
  btn.textContent = confirmText || "确认";
  const wrap = document.getElementById("confirmGuardWrap");
  const lbl = document.getElementById("confirmGuardLabel");
  const inp = document.getElementById("confirmGuardInput");
  if (pendingConfirmRequiredText) {
    wrap.classList.remove("hidden");
    lbl.textContent = `此操作不可恢复，请手动输入「${pendingConfirmRequiredText}」以解锁按钮：`;
    inp.value = "";
    inp.placeholder = `请输入：${pendingConfirmRequiredText}`;
    btn.disabled = true;
  } else {
    wrap.classList.add("hidden");
    inp.value = "";
    btn.disabled = false;
  }
  document.getElementById("confirmModal").classList.add("open");
  if (pendingConfirmRequiredText) {
    setTimeout(() => inp.focus(), 60);
  }
}

function promptReleaseSession(key) {
  if (!latestState) return;
  const s = (latestState.all_sessions || []).find((x) => x.key === key);
  if (!s) return;
  const hwDisp = accelDisplay(s.hardware, /high/i.test(s.shape || ""));
  openConfirmModal({
    title: "确认手动释放这张算力会话？",
    text: `即将释放：${s.account_short} · ${hwDisp} · ${s.name}\n节点：${s.endpoint}\n\n释放后将立即中断该实例上正在运行的任务并停止计费，/content 临时盘未下载的文件将被清空。`,
    confirmText: "确认释放",
    onConfirm: async () => {
      document.getElementById("statusChip").textContent = "正在释放算力会话...";
      const r = await apiPost("/api/stop_session", { key });
      showToast(r.ok ? `已释放 ${r.label || hwDisp}` : `释放失败: ${r.message || ""}`);
      pollNow();
    },
  });
}

function promptReleaseAllSessions() {
  if (!latestState) return;
  const all = latestState.all_sessions || [];
  if (!all.length) return;
  const lines = all.map((s) => `• ${s.account_short} · ${accelDisplay(s.hardware, /high/i.test(s.shape || ""))} · ${s.name} (${s.endpoint})`).join("\n");
  openConfirmModal({
    title: `确认释放全部 ${all.length} 个在线算力会话？`,
    text: `即将同时释放以下全部在线会话：\n${lines}\n\n释放后所有实例上运行中的任务都会立即终止并停止计费。确认继续？`,
    confirmText: `确认释放全部 (${all.length})`,
    onConfirm: async () => {
      document.getElementById("statusChip").textContent = "正在释放全部算力会话...";
      const r = await apiPost("/api/stop_all_sessions");
      showToast(`已释放 ${r.stopped || 0} 个算力会话` + (r.failed ? `（${r.failed} 个失败）` : ""));
      pollNow();
    },
  });
}

function scrollAccountsTrack(delta) {
  const el = document.getElementById("accountsTrack");
  if (el) el.scrollBy({ left: delta, behavior: "smooth" });
}

function selectSessionKey(key) {
  if (key) apiPost("/api/select_session", { key }).then(pollNow);
}

function jumpToGpuMonitor(key) {
  if (!key) return;
  switchView("live");
  apiPost("/api/select_session", { key }).then(() => {
    pollNow();
    const sec = document.getElementById("gpuTelemetrySection");
    if (sec) sec.scrollIntoView({ behavior: "smooth", block: "nearest" });
  });
}

let reqSessionAuto = true;
const AUTO_TS_NAME_RE = /^colab_[a-z0-9]+_\d{8}_\d{6}(?:_\d+)?$/i;

function makeTimestampSessionName(gpu) {
  const g = String(gpu || formReqGpu || "a100").toLowerCase().replace(/[^a-z0-9]+/g, "") || "gpu";
  const d = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  const ts = `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}_${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`;
  return `colab_${g}_${ts}`;
}

function refreshAutoSessionName(force = false) {
  const el = document.getElementById("inReqSession");
  if (!el) return;
  const cur = el.value.trim();
  if (force || reqSessionAuto || !cur || AUTO_TS_NAME_RE.test(cur)) {
    reqSessionAuto = true;
    el.value = makeTimestampSessionName(formReqGpu);
    const td = document.getElementById("tdSession");
    if (td && activeReqTab === "new") td.textContent = el.value;
  }
}

function selectReqTab(tabId) {
  activeReqTab = tabId || "home";
  if (activeReqTab === "new") {
    refreshAutoSessionName(true);
  }
  if (latestState) {
    if (activeReqTab !== "home" && activeReqTab !== "new") {
      const t = ((latestState.requester && latestState.requester.tasks) || []).find((x) => x.task_id === activeReqTab);
      if (t) {
        formReqAcc = t.account_id;
        formReqGpu = t.gpu;
        formReqAggEnabled = Boolean(t.is_aggregate);
        if (t.is_aggregate && Array.isArray(t.account_ids)) {
          formReqAggAccounts = [...t.account_ids];
        }
        const aggChk = document.getElementById("chkReqAgg");
        if (aggChk) aggChk.checked = formReqAggEnabled;
        reqSessionAuto = true;
        document.getElementById("inReqInterval").value = t.interval_sec;
        document.getElementById("inReqSession").value = t.session_name;
        document.getElementById("selReqMode").value = t.mode || "loop";
      }
    }
    renderRequesterAndAlerts(latestState);
  }
}

function formatAutoStopBadge(info, autoCfg) {
  if (!autoCfg || !autoCfg.enabled) {
    return { cls: "badge", text: "闲置保护已关", title: "可在「⚙ 账号/设置」中开启" };
  }
  const mins = autoCfg.timeout_minutes || 30;
  if (!info) {
    return { cls: "badge", text: `闲置 ${mins}m`, title: "等待首次活动采样" };
  }
  if (info.stopping) {
    return { cls: "badge err", text: "正在自动释放...", title: "已完成闲置超时判定，正在复核并停止会话" };
  }
  if (info.blocked_reason) {
    return { cls: "badge warn", text: "暂缓自动释放", title: info.blocked_reason };
  }
  const rem = Math.max(0, Number(info.remaining_sec || 0));
  const reason = info.last_active_reason || "开始计时";
  if (info.busy) {
    return { cls: "badge ok", text: `活跃中 · ${mins}m`, title: `最近活动：${reason}` };
  }
  if (rem <= 180) {
    return { cls: "badge warn", text: `${fmtMMSS(rem)} 后释放`, title: `最近活动：${reason}` };
  }
  return { cls: "badge blue", text: `闲置余 ${fmtMMSS(rem)}`, title: `无操作 ${mins} 分钟自动释放 · 最近活动：${reason}` };
}

const AUTO_STOP_PRESETS = [15, 20, 30, 45, 60, 120];
let liveIdlePendingCustom = false;

function clampIdleMinutes(val, fallback = 30) {
  const n = Number(val);
  if (!Number.isFinite(n)) return fallback;
  return Math.max(5, Math.min(720, Math.round(n)));
}

function syncPresetSegButtons(segId, mins) {
  document.querySelectorAll(`#${segId} .seg-btn`).forEach((b) => {
    b.classList.toggle("active", Number(b.dataset.min) === Number(mins));
  });
}

function populateLiveIdleSelectOptions(sel, mins) {
  const curCustomOpt = sel.querySelector('option[data-custom-val="1"]');
  const isPreset = AUTO_STOP_PRESETS.includes(mins);
  if (isPreset) {
    if (curCustomOpt) curCustomOpt.remove();
  } else {
    const label = `${mins} 分钟（自定义）`;
    if (curCustomOpt) {
      curCustomOpt.value = String(mins);
      curCustomOpt.textContent = label;
    } else {
      const customTrigger = sel.querySelector('option[value="custom"]');
      const opt = document.createElement("option");
      opt.value = String(mins);
      opt.textContent = label;
      opt.setAttribute("data-custom-val", "1");
      sel.insertBefore(opt, customTrigger);
    }
  }
}

function syncAutoStopUI(autoStop, activeCount = 0) {
  const enabled = !(autoStop && autoStop.enabled === false);
  const mins = clampIdleMinutes(autoStop ? autoStop.timeout_minutes : 30);
  const activeEl = document.activeElement;

  const chkLive = document.getElementById("chkLiveIdleEnabled");
  if (chkLive) chkLive.checked = enabled;
  const selLive = document.getElementById("selLiveIdlePreset");
  if (selLive && activeEl !== selLive) {
    populateLiveIdleSelectOptions(selLive, mins);
    selLive.value = String(mins);
    selLive.disabled = !enabled;
  }
  const btnLiveConfirm = document.getElementById("btnLiveIdleConfirm");
  if (btnLiveConfirm) {
    btnLiveConfirm.disabled = !enabled;
  }

  const chkHome = document.getElementById("chkAutoStopIdleHome");
  if (chkHome) chkHome.checked = enabled;
  syncPresetSegButtons("idleHomePresetSeg", enabled ? mins : -1);
  const btnHomeCustom = document.getElementById("btnHomeCustomIdle");
  if (btnHomeCustom) {
    const isHomePreset = [15, 30, 60, 120].includes(mins);
    btnHomeCustom.textContent = isHomePreset ? "自定义…" : `自定义(${mins}m)`;
    btnHomeCustom.disabled = !enabled;
  }
  const homeHint = document.getElementById("idleHomeStatusHint");
  if (homeHint) {
    const warnTxt = mins >= 6 ? "（提前 3 分钟提醒）" : "（到期复核后直接释放）";
    homeHint.textContent = enabled
      ? `连续 ${mins} 分钟无操作自动释放${warnTxt}`
      : "闲置自动释放已关闭，请留意及时手动释放算力";
  }
  const btnHomeReset = document.getElementById("btnHomeResetIdle");
  if (btnHomeReset) {
    btnHomeReset.disabled = !(enabled && activeCount > 0);
  }
}

async function saveAutoStopConfig(patch, toastMsg) {
  const body = {};
  if (typeof patch.enabled === "boolean") body.enabled = patch.enabled;
  if (patch.minutes !== undefined) body.minutes = clampIdleMinutes(patch.minutes);
  if (patch.reset_timer) body.reset_timer = true;
  const res = await apiPost("/api/auto_stop/config", body);
  if (res && res.ok) {
    if (latestState) {
      latestState.settings = latestState.settings || {};
      latestState.settings.auto_stop_idle_enabled = res.auto_stop_idle_enabled;
      latestState.settings.auto_stop_idle_minutes = res.auto_stop_idle_minutes;
      latestState.auto_stop = latestState.auto_stop || {};
      latestState.auto_stop.enabled = res.auto_stop_idle_enabled;
      latestState.auto_stop.timeout_minutes = res.auto_stop_idle_minutes;
      const allSess = latestState.all_sessions || [];
      syncAutoStopUI(latestState.auto_stop, allSess.length);
    }
    if (toastMsg) showToast(toastMsg(res));
    pollNow();
  }
  return res;
}

function openIdleCustomModal() {
  const curMins = clampIdleMinutes(latestState && latestState.auto_stop ? latestState.auto_stop.timeout_minutes : 30);
  const inEl = document.getElementById("inIdleCustomMinutes");
  if (inEl) inEl.value = String(curMins);
  syncPresetSegButtons("idleCustomPresetSeg", curMins);
  document.getElementById("idleCustomModal").classList.add("open");
  if (inEl) {
    setTimeout(() => { inEl.focus(); inEl.select(); }, 40);
  }
}

function closeIdleCustomModal() {
  document.getElementById("idleCustomModal").classList.remove("open");
  if (liveIdlePendingCustom) {
    liveIdlePendingCustom = false;
    const sel = document.getElementById("selLiveIdlePreset");
    const mins = clampIdleMinutes(latestState && latestState.auto_stop ? latestState.auto_stop.timeout_minutes : 30);
    if (sel) {
      populateLiveIdleSelectOptions(sel, mins);
      sel.value = String(mins);
    }
  }
}

function ensureGlobalSummaryCard() {
  const wrap = document.getElementById("globalSummaryWrap");
  if (!wrap) return null;
  let card = document.getElementById("globalSummaryCard");
  if (card) return card;
  wrap.innerHTML = `
    <article class="glass acc-card" id="globalSummaryCard">
      <div class="card-head">
        <span class="card-title">全局汇总与手动释放</span>
        <span class="badge ok" id="gsRateBadge">总计费 0.00/hr</span>
      </div>
      <div class="balance-row">
        <div><span class="balance-num" id="gsTotalBal">--</span><span class="balance-unit">总积分 CU</span></div>
        <span class="rate-val" id="gsActiveCount" style="color:var(--ios-blue)">0 活跃</span>
      </div>
      <div class="ctrl-row">
        <select class="glass-select" id="gsSessionSelect" onchange="jumpToGpuMonitor(this.value)"></select>
        <button type="button" class="pill-btn danger xs" id="gsBtnReleaseCur">释放当前</button>
        <button type="button" class="pill-btn danger xs" id="gsBtnReleaseAll" onclick="promptReleaseAllSessions()">释放全部</button>
      </div>
      <div class="idle-inline-row" id="gsIdleControlRow">
        <label class="toggle-pill" style="font-size:11.5px;gap:5px;white-space:nowrap;flex:none" title="开启后连续无操作达到设定分钟数自动释放显卡">
          <input id="chkLiveIdleEnabled" type="checkbox" checked style="width:14px;height:14px" /> 闲置释放
        </label>
        <div class="idle-inline-controls">
          <select id="selLiveIdlePreset" class="glass-select idle-select" title="选择无操作自动释放时长">
            <option value="15">15 分钟</option>
            <option value="20">20 分钟</option>
            <option value="30" selected>30 分钟</option>
            <option value="45">45 分钟</option>
            <option value="60">60 分钟</option>
            <option value="120">120 分钟</option>
            <option value="custom">自定义…</option>
          </select>
          <button type="button" id="btnLiveIdleConfirm" class="pill-btn primary xs" title="确认所选时长并重置闲置计时">确认</button>
        </div>
      </div>
      <div id="gsAutoStatusRow" class="hidden" style="display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:wrap">
        <div style="display:flex;align-items:center;gap:6px;min-width:0">
          <span id="gsAutoBadge" class="badge"></span>
          <span id="gsAutoSummary" class="empty-hint"></span>
        </div>
        <button type="button" id="gsBtnResetIdle" class="pill-btn xs" onclick="resetIdleTimer('')" title="重置所有在线显卡的闲置计时">↺ 重置计时</button>
      </div>
      <div class="empty-hint" id="gsMetaTxt"></div>
    </article>`;

  document.getElementById("gsBtnReleaseCur").onclick = () => {
    const k = (latestState && latestState.selected_session_key) || "";
    if (k) promptReleaseSession(k);
  };
  document.getElementById("chkLiveIdleEnabled").onchange = (e) => {
    saveAutoStopConfig(
      { enabled: Boolean(e.target.checked) },
      (r) => r.auto_stop_idle_enabled
        ? `已开启闲置自动释放（${r.auto_stop_idle_minutes} 分钟无操作）`
        : "已关闭闲置自动释放"
    );
  };
  document.getElementById("selLiveIdlePreset").onchange = (e) => {
    const val = e.target.value;
    if (val === "custom") {
      liveIdlePendingCustom = true;
      openIdleCustomModal();
    }
  };
  document.getElementById("btnLiveIdleConfirm").onclick = () => {
    const sel = document.getElementById("selLiveIdlePreset");
    if (!sel) return;
    if (sel.value === "custom") {
      liveIdlePendingCustom = true;
      openIdleCustomModal();
      return;
    }
    const mins = clampIdleMinutes(sel.value);
    saveAutoStopConfig(
      { enabled: true, minutes: mins, reset_timer: true },
      (r) => `已设为 ${r.auto_stop_idle_minutes} 分钟无操作释放，并已重置计时`
    );
  };
  return document.getElementById("globalSummaryCard");
}

async function resetIdleTimer(key) {
  const res = await apiPost("/api/auto_stop/reset", { key: key || "" });
  if (res && res.ok) {
    showToast(key ? "已重置该会话的闲置自动释放计时" : "已重置全部在线会话的闲置计时");
    pollNow();
  }
}

function renderAccountsGrid(st) {
  const order = st.account_order || Object.keys(st.accounts || {});
  const accs = st.accounts || {};
  const selectedKey = st.selected_session_key || "";
  const allSess = st.all_sessions || [];

  let totBal = 0;
  let totRate = 0;
  let anyOk = false;
  const accCards = [];

  order.forEach((aid) => {
    const snap = accs[aid];
    if (!snap) return;
    let badgeCls = "badge";
    let badgeTxt = "查询中";
    let balTxt = "--";
    let rateTxt = "-- /hr";
    let rateCol = "var(--text-3)";
    let actTxt = snap.error || "正在查询...";
    let etaTxt = "";
    let sessHtml = "";

    if (!snap.enabled) {
      badgeTxt = "已停用";
      actTxt = "在「⚙ 账号/设置」中可重新启用";
    } else if (snap.ok) {
      anyOk = true;
      const b = Number(snap.balance || 0);
      const r = Number(snap.usage_rate || 0);
      const isStale = Boolean(snap.stale);
      const errStreak = Number(snap.consecutive_errors || 0);
      totBal += b;
      totRate += r;
      if (isStale) {
        if (errStreak >= 3) {
          badgeCls = "badge err";
          badgeTxt = `连接中断 · ${snap.updated_at || "--"}`;
        } else {
          badgeCls = "badge warn";
          badgeTxt = (r > 0 || (snap.sessions && snap.sessions.length))
            ? `波动重连中 · ${snap.updated_at || "--"}`
            : `同步波动 · ${snap.updated_at || "--"}`;
        }
      } else {
        badgeCls = r > 0 ? "badge burn" : "badge ok";
        badgeTxt = r > 0 ? `运行中 · ${snap.updated_at}` : `在线 · ${snap.updated_at}`;
      }
      balTxt = b.toFixed(2);
      rateTxt = `${r.toFixed(2)} /hr`;
      rateCol = r > 0 ? "var(--ios-amber)" : "var(--ios-green)";
      actTxt = `活跃会话: ${snap.active_assignments}`;
      etaTxt = r > 0.001 ? `预计续航: 约 ${(b / r).toFixed(1)}h` : "预计续航: 闲置不扣费";
      if (snap.sessions && snap.sessions.length) {
        sessHtml = snap.sessions.map((s) => `
          <span class="sess-chip-group ${s.key === selectedKey ? "selected" : ""}" style="padding:3px 10px">
            <span class="sess-chip-lbl" style="padding-right:0" title="点击跳转到该算力实时监控 (${escapeHtml(s.endpoint)})" onclick="jumpToGpuMonitor('${escapeHtml(s.key)}')">${escapeHtml(s.name)} · ${escapeHtml(accelDisplay(s.hardware, /high/i.test(s.shape || "")))}</span>
          </span>`).join("");
        if (isStale && snap.stale_reason) {
          sessHtml += `<span class="empty-hint" style="color:var(--ios-amber)" title="${escapeHtml(snap.stale_reason)}">波动校验中</span>`;
        }
      } else if (r > 0.01 || Number(snap.active_assignments || 0) > 0) {
        sessHtml = `<span class="empty-hint" style="color:var(--ios-amber)" title="${escapeHtml(snap.stale_reason || snap.error || "")}">计费进行中，正在重新同步会话列表...</span>`;
      } else if (isStale && snap.stale_reason) {
        sessHtml = `<span class="empty-hint" style="color:var(--ios-amber)" title="${escapeHtml(snap.stale_reason)}">网络短暂波动，自动重连中...</span>`;
      } else {
        sessHtml = '<span class="empty-hint">服务端无运行中的会话</span>';
      }
    } else if (snap.error) {
      badgeCls = "badge err";
      badgeTxt = "异常";
    }

    const badgeTitle = snap.stale_reason || snap.error || "";
    accCards.push(`
      <article class="glass acc-card">
        <div class="card-head">
          <span class="card-title">${escapeHtml(maskEmailInText(snap.title || aid))}</span>
          <span class="${badgeCls}" title="${escapeHtml(badgeTitle)}">${escapeHtml(badgeTxt)}</span>
        </div>
        <div class="balance-row">
          <div><span class="balance-num">${balTxt}</span><span class="balance-unit">CU</span></div>
          <span class="rate-val" style="color:${rateCol}">${rateTxt}</span>
        </div>
        <div class="meta-line">
          <span>${escapeHtml(actTxt)}</span>
          <span>${escapeHtml(etaTxt)}</span>
        </div>
        <div class="sess-pills">${sessHtml}</div>
      </article>`);
  });

  // Preserve horizontal scroll position smoothly when re-rendering accounts track
  const trackHtml = accCards.join("");
  if (trackHtml !== lastAccountsTrackSig) {
    lastAccountsTrackSig = trackHtml;
    const trackEl = document.getElementById("accountsTrack");
    if (trackEl) {
      const prevScroll = trackEl.scrollLeft;
      trackEl.innerHTML = trackHtml;
      trackEl.scrollLeft = prevScroll;
    }
  }
  const hintEl = document.getElementById("accountsScrollHint");
  if (hintEl) {
    hintEl.textContent = `已配置 ${order.length}/${MAX_ACCOUNTS} 个账号 · 可用下方拖动条或滚轮左右滑动查看全部额度（点击会话跳转对应显卡监控）`;
  }

  // Pinned Global Summary & Quick Release card (stable DOM to preserve select/focus state)
  ensureGlobalSummaryCard();
  const activeSess = allSess.find((s) => s.key === selectedKey);
  const autoStop = st.auto_stop || { enabled: true, timeout_minutes: 30, sessions: {} };
  const autoMins = autoStop.timeout_minutes || 30;
  const selOpts = allSess.length
    ? allSess.map((s) => `<option value="${escapeHtml(s.key)}" ${s.key === selectedKey ? "selected" : ""}>${escapeHtml(s.label)}</option>`).join("")
    : '<option value="">无活跃会话</option>';
  const metaTxt = activeSess
    ? `当前监控: ${activeSess.label} (${activeSess.endpoint})`
    : (totRate > 0.01 ? "检测到计费进行中，正在重新同步在线会话..." : `所有账号当前均无运行中的 GPU 会话 · 闲置保护：${autoStop.enabled ? autoMins + "m 无操作自动释放" : "已关闭"}`);

  const rateBadge = document.getElementById("gsRateBadge");
  if (rateBadge) {
    rateBadge.className = `badge ${totRate > 0 ? "burn" : "ok"}`;
    rateBadge.textContent = `总计费 ${totRate.toFixed(2)}/hr`;
  }
  const totBalEl = document.getElementById("gsTotalBal");
  if (totBalEl) totBalEl.textContent = anyOk ? totBal.toFixed(2) : "--";
  const actCntEl = document.getElementById("gsActiveCount");
  if (actCntEl) actCntEl.textContent = `${allSess.length} 活跃`;
  const gsSel = document.getElementById("gsSessionSelect");
  if (gsSel && document.activeElement !== gsSel) {
    const sig = `${selectedKey}|${allSess.map((s) => `${s.key}:${s.label}`).join(",")}`;
    if (gsSel.dataset.sig !== sig) {
      gsSel.dataset.sig = sig;
      gsSel.innerHTML = selOpts;
    }
  }
  const btnCur = document.getElementById("gsBtnReleaseCur");
  if (btnCur) btnCur.disabled = allSess.length === 0;
  const btnAll = document.getElementById("gsBtnReleaseAll");
  if (btnAll) btnAll.disabled = allSess.length <= 1;

  const autoStatusRow = document.getElementById("gsAutoStatusRow");
  if (autoStatusRow) {
    if (allSess.length) {
      autoStatusRow.classList.remove("hidden");
      const curAutoInfo = activeSess && autoStop.sessions ? autoStop.sessions[activeSess.key] : null;
      const ab = formatAutoStopBadge(curAutoInfo, autoStop);
      const minRem = autoStop.min_remaining_sec;
      const summaryText = !autoStop.enabled
        ? "自动释放已关闭"
        : (minRem != null ? `最短剩余 ${fmtMMSS(minRem)}` : `${autoMins}m 自动释放`);
      const abEl = document.getElementById("gsAutoBadge");
      if (abEl) {
        abEl.className = ab.cls;
        abEl.title = ab.title;
        abEl.textContent = ab.text;
      }
      const asEl = document.getElementById("gsAutoSummary");
      if (asEl) {
        asEl.title = ab.title;
        asEl.textContent = summaryText;
      }
      const rBtn = document.getElementById("gsBtnResetIdle");
      if (rBtn) rBtn.classList.toggle("hidden", !autoStop.enabled);
    } else {
      autoStatusRow.classList.add("hidden");
    }
  }
  const metaEl = document.getElementById("gsMetaTxt");
  if (metaEl) metaEl.textContent = metaTxt;
  syncAutoStopUI(autoStop, allSess.length);

  // GPU Telemetry dropdown selector (no release button here, clean switching)
  const gpuSel = document.getElementById("gpuTelemetrySelect");
  if (gpuSel) {
    gpuSel.innerHTML = allSess.length
      ? allSess.map((s) => `<option value="${escapeHtml(s.key)}" ${s.key === selectedKey ? "selected" : ""}>${escapeHtml(s.account_short)} · ${escapeHtml(accelDisplay(s.hardware, /high/i.test(s.shape || "")))} · ${escapeHtml(s.name)}</option>`).join("")
      : '<option value="">当前无在线算力</option>';
  }
}

function syncReqChoiceUI() {
  document.querySelectorAll("#reqAccChoices .choice-tile").forEach((b) => {
    b.classList.toggle("active", b.dataset.acc === formReqAcc);
  });
  document.querySelectorAll("#reqGpuChoices .choice-tile").forEach((b) => {
    b.classList.toggle("active", b.dataset.gpu === formReqGpu);
  });
  const secVal = Number(document.getElementById("inReqInterval").value || 120);
  document.querySelectorAll("#reqIntervalSeg .seg-btn").forEach((b) => {
    b.classList.toggle("active", Number(b.dataset.sec) === secVal);
  });
  const meta = ACCEL_META[String(formReqGpu || "A100").toUpperCase()] || { highMem: "no", hint: "" };
  const hmChk = document.getElementById("chkReqHighMem");
  const hmBox = document.getElementById("reqHighMemBox");
  const hmHint = document.getElementById("reqHighMemHint");
  if (hmChk && hmBox && hmHint) {
    const dis = meta.highMem === "no";
    hmChk.disabled = dis;
    if (dis) hmChk.checked = false;
    hmBox.classList.toggle("disabled", dis);
    hmHint.textContent = meta.hint;
  }
}

function renderRequesterAndAlerts(st) {
  const s = st.settings || {};
  const accList = (s.accounts || []).filter((a) => a.enabled !== false);
  const accSnaps = st.accounts || {};
  const req = st.requester || { active_count: 0, tasks: [], logs: [], now_ts: Date.now() / 1000 };
  const alerts = st.alerts || [];
  const allSess = st.all_sessions || [];

  const eligibleAccs = accList.filter((a) => !isZeroBalanceSnap(accSnaps[a.id]));
  if (!reqFormInitialized && accList.length) {
    reqFormInitialized = true;
    const savedAcc = s.req_account;
    const savedEligible = eligibleAccs.some((a) => a.id === savedAcc);
    formReqAcc = savedEligible ? savedAcc : (eligibleAccs[0] ? eligibleAccs[0].id : accList[0].id);
    formReqGpu = s.req_gpu || "A100";
    formReqAggEnabled = Boolean(s.req_agg_enabled);
    const savedAgg = Array.isArray(s.req_agg_accounts) ? s.req_agg_accounts : [];
    formReqAggAccounts = savedAgg.filter((id) => eligibleAccs.some((a) => a.id === id));
    if (formReqAggEnabled && formReqAggAccounts.length < 2 && eligibleAccs.length >= 2) {
      formReqAggAccounts = eligibleAccs.map((a) => a.id);
    }
    const aggChk = document.getElementById("chkReqAgg");
    if (aggChk) aggChk.checked = formReqAggEnabled;
    const hmChk = document.getElementById("chkReqHighMem");
    if (hmChk) hmChk.checked = Boolean(s.req_high_mem);
    document.getElementById("inReqInterval").value = s.req_interval_sec || 120;
    refreshAutoSessionName(true);
    document.getElementById("selReqMode").value = s.req_mode || "loop";
  }

  // Always auto-exclude zero-balance accounts from selection
  formReqAggAccounts = formReqAggAccounts.filter((id) => eligibleAccs.some((a) => a.id === id));
  if (accList.length && (!accList.some((a) => a.id === formReqAcc) || isZeroBalanceSnap(accSnaps[formReqAcc]))) {
    if (eligibleAccs.length) {
      formReqAcc = eligibleAccs[0].id;
    } else if (!accList.some((a) => a.id === formReqAcc)) {
      formReqAcc = accList[0].id;
    }
  }

  // Dynamic account selector tiles (1..5 accounts, masked email on cards, zero-balance disabled)
  const accChoicesEl = document.getElementById("reqAccChoices");
  accChoicesEl.classList.toggle("dimmed", formReqAggEnabled);
  const accHintEl = document.getElementById("reqAccHint");
  if (accHintEl) {
    accHintEl.textContent = formReqAggEnabled
      ? "已开启第 6 项聚合申请，将以聚合勾选的有积分账号同时竞速"
      : "支持在「⚙ 账号/设置」中增删至最多 5 个账号（无积分账号自动不可选）";
  }
  accChoicesEl.innerHTML = accList.map((a) => {
    const sp = accSnaps[a.id];
    const zero = isZeroBalanceSnap(sp);
    const sub = sp && sp.ok
      ? (zero ? "余额 0.00 CU · 无积分不可选" : `余额 ${Number(sp.balance || 0).toFixed(2)} CU · ${sp.active_assignments} 活跃`)
      : (sp && sp.error ? "查询异常" : "查询中...");
    return `
      <button type="button" class="choice-tile ${!zero && a.id === formReqAcc ? "active" : ""} ${zero ? "zero-bal" : ""}" data-acc="${escapeHtml(a.id)}" ${zero ? "disabled" : ""} onclick="pickReqAcc('${escapeHtml(a.id)}')">
        <span class="ct-main">${escapeHtml(maskEmailInText(a.name))}</span>
        <span class="ct-sub">${escapeHtml(sub)}</span>
      </button>`;
  }).join("");

  // Step 6: Aggregate multi-account race checkboxes (zero-balance accounts disabled & unchecked)
  const aggChkEl = document.getElementById("chkReqAgg");
  if (aggChkEl) aggChkEl.checked = formReqAggEnabled;
  const aggWrap = document.getElementById("reqAggAccChoices");
  const aggHint = document.getElementById("reqAggCountHint");
  if (aggWrap) {
    aggWrap.classList.toggle("hidden", !formReqAggEnabled);
    aggWrap.innerHTML = accList.map((a) => {
      const sp = accSnaps[a.id];
      const zero = isZeroBalanceSnap(sp);
      const checked = !zero && formReqAggAccounts.includes(a.id);
      const balTxt = sp && sp.ok
        ? (zero ? "0.00 CU · 无积分" : `${Number(sp.balance || 0).toFixed(2)} CU`)
        : (sp && sp.error ? "异常" : "查询中");
      return `
        <label class="agg-acc-chip ${checked ? "checked" : ""} ${zero ? "disabled" : ""}">
          <input type="checkbox" ${checked ? "checked" : ""} ${zero ? "disabled" : ""} onchange="toggleReqAggAccount('${escapeHtml(a.id)}', this.checked)" />
          <span>${escapeHtml(a.short_name || a.id)}</span>
          <span class="agg-acc-sub">(${escapeHtml(balTxt)})</span>
        </label>`;
    }).join("");
  }
  if (aggHint) {
    if (!formReqAggEnabled) {
      aggHint.textContent = "未启用";
    } else if (eligibleAccs.length < 2) {
      aggHint.textContent = `当前仅 ${eligibleAccs.length} 个有积分账号，聚合需至少 2 个`;
    } else {
      aggHint.textContent = `已选 ${formReqAggAccounts.length}/${eligibleAccs.length} 个有积分账号并发抢卡`;
    }
  }
  syncReqChoiceUI();

  // Voice & Notify switches
  const voiceOn = s.voice_enabled !== false;
  const notifyOn = s.notify_enabled !== false;
  document.getElementById("chkVoice").checked = voiceOn;
  document.getElementById("chkNotify").checked = notifyOn;
  const qv = document.getElementById("btnQuickVoice");
  qv.textContent = voiceOn ? "🔊 语音开" : "🔇 静音";
  qv.className = "pill-btn " + (voiceOn ? "voice-on" : "voice-off");

  // Topbar live pill
  const activeCount = req.active_count || 0;
  const tasks = req.tasks || [];
  const pill = document.getElementById("reqLivePill");
  const pillTxt = document.getElementById("reqLivePillText");
  const tabBtn = document.getElementById("tabReqBtn");
  if (activeCount > 0) {
    const activeSummary = tasks
      .filter((t) => t.active)
      .slice(0, 2)
      .map((t) => {
        const rem = t.next_attempt_ts > 0 ? fmtMMSS(t.next_attempt_ts - req.now_ts) : "请求中";
        const gDisp = t.gpu_label || accelDisplay(t.gpu, t.high_mem);
        return `${t.account_short}·${gDisp}(${rem})`;
      })
      .join(" / ");
    pill.classList.add("show");
    pillTxt.textContent = `抢卡中 (${activeCount}) · ${activeSummary}${activeCount > 2 ? " ..." : ""}`;
    tabBtn.innerHTML = `<span class="pulse-dot"></span> 显卡申请 (${activeCount})`;
  } else {
    pill.classList.remove("show");
    tabBtn.textContent = "显卡申请";
  }

  document.getElementById("btnReqStopAll").disabled = activeCount === 0;

  // Browser-style Request Tabbar: Pinned Home + Task Tabs + New Task
  if (activeReqTab !== "home" && activeReqTab !== "new" && !tasks.some((t) => t.task_id === activeReqTab)) {
    activeReqTab = "home";
  }
  const tabBarEl = document.getElementById("reqTabBar");
  const homeTabHtml = `<div class="req-tab ${activeReqTab === "home" ? "active" : ""}" onclick="selectReqTab('home')">🏠 首页</div>`;
  const tabsHtml = tasks.map((t) => {
    const dot = t.active
      ? '<span class="pulse-dot"></span>'
      : (t.phase === "acquired" ? '<span style="color:var(--ios-green)">✓</span>' : '<span style="color:var(--text-3)">•</span>');
    const rem = t.active && t.phase === "waiting" && t.next_attempt_ts > 0
      ? ` ${fmtMMSS(t.next_attempt_ts - req.now_ts)}`
      : (t.phase === "requesting" ? " 请求中" : "");
    const gDisp = t.gpu_label || accelDisplay(t.gpu, t.high_mem);
    return `
      <div class="req-tab ${activeReqTab === t.task_id ? "active" : ""}" onclick="selectReqTab('${t.task_id}')">
        ${dot}
        <span>${escapeHtml(t.account_short)} · ${escapeHtml(gDisp)}${rem}</span>
        <button type="button" class="req-tab-close" title="关闭并停止该任务" onclick="event.stopPropagation();removeReqTask('${t.task_id}')">×</button>
      </div>`;
  }).join("");
  tabBarEl.innerHTML = homeTabHtml + tabsHtml +
    `<button type="button" class="req-tab-new ${activeReqTab === "new" ? "active" : ""}" onclick="selectReqTab('new')">＋ 新建任务</button>`;

  const showHome = activeReqTab === "home";
  const showNew = activeReqTab === "new";
  const showDetail = !showHome && !showNew;
  document.getElementById("reqHomePane").classList.toggle("hidden", !showHome);
  document.getElementById("reqTaskWorkPane").classList.toggle("hidden", showHome);

  const phaseLabel = {
    checking: ["检查中", "badge blue"],
    requesting: ["正在请求 GPU", "badge burn"],
    waiting: ["倒计时等待", "badge blue"],
    acquired: ["已申请成功！", "badge ok"],
    stopped: ["已手动停止", "badge"],
    failed: ["申请未成功", "badge err"],
  };

  // Home overview task list
  const hqBadge = document.getElementById("reqHomeQueueBadge");
  if (hqBadge) {
    hqBadge.textContent = `${activeCount} 个运行中 · 共 ${tasks.length} 项`;
    hqBadge.className = activeCount > 0 ? "badge blue" : "badge";
  }
  const homeTaskEl = document.getElementById("reqHomeTaskList");
  if (homeTaskEl) {
    homeTaskEl.innerHTML = tasks.length
      ? tasks.map((t) => {
        const [pTxt, pCls] = phaseLabel[t.phase] || ["空闲", "badge"];
        const rem = t.active && t.phase === "waiting" && t.next_attempt_ts > 0
          ? `下次 ${fmtMMSS(t.next_attempt_ts - req.now_ts)}`
          : (t.phase === "requesting" ? "请求中..." : "");
        const gDisp = t.gpu_label || accelDisplay(t.gpu, t.high_mem);
        return `
          <div class="task-row" style="cursor:pointer" onclick="selectReqTab('${t.task_id}')">
            <div class="task-row-top">
              <div class="task-title">
                <span class="${pCls}">${pTxt}</span>
                <span>${escapeHtml(t.account_short)} · ${escapeHtml(gDisp)}</span>
                <span class="empty-hint">(${escapeHtml(t.session_name)})</span>
              </div>
              <div class="task-btns">
                ${rem ? `<span class="task-cd">${rem}</span>` : ""}
                ${t.active ? `<button type="button" class="pill-btn danger xs" onclick="event.stopPropagation();stopReqTask('${t.task_id}')">⏹ 停止</button>` : `<button type="button" class="pill-btn xs" onclick="event.stopPropagation();removeReqTask('${t.task_id}')">✕ 移除</button>`}
              </div>
            </div>
            <div class="task-sub">
              <span>${escapeHtml(t.last_result)}</span>
              <span class="empty-hint">第 ${t.attempt_count} 轮 · 每 ${t.interval_sec}s</span>
            </div>
          </div>`;
      }).join("")
      : '<div class="empty-hint" style="padding:12px;text-align:center">暂无抢卡任务，点击上方「＋ 新建任务」即可申请一张或多张显卡</div>';
  }

  const btnAdd = document.getElementById("btnReqAdd");
  const btnR = document.getElementById("tdBtnRetry");
  const btnS = document.getElementById("tdBtnStop");
  const btnC = document.getElementById("tdBtnClose");

  if (showNew) {
    document.getElementById("reqFormHeading").textContent = "新建显卡申请任务";
    const fb = document.getElementById("reqFormBadge");
    fb.textContent = "可编辑配置";
    fb.className = "badge blue";
    btnAdd.disabled = false;
    btnAdd.textContent = formReqAggEnabled ? "⚡ 开始聚合申请" : "▶ 开始申请";

    document.getElementById("tdTitle").textContent = "待启动的新任务";
    const pb = document.getElementById("tdPhaseBadge");
    pb.textContent = "未启动";
    pb.className = "badge";
    const cd = document.getElementById("tdCountdown");
    cd.textContent = "未启动";
    cd.className = "req-countdown idle";
    document.getElementById("tdLastResult").textContent = "在左侧选好账号、目标显卡、间隔和会话名后，点击「▶ 开始申请」。";
    document.getElementById("tdSession").textContent = document.getElementById("inReqSession").value || "--";
    document.getElementById("tdAttempts").textContent = "0 次";
    document.getElementById("tdInterval").textContent = `${document.getElementById("inReqInterval").value || 120}s`;
    document.getElementById("tdLastAt").textContent = "--";
    btnR.disabled = true;
    btnS.disabled = true;
    btnC.disabled = true;
    document.getElementById("tdLogFeed").innerHTML = '<div class="empty-hint" style="padding:14px;text-align:center">启动后将在此实时显示本任务的每轮申请记录</div>';
  } else if (showDetail) {
    const cur = tasks.find((t) => t.task_id === activeReqTab);
    if (cur) {
      const [pTxt, pCls] = phaseLabel[cur.phase] || ["空闲", "badge"];
      const gDisp = cur.gpu_label || accelDisplay(cur.gpu, cur.high_mem);
      document.getElementById("reqFormHeading").textContent = `当前任务配置（${cur.account_short} · ${gDisp}）`;
      const fb = document.getElementById("reqFormBadge");
      fb.textContent = cur.active ? "运行中" : pTxt;
      fb.className = pCls;
      btnAdd.disabled = false;
      btnAdd.textContent = formReqAggEnabled ? "⚡ 用当前配置再开聚合申请" : "＋ 用当前配置再新开一卡";

      document.getElementById("tdTitle").textContent = `${cur.account_short} · ${gDisp} 申请任务`;
      const pb = document.getElementById("tdPhaseBadge");
      pb.textContent = pTxt;
      pb.className = pCls;
      const cd = document.getElementById("tdCountdown");
      if (cur.active && cur.phase === "waiting" && cur.next_attempt_ts > 0) {
        cd.textContent = `下次重试 ${fmtMMSS(cur.next_attempt_ts - req.now_ts)}`;
        cd.className = "req-countdown";
      } else if (cur.phase === "requesting") {
        cd.textContent = `正在申请 ${gDisp}...`;
        cd.className = "req-countdown";
      } else if (cur.phase === "acquired") {
        cd.textContent = `${cur.account_short} · ${gDisp} 已就绪！`;
        cd.className = "req-countdown ok";
      } else {
        cd.textContent = pTxt;
        cd.className = "req-countdown idle";
      }
      document.getElementById("tdLastResult").textContent = cur.last_result || "";
      document.getElementById("tdSession").textContent = cur.session_name;
      document.getElementById("tdAttempts").textContent = `${cur.attempt_count} 次`;
      document.getElementById("tdInterval").textContent = `${cur.interval_sec}s`;
      document.getElementById("tdLastAt").textContent = cur.last_attempt_at || "--";

      btnR.disabled = !(cur.active && cur.phase === "waiting");
      btnS.disabled = !cur.active;
      btnC.disabled = false;
      btnR.onclick = () => retryReqTask(cur.task_id);
      btnS.onclick = () => stopReqTask(cur.task_id);
      btnC.onclick = () => removeReqTask(cur.task_id);

      const tlogs = cur.logs || [];
      document.getElementById("tdLogFeed").innerHTML = tlogs.length
        ? tlogs.map((it) => `
          <div class="feed-item">
            <span class="feed-time">${escapeHtml(it.time)}</span>
            <span class="feed-tag ${escapeHtml(it.level || "info")}">${it.level === "ok" ? "成功" : it.level === "warn" ? "等待" : it.level === "err" ? "失败" : "信息"}</span>
            <span>${escapeHtml(it.text)}</span>
          </div>`).join("")
        : '<div class="empty-hint" style="padding:12px;text-align:center">暂无本任务日志</div>';
    }
  }

  // Active GPU quick-release box inside Request View (with Jump-to-Monitor button & idle timer!)
  document.getElementById("btnReleaseAllTop").disabled = allSess.length === 0;
  const relList = document.getElementById("activeGpuReleaseList");
  const autoStopCfg = st.auto_stop || { enabled: true, timeout_minutes: 30, sessions: {} };
  relList.innerHTML = allSess.length
    ? allSess.map((sess) => {
      const aInfo = autoStopCfg.sessions ? autoStopCfg.sessions[sess.key] : null;
      const ab = formatAutoStopBadge(aInfo, autoStopCfg);
      return `
      <div class="active-gpu-row">
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
          <b>${escapeHtml(sess.account_short)} · ${escapeHtml(accelDisplay(sess.hardware, /high/i.test(sess.shape || "")))}</b>
          <span class="empty-hint">会话 ${escapeHtml(sess.name)} · ${escapeHtml(sess.shape)}</span>
          <span class="${ab.cls}" title="${escapeHtml(ab.title)}">${escapeHtml(ab.text)}</span>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          ${autoStopCfg.enabled ? `<button type="button" class="pill-btn xs" onclick="resetIdleTimer('${escapeHtml(sess.key)}')" title="重置该会话闲置计时">↺ 重置</button>` : ""}
          <button type="button" class="pill-btn xs" onclick="jumpToGpuMonitor('${escapeHtml(sess.key)}')">📊 跳转监控</button>
          <button type="button" class="pill-btn danger xs" onclick="promptReleaseSession('${escapeHtml(sess.key)}')">⏹ 释放显卡</button>
        </div>
      </div>`;
    }).join("")
    : '<span class="empty-hint">当前所有账号均无运行中的 GPU 会话</span>';

  // Global logs feed
  const logs = req.logs || [];
  const logWrap = document.getElementById("reqLogFeed");
  logWrap.innerHTML = logs.length
    ? logs.map((it) => `
      <div class="feed-item">
        <span class="feed-time">${escapeHtml(it.time)}</span>
        <span class="feed-tag ${escapeHtml(it.level || "info")}">${it.level === "ok" ? "成功" : it.level === "warn" ? "等待" : it.level === "err" ? "失败" : "信息"}</span>
        <span>${escapeHtml(it.text)}</span>
      </div>`).join("")
    : '<div class="empty-hint" style="padding:12px;text-align:center">暂无申请日志</div>';

  if (alerts.length > 0) {
    const newest = alerts[0];
    if (lastSeenAlertId === 0) {
      lastSeenAlertId = newest.id;
    } else if (newest.id > lastSeenAlertId) {
      lastSeenAlertId = newest.id;
      showToast(`${newest.title}：${newest.body}`, 5500);
    }
  }
}

function pickReqAcc(aid) {
  const sp = latestState && latestState.accounts && latestState.accounts[aid];
  if (isZeroBalanceSnap(sp)) {
    showToast("该账号当前无可用积分 (0.00 CU)，不可选中");
    return;
  }
  formReqAcc = aid;
  if (activeReqTab === "new" && reqSessionAuto) {
    refreshAutoSessionName(true);
  }
  syncReqChoiceUI();
}

function toggleReqAggAccount(aid, checked) {
  const sp = latestState && latestState.accounts && latestState.accounts[aid];
  if (isZeroBalanceSnap(sp)) {
    formReqAggAccounts = formReqAggAccounts.filter((x) => x !== aid);
    showToast("无积分账号不能参与聚合申请");
  } else if (checked) {
    if (!formReqAggAccounts.includes(aid)) formReqAggAccounts.push(aid);
  } else {
    formReqAggAccounts = formReqAggAccounts.filter((x) => x !== aid);
  }
  if (latestState) renderRequesterAndAlerts(latestState);
}

async function stopReqTask(tid) {
  const tasks = (latestState && latestState.requester && latestState.requester.tasks) || [];
  const t = tasks.find((x) => x.task_id === tid);
  const label = t ? `${t.account_short} · ${t.gpu_label || accelDisplay(t.gpu, t.high_mem)} (${t.session_name})` : tid;
  openConfirmModal({
    title: "确认停止该抢卡任务？",
    text: `即将停止任务：${label}\n\n停止后不再继续轮询申请，已打开的标签页仍会保留当前日志。`,
    confirmText: "确认停止",
    onConfirm: async () => {
      await apiPost("/api/requester/stop_task", { task_id: tid });
      showToast("已停止该抢卡任务");
      pollNow();
    },
  });
}
async function retryReqTask(tid) {
  await apiPost("/api/requester/retry_task", { task_id: tid });
  pollNow();
}
async function removeReqTask(tid) {
  const tasks = (latestState && latestState.requester && latestState.requester.tasks) || [];
  const t = tasks.find((x) => x.task_id === tid);
  if (t && t.active) {
    const label = `${t.account_short} · ${t.gpu_label || accelDisplay(t.gpu, t.high_mem)} (${t.session_name})`;
    openConfirmModal({
      title: "确认停止并关闭运行中的任务标签？",
      text: `任务 ${label} 仍在运行中。\n关闭标签将同时终止该抢卡任务，确认继续？`,
      confirmText: "停止并关闭",
      onConfirm: async () => {
        await apiPost("/api/requester/remove_task", { task_id: tid });
        showToast("已停止并关闭该任务标签");
        pollNow();
      },
    });
    return;
  }
  await apiPost("/api/requester/remove_task", { task_id: tid });
  pollNow();
}

function renderLedger(ledger, accountsCfg) {
  if (!ledger) return;
  document.getElementById("tabHistoryBtn").textContent = `历史账单 (${ledger.total_sessions || 0})`;
  document.getElementById("hTotCredits").textContent = `${Number(ledger.total_credits || 0).toFixed(2)} CU`;
  document.getElementById("hTotDuration").textContent = fmtDuration(ledger.total_duration_sec || 0);
  document.getElementById("hTotSessions").textContent = `${ledger.total_sessions || 0} 次`;

  const ba = ledger.by_account || {};
  const accItems = Object.values(ba);
  document.getElementById("hAccSplit").textContent = accItems.length
    ? accItems.map((a) => `${a.label}: ${Number(a.credits).toFixed(2)}`).join(" · ")
    : "--";
  document.getElementById("hAccDur").textContent = accItems.length
    ? accItems.map((a) => `${a.label}: ${fmtDuration(a.duration_sec)}`).join(" · ")
    : "--";

  // Dynamic account filter pills
  const filterWrap = document.getElementById("histAccFilter");
  const accBtns = [{ id: "all", label: "全部账号" }].concat(
    (accountsCfg || []).map((a) => ({ id: a.id, label: a.short_name || a.id }))
  );
  filterWrap.innerHTML = accBtns.map((b) =>
    `<button type="button" class="seg-btn ${histFilterAcc === b.id ? "active" : ""}" onclick="setHistFilter('${escapeHtml(b.id)}')">${escapeHtml(b.label)}</button>`
  ).join("");

  const hwWrap = document.getElementById("hHwChips");
  const hws = ledger.by_hardware || [];
  hwWrap.innerHTML = hws.length
    ? hws.map((h) => `<span class="hw-chip">${escapeHtml(h.hardware)} · ${fmtDuration(h.duration_sec)} · <b>${Number(h.credits).toFixed(2)} CU</b></span>`).join("")
    : '<span class="empty-hint">暂无历史记录</span>';

  const recs = (ledger.records || []).filter((r) => histFilterAcc === "all" || r.account_id === histFilterAcc);
  const tbody = document.getElementById("historyBody");
  if (!recs.length) {
    tbody.innerHTML = '<tr><td colspan="11" style="text-align:center;color:var(--text-3);padding:26px">暂无符合条件的使用记录</td></tr>';
    return;
  }
  tbody.innerHTML = recs.map((r) => {
    const isRun = r.status === "running";
    const stHtml = isRun ? '<span class="badge burn">运行中</span>' : '<span class="badge ok">已结束</span>';
    const balStr = (r.start_balance != null && r.last_balance != null)
      ? `${Number(r.start_balance).toFixed(2)} → ${Number(r.last_balance).toFixed(2)}`
      : "--";
    const peakStr = r.peak_vram_mib > 0
      ? `${Math.round(r.peak_vram_mib).toLocaleString()} MiB / ${Number(r.peak_power_w || 0).toFixed(0)}W`
      : "--";
    const cuTag = r.credits_mode === "actual" ? "" : "≈";
    return `
      <tr>
        <td>${stHtml}</td>
        <td>${escapeHtml(r.account_label)}</td>
        <td>${escapeHtml(r.session_name)}</td>
        <td><b>${escapeHtml(r.gpu_model || r.hardware)}</b></td>
        <td>${escapeHtml(r.start_str)}</td>
        <td>${escapeHtml(r.end_str)}</td>
        <td>${fmtDuration(r.duration_sec)}</td>
        <td>${Number(r.rate_per_hr || 0).toFixed(2)}/hr</td>
        <td style="color:var(--ios-amber);font-weight:700">${cuTag}${Number(r.credits_used || 0).toFixed(2)}</td>
        <td style="color:var(--text-2)">${balStr}</td>
        <td style="color:var(--text-2)">${peakStr}</td>
      </tr>`;
  }).join("");
}

function setHistFilter(accId) {
  histFilterAcc = accId;
  if (latestState) renderLedger(latestState.ledger, latestState.settings && latestState.settings.accounts);
}

function renderState(st) {
  latestState = st;

  const orb = document.getElementById("statusOrb");
  orb.className = "status-orb " + (st.status_level || "ok");
  document.getElementById("statusChip").textContent = st.status_text || "就绪";
  document.getElementById("updatedLabel").textContent = "更新 " + (st.updated_at || "--:--:--");
  document.getElementById("btnPause").textContent = st.paused ? "▶ 继续" : "暂停";

  const sec = Number((st.settings && st.settings.refresh_sec) || 20);
  document.querySelectorAll("#intervalSeg .seg-btn").forEach((b) => {
    b.classList.toggle("active", Number(b.dataset.sec) === sec);
  });

  renderAccountsGrid(st);

  const tel = st.telemetry;
  if (tel && tel.gpu && !tel.gpu.error) {
    const g = tel.gpu;
    const h = tel.host || {};
    document.getElementById("gpuName").textContent = `GPU · ${g.name}`;
    const drvEl = document.getElementById("gpuDriver");
    drvEl.textContent = st.telemetry_error
      ? `Driver ${g.driver || "--"} · 波动重连中`
      : `Driver ${g.driver || "--"}`;
    drvEl.title = st.telemetry_error || "";

    const ug = g.util_gpu ?? 0;
    const mu = g.mem_used_mib ?? 0, mt = g.mem_total_mib ?? 1;
    const vramPct = 100 * mu / mt;
    const pw = g.power_draw_w ?? 0, pl = g.power_limit_w ?? 100;
    const tc = g.temp_c ?? 0;

    setRing("ringGpu", ug / 100);
    document.getElementById("valGpu").textContent = `${Math.round(ug)}%`;
    document.getElementById("subGpu").textContent = `带宽 ${g.util_mem != null ? Math.round(g.util_mem) + "%" : "--"}`;

    setRing("ringVram", mu / mt);
    document.getElementById("valVram").textContent = `${vramPct.toFixed(1)}%`;
    document.getElementById("subVram").textContent = `${(mu/1024).toFixed(1)}/${(mt/1024).toFixed(1)}G`;

    setRing("ringPower", pl > 0 ? pw / pl : 0);
    document.getElementById("valPower").textContent = `${pw.toFixed(0)}W`;
    document.getElementById("subPower").textContent = `上限 ${pl.toFixed(0)}W`;

    setRing("ringTemp", tc / 95);
    document.getElementById("valTemp").textContent = `${Math.round(tc)}°C`;
    document.getElementById("subTemp").textContent = `档位 ${g.pstate || "--"}`;

    const cpuPct = h.cpu_pct ?? 0;
    const mem = h.mem || {};
    document.getElementById("hostCpuTxt").textContent = `${cpuPct.toFixed(1)}% (${h.cpu_count || 0}核)`;
    document.getElementById("barCpu").style.width = `${Math.min(100, cpuPct)}%`;

    const du = h.disk_used_gb ?? 0, dt = h.disk_total_gb ?? 1, df = h.disk_free_gb ?? 0;
    document.getElementById("hostDiskTxt").textContent = `${du.toFixed(1)}/${dt.toFixed(0)}GB (余${df.toFixed(0)}G)`;
    document.getElementById("barDisk").style.width = `${Math.min(100, (100 * du / dt))}%`;

    document.getElementById("spClocks").textContent = g.clock_gpu_mhz ? `${Math.round(g.clock_gpu_mhz)} / ${Math.round(g.clock_mem_mhz || 0)} MHz` : "--";
    document.getElementById("spRam").textContent = mem.total_gb ? `${mem.used_gb.toFixed(1)} / ${mem.total_gb.toFixed(1)} GB` : "--";
    document.getElementById("spLoad").textContent = (h.loadavg || []).map((x) => Number(x).toFixed(2)).join(" / ") || "--";
    const up = h.uptime_sec || 0;
    document.getElementById("spUptime").textContent = `${Math.floor(up/3600)}h${String(Math.floor((up%3600)/60)).padStart(2,"0")}m`;

    document.getElementById("legGpu").textContent = `${ug.toFixed(0)}%`;
    document.getElementById("legVram").textContent = `${vramPct.toFixed(1)}%`;
    document.getElementById("legPower").textContent = `${pw.toFixed(1)}W`;
    document.getElementById("legTemp").textContent = `${tc.toFixed(0)}°C`;

    const prog = tel.progress || { found: false, path: "/content/task_progress.json" };
    const titleEl = document.getElementById("progCardTitle");
    const badgeEl = document.getElementById("progCountBadge");
    const bodyEl = document.getElementById("taskProgressBody");
    if (prog.found && !prog.error) {
      const tot = Number(prog.total_tasks || 0);
      const done = Number(prog.completed_tasks || 0);
      const running = Array.isArray(prog.running) ? prog.running : [];
      const completed = Array.isArray(prog.completed) ? prog.completed : [];
      const allDone = tot > 0 && done >= tot && running.length === 0;
      const pct = tot > 0 ? Math.min(100, Math.round((100 * done) / tot)) : 0;

      titleEl.textContent = prog.suite_name ? `训练任务进度 · ${prog.suite_name}` : "训练任务实时进度";
      badgeEl.textContent = allDone ? `✓ 任务 ${done}/${tot}` : `任务 ${done}/${tot}`;
      badgeEl.className = allDone ? "badge ok" : (running.length > 0 ? "badge blue" : "badge");

      const updTxt = prog.updated_at || prog.file_mtime || "";
      let html = `
        <div class="tp-overall">
          <div class="tp-overall-top">
            <span class="tp-overall-stat">已完成 ${done} / ${tot} · 正在运行 ${running.length} 个</span>
            <span class="tp-overall-meta">${pct}%${updTxt ? " · " + escapeHtml(updTxt) : ""}</span>
          </div>
          <div class="tp-bar-track"><div class="tp-bar-fill ${allDone ? "done" : ""}" style="width:${pct}%"></div></div>
        </div>`;

      html += `<div class="tp-sec-head"><span>正在运行 (${running.length})</span><span class="field-hint">${escapeHtml(prog.path || "/content/task_progress.json")}</span></div>`;
      if (running.length) {
        html += `<div class="tp-run-list">` + running.map((r) => {
          const hasEp = r.epoch != null && r.total_epochs != null && Number(r.total_epochs) > 0;
          const epTxt = hasEp
            ? `Epoch ${r.epoch}/${r.total_epochs}`
            : (r.epoch != null ? `Epoch ${r.epoch}` : "运行中");
          const epPct = hasEp ? Math.min(100, Math.max(0, Math.round((100 * Number(r.epoch)) / Number(r.total_epochs)))) : 0;
          const subLeft = [r.metric, r.note].filter(Boolean).join(" · ");
          return `
            <div class="tp-run-item">
              <div class="tp-run-top">
                <span class="tp-run-name" title="${escapeHtml(r.name)}"><span class="pulse-dot"></span>${escapeHtml(r.name)}</span>
                <span class="tp-epoch-pill">${escapeHtml(epTxt)}</span>
              </div>
              ${hasEp ? `<div class="tp-ep-track"><div class="tp-ep-fill" style="width:${epPct}%"></div></div>` : ""}
              ${subLeft || hasEp ? `<div class="tp-run-sub"><span>${escapeHtml(subLeft || "训练进行中")}</span><span>${hasEp ? epPct + "%" : ""}</span></div>` : ""}
            </div>`;
        }).join("") + `</div>`;
      } else if (allDone) {
        html += `<div class="tp-empty" style="padding:12px;color:#15803D;border-color:rgba(22,163,74,0.3)">✓ 全部 ${tot} 个任务已完成</div>`;
      } else {
        html += `<div class="tp-empty" style="padding:10px">当前无运行中的任务</div>`;
      }

      html += `<div class="tp-sec-head"><span>已完成任务 (${completed.length})</span></div>`;
      if (completed.length) {
        html += `<div class="tp-done-list">` + completed.map((c) => {
          const meta = [c.metric, c.finished_at].filter(Boolean).join(" · ");
          const tip = meta ? `${c.name} (${meta})` : c.name;
          return `<span class="tp-done-chip" title="${escapeHtml(tip)}"><span>✓</span><span class="tp-done-nm">${escapeHtml(c.name)}</span>${c.metric ? `<span class="tp-done-meta">${escapeHtml(c.metric)}</span>` : ""}</span>`;
        }).join("") + `</div>`;
      } else {
        html += `<div class="empty-hint" style="padding:4px 2px">暂无已完成任务</div>`;
      }
      bodyEl.innerHTML = html;
    } else if (prog.found && prog.error) {
      titleEl.textContent = "训练任务实时进度";
      badgeEl.textContent = "解析异常";
      badgeEl.className = "badge warn";
      bodyEl.innerHTML = `<div class="tp-empty">${escapeHtml(prog.error)}<br/><code>${escapeHtml(prog.path || "/content/task_progress.json")}</code></div>`;
    } else {
      titleEl.textContent = "训练任务实时进度";
      badgeEl.textContent = "未写入进度";
      badgeEl.className = "badge";
      bodyEl.innerHTML = `<div class="tp-empty">未检测到 <code>${escapeHtml(prog.path || "/content/task_progress.json")}</code><br/>在训练脚本中按约定写入该 JSON 文件，即可实时显示任务总数（已完成/总数）、当前任务 Epoch 进度与已完成任务名称列表。</div>`;
    }

    const logs = tel.logs || {};
    const cands = logs.candidates || ["auto"];
    const logSel = document.getElementById("logSelect");
    const wantLog = (st.settings && st.settings.log_path) || "auto";
    if (!cands.includes(wantLog)) cands.push(wantLog);
    logSel.innerHTML = cands.map((c) => `<option value="${escapeHtml(c)}" ${c === wantLog ? "selected" : ""}>${escapeHtml(c === "auto" ? "auto (自动最新日志)" : c)}</option>`).join("");

    const zips = logs.zips || [];
    const _shortArt = (p) => {
      const parts = String(p || "").replace(/\\/g, "/").split("/").filter(Boolean);
      return parts.length > 2 ? parts.slice(-2).join("/") : parts.join("/");
    };
    const zStr = zips.length ? zips.slice(0, 4).map((z) => `${_shortArt(z.name)}(${z.size_kb >= 1 ? Math.round(z.size_kb) : z.size_kb}KB)`).join(" · ") : "暂无产物";
    const artBar = document.getElementById("artifactsBar");
    artBar.textContent = `日志: ${logs.chosen || "无"}  |  产物: ${zStr}`;
    artBar.title = zips.length ? zips.map((z) => `${z.mtime || ""} ${z.name} (${z.size_kb}KB)`).join("\n") : "";

    const logBox = document.getElementById("logBox");
    const wasBottom = (logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight) < 40;
    logBox.textContent = (logs.tail && logs.tail.length) ? logs.tail.join("\n") : "(暂无日志输出)";
    if (wasBottom) logBox.scrollTop = logBox.scrollHeight;
  } else {
    const activeSessions = st.all_sessions || [];
    const hasActive = activeSessions.length > 0;
    const telErr = st.telemetry_error || "";
    if (hasActive) {
      document.getElementById("gpuName").textContent = telErr
        ? "GPU 硬件实时遥测（采集异常，会话运行中）"
        : "GPU 硬件实时遥测（正在采集独立内核遥测...）";
      document.getElementById("gpuDriver").textContent = telErr ? "遥测异常" : "采集中";
      document.getElementById("progCardTitle").textContent = "训练任务实时进度";
      const pbEl = document.getElementById("progCountBadge");
      pbEl.textContent = telErr ? "遥测中断" : "采集中";
      pbEl.className = telErr ? "badge warn" : "badge";
      document.getElementById("taskProgressBody").innerHTML = `<div class="tp-empty">${escapeHtml(telErr || "会话在线，正在等待远端进度数据返回...")}</div>`;
    } else {
      document.getElementById("gpuName").textContent = "GPU 硬件实时遥测（当前无活跃会话）";
      document.getElementById("gpuDriver").textContent = "闲置";
      document.getElementById("progCardTitle").textContent = "训练任务实时进度";
      const pbEl = document.getElementById("progCountBadge");
      pbEl.textContent = "任务 0/0";
      pbEl.className = "badge";
      document.getElementById("taskProgressBody").innerHTML = '<div class="tp-empty">当前无运行中的 GPU 会话</div>';
    }
    ["ringGpu","ringVram","ringPower","ringTemp"].forEach((id) => setRing(id, 0));
    ["valGpu","valVram","valPower","valTemp"].forEach((id) => document.getElementById(id).textContent = "--");
  }

  const hist = st.history || { gpu_util: [], vram_pct: [], power_w: [], temp_c: [] };
  const plRef = (tel && tel.gpu && tel.gpu.power_limit_w) ? tel.gpu.power_limit_w : null;
  drawChart("canvasUtil", hist.gpu_util, hist.vram_pct, "#007AFF", "#5856D6", 100, null);
  drawChart("canvasPower", hist.power_w, hist.temp_c, "#D97706", "#E11D48", "auto", plRef);
  renderLedger(st.ledger, st.settings && st.settings.accounts);
  renderRequesterAndAlerts(st);
  renderAiPromptPanel(st);
}

let promptShell = "powershell";
let promptSanitize = false;
let promptDirty = false;
let lastPromptAutoSig = "";
let copyBtnTimer = null;

function buildAiPromptText(st) {
  const s = (st && st.settings) || {};
  const accs = (s.accounts || []).filter((a) => a.enabled !== false);
  const allSess = (st && st.all_sessions) || [];
  const serverUrl = (st && st.server_url) ? `${st.server_url.replace(/\/+$/, "")}/` : "http://127.0.0.1:17865/";
  const isPs = promptShell === "powershell";
  const san = promptSanitize;

  const cliPath = san ? "colab" : (s.colab_exe || "colab");
  const osDesc = isPs ? "Windows 本机工作区" : "本机工作区";
  const shellTitle = isPs ? "PowerShell" : "Bash";

  const accBlocks = accs.map((a, idx) => {
    const n = idx + 1;
    const label = a.short_name || `账号${n}`;
    if (a.auth_type === "oauth2") {
      const cfgFlag = (!san && a.config_path) ? ` --config '${a.config_path}'` : "";
      const execCmd = isPs
        ? `@' ... '@ | colab --auth=oauth2${cfgFlag} exec -s <会话名> --timeout 45`
        : `colab --auth=oauth2${cfgFlag} exec -s <会话名> --timeout 45 << 'EOF'\n...\nEOF`;
      return [
        `${n}. **${label}（OAuth2 主号）**：`,
        `   - 查会话 / 查额度：\`colab --auth=oauth2${cfgFlag} sessions\` / \`colab --auth=oauth2${cfgFlag} usage\``,
        `   - 上传 / 下载：\`colab --auth=oauth2${cfgFlag} upload -s <会话名> <本地路径> <远程路径>\` / \`colab --auth=oauth2${cfgFlag} download -s <会话名> <远程路径> <本地路径>\``,
        `   - 执行远程 Python：\`${execCmd}\``,
        `   - 释放算力：\`colab --auth=oauth2${cfgFlag} stop -s <会话名>\``,
      ].join("\n");
    }
    const adcPath = san ? `~/.config/colab-cli/account${n}_adc.json` : (a.adc_path || `<账号${n} ADC 凭据 JSON 路径>`);
    const cfgPath = san ? `~/.config/colab-cli/sessions_account${n}.json` : (a.config_path || `<账号${n} 会话 JSON 路径>`);
    if (isPs) {
      return [
        `${n}. **${label}（ADC 凭据）**：`,
        `   - 先设置环境变量：`,
        `     \`$env:GOOGLE_APPLICATION_CREDENTIALS = '${adcPath}'\``,
        `     \`$cfg${n} = '${cfgPath}'\``,
        `   - 所有命令加前缀：\`colab --auth=adc --config $cfg${n} <sessions|usage|upload|download|exec|stop> ...\``,
      ].join("\n");
    }
    return [
      `${n}. **${label}（ADC 凭据）**：`,
      `   - 先设置环境变量：`,
      `     \`export GOOGLE_APPLICATION_CREDENTIALS='${adcPath}'\``,
      `     \`CFG${n}='${cfgPath}'\``,
      `   - 所有命令加前缀：\`colab --auth=adc --config "$CFG${n}" <sessions|usage|upload|download|exec|stop> ...\``,
    ].join("\n");
  });

  const onlineNote = (!san && allSess.length)
    ? `\n> 当前在线会话：${allSess.map((x) => `${x.account_short} · ${x.name} (${x.hardware})`).join("；")}`
    : "";

  const execHint = isPs
    ? "`colab exec -s <会话名>` 通过 PowerShell 单引号 here-string（`@' ... '@`）传入 Python 代码，避免 PowerShell 误展开变量。"
    : "`colab exec -s <会话名>` 通过单引号 heredoc（`<< 'EOF'`）传入 Python 代码，避免 Shell 误展开变量。";

  return [
    `你现在在我的 ${osDesc}中协助我完成实验代码编写与 Google Colab Pro 远程 GPU/TPU 训练。请严格遵守以下连接配置和协作流程：`,
    ``,
    `## 一、${accs.length} 个 Colab Pro 账号的本机 CLI 连接方式（${shellTitle}）`,
    ``,
    `本机已配置好 \`colab\` CLI（\`${cliPath}\`），共 ${accs.length} 个启用账号：`,
    ``,
    accBlocks.join("\n\n"),
    ``,
    `> 桌面监控看板本地 HTTP 服务：\`${serverUrl}\`。看板会自动读取远端 \`/content/task_progress.json\` 展示任务与 Epoch 实时进度，自动扫描 \`/content\`（最多 6 层，自动跳过 \`data\`/\`datasets\`/\`weights\`/\`.git\`/\`drive\`）及 \`/tmp\` 下的 \`.log\` / \`.out\` 日志文件，以及 \`outputs/\`、\`results/\`、\`zips/\` 下的最新产物。${onlineNote}`,
    ``,
    `## 二、严格协作流程（务必遵守）`,
    ``,
    `1. **先本地写代码与验证，绝不自动申请显卡**：`,
    `   - 严禁私自调用 \`colab new\` 申请 GPU/TPU。`,
    `   - 先在本地完成全部代码编写、配置核对、语法编译（\`py_compile\`）以及 CPU 单元测试 / \`--dry-run\` 验证。`,
    `2. **代码就绪后通知我申请算力**：`,
    `   - 全部本地检查通过后，暂停并明确告诉我：代码已就绪、建议申请什么规格的显卡/TPU（例如 A100 / PRO 6000(G4) / H100 / L4 / T4 / TPU v6e）以及大致耗时。`,
    `   - 等我通过桌面看板抢到卡（单账号或聚合竞速）、明确告诉你「账号 X 抢到 XX 卡了（会话名可选）」之后，再执行 \`sessions\` 确认在线会话并直接连接上机。`,
    `3. **远程执行、日志落盘与任务进度上报规范**：`,
    `   - ${execHint}`,
    `   - **严禁在 Jupyter 内核里前台同步阻塞跑长时间训练**（不要直接 \`subprocess.run(...)\` 跑训练），否则会占死默认内核导致后续 \`colab exec\` 排队超时。`,
    `   - **所有长时间训练/评测必须脱离内核后台启动，且强制无缓冲落盘到 \`/content/\` 下的 \`.log\` 文件**：`,
    `     - 统一加上 \`python3 -u\`（或 \`PYTHONUNBUFFERED=1\`），并将 \`stdout\` 和 \`stderr\` 同时重定向到 \`/content/<任务名>.log\`，推荐启动模板：`,
    "     ```python",
    `     import os, subprocess`,
    `     log_path = "/content/<任务名>.log"`,
    `     env = {**os.environ, "PYTHONUNBUFFERED": "1"}`,
    `     with open(log_path, "ab") as f:`,
    `         p = subprocess.Popen(`,
    `             ["python3", "-u", "/content/<项目>/<脚本>.py", "..."],`,
    `             stdin=subprocess.DEVNULL,`,
    `             stdout=f,`,
    `             stderr=subprocess.STDOUT,`,
    `             env=env,`,
    `             start_new_session=True,`,
    `         )`,
    `     print(f"STARTED PID={p.pid} LOG={log_path}")`,
    "     ```",
    `     - 或使用 shell 方式：\`nohup env PYTHONUNBUFFERED=1 python3 -u ... > /content/<任务名>.log 2>&1 < /dev/null &\`。`,
    `   - **必须实时维护进度文件 \`/content/task_progress.json\` 供看板展示**：`,
    `     - 在训练/调度脚本中，每次任务开始、每个 Epoch 结束、每个任务完成时，使用「写临时文件 + \`os.replace\`」原子更新 \`/content/task_progress.json\`（多进程并发时加 \`fcntl.flock\` 文件锁或由主调度进程统一更新），格式如下：`,
    "     ```json",
    `     {`,
    `       "suite_name": "实验套件名称",`,
    `       "total_tasks": 12,`,
    `       "completed_tasks": 3,`,
    `       "running": [`,
    `         {`,
    `           "name": "variantA_seed1",`,
    `           "epoch": 14,`,
    `           "total_epochs": 30,`,
    `           "metric": "val_auc=0.9312",`,
    `           "note": "loss=0.142"`,
    `         }`,
    `       ],`,
    `       "completed": [`,
    `         {"name": "baseline_seed1", "metric": "test_auc=0.9250", "finished_at": "16:12:05"}`,
    `       ],`,
    `       "updated_at": "2026-11-29 16:20:30"`,
    `     }`,
    "     ```",
    `     - 参考原子写入函数：`,
    "     ```python",
    `     import json, os, time`,
    `     def write_task_progress(data, path="/content/task_progress.json"):`,
    `         data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")`,
    `         tmp = path + ".tmp"`,
    `         with open(tmp, "w", encoding="utf-8") as f:`,
    `             json.dump(data, f, ensure_ascii=False, indent=2)`,
    `         os.replace(tmp, path)`,
    "     ```",
    `   - **启动后必须立即向我汇报**：后台进程 \`PID\`、远端日志文件完整路径（\`/content/<任务名>.log\`）、进度文件路径（\`/content/task_progress.json\`）以及结果输出目录；之后配合定时巡检读取日志尾部和 \`nvidia-smi\` 查看进度。`,
    `   - 断点续跑优先：每完成关键阶段及时打包（建议放到 \`/content/zips/\` 或 \`/content/outputs/\`）拉回本地存档并校验文件完整性。`,
    `4. **跑完立刻拉回结果并释放算力**：`,
    `   - 全部训练结束并把结果文件拉回本地校验完整后，**立即**执行 \`colab ... stop -s <会话名>\` 释放算力，并用 \`sessions\` 和 \`usage\` 确认在线会话为 \`0\`、计费速率为 \`0.00/hr\`，最后清理临时打包文件并向我汇报结果与余额。`,
    ``,
    `收到请简短确认，然后等我交代本次具体任务。`,
  ].join("\n");
}

function renderAiPromptPanel(st, forceRebuild = false) {
  const box = document.getElementById("aiPromptBox");
  if (!box) return;
  const s = (st && st.settings) || {};
  const enabledAccs = (s.accounts || []).filter((a) => a.enabled !== false);
  const allSess = (st && st.all_sessions) || [];

  const badge = document.getElementById("promptSyncBadge");
  if (badge) {
    badge.textContent = promptSanitize
      ? `脱敏分享版 · ${enabledAccs.length} 个账号`
      : `已同步本机 ${enabledAccs.length} 个启用账号`;
  }
  const srvEl = document.getElementById("promptServerUrl");
  if (srvEl && st && st.server_url) srvEl.textContent = `${st.server_url.replace(/\/+$/, "")}/`;
  const onEl = document.getElementById("promptOnlineSess");
  if (onEl) {
    onEl.textContent = allSess.length
      ? `${allSess.length} 个会话 (${allSess.map((x) => `${x.account_short}·${x.hardware}`).join(", ")})`
      : "0 个会话";
  }

  const sig = JSON.stringify({
    sh: promptShell,
    san: promptSanitize,
    exe: s.colab_exe,
    accs: enabledAccs.map((a) => [a.id, a.short_name, a.auth_type, a.adc_path, a.config_path]),
    sess: allSess.map((x) => x.key),
    srv: st && st.server_url,
  });
  if (forceRebuild || (!promptDirty && sig !== lastPromptAutoSig)) {
    lastPromptAutoSig = sig;
    promptDirty = false;
    box.value = buildAiPromptText(st);
  }
}

async function copyAiPromptText() {
  const box = document.getElementById("aiPromptBox");
  const btn = document.getElementById("btnPromptCopy");
  if (!box) return;
  const text = box.value || "";
  let ok = false;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      ok = true;
    }
  } catch (e) {}
  if (!ok) {
    try {
      box.focus();
      box.select();
      ok = document.execCommand("copy");
      box.setSelectionRange(0, 0);
    } catch (e) {}
  }
  if (ok) {
    showToast("已复制完整 AI 协作提示词到剪贴板");
    if (btn) {
      btn.classList.add("copied");
      btn.textContent = "✓ 已复制到剪贴板！";
      if (copyBtnTimer) clearTimeout(copyBtnTimer);
      copyBtnTimer = setTimeout(() => {
        btn.classList.remove("copied");
        btn.textContent = "📋 一键复制完整提示词";
      }, 2000);
    }
  } else {
    showToast("自动复制失败，请在文本框中按 Ctrl+A / Ctrl+C 复制");
  }
}

async function pollNow() {
  if (pollingBusy) return;
  pollingBusy = true;
  try {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 3500);
    const res = await fetch("/api/state", { cache: "no-store", signal: ctrl.signal });
    clearTimeout(timer);
    if (res.ok) {
      const st = await res.json();
      renderState(st);
    }
  } catch (e) {
  } finally {
    pollingBusy = false;
  }
}

// Settings modal (dynamic 1..5 accounts)
function renderAccountsEditor() {
  const wrap = document.getElementById("accountsEditorList");
  document.getElementById("btnAddAccount").disabled = editingAccounts.length >= MAX_ACCOUNTS;
  wrap.innerHTML = editingAccounts.map((a, idx) => `
    <div class="acc-edit-card">
      <div class="acc-edit-head">
        <div style="display:flex;align-items:center;gap:8px">
          <span class="badge blue">#${idx + 1} (${escapeHtml(a.id)})</span>
          <label class="toggle-pill"><input type="checkbox" ${a.enabled ? "checked" : ""} onchange="editingAccounts[${idx}].enabled=this.checked" /> 启用</label>
        </div>
        ${editingAccounts.length > 1 ? `<button type="button" class="pill-btn danger xs" onclick="removeEditAccount(${idx})">删除账号</button>` : ""}
      </div>
      <div class="choice-grid cols-2">
        <div class="form-group">
          <label>显示名称</label>
          <input class="glass-input" type="text" value="${escapeHtml(a.name)}" oninput="editingAccounts[${idx}].name=this.value" />
        </div>
        <div class="form-group">
          <label>语音简称 / 认证方式</label>
          <div class="form-row">
            <input class="glass-input" style="width:90px;flex:none" type="text" value="${escapeHtml(a.short_name)}" oninput="editingAccounts[${idx}].short_name=this.value" />
            <select class="glass-select" onchange="editingAccounts[${idx}].auth_type=this.value;renderAccountsEditor()">
              <option value="oauth2" ${a.auth_type === "oauth2" ? "selected" : ""}>OAuth2 (系统默认)</option>
              <option value="adc" ${a.auth_type === "adc" ? "selected" : ""}>ADC (JSON 凭据)</option>
            </select>
          </div>
        </div>
      </div>
      ${a.auth_type === "adc" ? `
      <div class="form-group">
        <label>ADC 凭据 JSON 路径</label>
        <div class="form-row">
          <input id="accAdc_${idx}" class="glass-input" type="text" value="${escapeHtml(a.adc_path || "")}" oninput="editingAccounts[${idx}].adc_path=this.value" />
          <button type="button" class="pill-btn xs" onclick="browseAccField(${idx},'adc_path','accAdc_${idx}')">浏览</button>
        </div>
      </div>` : ""}
      <div class="form-group">
        <label>Sessions 配置文件路径（OAuth2 主号可留空）</label>
        <div class="form-row">
          <input id="accCfg_${idx}" class="glass-input" type="text" value="${escapeHtml(a.config_path || "")}" oninput="editingAccounts[${idx}].config_path=this.value" />
          <button type="button" class="pill-btn xs" onclick="browseAccField(${idx},'config_path','accCfg_${idx}')">浏览</button>
        </div>
      </div>
    </div>`).join("");
}

let updatePollTimer = null;

function stopUpdatePolling() {
  if (updatePollTimer) {
    clearInterval(updatePollTimer);
    updatePollTimer = null;
  }
}

function renderUpdatePanel(st) {
  if (!st) return;
  const curBadge = document.getElementById("updCurVerBadge");
  const statusEl = document.getElementById("updStatusText");
  const btnCheck = document.getElementById("btnCheckUpdate");
  const btnApply = document.getElementById("btnApplyUpdate");
  const btnPage = document.getElementById("btnOpenReleasePage");
  const progWrap = document.getElementById("updProgWrap");
  const progFill = document.getElementById("updProgFill");
  const notesBox = document.getElementById("updNotesBox");
  if (!curBadge || !statusEl || !btnCheck || !btnApply || !btnPage) return;

  curBadge.textContent = `当前版本 v${st.current_version || "--"}`;
  const phase = st.phase || "idle";
  statusEl.textContent = st.message || "尚未检查更新";
  statusEl.style.color = phase === "error"
    ? "var(--ios-red)"
    : (phase === "update_available" ? "var(--ios-blue)" : (phase === "up_to_date" ? "var(--ios-green)" : "var(--text-3)"));

  btnCheck.disabled = (phase === "checking" || phase === "downloading" || phase === "applying");
  btnCheck.textContent = phase === "checking" ? "⏳ 检查中..." : "🔄 检查更新";

  const canApply = (phase === "update_available" && Boolean(st.asset_url) && st.is_frozen !== false);
  btnApply.classList.toggle("hidden", !canApply);
  btnApply.disabled = !canApply;
  btnApply.textContent = st.latest_version ? `⬇ 更新到 v${st.latest_version}` : "⬇ 立即更新";

  const showPage = (phase === "update_available" || phase === "up_to_date" || phase === "error") && Boolean(st.release_url);
  btnPage.classList.toggle("hidden", !showPage);

  const showProg = (phase === "downloading" || phase === "applying");
  if (progWrap && progFill) {
    progWrap.classList.toggle("hidden", !showProg);
    progFill.style.width = `${Math.max(0, Math.min(100, Number(st.progress_pct || 0)))}%`;
  }

  if (notesBox) {
    const showNotes = (phase === "update_available" || phase === "downloading" || phase === "applying") && Boolean(st.release_notes);
    notesBox.classList.toggle("hidden", !showNotes);
    if (showNotes) notesBox.textContent = st.release_notes;
  }

  if (phase === "downloading" || phase === "applying") {
    if (!updatePollTimer) {
      updatePollTimer = setInterval(refreshUpdateStatus, 450);
    }
  } else {
    stopUpdatePolling();
  }
}

async function refreshUpdateStatus() {
  try {
    const res = await fetch("/api/update/status", { cache: "no-store" });
    if (res.ok) {
      const st = await res.json();
      renderUpdatePanel(st);
      return st;
    }
  } catch (_) {}
  return null;
}

async function checkForAppUpdate() {
  renderUpdatePanel({
    current_version: (latestState && latestState.app_version) || "5.6",
    phase: "checking",
    message: "正在连接 GitHub 检查最新版本...",
  });
  const res = await apiPost("/api/update/check", {});
  renderUpdatePanel(res);
  if (res && res.phase === "update_available") {
    showToast(`发现新版本 v${res.latest_version}，可点击「立即更新」`);
  } else if (res && res.phase === "up_to_date") {
    showToast(`当前已是最新版本 v${res.current_version}`);
  } else if (res && res.phase === "error") {
    showToast(res.error || "检查更新失败");
  }
}

async function promptApplyAppUpdate() {
  const st = await refreshUpdateStatus();
  if (!st || st.phase !== "update_available") {
    showToast("请先点击「检查更新」");
    return;
  }
  const sizeMb = st.asset_size ? `${(Number(st.asset_size) / (1024 * 1024)).toFixed(1)} MB` : "未知大小";
  openConfirmModal({
    title: `确认更新到 v${st.latest_version}？`,
    text: `即将下载 ${st.asset_name || "新版本安装包"}（${sizeMb}）。\n\n校验通过后看板将自动退出、替换当前 exe 并重新启动。`,
    confirmText: "开始更新",
    onConfirm: async () => {
      const r = await apiPost("/api/update/apply", {});
      if (r && r.ok) {
        showToast("正在后台下载更新包...");
        refreshUpdateStatus();
      } else {
        showToast((r && r.message) || "无法启动更新");
      }
    },
  });
}

async function openAppReleasePage() {
  await apiPost("/api/update/open_page", {});
}

function openSettingsModal() {
  if (!latestState || !latestState.settings) return;
  const s = latestState.settings;
  document.getElementById("inColabExe").value = s.colab_exe || "";
  document.getElementById("inLogPath").value = s.log_path || "auto";
  const autoChk = document.getElementById("chkAutoStopIdle");
  if (autoChk) autoChk.checked = s.auto_stop_idle_enabled !== false;
  const autoMin = document.getElementById("inAutoStopMinutes");
  const initIdleMin = clampIdleMinutes(s.auto_stop_idle_minutes || 30);
  if (autoMin) autoMin.value = initIdleMin;
  syncPresetSegButtons("idleModalPresetSeg", initIdleMin);
  editingAccounts = JSON.parse(JSON.stringify(s.accounts || []));
  renderAccountsEditor();
  refreshUpdateStatus();
  document.getElementById("settingsModal").classList.add("open");
}

function removeEditAccount(idx) {
  if (editingAccounts.length <= 1) return;
  const acc = editingAccounts[idx];
  const nm = acc ? (acc.name || acc.id) : `#${idx + 1}`;
  openConfirmModal({
    title: "确认从看板移除该账号？",
    text: `即将移除：${nm}\n\n仅从监控看板中移除配置，不会删除你电脑上的 Google 授权凭据 JSON 文件，后续可随时重新添加。`,
    confirmText: "确认移除",
    onConfirm: () => {
      editingAccounts.splice(idx, 1);
      renderAccountsEditor();
      showToast("已移除账号（点击「保存配置并刷新」后生效）");
    },
  });
}

async function browseAccField(idx, field, inputId) {
  if (!window.pywebview || !window.pywebview.api) return;
  const path = await window.pywebview.api.browse_file();
  if (path) {
    editingAccounts[idx][field] = path;
    const el = document.getElementById(inputId);
    if (el) el.value = path;
  }
}

document.getElementById("btnAddAccount").onclick = () => {
  if (editingAccounts.length >= MAX_ACCOUNTS) {
    showToast(`最多支持 ${MAX_ACCOUNTS} 个账号`);
    return;
  }
  const used = new Set(editingAccounts.map((a) => a.id));
  let n = editingAccounts.length + 1;
  while (used.has(`acc${n}`)) n++;
  const baseDir = (editingAccounts[1] && editingAccounts[1].adc_path)
    ? editingAccounts[1].adc_path.replace(/[\\/][^\\/]+$/, "")
    : "";
  const sep = baseDir.includes("\\") ? "\\" : "/";
  editingAccounts.push({
    id: `acc${n}`,
    name: `账号 ${n} · 备用`,
    short_name: `账号${n}`,
    auth_type: "adc",
    adc_path: baseDir ? `${baseDir}${sep}account${n}_adc.json` : "",
    config_path: baseDir ? `${baseDir}${sep}sessions_account${n}.json` : "",
    enabled: true,
  });
  renderAccountsEditor();
};

function closeModal(id) { document.getElementById(id).classList.remove("open"); }
async function browseInto(inputId) {
  if (!window.pywebview || !window.pywebview.api) return;
  const path = await window.pywebview.api.browse_file();
  if (path) document.getElementById(inputId).value = path;
}
async function saveSettingsModal() {
  const autoMinVal = Number(document.getElementById("inAutoStopMinutes").value || 30);
  const clampedMin = Math.max(5, Math.min(720, Math.round(Number.isFinite(autoMinVal) ? autoMinVal : 30)));
  await apiPost("/api/save_settings", {
    colab_exe: document.getElementById("inColabExe").value,
    log_path: document.getElementById("inLogPath").value,
    auto_stop_idle_enabled: Boolean(document.getElementById("chkAutoStopIdle").checked),
    auto_stop_idle_minutes: clampedMin,
    accounts: editingAccounts,
  });
  closeModal("settingsModal");
  showToast("账号与设置已保存");
  pollNow();
}

// Event bindings
document.querySelectorAll("#viewNav .seg-btn").forEach((btn) => {
  btn.onclick = () => switchView(btn.dataset.view);
});
document.getElementById("reqLivePill").onclick = () => switchView("request");
document.querySelectorAll("#intervalSeg .seg-btn").forEach((btn) => {
  btn.onclick = () => apiPost("/api/set_interval", { seconds: Number(btn.dataset.sec) }).then(pollNow);
});
document.getElementById("btnRefresh").onclick = () => apiPost("/api/refresh").then(pollNow);
document.getElementById("btnPause").onclick = () => apiPost("/api/toggle_pause").then(pollNow);
document.getElementById("btnSettings").onclick = openSettingsModal;
document.getElementById("btnBrowser").onclick = async () => {
  const res = await apiPost("/api/open_browser");
  if (res && res.ok) showToast(`已在浏览器中打开 ${res.url}`);
};
document.getElementById("btnQuickVoice").onclick = async () => {
  const cur = latestState && latestState.settings ? (latestState.settings.voice_enabled !== false) : true;
  await apiPost("/api/alerts/config", { voice_enabled: !cur });
  showToast(!cur ? "已开启中文语音播报" : "已静音语音播报");
  pollNow();
};
document.getElementById("logSelect").onchange = (e) => {
  apiPost("/api/set_log_path", { log_path: e.target.value }).then(pollNow);
};

// AI Prompt tab bindings
document.querySelectorAll("#promptShellSeg .seg-btn").forEach((btn) => {
  btn.onclick = () => {
    promptShell = btn.dataset.shell || "powershell";
    document.querySelectorAll("#promptShellSeg .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.shell === promptShell);
    });
    promptDirty = false;
    if (latestState) renderAiPromptPanel(latestState, true);
  };
});
document.getElementById("chkPromptSanitize").onchange = (e) => {
  promptSanitize = Boolean(e.target.checked);
  promptDirty = false;
  if (latestState) renderAiPromptPanel(latestState, true);
};
document.getElementById("btnPromptReset").onclick = () => {
  promptDirty = false;
  if (latestState) renderAiPromptPanel(latestState, true);
  showToast("已根据最新本机配置重新生成提示词");
};
document.getElementById("btnPromptCopy").onclick = copyAiPromptText;
document.getElementById("aiPromptBox").oninput = () => {
  promptDirty = true;
};

// Requester form bindings
document.querySelectorAll("#reqGpuChoices .choice-tile").forEach((btn) => {
  btn.onclick = () => {
    formReqGpu = btn.dataset.gpu;
    if (reqSessionAuto) refreshAutoSessionName(true);
    syncReqChoiceUI();
  };
});
document.getElementById("inReqSession").oninput = (e) => {
  const v = e.target.value.trim();
  reqSessionAuto = !v;
  const td = document.getElementById("tdSession");
  if (td && activeReqTab === "new") td.textContent = v || "--";
};
document.getElementById("btnGenSessionName").onclick = () => {
  refreshAutoSessionName(true);
};
document.querySelectorAll("#reqIntervalSeg .seg-btn").forEach((btn) => {
  btn.onclick = () => { document.getElementById("inReqInterval").value = btn.dataset.sec; syncReqChoiceUI(); };
});
document.getElementById("inReqInterval").oninput = syncReqChoiceUI;
document.getElementById("chkAutoStopIdleHome").onchange = (e) => {
  saveAutoStopConfig(
    { enabled: Boolean(e.target.checked) },
    (r) => r.auto_stop_idle_enabled
      ? `已开启闲置自动释放（${r.auto_stop_idle_minutes} 分钟无操作）`
      : "已关闭闲置自动释放"
  );
};
document.querySelectorAll("#idleHomePresetSeg .seg-btn").forEach((btn) => {
  btn.onclick = () => {
    const mins = clampIdleMinutes(btn.dataset.min);
    saveAutoStopConfig(
      { enabled: true, minutes: mins, reset_timer: true },
      (r) => `闲置自动释放已设为 ${r.auto_stop_idle_minutes} 分钟，并已重置计时`
    );
  };
});
document.querySelectorAll("#idleCustomPresetSeg .seg-btn").forEach((btn) => {
  btn.onclick = () => {
    const mins = clampIdleMinutes(btn.dataset.min);
    const inEl = document.getElementById("inIdleCustomMinutes");
    if (inEl) inEl.value = String(mins);
    syncPresetSegButtons("idleCustomPresetSeg", mins);
  };
});
document.getElementById("inIdleCustomMinutes").addEventListener("input", (e) => {
  syncPresetSegButtons("idleCustomPresetSeg", Number(e.target.value));
});
const submitIdleCustomModal = async () => {
  const inEl = document.getElementById("inIdleCustomMinutes");
  const curMins = clampIdleMinutes(latestState && latestState.auto_stop ? latestState.auto_stop.timeout_minutes : 30);
  const mins = clampIdleMinutes(inEl ? inEl.value : curMins, curMins);
  if (inEl) inEl.value = String(mins);
  liveIdlePendingCustom = false;
  document.getElementById("idleCustomModal").classList.remove("open");
  await saveAutoStopConfig(
    { enabled: true, minutes: mins, reset_timer: true },
    (r) => `闲置自动释放已设为 ${r.auto_stop_idle_minutes} 分钟，并已重置计时`
  );
};
document.getElementById("btnIdleCustomConfirm").onclick = submitIdleCustomModal;
document.getElementById("inIdleCustomMinutes").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); submitIdleCustomModal(); }
  if (e.key === "Escape") { e.preventDefault(); closeIdleCustomModal(); }
});
document.getElementById("idleCustomModal").addEventListener("click", (e) => {
  if (e.target.id === "idleCustomModal") closeIdleCustomModal();
});
document.querySelectorAll("#idleModalPresetSeg .seg-btn").forEach((btn) => {
  btn.onclick = () => {
    const mins = clampIdleMinutes(btn.dataset.min);
    const inEl = document.getElementById("inAutoStopMinutes");
    if (inEl) inEl.value = String(mins);
    syncPresetSegButtons("idleModalPresetSeg", mins);
  };
});
document.getElementById("inAutoStopMinutes").addEventListener("input", (e) => {
  syncPresetSegButtons("idleModalPresetSeg", Number(e.target.value));
});
document.getElementById("chkVoice").onchange = (e) => apiPost("/api/alerts/config", { voice_enabled: e.target.checked }).then(pollNow);
document.getElementById("chkNotify").onchange = (e) => apiPost("/api/alerts/config", { notify_enabled: e.target.checked }).then(pollNow);
document.getElementById("btnTestAcq").onclick = () => apiPost("/api/alerts/test", { kind: "acquired", account_id: formReqAcc, gpu: formReqGpu }).then(pollNow);
document.getElementById("btnTestRel").onclick = () => apiPost("/api/alerts/test", { kind: "released", account_id: formReqAcc, gpu: formReqGpu }).then(pollNow);

document.getElementById("chkReqAgg").onchange = (e) => {
  formReqAggEnabled = Boolean(e.target.checked);
  if (formReqAggEnabled && latestState) {
    const s = latestState.settings || {};
    const accList = (s.accounts || []).filter((a) => a.enabled !== false);
    const accSnaps = latestState.accounts || {};
    const eligible = accList.filter((a) => !isZeroBalanceSnap(accSnaps[a.id]));
    formReqAggAccounts = formReqAggAccounts.filter((id) => eligible.some((a) => a.id === id));
    if (formReqAggAccounts.length < 2) {
      formReqAggAccounts = eligible.map((a) => a.id);
    }
  }
  if (latestState) renderRequesterAndAlerts(latestState);
};

document.getElementById("btnReqAdd").onclick = async () => {
  const intervalSec = Math.max(5, Math.min(3600, Number(document.getElementById("inReqInterval").value) || 120));
  document.getElementById("inReqInterval").value = intervalSec;
  const hmChk = document.getElementById("chkReqHighMem");
  const accSnaps = (latestState && latestState.accounts) || {};
  if (formReqAggEnabled) {
    formReqAggAccounts = formReqAggAccounts.filter((id) => !isZeroBalanceSnap(accSnaps[id]));
    if (formReqAggAccounts.length < 2) {
      showToast("聚合申请请至少选择 2 个有积分的启用账号");
      return;
    }
  } else if (isZeroBalanceSnap(accSnaps[formReqAcc])) {
    showToast("当前选中账号无可用积分 (0.00 CU)，请切换有积分账号");
    return;
  }
  const sessEl = document.getElementById("inReqSession");
  const curVal = (sessEl.value || "").trim();
  if (reqSessionAuto || !curVal || AUTO_TS_NAME_RE.test(curVal)) {
    refreshAutoSessionName(true);
  }
  const res = await apiPost("/api/requester/add", {
    account_id: formReqAcc,
    gpu: formReqGpu,
    high_mem: Boolean(hmChk && !hmChk.disabled && hmChk.checked),
    interval_sec: intervalSec,
    session_name: sessEl.value,
    mode: document.getElementById("selReqMode").value,
    aggregate: formReqAggEnabled,
    account_ids: formReqAggEnabled ? formReqAggAccounts : undefined,
  });
  if (res && res.ok) {
    sessEl.value = res.session_name;
    reqSessionAuto = true;
    activeReqTab = res.task_id;
    showToast(res.is_aggregate ? `已创建聚合竞速任务 (${res.session_name})` : `已创建标签并启动抢卡 (${res.session_name})`);
  } else {
    showToast((res && res.message) || "启动失败");
  }
  pollNow();
};
document.getElementById("btnReqStopAll").onclick = () => {
  const activeCount = (latestState && latestState.requester && latestState.requester.active_count) || 0;
  if (!activeCount) return;
  openConfirmModal({
    title: `确认停止全部 ${activeCount} 个抢卡任务？`,
    text: `当前有 ${activeCount} 个正在运行中的算力申请任务。\n停止后所有任务均不再自动重试。`,
    confirmText: "确认全部停止",
    onConfirm: async () => {
      await apiPost("/api/requester/stop_all");
      showToast("已停止全部抢卡任务");
      pollNow();
    },
  });
};
document.getElementById("btnReqClearLogs").onclick = () => {
  openConfirmModal({
    title: "确认清空全部申请汇总日志？",
    text: "将清空首页的「全部任务与通知汇总日志」记录（不影响运行中的任务和历史账单）。",
    confirmText: "确认清空",
    onConfirm: async () => {
      await apiPost("/api/requester/clear_logs");
      showToast("已清空汇总日志");
      pollNow();
    },
  });
};
document.getElementById("btnReleaseAllTop").onclick = promptReleaseAllSessions;

document.getElementById("confirmGuardInput").oninput = (e) => {
  if (!pendingConfirmRequiredText) return;
  const ok = String(e.target.value || "").trim() === pendingConfirmRequiredText;
  document.getElementById("btnConfirmAction").disabled = !ok;
};
document.getElementById("btnConfirmAction").onclick = async () => {
  if (pendingConfirmRequiredText) {
    const val = String(document.getElementById("confirmGuardInput").value || "").trim();
    if (val !== pendingConfirmRequiredText) {
      showToast(`请完整输入「${pendingConfirmRequiredText}」`);
      return;
    }
  }
  const fn = pendingConfirmHandler;
  closeConfirmModal();
  if (typeof fn === "function") await fn();
};

document.getElementById("btnExportCsv").onclick = async () => {
  if (!window.pywebview || !window.pywebview.api) { showToast("请在桌面窗口中使用导出 CSV 功能"); return; }
  const res = await window.pywebview.api.export_history_csv();
  if (res && res.ok) showToast(`已导出 ${res.rows} 条记录到 ${res.path}`);
  else if (res && !res.cancelled) showToast("导出失败: " + (res.message || ""));
};
document.getElementById("btnClearEnded").onclick = () => {
  const rows = (latestState && latestState.ledger && latestState.ledger.rows) || [];
  const endedCnt = rows.filter((r) => !r.active).length;
  if (endedCnt === 0) {
    showToast("当前没有已结束的历史账单记录可清理");
    return;
  }
  openConfirmModal({
    title: `确认永久删除 ${endedCnt} 条已结束的历史账单？`,
    text: `即将从本机持久化账单中永久删除 ${endedCnt} 条已结束的 GPU/TPU 使用记录，删除后无法恢复。\n建议先点击「⬇ 导出 CSV 账单」留底备份。`,
    confirmText: "永久删除历史记录",
    requireText: "确认删除",
    onConfirm: async () => {
      const res = await apiPost("/api/clear_ended");
      if (res && res.ok) {
        showToast(`已永久清理 ${res.removed} 条已结束历史记录`);
        pollNow();
      }
    },
  });
};

document.addEventListener("DOMContentLoaded", () => {
  const track = document.getElementById("accountsTrack");
  if (track) {
    track.addEventListener("wheel", (e) => {
      if (Math.abs(e.deltaY) > Math.abs(e.deltaX) && track.scrollWidth > track.clientWidth) {
        e.preventDefault();
        track.scrollLeft += e.deltaY;
      }
    }, { passive: false });
  }
  pollNow();
  setInterval(pollNow, 1000);
});
window.addEventListener("resize", () => { if (latestState) renderState(latestState); });
</script>
</body>
</html>
"""


def _bring_existing_window_to_front() -> None:
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = user32.FindWindowW(None, WINDOW_TITLE)
        if not hwnd:
            found = []
            WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

            def _cb(h, _lp):
                length = user32.GetWindowTextLengthW(h)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(h, buf, length + 1)
                    if buf.value.startswith(APP_TITLE):
                        found.append(h)
                        return False
                return True

            user32.EnumWindows(WNDENUMPROC(_cb), 0)
            if found:
                hwnd = found[0]
        if hwnd:
            user32.ShowWindow(hwnd, 9 if user32.IsIconic(hwnd) else 5)
            cur_tid = kernel32.GetCurrentThreadId()
            fg_hwnd = user32.GetForegroundWindow()
            fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
            target_tid = user32.GetWindowThreadProcessId(hwnd, None)
            if fg_tid and fg_tid != cur_tid:
                user32.AttachThreadInput(fg_tid, cur_tid, True)
            if target_tid and target_tid != cur_tid:
                user32.AttachThreadInput(target_tid, cur_tid, True)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            if fg_tid and fg_tid != cur_tid:
                user32.AttachThreadInput(fg_tid, cur_tid, False)
            if target_tid and target_tid != cur_tid:
                user32.AttachThreadInput(target_tid, cur_tid, False)
    except Exception:
        pass


def _acquire_single_instance_mutex():
    if sys.platform != "win32":
        return None, True
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if kernel32.GetLastError() == 183:
        if handle:
            kernel32.CloseHandle(handle)
        return None, False
    return handle, True


def main() -> int:
    mutex_handle, is_primary = _acquire_single_instance_mutex()
    if not is_primary:
        _bring_existing_window_to_front()
        return 0

    srv = None
    backend = None
    try:
        if sys.platform == "win32":
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                try:
                    ctypes.windll.user32.SetProcessDPIAware()
                except Exception:
                    pass

        backend = MonitorBackend()
        srv, port = start_local_server(backend)
        backend.start()

        win = webview.create_window(
            title=WINDOW_TITLE,
            url=f"http://127.0.0.1:{port}/",
            js_api=DialogBridge(backend),
            width=1380,
            height=890,
            min_size=(820, 640),
            background_color="#F5F7FB",
            text_select=True,
        )
        backend.window = win
        win.events.closed += backend.shutdown

        webview.start(gui="edgechromium", debug=False)
        return 0
    finally:
        if backend is not None:
            backend.shutdown()
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
        if mutex_handle and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(mutex_handle)
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
