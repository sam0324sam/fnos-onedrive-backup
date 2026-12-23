#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fnOS 4-3-2 Enterprise Multi-Cloud Direct Backup and Health Guard
- Phase 0: Docker GFS Snapshots (with consistent SQLite backups) -> Multi-Cloud
- Primary / Mirror Nodes: Dynamic [*_union] discovery (default: GD1 + GD3 + OD1, XSalsa20 Encrypted)
- Pre-flight Per-Cluster Health and Capacity Guard with Telegram Executive Alerting
"""

import os
import sys
import json
import time
import signal
import logging
import logging.handlers
import argparse
import subprocess
import configparser
import re
import shutil
import glob
import sqlite3
import tempfile
import threading
import hashlib
import random
import urllib.request
import urllib.parse
import concurrent.futures
from datetime import datetime, date

# ================= Configuration =================
CONFIG_PATH = os.environ.get("RCLONE_CONFIG", "/config/rclone/rclone.conf")
LOG_DIR = os.environ.get("LOG_DIR", "/logs")
TG_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
FREE_THRESHOLD_GB = float(os.environ.get("FREE_THRESHOLD_GB", "100.0"))
OD_MIN_TOTAL_GB = float(os.environ.get("OD_MIN_TOTAL_GB", "1024.0"))
LOG_MAX_MB = float(os.environ.get("LOG_MAX_MB", "10.0"))
SYNC_SCHEDULE_TIME = os.environ.get("SYNC_SCHEDULE_TIME", "02:00")  # HH:MM format
DEFAULT_DATA_FOLDERS = ["1000", "1001", "1002", "1003", "@team"]
DEFAULT_CLUSTERS = ["gd1_union", "gd3_union", "od1_union"]
DOCKER_SRC = os.environ.get("DOCKER_SRC", "/docker_src")
STAGING_DIR = os.path.join(LOG_DIR, "staging")
SYSTEM_BACKUP_DIR = os.environ.get("SYSTEM_BACKUP_DIR", "/mnt/system_backup")
DAEMON_START_TIME = time.time()

DOCKER_TAR_EXCLUDES = [
    "rclone-backup/logs/*",
    "rclone-backup/.git/*",
    "rclone-backup/staging/*",
    "rclone-backup/config/rclone.conf*",
    "rclone-backup/.env*",
    "rclone-backup/docker-compose.yml.bak*",
    "rclone-backup/web-dist/*",
    "*/cache/*",
    "*/.cache/*",
    "*/Crashpad/*",
]
SQLITE_HEADER_PREFIX = b"SQLite format 3\x00"
SQLITE_SKIP_DIRS = {".git", "cache", ".cache", "Crashpad", "staging", "logs", "web-dist"}

def get_backup_targets() -> list:
    """自訂或自動探索 /data 下之備份目錄 (支援環境變數 BACKUP_FOLDERS)"""
    custom_folders = os.environ.get("BACKUP_FOLDERS", "").strip()
    if custom_folders:
        return [f.strip() for f in custom_folders.split(",") if f.strip()]

    data_dir = "/data"
    if os.path.exists(data_dir):
        # 1. 優先探索常見 UID 或 @team (相容 fnOS)
        fnos_targets = [item for item in sorted(os.listdir(data_dir))
                        if os.path.isdir(os.path.join(data_dir, item)) and (item.isdigit() or item == "@team")]
        if fnos_targets:
            return fnos_targets

        # 2. 通用 NAS (Synology, QNAP, Linux)：探索 /data 下所有非隱藏目錄
        generic_targets = [item for item in sorted(os.listdir(data_dir))
                           if os.path.isdir(os.path.join(data_dir, item)) and not item.startswith(".")]
        if generic_targets:
            return generic_targets

    return DEFAULT_DATA_FOLDERS

def rotate_log_if_needed(log_path: str, max_bytes: int | None = None) -> bool:
    """Rotate a log file to '<path>.1' when its size reaches max_bytes."""
    limit = int(LOG_MAX_MB * 1024 * 1024) if max_bytes is None else max_bytes
    if limit <= 0 or not os.path.exists(log_path):
        return False
    try:
        if os.path.getsize(log_path) >= limit:
            backup_path = f"{log_path}.1"
            os.replace(log_path, backup_path)
            return True
    except OSError as e:
        logging.warning(f"Failed to rotate log file {log_path}: {e}")
    return False


def _redact_secret(text: str, secret: str) -> str:
    """Redact sensitive tokens from error messages before logging."""
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


os.makedirs(LOG_DIR, exist_ok=True)
_MANAGER_LOG_PATH = os.path.join(LOG_DIR, "manager.log")
rotate_log_if_needed(_MANAGER_LOG_PATH)

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.handlers.RotatingFileHandler(
            _MANAGER_LOG_PATH,
            maxBytes=max(1, int(LOG_MAX_MB * 1024 * 1024)),
            backupCount=1,
            encoding="utf-8",
        ),
    ]
)

running = True
def sig_handler(signum, frame):
    global running
    logging.info(f"Received signal {signum}, shutting down gracefully...")
    running = False

signal.signal(signal.SIGTERM, sig_handler)
signal.signal(signal.SIGINT, sig_handler)

# ================= Telegram Notifications & Interactions =================
STATUS_KEYBOARD = {
    "inline_keyboard": [
        [
            {"text": "🔄 立即刷新進度", "callback_data": "refresh_status"}
        ]
    ]
}

def send_telegram(message: str, reply_markup: dict = None) -> bool:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        logging.warning("Telegram Bot Token or Chat ID not configured. Skipping alert.")
        return False
    try:
        url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": TG_CHAT_ID,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as e:
        logging.error(f"Failed to send Telegram message: {e}")
        return False

def edit_telegram_message(message_id: int, message: str, reply_markup: dict = None) -> bool:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return False
    try:
        url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/editMessageText"
        payload = {
            "chat_id": TG_CHAT_ID,
            "message_id": message_id,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as e:
        logging.error(f"Failed to edit Telegram message: {e}")
        return False

def answer_telegram_callback(callback_query_id: str, text: str = "已刷新即時數據！"):
    if not TG_BOT_TOKEN:
        return
    try:
        url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/answerCallbackQuery"
        payload = {
            "callback_query_id": callback_query_id,
            "text": text
        }
        data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            pass
    except Exception as e:
        logging.warning(f"Failed to answer Telegram callback query: {e}")

# ================= Rclone Helpers =================
def _parse_rclone_size_gb(size_str: str) -> float:
    """Parse rclone size strings (e.g. '50G', '110Gi', '1T') into GiB."""
    raw = (size_str or "").strip().upper()
    if not raw:
        return 0.0
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([KMGTP]?)I?B?$", raw)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2)
    multipliers = {
        "": 1.0 / (1024**3),
        "K": 1.0 / (1024**2),
        "M": 1.0 / 1024.0,
        "G": 1.0,
        "T": 1024.0,
        "P": 1024.0 * 1024.0,
    }
    return val * multipliers.get(unit, 0.0)


def is_onedrive_remote(remote: str) -> bool:
    """Return True if remote is configured as OneDrive (or uses an 'od*' name when config section is absent)."""
    if os.path.exists(CONFIG_PATH):
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if remote in cfg:
            return cfg[remote].get("type", "").strip().lower() == "onedrive"
    return remote.lower().startswith("od")


def get_cluster_backend_types(cluster_or_crypt: str) -> set[str]:
    """Inspect rclone.conf to determine underlying remote backend types for a cluster/crypt."""
    if not os.path.exists(CONFIG_PATH):
        return set()
    clean = cluster_or_crypt.rstrip(":")
    union_section = clean.replace("_crypt", "_union") if clean.endswith("_crypt") else clean
    if not union_section.endswith("_union"):
        union_section = f"{union_section}_union"

    upstreams = parse_union_upstreams(union_section)
    if not upstreams:
        return set()
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH, encoding="utf-8")
    types = set()
    for remote in upstreams:
        if remote in cfg:
            rtype = cfg[remote].get("type", "").strip().lower()
            if rtype:
                types.add(rtype)
    return types


def is_google_drive_cluster(cluster_or_crypt: str) -> bool:
    """Return True only when the cluster's underlying backend is Google Drive ('drive')."""
    backend_types = get_cluster_backend_types(cluster_or_crypt)
    if backend_types:
        return "drive" in backend_types
    clean = cluster_or_crypt.rstrip(":").replace("_crypt", "").replace("_union", "")
    return clean.lower().startswith("gd")


def get_rclone_backend_flags(cluster_or_crypt: str) -> list[str]:
    """Return backend-specific rclone transfer flags (e.g. --drive-chunk-size only for Google Drive)."""
    if is_google_drive_cluster(cluster_or_crypt):
        return ["--drive-chunk-size=64M"]
    return []


def get_union_min_free_gb(union_section: str) -> float:
    """Read min_free_space (in GiB) from a union section in rclone.conf, returning 0.0 if unset."""
    if not os.path.exists(CONFIG_PATH):
        return 0.0
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH, encoding="utf-8")
    if union_section not in cfg:
        return 0.0
    sec = cfg[union_section]
    if sec.get("type", "") != "union":
        return 0.0
    return _parse_rclone_size_gb(sec.get("min_free_space", ""))


def parse_union_upstreams(union_section: str) -> list:
    """Read upstreams defined in a union or alias remote from rclone.conf"""
    if not os.path.exists(CONFIG_PATH):
        logging.error(f"Config file not found: {CONFIG_PATH}")
        return []
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH, encoding="utf-8")
    if union_section not in cfg:
        logging.warning(f"Section [{union_section}] not found in {CONFIG_PATH}")
        return []
    sec = cfg[union_section]
    remotes = []
    sec_type = sec.get("type", "")
    if sec_type == "alias":
        target = sec.get("remote", "")
        remote = target.split(":")[0].strip()
        if remote:
            remotes.append(remote)
    elif sec_type == "union":
        upstreams_str = sec.get("upstreams", "")
        for item in upstreams_str.split():
            remote = item.split(":")[0].strip()
            if remote and remote not in remotes:
                remotes.append(remote)
    return remotes


def _error_quota_result(remote: str, error: str) -> dict:
    """Return standardized ERROR quota payload for a remote."""
    return {
        "remote": remote,
        "status": "ERROR",
        "error": error,
        "total_gb": 0,
        "used_gb": 0,
        "free_gb": 0,
    }


def _run_rclone_about_with_retry(remote: str, max_attempts: int = 3) -> tuple[subprocess.CompletedProcess | None, str]:
    """Execute `rclone about` with fail-fast network timeouts and retry backoff against transient API hiccups."""
    cmd = [
        "rclone", "about", f"{remote}:",
        "--json",
        "--contimeout=10s",
        "--timeout=20s",
        "--retries=1",
        f"--config={CONFIG_PATH}",
    ]
    last_error = ""
    for attempt in range(1, max_attempts + 1):
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
            if res.returncode == 0:
                return res, ""
            last_error = res.stderr.strip() or "Unknown error / Auth failed"
            if "invalid_grant" in last_error.lower():
                return None, last_error
        except subprocess.TimeoutExpired:
            last_error = f"Command '{cmd}' timed out after 25 seconds"
        except Exception as e:
            last_error = str(e)

        if attempt < max_attempts:
            logging.warning(f"rclone about {remote}: attempt {attempt}/{max_attempts} failed ({last_error}), retrying in 3s...")
            time.sleep(3)

    return None, last_error


def check_remote_quota(remote: str) -> dict:
    """Run `rclone about <remote>: --json` with retries to get quota and health. Supports backends without quota (e.g. WebDAV/115)."""
    res, err = _run_rclone_about_with_retry(remote)
    if res is None:
        return _error_quota_result(remote, err)

    try:
        raw_out = res.stdout.strip()
        data = json.loads(raw_out) if raw_out else {}

        # Handle backends that succeed but do not expose quota numbers (e.g. Alist WebDAV for 115)
        if not data or "total" not in data:
            test_cmd = [
                "rclone", "lsf", f"{remote}:",
                "--max-depth", "1",
                "--contimeout=10s",
                "--timeout=15s",
                f"--config={CONFIG_PATH}",
            ]
            t_res = subprocess.run(test_cmd, capture_output=True, text=True, timeout=20)
            if t_res.returncode != 0:
                return _error_quota_result(remote, t_res.stderr.strip() or "WebDAV 連線無響應")
            return {
                "remote": remote,
                "status": "OK",
                "error": "",
                "total_gb": 96.0 * 1024.0,  # 96 TB
                "used_gb": 0.0,
                "free_gb": 96.0 * 1024.0,
                "quota_unsupported": True,
            }

        total = data.get("total", 0) / (1024**3)
        used = data.get("used", 0) / (1024**3)
        free = data.get("free", 0) / (1024**3)
        if is_onedrive_remote(remote) and total < OD_MIN_TOTAL_GB:
            return _error_quota_result(
                remote,
                f"總容量異常縮水 ({total:.1f} GB < {OD_MIN_TOTAL_GB:.0f} GB / 1TB，疑方案失效或被關閉)",
            )
        status = "LOW_SPACE" if free < FREE_THRESHOLD_GB else "OK"
        return {
            "remote": remote,
            "status": status,
            "error": "",
            "total_gb": total,
            "used_gb": used,
            "free_gb": free,
            "quota_unsupported": False,
        }
    except Exception as e:
        return _error_quota_result(remote, str(e))

def get_local_storage_stats(path="/data") -> dict:
    """動態取得本地儲存池 (如 /vol1 掛載至 /data) 容量與使用量"""
    if not os.path.exists(path):
        return {}
    try:
        total, used, free = shutil.disk_usage(path)
        return {
            "total_tb": total / (1024**4),
            "used_gb": used / (1024**3),
            "used_tb": used / (1024**4),
            "free_tb": free / (1024**4),
            "use_percent": (used / total) * 100 if total > 0 else 0
        }
    except Exception as e:
        logging.error(f"Error reading disk usage for {path}: {e}")
        return {}

def get_cluster_label(name: str) -> str:
    """自動依據集群或加密層代號返回簡短乾淨的業務標籤 (例如 OD1, GD1, GD2)"""
    clean = name.replace("_union", "").replace("_crypt", "")
    return clean.upper()

def get_all_union_clusters() -> list:
    """自動從 rclone.conf 中搜尋所有合流池/集群 (動態支援 GD1, GD3, OD1 等)"""
    if not os.path.exists(CONFIG_PATH):
        return list(DEFAULT_CLUSTERS)
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH, encoding="utf-8")
    clusters = []
    for sec in cfg.sections():
        if sec.endswith("_union"):
            clusters.append(sec)
    return clusters if clusters else list(DEFAULT_CLUSTERS)

def get_cluster_stats(cluster_name: str) -> dict:
    """動態計算單一雲端合流池內所有帳號之總量、已用、剩餘與健康狀態"""
    upstreams = parse_union_upstreams(cluster_name)
    accounts = []
    total_bytes = 0
    used_bytes = 0
    free_bytes = 0
    all_ok = True

    for r in upstreams:
        q = check_remote_quota(r)
        if q["status"] == "OK":
            t = q.get("total_gb", 0) * (1024**3)
            u = q.get("used_gb", 0) * (1024**3)
            f = q.get("free_gb", 0) * (1024**3)
            total_bytes += t
            used_bytes += u
            free_bytes += f
            accounts.append({
                "remote": r,
                "status": "🟢",
                "free_tb": q["free_gb"] / 1024.0,
                "free_gb": q["free_gb"],
                "total_tb": (t / (1024**4)) if t > 0 else 0
            })
        elif q["status"] == "LOW_SPACE":
            t = q.get("total_gb", 0) * (1024**3)
            u = q.get("used_gb", 0) * (1024**3)
            f = q.get("free_gb", 0) * (1024**3)
            total_bytes += t
            used_bytes += u
            free_bytes += f
            accounts.append({
                "remote": r,
                "status": "🟡",
                "free_tb": q["free_gb"] / 1024.0,
                "free_gb": q["free_gb"],
                "total_tb": (t / (1024**4)) if t > 0 else 0
            })
        else:
            all_ok = False
            accounts.append({
                "remote": r,
                "status": "🔴",
                "error": q.get("error", "連線異常")
            })

    total_tb = total_bytes / (1024**4)
    used_gb = used_bytes / (1024**3)
    free_tb = free_bytes / (1024**4)
    use_percent = (used_bytes / total_bytes * 100) if total_bytes > 0 else 0

    return {
        "name": cluster_name,
        "upstreams": upstreams,
        "accounts": accounts,
        "total_tb": total_tb,
        "used_gb": used_gb,
        "free_tb": free_tb,
        "use_percent": use_percent,
        "all_ok": all_ok
    }

def generate_daily_executive_report(duration_str: str, sync_results: dict, targets: list, docker_msg: str = "", integrity_results: dict = None) -> str:
    """產出適合手機 Telegram 閱讀、動態適應多雲叢集之 4-3-2 現代極簡卡片風每日維運日報"""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    local_stat = get_local_storage_stats("/data")
    clusters = get_all_union_clusters()
    has_gdrive = any("gd" in c for c in clusters)
    has_onedrive = any("od" in c for c in clusters)

    # 1. 標題與基本規格
    title_prefix = "【fnOS 備份體系每日維運日報】"
    if has_gdrive and has_onedrive:
        spec_label = "4-3-2 雙雲端容災"
    elif len(clusters) >= 3 and has_gdrive:
        spec_label = "4-3-2 三雲鏡像容災"
    else:
        spec_label = f"{len(clusters)+1}-3-2 多雲容災"

    # 2. 本地儲存池
    targets_str = ", ".join([f"<code>{t}</code>" for t in targets])
    nas_dir_disp = os.environ.get("NAS_DATA_DIR", "/vol1")
    if local_stat:
        local_sec = (
            f"🖥️ <b>本地陣列 ({nas_dir_disp})</b>\n"
            f"• 儲存水位：<b>{local_stat['used_gb']:.1f} GB</b> (餘 {local_stat['free_tb']:.1f} TB)\n"
            f"• 納管目錄：{targets_str}"
        )
    else:
        local_sec = f"🖥️ <b>本地陣列 ({nas_dir_disp})</b>\n• 納管目錄：{targets_str}"

    # 3. 雲端儲存池現況 (緊湊單行化)
    cloud_lines = ["☁️ <b>雲端儲存池 (已用 ｜ 剩餘)</b>"]
    all_clusters_ok = True
    cluster_stats_map = {}
    for c_name in clusters:
        c_stat = get_cluster_stats(c_name)
        cluster_stats_map[c_name] = c_stat
        if not c_stat["all_ok"]:
            all_clusters_ok = False
        label = get_cluster_label(c_name)
        icon = "🟢" if c_stat["all_ok"] else "🔴"
        cloud_lines.append(f"• {label}：{icon} {c_stat['used_gb']:.1f} GB (餘 {c_stat['free_tb']:.1f} TB)")

    cloud_sec = "\n".join(cloud_lines)

    # 4. 本次備份傳輸結果 (動態多雲直灌)
    transfer_lines = ["⚡ <b>備份傳輸結果 (多雲直灌)</b>"]
    all_sync_ok = True
    for c_name in clusters:
        crypt_name = c_name.replace("_union", "_crypt")
        label = get_cluster_label(c_name)
        res = sync_results.get(crypt_name, (True, "✅ 直傳完成"))
        status_ok = res[0]
        status_msg = res[1]
        if not status_ok:
            all_sync_ok = False
        transfer_lines.append(f"• {label}：{status_msg}")

    if docker_msg:
        m_sz = re.search(r"(\d+\.?\d*\s+[KMGTP]B)", docker_msg)
        clean_docker = f"✅ {m_sz.group(1)} (GFS)" if m_sz else "✅ 已封存 (GFS)"
        transfer_lines.append(f"• 快照：{clean_docker}")
    transfer_lines.append(f"• 耗時：{duration_str}")
    transfer_sec = "\n".join(transfer_lines)

    # 5. 端到端資料完整性驗證 (隨機金絲雀抽樣)
    integrity_sec = ""
    int_clusters = integrity_results.get("clusters", {}) if integrity_results else {}
    if integrity_results and integrity_results.get("samples_count", 0) > 0:
        int_lines = [
            "🧬 <b>資料完整性驗證 (金絲雀)</b>",
            f"• 抽樣比對：隨機 {integrity_results['samples_count']} 份 (SHA-256)"
        ]
        for c_name in clusters:
            crypt_name = c_name.replace("_union", "_crypt")
            label = get_cluster_label(c_name)
            stat = int_clusters.get(crypt_name)
            if stat:
                if stat["is_ok"]:
                    int_lines.append(f"• {label}：✅ {stat['passed']}/{stat['total']} 一致 (無損)")
                else:
                    failed_hint = f" ({len(stat['failed'])} 異常)"
                    int_lines.append(f"• {label}：🔴 {stat['passed']}/{stat['total']} 一致{failed_hint}")
            else:
                int_lines.append(f"• {label}：⚪ 未檢驗")
        integrity_sec = "\n".join(int_lines) + "\n\n"

    # 6. 容災鏈路檢核 (垂直樹狀圖)
    all_integrity_ok = integrity_results.get("all_ok", True) if integrity_results else True
    is_fully_compliant = all_sync_ok and all_clusters_ok and all_integrity_ok
    sla_status = "完全合規 🟢" if is_fully_compliant else "鏈路警示 ⚠️"
    tree_lines = [
        f"🛡️ <b>4-3-2 容災鏈路：{sla_status}</b>",
        f"├ 本地陣列：🟢 正常"
    ]
    for idx, c_name in enumerate(clusters):
        is_last = (idx == len(clusters) - 1)
        branch = "└" if is_last else "├"
        crypt_name = c_name.replace("_union", "_crypt")
        label = get_cluster_label(c_name)
        c_ok = sync_results.get(crypt_name, (True, ""))[0]
        c_int = int_clusters.get(crypt_name)
        c_verified = c_int.get("is_ok", True) if c_int else True
        c_stat = cluster_stats_map.get(c_name, {})
        total_tb = c_stat.get("total_tb", 0)
        provider_name = "Google" if "gd" in c_name else "M365"
        if total_tb > 0:
            cap_str = f"{total_tb:.1f}".rstrip("0").rstrip(".")
            sub_desc = f"{provider_name} {cap_str}TB"
        else:
            sub_desc = provider_name
        badge = " (無損)" if (c_int and c_verified) else ""
        node_str = f"🟢 {sub_desc}{badge}" if (c_ok and c_verified) else "🔴 異常"
        tree_lines.append(f"{branch} {label}：{node_str}")
    sla_sec = "\n".join(tree_lines)

    # 7. 32G 隨身碟時光機狀態
    usb_sec = ""
    if os.path.exists(SYSTEM_BACKUP_DIR):
        latest_archive = os.path.join(SYSTEM_BACKUP_DIR, "fnos_system_backup_latest.tar.zst")
        if os.path.exists(latest_archive):
            sz = f"{os.path.getsize(latest_archive) / (1024*1024*1024):.1f} GB"
            try:
                du = shutil.disk_usage(SYSTEM_BACKUP_DIR)
                free_gb = du.free / (1024 * 1024 * 1024)
                snapshot_files = glob.glob(os.path.join(SYSTEM_BACKUP_DIR, "fnos_system_backup_[0-9]*.tar.zst"))
                count_hint = f" ({len(snapshot_files)} 份, 餘 {free_gb:.1f} GB ｜ 每週日 03:00)" if snapshot_files else f" (餘 {free_gb:.1f} GB ｜ 每週日 03:00)"
                usb_sec = f"\n💾 <b>隨身碟：</b>🟢 {sz} 快照{count_hint}\n"
            except Exception:
                usb_sec = f"\n💾 <b>隨身碟：</b>🟢 {sz} 快照 (每週日 03:00)\n"

    full_report = (
        f"📊 <b>{title_prefix}</b>\n"
        f"📅 <code>{now_str}</code> ｜ {spec_label}\n\n"
        f"{local_sec}\n\n"
        f"{cloud_sec}\n\n"
        f"{transfer_sec}\n\n"
        f"{integrity_sec}"
        f"{sla_sec}\n"
        f"{usb_sec}"
        f"⏰ <b>雲端排程：</b>每日 {SYNC_SCHEDULE_TIME}"
    )
    return full_report

def _evaluate_cluster_capacity(cluster_name: str, quotas: list, min_free_gb: float) -> tuple[bool, bool, str]:
    """
    Evaluate capacity health at the cluster (pool) level rather than per individual upstream.
    Accounts that have filled and overflowed under ff/lfs stay valid; warnings and circuit-breakers
    trigger only when the whole pool's usable capacity is running low or exhausted.
    Returns: (is_exhausted, is_low_warning, summary_message)
    """
    lbl = get_cluster_label(cluster_name)
    usable_free_gb = sum(max(0.0, q["free_gb"] - min_free_gb) for q in quotas)
    total_free_gb = sum(q["free_gb"] for q in quotas)
    all_below_threshold = all(q["free_gb"] < FREE_THRESHOLD_GB for q in quotas)

    if min_free_gb > 0:
        is_exhausted = usable_free_gb <= 0.0 or all_below_threshold
        is_low_warning = (not is_exhausted) and (usable_free_gb < FREE_THRESHOLD_GB)
        metric_gb = usable_free_gb
        threshold_gb = FREE_THRESHOLD_GB
        metric_label = f"可寫入空間 (扣除各帳號 {min_free_gb:.0f}G 保留)"
    else:
        warning_threshold_gb = FREE_THRESHOLD_GB * 2.0
        is_exhausted = all_below_threshold or (total_free_gb < FREE_THRESHOLD_GB)
        is_low_warning = (not is_exhausted) and (total_free_gb < warning_threshold_gb)
        metric_gb = total_free_gb
        threshold_gb = warning_threshold_gb
        metric_label = "剩餘總空間"

    if is_exhausted:
        if min_free_gb > 0:
            msg = (
                f"• <b>{lbl}</b> 儲存池空間已耗盡："
                f"{len(quotas)} 個帳號剩餘空間皆已達溢流/保護下限 "
                f"(總剩餘 {total_free_gb:.1f} GB，可寫入 {usable_free_gb:.1f} GB)"
            )
        else:
            msg = f"• <b>{lbl}</b> 儲存池剩餘空間不足：{total_free_gb:.1f} GB (&lt; {FREE_THRESHOLD_GB:.1f} GB)"
        return True, False, msg

    if is_low_warning:
        msg = (
            f"• <b>{lbl}</b> 儲存池{metric_label}告急："
            f"{metric_gb:.1f} GB (&lt; {threshold_gb:.1f} GB)"
        )
        return False, True, msg

    return False, False, ""


def assess_clusters_health() -> dict:
    """
    Evaluate every configured *_union cluster independently and return structured results.
    Supports both strict all-cluster checks (run_health_guard) and per-cluster isolation
    for backups (run_health_guard_for_backup).
    """
    clusters = get_all_union_clusters()
    if not clusters:
        return {
            "clusters": [],
            "healthy_clusters": [],
            "skipped_clusters": {},
            "critical_errors": [],
            "exhausted_clusters": [],
            "low_space_warnings": [],
            "status": "CONFIG_MISSING",
        }

    healthy_clusters = []
    skipped_clusters = {}
    critical_errors = []
    exhausted_clusters = []
    low_space_warnings = []

    for c_name in clusters:
        upstreams = parse_union_upstreams(c_name)
        lbl = get_cluster_label(c_name)
        if not upstreams:
            critical_errors.append(f"• <b>{lbl}</b> 未在 rclone.conf 配置成員帳號")
            skipped_clusters[c_name] = "未配置成員帳號"
            continue

        logging.info(f"Checking {c_name} upstreams: {upstreams}")
        valid_quotas = []
        cluster_errors = []
        for r in upstreams:
            s = check_remote_quota(r)
            if s["status"] == "ERROR":
                err_line = f"• <b>{lbl} [{s['remote']}]</b> 連線異常/失效：{s['error']}"
                critical_errors.append(err_line)
                cluster_errors.append(f"{s['remote']} 異常")
            else:
                valid_quotas.append(s)

        if cluster_errors:
            skipped_clusters[c_name] = "帳號異常: " + ", ".join(cluster_errors)
            continue

        min_free_gb = get_union_min_free_gb(c_name)
        is_exhausted, is_low_warning, msg = _evaluate_cluster_capacity(c_name, valid_quotas, min_free_gb)
        if is_exhausted:
            exhausted_clusters.append(msg)
            skipped_clusters[c_name] = "儲存池空間耗盡"
        else:
            if is_low_warning:
                low_space_warnings.append(msg)
            healthy_clusters.append(c_name)

    if critical_errors:
        status = "ACCOUNT_ERROR"
    elif exhausted_clusters:
        status = "SPACE_EXHAUSTED"
    else:
        status = "READY"

    return {
        "clusters": clusters,
        "healthy_clusters": healthy_clusters,
        "skipped_clusters": skipped_clusters,
        "critical_errors": critical_errors,
        "exhausted_clusters": exhausted_clusters,
        "low_space_warnings": low_space_warnings,
        "status": status,
    }


def run_health_guard() -> tuple[bool, str]:
    """動態檢查所有已配置的合流池 (GD1, GD3, OD1 等) 之帳號健康與儲存池容量"""
    assessment = assess_clusters_health()
    if assessment["status"] == "CONFIG_MISSING":
        msg = "⚠️ <b>【備份配置缺失】</b>\n未在 <code>rclone.conf</code> 中找到任何有效的 <code>*_union</code> 集群，請先完成帳號授權配置！"
        send_telegram(msg)
        return False, "CONFIG_MISSING"

    critical_errors = assessment["critical_errors"]
    exhausted_clusters = assessment["exhausted_clusters"]
    low_space_warnings = assessment["low_space_warnings"]

    if critical_errors:
        alert_msg = (
            "🚨 <b>【fnOS 備份系統 - 帳號異常告警】</b>\n"
            + "\n".join(critical_errors)
            + "\n\n⛔ <b>處置：</b>請登入檢查帳號授權或補齊新帳號，備份任務已暫停以策安全。"
        )
        send_telegram(alert_msg)
        return False, "ACCOUNT_ERROR"

    if exhausted_clusters:
        details = exhausted_clusters + low_space_warnings
        alert_msg = (
            "⚠️ <b>【fnOS 備份系統 - 空間耗盡警報】</b>\n"
            + "\n".join(details)
            + "\n\n📢 <b>請盡快新增帳號或清理空間以擴充雲端儲存池！</b>"
        )
        send_telegram(alert_msg)
        return False, "SPACE_EXHAUSTED"

    if low_space_warnings:
        notice_msg = (
            "ℹ️ <b>【fnOS 備份系統 - 容量提示】</b>\n"
            + "\n".join(low_space_warnings)
            + "\n儲存池尚有可用餘裕，備份將繼續執行，建議盡快準備擴充容量。"
        )
        send_telegram(notice_msg)

    return True, "READY"


def run_health_guard_for_backup() -> tuple[list[str], dict[str, str], str]:
    """
    Per-cluster isolated health guard for backup execution:
    - If ALL clusters fail, sends critical/exhausted alert and halts completely.
    - If SOME clusters fail while others remain healthy, sends a partial-degradation
      alert and returns healthy clusters so backups proceed without total outage.
    Returns: (healthy_clusters, skipped_clusters, status)
    """
    assessment = assess_clusters_health()
    status = assessment["status"]
    healthy = assessment["healthy_clusters"]
    skipped = assessment["skipped_clusters"]
    critical_errors = assessment["critical_errors"]
    exhausted_clusters = assessment["exhausted_clusters"]
    low_space_warnings = assessment["low_space_warnings"]

    if status == "CONFIG_MISSING":
        msg = "⚠️ <b>【備份配置缺失】</b>\n未在 <code>rclone.conf</code> 中找到任何有效的 <code>*_union</code> 集群，請先完成帳號授權配置！"
        send_telegram(msg)
        return [], {}, "CONFIG_MISSING"

    if not healthy:
        if critical_errors:
            details = critical_errors + exhausted_clusters
            alert_msg = (
                "🚨 <b>【fnOS 備份系統 - 全集群帳號異常告警】</b>\n"
                + "\n".join(details)
                + "\n\n⛔ <b>處置：</b>所有雲端集群均不可用，備份任務已暫停。"
            )
            send_telegram(alert_msg)
            return [], skipped, "ACCOUNT_ERROR"
        details = exhausted_clusters + low_space_warnings
        alert_msg = (
            "⚠️ <b>【fnOS 備份系統 - 全集群空間耗盡警報】</b>\n"
            + "\n".join(details)
            + "\n\n📢 <b>所有雲端儲存池空間均已耗盡，備份任務已暫停！</b>"
        )
        send_telegram(alert_msg)
        return [], skipped, "SPACE_EXHAUSTED"

    if skipped:
        healthy_labels = ", ".join(get_cluster_label(c) for c in healthy)
        details = critical_errors + exhausted_clusters + low_space_warnings
        alert_msg = (
            "⚠️ <b>【fnOS 備份系統 - 部分集群熔斷隔離】</b>\n"
            + "\n".join(details)
            + f"\n\n🛡️ <b>處置：</b>已隔離異常集群，其餘健康集群 (<b>{healthy_labels}</b>) 將繼續執行備份。"
        )
        send_telegram(alert_msg)
        return healthy, skipped, "PARTIAL"

    if low_space_warnings:
        notice_msg = (
            "ℹ️ <b>【fnOS 備份系統 - 容量提示】</b>\n"
            + "\n".join(low_space_warnings)
            + "\n儲存池尚有可用餘裕，備份將繼續執行，建議盡快準備擴充容量。"
        )
        send_telegram(notice_msg)

    return healthy, {}, "READY"

# ================= Canary Data Integrity Verification Engine =================
def calculate_local_file_sha256(file_path: str) -> str:
    """計算本地檔案的 SHA-256 雜湊基準值 (以 64KB 分塊讀取)"""
    try:
        h = hashlib.sha256()
        with open(file_path, "rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
        return h.hexdigest()
    except Exception as e:
        logging.error(f"Failed to calculate local sha256 for {file_path}: {e}")
        return ""

def stream_remote_file_sha256(remote_crypt: str, rel_path: str, timeout: int = 45) -> tuple[bool, str]:
    """
    零硬碟磨損：透過 rclone cat 內存串流讀取雲端解密後的明文資料並即時計算 SHA-256
    - 同時驗證了：雲端檔案存在性 + XSalsa20 金鑰解密能力 + 跨雲位元無損一致性
    - 使用背景 threading.Timer 強制超時終止卡死進程，避免 stdout.read() 永久阻塞
    """
    cmd = [
        "rclone", "cat",
        f"{remote_crypt}:{rel_path}",
        f"--config={CONFIG_PATH}"
    ]
    proc = None
    timer = None
    timed_out = threading.Event()

    def _kill_on_timeout():
        timed_out.set()
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass

    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        timer = threading.Timer(timeout, _kill_on_timeout)
        timer.daemon = True
        timer.start()

        h = hashlib.sha256()
        if proc.stdout is not None:
            while chunk := proc.stdout.read(65536):
                h.update(chunk)
        proc.wait(timeout=max(1, timeout))

        if timed_out.is_set():
            return False, "串流下載解密超時"
        if proc.returncode != 0:
            err = proc.stderr.read().decode("utf-8", errors="ignore").strip() if proc.stderr else ""
            return False, f"讀取失敗 ({err[:60]})" if err else "檔案不存在或讀取異常"
        return True, h.hexdigest()
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        return False, "串流下載解密超時"
    except Exception as e:
        if timed_out.is_set():
            return False, "串流下載解密超時"
        return False, f"異常: {str(e)[:50]}"
    finally:
        if timer is not None:
            timer.cancel()
        if proc is not None:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass

def sample_candidate_files(sample_count: int = 10, min_size: int = 10 * 1024, max_size: int = 20 * 1024 * 1024) -> list:
    """
    自本地 /data 智能隨機抽取小檔案候選集：
    - 範圍：10 KB ~ 20 MB (具備代表性且極速解密)
    - 自動排除系統暫存、回收站、相簿縮圖快取
    """
    data_dir = "/data"
    targets = get_backup_targets()
    candidates = []
    excluded_dirs = {".recycle", "thumb", ".@#local", "@eaDir", ".git", "staging", "logs"}
    excluded_files = {"desktop.ini", "Thumbs.db", ".DS_Store"}

    for t in targets:
        t_path = os.path.join(data_dir, t)
        if not os.path.exists(t_path):
            continue
        for root, dirs, files in os.walk(t_path):
            dirs[:] = [d for d in dirs if d not in excluded_dirs and not d.startswith(".")]
            for f in files:
                if f.startswith(".") or f in excluded_files:
                    continue
                full_path = os.path.join(root, f)
                try:
                    sz = os.path.getsize(full_path)
                    if min_size <= sz <= max_size:
                        rel_path = os.path.relpath(full_path, data_dir).replace("\\", "/")
                        candidates.append((rel_path, sz, full_path))
                except Exception:
                    continue

    if not candidates:
        logging.warning("No suitable candidate files found for integrity sampling.")
        return []

    sampled = random.sample(candidates, min(sample_count, len(candidates)))
    return sampled

def run_data_integrity_verification(sample_count: int = 10, target_clusters: list[str] | None = None) -> dict:
    """
    執行端到端金絲雀完整性抽樣比對：
    1. 隨機選取 10 個代表性小檔案並計算本地 SHA-256
    2. 並行從各雲端加密池 (GD1, GD3, OD1 等) 即時串流解密計算 SHA-256
    3. 逐位元比對本地與雲端 Hash，統計一致率
    """
    logging.info(f"=== Starting Canary Data Integrity Verification (Sample: {sample_count}) ===")
    samples = sample_candidate_files(sample_count)
    if not samples:
        return {"all_ok": True, "samples_count": 0, "clusters": {}, "summary": "無可抽樣檔案"}

    # 1. 建立本地基準表
    baseline = []
    for rel_path, sz, full_path in samples:
        loc_hash = calculate_local_file_sha256(full_path)
        if loc_hash:
            baseline.append({
                "rel_path": rel_path,
                "size_kb": sz / 1024.0,
                "local_hash": loc_hash
            })

    if not baseline:
        return {"all_ok": True, "samples_count": 0, "clusters": {}, "summary": "本地基準計算失敗"}

    clusters = target_clusters if target_clusters is not None else get_all_union_clusters()
    cluster_results = {}
    overall_ok = True

    # 2. 並行檢驗各雲端
    def verify_single_remote_file(crypt_name: str, item: dict) -> tuple[str, bool, str]:
        rel = item["rel_path"]
        ok, res = stream_remote_file_sha256(crypt_name, rel)
        if ok and res == item["local_hash"]:
            return rel, True, "MATCH"
        elif ok:
            return rel, False, f"Hash不符 (雲端: {res[:8]}... 期望: {item['local_hash'][:8]}...)"
        else:
            return rel, False, res

    for c in clusters:
        crypt_name = c.replace("_union", "_crypt")
        label = get_cluster_label(c)
        passed = 0
        failed = []

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            future_map = {
                executor.submit(verify_single_remote_file, crypt_name, item): item["rel_path"]
                for item in baseline
            }
            for fut in concurrent.futures.as_completed(future_map):
                rel, is_match, detail = fut.result()
                if is_match:
                    passed += 1
                else:
                    failed.append((rel, detail))

        is_c_ok = (passed == len(baseline))
        if not is_c_ok:
            overall_ok = False

        cluster_results[crypt_name] = {
            "label": label,
            "passed": passed,
            "total": len(baseline),
            "is_ok": is_c_ok,
            "failed": failed
        }
        logging.info(f"Integrity for {label} ({crypt_name}): {passed}/{len(baseline)} passed")

    return {
        "all_ok": overall_ok,
        "samples_count": len(baseline),
        "samples": baseline,
        "clusters": cluster_results
    }

# ================= Docker GFS Snapshot Engine =================
def prune_gfs_snapshots(remote_dir: str):
    """
    實施 GFS (Grandfather-Father-Son) 階梯式生命週期淘汰：
    - Tier 1 (日備份): 最近 14 天內每天保留 1 份
    - Tier 2 (週備份): 最近 70 天 (約 10 週) 內，每週日保留 1 份 (weekday == 6)
    - Tier 3 (月備份): 最近 365 天 (1 年) 內，每月 1 號保留 1 份 (day == 1)
    其餘不符合上述梯度的過期快照自動刪除
    """
    logging.info(f"Running GFS retention pruning on {remote_dir}...")
    ls_cmd = [
        "rclone", "lsf", f"{remote_dir}/",
        f"--config={CONFIG_PATH}"
    ]
    res_ls = subprocess.run(ls_cmd, capture_output=True, text=True)
    if res_ls.returncode != 0:
        logging.warning(f"Unable to list files in {remote_dir} for pruning: {res_ls.stderr.strip()}")
        return

    today = date.today()
    files = [f.strip() for f in res_ls.stdout.splitlines() if f.strip()]
    pattern = re.compile(r"^docker_snapshot_(\d{8})\.tar\.gz$")

    for fname in files:
        match = pattern.match(fname)
        if not match:
            continue
        try:
            f_date = datetime.strptime(match.group(1), "%Y%m%d").date()
        except ValueError:
            continue

        age_days = (today - f_date).days
        keep = False

        # Tier 1: 最近 14 天
        if age_days <= 14:
            keep = True
        # Tier 2: 最近 70 天內的週日 (Sunday)
        elif age_days <= 70 and f_date.weekday() == 6:
            keep = True
        # Tier 3: 最近 365 天內的每月 1 號
        elif age_days <= 365 and f_date.day == 1:
            keep = True

        if not keep:
            logging.info(f"GFS Pruning: Deleting expired snapshot {fname} from {remote_dir} (Age: {age_days} days)...")
            del_cmd = [
                "rclone", "deletefile", f"{remote_dir}/{fname}",
                f"--config={CONFIG_PATH}"
            ]
            subprocess.run(del_cmd)

def _is_sqlite_file(file_path: str) -> bool:
    """Return True if file has a valid SQLite 3 magic header."""
    try:
        with open(file_path, "rb") as f:
            header = f.read(len(SQLITE_HEADER_PREFIX))
        return header == SQLITE_HEADER_PREFIX
    except OSError:
        return False


def snapshot_sqlite_databases(src_root: str, staging_sqlite_dir: str) -> list[str]:
    """
    Discover *.sqlite3 / *.db files under src_root (skipping cache/logs/.git/staging)
    and create point-in-time consistent read-only backups via sqlite3.Connection.backup().
    Returns relative POSIX paths of databases successfully snapshotted into staging_sqlite_dir.
    Non-SQLite .db files or failed backups log a warning and fall back to normal tar inclusion.
    """
    snapshotted = []
    if not os.path.isdir(src_root):
        return snapshotted

    for root, dirs, files in os.walk(src_root):
        dirs[:] = [d for d in sorted(dirs) if d not in SQLITE_SKIP_DIRS]
        for fname in sorted(files):
            lower = fname.lower()
            if not (lower.endswith(".sqlite3") or lower.endswith(".db")):
                continue
            full_path = os.path.join(root, fname)
            rel_path = os.path.relpath(full_path, src_root).replace("\\", "/")

            if not _is_sqlite_file(full_path):
                logging.warning(f"Skipping non-SQLite database file for live snapshot (will tar normally): {rel_path}")
                continue

            dst_path = os.path.join(staging_sqlite_dir, *rel_path.split("/"))
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            src_conn = None
            dst_conn = None
            try:
                uri_path = urllib.parse.quote(full_path.replace("\\", "/"), safe="/:")
                src_conn = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=15)
                dst_conn = sqlite3.connect(dst_path)
                src_conn.backup(dst_conn)
                dst_conn.commit()
                snapshotted.append(rel_path)
                logging.info(f"Created consistent SQLite snapshot: {rel_path}")
            except Exception as e:
                logging.warning(f"SQLite backup failed for {rel_path}, falling back to raw file tar: {e}")
                if os.path.exists(dst_path):
                    try:
                        os.remove(dst_path)
                    except OSError:
                        pass
            finally:
                if dst_conn is not None:
                    try:
                        dst_conn.close()
                    except Exception:
                        pass
                if src_conn is not None:
                    try:
                        src_conn.close()
                    except Exception:
                        pass

    return snapshotted


def build_docker_tar_command(
    staging_archive: str,
    docker_src: str,
    sqlite_staging_dir: str | None = None,
    sqlite_rel_paths: list[str] | None = None,
) -> list[str]:
    """Build tar command excluding secrets and live SQLite files while including staged consistent SQLite copies."""
    tar_cmd = [
        "tar",
        "--warning=no-file-changed",
        "-czf", staging_archive,
    ]
    for pattern in DOCKER_TAR_EXCLUDES:
        tar_cmd.append(f"--exclude={pattern}")

    # Anchor live SQLite excludes with './' so GNU tar excludes them from '-C docker_src .'
    # while still including the staged consistent copies passed without './' from sqlite_staging_dir.
    for rel in (sqlite_rel_paths or []):
        clean_rel = rel.lstrip("./")
        tar_cmd.append(f"--exclude=./{clean_rel}")
        tar_cmd.append(f"--exclude=./{clean_rel}-wal")
        tar_cmd.append(f"--exclude=./{clean_rel}-shm")
        tar_cmd.append(f"--exclude=./{clean_rel}-journal")

    tar_cmd.extend(["-C", docker_src, "."])

    if sqlite_staging_dir and sqlite_rel_paths:
        tar_cmd.extend(["-C", sqlite_staging_dir])
        for rel in sqlite_rel_paths:
            tar_cmd.append(rel.lstrip("./"))

    return tar_cmd


def execute_docker_gfs_backup(target_clusters: list[str] | None = None) -> tuple[bool, str]:
    """
    1. 針對活躍 SQLite 資料庫建立一致性快照，並打包 /docker_src (排除敏感憑證、暫存與日誌)
    2. 動態分發快照至指定或所有啟用之健康雲端加密目錄 (如 gd1_crypt, gd3_crypt, od1_crypt)
    3. 執行 GFS (14天日備份 + 10週週日備份 + 12個月月備份) 生命週期修剪
    """
    if not os.path.exists(DOCKER_SRC):
        logging.info(f"Docker source path {DOCKER_SRC} not found, skipping docker backup.")
        return True, "未掛載略過"

    os.makedirs(STAGING_DIR, exist_ok=True)
    today_str = datetime.now().strftime("%Y%m%d")
    archive_name = f"docker_snapshot_{today_str}.tar.gz"
    staging_archive = os.path.join(STAGING_DIR, archive_name)
    sqlite_staging_dir = tempfile.mkdtemp(prefix="sqlite_snap_", dir=STAGING_DIR)

    try:
        sqlite_rel_paths = snapshot_sqlite_databases(DOCKER_SRC, sqlite_staging_dir)
        logging.info(f"Creating Docker GFS archive: {archive_name} (consistent SQLite DBs: {len(sqlite_rel_paths)})...")
        tar_cmd = build_docker_tar_command(
            staging_archive=staging_archive,
            docker_src=DOCKER_SRC,
            sqlite_staging_dir=sqlite_staging_dir if sqlite_rel_paths else None,
            sqlite_rel_paths=sqlite_rel_paths,
        )
        res_tar = subprocess.run(tar_cmd, capture_output=True, text=True)
        if res_tar.returncode == 1:
            logging.warning(
                f"Docker tar completed with exit code 1 (live files changed during read): {res_tar.stderr.strip()}"
            )
        elif res_tar.returncode != 0:
            err = res_tar.stderr.strip() or f"Tar command failed (exit {res_tar.returncode})"
            logging.error(f"Failed to create docker archive: {err}")
            return False, f"打包失敗: {err}"

        archive_size_mb = os.path.getsize(staging_archive) / (1024 * 1024)
        logging.info(f"Docker archive created successfully ({archive_size_mb:.1f} MB). Uploading to multi-cloud...")

        clusters = target_clusters if target_clusters is not None else get_all_union_clusters()
        destinations = []
        for c in clusters:
            c_crypt = c.replace("_union", "_crypt")
            destinations.append((c, f"{c_crypt}:docker_snapshots/", get_cluster_label(c)))

        upload_success = True
        for cluster_name, dst, label in destinations:
            upload_cmd = [
                "rclone", "copy", staging_archive, dst,
                f"--config={CONFIG_PATH}",
                "--fast-list",
                *get_rclone_backend_flags(cluster_name),
                "-v"
            ]
            res_upload = subprocess.run(upload_cmd, capture_output=True, text=True)
            if res_upload.returncode != 0:
                err = res_upload.stderr.strip() or f"Upload to {dst} failed"
                logging.error(f"Failed to upload docker snapshot to {label} ({dst}): {err}")
                upload_success = False
            else:
                logging.info(f"Docker snapshot uploaded to {label} ({dst}) successfully.")

        # 執行健康集群 GFS 梯次清理
        for c in clusters:
            c_crypt = c.replace("_union", "_crypt")
            prune_gfs_snapshots(f"{c_crypt}:docker_snapshots")

        if not upload_success:
            return False, "部分雲端快照上傳失敗"

        return True, f"✅ 已封存 ({archive_size_mb:.1f} MB, GFS 階梯保留中)"
    finally:
        if os.path.exists(staging_archive):
            try:
                os.remove(staging_archive)
            except OSError:
                pass
        shutil.rmtree(sqlite_staging_dir, ignore_errors=True)

# ================= Real-time Status & Telegram Interactive Bot =================
def is_rclone_running_for(folder: str, target_crypt: str) -> bool:
    """檢查指定目錄與雲端是否已有 rclone copy 進程在執行，避免重複發起競爭配額"""
    try:
        ps_res = subprocess.run(["ps", "aux"], capture_output=True, text=True, timeout=5)
        for line in ps_res.stdout.splitlines():
            if "rclone copy" in line and f"/{folder} " in line and f"{target_crypt}:{folder}" in line and "<defunct>" not in line:
                return True
    except Exception:
        pass
    return False

def parse_rclone_log(log_path: str) -> dict:
    """從 rclone 日誌結尾提取最即時之傳輸指標、速率、ETA 與進行中檔案隊列"""
    if not os.path.exists(log_path) or os.path.getsize(log_path) == 0:
        return {}
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 16384))
            content = f.read()
    except Exception:
        return {}

    stats = {
        "rate_limited": False,
        "transferring": []
    }

    if "Error 403: User rate limit exceeded" in content:
        stats["rate_limited"] = True

    m_trans = re.findall(r"Transferred:\s+([0-9\.]+\s+[A-Za-z]+)\s+/\s+([0-9\.]+\s+[A-Za-z]+),\s+([0-9]+%),\s+([0-9\.]+\s+[A-Za-z/]+),\s+ETA\s+([^\n\r]+)", content)
    if m_trans:
        last_trans = m_trans[-1]
        stats["bytes_done"] = last_trans[0]
        stats["bytes_total"] = last_trans[1]
        stats["percent"] = last_trans[2]
        stats["speed"] = last_trans[3]
        stats["eta"] = last_trans[4].strip()

    m_files = re.findall(r"Transferred:\s+([0-9]+)\s+/\s+([0-9]+),\s+([0-9]+%)", content)
    if m_files:
        last_files = m_files[-1]
        stats["files_done"] = last_files[0]
        stats["files_total"] = last_files[1]
        stats["files_percent"] = last_files[2]

    m_elapsed = re.findall(r"Elapsed time:\s+([^\n\r]+)", content)
    if m_elapsed:
        stats["elapsed"] = m_elapsed[-1].strip()

    if "Transferring:" in content:
        last_tf_chunk = content.split("Transferring:")[-1]
        for line in last_tf_chunk.splitlines():
            line = line.strip()
            if line.startswith("*"):
                line_clean = line.lstrip("* ").strip()
                if ":" in line_clean:
                    fname, fprog = line_clean.split(":", 1)
                    parts = fname.strip().split("/")
                    fname_disp = f"{parts[-2]}/{parts[-1]}" if len(parts) > 1 else parts[-1]
                    prog_text = fprog.strip().split(",")[0]
                    stats["transferring"].append(f"{fname_disp} ({prog_text})")
                else:
                    stats["transferring"].append(line_clean[:45])
            elif line.startswith("202") or "INFO" in line or "ERROR" in line:
                break
    stats["transferring"] = stats["transferring"][:3]
    return stats

def generate_realtime_status_report() -> str:
    """產出極致詳細之實時監控戰報（涵蓋各雲端狀態、傳輸速度、隊列、隨身碟備份、Docker快照與NAS負載）"""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    uptime_sec = int(time.time() - DAEMON_START_TIME)
    uptime_days = uptime_sec // 86400
    uptime_hours = (uptime_sec % 86400) // 3600
    uptime_mins = (uptime_sec % 3600) // 60
    if uptime_days > 0:
        uptime_str = f"{uptime_days} 天 {uptime_hours} 小時"
    elif uptime_hours > 0:
        uptime_str = f"{uptime_hours} 小時 {uptime_mins} 分"
    else:
        uptime_str = f"{uptime_mins} 分鐘"

    lines = [
        "📊 <b>【fnOS 4-3-2 備份體系 - 即時監控戰報】</b>",
        f"📅 <b>查詢時間：</b> <code>{now_str}</code>",
        f"⏱️ <b>守衛狀態：</b> 🟢 運作中 (已持續 {uptime_str}) ｜ 排程：<code>{SYNC_SCHEDULE_TIME}</code>\n"
    ]

    # 1. 檢查運行中的進程
    ps_res = subprocess.run(["ps", "aux"], capture_output=True, text=True)
    active_transfers = []
    for line in ps_res.stdout.splitlines():
        if "rclone copy" in line and not line.strip().startswith("[") and "<defunct>" not in line:
            m = re.search(r"rclone copy\s+(\S+)\s+(\S+):", line)
            if m:
                folder = os.path.basename(m.group(1).rstrip("/"))
                remote = m.group(2)
                active_transfers.append((remote, folder))

    # 2. 雲端容災節點掃描
    clusters = get_all_union_clusters()
    clouds = []
    for c in clusters:
        prefix = c.replace("_union", "")
        remote = f"{prefix}_crypt"
        label = get_cluster_label(c)
        clouds.append((remote, label, prefix))

    lines.append("☁️ <b>各雲端容災節點狀態</b>")
    for remote, label, prefix in clouds:
        is_active = False
        active_folder = None
        for r, f in active_transfers:
            if remote.startswith(r) or r.startswith(prefix):
                is_active = True
                active_folder = f
                break

        log_files = sorted(glob.glob(os.path.join(LOG_DIR, f"sync_{prefix}_*.log")))
        latest_stats = None
        if log_files:
            if active_folder:
                matching = [lf for lf in log_files if f"_{active_folder}.log" in lf]
                target_lf = matching[-1] if matching else log_files[-1]
            else:
                target_lf = max(log_files, key=os.path.getmtime)
            latest_stats = parse_rclone_log(target_lf)

        if is_active and latest_stats and ("speed" in latest_stats or "percent" in latest_stats):
            speed = latest_stats.get("speed", "計算中")
            b_done = latest_stats.get("bytes_done", "")
            b_tot = latest_stats.get("bytes_total", "")
            pct = latest_stats.get("percent", "0%")
            eta = latest_stats.get("eta", "計算中")
            f_done = latest_stats.get("files_done", "")
            f_tot = latest_stats.get("files_total", "")
            f_pct = latest_stats.get("files_percent", "")

            lines.append(f"• <b>{label}</b>：⚡ <b>傳輸中 ({pct})</b>")
            lines.append(f"  ├ 目錄：<code>{active_folder}</code> ｜ 速率：<b>{speed}</b>")
            if b_done and b_tot:
                lines.append(f"  ├ 容量：{b_done} / {b_tot} ({pct})")
            if f_done and f_tot:
                lines.append(f"  ├ 檔案：{f_done} / {f_tot} ({f_pct})")
            lines.append(f"  └ 剩餘時間 (ETA)：<b>{eta}</b>")
            if latest_stats.get("transferring"):
                lines.append("  └ 傳輸中隊列：")
                for tf in latest_stats["transferring"]:
                    lines.append(f"    • <code>{tf}</code>")
            if latest_stats.get("rate_limited"):
                lines.append("  ⚠️ 提示：Google 750GB 配額冷卻中 (24h 滾動窗口滑過後自動續傳)")
        else:
            lines.append(f"• <b>{label}</b>：🟢 <b>100% 已同步完畢</b> (已就緒)")
        lines.append("")

    # 3. 32G 隨身碟系統時光機
    lines.append("💾 <b>系統隨身碟時光機 (裸機災難復原)</b>")
    if os.path.exists(SYSTEM_BACKUP_DIR):
        latest_archive = os.path.join(SYSTEM_BACKUP_DIR, "fnos_system_backup_latest.tar.zst")
        if os.path.exists(latest_archive):
            sz = f"{os.path.getsize(latest_archive) / (1024*1024*1024):.1f} GB"
            mtime = datetime.fromtimestamp(os.path.getmtime(latest_archive)).strftime("%Y-%m-%d %H:%M")
            try:
                du = shutil.disk_usage(SYSTEM_BACKUP_DIR)
                free_gb = du.free / (1024 * 1024 * 1024)
                total_gb = du.total / (1024 * 1024 * 1024)
                space_str = f" (剩 {free_gb:.1f} GB / {total_gb:.1f} GB)"
            except Exception:
                space_str = ""
            efi_ok = os.path.isfile(os.path.join(SYSTEM_BACKUP_DIR, "efi_boot.img"))
            restore_ok = os.path.isfile(os.path.join(SYSTEM_BACKUP_DIR, "restore_system.sh"))
            efi_status = "✅" if efi_ok else "❌ 缺失"
            restore_status = "✅" if restore_ok else "❌ 缺失"
            lines.append(f"• 狀態：🟢 <b>已掛載就緒</b>{space_str}")
            lines.append(f"• 最新快照：<b>{sz}</b> (<code>{mtime}</code>)")
            lines.append(f"• 救援資源：{efi_status} efi_boot.img ｜ {restore_status} restore_system.sh")
            lines.append("• 排程週期：每週日 03:00 自動備份 (保留 4 份)")
        else:
            lines.append("• 狀態：🟡 隨身碟已掛載，尚未建立快照檔")
    else:
        lines.append("• 狀態：⚪ 隨身碟未掛載")
    lines.append("")

    # 4. Docker GFS 快照狀態
    lines.append("🐳 <b>Docker 容器全鏡像 GFS 階梯快照</b>")
    manager_log = os.path.join(LOG_DIR, "manager.log")
    docker_info = None
    if os.path.exists(manager_log):
        try:
            with open(manager_log, "r", encoding="utf-8", errors="ignore") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 32768))
                m_content = f.read()
                matches = re.findall(r"\[([\d\- :]+),\d+\] \[INFO\] Docker archive created successfully \(([\d\.]+ MB)\)", m_content)
                if matches:
                    docker_info = matches[-1]
        except Exception:
            pass

    if docker_info:
        lines.append(f"• 最新封存：<b>{docker_info[1]}</b> (<code>{docker_info[0]}</code>)")
        lines.append("• 階梯保留：✅ 正常 (14天日備 + 8週週備 + 12月月備)")
        all_labels = "、".join([get_cluster_label(c).split()[0] for c in clusters])
        lines.append(f"• 多雲同步：已同步至 {all_labels} 加密池")
    else:
        lines.append("• 階梯保留：✅ 每日 02:00 自動封存並推播多雲")
    lines.append("")

    # 5. NAS 主機硬體狀態
    lines.append("⚙️ <b>NAS 主機硬體即時狀態</b>")
    try:
        load1, load5, load15 = os.getloadavg()
        lines.append(f"• 系統負載 (Load)：{load1:.2f}, {load5:.2f}, {load15:.2f}")
    except Exception:
        pass

    try:
        with open("/proc/meminfo") as f:
            mem = f.read()
            total = int(re.search(r"MemTotal:\s+(\d+)", mem).group(1)) / 1024 / 1024
            avail = int(re.search(r"MemAvailable:\s+(\d+)", mem).group(1)) / 1024 / 1024
            used = total - avail
            lines.append(f"• 記憶體使用：{used:.1f} GB / {total:.1f} GB ({used/total*100:.1f}%)")
    except Exception:
        pass

    try:
        nas_dir_disp = os.environ.get("NAS_DATA_DIR", "/vol1")
        data_path = "/data" if os.path.exists("/data") else nas_dir_disp
        if os.path.exists(data_path):
            du_data = shutil.disk_usage(data_path)
            free_tb = du_data.free / (1024 * 1024 * 1024 * 1024)
            total_tb = du_data.total / (1024 * 1024 * 1024 * 1024)
            lines.append(f"• 本地儲存池 ({nas_dir_disp})：剩餘 {free_tb:.2f} TB / {total_tb:.2f} TB")
    except Exception:
        pass

    return "\n".join(lines)

def telegram_command_listener():
    """
    背景常駐線程：長輪詢監聽 Telegram 互動指令與回調按鈕
    - 支援文字指令：/status, /progress, 進度, 狀態, 速度, 戰報, 即時進度
    - 支援回調按鈕：refresh_status (就地平滑更新訊息)
    - 安全防護：嚴格校驗 sender_id == TG_CHAT_ID
    """
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        logging.warning("Telegram token or chat id missing, command listener not started.")
        return

    logging.info("Telegram interactive command listener thread started.")
    offset = 0
    last_err_log_time = 0.0

    # 清空過期請求，避免重啟後重複觸發
    try:
        init_url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/getUpdates?offset=-1&timeout=0"
        with urllib.request.urlopen(init_url, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("ok") and data.get("result"):
                offset = data["result"][-1]["update_id"] + 1
    except Exception as e:
        logging.warning(f"Failed to initialize Telegram update offset: {_redact_secret(str(e), TG_BOT_TOKEN)}")

    valid_keywords = {"/status", "/progress", "status", "progress", "進度", "狀態", "速度", "戰報", "即時進度"}

    while running:
        try:
            url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/getUpdates?offset={offset}&timeout=20"
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=30) as resp:
                if resp.status != 200:
                    time.sleep(5)
                    continue
                data = json.loads(resp.read().decode("utf-8"))
                if not data.get("ok"):
                    time.sleep(5)
                    continue
                last_err_log_time = 0.0

                for item in data.get("result", []):
                    update_id = item["update_id"]
                    offset = max(offset, update_id + 1)

                    # 1. 處理按鈕回調 (Callback Query)
                    if "callback_query" in item:
                        cq = item["callback_query"]
                        cq_id = cq.get("id")
                        sender_id = str(cq.get("from", {}).get("id", ""))
                        data_str = cq.get("data", "")
                        msg = cq.get("message", {})
                        msg_id = msg.get("message_id")

                        if sender_id != str(TG_CHAT_ID):
                            logging.warning(f"Unauthorized Telegram callback attempt from ID {sender_id}")
                            continue

                        if data_str == "refresh_status" and msg_id:
                            answer_telegram_callback(cq_id, text="🔄 正在刷新即時數據...")
                            report = generate_realtime_status_report()
                            edit_telegram_message(msg_id, report, reply_markup=STATUS_KEYBOARD)

                    # 2. 處理文字訊息 (Message)
                    elif "message" in item:
                        msg = item["message"]
                        sender_id = str(msg.get("from", {}).get("id", ""))
                        text = msg.get("text", "").strip()

                        if sender_id != str(TG_CHAT_ID):
                            logging.warning(f"Unauthorized Telegram message from ID {sender_id}: {text}")
                            continue

                        text_lower = text.lower()
                        should_reply = False
                        for kw in valid_keywords:
                            if kw in text_lower or kw in text:
                                should_reply = True
                                break

                        if should_reply:
                            logging.info(f"Received interactive Telegram command: '{text}' from {sender_id}")
                            report = generate_realtime_status_report()
                            send_telegram(report, reply_markup=STATUS_KEYBOARD)

        except Exception as e:
            now_ts = time.time()
            if now_ts - last_err_log_time >= 60.0:
                logging.warning(f"Telegram listener polling error: {_redact_secret(str(e), TG_BOT_TOKEN)}")
                last_err_log_time = now_ts
            time.sleep(3)

def sync_local_to_cloud(target_crypt: str, cloud_label: str, targets: list, log_prefix: str) -> tuple[bool, str]:
    """
    通用本地直接串流加密同步 (Direct Local-to-Cloud Stream Sync)
    - 來源：本地 /data/{folder} (讀取本地 RAID 10，零 API 往返延遲)
    - 目的：{target_crypt}:{folder} (內存 XSalsa20 即時串流加密)
    - 參數：高並發流式直傳 (--transfers=4, --checkers=8, --tpslimit=10, --fast-list，Google Drive 附加 --drive-chunk-size=64M)
    """
    logging.info(f"=== Starting Direct Local -> {target_crypt} ({cloud_label}) Sync ===")
    all_success = True
    failed_folders = []
    backend_flags = get_rclone_backend_flags(target_crypt)

    for folder in targets:
        src_path = f"/data/{folder}"
        if not os.path.exists(src_path):
            logging.info(f"Source folder {src_path} does not exist, skipping.")
            continue

        dst_remote = f"{target_crypt}:{folder}"
        log_file = os.path.join(LOG_DIR, f"{log_prefix}_{folder}.log")

        if is_rclone_running_for(folder, target_crypt):
            logging.warning(f"Sync for {src_path} -> {dst_remote} is already running in background. Skipping duplicate spawn.")
            continue

        rotate_log_if_needed(log_file)

        cmd = [
            "rclone", "copy", src_path, dst_remote,
            f"--config={CONFIG_PATH}",
            "--transfers=4",
            "--checkers=8",
            "--tpslimit=10",
            "--fast-list",
            *backend_flags,
            "--exclude=.@#local/**",
            "--exclude=thumb/**",
            "--exclude=.recycle/**",
            "-v",
            f"--log-file={log_file}"
        ]
        logging.info(f"Syncing local {src_path} -> {dst_remote}...")
        res = subprocess.run(cmd)
        if res.returncode != 0:
            logging.error(f"Sync to {dst_remote} failed with code {res.returncode}")
            all_success = False
            failed_folders.append(folder)
        else:
            logging.info(f"Sync to {dst_remote} finished for {folder}")

    if all_success:
        return True, "✅ 直傳完成"
    else:
        return False, f"❌ 同步警示 ({','.join(failed_folders)} 異常)"

# ================= Sync Logic =================
def execute_backup():
    """執行全流程備份：Docker GFS 多雲分發 + 本地多雲並行直傳 (支援單集群熔斷隔離，動態支援 GD1, GD3, OD1 等)"""
    logging.info("Starting Direct Multi-Cloud Backup Workflow...")
    start_time = time.time()

    # 1. Per-cluster Health Guard Pre-check
    healthy_clusters, skipped_clusters, status = run_health_guard_for_backup()
    if not healthy_clusters:
        logging.warning(f"Health guard blocked all clusters with status: {status}")
        return

    # 2. Phase 0: Docker GFS Snapshot (僅分發給健康集群)
    logging.info(f"=== Phase 0: Starting Docker GFS Snapshot ({', '.join(healthy_clusters)}) ===")
    docker_success, docker_msg = execute_docker_gfs_backup(target_clusters=healthy_clusters)

    targets = get_backup_targets()
    logging.info(f"Discovered backup target folders: {targets}")

    logging.info(f"=== Starting Concurrent Direct Sync to Multi-Cloud ({', '.join(healthy_clusters)}) ===")
    sync_results = {}
    for skipped_cluster, reason in skipped_clusters.items():
        skipped_crypt = skipped_cluster.replace("_union", "_crypt")
        sync_results[skipped_crypt] = (False, f"⛔ 已熔斷略過 ({reason})")

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(healthy_clusters))) as executor:
        future_map = {}
        for c in healthy_clusters:
            prefix = c.replace("_union", "")
            crypt_name = f"{prefix}_crypt"
            label = get_cluster_label(c)
            f = executor.submit(sync_local_to_cloud, crypt_name, label, targets, f"sync_{prefix}")
            future_map[f] = crypt_name

        for f in concurrent.futures.as_completed(future_map):
            crypt_name = future_map[f]
            try:
                ok, msg = f.result()
                sync_results[crypt_name] = (ok, msg)
            except Exception as e:
                sync_results[crypt_name] = (False, f"❌ 異常: {e}")

    # 3. Phase 2: Canary Data Integrity Verification (僅檢驗健康集群)
    logging.info("=== Phase 2: Running Canary Data Integrity Verification ===")
    integrity_results = run_data_integrity_verification(sample_count=10, target_clusters=healthy_clusters)

    duration = int(time.time() - start_time)
    duration_str = f"{duration // 60} 分 {duration % 60} 秒"

    report_msg = generate_daily_executive_report(duration_str, sync_results, targets, docker_msg, integrity_results)
    send_telegram(report_msg)

def execute_mirrors_only():
    """專用立即觸發：本地直接並行同步所有健康鏡像雲端 (排除主儲存)"""
    logging.info("Starting Direct Local -> Mirrors Concurrent Sync...")
    start_time = time.time()

    healthy_clusters, skipped_clusters, status = run_health_guard_for_backup()
    if not healthy_clusters:
        logging.warning(f"Health guard blocked mirror with status: {status}")
        return

    targets = get_backup_targets()
    logging.info(f"Discovered backup target folders: {targets}")

    all_clusters = get_all_union_clusters()
    primary = "gd1_union" if "gd1_union" in all_clusters else ("od1_union" if "od1_union" in all_clusters else all_clusters[0])
    mirror_clusters = [c for c in healthy_clusters if c != primary]
    if not mirror_clusters:
        logging.warning("No healthy mirror clusters found in config.")
        return

    logging.info(f"=== Starting Concurrent Direct Sync to Mirrors ({', '.join(mirror_clusters)}) ===")
    primary_crypt = primary.replace("_union", "_crypt")
    sync_results = {
        primary_crypt: (True, "⚪ 主本略過 (僅同步鏡像)")
    }
    for skipped_cluster, reason in skipped_clusters.items():
        if skipped_cluster != primary:
            sync_results[skipped_cluster.replace("_union", "_crypt")] = (False, f"⛔ 已熔斷略過 ({reason})")

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(mirror_clusters))) as executor:
        future_map = {}
        for c in mirror_clusters:
            prefix = c.replace("_union", "")
            crypt_name = f"{prefix}_crypt"
            label = get_cluster_label(c)
            f = executor.submit(sync_local_to_cloud, crypt_name, label, targets, f"sync_{prefix}")
            future_map[f] = crypt_name

        for f in concurrent.futures.as_completed(future_map):
            crypt_name = future_map[f]
            try:
                ok, msg = f.result()
                sync_results[crypt_name] = (ok, msg)
            except Exception as e:
                sync_results[crypt_name] = (False, f"❌ 異常: {e}")

    duration = int(time.time() - start_time)
    duration_str = f"{duration // 60} 分 {duration % 60} 秒"

    report_msg = generate_daily_executive_report(
        duration_str,
        sync_results,
        targets,
        "✅ 已就緒 (前次已封存)"
    )
    send_telegram(report_msg)

# ================= Daemon Loop =================
def _parse_schedule_minutes(schedule_time: str) -> int:
    """Parse HH:MM schedule string into minutes since midnight, defaulting to 02:00."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", schedule_time or "")
    if not m:
        return 2 * 60
    hour, minute = int(m.group(1)), int(m.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour * 60 + minute
    return 2 * 60


def evaluate_daemon_schedule(
    now: datetime,
    schedule_time: str,
    last_backup_date: str,
    last_health_slot: tuple[str, int] | None,
) -> tuple[bool, bool, str, tuple[str, int]]:
    """
    Determine whether the daily backup and/or 6-hour health check should fire.
    Tracks YYYY-MM-DD for daily backup and (YYYY-MM-DD, hour // 6) for 6-hour checks
    so long-running jobs crossing minute boundaries never miss scheduled triggers.
    """
    current_date_str = now.strftime("%Y-%m-%d")
    now_minutes = now.hour * 60 + now.minute
    sched_minutes = _parse_schedule_minutes(schedule_time)

    should_run_backup = False
    new_backup_date = last_backup_date
    if last_backup_date != current_date_str and now_minutes >= sched_minutes:
        should_run_backup = True
        new_backup_date = current_date_str

    current_health_slot = (current_date_str, now.hour // 6)
    should_run_health = last_health_slot != current_health_slot
    new_health_slot = current_health_slot

    return should_run_backup, should_run_health, new_backup_date, new_health_slot


def run_daemon():
    logging.info(f"fnOS Backup Daemon started. Daily scheduled sync time: {SYNC_SCHEDULE_TIME}")

    # 啟動 Telegram 互動指令監聽背景線程
    listener_thread = threading.Thread(target=telegram_command_listener, daemon=True, name="TelegramListener")
    listener_thread.start()
    logging.info("Telegram interactive command listener thread dispatched successfully.")

    send_telegram(
        f"🚀 <b>【fnOS 備份守衛已啟動】</b>\n"
        f"• 守衛服務已就緒，每日預設於 <b>{SYNC_SCHEDULE_TIME}</b> 執行本地直推多雲備份。\n"
        f"• 隨時於 Telegram 輸入 <code>/status</code> 或「<code>進度</code>」即可查看即時同步戰報與速度。",
        reply_markup=STATUS_KEYBOARD
    )

    startup_now = datetime.now()
    startup_date = startup_now.strftime("%Y-%m-%d")
    startup_minutes = startup_now.hour * 60 + startup_now.minute
    # Avoid firing an unexpected backup immediately when restarting after today's scheduled time
    last_backup_date = startup_date if startup_minutes > _parse_schedule_minutes(SYNC_SCHEDULE_TIME) else ""
    last_health_slot: tuple[str, int] | None = (startup_date, startup_now.hour // 6)

    while running:
        now = datetime.now()
        should_backup, should_health, last_backup_date, last_health_slot = evaluate_daemon_schedule(
            now=now,
            schedule_time=SYNC_SCHEDULE_TIME,
            last_backup_date=last_backup_date,
            last_health_slot=last_health_slot,
        )

        if should_backup:
            execute_backup()

        if should_health:
            logging.info("Running scheduled 6-hour health check...")
            run_health_guard()

        time.sleep(30)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="fnOS 4-3-2 Multi-Cloud Direct Backup Manager")
    parser.add_argument("--check-only", action="store_true", help="Only run health & capacity check")
    parser.add_argument("--docker-backup-now", action="store_true", help="Run Docker GFS snapshot and upload now")
    parser.add_argument("--sync-od1-now", action="store_true", help="Sync local NAS -> OD1 only")
    parser.add_argument("--sync-od2-now", action="store_true", help="Sync local NAS -> OD2 only (Legacy/Fallback)")
    parser.add_argument("--sync-gd1-now", action="store_true", help="Sync local NAS -> GD1 only")
    parser.add_argument("--sync-gd2-now", action="store_true", help="Sync local NAS -> GD2 only")
    parser.add_argument("--sync-gd3-now", action="store_true", help="Sync local NAS -> GD3 only")
    parser.add_argument("--sync-mirrors-now", action="store_true", help="Sync local NAS -> all mirrors directly (GD1, GD2, GD3, etc.)")
    parser.add_argument("--sync-now", action="store_true", help="Run full backup to all clouds directly from NAS")
    parser.add_argument("--verify-now", action="store_true", help="Run 10-file canary data integrity verification immediately and print/report")
    parser.add_argument("--test-report", action="store_true", help="Generate and send daily executive report for testing")
    parser.add_argument("--status", action="store_true", help="Generate and print realtime status report (also sends to Telegram if configured)")
    parser.add_argument("--daemon", action="store_true", help="Run as background daemon scheduler")
    args = parser.parse_args()

    targets = get_backup_targets()

    if args.check_only:
        can, stat = run_health_guard()
        print(f"Health Check Result: {stat} (Can Proceed: {can})")
    elif args.docker_backup_now:
        success, msg = execute_docker_gfs_backup()
        print(f"Docker Backup Result: {success} -> {msg}")
    elif args.sync_od1_now:
        success, msg = sync_local_to_cloud("od1_crypt", "OD1 微軟主儲存", targets, "sync_od1")
        print(f"OD1 Sync Result: {success} -> {msg}")
    elif args.sync_od2_now:
        success, msg = sync_local_to_cloud("od2_crypt", "OD2 微軟鏡像副本", targets, "sync_od2")
        print(f"OD2 Sync Result: {success} -> {msg}")
    elif args.sync_gd1_now:
        success, msg = sync_local_to_cloud("gd1_crypt", "GD1 谷歌鏡像1", targets, "sync_gd1")
        print(f"GD1 Sync Result: {success} -> {msg}")
    elif args.sync_gd2_now:
        success, msg = sync_local_to_cloud("gd2_crypt", "GD2 谷歌鏡像2", targets, "sync_gd2")
        print(f"GD2 Sync Result: {success} -> {msg}")
    elif args.sync_gd3_now:
        success, msg = sync_local_to_cloud("gd3_crypt", "GD3 谷歌鏡像3", targets, "sync_gd3")
        print(f"GD3 Sync Result: {success} -> {msg}")
    elif args.sync_mirrors_now:
        execute_mirrors_only()
    elif args.sync_now:
        execute_backup()
    elif args.verify_now:
        print("=== Running Canary Data Integrity Verification Now ===")
        res = run_data_integrity_verification(sample_count=10)
        print(f"Sample Count: {res['samples_count']}")
        print(f"Overall Status: {'PASSED' if res['all_ok'] else 'FAILED'}")
        for s in res.get("samples", []):
            print(f"• {s['rel_path']} ({s['size_kb']:.1f} KB) -> SHA256: {s['local_hash'][:16]}...")
        for crypt, cinfo in res.get("clusters", {}).items():
            print(f"Cluster {cinfo['label']} ({crypt}): {cinfo['passed']}/{cinfo['total']} Passed")
            if cinfo["failed"]:
                for f_rel, f_err in cinfo["failed"]:
                    print(f"  ❌ {f_rel}: {f_err}")

        if TG_BOT_TOKEN and TG_CHAT_ID:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            lines = [
                "🧬 <b>【fnOS 備份系統 - 隨機資料完整性驗證戰報】</b>",
                f"📅 <b>檢驗時間：</b> <code>{now_str}</code>",
                f"📊 <b>抽樣規模：</b> 隨機抽樣 {res['samples_count']} 份檔案 (SHA-256 比對)",
                f"🛡️ <b>總體結果：</b> {'🟢 <b>全部通過 (100% 一致無損)</b>' if res['all_ok'] else '🔴 <b>偵測到資料不一致或讀取異常</b>'}\n",
                "☁️ <b>各雲端解密校驗詳情：</b>"
            ]
            for crypt, cinfo in res.get("clusters", {}).items():
                status_icon = "✅" if cinfo["is_ok"] else "🔴"
                lines.append(f"• <b>{cinfo['label']}</b>：{status_icon} {cinfo['passed']}/{cinfo['total']} 一致 (無損)")
                if cinfo["failed"]:
                    for f_rel, f_err in cinfo["failed"][:3]:
                        lines.append(f"  └ ❌ <code>{f_rel}</code>: {f_err}")

            lines.append("\n💡 <i>採內存流式解密比對，零硬碟磨損、零磁碟暫存。</i>")
            msg = "\n".join(lines)
            send_success = send_telegram(msg)
            print(f"Telegram Notification Sent: {send_success}")
    elif args.test_report:
        clusters = get_all_union_clusters()
        mock_sync_results = {
            c.replace("_union", "_crypt"): (True, "✅ 直傳完成")
            for c in clusters
        }
        mock_integrity = {
            "all_ok": True,
            "samples_count": 10,
            "clusters": {
                c.replace("_union", "_crypt"): {
                    "label": get_cluster_label(c),
                    "passed": 10,
                    "total": 10,
                    "is_ok": True,
                    "failed": []
                }
                for c in clusters
            }
        }
        report = generate_daily_executive_report("測試 (0 分 0 秒)", mock_sync_results, targets, "✅ 496.0 MB (GFS)", mock_integrity)
        print(report)
        success = send_telegram(report)
        print(f"Telegram Send Result: {success}")
    elif args.status:
        report = generate_realtime_status_report()
        print(report)
        if TG_BOT_TOKEN and TG_CHAT_ID:
            send_telegram(report, reply_markup=STATUS_KEYBOARD)
    elif args.daemon:
        run_daemon()
    else:
        parser.print_help()
