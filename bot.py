#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Telegram 媒体组下载器

目标：
- 支持添加来源：频道、超级群 Forum 话题
- 仅下载媒体（含相册 grouped_id）到本地目录
- 按媒体组记录下载完成与“最后消息”进度
- 可选：下载完成后 rclone copy 上传到 remote，成功后删除本地

落盘结构：
单媒体：
<DOWNLOAD_ROOT_DIR>/<来源标题>/<YYYY-MM-DD>/<FILE_PREFIX><消息ID>.<ext>
相册（grouped_id）：
<DOWNLOAD_ROOT_DIR>/<来源标题>/<YYYY-MM-DD>/<FOLDER_PREFIX><最小消息ID>/<FILE_PREFIX><消息ID>.<ext>

说明：
- 序号按“来源+日期”id
- 日期仅从消息文本/标题中提取 `YYYY年MM月DD日`，不再回退到消息发送日期
"""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
import logging
import logging.handlers
import os
import re
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from dotenv import load_dotenv

try:
    import socks
except ImportError:
    socks = None

from telethon import TelegramClient, events, functions, errors
from telethon.errors import FloodWaitError

from database import Database
from login_code import TELEGRAM_SERVICE_CHAT_ID, extract_login_code, format_login_code_notice
from upload import (
    DriveAccessError,
    DriveAuthError,
    UploadError,
    UploadNotifier,
    check_drive_access,
    copy_and_check,
    format_drive_failure,
    format_manual_upload_failure,
    format_upload_failure,
)

logger = logging.getLogger(__name__)

DATE_RE = re.compile(
    r"(?:(?P<y1>\d{4})年(?P<m1>\d{1,2})月(?P<d1>\d{1,2})日)"
    r"|(?:(?P<y2>\d{4})[./-](?P<m2>\d{1,2})[./-](?P<d2>\d{1,2}))"
)

_TELETHON_DEDUP_LAST_TS: Dict[str, float] = {}
_ACTIVE_MEDIA_DOWNLOADS = 0


def has_active_media_downloads() -> bool:
    return int(_ACTIVE_MEDIA_DOWNLOADS) > 0


@dataclass(frozen=True)
class PreparedDownloadGroup:
    group_uid: str
    date_str: str
    seq: int
    group_folder: str
    local_dir: Path
    remote_dir: Optional[str]
    last_message_id: int
    media_file_prefix: str
    media_ids: Tuple[int, ...] = ()


def _env_int(name: str, default: Optional[int] = None) -> Optional[int]:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"环境变量 {name} 必须是整数")


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _env_str(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return str(value)


def _env_str_allow_empty(name: str, default: Optional[str] = None) -> Optional[str]:
    if name not in os.environ:
        return default
    return str(os.environ.get(name) or "")


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None or value == "":
        return float(default)
    try:
        return float(value)
    except ValueError:
        raise ValueError(f"环境变量 {name} 必须是数字")


def normalize_rclone_remote(remote: Optional[str]) -> Optional[str]:
    if remote is None:
        return None
    r = str(remote).strip()
    if not r:
        return None
    return r if r.endswith(":") else f"{r}:"


def is_valid_rclone_remote_path(path: Optional[str]) -> bool:
    if not path:
        return False
    return re.match(r"^[A-Za-z0-9_\\-]+:", str(path)) is not None


def build_proxy() -> Optional[Tuple[int, str, int, bool, Optional[str], Optional[str]]]:
    if not _env_bool("PROXY_ENABLED", False):
        return None

    if socks is None:
        raise RuntimeError(
            "代理已启用但未安装 PySocks（pysocks）。请运行：python -m pip install -r requirements.txt；"
            "或将 PROXY_ENABLED=false 关闭代理。"
        )

    proxy_type_raw = (_env_str("PROXY_TYPE", "socks5") or "socks5").lower()
    if proxy_type_raw == "socks5":
        proxy_type = socks.SOCKS5
    elif proxy_type_raw == "socks4":
        proxy_type = socks.SOCKS4
    elif proxy_type_raw == "http":
        proxy_type = socks.HTTP
    else:
        proxy_type = socks.SOCKS5

    host = _env_str("PROXY_HOST", "127.0.0.1") or "127.0.0.1"
    port = _env_int("PROXY_PORT", 1080) or 1080
    username = _env_str("PROXY_USERNAME")
    password = _env_str("PROXY_PASSWORD")

    return (proxy_type, host, int(port), True, username, password)


@dataclass(frozen=True)
class AppConfig:
    api_id: int
    api_hash: str
    user_phone: Optional[str]
    download_root_dir: Path
    media_folder_prefix: str
    media_file_prefix: str
    media_group_flush_seconds: float
    max_download_concurrency: int
    max_group_concurrency: int
    rclone_enabled: bool
    rclone_remote: Optional[str]
    rclone_remote_base_dir: Optional[str]
    rclone_delete_local_after_upload: bool
    rclone_cleanup_db_after_upload: bool
    rclone_extra_args: List[str]
    rclone_retry_interval: int = 1800
    notify_chat_id: Optional[int] = None
    notify_topic_id: Optional[int] = None


def load_config() -> AppConfig:
    load_dotenv()
    try:
        import cryptg  # noqa: F401
    except Exception:
        logger.warning("未安装 cryptg，Telethon 将使用纯 Python AES，下载可能很慢；请在 venv 中安装 cryptg。")

    api_id = _env_int("API_ID")
    api_hash = _env_str("API_HASH")
    user_phone = _env_str("USER_PHONE")

    if not api_id or not api_hash:
        raise RuntimeError("请在 .env 中配置 API_ID 与 API_HASH")

    download_root = _env_str("DOWNLOAD_ROOT_DIR", "downloads") or "downloads"
    media_folder_prefix = _env_str_allow_empty("TG_MEDIA_FOLDER_PREFIX", "TG@BieLaoZai_") or ""
    media_file_prefix = _env_str_allow_empty("TG_MEDIA_FILE_PREFIX", "TG@BieLaoZai_") or ""
    flush_seconds = _env_float("MEDIA_GROUP_FLUSH_SECONDS", 2.0)
    max_download = int(_env_int("MAX_DOWNLOAD_CONCURRENCY", 5) or 5)
    max_download = max(1, min(30, max_download))
    max_groups = int(_env_int("MAX_GROUP_CONCURRENCY", max_download) or max_download)
    max_groups = max(1, min(50, max_groups))

    rclone_enabled = _env_bool("RCLONE_ENABLED", False)
    rclone_remote = normalize_rclone_remote(_env_str("RCLONE_REMOTE"))
    rclone_base = _env_str("RCLONE_REMOTE_BASE_DIR")
    rclone_delete = _env_bool("RCLONE_DELETE_LOCAL_AFTER_UPLOAD", True)
    rclone_cleanup_db_after_upload = _env_bool("RCLONE_CLEANUP_DB_AFTER_UPLOAD", True)

    extra_args_raw = _env_str("RCLONE_EXTRA_ARGS", "")
    rclone_extra_args = [arg for arg in (extra_args_raw or "").split() if arg.strip()]
    retry_interval = int(_env_int("RCLONE_RETRY_INTERVAL_SECONDS", 1800))
    if retry_interval < 0:
        raise ValueError("RCLONE_RETRY_INTERVAL_SECONDS 不能为负数")

    if rclone_enabled and not rclone_remote:
        raise RuntimeError("启用 RCLONE_ENABLED 时必须配置 RCLONE_REMOTE（例如 pikpak:）")

    return AppConfig(
        api_id=int(api_id),
        api_hash=str(api_hash),
        user_phone=user_phone,
        download_root_dir=Path(download_root),
        media_folder_prefix=str(media_folder_prefix),
        media_file_prefix=str(media_file_prefix),
        media_group_flush_seconds=float(flush_seconds),
        max_download_concurrency=int(max_download),
        max_group_concurrency=int(max_groups),
        rclone_enabled=rclone_enabled,
        rclone_remote=rclone_remote,
        rclone_remote_base_dir=rclone_base,
        rclone_delete_local_after_upload=rclone_delete,
        rclone_cleanup_db_after_upload=rclone_cleanup_db_after_upload,
        rclone_extra_args=rclone_extra_args,
        rclone_retry_interval=retry_interval,
        notify_chat_id=_env_int("NOTIFY_CHAT_ID"),
        notify_topic_id=_env_int("NOTIFY_TOPIC_ID"),
    )


def setup_logging(debug: bool) -> None:
    level_str = (_env_str("LOG_LEVEL") or "").strip().upper()
    if level_str:
        level = getattr(logging, level_str, logging.INFO)
    else:
        level = logging.DEBUG if debug else logging.INFO

    log_console = _env_bool("LOG_CONSOLE", True)
    log_file_enabled = _env_bool("LOG_FILE_ENABLED", True)
    log_file_path = Path(_env_str("LOG_FILE_PATH", "./logs/app.log") or "./logs/app.log")
    max_bytes = int(_env_int("LOG_FILE_MAX_BYTES", 10 * 1024 * 1024) or (10 * 1024 * 1024))
    backup_count = int(_env_int("LOG_FILE_BACKUP_COUNT", 5) or 5)

    handlers: List[logging.Handler] = []
    formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s")

    if log_console:
        sh = logging.StreamHandler()
        sh.setFormatter(formatter)
        handlers.append(sh)

    if log_file_enabled:
        try:
            log_file_path.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(
                filename=str(log_file_path),
                maxBytes=max(0, int(max_bytes)),
                backupCount=max(0, int(backup_count)),
                encoding="utf-8",
            )
            fh.setFormatter(formatter)
            handlers.append(fh)
        except Exception:
            # 文件日志失败不应阻断程序
            pass

    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in handlers:
        root.addHandler(h)

    _apply_third_party_log_levels()


def should_log_each_download_message() -> bool:
    return _env_bool("LOG_DOWNLOAD_EACH_MESSAGE", False)


def should_log_rclone_command() -> bool:
    return _env_bool("LOG_RCLONE_COMMAND", False)


def resolve_rclone_executable() -> str:
    for name in ("rclone.exe", "rclone"):
        candidate = Path(name)
        if candidate.is_file():
            return str(candidate.resolve())
    return "rclone"


def _apply_third_party_log_levels() -> None:
    level_str = (_env_str("LOG_TELETHON_LEVEL", "WARNING") or "WARNING").strip().upper()
    level = getattr(logging, level_str, logging.WARNING)
    logging.getLogger("telethon").setLevel(level)

    if _env_bool("LOG_TELETHON_TRANSLATE", True):
        dedup_seconds = float(_env_float("LOG_TELETHON_DEDUP_SECONDS", 5.0))

        class _TelethonNoiseFilter(logging.Filter):
            def filter(self, record: logging.LogRecord) -> bool:
                try:
                    name = str(record.name or "")
                    msg = record.getMessage()
                except Exception:
                    return True

                if name == "telethon.network.connection.connection" and "Server closed the connection" in msg:
                    now = time.monotonic()
                    key = "telethon_server_closed"
                    last = _TELETHON_DEDUP_LAST_TS.get(key, 0.0)
                    if dedup_seconds > 0 and (now - last) < dedup_seconds:
                        return False
                    _TELETHON_DEDUP_LAST_TS[key] = now
                    record.msg = f"连接被服务器关闭（网络/代理波动），客户端将尝试自动重连。原始信息：{msg}"
                    record.args = ()
                return True

        logging.getLogger("telethon").addFilter(_TelethonNoiseFilter())


def _download_timeout_seconds() -> float:
    return float(_env_float("TG_DOWNLOAD_TIMEOUT_SECONDS", 300.0))


def _download_retry_attempts() -> int:
    return int(_env_int("TG_DOWNLOAD_RETRY_ATTEMPTS", 2) or 2)


def _download_timeout_base_seconds() -> float:
    return float(_env_float("TG_DOWNLOAD_TIMEOUT_BASE_SECONDS", 30.0))


def _download_min_bytes_per_sec() -> int:
    return int(_env_int("TG_DOWNLOAD_MIN_BYTES_PER_SEC", 256 * 1024) or (256 * 1024))


def _download_stall_seconds() -> float:
    return float(_env_float("TG_DOWNLOAD_STALL_SECONDS", 180.0))


def _download_total_timeout_seconds() -> float:
    # 0 表示关闭“下载总时长硬超时”，仅依赖“无进度超时”来判断卡死。
    return float(_env_float("TG_DOWNLOAD_TOTAL_TIMEOUT_SECONDS", 0.0))


def _compute_download_timeout_seconds(expected_size: Optional[int]) -> float:
    hard = max(10.0, float(_download_timeout_seconds()))
    if expected_size is None or expected_size <= 0:
        return hard
    base = max(0.0, float(_download_timeout_base_seconds()))
    min_bps = max(1, int(_download_min_bytes_per_sec()))
    adaptive = base + (float(expected_size) / float(min_bps))
    return max(hard, adaptive)


class UnreadableMediaError(Exception):
    """已确认该消息不提供可下载的媒体。"""


_UNREADABLE_MEDIA = (UnreadableMediaError,) + tuple(
    getattr(errors, name) for name in ("MessageIdInvalidError", "MediaInvalidError", "DocumentInvalidError")
    if hasattr(errors, name)
)


async def _download_media_with_stall_guard(
    client: TelegramClient,
    message,
    *,
    file: str,
    total_timeout_s: float,
    stall_timeout_s: float,
) -> None:
    stall_timeout_s = max(10.0, float(stall_timeout_s))
    last_progress_ts = time.monotonic()

    def _progress_cb(current: int, total: Optional[int]) -> None:
        nonlocal last_progress_ts
        # 只要 Telethon 报告了任何进度，就认为连接是活的
        last_progress_ts = time.monotonic()

    async def _run() -> None:
        result = await client.download_media(message, file=file, progress_callback=_progress_cb)
        if result is None:
            raise UnreadableMediaError("该消息没有可下载的媒体")

    task = asyncio.create_task(_run())
    start_ts = time.monotonic()
    try:
        while True:
            if task.done():
                return await task
            now = time.monotonic()
            if float(total_timeout_s) > 0 and (now - start_ts) > float(total_timeout_s):
                task.cancel()
                raise TimeoutError("下载总超时")
            if (now - last_progress_ts) > float(stall_timeout_s):
                task.cancel()
                raise TimeoutError("下载无进度超时")
            await asyncio.sleep(1.0)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _group_retry_attempts() -> int:
    return int(_env_int("TG_GROUP_RETRY_ATTEMPTS", 2) or 2)


def _group_retry_delay_seconds() -> float:
    return float(_env_float("TG_GROUP_RETRY_DELAY_SECONDS", 2.0))


def _clone_retry_attempts() -> int:
    return int(_env_int("TG_CLONE_RETRY_ATTEMPTS", 3) or 3)


def _skip_existing_media() -> bool:
    return _env_bool("TG_SKIP_EXISTING_MEDIA", True)


def _atomic_replace_media() -> bool:
    return _env_bool("TG_ATOMIC_REPLACE_MEDIA", True)


def _verify_media_size() -> bool:
    return _env_bool("TG_VERIFY_MEDIA_SIZE", True)


def _size_mismatch_tolerance_bytes() -> int:
    return int(_env_int("TG_SIZE_MISMATCH_TOLERANCE_BYTES", 1024 * 1024) or (1024 * 1024))


def _guess_media_ext(message) -> str:
    try:
        # Photo 默认保存为 jpg；如果不指定扩展名，容易导致“同 msg_id 不同扩展”从而误判已下载/未下载。
        if getattr(message, "photo", None) is not None and getattr(message, "document", None) is None:
            return ".jpg"
        f = getattr(message, "file", None)
        ext = getattr(f, "ext", None) if f else None
        if ext:
            return str(ext)
        name = getattr(f, "name", None) if f else None
        if name:
            _, ext2 = os.path.splitext(str(name))
            if ext2:
                return str(ext2)
    except Exception:
        pass
    return ""


def _build_media_file_stem(message_id: int, prefix: str) -> str:
    prefix = str(prefix or "")
    return f"{prefix}{int(message_id)}" if prefix else str(int(message_id))


def _build_media_filename(message_id: int, ext: str, prefix: str) -> str:
    return f"{_build_media_file_stem(int(message_id), prefix)}{str(ext or '')}"


def _find_existing_media_file(
    local_dir: Path,
    message_id: int,
    ext: str,
    preferred_prefix: str,
) -> Optional[Path]:
    message_id = int(message_id)
    if message_id <= 0:
        return None
    ext = str(ext or "")
    preferred = local_dir / _build_media_filename(message_id, ext, preferred_prefix)
    if preferred.exists() and preferred.is_file() and int(preferred.stat().st_size) > 0:
        return preferred
    try:
        for p in local_dir.iterdir():
            if p.name.startswith(".") or p.suffix in {".tmp", ".part"} or (ext and p.suffix != ext):
                continue
            if re.search(rf"(?<!\d){message_id}$", p.stem) and p.is_file() and int(p.stat().st_size) > 0:
                return p
    except Exception:
        return None
    return None


def _media_files_by_id(local_dir: Path, prefix: str) -> Dict[int, Path]:
    by_id = {}
    if not local_dir.is_dir():
        return by_id
    for path in local_dir.iterdir():
        if path.name.startswith(".") or path.suffix in {".part", ".tmp"} or path.is_symlink():
            continue
        stem = path.stem[len(prefix):] if path.stem.startswith(prefix) else path.stem
        match = re.search(r"\d+$", stem)
        if not match or not path.is_file() or not path.stat().st_size:
            continue
        mid = int(match.group())
        if mid not in by_id or stem.isdigit():
            by_id[mid] = path
    return by_id


def _group_files(group: PreparedDownloadGroup) -> List[Path]:
    """相册独占目录，单条媒体只按完整消息 ID 匹配，排除未完成文件。"""
    by_id = _media_files_by_id(group.local_dir, group.media_file_prefix)
    ids = group.media_ids or (group.last_message_id,)
    if not all(mid in by_id for mid in ids):
        return []
    return [by_id[mid] for mid in ids]


def _expected_media_size_bytes(message) -> Optional[int]:
    try:
        f = getattr(message, "file", None)
        size = getattr(f, "size", None) if f else None
        if size is None:
            return None
        size_i = int(size)
        return size_i if size_i > 0 else None
    except Exception:
        return None


def _verify_downloaded_file_size(path: Path, expected: Optional[int], *, label: str) -> None:
    if expected is None or expected <= 0:
        return
    try:
        actual = int(path.stat().st_size)
    except Exception:
        return

    tol = max(0, int(_size_mismatch_tolerance_bytes()))
    if abs(actual - int(expected)) <= tol:
        return

    try:
        logger.warning("%s 文件大小不一致：expected=%s actual=%s，将删除并重试", label, str(expected), str(actual))
    except Exception:
        pass
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass
    raise ValueError(f"文件大小不一致 expected={expected} actual={actual}")


def _verify_group_files(prepared_group: PreparedDownloadGroup, source_id: int, messages: List) -> None:
    missing: List[int] = []
    size_mismatch: List[int] = []
    for m in messages:
        if not getattr(m, "media", None):
            continue
        mid = int(getattr(m, "id", 0) or 0)
        if mid <= 0:
            continue
        ext = _guess_media_ext(m)
        expected = _expected_media_size_bytes(m) if _verify_media_size() else None
        preferred = prepared_group.local_dir / _build_media_filename(mid, ext, prepared_group.media_file_prefix)
        try:
            path = preferred
            if not path.exists() or not path.is_file() or int(path.stat().st_size) <= 0:
                found = _find_existing_media_file(
                    prepared_group.local_dir,
                    mid,
                    ext,
                    prepared_group.media_file_prefix,
                )
                if not found:
                    missing.append(mid)
                    continue
                path = found
            if _verify_media_size():
                try:
                    _verify_downloaded_file_size(path, expected, label=f"source={source_id} msg_id={mid}")
                except ValueError:
                    # 文件大小不对，已被删除
                    size_mismatch.append(mid)
        except Exception:
            # 其他异常（如文件读取失败）也视为缺失
            missing.append(mid)

    errors = []
    if missing:
        errors.append(f"缺少 {len(missing)} 个文件：{missing[:10]}")
    if size_mismatch:
        errors.append(f"{len(size_mismatch)} 个文件大小不对：{size_mismatch[:10]}")

    if errors:
        raise ValueError(f"媒体组验证失败 - {'; '.join(errors)}")


async def ensure_connected(client: TelegramClient, label: str) -> bool:
    try:
        if not client.is_connected():
            logger.info("%s 准备重连…", label)
            await client.connect()
        if await client.is_user_authorized():
            logger.info("%s 已恢复连接", label)
            return True
    except Exception as e:
        logger.warning("%s 重连失败：%s", label, str(e))
        return False
    return False


async def _connection_watchdog(client: TelegramClient, name: str) -> None:
    if not _env_bool("TG_PING_ENABLED", True):
        return

    interval = float(_env_float("TG_PING_INTERVAL_SECONDS", 20.0))
    timeout = float(_env_float("TG_PING_TIMEOUT_SECONDS", 10.0))
    interval = max(5.0, float(interval))
    timeout = max(3.0, float(timeout))

    while True:
        await asyncio.sleep(interval)
        # 正在下载媒体时避免打断连接（切节点/网络抖动时容易误判并取消下载协程）
        if int(_ACTIVE_MEDIA_DOWNLOADS) > 0:
            continue
        try:
            await asyncio.wait_for(client(functions.updates.GetStateRequest()), timeout=timeout)
        except asyncio.CancelledError:
            return
        except Exception as e:
            # 切换代理节点时，现有连接可能“卡住但不退出”；这里主动断开让外层监督逻辑重连。
            logger.warning("%s 连接疑似卡死/超时，将触发重连：%s", name, str(e))
            try:
                await client.disconnect()
            except Exception:
                pass
            return


def sanitize_path_component(name: str) -> str:
    if not name:
        return "unknown"
    # Windows 不允许的字符：<>:"/\\|?*
    sanitized = re.sub(r"[<>:\"/\\|?*]", "_", name)
    sanitized = sanitized.strip().strip(".")
    if not sanitized:
        return "unknown"
    return sanitized


UNPARSED_DATE = "0000-00-00"


def extract_date_yyyy_mm_dd(text: str) -> Optional[str]:
    match = DATE_RE.search(text or "")
    if match:
        y = int(match.group("y1") or match.group("y2") or 0)
        m = int(match.group("m1") or match.group("m2") or 0)
        d = int(match.group("d1") or match.group("d2") or 0)
        if y > 0 and 1 <= m <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{m:02d}-{d:02d}"
    return None


def _message_send_date_yyyy_mm_dd(message) -> Optional[str]:
    try:
        dt = getattr(message, "date", None)
        if not dt:
            return None
        return str(dt.strftime("%Y-%m-%d"))
    except Exception:
        return None


def build_group_uid(chat_id: int, topic_root_message_id: Optional[int], grouped_id: Optional[int], message_id: int) -> str:
    topic_part = str(topic_root_message_id or 0)
    group_part = str(grouped_id or message_id)
    return f"{chat_id}:{topic_part}:{group_part}"


async def run_rclone_copy(args: List[str]) -> int:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        assert proc.stdout is not None
        async for line in proc.stdout:
            logger.info(line.decode(errors="ignore").rstrip())
        return await proc.wait()
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            drain = asyncio.create_task(proc.communicate())
            try:
                await asyncio.shield(drain)
            except asyncio.CancelledError:
                await drain
                raise


class MediaGroupCollector:
    def __init__(
        self,
        flush_seconds: float,
        on_group: Callable[[int, int, Optional[str], List], asyncio.Future],
    ) -> None:
        self._flush_seconds = max(0.5, float(flush_seconds))
        self._on_group = on_group
        self._pending: Dict[Tuple[int, int], List] = {}
        self._tasks: Dict[Tuple[int, int], asyncio.Task] = {}
        self._headers: Dict[Tuple[int, int], Optional[str]] = {}
        self._flush_by_key: Dict[Tuple[int, int], float] = {}
        self._running: Set[asyncio.Task] = set()

    async def stop(self) -> None:
        tasks = list(self._running)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._pending.clear()
        self._headers.clear()
        self._flush_by_key.clear()

    def add(
        self,
        source_id: int,
        group_key: int,
        message,
        header_text: Optional[str] = None,
        flush_seconds: Optional[float] = None,
    ) -> None:
        key = (int(source_id), int(group_key))
        self._pending.setdefault(key, []).append(message)
        if key not in self._headers:
            self._headers[key] = header_text
        if flush_seconds is not None:
            self._flush_by_key[key] = max(0.5, float(flush_seconds))

        existing = self._tasks.get(key)
        if existing and not existing.done():
            existing.cancel()

        delay = float(self._flush_by_key.get(key, self._flush_seconds))
        self._tasks[key] = asyncio.create_task(self._flush_later(key, delay))
        self._running.add(self._tasks[key])
        self._tasks[key].add_done_callback(self._running.discard)

    async def _flush_later(self, key: Tuple[int, int], delay: float) -> None:
        try:
            await asyncio.sleep(float(delay))
        except asyncio.CancelledError:
            return

        messages = self._pending.pop(key, [])
        self._tasks.pop(key, None)
        header_text = self._headers.pop(key, None)
        self._flush_by_key.pop(key, None)
        if not messages:
            return

        messages.sort(key=lambda m: m.id)
        source_id, group_key = key
        await self._on_group(source_id, group_key, header_text, messages)


class RcloneDrive:
    """共用网盘访问锁和告警状态，切换 Telegram 账号时继续检查网盘。"""

    def __init__(self, cfg: AppConfig) -> None:
        self._cfg = cfg
        self.notifier = UploadNotifier(cfg.notify_chat_id, cfg.notify_topic_id)
        self._lock = asyncio.Lock()
        self._reported: Set[str] = set()

    async def _report_access_error(self, exc: DriveAccessError) -> None:
        if exc.title in self._reported:
            return
        advice = (
            "请检查 rclone 授权，必要时重新登录网盘账号。"
            if isinstance(exc, DriveAuthError)
            else "请检查网络连接和网盘服务，机器人会继续自动重试。"
        )
        text = format_drive_failure(exc.title, self._cfg.rclone_remote, str(exc), advice)
        if await self.notifier.send(text, parse_mode="HTML"):
            self._reported.add(exc.title)

    async def copy(self, local_dir: Path, remote_dir: str, files: Optional[List[Path]] = None) -> None:
        async with self._lock:
            try:
                await copy_and_check(
                    resolve_rclone_executable(), local_dir, remote_dir, self._cfg.rclone_extra_args,
                    files, log_command=should_log_rclone_command(),
                )
            except DriveAccessError as exc:
                await self._report_access_error(exc)
                # 继续交给上传者保存失败记录，并发送这次文件上传的提醒。
                raise
            self._reported.clear()

    async def watch(self) -> None:
        remote = self._cfg.rclone_remote
        if not self._cfg.rclone_enabled or not remote or not self.notifier.configured:
            return
        while True:
            try:
                # 与上传串行，避免两个 rclone 进程同时刷新同一份授权。
                async with self._lock:
                    try:
                        await check_drive_access(resolve_rclone_executable(), remote)
                    except DriveAccessError as exc:
                        logger.warning("网盘访问检查失败：%s", exc)
                        await self._report_access_error(exc)
                    else:
                        self._reported.clear()
            except Exception:
                logger.exception("网盘检查异常，将在下一轮重试")
            await asyncio.sleep(15 * 60)


class RcloneUploader:
    def __init__(self, cfg: AppConfig, db: Database, drive: Optional[RcloneDrive] = None) -> None:
        self._cfg = cfg
        self._db = db
        self.drive = drive or RcloneDrive(cfg)
        self._queue: asyncio.Queue[Tuple[int, PreparedDownloadGroup, asyncio.Future[bool]]] = asyncio.Queue()
        self._busy: Dict[Tuple[int, str], asyncio.Event] = {}
        self._reported: Dict[Tuple[int, str], str] = {}
        self._worker: Optional[asyncio.Task] = None
        self._stopped = False

    @property
    def stopping(self) -> bool:
        return self._stopped

    @stopping.setter
    def stopping(self, value: bool) -> None:
        self._stopped = bool(value)

    def is_busy(self, source_id: int, group_uid: str) -> bool:
        return (source_id, group_uid) in self._busy

    async def acquire_group(self, source_id: int, group_uid: str) -> None:
        # 同一相册可能分批到达。前一批完成上传和清理后，下一批才能写入目录。
        key = (source_id, group_uid)
        while key in self._busy:
            await self._busy[key].wait()
        self._busy[key] = asyncio.Event()

    def release_group(self, source_id: int, group_uid: str) -> None:
        event = self._busy.pop((source_id, group_uid), None)
        if event is not None:
            event.set()

    def start(self) -> None:
        self._stopped = False
        self._ensure_worker_running(reason="start")

    def _ensure_worker_running(self, *, reason: str) -> None:
        if not self._cfg.rclone_enabled:
            return
        if self._worker is not None and (not self._worker.done()):
            return

        if self._worker is not None and self._worker.done():
            err: Optional[BaseException] = None
            try:
                err = self._worker.exception()
            except asyncio.CancelledError:
                err = asyncio.CancelledError()
            except Exception:
                err = None
            if err is None:
                logger.warning("rclone worker 已退出，将自动重启（原因=%s）", str(reason))
            else:
                logger.error("rclone worker 异常退出，将自动重启（原因=%s err=%s）", str(reason), str(err))

        self._worker = asyncio.create_task(self._run())
        self._worker.add_done_callback(self._on_worker_done)

    def _on_worker_done(self, t: asyncio.Task) -> None:
        try:
            if t.cancelled():
                logger.warning("rclone worker 已取消退出")
                return
            exc = t.exception()
            if exc is None:
                logger.warning("rclone worker 已退出（无异常）")
            else:
                logger.error("rclone worker 已退出（异常）：%s", str(exc), exc_info=True)
        except Exception:
            logger.error("rclone worker 退出状态获取失败", exc_info=True)

    async def stop(self) -> None:
        self._stopped = True
        if self._worker:
            self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass
        self._worker = None
        while not self._queue.empty():
            source_id, group, future = self._queue.get_nowait()
            future.cancel()
            self.release_group(source_id, group.group_uid)
            self._queue.task_done()

    def enqueue(self, source_id: int, group: PreparedDownloadGroup) -> asyncio.Future[bool]:
        future = asyncio.get_running_loop().create_future()
        if self._stopped:
            # 账号切换期间完成的下载留待新实例补传，避免旧实例重新启动上传进程。
            self.release_group(source_id, group.group_uid)
            future.set_result(False)
            return future
        self._ensure_worker_running(reason="enqueue")
        self._queue.put_nowait((source_id, group, future))
        return future

    async def report_failure(self, source_id: int, group: PreparedDownloadGroup, reason: str) -> None:
        key = (source_id, group.group_uid)
        if self._reported.get(key) == reason:
            return
        source = self._db.get_download_source(source_id)
        title = (source or {}).get("display_title") or f"来源 {source_id}"
        text = format_upload_failure(
            title, group.date_str, group.seq, group.last_message_id, reason,
            [path.name for path in _group_files(group)],
        )
        if await self.drive.notifier.send(text, parse_mode="HTML"):
            self._reported[key] = reason

    async def _run(self) -> None:
        while True:
            source_id, group, future = await self._queue.get()
            ok = False
            try:
                try:
                    files = _group_files(group)
                    logger.info("开始上传：%s -> %s", group.local_dir, group.remote_dir)
                    await self.drive.copy(group.local_dir, group.remote_dir or "", files)
                except Exception as exc:
                    reason = str(exc) if isinstance(exc, UploadError) else f"上传异常（{type(exc).__name__}）"
                    logger.error("上传失败：%s %s", group.remote_dir, reason, exc_info=True)
                    self._db.mark_download_group_uploaded(
                        source_id, group.group_uid, uploaded=False, remote_dir=group.remote_dir,
                        local_deleted=False, error_message=reason,
                    )
                    await self.report_failure(source_id, group, reason)
                    continue

                # 先记录校验成功。清理出错不能把已经上传的组改回下载失败。
                ok = self._db.mark_download_group_uploaded(
                    source_id, group.group_uid, uploaded=True, remote_dir=group.remote_dir, local_deleted=False,
                )
                if not ok:
                    logger.warning("上传记录已失效，保留本地文件：%s", group.group_uid)
                    continue
                self._reported.pop((source_id, group.group_uid), None)
                logger.info("上传完成: %s（已核对 %s 个文件）", group.remote_dir, len(files))
                if self._cfg.rclone_delete_local_after_upload:
                    await self._remove_uploaded_files(group, files)
                    self._db.mark_download_group_uploaded(
                        source_id, group.group_uid, uploaded=True, remote_dir=group.remote_dir, local_deleted=True,
                    )
                if self._cfg.rclone_cleanup_db_after_upload:
                    self._db.delete_download_group(source_id, group.group_uid)
            except asyncio.CancelledError:
                future.cancel()
                raise
            except Exception:
                logger.exception("上传状态写入或清理失败：%s", group.group_uid)
            finally:
                if not future.done():
                    future.set_result(ok)
                self.release_group(source_id, group.group_uid)
                self._queue.task_done()

    @staticmethod
    async def _remove_uploaded_files(group: PreparedDownloadGroup, files: List[Path]) -> None:
        # 只删通过远端核对的清单，保留后来写入的文件及下载中的临时文件。
        for attempt in range(6):
            try:
                for path in files:
                    path.unlink(missing_ok=True)
                if group.group_folder and not any(group.local_dir.iterdir()):
                    group.local_dir.rmdir()
                return
            except PermissionError:
                if attempt == 5:
                    raise
                await asyncio.sleep(2 ** attempt)


async def ensure_user_client(cfg: AppConfig) -> TelegramClient:
    proxy = build_proxy()
    client = TelegramClient("sessions/user_session", cfg.api_id, cfg.api_hash, proxy=proxy)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("未检测到用户会话，请先运行: python setup_user_session.py")
    return client


def _pick_text_for_date(messages: List) -> str:
    for m in messages:
        txt = getattr(m, "message", None) or getattr(m, "text", None) or ""
        if txt:
            return str(txt)
    return ""


async def download_media_group(
    client: TelegramClient,
    cfg: AppConfig,
    db: Database,
    source_row: dict,
    messages: List,
    uploader: RcloneUploader,
    download_semaphore: Optional[asyncio.Semaphore] = None,
    group_semaphore: Optional[asyncio.Semaphore] = None,
    header_text: Optional[str] = None,
    prepared: Optional[PreparedDownloadGroup] = None,
) -> Tuple[bool, int, Optional[asyncio.Future[bool]]]:
    if not messages:
        return False, 0, None

    if not any(getattr(m, "media", None) for m in messages):
        return False, 0, None

    source_id = int(source_row["id"])
    group_uid = build_group_uid(
        source_row["chat_id"],
        source_row.get("topic_id") or source_row.get("topic_root_message_id"),
        getattr(messages[0], "grouped_id", None),
        messages[0].id,
    )
    await uploader.acquire_group(source_id, group_uid)
    group_semaphore_acquired = False
    upload_fut: Optional[asyncio.Future[bool]] = None
    prepared_group: Optional[PreparedDownloadGroup] = prepared
    min_id = 0
    try:
        if group_semaphore is not None:
            await group_semaphore.acquire()
            group_semaphore_acquired = True
        if prepared_group is None:
            prepared_group = _prepare_download_group(cfg, db, source_row, messages, header_text=header_text)
        if not prepared_group:
            return False, 0, None

        source_title = str(source_row.get("display_title") or source_row.get("title") or source_row.get("chat_id") or "")
        message_ids = [int(getattr(m, "id", 0) or 0) for m in messages]
        message_ids = [mid for mid in message_ids if mid > 0]
        min_id = min(message_ids) if message_ids else 0
        max_id = max(message_ids) if message_ids else 0

        group_attempts = max(1, int(_group_retry_attempts()))
        group_delay = max(0.0, float(_group_retry_delay_seconds()))
        for group_attempt in range(1, group_attempts + 1):
            logger.info(
                "开始下载媒体组：%s ID:%s-%s 目录：%s（资源数量=%s 重试=%s/%s）",
                source_title,
                str(min_id),
                str(max_id),
                str(prepared_group.local_dir),
                str(len(messages)),
                str(group_attempt),
                str(group_attempts),
            )

            prepared_group.local_dir.mkdir(parents=True, exist_ok=True)

            sem = download_semaphore or asyncio.Semaphore(cfg.max_download_concurrency)

            async def _download_one(msg) -> None:
                if not getattr(msg, "media", None):
                    return
                await sem.acquire()
                try:
                    msg_id = int(getattr(msg, "id", 0) or 0)
                    if should_log_each_download_message():
                        logger.info(
                            "下载单条媒体: source=%s group_uid=%s msg_id=%s",
                            str(source_row.get("id")),
                            prepared_group.group_uid,
                            str(msg_id),
                        )
                    msg_id_prefix = str(msg_id if msg_id > 0 else "unknown")

                    ext = _guess_media_ext(msg)
                    expected_size = _expected_media_size_bytes(msg)
                    if msg_id > 0:
                        target_stem = _build_media_file_stem(msg_id, prepared_group.media_file_prefix)
                    else:
                        prefix = str(prepared_group.media_file_prefix or "")
                        target_stem = f"{prefix}{msg_id_prefix}" if prefix else msg_id_prefix
                    final_path = prepared_group.local_dir / f"{target_stem}{ext}"

                    # 幂等：同一条消息的目标文件已存在则跳过（避免 Telethon 自动产生 (1)(2)...）
                    if msg_id > 0 and _skip_existing_media():
                        try:
                            existing_path = _find_existing_media_file(
                                prepared_group.local_dir,
                                msg_id,
                                ext,
                                prepared_group.media_file_prefix,
                            )
                            if existing_path and existing_path.exists() and existing_path.is_file() and existing_path.stat().st_size > 0:
                                if _verify_media_size():
                                    try:
                                        _verify_downloaded_file_size(
                                            existing_path,
                                            expected_size,
                                            label=f"source={source_row.get('id')} msg_id={msg_id_prefix}",
                                        )
                                        if should_log_each_download_message():
                                            logger.info(f"跳过已存在的文件: {existing_path} (大小验证通过)")
                                        return  # 仅在验证通过后才跳过
                                    except ValueError:
                                        # 大小不对，文件已被删除，继续重新下载
                                        logger.info(f"文件大小验证失败，将重新下载: {existing_path}")
                                        pass
                                else:
                                    if should_log_each_download_message():
                                        logger.info(f"跳过已存在的文件: {existing_path} (未启用大小验证)")
                                    return  # 不验证大小时，直接跳过
                        except Exception:
                            pass  # 其他异常（如文件损坏）也重新下载

                    # 估算一个“足够长”的超时用于日志展示；实际是否启用总时长硬超时由 TG_DOWNLOAD_TOTAL_TIMEOUT_SECONDS 控制
                    timeout_s = float(_compute_download_timeout_seconds(expected_size))
                    total_timeout_s = float(_download_total_timeout_seconds())
                    if total_timeout_s > 0:
                        total_timeout_s = max(10.0, min(float(total_timeout_s), float(timeout_s)))
                    attempts = max(1, int(_download_retry_attempts()))
                    last_err: Optional[Exception] = None
                    download_msg = msg
                    for attempt in range(1, attempts + 1):
                        try:
                            global _ACTIVE_MEDIA_DOWNLOADS
                            if _atomic_replace_media() and msg_id > 0:
                                # 用固定临时文件名，避免重试/并发导致同一 msg_id 产生一堆 .tmp_* 残留文件
                                tmp_path = prepared_group.local_dir / f".tmp_{msg_id_prefix}{ext}"
                                try:
                                    for p in prepared_group.local_dir.glob(f".tmp_{msg_id_prefix}_*{ext}"):
                                        if p.is_file():
                                            p.unlink(missing_ok=True)
                                except Exception:
                                    pass
                                try:
                                    _ACTIVE_MEDIA_DOWNLOADS += 1
                                    try:
                                        await _download_media_with_stall_guard(
                                            client,
                                            download_msg,
                                            file=str(tmp_path),
                                            total_timeout_s=total_timeout_s,
                                            stall_timeout_s=_download_stall_seconds(),
                                        )
                                    finally:
                                        _ACTIVE_MEDIA_DOWNLOADS = max(0, int(_ACTIVE_MEDIA_DOWNLOADS) - 1)
                                    try:
                                        os.replace(str(tmp_path), str(final_path))
                                    finally:
                                        if tmp_path.exists():
                                            tmp_path.unlink(missing_ok=True)

                                    if _verify_media_size():
                                        _verify_downloaded_file_size(
                                            final_path,
                                            expected_size,
                                            label=f"source={source_row.get('id')} msg_id={msg_id_prefix}",
                                        )

                                    # 清理 Telethon 可能生成的重复文件（如 "9225 (1).mp4"）
                                    try:
                                        for p in prepared_group.local_dir.glob(f"{target_stem} (*).*"):
                                            if p.is_file():
                                                p.unlink(missing_ok=True)
                                    except Exception:
                                        pass
                                finally:
                                    try:
                                        if tmp_path.exists():
                                            tmp_path.unlink(missing_ok=True)
                                    except Exception:
                                        pass
                            else:
                                target = prepared_group.local_dir / target_stem
                                _ACTIVE_MEDIA_DOWNLOADS += 1
                                try:
                                    await _download_media_with_stall_guard(
                                        client,
                                        download_msg,
                                        file=str(target),
                                        total_timeout_s=total_timeout_s,
                                        stall_timeout_s=_download_stall_seconds(),
                                    )
                                finally:
                                    _ACTIVE_MEDIA_DOWNLOADS = max(0, int(_ACTIVE_MEDIA_DOWNLOADS) - 1)
                                if _verify_media_size() and final_path.exists():
                                    _verify_downloaded_file_size(
                                        final_path,
                                        expected_size,
                                        label=f"source={source_row.get('id')} msg_id={msg_id_prefix}",
                                    )
                            last_err = None
                            break
                        except errors.FileReferenceExpiredError as e:
                            last_err = e
                            logger.warning(
                                "文件引用过期，将刷新消息后重试: source=%s group_uid=%s msg_id=%s (%s/%s)",
                                str(source_row.get("id")),
                                prepared_group.group_uid,
                                str(msg_id),
                                str(attempt),
                                str(attempts),
                            )
                            try:
                                refreshed = await client.get_messages(download_msg.peer_id, ids=download_msg.id)
                                if refreshed:
                                    download_msg = refreshed
                                    continue
                            except Exception as fetch_exc:
                                last_err = fetch_exc
                            break
                        except asyncio.TimeoutError as e:
                            last_err = e
                            logger.warning(
                                "下载超时（%ss），将重试: source=%s group_uid=%s msg_id=%s expected=%s (%s/%s) reason=%s",
                                int(timeout_s),
                                str(source_row.get("id")),
                                prepared_group.group_uid,
                                str(msg_id),
                                str(expected_size or 0),
                                str(attempt),
                                str(attempts),
                                str(e) or e.__class__.__name__,
                            )
                        except ConnectionError as e:
                            last_err = e
                            logger.warning(
                                "连接错误，将重试: source=%s group_uid=%s msg_id=%s (%s/%s) error=%s",
                                str(source_row.get("id")),
                                prepared_group.group_uid,
                                str(msg_id),
                                str(attempt),
                                str(attempts),
                                str(e),
                            )
                            # 允许单文件重试，不直接 break
                        except Exception as e:
                            last_err = e
                            logger.error(
                                "下载异常，将重试一次: source=%s group_uid=%s msg_id=%s (%s/%s) error=%s",
                                str(source_row.get("id")),
                                prepared_group.group_uid,
                                str(msg_id),
                                str(attempt),
                                str(attempts),
                                str(e),
                            )
                            # 允许重试一次，避免偶发性错误

                    if last_err is not None:
                        raise last_err
                finally:
                    sem.release()

            tasks = [asyncio.create_task(_download_one(msg)) for msg in messages]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            if uploader.stopping or any(isinstance(result, asyncio.CancelledError) for result in results):
                raise asyncio.CancelledError()
            failures = [result for result in results if isinstance(result, Exception)]
            first_err = next((error for error in failures if not isinstance(error, _UNREADABLE_MEDIA)),
                             failures[0] if failures else None)
            if first_err is None:
                # 额外校验：相册可能部分成功部分失败；确保本组每条媒体都已落盘
                try:
                    _verify_group_files(prepared_group, int(source_row.get("id") or 0), messages)
                    break  # 验证通过，退出重试循环
                except ValueError as e:
                    # 验证失败，转换为可重试错误
                    first_err = e
                    logger.warning(f"媒体组验证失败，将重试: {e}")

            # 只对"断线/超时/验证失败"做组级重试；其他错误直接失败
            retryable = isinstance(first_err, (asyncio.TimeoutError, TimeoutError, ConnectionError, ValueError))
            if not retryable or group_attempt >= group_attempts:
                raise first_err

            err_text = str(first_err) or repr(first_err) or first_err.__class__.__name__
            logger.warning(
                "媒体组下载异常，将断开并重连后重试：%s（重试=%s/%s）",
                err_text,
                str(group_attempt),
                str(group_attempts),
            )
            try:
                await client.disconnect()
            except Exception:
                pass
            if group_delay > 0:
                await asyncio.sleep(group_delay)
            if uploader.stopping:
                raise asyncio.CancelledError()
            if not await ensure_connected(client, "Downloader"):
                logger.warning("Downloader 重连未成功，将继续下一次重试")

        db.add_download_group(
            source_id=source_row["id"],
            group_uid=prepared_group.group_uid,
            date=prepared_group.date_str,
            seq=prepared_group.seq,
            last_message_id=prepared_group.last_message_id,
            local_dir=str(prepared_group.local_dir),
            remote_dir=prepared_group.remote_dir,
            status="downloaded",
        )

        # 用本组的消息范围展示，更符合“下载了哪些”的直觉
        msg_ids = [int(getattr(m, "id", 0) or 0) for m in messages]
        msg_ids = [mid for mid in msg_ids if mid > 0]
        min_id = min(msg_ids) if msg_ids else 0
        max_id = max(msg_ids) if msg_ids else 0
        logger.info(
            "下载完成：资源数量=%s date=%s ID=%s-%s",
            str(len(messages)),
            str(prepared_group.date_str),
            str(min_id),
            str(max_id),
        )

        if cfg.rclone_enabled and prepared_group.remote_dir:
            upload_fut = uploader.enqueue(source_id, prepared_group)
        elif cfg.rclone_enabled and (not prepared_group.remote_dir):
            logger.warning(
                "rclone 已启用但 remote_dir 为空，跳过上传: source=%s group_uid=%s local=%s",
                str(source_row.get("id")),
                str(prepared_group.group_uid),
                str(prepared_group.local_dir),
            )
        return True, int(min_id or 0), upload_fut

    except FloodWaitError as e:
        if prepared_group:
            db.add_download_group(
                source_id=source_row["id"],
                group_uid=prepared_group.group_uid,
                date=prepared_group.date_str,
                seq=prepared_group.seq,
                last_message_id=prepared_group.last_message_id,
                local_dir=str(prepared_group.local_dir),
                remote_dir=prepared_group.remote_dir,
                status="failed",
                error_message=f"FloodWait: {e}",
            )
        logger.warning(f"触发 FloodWait，等待 {e.seconds}s")
        await asyncio.sleep(int(e.seconds))
        return False, int(min_id or 0), None
    except Exception as e:
        if prepared_group:
            db.add_download_group(
                source_id=source_row["id"],
                group_uid=prepared_group.group_uid,
                date=prepared_group.date_str,
                seq=prepared_group.seq,
                last_message_id=prepared_group.last_message_id,
                local_dir=str(prepared_group.local_dir),
                remote_dir=prepared_group.remote_dir,
                status="failed",
                error_message=str(e),
            )
        logger.error(f"下载失败: {e}", exc_info=True)
        if isinstance(e, _UNREADABLE_MEDIA) and not uploader.stopping:
            group_key = int(getattr(messages[0], "grouped_id", None) or messages[0].id)
            db.isolate_clone_group(source_row["id"], group_key, [int(message.id) for message in messages], header_text)
            raise UnreadableMediaError(f"媒体组 {group_key} 已隔离") from e
        return False, int(min_id or 0), None
    finally:
        if group_semaphore_acquired:
            try:
                group_semaphore.release()
            except Exception:
                pass
        if upload_fut is None:
            uploader.release_group(source_id, group_uid)


def _prepare_download_group(
    cfg: AppConfig,
    db: Database,
    source_row: dict,
    messages: List,
    header_text: Optional[str] = None,
) -> Optional[PreparedDownloadGroup]:
    if not messages:
        return None
    if not any(getattr(m, "media", None) for m in messages):
        return None

    chat_id = int(source_row["chat_id"])
    topic_root_message_id = source_row.get("topic_id") or source_row.get("topic_root_message_id")
    grouped_id = getattr(messages[0], "grouped_id", None)
    is_album = grouped_id is not None

    folder_id = int(min(int(m.id) for m in messages))
    preferred_folder = (
        f"{cfg.media_folder_prefix}{folder_id}" if str(cfg.media_folder_prefix or "") else str(folder_id)
    )

    group_uid = build_group_uid(chat_id, topic_root_message_id, grouped_id, messages[0].id)
    media_ids = {int(m.id) for m in messages if getattr(m, "media", None)}
    existing = db.get_download_group(int(source_row["id"]), str(group_uid))
    if existing:
        # 不再根据数据库状态跳过，完全依赖文件级别检查
        # 但复用已有的 seq/目录/日期，避免编号跳号和目录重复
        date_str = str(existing.get("date") or "")
        seq = int(existing.get("seq") or 0)
        local_dir_raw = existing.get("local_dir")
        local_dir = Path(str(local_dir_raw)) if local_dir_raw else None

        text_for_date = header_text or _pick_text_for_date(messages)
        extracted_date = extract_date_yyyy_mm_dd(text_for_date)
        if extracted_date and extracted_date != date_str and not existing.get("remote_dir"):
            date_str = extracted_date
            seq = 0
            local_dir = None

        if not date_str:
            fallback_date = _message_send_date_yyyy_mm_dd(messages[0])
            if fallback_date:
                date_str = fallback_date
            else:
                logger.warning(
                    "未从标题/文本提取到日期，将使用占位日期=%s（source_id=%s group_uid=%s msg_id=%s）",
                    UNPARSED_DATE,
                    str(source_row.get("id")),
                    str(group_uid),
                    str(getattr(messages[0], "id", "")),
                )
                date_str = UNPARSED_DATE

        if seq <= 0 or local_dir is None:
            seq = folder_id

        source_title = sanitize_path_component(source_row.get("display_title") or f"chat_{abs(chat_id)}")
        base_dir = cfg.download_root_dir / source_title / date_str
        if local_dir is not None:
            group_folder = "" if local_dir.name == date_str else local_dir.name
        else:
            group_folder = preferred_folder if is_album else ""
        if local_dir is None:
            local_dir = base_dir / group_folder if group_folder else base_dir

        if group_folder and existing["status"] != "uploaded":
            # 晚到的相册消息须覆盖之前未确认的范围，缺文件时交给补传任务找回。
            previous_last = int(existing["last_message_id"])
            if 0 < seq <= previous_last < seq + 10:
                media_ids.update(range(seq, previous_last + 1))
            seq = min(seq, folder_id)

        remote_dir = existing.get("remote_dir")
        # 兼容旧数据：remote_dir 若缺少 `<name>:` 前缀则视为无效，重新按当前配置生成
        if cfg.rclone_enabled and remote_dir and (not is_valid_rclone_remote_path(str(remote_dir))):
            remote_dir = None
        if cfg.rclone_enabled and not remote_dir:
            remote_base = cfg.rclone_remote_base_dir.strip("/\\") if cfg.rclone_remote_base_dir else ""
            remote_rel = "/".join(part for part in [remote_base, source_title, date_str, group_folder] if part)
            remote_dir = f"{cfg.rclone_remote}{remote_rel}"

        last_message_id = max(int(existing["last_message_id"]), max(int(m.id) for m in messages))
        # 如果我们上面修正过 date/seq/local_dir，则把元数据先写回，避免下次重试仍走旧日期
        try:
            if str(existing.get("date") or "") != str(date_str) or int(existing.get("seq") or 0) != int(seq):
                db.add_download_group(
                    source_id=source_row["id"],
                    group_uid=str(group_uid),
                    date=str(date_str),
                    seq=int(seq),
                    last_message_id=int(last_message_id),
                    local_dir=str(local_dir),
                    remote_dir=str(remote_dir) if remote_dir else None,
                    status="failed",
                    error_message=str(existing.get("error_message") or "").strip() or None,
                )
        except Exception:
            pass
        return PreparedDownloadGroup(
            group_uid=str(group_uid),
            date_str=str(date_str),
            seq=int(seq),
            group_folder=str(group_folder),
            local_dir=local_dir,
            remote_dir=str(remote_dir) if remote_dir else None,
            last_message_id=int(last_message_id),
            media_file_prefix=str(cfg.media_file_prefix or ""),
            media_ids=tuple(sorted(media_ids)),
        )

    text_for_date = header_text or _pick_text_for_date(messages)
    extracted_date = extract_date_yyyy_mm_dd(text_for_date)
    if not extracted_date:
        fallback_date = _message_send_date_yyyy_mm_dd(messages[0])
        if fallback_date:
            date_str = fallback_date
        else:
            logger.warning(
                "未从标题/文本提取到日期，将使用占位日期=%s（source_id=%s group_uid=%s msg_id=%s）",
                UNPARSED_DATE,
                str(source_row.get("id")),
                str(group_uid),
                str(getattr(messages[0], "id", "")),
            )
            date_str = UNPARSED_DATE
    else:
        date_str = extracted_date

    seq = folder_id
    group_folder = preferred_folder if is_album else ""

    source_title = sanitize_path_component(source_row.get("display_title") or f"chat_{abs(chat_id)}")
    base_dir = cfg.download_root_dir / source_title / date_str
    local_dir = base_dir / group_folder if group_folder else base_dir

    remote_dir = None
    if cfg.rclone_enabled:
        # cfg.rclone_remote 在 load_config 中已规范化为 `<name>:`
        remote_base = cfg.rclone_remote_base_dir.strip("/\\") if cfg.rclone_remote_base_dir else ""
        remote_rel = "/".join(part for part in [remote_base, source_title, date_str, group_folder] if part)
        remote_dir = f"{cfg.rclone_remote}{remote_rel}"

    last_message_id = max(int(m.id) for m in messages)

    return PreparedDownloadGroup(
        group_uid=str(group_uid),
        date_str=str(date_str),
        seq=int(seq),
        group_folder=str(group_folder),
        local_dir=local_dir,
        remote_dir=remote_dir,
        last_message_id=int(last_message_id),
        media_file_prefix=str(cfg.media_file_prefix or ""),
        media_ids=tuple(sorted(media_ids)),
    )


def _message_in_topic(message, topic_root_message_id: int) -> bool:
    topic_root_message_id = int(topic_root_message_id or 0)
    if topic_root_message_id <= 0:
        return False

    # 某些客户端/消息类型（尤其是相册 grouped_id）在 forum 话题内可能没有 reply_to header；
    # 这里做多路径提取，尽量稳定识别“属于哪个话题(thread/top msg id)”。
    top_id: Optional[int] = None
    reply_id: Optional[int] = None

    header = getattr(message, "reply_to", None)
    if header is not None:
        top_id = getattr(header, "reply_to_top_id", None)
        if top_id is None:
            top_id = getattr(header, "top_msg_id", None)
        reply_id = getattr(header, "reply_to_msg_id", None)

    if top_id is None:
        top_id = getattr(message, "reply_to_top_id", None)
    if top_id is None:
        top_id = getattr(message, "top_msg_id", None)
    if reply_id is None:
        reply_id = getattr(message, "reply_to_msg_id", None)

    # 话题根消息本身可能没有 reply_to，但它的 message.id 就是 thread/top id
    msg_id = int(getattr(message, "id", 0) or 0)

    return int(top_id or reply_id or msg_id or 0) == topic_root_message_id


class DownloaderRuntime:
    """
    下载器运行时：
    - 动态读取数据库中启用的来源（is_active=1）
    - 监听所有新消息，按来源过滤，仅下载媒体
    - 提供按来源“克隆（历史回填）→ 自动开启监听”的能力
    """

    def __init__(
        self,
        user_client: TelegramClient,
        cfg: AppConfig,
        db: Database,
        drive: Optional[RcloneDrive] = None,
    ) -> None:
        self._client = user_client
        self._cfg = cfg
        self._db = db
        self._uploader = RcloneUploader(cfg, db, drive)
        self._recovery_task: Optional[asyncio.Task] = None
        self._download_semaphore = asyncio.Semaphore(int(cfg.max_download_concurrency))
        self._group_semaphore = asyncio.Semaphore(int(cfg.max_group_concurrency))

        self._collector = MediaGroupCollector(
            flush_seconds=cfg.media_group_flush_seconds,
            on_group=self._on_media_group,
        )

        self._sources_cache_ts = 0.0
        self._sources_cache_ttl = float(_env_float("SOURCES_CACHE_TTL_SECONDS", 5.0))
        self._sources_by_chat: Dict[int, List[dict]] = {}

        self._clone_tasks: Dict[int, asyncio.Task] = {}
        self._clone_progress: Dict[int, dict] = {}
        self._clone_ui_callbacks: Dict[int, Callable] = {}  # UI更新回调
        self._last_header_text: Dict[int, str] = {}
        self._handler_installed = False
        self._background: Set[asyncio.Task] = set()
        self._stop_task: Optional[asyncio.Task] = None
        self._notified_login_messages: deque[int] = deque(maxlen=200)

    def start(self) -> None:
        if self._stop_task and not self._stop_task.done():
            raise RuntimeError("下载运行时正在停止")
        self._stop_task = None
        self._uploader.start()
        if self._cfg.rclone_enabled and self._cfg.rclone_retry_interval and not self._recovery_task:
            self._recovery_task = asyncio.create_task(self._retry_uploads())
        if not self._handler_installed:
            self._client.add_event_handler(self._on_new_message, events.NewMessage)
            self._handler_installed = True

    @property
    def accepting(self) -> bool:
        return self._handler_installed and self._stop_task is None

    def spawn(self, operation, *args) -> asyncio.Task:
        if not self.accepting:
            raise RuntimeError("运行时已停止，请稍后重新操作")
        task = asyncio.create_task(operation(*args))
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    def begin_stop(self) -> None:
        if self._stop_task is None:
            self._uploader.stopping = True
            self._stop_task = asyncio.create_task(self._stop_all())

    async def stop(self) -> None:
        self.begin_stop()
        try:
            await asyncio.shield(self._stop_task)
        except asyncio.CancelledError:
            await self._stop_task
            raise

    async def _stop_all(self) -> None:
        if self._handler_installed:
            try:
                self._client.remove_event_handler(self._on_new_message, events.NewMessage)
            except Exception:
                pass
            self._handler_installed = False
        tasks = list(self._clone_tasks.values()) + list(self._background)
        if self._recovery_task is not None:
            tasks.append(self._recovery_task)
            self._recovery_task = None
        for task in tasks:
            if not task.done():
                task.cancel()
        await self._collector.stop()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._clone_tasks.clear()
        await self._uploader.stop()

    async def upload_source(self, source_id: int, local_dir: Path, remote_dir: str) -> None:
        try:
            await self._uploader.drive.copy(local_dir, remote_dir)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, UploadError) else f"上传异常（{type(exc).__name__}）"
            logger.exception("手动上传失败：来源=%s", source_id)
            await self._uploader.drive.notifier.send(
                format_manual_upload_failure(source_id, reason), parse_mode="HTML",
            )
            raise UploadError(reason) from exc

    async def _retry_uploads(self) -> None:
        while True:
            try:
                await self.retry_pending_uploads()
            except Exception:
                logger.exception("读取待补传队列失败")
            await asyncio.sleep(self._cfg.rclone_retry_interval)

    async def retry_pending_uploads(self) -> None:
        # 只取一次快照，每次等一组完成，让新下载的组也能及时上传。
        pending = self._db.list_pending_uploads()
        if not pending:
            return
        success = 0
        for row in pending:
            source_id = row["source_id"]
            uid = row["group_uid"]
            if self._uploader.is_busy(source_id, uid):
                continue
            try:
                current = self._db.get_download_group(source_id, uid)
                if not current or current["status"] not in ("downloaded", "failed") or not current["remote_dir"]:
                    continue
                if await self._recover_upload(current):
                    success += 1
            except Exception:
                logger.exception("补传异常，保留记录：来源=%s，媒体组=%s", source_id, uid)
        logger.info("补传扫描完成：开始时待处理 %s 组，本轮校验成功 %s 组", len(pending), success)

    async def _recover_upload(self, record: dict) -> bool:
        source_id = record["source_id"]
        local_dir = Path(record["local_dir"] or "")
        album = local_dir.name != record["date"]
        first, last = record["seq"], record["last_message_id"]
        known_range = album and 0 < first <= last < first + 10
        ids = tuple(range(first, last + 1)) if known_range else (last,)
        group = PreparedDownloadGroup(
            group_uid=record["group_uid"], date_str=record["date"], seq=first,
            group_folder=local_dir.name if album else "", local_dir=local_dir,
            remote_dir=record["remote_dir"], last_message_id=last,
            media_file_prefix=self._cfg.media_file_prefix, media_ids=ids,
        )
        try:
            root = self._cfg.download_root_dir.resolve()
            if root not in local_dir.resolve().parents:
                raise UploadError("历史下载目录超出当前下载范围")
            if not group.remote_dir or not group.remote_dir.startswith(self._cfg.rclone_remote):
                raise UploadError("历史网盘与当前配置不一致，请核对补传目标")
            if record["status"] == "downloaded" and (not album or known_range) and _group_files(group):
                await self._uploader.acquire_group(source_id, group.group_uid)
                return await self._uploader.enqueue(source_id, group)

            # 本地缺失时，按原来源、话题和相册 ID 找回文件，沿用记录里的远端路径。
            source = self._db.get_download_source(source_id)
            if not source:
                raise UploadError("找不到原下载来源")
            messages = await self._fetch_group_messages(source, last, expected_uid=group.group_uid)
            recovered_ids = tuple(int(m.id) for m in messages)
            if not set(ids).issubset(recovered_ids):
                raise UploadError("原消息缺失或已被删除，无法确认相册完整性")
            if self._uploader.is_busy(source_id, group.group_uid):
                return False
            if self._db.get_download_group(source_id, group.group_uid) != record:
                return False
            prepared = replace(
                group, media_ids=recovered_ids, seq=min(recovered_ids), last_message_id=max(recovered_ids),
            )
            ok, _, future = await download_media_group(
                self._client, self._cfg, self._db, source, messages, self._uploader,
                download_semaphore=self._download_semaphore, group_semaphore=self._group_semaphore,
                prepared=prepared,
            )
            if not ok or future is None:
                raise UploadError("缺失的本地文件未能从 Telegram 补齐")
            return await future
        except Exception as exc:
            reason = str(exc) if isinstance(exc, UploadError) else f"补传异常（{type(exc).__name__}）"
            logger.exception("无法恢复上传：来源=%s，消息=%s", source_id, last)
            if self._db.get_download_group(source_id, group.group_uid) == record and record["error_message"] != reason:
                if record["status"] == "failed":
                    self._db.mark_download_group_failed(source_id, group.group_uid, reason)
                else:
                    self._db.mark_download_group_uploaded(
                        source_id, group.group_uid, uploaded=False, remote_dir=record["remote_dir"],
                        local_deleted=False, error_message=reason,
                    )
            await self._uploader.report_failure(source_id, group, reason)
            return False

    def is_cloning(self, source_id: int) -> bool:
        task = self._clone_tasks.get(int(source_id))
        return bool(task and not task.done())

    def get_clone_progress(self, source_id: int) -> Optional[dict]:
        p = self._clone_progress.get(int(source_id))
        return dict(p) if p else None

    def _update_clone_progress(self, source_id: int, **fields) -> None:
        source_id = int(source_id)
        current = self._clone_progress.get(source_id) or {}

        # 检测 groups_done 是否真的变化了
        old_groups_done = current.get('groups_done', 0)
        new_groups_done = fields.get('groups_done', old_groups_done)
        groups_done_changed = (new_groups_done != old_groups_done)

        current.update(fields)
        current["updated_at"] = float(time.time())
        self._clone_progress[source_id] = current

        # 只在 groups_done 真正变化时触发UI回调
        if source_id in self._clone_ui_callbacks and groups_done_changed:
            try:
                callback = self._clone_ui_callbacks[source_id]
                # 异步调用回调
                if self.accepting:
                    self.spawn(callback, source_id, current)
            except Exception as e:
                logger.warning(f"UI回调执行失败: {e}")

    def register_clone_ui_callback(self, source_id: int, callback: Callable) -> None:
        """注册克隆进度UI更新回调"""
        self._clone_ui_callbacks[int(source_id)] = callback

    def unregister_clone_ui_callback(self, source_id: int) -> None:
        """注销克隆进度UI更新回调"""
        self._clone_ui_callbacks.pop(int(source_id), None)

    def refresh_sources_cache(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._sources_cache_ts) < self._sources_cache_ttl:
            return

        sources = self._db.list_download_sources(active_only=False)
        by_chat: Dict[int, List[dict]] = {}
        for s in sources:
            by_chat.setdefault(int(s["chat_id"]), []).append(s)
        self._sources_by_chat = by_chat
        self._sources_cache_ts = now

    async def _read_queued_group(self, entity, group_key: int, msg_ids: list) -> list:
        for attempt in range(2):
            if not self.accepting:
                raise asyncio.CancelledError()
            fetched = await self._client.get_messages(entity, ids=msg_ids)
            messages = fetched if isinstance(fetched, list) else [fetched]
            available = {int(message.id): message for message in messages if getattr(message, "media", None)
                         and int(getattr(message, "grouped_id", None) or message.id) == group_key}
            if sorted(available) == msg_ids:
                return [available[message_id] for message_id in msg_ids]
            if not self.accepting:
                raise asyncio.CancelledError()
            if attempt == 0:
                await asyncio.sleep(1)
        raise UnreadableMediaError("两次读取均未获得完整媒体组")

    async def _process_clone_group(self, source_id: int, entity, group_key: int, visible: Optional[List] = None) -> list:
        if not self.accepting:
            raise asyncio.CancelledError()
        entry = self._db.clone_group_members(source_id, group_key)
        if not entry:
            raise RuntimeError("待处理媒体组已变化，请重新继续克隆")
        if self._db.clone_group_isolated(source_id, group_key):
            return []
        message_ids = [row[0] for row in entry]
        header = next((row[1] for row in entry if row[1]), None)
        try:
            if visible and [int(message.id) for message in visible] == message_ids:
                messages = visible
            else:
                messages = await self._read_queued_group(entity, group_key, message_ids)
            if not self.accepting:
                raise asyncio.CancelledError()
            source = self._db.get_download_source(source_id)
            if not source:
                raise RuntimeError("来源不存在")
            ok, _, upload = await download_media_group(
                self._client, self._cfg, self._db, source, messages, self._uploader,
                download_semaphore=self._download_semaphore, group_semaphore=self._group_semaphore,
                header_text=header,
            )
        except _UNREADABLE_MEDIA as exc:
            if not self.accepting:
                raise asyncio.CancelledError() from exc
            self._db.isolate_clone_group(source_id, group_key, message_ids, header)
            logger.warning("媒体组已隔离：来源 %s，组 %s，%s", source_id, group_key, exc)
            return []
        if not ok or (self._cfg.rclone_enabled and (upload is None or not await upload)):
            raise RuntimeError(f"媒体组未完成，已保留队列：{message_ids[0]}")
        return message_ids

    async def _confirm_clone_group(
        self, source_id: int, entity, group_key: int, message_ids: list, scanned_until: Optional[int] = None,
    ) -> bool:
        while message_ids:
            if not self.accepting:
                raise asyncio.CancelledError()
            if self._db.acknowledge_clone_group(source_id, group_key, message_ids, scanned_until=scanned_until):
                return True
            # 下载、上传或等待前序历史组期间有新成员入队，按完整名单重新处理。
            message_ids = await self._process_clone_group(source_id, entity, group_key)
        return False

    async def _drain_enqueued_groups_after_clone(
        self,
        source_id: int,
        on_group_done: Optional[Callable[[int], None]] = None,
    ) -> int:
        source_id = int(source_id)
        drained = 0

        source = self._db.get_download_source(source_id)
        if not source:
            return 0

        chat_id = int(source["chat_id"])
        entity = await self._client.get_entity(chat_id)

        while True:
            entry = self._db.next_clone_group(source_id)
            if not entry:
                break
            group_key = int(entry[0]["group_key"])
            message_ids = await self._process_clone_group(source_id, entity, group_key)
            if not await self._confirm_clone_group(source_id, entity, group_key, message_ids):
                continue
            drained += 1
            if on_group_done:
                on_group_done(message_ids[0])

        return drained

    async def _drain_clone_queue_until_idle(
        self,
        source_id: int,
        on_group_done: Optional[Callable[[int], None]] = None,
    ) -> int:
        total = 0
        idle = max(0.5, float(self._cfg.media_group_flush_seconds))
        total += int(await self._drain_enqueued_groups_after_clone(int(source_id), on_group_done=on_group_done))
        await asyncio.sleep(idle)
        total += int(await self._drain_enqueued_groups_after_clone(int(source_id), on_group_done=on_group_done))
        return total

    async def download_media_messages(self, source_id: int, messages: List, header_text: Optional[str] = None) -> None:
        if not self.accepting:
            raise asyncio.CancelledError()
        source = self._db.get_download_source(int(source_id))
        if not source:
            raise RuntimeError("来源不存在")
        ok, _, upload = await download_media_group(
            self._client,
            self._cfg,
            self._db,
            source,
            messages,
            self._uploader,
            download_semaphore=self._download_semaphore,
            group_semaphore=self._group_semaphore,
            header_text=header_text,
        )
        if not ok:
            raise RuntimeError("补克隆媒体组下载未完成")
        if self._cfg.rclone_enabled and (upload is None or not await upload):
            raise RuntimeError("补克隆媒体组上传未完成")

    async def _fetch_group_messages(self, source: dict, message_id: int, expected_uid: Optional[str] = None) -> List:
        entity = await self._client.get_entity(int(source["chat_id"]))
        seed = await self._client.get_messages(entity, ids=int(message_id))
        if not seed:
            raise UploadError("未获取到该消息（可能无权限或消息不存在）")

        topic_root = int(source.get("topic_id") or source.get("topic_root_message_id") or 0)
        if source["source_type"] == "forum_topic" and topic_root:
            if not _message_in_topic(seed, topic_root):
                raise UploadError("该消息不属于当前话题")

        if not getattr(seed, "media", None):
            raise UploadError("该消息不是媒体消息")

        gid = getattr(seed, "grouped_id", None)
        if expected_uid and build_group_uid(source["chat_id"], topic_root, gid, seed.id) != expected_uid:
            raise UploadError("原消息和记录中的相册不匹配")
        messages: List = [seed]
        if gid:
            window_min = max(0, int(seed.id) - 300)
            window_max = int(seed.id) + 300
            uniq: Dict[int, object] = {int(seed.id): seed}
            async for m in self._client.iter_messages(
                entity,
                min_id=window_min,
                max_id=window_max,
                reverse=True,
                reply_to=None,
            ):
                if not getattr(m, "media", None):
                    continue
                if source["source_type"] == "forum_topic" and topic_root:
                    if not _message_in_topic(m, topic_root):
                        continue
                if getattr(m, "grouped_id", None) == gid:
                    uniq[int(m.id)] = m
            messages = [uniq[k] for k in sorted(uniq.keys())]

        return messages

    async def download_group_by_message_id(self, source_id: int, message_id: int) -> None:
        if not self.accepting:
            raise asyncio.CancelledError()
        source = self._db.get_download_source(int(source_id))
        if not source:
            raise RuntimeError("来源不存在")
        messages = await self._fetch_group_messages(source, message_id)
        await self.download_media_messages(int(source_id), messages, header_text=None)

    async def _on_new_message(self, event) -> None:
        if not self.accepting:
            return
        message = event.message

        if int(getattr(event, "chat_id", 0) or 0) == TELEGRAM_SERVICE_CHAT_ID:
            await self._notify_login_code(message)
            return

        self.refresh_sources_cache()
        candidates = self._sources_by_chat.get(int(event.chat_id), [])
        if not candidates:
            return

        msg_text = (getattr(message, "raw_text", None) or getattr(message, "message", None) or "").strip()
        has_media = bool(getattr(message, "media", None))

        for source in candidates:
            source_id = int(source["id"])
            if (not bool(source.get("is_active"))) and (not self.is_cloning(source_id)):
                continue

            if source["source_type"] == "forum_topic":
                topic_root = int(source.get("topic_id") or source.get("topic_root_message_id") or 0)
                if not topic_root or not _message_in_topic(message, topic_root):
                    continue

            # 记录“标题/说明”文本，供后续媒体组抽取日期（很多频道是先发文字再连发多条媒体）
            if (not has_media) and msg_text:
                self._last_header_text[source_id] = msg_text
                continue

            if not has_media:
                continue

            group_key = int(getattr(message, "grouped_id", None) or message.id)
            if self.is_cloning(source_id):
                self._db.queue_clone_message(source_id, int(message.id), group_key, self._last_header_text.get(source_id))
                continue
            flush_seconds = float(self._cfg.media_group_flush_seconds)

            self._collector.add(
                source_id,
                group_key,
                message,
                header_text=self._last_header_text.get(source_id),
                flush_seconds=flush_seconds,
            )

    async def _notify_login_code(self, message) -> None:
        if getattr(message, "out", False):
            return
        message_id = int(getattr(message, "id", 0) or 0)
        if message_id and message_id in self._notified_login_messages:
            return
        raw_text = (getattr(message, "raw_text", None) or getattr(message, "message", None) or "").strip()
        code = extract_login_code(raw_text)
        if not code:
            return
        if message_id:
            self._notified_login_messages.append(message_id)
        account_label = ""
        try:
            me = await self._client.get_me()
            phone = re.sub(r"\D", "", str(getattr(me, "phone", "") or ""))
            if len(phone) >= 4:
                account_label = f"尾号 {phone[-4:]}"
        except Exception:
            logger.debug("读取当前登录账号手机号失败", exc_info=True)
        text = format_login_code_notice(code, raw_text, account_label)
        if await self._uploader.drive.notifier.send(text, parse_mode="HTML"):
            logger.info("已发送登录验证码通知：消息 ID=%s，%s", message_id, account_label or "当前账号")
        else:
            logger.warning("登录验证码通知投递失败：消息 ID=%s", message_id)

    async def _on_media_group(self, source_id: int, group_key: int, header_text: Optional[str], messages: List) -> None:
        if self.is_cloning(int(source_id)) or self._db.clone_group_isolated(source_id, group_key):
            for message in messages:
                self._db.queue_clone_message(source_id, int(message.id), group_key, header_text)
            return
        source = self._db.get_download_source(int(source_id))
        if not source:
            return
        try:
            await download_media_group(
                self._client, self._cfg, self._db, source, messages, self._uploader,
                download_semaphore=self._download_semaphore,
                group_semaphore=self._group_semaphore,
                header_text=header_text,
            )
        except UnreadableMediaError:
            logger.warning("实时媒体组已隔离：来源 %s，组 %s", source_id, group_key)

    def start_clone(
        self,
        source_id: int,
        auto_listen: bool = True,
        start_from_message_id: Optional[int] = None,
    ) -> asyncio.Task:
        if not self.accepting:
            raise RuntimeError("下载运行时未启动或正在停止")
        source_id = int(source_id)
        existing = self._clone_tasks.get(source_id)
        if existing and not existing.done():
            return existing

        if start_from_message_id is None and self._db.clone_origin(source_id) is None:
            start_from_message_id = 1
            logger.info("来源 %s 的旧断点未确认，本次从最早可访问消息重扫", source_id)
        if start_from_message_id is not None and not 1 <= start_from_message_id <= 2147483647:
            raise ValueError("请输入有效的正整数消息 ID")

        # 克隆期间由 is_cloning 分流新消息，数据库只保存克隆结束或中断后的监听意图。
        if auto_listen:
            self._db.set_download_source_active(source_id, True)
            self.refresh_sources_cache(force=True)

        # 预先计算初始消息ID,避免UI显示延迟
        source = self._db.get_download_source(source_id)
        if not source:
            raise RuntimeError("来源不存在")

        if start_from_message_id is not None:
            init_msg_id = max(1, int(start_from_message_id or 1))
        else:
            last_msg = int(source.get("last_message_id") or 0)
            # 对于话题,如果 last_message_id 为 0,尝试使用话题起始ID
            if last_msg == 0 and source.get("source_type") == "forum_topic":
                topic_start_id = int(source.get("topic_root_message_id") or source.get("topic_id") or 0)
                if topic_start_id > 0:
                    init_msg_id = topic_start_id
                else:
                    init_msg_id = 1
            else:
                init_msg_id = max(1, last_msg + 1)

        self._update_clone_progress(
            source_id,
            status="queued",
            start_from_message_id=int(start_from_message_id or init_msg_id),
            current_message_id=init_msg_id,  # 立即设置初始消息ID
            groups_done=0,
            messages_scanned=0,
            total_messages=0,
        )

        task = asyncio.create_task(
            self._run_clone(
                source_id,
                start_from_message_id=start_from_message_id,
            )
        )
        self._clone_tasks[source_id] = task
        return task

    def stop_clone(self, source_id: int) -> bool:
        source_id = int(source_id)
        task = self._clone_tasks.get(source_id)
        if not task or task.done():
            return False
        task.cancel()
        self._update_clone_progress(source_id, status="cancelled", finished_at=float(time.time()))
        return True

    async def clone_source(
        self,
        source_id: int,
        auto_listen: bool = True,
        start_from_message_id: Optional[int] = None,
    ) -> None:
        await self.start_clone(source_id, auto_listen, start_from_message_id)

    async def _run_clone(
        self,
        source_id: int,
        start_from_message_id: Optional[int] = None,
    ) -> None:
        source_id = int(source_id)
        source = self._db.get_download_source(source_id)
        if not source:
            raise RuntimeError("来源不存在")

        if start_from_message_id is not None:
            self._db.set_clone_origin(source_id, start_from_message_id)
            source = self._db.get_download_source(source_id) or source

        # 计算初始消息 ID,确保至少为 1,避免显示"计算中"
        # 注意:start_clone 中已经预设了初始值,这里可以复用或重新计算(覆盖)
        # 对于话题(forum_topic),起始ID应该基于话题的起始消息ID(reply_to)
        prev_progress = self._clone_progress.get(source_id) or {}
        if start_from_message_id is not None:
            init_msg_id = max(1, int(start_from_message_id or 1))
        elif int(prev_progress.get("current_message_id") or 0) > 0:
            # 如果已经有初始值(在start_clone中设置),就复用
            init_msg_id = int(prev_progress.get("current_message_id"))
        else:
            last_msg = int(source.get("last_message_id") or 0)
            # 对于话题,如果 last_message_id 为 0,尝试使用话题起始ID
            if last_msg == 0 and source.get("source_type") == "forum_topic":
                topic_start_id = int(source.get("topic_root_message_id") or source.get("topic_id") or 0)
                if topic_start_id > 0:
                    init_msg_id = topic_start_id
                else:
                    init_msg_id = 1
            else:
                init_msg_id = max(1, last_msg + 1)

        self._update_clone_progress(
            source_id,
            status="starting",
            started_at=float(time.time()),
            groups_done=0,
            messages_scanned=0,  # 已遍历的消息数
            total_messages=0,    # 预估的总消息数
            current_message_id=init_msg_id,
            latest_message_id=0,
            start_from_message_id=int(start_from_message_id or init_msg_id),
        )

        ok = False
        attempts = max(1, int(_clone_retry_attempts()))
        last_err: Optional[Exception] = None

        for attempt in range(1, attempts + 1):
            try:
                if not self.accepting:
                    raise asyncio.CancelledError()
                if not await ensure_connected(self._client, "Clone"):
                    raise ConnectionError("Telegram 未连接或未授权")

                max_clone_message_id: Optional[int] = None
                # 预估最新消息ID和总消息数（用于进度展示）
                try:
                    entity = await self._client.get_entity(int(source["chat_id"]))
                    reply_to = None
                    if source["source_type"] == "forum_topic" and source.get("topic_root_message_id"):
                        reply_to = int(source["topic_root_message_id"])

                    latest_id = 0
                    async for m in self._client.iter_messages(entity, limit=1, reply_to=reply_to):
                        latest_id = int(getattr(m, "id", 0) or 0)
                        break
                    if latest_id > 0:
                        max_clone_message_id = int(latest_id)

                    # 计算预估总消息数（最新ID - 起始ID，这只是粗略估计）
                    estimated_total = max(0, latest_id - init_msg_id + 1) if latest_id > 0 else 0

                    self._update_clone_progress(
                        source_id,
                        latest_message_id=latest_id,
                        total_messages=estimated_total
                    )
                except Exception as e:
                    self._update_clone_progress(source_id, latest_message_id=0, latest_error=str(e))

                groups_done = 0
                messages_scanned = 0  # 已遍历的消息数

                def on_message_progress(scanned_count: int = 0, is_group_done: bool = False, current_msg_id: int = 0) -> None:
                    """更新克隆进度
                    Args:
                        scanned_count: 已遍历的消息数（累计）
                        is_group_done: 是否是媒体组完成的回调（True=媒体组完成，False=仅消息遍历）
                        current_msg_id: 当前消息ID（用于日志）
                    """
                    nonlocal groups_done, messages_scanned
                    # 更新已遍历消息数
                    if scanned_count > 0:
                        messages_scanned = scanned_count

                    # 只在媒体组完成时增加计数
                    if is_group_done:
                        groups_done += 1
                        logger.info(f"媒体组上传完成: 已完成组数={groups_done}")

                    prev = self._clone_progress.get(int(source_id)) or {}
                    new_msg_id = int(current_msg_id) if int(current_msg_id or 0) > 0 else int(prev.get("current_message_id") or 0)
                    logger.info(f"更新克隆进度: source_id={source_id} status=running groups_done={groups_done} messages_scanned={messages_scanned} current_message_id={new_msg_id}")
                    self._update_clone_progress(
                        source_id,
                        status="running",
                        groups_done=groups_done,
                        messages_scanned=messages_scanned,
                        current_message_id=new_msg_id,
                    )

                def on_queued_group_done(min_msg_id: int) -> None:
                    on_message_progress(
                        scanned_count=messages_scanned,
                        is_group_done=True,
                        current_msg_id=int(min_msg_id or 0),
                    )

                inflight = deque()
                try:
                    await _backfill_single_source(
                        self, self._db.get_download_source(source_id) or source, inflight,
                        max_message_id=max_clone_message_id,
                        progress_hook=on_message_progress,
                    )
                finally:
                    for task in inflight:
                        task.cancel()
                    await asyncio.gather(*inflight, return_exceptions=True)

                queued_done = await self._drain_clone_queue_until_idle(source_id, on_group_done=on_queued_group_done)
                if queued_done > 0:
                    logger.info("克隆期间入队的新增媒体组已处理完成: source=%s count=%s", str(source_id), str(queued_done))

                isolated_count = len(self._db.isolated_clone_groups(source_id))
                if isolated_count:
                    logger.warning("来源 %s 扫描结束，%s 个隔离组未完成，可用 /queue 查看", source_id, isolated_count)
                self._update_clone_progress(source_id, status="partial" if isolated_count else "done",
                                            isolated_count=isolated_count, finished_at=float(time.time()))
                ok = True
                last_err = None
                break
            except asyncio.CancelledError:
                self._update_clone_progress(source_id, status="cancelled", finished_at=float(time.time()))
                raise
            except ConnectionError as e:
                last_err = e
                self._update_clone_progress(source_id, status="retrying", last_error=str(e))
                logger.warning(
                    "克隆遇到断线，将重连后重试: source=%s (%s/%s) err=%s",
                    str(source_id),
                    str(attempt),
                    str(attempts),
                    str(e),
                )
                try:
                    await self._client.disconnect()
                except Exception:
                    pass
                await asyncio.sleep(min(30.0, 2.0 * attempt))
                continue
            except Exception as e:
                last_err = e
                break

        if not ok:
            err = last_err or RuntimeError("克隆失败（未知原因）")
            self._update_clone_progress(source_id, status="failed", last_error=str(err), finished_at=float(time.time()))
            logger.error(f"克隆失败: source={source_id} err={err}", exc_info=True)
            raise err
        self.refresh_sources_cache(force=True)


async def run_downloader(backfill: bool) -> None:
    cfg = load_config()
    setup_logging(debug=_env_bool("DEBUG", False))

    Path("sessions").mkdir(parents=True, exist_ok=True)
    cfg.download_root_dir.mkdir(parents=True, exist_ok=True)

    db = Database()

    supervise_reconnect = _env_bool("TG_SUPERVISE_RECONNECT", True)
    reconnect_delay = float(_env_float("TG_RECONNECT_DELAY_INITIAL_SECONDS", 2.0))
    reconnect_delay_max = float(_env_float("TG_RECONNECT_DELAY_MAX_SECONDS", 60.0))

    client = await ensure_user_client(cfg)

    drive = RcloneDrive(cfg)
    runtime = DownloaderRuntime(client, cfg, db, drive)
    runtime.start()
    drive_watchdog = asyncio.create_task(drive.watch())

    try:
        if backfill:
            for source in db.list_download_sources(active_only=False):
                await runtime.clone_source(int(source["id"]), auto_listen=True)

        logger.info("开始监听新消息（仅媒体）")
        while True:
            watchdog = asyncio.create_task(_connection_watchdog(client, "Downloader"))
            try:
                await client.run_until_disconnected()
            finally:
                watchdog.cancel()
                await asyncio.gather(watchdog, return_exceptions=True)
            if not supervise_reconnect:
                break
            logger.warning("检测到 Telegram 连接已断开，%ss 后尝试重连…", int(reconnect_delay))
            await asyncio.sleep(float(reconnect_delay))
            reconnect_delay = min(reconnect_delay * 2.0, reconnect_delay_max)
            try:
                await client.connect()
                if await client.is_user_authorized():
                    logger.info("Telegram 连接已恢复")
                    reconnect_delay = float(_env_float("TG_RECONNECT_DELAY_INITIAL_SECONDS", 2.0))
                    continue
            except Exception as e:
                logger.warning("重连失败：%s", str(e))
                continue
    finally:
        drive_watchdog.cancel()
        await asyncio.gather(drive_watchdog, return_exceptions=True)
        await runtime.stop()
        await client.disconnect()


async def _backfill_single_source(
    runtime: DownloaderRuntime,
    source: dict,
    inflight: deque,
    max_message_id: Optional[int] = None,
    progress_hook: Optional[Callable[..., None]] = None,
) -> None:
    client = runtime._client
    db = runtime._db
    source_id = int(source["id"])
    chat_id = int(source["chat_id"])
    last_message_id = int(source.get("last_message_id") or 0)

    logger.info(f"历史克隆: source={source['id']} chat_id={chat_id} last_message_id={last_message_id}")

    entity = await client.get_entity(chat_id)
    reply_to = None
    if source["source_type"] == "forum_topic":
        # Forum 话题：topic_id 才是 thread_id（链接里的那段）；topic_root_message_id 可能是旧/错数据
        thread_id = int(source.get("topic_id") or source.get("topic_root_message_id") or 0)
        if thread_id:
            reply_to = thread_id

    pending_group_key: Optional[int] = None
    pending_messages: List = []
    pending_header_text: Optional[str] = None
    last_header_text: Optional[str] = None

    max_inflight_groups = max(5, int(runtime._cfg.max_group_concurrency) * 2)

    async def _commit_first() -> None:
        # 按遍历顺序确认，隔离组保留独立重试记录，暂时失败时停止推进。
        group_key, scanned_until, message_ids = await asyncio.shield(inflight[0])
        completed = await runtime._confirm_clone_group(source_id, entity, group_key, message_ids, scanned_until)
        inflight.popleft()
        if progress_hook:
            progress_hook(scanned_count=message_count, is_group_done=completed, current_msg_id=scanned_until)

    def _reset_pending() -> None:
        nonlocal pending_group_key, pending_messages, pending_header_text
        pending_group_key = None
        pending_messages = []
        pending_header_text = None

    async def _flush_pending() -> None:
        nonlocal message_count  # 声明访问外层的 message_count
        if not pending_messages:
            _reset_pending()
            return

        messages_snapshot = list(pending_messages)
        header_snapshot = pending_header_text
        _reset_pending()

        message_ids = [int(message.id) for message in messages_snapshot]
        group_key = int(getattr(messages_snapshot[0], "grouped_id", None) or message_ids[0])
        db.queue_clone_group(source_id, group_key, message_ids, header_snapshot)

        async def _complete_group() -> Tuple[int, int, list]:
            members = await runtime._process_clone_group(source_id, entity, group_key, messages_snapshot)
            # 队列可能含有历史遍历尚未到达的更大 ID，不允许它们抬高历史断点。
            return group_key, max(message_ids), members

        inflight.append(asyncio.create_task(_complete_group()))
        if len(inflight) >= max_inflight_groups:
            await _commit_first()

    async def _handle_message(msg) -> None:
        nonlocal pending_group_key, pending_messages, pending_header_text, last_header_text

        msg_text = (getattr(msg, "raw_text", None) or getattr(msg, "message", None) or "").strip()
        has_media = bool(getattr(msg, "media", None))

        # 标题/说明文本：用于后续媒体组抽取日期
        if (not has_media) and msg_text:
            last_header_text = msg_text
            # 有些话题是"先发媒体组，后补一条文字标题/日期"，这里把后补标题绑定给当前 pending 组
            if pending_group_key is not None and pending_messages:
                if (not pending_header_text) or (DATE_RE.search(pending_header_text or "") is None):
                    if DATE_RE.search(msg_text):
                        pending_header_text = msg_text
            return

        if not has_media:
            return

        group_key = int(getattr(msg, "grouped_id", None) or msg.id)
        if pending_group_key is None:
            pending_group_key = group_key
            pending_header_text = last_header_text

        if group_key != pending_group_key:
            await _flush_pending()
            pending_group_key = group_key
            pending_header_text = last_header_text

        pending_messages.append(msg)

    used_fallback = False
    message_count = 0  # 统计遍历到的消息数
    last_scanned_msg_id = 0
    max_id = None
    if max_message_id is not None and int(max_message_id) > 0:
        # Telethon 的 max_id 是“严格小于”，这里用 max+1 实现包含 max
        max_id = int(max_message_id) + 1
    try:
        logger.info(
            f"开始遍历消息: source={source['id']} min_id={last_message_id} reply_to={reply_to} source_type={source.get('source_type')}"
        )
        async for msg in client.iter_messages(
            entity,
            min_id=last_message_id,
            max_id=max_id,
            reverse=True,
            reply_to=reply_to,
        ):
            message_count += 1
            last_scanned_msg_id = int(getattr(msg, "id", 0) or 0)
            if message_count <= 5 or message_count % 10 == 0:
                logger.info(f"遍历消息: id={msg.id} has_media={bool(getattr(msg, 'media', None))}")

            await _handle_message(msg)

        logger.info(f"消息遍历完成: source={source['id']} 共遍历 {message_count} 条消息")
    except Exception as e:
        # forum 话题在某些场景下 reply_to 会触发 GetRepliesRequest：
        # - TOPIC_ID_INVALID：话题 ID 不合法或无法访问
        # - FrozenMethodInvalidError：账号被冻结/受限，禁止使用 GetRepliesRequest
        # 兜底：改为遍历全群消息，并用 reply_to_top_id/top_msg_id 过滤话题消息（更慢但更稳）。
        if reply_to and source.get("source_type") == "forum_topic":
            if isinstance(e, errors.FrozenMethodInvalidError) or "frozen accounts" in str(e).lower():
                used_fallback = True
                logger.warning(
                    "账号受限，reply_to 遍历不可用，降级为全群遍历过滤: source=%s chat_id=%s topic_root=%s err=%s",
                    str(source.get("id")),
                    str(chat_id),
                    str(reply_to),
                    str(e),
                )
                await _flush_pending()
            elif "TOPIC_ID_INVALID" in str(e):
                used_fallback = True
                logger.warning(
                    "forum_topic reply_to 无效，降级为全群遍历过滤: source=%s chat_id=%s topic_root=%s err=%s",
                    str(source.get("id")),
                    str(chat_id),
                    str(reply_to),
                    str(e),
                )
                await _flush_pending()
            else:
                raise
        else:
            raise

    if used_fallback and reply_to:
        logger.info(f"使用 fallback 模式重新遍历: source={source['id']}")
        fallback_count = 0
        filtered_count = 0
        async for msg in client.iter_messages(
            entity,
            min_id=last_message_id,
            max_id=max_id,
            reverse=True,
            reply_to=None,
        ):
            fallback_count += 1
            if not _message_in_topic(msg, int(reply_to)):
                filtered_count += 1
                continue
            await _handle_message(msg)
        logger.info(
            f"fallback 遍历完成: source={source['id']} 共遍历 {fallback_count} 条，过滤掉 {filtered_count} 条"
        )

    if pending_messages:
        await _flush_pending()

    while inflight:
        await _commit_first()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Telegram 媒体组下载器（仅媒体）")
    parser.add_argument("--backfill", action="store_true", help="启动时先执行一次历史克隆下载")
    return parser


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()

    try:
        asyncio.run(run_downloader(backfill=bool(args.backfill)))
    except RuntimeError as e:
        print(f"❌ {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
