#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""SQLite 数据库（仅用于“来源管理 + 媒体组下载进度”）

本项目已移除旧的“推送/中转/标题润色”等逻辑，这里只保留：
- download_sources：下载来源（频道 / 超级群 Forum 话题）
- download_counters：同一来源同一日期的序号（001/002/...）
- download_groups：媒体组下载/上传状态（去重、进度、失败原因）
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

_CLONE_SCHEMA = 0x54474331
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
            CREATE TABLE IF NOT EXISTS clone_pending (
                source_id INTEGER NOT NULL REFERENCES download_sources(id) ON DELETE CASCADE,
                message_id INTEGER NOT NULL,
                group_key INTEGER NOT NULL,
                header_text TEXT,
                PRIMARY KEY(source_id, message_id)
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
