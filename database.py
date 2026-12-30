#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""SQLite 数据库（用于“来源管理 + 媒体组下载进度 + Telegram 账号管理”）

本项目已移除旧的“推送/中转/标题润色”等逻辑，这里只保留：
- download_sources：下载来源（频道 / 超级群 Forum 话题）
- download_counters：同一来源同一日期的序号（001/002/...）
- download_groups：媒体组下载/上传状态（去重、进度、失败原因）
- download_history：下载/上传历史快照（按时间窗口统计日报数据）
- tg_accounts：Telegram 账号信息与单活跃状态
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import stat
import struct
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_CLONE_SCHEMA = 0x54474332
_SIDECARS = ("-wal", "-shm", "-journal")


@contextmanager
def _upgrade_guard(path: Path):
    # 新版各入口共用启动锁。旧版不认识此锁，复制前仍须排他锁住 SQLite 的主库锁区。
    with Path(str(path) + ".upgrade.lock").open("a+b") as guard:
        if os.name == "nt":
            import msvcrt

            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _lock_sqlite_file(database) -> None:
    # PENDING、RESERVED 及全部 SHARED 字节。WAL 客户端也必须持有主库共享锁。
    if os.name == "nt":
        import msvcrt

        database.seek(0x40000000)
        msvcrt.locking(database.fileno(), msvcrt.LK_NBLCK, 512)
        database.seek(0)
    else:
        import fcntl

        if not hasattr(fcntl, "F_OFD_SETLK") or struct.calcsize("P") != 8:
            raise RuntimeError("当前平台不支持升级所需的独立文件描述符锁")
        lock = struct.pack("@hhqqi4x", fcntl.F_WRLCK, os.SEEK_SET, 0x40000000, 512, 0)
        fcntl.fcntl(database, fcntl.F_OFD_SETLK, lock)


def _file_state(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise RuntimeError(f"无法确认数据库文件唯一性：{path}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _copy_verified(source, destination: Path, size: int) -> None:
    expected = hashlib.sha256()
    with destination.open("xb") as output:
        while chunk := source.read(1024 * 1024):
            expected.update(chunk)
            output.write(chunk)
        output.flush()
        os.fsync(output.fileno())
    actual = hashlib.sha256()
    with destination.open("rb") as saved:
        while chunk := saved.read(1024 * 1024):
            actual.update(chunk)
        if saved.tell() != size or actual.digest() != expected.digest():
            raise RuntimeError(f"数据库备份校验失败：{destination.name}")


def _sync_directory(path: Path) -> None:
    if os.name == "posix":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _prepare_upgrade(path: Path):
    files = [path] + [Path(str(path) + suffix) for suffix in _SIDECARS]
    if _file_state(path) is None:
        if any(_file_state(sidecar) is not None for sidecar in files[1:]):
            raise RuntimeError("仅存在数据库附属文件，请先恢复主库")
        return True, None

    with path.open("r+b", buffering=0) as database:
        # 升级事务使用回滚日志模式，已提交的 user_version 位于主库头部。存在回滚日志时不信任头部。
        header = database.read(64)
        if (header.startswith(b"SQLite format 3\0") and header[60:64] == _CLONE_SCHEMA.to_bytes(4, "big")
                and _file_state(files[-1]) is None):
            return False, None
        _lock_sqlite_file(database)
        before = {item: _file_state(item) for item in files}
        if not os.path.samestat(os.fstat(database.fileno()), path.stat()):
            raise RuntimeError("数据库文件在加锁前已被替换")
        staging = Path(tempfile.mkdtemp(prefix=path.name + ".upgrade-", suffix=".partial", dir=str(path.parent)))
        database.seek(0)
        _copy_verified(database, staging / path.name, before[path][2])
        for item in files[1:]:
            if before[item] is not None:
                with item.open("rb") as source:
                    _copy_verified(source, staging / item.name, before[item][2])
        if before != {item: _file_state(item) for item in files}:
            raise RuntimeError("备份时数据库或附属文件发生变化")
        _sync_directory(staging)
        backup = staging.with_suffix(".backup")
        staging.rename(backup)
        _sync_directory(path.parent)
        logger.info("升级前数据库备份已校验：%s", backup)
    return True, before


class Database:
    def __init__(self, db_path: str = "data/aggregator.db"):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        if db_path == ":memory:":
            self._open(True)
            return
        path = Path(db_path)
        try:
            with _upgrade_guard(path):
                upgrade, snapshot = _prepare_upgrade(path)
                self._open(upgrade, snapshot)
        except (OSError, sqlite3.Error, RuntimeError) as exc:
            raise RuntimeError(f"数据库初始化已停止，请确认旧进程已退出、锁可用且备份空间充足：{exc}") from exc

    def _open(self, upgrade: bool, snapshot=None) -> None:
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA foreign_keys=ON")
            if upgrade:
                if snapshot and any(_file_state(item) != state for item, state in snapshot.items()):
                    raise RuntimeError("锁交接期间数据库发生变化，请停止其他进程后重试")
                if not snapshot and self.db_path != ":memory:" and Path(self.db_path).stat().st_size:
                    raise RuntimeError("创建数据库时发现其他进程已写入，请重试")
                self.conn.execute("PRAGMA locking_mode=EXCLUSIVE")
                mode = self.conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
                if self.db_path != ":memory:" and mode != "delete":
                    raise RuntimeError("无法取得数据库迁移所需的日志模式")
                self.conn.execute("PRAGMA synchronous=FULL")
                self.conn.execute("BEGIN EXCLUSIVE")
                if self.conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RuntimeError("数据库完整性检查未通过，已停止迁移")
                self._init_tables()
                self.conn.execute(f"PRAGMA user_version={_CLONE_SCHEMA}")
                self.conn.commit()
                self.conn.execute("PRAGMA locking_mode=NORMAL")
                self.conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            elif self.conn.execute("PRAGMA user_version").fetchone()[0] != _CLONE_SCHEMA:
                raise RuntimeError("数据库版本与主库头部不一致，已停止启动")
        except BaseException:
            self.conn.close()
            raise

        try:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA synchronous=NORMAL;")
            self.conn.execute("PRAGMA temp_store=MEMORY;")
            self.conn.execute("PRAGMA cache_size=-64000;")
            self.conn.execute("PRAGMA busy_timeout=30000;")
        except Exception as e:
            logger.warning(f"设置数据库优化参数失败: {e}")

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def _init_tables(self) -> None:
        cursor = self.conn.cursor()

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS forum_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL UNIQUE,
                title TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS download_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_type TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                topic_id INTEGER,
                topic_root_message_id INTEGER NOT NULL DEFAULT 0,
                display_title TEXT,
                is_active BOOLEAN DEFAULT 1,
                last_message_id INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(chat_id, topic_root_message_id)
            )
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS download_counters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id INTEGER NOT NULL,
                date TEXT NOT NULL,
                last_seq INTEGER DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(source_id, date),
                FOREIGN KEY (source_id) REFERENCES download_sources(id) ON DELETE CASCADE
            )
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS download_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id INTEGER NOT NULL,
                group_uid TEXT NOT NULL,
                date TEXT NOT NULL,
                seq INTEGER NOT NULL,
                last_message_id INTEGER NOT NULL,
                local_dir TEXT,
                remote_dir TEXT,
                status TEXT DEFAULT 'downloaded',
                error_message TEXT,
                downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                uploaded_at TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                local_deleted BOOLEAN DEFAULT 0,
                UNIQUE(source_id, group_uid),
                FOREIGN KEY (source_id) REFERENCES download_sources(id) ON DELETE CASCADE
            )
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS download_history (
                source_id INTEGER NOT NULL,
                group_uid TEXT NOT NULL,
                downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                uploaded_at TIMESTAMP,
                PRIMARY KEY (source_id, group_uid),
                FOREIGN KEY (source_id) REFERENCES download_sources(id) ON DELETE CASCADE
            )
            """
        )
        # 清理 download_groups 前保留历史下载/上传时间，旧库升级时把仍在的记录补进历史表。
        cursor.execute(
            """
            INSERT OR IGNORE INTO download_history (source_id, group_uid, downloaded_at, uploaded_at)
            SELECT source_id, group_uid, downloaded_at, uploaded_at
            FROM download_groups
            WHERE status != 'failed'
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS clone_pending (
                source_id INTEGER NOT NULL REFERENCES download_sources(id) ON DELETE CASCADE,
                message_id INTEGER NOT NULL,
                group_key INTEGER NOT NULL,
                header_text TEXT,
                PRIMARY KEY(source_id, message_id)
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS tg_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT,
                phone TEXT,
                username TEXT,
                user_id INTEGER,
                session_name TEXT NOT NULL UNIQUE,
                is_active BOOLEAN DEFAULT 0,
                status TEXT DEFAULT 'new',
                status_message TEXT,
                last_login_at TIMESTAMP,
                last_logout_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_clone_pending_group ON clone_pending(source_id, group_key)")
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS clone_origins (
                source_id INTEGER PRIMARY KEY REFERENCES download_sources(id) ON DELETE CASCADE,
                legacy_cursor INTEGER,
                start_id INTEGER
            )
            """
        )
        # 旧版游标可能来自实时消息。仅给没有起点记录的来源打标，不推断历史完整性。
        cursor.execute(
            "INSERT OR IGNORE INTO clone_origins(source_id, legacy_cursor) "
            "SELECT id, last_message_id FROM download_sources"
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS clone_isolation (
                source_id INTEGER NOT NULL REFERENCES download_sources(id) ON DELETE CASCADE,
                group_key INTEGER NOT NULL,
                PRIMARY KEY(source_id, group_key)
            )
            """
        )
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_download_sources_active ON download_sources(is_active)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_download_groups_source_id ON download_groups(source_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_download_groups_status ON download_groups(status)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_download_history_downloaded_at ON download_history(downloaded_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_download_history_uploaded_at ON download_history(uploaded_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tg_accounts_active ON tg_accounts(is_active)")

        # 兜底：将历史 download_sources.topic_root_message_id 的 NULL 归一化为 0
        cursor.execute("UPDATE download_sources SET topic_root_message_id=0 WHERE topic_root_message_id IS NULL")

        # 迁移：Forum 话题的 thread_id 应为 topic_id（t.me/c/.../<thread_id>/<msg_id>），
        # 历史上可能误把 “top_message(最新消息)” 写进 topic_root_message_id，导致 reply_to 失败。
        cursor.execute(
            """
            UPDATE download_sources
            SET topic_root_message_id=topic_id, updated_at=CURRENT_TIMESTAMP
            WHERE source_type='forum_topic'
              AND topic_id IS NOT NULL
              AND CAST(topic_id AS INTEGER) > 0
              AND CAST(topic_root_message_id AS INTEGER) != CAST(topic_id AS INTEGER)
              AND NOT EXISTS (
                SELECT 1 FROM download_sources d2
                WHERE d2.chat_id = download_sources.chat_id
                  AND CAST(d2.topic_root_message_id AS INTEGER) = CAST(download_sources.topic_id AS INTEGER)
                  AND d2.id != download_sources.id
              )
            """
        )

    def _row_to_tg_account_dict(self, row: sqlite3.Row) -> dict:
        return {
            "id": int(row["id"]),
            "label": row["label"],
            "phone": row["phone"],
            "username": row["username"],
            "user_id": row["user_id"],
            "session_name": str(row["session_name"]),
            "is_active": bool(row["is_active"]),
            "status": str(row["status"] or "new"),
            "status_message": row["status_message"],
            "last_login_at": row["last_login_at"],
            "last_logout_at": row["last_logout_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def create_tg_account(
        self,
        session_name: str,
        label: Optional[str] = None,
        phone: Optional[str] = None,
        username: Optional[str] = None,
        user_id: Optional[int] = None,
        is_active: bool = False,
        status: str = "new",
        status_message: Optional[str] = None,
        last_login_at=None,
        last_logout_at=None,
    ) -> int:
        cursor = self.conn.cursor()

        if is_active:
            cursor.execute("UPDATE tg_accounts SET is_active=0, updated_at=CURRENT_TIMESTAMP WHERE is_active=1")

        cursor.execute(
            """
            INSERT INTO tg_accounts (
                label, phone, username, user_id, session_name,
                is_active, status, status_message, last_login_at, last_logout_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                label,
                phone,
                username,
                user_id,
                str(session_name),
                1 if is_active else 0,
                str(status),
                status_message,
                last_login_at,
                last_logout_at,
            ),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def get_tg_account(self, account_id: int) -> Optional[dict]:
        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT
                id, label, phone, username, user_id, session_name,
                is_active, status, status_message, last_login_at,
                last_logout_at, created_at, updated_at
            FROM tg_accounts
            WHERE id=?
            LIMIT 1
            """,
            (int(account_id),),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return self._row_to_tg_account_dict(row)

    def get_tg_account_by_session_name(self, session_name: str) -> Optional[dict]:
        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT
                id, label, phone, username, user_id, session_name,
                is_active, status, status_message, last_login_at,
                last_logout_at, created_at, updated_at
            FROM tg_accounts
            WHERE session_name=?
            LIMIT 1
            """,
            (str(session_name),),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return self._row_to_tg_account_dict(row)

    def list_tg_accounts(self) -> list[dict]:
        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT
                id, label, phone, username, user_id, session_name,
                is_active, status, status_message, last_login_at,
                last_logout_at, created_at, updated_at
            FROM tg_accounts
            ORDER BY is_active DESC, id DESC
            """
        )
        return [self._row_to_tg_account_dict(row) for row in cursor.fetchall()]

    def update_tg_account(self, account_id: int, **fields) -> bool:
        allowed_fields = {
            "label",
            "phone",
            "username",
            "user_id",
            "session_name",
            "is_active",
            "status",
            "status_message",
            "last_login_at",
            "last_logout_at",
        }
        unknown_fields = set(fields) - allowed_fields
        if unknown_fields:
            raise ValueError(f"不支持更新的账号字段: {', '.join(sorted(unknown_fields))}")

        if not fields:
            return self.get_tg_account(account_id) is not None

        if "is_active" in fields and fields["is_active"]:
            remaining_fields = {k: v for k, v in fields.items() if k != "is_active"}
            cursor = self.conn.cursor()
            cursor.execute("SELECT id FROM tg_accounts WHERE id=? LIMIT 1", (int(account_id),))
            if not cursor.fetchone():
                return False
            cursor.execute("UPDATE tg_accounts SET is_active=0, updated_at=CURRENT_TIMESTAMP WHERE is_active=1")

            updates = ["is_active=1", "updated_at=CURRENT_TIMESTAMP"]
            values = []
            for key, value in remaining_fields.items():
                updates.append(f"{key}=?")
                values.append(value)
            values.append(int(account_id))
            cursor.execute(
                f"""
                UPDATE tg_accounts
                SET {", ".join(updates)}
                WHERE id=?
                """,
                tuple(values),
            )
            self.conn.commit()
            return cursor.rowcount > 0

        updates = []
        values = []
        for key, value in fields.items():
            updates.append(f"{key}=?")
            if key == "is_active":
                values.append(1 if value else 0)
            else:
                values.append(value)

        values.append(int(account_id))
        cursor = self.conn.cursor()
        cursor.execute(
            f"""
            UPDATE tg_accounts
            SET {", ".join(updates)}, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            tuple(values),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def set_active_tg_account(self, account_id: int) -> bool:
        cursor = self.conn.cursor()
        cursor.execute("SELECT id FROM tg_accounts WHERE id=? LIMIT 1", (int(account_id),))
        if not cursor.fetchone():
            return False

        cursor.execute("UPDATE tg_accounts SET is_active=0, updated_at=CURRENT_TIMESTAMP WHERE is_active=1")
        cursor.execute(
            """
            UPDATE tg_accounts
            SET is_active=1, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (int(account_id),),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def get_active_tg_account(self) -> Optional[dict]:
        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT
                id, label, phone, username, user_id, session_name,
                is_active, status, status_message, last_login_at,
                last_logout_at, created_at, updated_at
            FROM tg_accounts
            WHERE is_active=1
            ORDER BY id DESC
            LIMIT 1
            """
        )
        row = cursor.fetchone()
        if not row:
            return None
        return self._row_to_tg_account_dict(row)

    def delete_tg_account(self, account_id: int) -> bool:
        cursor = self.conn.cursor()
        cursor.execute("DELETE FROM tg_accounts WHERE id=?", (int(account_id),))
        self.conn.commit()
        return cursor.rowcount > 0

    # -------------------------
    # Forum groups
    # -------------------------

    def upsert_forum_group(self, chat_id: int, title: str) -> int:
        cursor = self.conn.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO forum_groups (chat_id, title) VALUES (?, ?)",
            (int(chat_id), str(title)),
        )
        cursor.execute(
            "UPDATE forum_groups SET title=?, updated_at=CURRENT_TIMESTAMP WHERE chat_id=?",
            (str(title), int(chat_id)),
        )
        self.conn.commit()

        cursor.execute("SELECT id FROM forum_groups WHERE chat_id=?", (int(chat_id),))
        row = cursor.fetchone()
        return int(row[0]) if row else 0

    def get_forum_group(self, group_id: int) -> Optional[dict]:
        cursor = self.conn.cursor()
        cursor.execute("SELECT id, chat_id, title FROM forum_groups WHERE id=?", (int(group_id),))
        r = cursor.fetchone()
        if not r:
            return None
        return {"id": int(r[0]), "chat_id": int(r[1]), "title": r[2]}

    def list_forum_groups(self) -> list:
        cursor = self.conn.cursor()
        cursor.execute("SELECT id, chat_id, title FROM forum_groups ORDER BY updated_at DESC, id DESC")
        rows = cursor.fetchall()
        return [{"id": int(r[0]), "chat_id": int(r[1]), "title": r[2]} for r in rows]

    def delete_forum_group(self, group_id: int) -> bool:
        cursor = self.conn.cursor()
        cursor.execute("DELETE FROM forum_groups WHERE id=?", (int(group_id),))
        self.conn.commit()
        return cursor.rowcount > 0

    # -------------------------
    # Sources
    # -------------------------

    def add_download_source(
        self,
        source_type: str,
        chat_id: int,
        display_title: str,
        topic_id: Optional[int] = None,
        topic_root_message_id: Optional[int] = None,
        is_active: bool = False,
    ) -> int:
        normalized_root_id = int(topic_root_message_id or 0)

        cursor = self.conn.cursor()
        cursor.execute(
            """
            INSERT OR IGNORE INTO download_sources
                (source_type, chat_id, topic_id, topic_root_message_id, display_title, is_active)
            VALUES
                (?, ?, ?, ?, ?, ?)
            """,
            (
                str(source_type),
                int(chat_id),
                int(topic_id) if topic_id is not None else None,
                int(normalized_root_id),
                str(display_title),
                1 if is_active else 0,
            ),
        )
        if cursor.rowcount == 1:
            cursor.execute("INSERT INTO clone_origins(source_id, start_id) VALUES (?, 1)", (cursor.lastrowid,))
        self.conn.commit()

        cursor.execute(
            "SELECT id FROM download_sources WHERE chat_id=? AND topic_root_message_id=?",
            (int(chat_id), int(normalized_root_id)),
        )
        row = cursor.fetchone()
        return int(row[0]) if row else 0

    def get_download_source(self, source_id: int) -> Optional[dict]:
        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT id, source_type, chat_id, topic_id, topic_root_message_id, display_title, is_active, last_message_id
            FROM download_sources
            WHERE id=?
            """,
            (int(source_id),),
        )
        r = cursor.fetchone()
        if not r:
            return None
        return {
            "id": int(r[0]),
            "source_type": str(r[1]),
            "chat_id": int(r[2]),
            "topic_id": r[3],
            "topic_root_message_id": int(r[4] or 0),
            "display_title": r[5],
            "is_active": bool(r[6]),
            "last_message_id": int(r[7] or 0),
        }

    def list_download_sources(self, active_only: bool = False) -> list:
        cursor = self.conn.cursor()
        if active_only:
            cursor.execute(
                """
                SELECT id, source_type, chat_id, topic_id, topic_root_message_id, display_title, is_active, last_message_id
                FROM download_sources
                WHERE is_active=1
                ORDER BY id DESC
                """
            )
        else:
            cursor.execute(
                """
                SELECT id, source_type, chat_id, topic_id, topic_root_message_id, display_title, is_active, last_message_id
                FROM download_sources
                ORDER BY id DESC
                """
            )
        rows = cursor.fetchall()
        return [
            {
                "id": int(r[0]),
                "source_type": str(r[1]),
                "chat_id": int(r[2]),
                "topic_id": r[3],
                "topic_root_message_id": int(r[4] or 0),
                "display_title": r[5],
                "is_active": bool(r[6]),
                "last_message_id": int(r[7] or 0),
            }
            for r in rows
        ]

    def set_download_source_active(self, source_id: int, is_active: bool) -> bool:
        cursor = self.conn.cursor()
        cursor.execute(
            """
            UPDATE download_sources
            SET is_active=?, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (1 if is_active else 0, int(source_id)),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def set_all_download_sources_active(self, is_active: bool) -> int:
        cursor = self.conn.cursor()
        cursor.execute(
            """
            UPDATE download_sources
            SET is_active=?, updated_at=CURRENT_TIMESTAMP
            """,
            (1 if is_active else 0,),
        )
        self.conn.commit()
        return int(cursor.rowcount or 0)

    def update_download_source_last_message(self, source_id: int, last_message_id: int) -> bool:
        cursor = self.conn.cursor()
        cursor.execute(
            """
            UPDATE download_sources
            SET last_message_id=CASE WHEN last_message_id < ? THEN ? ELSE last_message_id END,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (int(last_message_id), int(last_message_id), int(source_id)),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def set_download_source_last_message(self, source_id: int, last_message_id: int) -> bool:
        """强制设置 last_message_id（允许回退，用于从较小 ID 重新克隆）。"""
        cursor = self.conn.cursor()
        cursor.execute(
            """
            UPDATE download_sources
            SET last_message_id=?, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (int(last_message_id), int(source_id)),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def refresh_download_source_last_message_from_groups(self, source_id: Optional[int] = None) -> int:
        """从 download_groups 对账 last_message_id，避免异常中断导致进度落后。"""
        cursor = self.conn.cursor()
        if source_id is not None:
            cursor.execute(
                """
                SELECT MAX(last_message_id)
                FROM download_groups
                WHERE source_id=? AND status!='failed'
                """,
                (int(source_id),),
            )
            row = cursor.fetchone()
            max_id = int(row[0] or 0) if row else 0
            if max_id > 0:
                cursor.execute(
                    """
                    UPDATE download_sources
                    SET last_message_id=CASE WHEN last_message_id < ? THEN ? ELSE last_message_id END,
                        updated_at=CURRENT_TIMESTAMP
                    WHERE id=?
                    """,
                    (int(max_id), int(max_id), int(source_id)),
                )
            self.conn.commit()
            return int(max_id)

        cursor.execute(
            """
            SELECT source_id, MAX(last_message_id)
            FROM download_groups
            WHERE status!='failed'
            GROUP BY source_id
            """
        )
        rows = cursor.fetchall()
        for r in rows:
            sid = int(r[0])
            max_id = int(r[1] or 0)
            if max_id <= 0:
                continue
            cursor.execute(
                """
                UPDATE download_sources
                SET last_message_id=CASE WHEN last_message_id < ? THEN ? ELSE last_message_id END,
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (int(max_id), int(max_id), int(sid)),
            )
        self.conn.commit()
        return int(len(rows or []))

    def clone_origin(self, source_id: int) -> Optional[int]:
        row = self.conn.execute("SELECT start_id FROM clone_origins WHERE source_id=?", (source_id,)).fetchone()
        return row[0] if row else None

    def set_clone_origin(self, source_id: int, start_id: int) -> None:
        if not 1 <= start_id <= 2147483647:
            raise ValueError("请输入有效的正整数消息 ID")
        with self.conn:
            self.conn.execute(
                "INSERT INTO clone_origins(source_id, start_id) VALUES (?, ?) "
                "ON CONFLICT(source_id) DO UPDATE SET start_id=excluded.start_id",
                (source_id, start_id),
            )
            self.conn.execute(
                "UPDATE download_sources SET last_message_id=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (start_id - 1, source_id),
            )

    def queue_clone_message(self, source_id: int, message_id: int, group_key: int, header: Optional[str]) -> None:
        self.queue_clone_group(source_id, group_key, [message_id], header)

    def queue_clone_group(self, source_id: int, group_key: int, message_ids: list, header: Optional[str]) -> None:
        with self.conn:
            self.conn.executemany(
                "INSERT INTO clone_pending(source_id, message_id, group_key, header_text) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(source_id, message_id) DO NOTHING",
                [(source_id, message_id, group_key, header) for message_id in message_ids],
            )

    def clone_group_members(self, source_id: int, group_key: int) -> list:
        return self.conn.execute(
            "SELECT message_id, header_text FROM clone_pending WHERE source_id=? AND group_key=? ORDER BY message_id",
            (source_id, group_key),
        ).fetchall()

    def next_clone_group(self, source_id: int) -> list:
        return self.conn.execute(
            "SELECT message_id, header_text, group_key FROM clone_pending WHERE source_id=? AND group_key=("
            "SELECT p.group_key FROM clone_pending p WHERE p.source_id=? AND NOT EXISTS ("
            "SELECT 1 FROM clone_isolation i WHERE i.source_id=p.source_id AND i.group_key=p.group_key) "
            "ORDER BY p.message_id LIMIT 1) ORDER BY message_id",
            (source_id, source_id),
        ).fetchall()

    def isolated_clone_groups(self, source_id: int) -> list:
        return self.conn.execute(
            "SELECT MIN(p.message_id) FROM clone_pending p JOIN clone_isolation i USING(source_id, group_key) "
            "WHERE p.source_id=? GROUP BY p.group_key ORDER BY MIN(p.message_id)", (source_id,),
        ).fetchall()

    def clone_group_isolated(self, source_id: int, group_key: int) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM clone_isolation WHERE source_id=? AND group_key=?", (source_id, group_key),
        ).fetchone() is not None

    def isolate_clone_group(self, source_id: int, group_key: int, message_ids: list, header: Optional[str]) -> None:
        with self.conn:
            self.conn.executemany(
                "INSERT INTO clone_pending(source_id, message_id, group_key, header_text) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(source_id, message_id) DO UPDATE SET group_key=excluded.group_key",
                [(source_id, message_id, group_key, header) for message_id in message_ids],
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO clone_isolation(source_id, group_key) VALUES (?, ?)", (source_id, group_key),
            )

    def set_clone_isolation(self, source_id: int, message_id: int, isolated: bool) -> bool:
        with self.conn:
            row = self.conn.execute(
                "SELECT group_key FROM clone_pending WHERE source_id=? AND message_id=?", (source_id, message_id),
            ).fetchone()
            if not row:
                return False
            sql = ("INSERT OR IGNORE INTO clone_isolation(source_id, group_key) VALUES (?, ?)" if isolated else
                   "DELETE FROM clone_isolation WHERE source_id=? AND group_key=?")
            return self.conn.execute(sql, (source_id, row[0])).rowcount == 1

    def acknowledge_clone_group(
        self, source_id: int, group_key: int, message_ids: list, *, scanned_until: Optional[int] = None,
    ) -> bool:
        with self.conn:
            # 先取得写锁，避免核对成员后、删除队列前又有同组消息写入。
            self.conn.execute("BEGIN IMMEDIATE")
            current = [row[0] for row in self.clone_group_members(source_id, group_key)]
            if not current or current != message_ids or self.clone_group_isolated(source_id, group_key):
                return False
            if scanned_until is not None:
                if scanned_until not in current:
                    raise RuntimeError("历史扫描断点不属于当前媒体组")
                # 历史中可能整组不可见。该组仍待队列处理时，保留原断点以便中断后重扫。
                earlier = self.conn.execute(
                    "SELECT 1 FROM clone_pending p WHERE p.source_id=? AND p.message_id<=? AND p.group_key<>? "
                    "AND NOT EXISTS (SELECT 1 FROM clone_isolation i WHERE i.source_id=p.source_id "
                    "AND i.group_key=p.group_key) LIMIT 1",
                    (source_id, scanned_until, group_key),
                ).fetchone()
                if not earlier:
                    self.conn.execute(
                        "UPDATE download_sources SET last_message_id=MAX(COALESCE(last_message_id, 0), ?), "
                        "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (scanned_until, source_id),
                    )
            self.conn.execute(
                "DELETE FROM clone_pending WHERE source_id=? AND group_key=?", (source_id, group_key),
            )
            return True

    def set_download_source_display_title(self, source_id: int, display_title: str) -> bool:
        cursor = self.conn.cursor()
        cursor.execute(
            """
            UPDATE download_sources
            SET display_title=?, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (str(display_title), int(source_id)),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def delete_download_source(self, source_id: int) -> bool:
        cursor = self.conn.cursor()
        cursor.execute("DELETE FROM download_sources WHERE id=?", (int(source_id),))
        self.conn.commit()
        return cursor.rowcount > 0

    # -------------------------
    # Counters / groups
    # -------------------------

    def get_next_download_seq(self, source_id: int, date: str) -> int:
        """获取并递增某来源在某日期下的序号（从 1 开始）。"""
        with self.conn:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT last_seq FROM download_counters WHERE source_id=? AND date=?",
                (int(source_id), str(date)),
            )
            row = cursor.fetchone()
            if row is None:
                last_seq = 0
                cursor.execute(
                    "INSERT INTO download_counters (source_id, date, last_seq) VALUES (?, ?, 0)",
                    (int(source_id), str(date)),
                )
            else:
                last_seq = int(row[0] or 0)

            next_seq = last_seq + 1
            cursor.execute(
                """
                UPDATE download_counters
                SET last_seq=?, updated_at=CURRENT_TIMESTAMP
                WHERE source_id=? AND date=?
                """,
                (int(next_seq), int(source_id), str(date)),
            )
        return int(next_seq)

    def download_group_exists(self, source_id: int, group_uid: str) -> bool:
        cursor = self.conn.cursor()
        cursor.execute(
            # failed 允许重试，因此不算“已存在”
            "SELECT 1 FROM download_groups WHERE source_id=? AND group_uid=? AND status!='failed' LIMIT 1",
            (int(source_id), str(group_uid)),
        )
        return cursor.fetchone() is not None

    def add_download_group(
        self,
        source_id: int,
        group_uid: str,
        date: str,
        seq: int,
        last_message_id: int,
        local_dir: str,
        remote_dir: Optional[str],
        status: str = "downloaded",
        error_message: Optional[str] = None,
    ) -> bool:
        cursor = self.conn.cursor()
        cursor.execute(
            """
            INSERT INTO download_groups
                (source_id, group_uid, date, seq, last_message_id, local_dir, remote_dir, status, error_message)
            VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id, group_uid) DO UPDATE SET
                date=excluded.date,
                seq=excluded.seq,
                last_message_id=excluded.last_message_id,
                local_dir=excluded.local_dir,
                remote_dir=excluded.remote_dir,
                status=excluded.status,
                error_message=excluded.error_message,
                local_deleted=0,
                uploaded_at=NULL,
                updated_at=CURRENT_TIMESTAMP,
                downloaded_at=CASE
                    WHEN excluded.status='downloaded' THEN CURRENT_TIMESTAMP
                    ELSE download_groups.downloaded_at
                END
            """,
            (
                int(source_id),
                str(group_uid),
                str(date),
                int(seq),
                int(last_message_id),
                str(local_dir),
                remote_dir,
                str(status),
                str(error_message) if error_message is not None else None,
            ),
        )
        if str(status) == "downloaded":
            cursor.execute(
                """
                INSERT INTO download_history (source_id, group_uid, downloaded_at, uploaded_at)
                VALUES (?, ?, CURRENT_TIMESTAMP, NULL)
                ON CONFLICT(source_id, group_uid) DO UPDATE SET
                    downloaded_at=CURRENT_TIMESTAMP,
                    uploaded_at=NULL
                """,
                (int(source_id), str(group_uid)),
            )
        self.conn.commit()
        return cursor.rowcount > 0

    def list_pending_uploads(self) -> list:
        """本地下载完成和下载中断的记录都要保留，按最早记录优先补齐。"""
        rows = self.conn.execute(
            """
            SELECT source_id, group_uid
            FROM download_groups
            WHERE status IN ('downloaded', 'failed') AND remote_dir IS NOT NULL AND remote_dir != ''
            ORDER BY id
            """
        )
        return [dict(row) for row in rows]

    def mark_download_group_uploaded(
        self,
        source_id: int,
        group_uid: str,
        uploaded: bool,
        remote_dir: str,
        local_deleted: bool,
        error_message: Optional[str] = None,
    ) -> bool:
        cursor = self.conn.cursor()
        if uploaded:
            cursor.execute(
                """
                UPDATE download_groups
                SET status='uploaded', remote_dir=?, uploaded_at=CURRENT_TIMESTAMP, local_deleted=?,
                    error_message=NULL, updated_at=CURRENT_TIMESTAMP
                WHERE source_id=? AND group_uid=?
                """,
                (str(remote_dir), 1 if local_deleted else 0, int(source_id), str(group_uid)),
            )
            if cursor.rowcount > 0:
                cursor.execute(
                    """
                    INSERT INTO download_history (source_id, group_uid, uploaded_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(source_id, group_uid) DO UPDATE SET uploaded_at=CURRENT_TIMESTAMP
                    """,
                    (int(source_id), str(group_uid)),
                )
        else:
            cursor.execute(
                """
                UPDATE download_groups
                SET status='downloaded', remote_dir=?, local_deleted=?, error_message=?, updated_at=CURRENT_TIMESTAMP
                WHERE source_id=? AND group_uid=?
                """,
                (str(remote_dir), 1 if local_deleted else 0, error_message, int(source_id), str(group_uid)),
            )
        self.conn.commit()
        return cursor.rowcount > 0

    def mark_download_group_failed(self, source_id: int, group_uid: str, error_message: str) -> bool:
        cursor = self.conn.cursor()
        cursor.execute(
            """
            UPDATE download_groups
            SET status='failed', error_message=?, updated_at=CURRENT_TIMESTAMP
            WHERE source_id=? AND group_uid=?
            """,
            (str(error_message), int(source_id), str(group_uid)),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def count_download_groups_by_status(self, source_id: int) -> dict:
        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT status, COUNT(1) AS cnt,
                   SUM(CASE WHEN status='downloaded' AND remote_dir != '' THEN 1 ELSE 0 END) AS pending,
                   SUM(CASE WHEN status='downloaded' AND error_message != '' THEN 1 ELSE 0 END) AS upload_failed
            FROM download_groups
            WHERE source_id=?
            GROUP BY status
            """,
            (int(source_id),),
        )
        rows = cursor.fetchall()
        counts = {str(r[0]): int(r[1]) for r in rows}
        counts["total"] = int(sum(counts.values()))
        counts["pending_uploads"] = sum(int(row["pending"] or 0) for row in rows)
        counts["upload_failed"] = sum(int(row["upload_failed"] or 0) for row in rows)
        return counts

    def count_download_activity_since(self, cutoff_utc: str) -> dict:
        """按 UTC 时间窗口统计下载/上传媒体组数与活跃来源数。"""
        row = self.conn.execute(
            """
            SELECT
                COUNT(DISTINCT CASE WHEN downloaded_at >= ? THEN source_id END),
                COALESCE(SUM(CASE WHEN downloaded_at >= ? THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN uploaded_at IS NOT NULL AND uploaded_at >= ? THEN 1 ELSE 0 END), 0)
            FROM download_history
            """,
            (str(cutoff_utc), str(cutoff_utc), str(cutoff_utc)),
        ).fetchone()
        return {
            "active_sources": int(row[0] or 0),
            "downloaded": int(row[1] or 0),
            "uploaded": int(row[2] or 0),
        }

    def count_uploaded_history(self) -> int:
        row = self.conn.execute(
            "SELECT COUNT(1) FROM download_history WHERE uploaded_at IS NOT NULL"
        ).fetchone()
        return int(row[0] or 0)

    def list_recent_active_sources(self, cutoff_utc: str, limit: int = 15) -> list:
        """返回时间窗口内最近活跃的来源及下载组数，按最近下载时间倒序。"""
        rows = self.conn.execute(
            """
            SELECT s.id AS source_id, s.display_title AS display_title,
                   COUNT(1) AS groups, MAX(h.downloaded_at) AS latest_at
            FROM download_history h
            JOIN download_sources s ON s.id = h.source_id
            WHERE h.downloaded_at >= ?
            GROUP BY s.id, s.display_title
            ORDER BY latest_at DESC, groups DESC
            LIMIT ?
            """,
            (str(cutoff_utc), int(limit)),
        ).fetchall()
        return [
            {
                "source_id": int(row["source_id"]),
                "title": str(row["display_title"] or f"来源 {row['source_id']}"),
                "groups": int(row["groups"] or 0),
            }
            for row in rows
        ]

    def get_download_group(self, source_id: int, group_uid: str) -> Optional[dict]:
        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT source_id, group_uid, date, seq, last_message_id, local_dir, remote_dir, status, error_message, local_deleted
            FROM download_groups
            WHERE source_id=? AND group_uid=?
            LIMIT 1
            """,
            (int(source_id), str(group_uid)),
        )
        r = cursor.fetchone()
        if not r:
            return None
        return {
            "source_id": int(r[0]),
            "group_uid": str(r[1]),
            "date": str(r[2]),
            "seq": int(r[3]),
            "last_message_id": int(r[4] or 0),
            "local_dir": r[5],
            "remote_dir": r[6],
            "status": str(r[7]),
            "error_message": r[8],
            "local_deleted": bool(r[9]),
        }

    def delete_download_group(self, source_id: int, group_uid: str) -> bool:
        cursor = self.conn.cursor()
        cursor.execute(
            "DELETE FROM download_groups WHERE source_id = ? AND group_uid = ?",
            (int(source_id), str(group_uid)),
        )
        self.conn.commit()
        return int(getattr(cursor, "rowcount", 0) or 0) > 0
