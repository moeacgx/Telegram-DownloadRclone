"""自动上传和管理 Bot 手动上传共用的文件校验与告警。"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.error import HTTPError
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)


class UploadError(RuntimeError):
    """可直接写入数据库及发送到群组的错误摘要。"""

    category = ""


class StorageFullError(UploadError):
    category = "网盘空间不足"


class UploadPathError(UploadError):
    category = "找不到文件或目录"


class DriveAccessError(UploadError):
    """网盘访问故障可通过下一次成功访问确认恢复。"""

    category = "网盘访问异常"


class DriveAuthError(DriveAccessError):
    """网盘明确拒绝鉴权，或本地已无可用的续期凭据。"""

    category = "网盘登录鉴权失败"


def upload_error(exc: Exception, operation: str = "上传") -> UploadError:
    if isinstance(exc, UploadError):
        return exc
    if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
        return UploadPathError("本地文件或目录不存在，请检查下载目录")
    return UploadError(f"{operation}异常（{type(exc).__name__}）")


def parse_admin_ids(raw: str) -> list[int]:
    parts = re.split(r"[\s,;]+", raw.strip())
    return sorted({int(part) for part in parts if re.fullmatch(r"-?\d+", part)})


class UploadNotifier:
    def __init__(self, chat_id: Optional[int], topic_id: Optional[int]) -> None:
        if chat_id == 0:
            raise ValueError("NOTIFY_CHAT_ID 不能为 0")
        if topic_id is not None and (topic_id <= 0 or chat_id is None or chat_id >= 0):
            raise ValueError("指定话题时，请填写负数的 NOTIFY_CHAT_ID 和正数的 NOTIFY_TOPIC_ID")
        self.chat_id = chat_id
        self.topic_id = topic_id
        self._token = os.getenv("BOT_TOKEN", "").strip()
        self._admins = parse_admin_ids(os.getenv("ADMIN_USER_IDS", ""))
        if chat_id is not None and not self._token:
            raise ValueError("发送上传通知需要配置 BOT_TOKEN")

    @property
    def configured(self) -> bool:
        return bool(self._token and (self.chat_id or self._admins))

    @staticmethod
    def _post(request: Request) -> dict:
        try:
            with urlopen(request, timeout=15) as response:
                return json.load(response)
        except HTTPError as exc:
            with exc:
                if exc.code == 429:
                    return json.load(exc)
                return {"error_code": exc.code}

    async def _send(
        self, chat_id: int, text: str, topic_id: Optional[int] = None,
        parse_mode: Optional[str] = None,
    ) -> bool:
        payload = {"chat_id": chat_id, "text": text}
        if topic_id is not None:
            payload["message_thread_id"] = topic_id
        if parse_mode:
            payload["parse_mode"] = parse_mode
        request = Request(
            f"https://api.telegram.org/bot{self._token}/sendMessage",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(None, self._post, request)
            # 按 Telegram 明确给出的间隔重试一次。
            if result.get("error_code") == 429:
                delay = int(result.get("parameters", {}).get("retry_after", 0))
                if delay > 0:
                    await asyncio.sleep(delay)
                    result = await loop.run_in_executor(None, self._post, request)
            if result.get("ok"):
                return True
            logger.error("通知投递失败，Telegram 错误码=%s，话题 ID=%s", result.get("error_code"), topic_id)
        except Exception as exc:
            # 请求地址中含 Bot Token，不能直接记录异常文本。
            logger.error("通知投递异常：%s", type(exc).__name__)
        return False

    async def send(self, text: str, *, parse_mode: Optional[str] = None) -> bool:
        if not self._token:
            logger.error("未配置 BOT_TOKEN，无法发送网盘通知")
            return False
        if self.chat_id is not None:
            if await self._send(self.chat_id, text, self.topic_id, parse_mode):
                return True
            text = f"⚠️ 指定的通知目标投递失败，请检查群组、话题 ID 和发言权限。\n{text}"
        delivered = False
        for admin in self._admins:
            if admin > 0 and admin != self.chat_id:
                if await self._send(admin, text, parse_mode=parse_mode):
                    delivered = True
        if not delivered:
            logger.error("网盘通知未送达任何接收人")
        return delivered


def _html(value: object) -> str:
    return html.escape(str(value), quote=False)


def format_drive_failure(remote: str, error: UploadError) -> str:
    title = error.category or "网盘访问异常"
    icon = "🔐" if isinstance(error, DriveAuthError) else "⚠️"
    return (
        f"{icon} <b>{_html(title)}</b>\n"
        f"☁️ 网盘：<code>{_html(remote)}</code>\n"
        "恢复后会再次通知。待上传记录可通过 /status 查看。\n\n"
        f"<blockquote expandable>🧾 <b>错误详情</b>\n{_html(error)}</blockquote>"
    )


def format_upload_failure(
    title: str, date_str: object, seq: object, last_message_id: object, reason: str,
    file_names: Optional[list[str]] = None, *, retry_enabled: bool = True,
) -> str:
    if file_names:
        shown = file_names[:10]
        listing = "".join(f"\n• {_html(name)}" for name in shown)
        if len(file_names) > len(shown):
            listing += f"\n… 共 {len(file_names)} 个文件"
        files_block = f"\n📄 <b>文件清单</b>{listing}"
    else:
        files_block = "\n📄 <b>文件清单</b>\n（未取得完整文件清单）"
    retry = "已保留待补传记录，后续自动重试" if retry_enabled else "已保留记录，自动补传已关闭"
    return (
        f"❌ <b>网盘上传失败</b>\n"
        f"💥 原因：{_html(reason)}\n"
        f"📌 {_html(title)}\n"
        f"📅 日期：{_html(date_str)}\n"
        "\n"
        f"<blockquote expandable>🔍 <b>上传详情</b>\n"
        f"🧩 消息范围：{_html(seq)}–{_html(last_message_id)}"
        f"{files_block}\n"
        f"♻️ 补传状态：{retry}</blockquote>"
    )


def format_manual_upload_failure(source_id: object, reason: str) -> str:
    return (
        f"❌ <b>手动上传失败</b>\n"
        f"💥 原因：{_html(reason)}\n"
        f"📌 来源：{_html(source_id)}，请修复后重新发起上传。"
    )


@dataclass
class _Incident:
    notice: str
    pending: set[str] = field(default_factory=set)
    failures: int = 0
    sent_at: float = 0
    cleared_at: float = 0
    retry_at: float = 0

    @classmethod
    def restore(cls, item: dict) -> _Incident:
        pending = item["pending"]
        if not isinstance(pending, list) or not all(isinstance(t, str) for t in pending):
            raise ValueError("待校验任务格式错误")
        cleared_at = float(item["cleared_at"])
        if not pending and not cleared_at:
            raise ValueError("缺少恢复确认时间")
        return cls(
            notice=str(item["notice"]), pending=set(pending), failures=int(item["failures"]),
            sent_at=float(item["sent_at"]), cleared_at=cleared_at, retry_at=float(item["retry_at"]),
        )


class UploadAlerts:
    """同一网盘按故障原因合并，恢复时只认对应的成功证据。"""

    RECOVERY_DELAY = 5 * 60
    RETRY_DELAY = 5 * 60
    REMINDER_INTERVAL = 6 * 60 * 60
    STATE_PATH = Path("data/upload_alerts.json")

    def __init__(self, notifier: UploadNotifier, remote: str) -> None:
        self._notifier = notifier
        self._scope = {"remote": remote, "chat_id": notifier.chat_id, "topic_id": notifier.topic_id}
        self._changed = asyncio.Event()
        self._incidents: dict[str, _Incident] = {}
        try:
            saved = json.loads(self.STATE_PATH.read_text(encoding="utf-8"))
            if saved["scope"] == self._scope:
                for key, item in saved["incidents"].items():
                    try:
                        self._incidents[key] = _Incident.restore(item)
                    except (KeyError, TypeError, ValueError):
                        logger.warning("跳过损坏的网盘告警记录：%s", key)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            logger.exception("读取网盘告警状态失败")

    def _save(self) -> None:
        # 重新授权常需要重启容器，跨重启保留已通知的故障和待校验任务。
        data = {
            "scope": self._scope,
            "incidents": {
                key: {**vars(item), "pending": list(item.pending)}
                for key, item in self._incidents.items()
            },
        }
        tmp = self.STATE_PATH.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.STATE_PATH)
        except OSError:
            logger.exception("写入网盘告警状态失败，本次运行仍会合并通知")

    def require_access_check(self) -> None:
        # 鉴权和网络故障可能交替出现，期间不能宣布网盘已恢复访问。
        for category in (DriveAccessError.category, DriveAuthError.category):
            previous = self._incidents.get(category)
            if previous and previous.cleared_at:
                previous.pending.add("access")
                previous.cleared_at = 0

    def failed(self, error: UploadError, notice: str, task: Optional[str] = None) -> None:
        if not self._notifier.configured:
            return
        key = error.category or str(error)
        # 鉴权和访问故障可由巡检确认恢复。容量及路径故障必须等对应任务校验通过。
        if isinstance(error, DriveAccessError):
            task = "access"
            self.require_access_check()
        elif task is None:
            task = "write" if isinstance(error, StorageFullError) else "probe"
        item = self._incidents.setdefault(key, _Incident(notice))
        item.failures += 1
        item.pending.add(task)
        item.cleared_at = 0
        # 仅在再次失败时汇总，不定时重发已静默的旧故障。
        if not item.notice and time.time() - item.sent_at >= self.REMINDER_INTERVAL:
            item.notice = f"⚠️ <b>同类故障累计 {item.failures} 次</b>，最近一次详情如下。\n{notice}"
        self._save()
        self._changed.set()

    def confirmed(self, task: Optional[str] = None) -> None:
        resolved = {"access", "probe"} if task is None else {"access", "write", task}
        changed = False
        for item in self._incidents.values():
            if item.pending.isdisjoint(resolved):
                continue
            item.pending.difference_update(resolved)
            if not item.pending:
                item.cleared_at = time.time()
            changed = True
        if changed:
            self._save()

    async def watch(self) -> None:
        # 只有这个协程发送通知。Telegram 限流等待期间，上传仍可记录故障和校验结果。
        while True:
            self._changed.clear()
            for key, item in list(self._incidents.items()):
                try:
                    await self._deliver(key, item)
                except Exception:
                    logger.exception("处理网盘告警异常，将在下一轮重试")
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass

    async def _deliver(self, key: str, item: _Incident) -> None:
        now = time.time()
        if now < item.retry_at:
            return
        recovering = not item.pending and now >= item.cleared_at + self.RECOVERY_DELAY
        failures = item.failures
        if not recovering:
            if not item.notice or (not item.pending and item.retry_at):
                return
            text = item.notice
        else:
            if key == DriveAuthError.category:
                status = "网盘登录鉴权已恢复，待补传进度请查看 /status"
            elif key == DriveAccessError.category:
                status = "网盘访问已恢复，待补传进度请查看 /status"
            elif key == UploadPathError.category:
                status = "文件或目录访问已恢复，相关检查已通过"
            else:
                status = "上传已恢复，受影响的任务均已通过校验"
            text = (
                f"✅ <b>{status}</b>\n"
                f"☁️ 网盘：<code>{_html(self._scope['remote'])}</code>\n"
                f"此前故障：{_html(key)}\n"
                f"本次共记录 {item.failures} 次失败。"
            )
            if item.notice:
                text += "\n此前有故障提醒未能送达。"
        if not await self._notifier.send(text, parse_mode="HTML"):
            item.retry_at = time.time() + self.RETRY_DELAY
        elif not recovering:
            # 只有送达后才静默。之后同类失败仅累计次数和待校验任务。
            item.notice = ""
            item.sent_at = time.time()
            item.retry_at = 0
        elif item.failures == failures:
            del self._incidents[key]
        else:
            # 恢复消息发出期间已复发，保留新任务并重新提醒。
            item.failures -= failures
            item.sent_at = item.retry_at = 0
            item.notice = f"⚠️ <b>网盘故障再次发生</b>\n原因：{_html(key)}"
        self._save()


def _rclone_error(output: str, code: int, operation: str) -> UploadError:
    if "file_space_not_enough" in output:
        return StorageFullError("PikPak 返回空间不足（file_space_not_enough），请核对当前账号和可用空间")
    if "storage_quota_exceeded" in output or "storage quota exceeded" in output:
        return StorageFullError("网盘返回空间不足，请核对当前账号和可用空间")
    if "invalid_grant" in output or "invalid_refresh_token" in output:
        return DriveAuthError("网盘拒绝续期，请检查 rclone 授权")
    if "token expired and there's no refresh token" in output:
        return DriveAuthError("网盘授权已过期且缺少刷新令牌，请重新授权")
    if any(marker in output for marker in (
        "unauthenticated", "invalid_token", "401 unauthorized", "access_token_expired",
    )):
        return DriveAuthError("网盘拒绝了本次鉴权，请检查 rclone 登录状态")
    if "couldn't fetch token" in output or "token refresh failed" in output:
        return DriveAccessError("网盘令牌刷新失败，请检查网盘服务及网络连接")
    if code in (3, 4) or any(marker in output for marker in (
        "directory not found", "file not found", "object not found", "no such file",
        "directory_not_found", "file_not_found", "folder_not_found",
    )):
        return UploadPathError("找不到文件或目录，请核对本地和远端路径")
    if "too many requests" in output or "rate_limit_exceeded" in output:
        return DriveAccessError("网盘请求频率受限")
    if "quota exceeded" in output:
        return UploadError("网盘配额受限，请核对可用配额")
    if "timeout" in output or "timed out" in output:
        return DriveAccessError("连接网盘超时")
    return UploadError(f"rclone {operation}失败（退出码 {code}），详见服务日志")


async def _run_rclone(args: list[str], label: str, manifest: Optional[bytes] = None) -> bytes:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE if manifest is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if args[1] == "check" else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise DriveAccessError("无法启动 rclone，请检查程序路径和执行权限") from exc
    try:
        output, errors = await proc.communicate(manifest)
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    log = errors.decode(errors="replace").strip()
    if log and args[1] != "lsf":
        logger.info("%s", log)
    if proc.returncode:
        raise _rclone_error(log.lower(), proc.returncode, label)
    return output or b""


async def check_drive_access(executable: str, remote: str) -> None:
    # 实际访问网盘，交给 rclone 自动续期。仅列根目录第一层，丢弃目录名。
    args = [executable, "lsf", remote, "--dirs-only", "--max-depth", "1", "--retries", "1"]
    try:
        await asyncio.wait_for(_run_rclone(args, "网盘访问检查"), timeout=45)
    except asyncio.TimeoutError as exc:
        raise DriveAccessError("网盘访问检查超时，请检查网络连接") from exc
    except (DriveAccessError, StorageFullError, UploadPathError):
        raise
    except UploadError as exc:
        raise DriveAccessError(str(exc)) from exc


async def copy_and_check(
    executable: str, local_dir: Path, remote_dir: str, extra_args: list[str],
    files: Optional[list[Path]] = None, *, log_command: bool = False,
) -> None:
    """文件清单同时限制复制与核对范围，单条媒体不能带上同日的其他文件。"""
    if not re.match(r"^[A-Za-z0-9_-]+:", remote_dir):
        raise UploadError("远端路径无效，缺少 rclone 网盘名称")
    if not local_dir.is_dir():
        raise UploadPathError("本地目录缺失")
    if files is None:
        # 手动上传整个来源时跳过仍在下载的临时文件。
        selection = ["--exclude", ".tmp_*", "--exclude", "*.part"]
        manifest = None
    else:
        if not files or any(
            p.parent != local_dir or p.is_symlink() or not p.is_file() or not p.stat().st_size
            or "\n" in p.name or "\r" in p.name for p in files
        ):
            raise UploadPathError("本地文件缺失或为空")
        selection = ["--files-from-raw", "-"]
        manifest = "".join(f"{p.name}\n" for p in files).encode()

    for command, options, label in (
        ("copy", ["--create-empty-src-dirs", *extra_args], "上传"),
        ("check", ["--one-way", "--match", "-"], "校验"),
    ):
        args = [executable, command, str(local_dir), remote_dir, *selection, *options]
        if log_command:
            logger.info("rclone 命令：%s %s %s %s %s", executable, command, local_dir, remote_dir, " ".join(selection))
        output = await _run_rclone(args, label, manifest)
    if files is None:
        if not output.strip():
            raise UploadPathError("来源目录中没有可校验的文件")
        return
    matched = set(output.decode().splitlines())
    if any(path.name not in matched for path in files):
        raise UploadError("远端校验清单不完整，已保留本地文件")
