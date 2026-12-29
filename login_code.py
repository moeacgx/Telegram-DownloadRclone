"""识别 Telegram 官方登录验证码消息并生成群通知文案。"""

from __future__ import annotations

import html
import re
from typing import Optional

TELEGRAM_SERVICE_CHAT_ID = 777000

_LOGIN_HINTS = (
    "code", "kod", "kode", "验证码", "驗證碼", "登录码", "登入代碼",
    "código", "codice", "код", "رمز", "کد", "코드", "コード", "รหัส",
    "đăng nhập", "कोड",
)
_COLON_CODE_RE = re.compile(r"[:：]\s*(\d{4,8})(?!\d)")
_CODE_WORD_RE = re.compile(
    r"(?:code|kod|kode|验证码|驗證碼|c[oó]digo|codice|код|رمز|کد|코드|コード|รหัส|कोड)"
    r"[^\d\n]{0,24}?(\d{4,8})(?!\d)",
    re.IGNORECASE,
)


def extract_login_code(text: str) -> Optional[str]:
    raw = (text or "").strip()
    if not raw:
        return None
    lowered = raw.casefold()
    if not any(hint in lowered for hint in _LOGIN_HINTS):
        return None
    for line in raw.splitlines()[:3]:
        match = _COLON_CODE_RE.search(line)
        if match:
            return match.group(1)
    match = _CODE_WORD_RE.search(raw)
    if match:
        return match.group(1)
    return None


def _html(value: object) -> str:
    return html.escape(str(value), quote=False)


def reverse_login_code(code: str) -> str:
    return str(code)[::-1]


def format_login_code_notice(code: str, raw_text: str, account_label: str) -> str:
    display_code = reverse_login_code(code)
    title = "🔐 <b>登录验证码（倒序）"
    if account_label:
        title += f" · {_html(account_label)}"
    title += "</b>"
    lines = [
        title,
        "📱 Telegram 官方通知",
        "",
        f"<blockquote>🔑 <b><code>{_html(display_code)}</code></b></blockquote>",
        "",
        "验证码已倒序发送，请<b>从右往左读取</b>后输入，<b>验证码有时效，请尽快使用</b>。",
        "⚠️ 不是本人操作请忽略，千万别把验证码告诉别人。",
    ]
    original = (raw_text or "").strip().replace(code, display_code)
    if original:
        if len(original) > 500:
            original = original[:500].rstrip() + "…"
        lines += [
            "",
            f"<blockquote expandable>📩 <b>官方消息原文</b>\n{_html(original)}</blockquote>",
        ]
    return "\n".join(lines)
