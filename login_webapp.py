"""Small, dependency-free HTTP surface for the Telegram login Mini App."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import urllib.parse
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional


class MiniAppAuthError(ValueError):
    pass


class PublicLoginError(ValueError):
    """A reviewed, credential-free validation message safe for the Mini App."""


def verify_init_data(init_data: str, bot_token: str, *, now: Optional[int] = None) -> Dict[str, Any]:
    """Verify Telegram Mini App initData and return its signed user object."""
    try:
        pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        values: Dict[str, str] = {}
        for key, value in pairs:
            if key in values:
                raise MiniAppAuthError("invalid init data")
            values[key] = value
        supplied_hash = values.pop("hash")
        auth_date = int(values["auth_date"])
        data_check = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
        secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        expected = hmac.new(secret, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
        current = int(time.time() if now is None else now)
        if not hmac.compare_digest(expected, supplied_hash) or auth_date > current + 30 or current - auth_date > 300:
            raise MiniAppAuthError("invalid or expired init data")
        user = json.loads(values["user"])
        if not isinstance(user, dict) or type(user.get("id")) is not int:
            raise MiniAppAuthError("invalid user")
        return user
    except MiniAppAuthError:
        raise
    except Exception as exc:
        raise MiniAppAuthError("invalid init data") from exc


ApiHandler = Callable[[str, Dict[str, Any], Dict[str, Any]], Awaitable[Dict[str, Any]]]


class MiniAppHttpServer:
    def __init__(self, host: str, port: int, bot_token: str, admin_ids: set[int], handler: ApiHandler):
        self.host = host
        self.port = port
        self.bot_token = bot_token
        self.admin_ids = admin_ids
        self.handler = handler
        self.server: Optional[asyncio.AbstractServer] = None
        self.connections = set()
        self.html = (Path(__file__).with_name("login_webapp.html")).read_bytes()
        self.script = (Path(__file__).with_name("login_webapp.js")).read_bytes()

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._accept, self.host, self.port, limit=20_000)

    async def close(self) -> None:
        if self.server:
            self.server.close()
            connections = list(self.connections)
            for task in connections:
                task.cancel()
            await asyncio.gather(*connections, return_exceptions=True)
            await self.server.wait_closed()
            self.server = None

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self.connections.add(task)
        try:
            if self.server and self.server.is_serving():
                await self._respond(reader, writer)
        finally:
            self.connections.discard(task)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _respond(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        status, content_type, body = 500, "application/json; charset=utf-8", b'{"error":"request failed"}'
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            parts = line.decode("ascii", "strict").strip().split(" ", 2)
            if len(parts) != 3 or parts[2] != "HTTP/1.1":
                raise ValueError("bad request")
            method, target, _ = parts
            headers: Dict[str, str] = {}
            while True:
                raw = await asyncio.wait_for(reader.readline(), timeout=5)
                if raw in (b"\r\n", b"\n", b""):
                    break
                name, value = raw.decode("latin-1").split(":", 1)
                headers[name.strip().lower()] = value.strip()
            if method == "GET" and target.split("?", 1)[0] in {"/", "/login"}:
                status, content_type, body = 200, "text/html; charset=utf-8", self.html
            elif method == "GET" and target.split("?", 1)[0] == "/login_webapp.js":
                status, content_type, body = 200, "text/javascript; charset=utf-8", self.script
            elif method == "POST" and target.startswith("/api/"):
                length = int(headers.get("content-length", "0"))
                if length < 2 or length > 16_384:
                    raise ValueError("invalid request")
                payload = json.loads(await asyncio.wait_for(reader.readexactly(length), timeout=5))
                if not isinstance(payload, dict):
                    raise ValueError("invalid request")
                user = verify_init_data(headers.get("x-telegram-init-data", ""), self.bot_token)
                if int(user["id"]) not in self.admin_ids:
                    status, body = 403, b'{"error":"not authorized"}'
                else:
                    result = await self.handler(target.split("?", 1)[0], payload, user)
                    status, body = 200, json.dumps(result, separators=(",", ":")).encode("utf-8")
            else:
                status, body = 404, b'{"error":"not found"}'
        except MiniAppAuthError:
            status, body = 401, b'{"error":"session expired; reopen from the bot"}'
        except PublicLoginError as exc:
            status, body = 400, json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8")
        except asyncio.CancelledError:
            raise
        except Exception:
            # Deliberately do not log request data or exception text: bodies may contain credentials.
            status, body = 400, b'{"error":"request could not be processed"}'
        try:
            reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 500: "Internal Server Error"}.get(status, "Error")
            writer.write(
                f"HTTP/1.1 {status} {reason}\r\n"
                f"Content-Type: {content_type}\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Cache-Control: no-store, max-age=0\r\n"
                "Pragma: no-cache\r\n"
                "X-Content-Type-Options: nosniff\r\n"
                "Referrer-Policy: no-referrer\r\n"
                "Content-Security-Policy: default-src 'self'; script-src 'self' https://telegram.org; style-src 'self' 'unsafe-inline'; connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors https://web.telegram.org https://*.telegram.org\r\n"
                "Connection: close\r\n\r\n".encode("ascii") + body
            )
            await writer.drain()
        except Exception:
            pass
