"""自动上传和管理 Bot 手动上传共用的文件校验与告警。"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
from pathlib import Path
from typing import Optional
from urllib.error import HTTPError
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)


class UploadError(RuntimeError):
    """可直接写入数据库及发送到群组的错误摘要。"""


class DriveAccessError(UploadError):
    """网盘本身无法访问，需要单独提醒。"""

    title = "⚠️ 网盘访问异常"


class DriveAuthError(DriveAccessError):
    """网盘明确拒绝鉴权，或本地已无可用的续期凭据。"""

    title = "🔐 网盘授权异常"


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
            # 网盘与文件告警可能紧接着发出，按 Telegram 明确给出的间隔重试一次。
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


def format_drive_failure(title: str, remote: str, reason: str, advice: str) -> str:
    return (
        f"<b>{_html(title)}</b>\n"
        f"☁️ 网盘：<code>{_html(remote)}</code>\n"
        f"💡 {_html(advice)}\n"
        "\n"
        f"<blockquote expandable>🧾 <b>错误详情</b>\n{_html(reason)}</blockquote>"
    )


def format_upload_failure(
    title: str, date_str: object, seq: object, last_message_id: object, reason: str,
    file_names: Optional[list[str]] = None,
) -> str:
    if file_names:
        shown = file_names[:10]
        listing = "".join(f"\n• {_html(name)}" for name in shown)
        if len(file_names) > len(shown):
            listing += f"\n… 共 {len(file_names)} 个文件"
        files_block = f"\n📄 <b>文件清单</b>{listing}"
    else:
        files_block = "\n📄 <b>文件清单</b>\n（本地未找到可上传的文件）"
    return (
        f"❌ <b>网盘上传失败</b>\n"
        f"📌 {_html(title)}\n"
        f"📅 日期：{_html(date_str)}\n"
        "\n"
        f"<blockquote expandable>🔍 <b>上传详情</b>\n"
        f"🧩 消息范围：{_html(seq)}–{_html(last_message_id)}"
        f"{files_block}\n"
        f"💥 原因：{_html(reason)}\n"
        f"♻️ 补传状态：已保留待补传记录，后续自动重试</blockquote>"
    )


def format_manual_upload_failure(source_id: object, reason: str) -> str:
    return (
        f"❌ <b>手动上传失败</b>\n"
        f"📌 来源：{_html(source_id)}\n"
        "\n"
        f"<blockquote expandable>🧾 <b>错误详情</b>\n{_html(reason)}</blockquote>"
    )


def _rclone_error(output: str, code: int, operation: str) -> UploadError:
    if "file_space_not_enough" in output:
        return UploadError("PikPak 返回空间不足（file_space_not_enough），请核对当前账号和可用空间")
    if "invalid_grant" in output or "invalid_refresh_token" in output:
        return DriveAuthError("网盘拒绝续期，请检查 rclone 授权")
    if "token expired and there's no refresh token" in output:
        return DriveAuthError("网盘授权已过期且缺少刷新令牌，请重新授权")
    if any(marker in output for marker in ("unauthenticated", "invalid_token", "401 unauthorized")):
        return DriveAuthError("网盘拒绝了本次鉴权，请检查 rclone 登录状态")
    if "couldn't fetch token" in output or "token refresh failed" in output:
        return DriveAccessError("网盘令牌刷新失败，请检查网盘服务及网络连接")
    if "directory not found" in output or "no such file" in output:
        return UploadError("找不到文件或目录，请核对本地和远端路径")
    if "quota exceeded" in output or "too many requests" in output:
        return UploadError("网盘配额或请求频率受限")
    if "timeout" in output or "timed out" in output:
        return UploadError("连接网盘超时")
    return UploadError(f"rclone {operation}失败（退出码 {code}），详见服务日志")


async def _run_rclone(args: list[str], label: str, manifest: Optional[bytes] = None) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE if manifest is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE if args[1] == "check" else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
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
    except OSError as exc:
        raise DriveAccessError("无法启动 rclone，请检查程序路径和执行权限") from exc
    except DriveAccessError:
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
        raise UploadError("本地目录缺失")
    if files is None:
        # 手动上传整个来源时跳过仍在下载的临时文件。
        selection = ["--exclude", ".tmp_*", "--exclude", "*.part"]
        manifest = None
    else:
        if not files or any(
            p.parent != local_dir or p.is_symlink() or not p.is_file() or not p.stat().st_size
            or "\n" in p.name or "\r" in p.name for p in files
        ):
            raise UploadError("本地文件缺失或为空")
        selection = ["--files-from-raw", "-"]
        manifest = "".join(f"{p.name}\n" for p in files).encode()

    check_args = ["--one-way"]
    if files is not None:
        check_args.extend(["--match", "-"])
    for command, options, label in (
        ("copy", ["--create-empty-src-dirs", *extra_args], "上传"),
        ("check", check_args, "校验"),
    ):
        args = [executable, command, str(local_dir), remote_dir, *selection, *options]
        if log_command:
            logger.info("rclone 命令：%s %s %s %s %s", executable, command, local_dir, remote_dir, " ".join(selection))
        output = await _run_rclone(args, label, manifest)
        if command == "check" and files is not None:
            matched = set(output.decode().splitlines())
            if any(path.name not in matched for path in files):
                raise UploadError("远端校验清单不完整，已保留本地文件")
