"""状态与每日数据文章：统计数据收集、网盘容量查询与 Telegram HTML 排版。"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Optional

from upload import rclone_error

logger = logging.getLogger(__name__)

# 与 SQLite CURRENT_TIMESTAMP 写入的 UTC 文本格式保持一致。
SQLITE_UTC_FORMAT = "%Y-%m-%d %H:%M:%S"
ACTIVITY_WINDOWS = ((24, "24 小时"), (72, "3 天"), (168, "7 天"))
RECENT_SOURCE_LIMIT = 15
CLONE_LIMIT = 10
TITLE_LIMIT = 40
DRIVE_QUERY_TIMEOUT = 15.0
DRIVE_LOCK_WAIT = 5.0
DAILY_DRIVE_LOCK_WAIT = 60.0


def _esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def _clip(text: object, limit: int = TITLE_LIMIT) -> str:
    value = str(text or "").strip()
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def format_bytes(value: int) -> str:
    size = float(max(0, int(value)))
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    unit = units[0]
    for unit in units:
        if size < 1024 or unit == units[-1]:
            break
        size /= 1024
    if unit == "B":
        return f"{int(size)} B"
    return f"{size:.2f} {unit}"


def utc_cutoff(hours: int, now: Optional[datetime] = None) -> str:
    """返回多少小时前的 UTC 时间文本，可直接与 SQLite CURRENT_TIMESTAMP 字段比较。"""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return (current.astimezone(timezone.utc) - timedelta(hours=int(hours))).strftime(SQLITE_UTC_FORMAT)


@dataclass
class SpaceInfo:
    remote: str
    enabled: bool
    total: Optional[int] = None
    used: Optional[int] = None
    free: Optional[int] = None
    error: Optional[str] = None


def _as_size(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    return int(value)


async def query_drive_space(
    executable: str,
    remote: str,
    *,
    enabled: bool = True,
    lock: Optional[asyncio.Lock] = None,
    timeout: float = DRIVE_QUERY_TIMEOUT,
    lock_wait: float = DRIVE_LOCK_WAIT,
) -> SpaceInfo:
    """通过 `rclone about <remote> --json` 查询容量；任何失败都转为可展示的降级结果。"""
    remote = str(remote or "").strip()
    if not enabled:
        return SpaceInfo(remote=remote, enabled=False)
    if not remote:
        return SpaceInfo(remote="", enabled=True, error="未配置 RCLONE_REMOTE")

    # 与 RcloneDrive 的上传/巡检串行，避免多个 rclone 进程同时刷新同一份授权。
    acquired = False
    if lock is not None:
        try:
            await asyncio.wait_for(lock.acquire(), timeout=lock_wait)
            acquired = True
        except asyncio.TimeoutError:
            return SpaceInfo(remote=remote, enabled=True, error="网盘正在上传或巡检，稍后再试")
    try:
        args = [executable, "about", remote, "--json", "--retries", "1"]
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            return SpaceInfo(remote=remote, enabled=True, error="无法启动 rclone，请检查程序路径和执行权限")
        try:
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                return SpaceInfo(remote=remote, enabled=True, error="查询超时，请检查网络连接")
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise

        if proc.returncode:
            raw_err = stderr.decode(errors="replace").strip()
            if raw_err:
                logger.warning("rclone 容量查询失败（退出码 %s）：%s", proc.returncode, raw_err[:400])
            else:
                logger.warning("rclone 容量查询失败（退出码 %s）", proc.returncode)
            error = rclone_error(raw_err.lower(), proc.returncode, "容量查询")
            return SpaceInfo(remote=remote, enabled=True, error=str(error))
        try:
            payload = json.loads(stdout.decode("utf-8", errors="replace") or "{}")
        except ValueError:
            return SpaceInfo(remote=remote, enabled=True, error="网盘未返回有效的容量数据")
        if not isinstance(payload, dict):
            return SpaceInfo(remote=remote, enabled=True, error="网盘未返回有效的容量数据")

        total = _as_size(payload.get("total"))
        used = _as_size(payload.get("used"))
        free = _as_size(payload.get("free"))
        if total is None and used is not None and free is not None:
            total = used + free
        if free is None and total is not None and used is not None:
            free = max(0, total - used)
        if used is None and total is not None and free is not None:
            used = max(0, total - free)
        if total is None and used is None and free is None:
            return SpaceInfo(remote=remote, enabled=True, error="该网盘未返回容量数据")
        return SpaceInfo(remote=remote, enabled=True, total=total, used=used, free=free)
    finally:
        if acquired and lock is not None:
            lock.release()


def parse_report_time(raw: str) -> tuple[int, int]:
    match = re.fullmatch(r"\s*([01]?\d|2[0-3]):([0-5]\d)\s*", str(raw or ""))
    if not match:
        raise ValueError("DAILY_REPORT_TIME 格式应为 HH:MM（例如 09:00）")
    return int(match.group(1)), int(match.group(2))


def resolve_timezone(name: str) -> tzinfo:
    text = str(name or "").strip() or "Asia/Shanghai"
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(text)
    except Exception:
        pass
    if text.upper() in ("UTC", "GMT"):
        return timezone.utc
    if text.lower() in ("asia/shanghai", "asia/chongqing", "asia/hong_kong", "asia/taipei", "prc"):
        # 部分 Windows 环境没有 zoneinfo 数据库时回退到固定东八区。
        return timezone(timedelta(hours=8))
    raise ValueError(f"无法识别的 DAILY_REPORT_TIMEZONE：{name}（例如 Asia/Shanghai 或 UTC）")


def next_report_time(now: datetime, tz: tzinfo, hour: int, minute: int) -> datetime:
    if now.tzinfo is None:
        now = now.replace(tzinfo=tz)
    local_now = now.astimezone(tz)
    target = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= local_now:
        target += timedelta(days=1)
    return target


@dataclass
class WindowStats:
    label: str
    hours: int
    active_sources: int = 0
    downloaded: int = 0
    uploaded: int = 0


@dataclass
class ReportData:
    now: datetime
    current_account: str = ""
    logged_in: bool = False
    accounts_total: int = 0
    sources_total: int = 0
    sources_active: int = 0
    forum_groups: int = 0
    downloaded_records: int = 0
    download_failed: int = 0
    pending_uploads: int = 0
    upload_failed: int = 0
    uploaded_total: int = 0
    upload_queue: Optional[int] = None
    rclone_enabled: bool = False
    remote: str = ""
    windows: list[WindowStats] = field(default_factory=list)
    recent_sources: list[dict] = field(default_factory=list)
    cloning: list[dict] = field(default_factory=list)
    bulk_resume: Optional[dict] = None


def _runtime_cloning(runtime: Any, sources: list) -> list[dict]:
    if runtime is None:
        return []
    items: list[dict] = []
    for source in sources:
        sid = int(source["id"])
        try:
            if not runtime.is_cloning(sid):
                continue
            progress = runtime.get_clone_progress(sid) or {}
        except Exception:
            continue
        items.append(
            {
                "title": str(source.get("display_title") or f"来源 {sid}"),
                "current": int(progress.get("current_message_id") or 0),
                "latest": int(progress.get("latest_message_id") or 0),
                "groups_done": int(progress.get("groups_done") or 0),
            }
        )
    return items


def _runtime_upload_queue(runtime: Any) -> Optional[int]:
    try:
        queue = getattr(getattr(runtime, "_uploader", None), "_queue", None)
        return int(queue.qsize()) if queue is not None else None
    except Exception:
        return None


def collect_report_data(
    db: Any,
    cfg: Any,
    runtime: Any = None,
    *,
    current_account: str = "",
    logged_in: bool = False,
    bulk_resume: Optional[dict] = None,
    now: Optional[datetime] = None,
    recent_source_limit: int = RECENT_SOURCE_LIMIT,
) -> ReportData:
    timestamp = now or datetime.now().astimezone()
    sources_all = db.list_download_sources(active_only=False)
    sources_active = db.list_download_sources(active_only=True)
    try:
        accounts = db.list_tg_accounts()
    except Exception:
        accounts = []
    try:
        forum_groups = db.list_forum_groups()
    except Exception:
        forum_groups = []

    downloaded_records = 0
    download_failed = 0
    pending_uploads = 0
    upload_failed = 0
    for source in sources_all:
        counts = db.count_download_groups_by_status(int(source["id"]))
        downloaded_records += int(counts.get("downloaded", 0)) + int(counts.get("uploaded", 0))
        download_failed += int(counts.get("failed", 0))
        pending_uploads += int(counts.get("pending_uploads", 0))
        upload_failed += int(counts.get("upload_failed", 0))

    windows: list[WindowStats] = []
    for hours, label in ACTIVITY_WINDOWS:
        stats = db.count_download_activity_since(utc_cutoff(hours, timestamp))
        windows.append(
            WindowStats(
                label=label,
                hours=int(hours),
                active_sources=int(stats.get("active_sources", 0)),
                downloaded=int(stats.get("downloaded", 0)),
                uploaded=int(stats.get("uploaded", 0)),
            )
        )

    recent_sources: list[dict] = []
    try:
        recent_sources = db.list_recent_active_sources(utc_cutoff(168, timestamp), limit=recent_source_limit)
    except Exception:
        recent_sources = []

    bulk = None
    if bulk_resume and bool(bulk_resume.get("running")):
        bulk = {
            "done": int(bulk_resume.get("done") or 0),
            "total": int(bulk_resume.get("total") or 0),
            "current_title": str(bulk_resume.get("current_title") or "").strip(),
        }

    return ReportData(
        now=timestamp,
        current_account=str(current_account or "").strip(),
        logged_in=bool(logged_in),
        accounts_total=len(accounts),
        sources_total=len(sources_all),
        sources_active=len(sources_active),
        forum_groups=len(forum_groups),
        downloaded_records=downloaded_records,
        download_failed=download_failed,
        pending_uploads=pending_uploads,
        upload_failed=upload_failed,
        uploaded_total=int(db.count_uploaded_history()) if hasattr(db, "count_uploaded_history") else 0,
        upload_queue=_runtime_upload_queue(runtime),
        rclone_enabled=bool(getattr(cfg, "rclone_enabled", False)),
        remote=str(getattr(cfg, "rclone_remote", "") or ""),
        windows=windows,
        recent_sources=recent_sources,
        cloning=_runtime_cloning(runtime, sources_all),
        bulk_resume=bulk,
    )


def _render_account_state(data: ReportData) -> str:
    account = _clip(data.current_account or "未知账号", 60)
    return f"<b>{_esc(account)}</b>（{'已登录' if data.logged_in else '未登录'}）"


def _render_windows(windows: list[WindowStats]) -> str:
    lines = []
    for item in windows:
        lines.append(
            f"• <b>{_esc(item.label)}</b>：活跃来源 {item.active_sources} 个 · 下载 {item.downloaded} 组 · 上传 {item.uploaded} 组"
        )
    return "\n".join(lines) if lines else "• 暂无统计数据"


def _render_space(space: SpaceInfo, rclone_enabled: bool) -> str:
    header = "☁️ <b>网盘空间</b>"
    if space.remote:
        header += f" · <code>{_esc(space.remote)}</code>"
    if not rclone_enabled and not space.enabled:
        return f"{header}\n<i>未启用 rclone 上传，暂无网盘容量数据。</i>"
    if space.error:
        return f"{header}\n• 暂不可用：{_esc(_clip(space.error, 80))}"
    lines = [header]
    if space.used is not None and space.total is not None:
        percent = f"（{space.used / space.total * 100:.1f}%）" if space.total > 0 else ""
        lines.append(f"• 已用：{format_bytes(space.used)} / {format_bytes(space.total)}{percent}")
    elif space.used is not None:
        lines.append(f"• 已用：{format_bytes(space.used)}")
    if space.free is not None:
        lines.append(f"• 剩余：{format_bytes(space.free)}")
    if space.total is None and space.used is None and space.free is None:
        lines.append("• 暂不可用：未获取到容量数据")
    return "\n".join(lines)


def _render_clone_lines(cloning: list[dict]) -> list[str]:
    if not cloning:
        return ["📦 当前无克隆任务"]
    lines = ["📦 <b>克隆任务</b>"]
    for item in cloning[:CLONE_LIMIT]:
        title = _esc(_clip(item.get("title") or "未命名来源", TITLE_LIMIT))
        cur = int(item.get("current") or 0)
        latest = int(item.get("latest") or 0)
        groups_done = int(item.get("groups_done") or 0)
        if latest > 0 and cur > 0:
            lines.append(f"• {title}：{cur}/{latest}（组 {groups_done}）")
        elif cur > 0:
            lines.append(f"• {title}：到 {cur}（组 {groups_done}）")
        else:
            lines.append(f"• {title}：克隆中…")
    if len(cloning) > CLONE_LIMIT:
        lines.append(f"… 还有 {len(cloning) - CLONE_LIMIT} 个克隆任务")
    return lines


def _render_recent_sources(data: ReportData) -> list[str]:
    if not data.recent_sources:
        return []
    lines = ["🏷 <b>近 7 天活跃来源</b>"]
    for item in data.recent_sources:
        title = _esc(_clip(item.get("title") or "未命名来源", TITLE_LIMIT))
        lines.append(f"• {title}：{int(item.get('groups') or 0)} 组")
    return lines


def _render_bulk_resume(bulk: Optional[dict]) -> list[str]:
    if not bulk:
        return []
    lines = [f"🚀 批量补齐：{int(bulk.get('done') or 0)}/{int(bulk.get('total') or 0)}"]
    current = str(bulk.get("current_title") or "").strip()
    if current:
        lines.append(f"▶️ 当前处理：{_esc(_clip(current, TITLE_LIMIT))}")
    return lines


def render_status_article(data: ReportData, space: SpaceInfo) -> str:
    """管理 Bot `/status` 的状态文章。"""
    lines: list[str] = [
        "📊 <b>TeleDrop 运行状态</b>",
        f"<i>更新时间：{_esc(data.now.strftime('%Y-%m-%d %H:%M'))}</i>",
        "",
        "👤 <b>账号与来源</b>",
        f"• 当前账号：{_render_account_state(data)}",
        f"• 已保存账号：{data.accounts_total} 个",
        f"• 来源：{data.sources_total} 个（启用 {data.sources_active} 个）",
        f"• 超级群组记录：{data.forum_groups} 个",
        "",
        "📦 <b>下载与上传</b>",
        f"• 已下载记录：{data.downloaded_records} 组 · 下载失败：{data.download_failed} 组",
    ]
    if data.rclone_enabled:
        lines.append(f"• 待确认上传：{data.pending_uploads} 组（其中上传失败 {data.upload_failed} 组）")
    if data.uploaded_total > 0:
        lines.append(f"• 网盘累计上传：{data.uploaded_total} 组")
    if data.upload_queue is not None:
        lines.append(f"• 待上传队列：{data.upload_queue} 个")
    lines.extend(["", "📈 <b>分时段活跃</b>", _render_windows(data.windows), "", _render_space(space, data.rclone_enabled)])

    details: list[str] = []
    details.extend(_render_bulk_resume(data.bulk_resume))
    details.extend(_render_clone_lines(data.cloning))
    if details:
        lines.extend(["", "<blockquote expandable>🗂 <b>任务与明细</b>\n" + "\n".join(details) + "</blockquote>"])
    return "\n".join(lines)


def render_daily_article(data: ReportData, space: SpaceInfo) -> str:
    """每日定时推送的数据文章。"""
    tz_label = data.now.tzname() or ""
    lines: list[str] = [
        "🗞 <b>TeleDrop 每日数据</b>",
        f"<i>{_esc(data.now.strftime('%Y-%m-%d'))} · {_esc(tz_label)}</i>",
        "",
        "📡 <b>活跃网红</b>（24 小时 / 3 天 / 7 天）",
    ]
    for item in data.windows:
        lines.append(f"• <b>{_esc(item.label)}</b>：<b>{item.active_sources}</b> 个")
    lines.extend(["", "📥 <b>下载与上传</b>"])
    for item in data.windows:
        lines.append(
            f"• <b>{_esc(item.label)}</b>：下载 <b>{item.downloaded}</b> 组 · 上传 <b>{item.uploaded}</b> 组"
        )
    lines.extend(
        [
            "",
            "📊 <b>当前概况</b>",
            f"• 账号：{_render_account_state(data)} · 已保存 {data.accounts_total} 个",
            f"• 来源：{data.sources_total} 个（启用 {data.sources_active} 个） · 超级群组 {data.forum_groups} 个",
            f"• 已下载记录：{data.downloaded_records} 组 · 下载失败：{data.download_failed} 组",
            f"• 网盘累计上传：{data.uploaded_total} 组",
        ]
    )
    if data.rclone_enabled:
        lines.append(f"• 待确认上传：{data.pending_uploads} 组（其中上传失败 {data.upload_failed} 组）")
    if data.upload_queue is not None:
        lines.append(f"• 待上传队列：{data.upload_queue} 个")
    lines.extend(_render_bulk_resume(data.bulk_resume))
    lines.extend(["", _render_space(space, data.rclone_enabled)])

    folded: list[str] = []
    folded.extend(_render_recent_sources(data))
    folded.extend(_render_clone_lines(data.cloning))
    if folded:
        lines.extend(["", "<blockquote expandable>🔍 <b>明细</b>\n" + "\n".join(folded) + "</blockquote>"])
    return "\n".join(lines)
