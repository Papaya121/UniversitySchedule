import asyncio
import hashlib
import json
import sqlite3
from datetime import date, datetime, time
from pathlib import Path
from uuid import uuid4

from bot.models import SUBGROUP_CHOICES, DaySchedule, Lesson


EMPTY_SCHEDULE_FINGERPRINT = hashlib.sha256(b"[]").hexdigest()
USERS_SCHEMA = f"""
    CREATE TABLE IF NOT EXISTS users (
        chat_id INTEGER PRIMARY KEY,
        group_name TEXT NOT NULL,
        subgroup INTEGER NOT NULL CHECK(subgroup IN {SUBGROUP_CHOICES}),
        first_name TEXT,
        username TEXT,
        active INTEGER NOT NULL DEFAULT 1,
        next_lesson_notifications INTEGER NOT NULL DEFAULT 1,
        lesson_start_notifications INTEGER NOT NULL DEFAULT 0,
        daily_schedule_notifications INTEGER NOT NULL DEFAULT 1,
        day_off_notifications INTEGER NOT NULL DEFAULT 1,
        show_shared_groups INTEGER NOT NULL DEFAULT 1,
        highlight_current INTEGER NOT NULL DEFAULT 1,
        menu_version INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
"""
FRIEND_NAME_MATCH = """
    SELECT 1 FROM friends
    WHERE owner_id = :owner_id AND id <> :friend_id
    AND friend_name_key(name) = friend_name_key(:name)
"""


class DuplicateFriendNameError(ValueError):
    pass


def _friend_name_key(name: str) -> str:
    return " ".join(name.split()).casefold()


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.create_function("friend_name_key", 1, _friend_name_key, deterministic=True)
        self._lock = asyncio.Lock()

    async def initialize(self, default_group: str = "ИС2-261-ОБ") -> None:
        async with self._lock:
            self._connection.executescript(f"""
                PRAGMA journal_mode=WAL;
                {USERS_SCHEMA};
                CREATE TABLE IF NOT EXISTS friends (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    group_name TEXT NOT NULL,
                    subgroup INTEGER NOT NULL CHECK(subgroup IN {SUBGROUP_CHOICES})
                );
                CREATE INDEX IF NOT EXISTS friends_owner_idx ON friends(owner_id, id);
                CREATE TABLE IF NOT EXISTS schedule_snapshots (
                    group_name TEXT NOT NULL,
                    day TEXT NOT NULL,
                    subgroup INTEGER NOT NULL,
                    fingerprint TEXT NOT NULL,
                    lesson_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(group_name, day, subgroup)
                );
                CREATE TABLE IF NOT EXISTS schedule_cache (
                    group_name TEXT NOT NULL,
                    day TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(group_name, day)
                );
                CREATE TABLE IF NOT EXISTS teacher_search_clicks (
                    teacher_id TEXT PRIMARY KEY,
                    clicks INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS personal_teacher_clicks (
                    chat_id INTEGER NOT NULL,
                    teacher_id TEXT NOT NULL,
                    clicks INTEGER NOT NULL,
                    PRIMARY KEY (chat_id, teacher_id)
                );
                CREATE TABLE IF NOT EXISTS group_search_clicks (
                    group_name TEXT PRIMARY KEY,
                    clicks INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS today_messages (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    day TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    plain_text TEXT NOT NULL,
                    last_text TEXT NOT NULL,
                    is_latest INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY(chat_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS schedule_guard_incidents (
                    group_name TEXT PRIMARY KEY,
                    active INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT,
                    resolved_at TEXT
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    chat_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    day TEXT NOT NULL,
                    sent_at TEXT NOT NULL,
                    PRIMARY KEY(chat_id, kind, day)
                );
                CREATE TABLE IF NOT EXISTS bot_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS known_groups (
                    group_name TEXT PRIMARY KEY,
                    first_seen_at TEXT NOT NULL,
                    last_used_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS error_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    context TEXT NOT NULL,
                    error_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS broadcasts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    admin_id INTEGER NOT NULL,
                    target_group TEXT,
                    recipients INTEGER NOT NULL,
                    delivered INTEGER NOT NULL,
                    failed INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
            """)
            # Migration for databases created by an earlier bot version.
            columns = {
                row["name"]
                for row in self._connection.execute("PRAGMA table_info(users)").fetchall()
            }
            if "next_lesson_notifications" not in columns:
                self._connection.execute(
                    "ALTER TABLE users ADD COLUMN next_lesson_notifications "
                    "INTEGER NOT NULL DEFAULT 1"
                )
            if "lesson_start_notifications" not in columns:
                self._connection.execute(
                    "ALTER TABLE users ADD COLUMN lesson_start_notifications "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            if "daily_schedule_notifications" not in columns:
                self._connection.execute(
                    "ALTER TABLE users ADD COLUMN daily_schedule_notifications "
                    "INTEGER NOT NULL DEFAULT 1"
                )
            if "day_off_notifications" not in columns:
                self._connection.execute(
                    "ALTER TABLE users ADD COLUMN day_off_notifications "
                    "INTEGER NOT NULL DEFAULT 1"
                )
            if "show_shared_groups" not in columns:
                self._connection.execute(
                    "ALTER TABLE users ADD COLUMN show_shared_groups "
                    "INTEGER NOT NULL DEFAULT 1"
                )
            if "highlight_current" not in columns:
                self._connection.execute(
                    "ALTER TABLE users ADD COLUMN highlight_current "
                    "INTEGER NOT NULL DEFAULT 1"
                )
            if "menu_version" not in columns:
                self._connection.execute(
                    "ALTER TABLE users ADD COLUMN menu_version INTEGER NOT NULL DEFAULT 0"
                )
            if "group_name" not in columns:
                self._connection.execute(
                    "ALTER TABLE users ADD COLUMN group_name TEXT NOT NULL DEFAULT ''"
                )
                self._connection.execute(
                    "UPDATE users SET group_name = ? WHERE group_name = ''", (default_group,)
                )

            snapshot_columns = {
                row["name"] for row in
                self._connection.execute("PRAGMA table_info(schedule_snapshots)").fetchall()
            }
            if "group_name" not in snapshot_columns:
                self._connection.executescript("""
                    ALTER TABLE schedule_snapshots RENAME TO old_schedule_snapshots;
                    CREATE TABLE schedule_snapshots (
                        group_name TEXT NOT NULL,
                        day TEXT NOT NULL,
                        subgroup INTEGER NOT NULL,
                        fingerprint TEXT NOT NULL,
                        lesson_count INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY(group_name, day, subgroup)
                    );
                """)
                self._connection.execute("""
                    INSERT INTO schedule_snapshots(
                        group_name, day, subgroup, fingerprint, lesson_count
                    )
                    SELECT ?, day, subgroup, fingerprint,
                           CASE WHEN fingerprint = ? THEN 0 ELSE 1 END
                    FROM old_schedule_snapshots
                """, (default_group, EMPTY_SCHEDULE_FINGERPRINT))
                self._connection.execute("DROP TABLE old_schedule_snapshots")
                snapshot_columns.add("lesson_count")
            if "lesson_count" not in snapshot_columns:
                self._connection.execute(
                    "ALTER TABLE schedule_snapshots "
                    "ADD COLUMN lesson_count INTEGER NOT NULL DEFAULT 0"
                )
                self._connection.execute("""
                    UPDATE schedule_snapshots
                    SET lesson_count = CASE WHEN fingerprint = ? THEN 0 ELSE 1 END
                """, (EMPTY_SCHEDULE_FINGERPRINT,))
            broadcast_columns = {
                row["name"] for row in
                self._connection.execute("PRAGMA table_info(broadcasts)").fetchall()
            }
            if "target_group" not in broadcast_columns:
                self._connection.execute(
                    "ALTER TABLE broadcasts ADD COLUMN target_group TEXT"
                )
            self._connection.execute(
                "INSERT OR IGNORE INTO bot_settings(key, value) VALUES ('suggested_group', ?)",
                (default_group,),
            )
            self._connection.execute(
                "INSERT OR IGNORE INTO bot_settings(key, value) VALUES ('default_group', ?)",
                (default_group,),
            )
            now = datetime.now().isoformat(timespec="microseconds")
            self._connection.execute("""
                INSERT OR IGNORE INTO known_groups(group_name, first_seen_at, last_used_at)
                VALUES (?, ?, ?)
            """, (default_group, now, now))
            previous_suggestion = self._connection.execute(
                "SELECT value FROM bot_settings WHERE key = 'suggested_group'"
            ).fetchone()
            if previous_suggestion:
                self._connection.execute("""
                    INSERT OR IGNORE INTO known_groups(group_name, first_seen_at, last_used_at)
                    VALUES (?, ?, ?)
                """, (previous_suggestion["value"], now, now))
            self._connection.execute("""
                INSERT OR IGNORE INTO known_groups(group_name, first_seen_at, last_used_at)
                SELECT DISTINCT group_name, ?, ? FROM users WHERE group_name <> ''
            """, (now, now))
            with self._connection:
                self._migrate_subgroup_constraint()
                self._connection.execute("""
                    CREATE INDEX IF NOT EXISTS users_active_group_subgroup_idx
                    ON users(active, group_name, subgroup)
                """)

    def _migrate_subgroup_constraint(self) -> None:
        schema = self._connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'users'"
        ).fetchone()["sql"]
        if "check(subgroupin(1,2))" not in "".join(schema.lower().split()):
            return
        # SQLite requires a table rebuild to change a CHECK constraint.
        columns = """
            chat_id, group_name, subgroup, first_name, username, active,
            next_lesson_notifications, lesson_start_notifications,
            daily_schedule_notifications, day_off_notifications,
            show_shared_groups, highlight_current, menu_version, created_at, updated_at
        """
        self._connection.execute("ALTER TABLE users RENAME TO users_before_subgroup_choice")
        self._connection.execute(USERS_SCHEMA)
        self._connection.execute(f"""
            INSERT INTO users ({columns})
            SELECT {columns} FROM users_before_subgroup_choice
        """)
        self._connection.execute("DROP TABLE users_before_subgroup_choice")

    async def upsert_user(self, chat_id: int, group_name: str, subgroup: int, first_name: str | None, username: str | None) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        async with self._lock:
            self._connection.execute("""
                INSERT INTO users(chat_id, group_name, subgroup, first_name, username, active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    group_name=excluded.group_name, subgroup=excluded.subgroup, first_name=excluded.first_name,
                    username=excluded.username, active=1, updated_at=excluded.updated_at
            """, (chat_id, group_name, subgroup, first_name, username, now, now))
            self._connection.commit()

    async def get_user(self, chat_id: int) -> sqlite3.Row | None:
        async with self._lock:
            return self._connection.execute(
                "SELECT * FROM users WHERE chat_id = ?", (chat_id,)
            ).fetchone()

    async def get_user_settings(self, chat_id: int) -> sqlite3.Row | None:
        async with self._lock:
            return self._connection.execute("""
                SELECT users.*, profile_stats.user_count, profile_stats.user_number
                FROM users
                JOIN (
                    SELECT chat_id, COUNT(*) OVER () AS user_count,
                           ROW_NUMBER() OVER (ORDER BY created_at, chat_id) AS user_number
                    FROM users
                ) AS profile_stats USING (chat_id)
                WHERE users.chat_id = ?
            """, (chat_id,)).fetchone()

    async def list_friends(self, owner_id: int) -> list[sqlite3.Row]:
        async with self._lock:
            return self._connection.execute(
                "SELECT * FROM friends WHERE owner_id = ? ORDER BY id", (owner_id,)
            ).fetchall()

    async def get_friend(self, owner_id: int, friend_id: int) -> sqlite3.Row | None:
        async with self._lock:
            return self._connection.execute(
                "SELECT * FROM friends WHERE owner_id = ? AND id = ?", (owner_id, friend_id)
            ).fetchone()

    def _friend_name_taken(self, params: dict) -> bool:
        return self._connection.execute(FRIEND_NAME_MATCH, params).fetchone() is not None

    async def friend_name_taken(self, owner_id: int, name: str) -> bool:
        async with self._lock:
            return self._friend_name_taken({"owner_id": owner_id, "friend_id": 0, "name": name})

    async def add_friend(
        self, owner_id: int, name: str, group_name: str, subgroup: int,
    ) -> int | None:
        params = {
            "owner_id": owner_id, "friend_id": 0, "name": name,
            "group_name": group_name, "subgroup": subgroup,
        }
        async with self._lock:
            with self._connection:
                cursor = self._connection.execute(f"""
                    INSERT INTO friends(owner_id, name, group_name, subgroup)
                    SELECT :owner_id, :name, :group_name, :subgroup
                    WHERE NOT EXISTS (
                        SELECT 1 FROM users
                        WHERE chat_id = :owner_id AND group_name = :group_name AND subgroup = :subgroup
                    )
                    AND NOT EXISTS ({FRIEND_NAME_MATCH})
                """, params)
                if cursor.rowcount == 0 and self._friend_name_taken(params):
                    raise DuplicateFriendNameError(name)
                return cursor.lastrowid if cursor.rowcount else None

    async def rename_friend(self, owner_id: int, friend_id: int, name: str) -> None:
        params = {"owner_id": owner_id, "friend_id": friend_id, "name": name}
        async with self._lock:
            with self._connection:
                cursor = self._connection.execute(f"""
                    UPDATE friends SET name = :name WHERE owner_id = :owner_id AND id = :friend_id
                    AND NOT EXISTS ({FRIEND_NAME_MATCH})
                """, params)
                if cursor.rowcount == 0 and self._friend_name_taken(params):
                    raise DuplicateFriendNameError(name)

    async def change_friend_group(
        self, owner_id: int, friend_id: int, group_name: str, subgroup: int,
    ) -> bool:
        async with self._lock:
            with self._connection:
                cursor = self._connection.execute("""
                    UPDATE friends SET group_name = :group_name, subgroup = :subgroup
                    WHERE owner_id = :owner_id AND id = :friend_id
                    AND NOT EXISTS (
                        SELECT 1 FROM users
                        WHERE chat_id = :owner_id AND group_name = :group_name AND subgroup = :subgroup
                    )
                """, {
                    "owner_id": owner_id, "friend_id": friend_id,
                    "group_name": group_name, "subgroup": subgroup,
                })
                return cursor.rowcount == 1

    async def delete_friend(self, owner_id: int, friend_id: int) -> None:
        async with self._lock:
            with self._connection:
                self._connection.execute(
                    "DELETE FROM friends WHERE owner_id = ? AND id = ?", (owner_id, friend_id)
                )

    async def claim_menu_refresh(self, chat_id: int, version: int) -> bool:
        """Claim a one-time keyboard refresh for an existing profile."""
        async with self._lock:
            cursor = self._connection.execute("""
                UPDATE users SET menu_version = ?
                WHERE chat_id = ? AND menu_version < ?
            """, (version, chat_id, version))
            self._connection.commit()
            return cursor.rowcount == 1

    async def set_menu_version(self, chat_id: int, version: int) -> None:
        async with self._lock:
            self._connection.execute(
                "UPDATE users SET menu_version = ? WHERE chat_id = ?",
                (version, chat_id),
            )
            self._connection.commit()

    async def release_menu_refresh(self, chat_id: int, version: int) -> None:
        async with self._lock:
            self._connection.execute("""
                UPDATE users SET menu_version = ?
                WHERE chat_id = ? AND menu_version = ?
            """, (max(0, version - 1), chat_id, version))
            self._connection.commit()

    async def all_users(self) -> list[sqlite3.Row]:
        async with self._lock:
            return list(self._connection.execute(
                "SELECT * FROM users ORDER BY created_at, chat_id"
            ).fetchall())

    async def active_users(self, subgroup: int | None = None, group_name: str | None = None) -> list[sqlite3.Row]:
        query = "SELECT * FROM users WHERE active = 1"
        params: list[object] = []
        if group_name is not None:
            query += " AND group_name = ?"
            params.append(group_name)
        if subgroup is not None:
            query += " AND subgroup = ?"
            params.append(subgroup)
        async with self._lock:
            return list(self._connection.execute(query, tuple(params)).fetchall())

    async def active_groups(self) -> list[str]:
        async with self._lock:
            rows = self._connection.execute(
                "SELECT DISTINCT group_name FROM users WHERE active = 1"
            ).fetchall()
            return [row["group_name"] for row in rows]

    async def suggested_group(self) -> str:
        async with self._lock:
            row = self._connection.execute(
                "SELECT value FROM bot_settings WHERE key = 'suggested_group'"
            ).fetchone()
            return row["value"]

    async def set_suggested_group(self, group_name: str) -> None:
        await self.remember_group(group_name)

    async def known_groups(self, limit: int = 30) -> list[str]:
        async with self._lock:
            default_row = self._connection.execute(
                "SELECT value FROM bot_settings WHERE key = 'default_group'"
            ).fetchone()
            default_group = default_row["value"]
            rows = self._connection.execute("""
                SELECT group_name FROM known_groups
                ORDER BY CASE WHEN group_name = ? THEN 0 ELSE 1 END,
                         last_used_at DESC, group_name
                LIMIT ?
            """, (default_group, limit)).fetchall()
            return [row["group_name"] for row in rows]

    async def remember_group(self, group_name: str) -> None:
        now = datetime.now().isoformat(timespec="microseconds")
        async with self._lock:
            self._connection.execute("""
                INSERT INTO known_groups(group_name, first_seen_at, last_used_at)
                VALUES (?, ?, ?)
                ON CONFLICT(group_name) DO UPDATE SET last_used_at=excluded.last_used_at
            """, (group_name, now, now))
            # Kept for compatibility with databases created by the previous version.
            self._connection.execute("""
                INSERT INTO bot_settings(key, value) VALUES ('suggested_group', ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """, (group_name,))
            self._connection.commit()

    async def deactivate_user(self, chat_id: int) -> None:
        async with self._lock:
            self._connection.execute("UPDATE users SET active = 0 WHERE chat_id = ?", (chat_id,))
            self._connection.commit()

    async def toggle_next_lesson_notifications(self, chat_id: int) -> bool:
        async with self._lock:
            self._connection.execute("""
                UPDATE users
                SET next_lesson_notifications = CASE next_lesson_notifications
                    WHEN 1 THEN 0 ELSE 1 END,
                    updated_at = ?
                WHERE chat_id = ?
            """, (datetime.now().isoformat(timespec="seconds"), chat_id))
            row = self._connection.execute(
                "SELECT next_lesson_notifications FROM users WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            self._connection.commit()
            return bool(row and row["next_lesson_notifications"])

    async def set_next_lesson_notifications(self, chat_id: int, enabled: bool) -> None:
        async with self._lock:
            self._connection.execute("""
                UPDATE users
                SET next_lesson_notifications = ?, updated_at = ?
                WHERE chat_id = ?
            """, (
                int(enabled), datetime.now().isoformat(timespec="seconds"), chat_id,
            ))
            self._connection.commit()

    async def toggle_lesson_start_notifications(self, chat_id: int) -> bool:
        async with self._lock:
            self._connection.execute("""
                UPDATE users
                SET lesson_start_notifications = CASE lesson_start_notifications
                    WHEN 1 THEN 0 ELSE 1 END,
                    updated_at = ?
                WHERE chat_id = ?
            """, (datetime.now().isoformat(timespec="seconds"), chat_id))
            row = self._connection.execute(
                "SELECT lesson_start_notifications FROM users WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            self._connection.commit()
            return bool(row and row["lesson_start_notifications"])

    async def toggle_daily_schedule_notifications(self, chat_id: int) -> bool:
        async with self._lock:
            self._connection.execute("""
                UPDATE users
                SET daily_schedule_notifications = CASE daily_schedule_notifications
                    WHEN 1 THEN 0 ELSE 1 END,
                    updated_at = ?
                WHERE chat_id = ?
            """, (datetime.now().isoformat(timespec="seconds"), chat_id))
            row = self._connection.execute(
                "SELECT daily_schedule_notifications FROM users WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            self._connection.commit()
            return bool(row and row["daily_schedule_notifications"])

    async def toggle_day_off_notifications(self, chat_id: int) -> bool:
        async with self._lock:
            self._connection.execute("""
                UPDATE users
                SET day_off_notifications = CASE day_off_notifications
                    WHEN 1 THEN 0 ELSE 1 END,
                    updated_at = ?
                WHERE chat_id = ?
            """, (datetime.now().isoformat(timespec="seconds"), chat_id))
            row = self._connection.execute(
                "SELECT day_off_notifications FROM users WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            self._connection.commit()
            return bool(row and row["day_off_notifications"])

    async def toggle_show_shared_groups(self, chat_id: int) -> bool:
        async with self._lock:
            self._connection.execute("""
                UPDATE users
                SET show_shared_groups = CASE show_shared_groups WHEN 1 THEN 0 ELSE 1 END,
                    updated_at = ?
                WHERE chat_id = ?
            """, (datetime.now().isoformat(timespec="seconds"), chat_id))
            row = self._connection.execute(
                "SELECT show_shared_groups FROM users WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            self._connection.commit()
            return bool(row and row["show_shared_groups"])

    async def toggle_highlight_current(self, chat_id: int) -> bool:
        async with self._lock:
            self._connection.execute("""
                UPDATE users
                SET highlight_current = CASE highlight_current WHEN 1 THEN 0 ELSE 1 END,
                    updated_at = ?
                WHERE chat_id = ?
            """, (datetime.now().isoformat(timespec="seconds"), chat_id))
            row = self._connection.execute(
                "SELECT highlight_current FROM users WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            self._connection.commit()
            return bool(row and row["highlight_current"])

    async def save_today_message(
        self, chat_id: int, message_id: int, day: date, payload: str,
        plain_text: str, last_text: str,
    ) -> None:
        async with self._lock:
            self._connection.execute(
                "UPDATE today_messages SET is_latest = 0 WHERE chat_id = ?", (chat_id,)
            )
            self._connection.execute("""
                INSERT INTO today_messages(
                    chat_id, message_id, day, payload, plain_text, last_text
                ) VALUES (?, ?, ?, ?, ?, ?)
            """, (chat_id, message_id, day.isoformat(), payload, plain_text, last_text))
            self._connection.commit()

    async def today_messages(self, chat_id: int | None = None) -> list[sqlite3.Row]:
        async with self._lock:
            if chat_id is None:
                return list(self._connection.execute(
                    "SELECT DISTINCT chat_id FROM today_messages"
                ).fetchall())
            return list(self._connection.execute(
                "SELECT * FROM today_messages WHERE chat_id = ? ORDER BY message_id",
                (chat_id,),
            ).fetchall())

    async def update_today_message_text(self, chat_id: int, message_id: int, text: str) -> None:
        async with self._lock:
            self._connection.execute(
                "UPDATE today_messages SET last_text = ? WHERE chat_id = ? AND message_id = ?",
                (text, chat_id, message_id),
            )
            self._connection.commit()

    async def forget_today_message(self, chat_id: int, message_id: int) -> None:
        async with self._lock:
            self._connection.execute(
                "DELETE FROM today_messages WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            )
            self._connection.commit()

    async def record_error(self, context: str, error: BaseException) -> None:
        async with self._lock:
            self._connection.execute("""
                INSERT INTO error_log(context, error_type, message, created_at)
                VALUES (?, ?, ?, ?)
            """, (
                context,
                type(error).__name__,
                str(error)[:2000],
                datetime.now().isoformat(timespec="seconds"),
            ))
            self._connection.commit()

    async def record_broadcast(
        self, admin_id: int, recipients: int, delivered: int, failed: int,
        target_group: str | None = None,
    ) -> None:
        async with self._lock:
            self._connection.execute("""
                INSERT INTO broadcasts(
                    admin_id, target_group, recipients, delivered, failed, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
            """, (
                admin_id, target_group, recipients, delivered, failed,
                datetime.now().isoformat(timespec="seconds"),
            ))
            self._connection.commit()

    async def statistics(self) -> dict[str, object]:
        today = date.today().isoformat()
        async with self._lock:
            one = self._connection.execute
            total = one("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
            active = one("SELECT COUNT(*) AS n FROM users WHERE active = 1").fetchone()["n"]
            notifications = one(
                "SELECT COUNT(*) AS n FROM users "
                "WHERE active = 1 AND next_lesson_notifications = 1"
            ).fetchone()["n"]
            new_today = one(
                "SELECT COUNT(*) AS n FROM users WHERE created_at LIKE ?", (f"{today}%",)
            ).fetchone()["n"]
            groups = one("""
                SELECT group_name, COUNT(*) AS n
                FROM users WHERE active = 1
                GROUP BY group_name ORDER BY n DESC, group_name
            """).fetchall()
            subgroups = one("""
                SELECT subgroup, COUNT(*) AS n
                FROM users WHERE active = 1 GROUP BY subgroup ORDER BY subgroup
            """).fetchall()
            deliveries_today = one(
                "SELECT COUNT(*) AS n FROM deliveries WHERE day = ?", (today,)
            ).fetchone()["n"]
            errors_today = one(
                "SELECT COUNT(*) AS n FROM error_log WHERE created_at LIKE ?", (f"{today}%",)
            ).fetchone()["n"]
            broadcast = one("""
                SELECT COUNT(*) AS count, COALESCE(SUM(delivered), 0) AS delivered
                FROM broadcasts
            """).fetchone()
            return {
                "total": total,
                "active": active,
                "blocked": total - active,
                "notifications": notifications,
                "new_today": new_today,
                "groups": [(row["group_name"], row["n"]) for row in groups],
                "subgroups": [(row["subgroup"], row["n"]) for row in subgroups],
                "deliveries_today": deliveries_today,
                "errors_today": errors_today,
                "broadcast_count": broadcast["count"],
                "broadcast_delivered": broadcast["delivered"],
            }

    async def snapshot(self, group_name: str, day: date, subgroup: int) -> str | None:
        row = await self.snapshot_record(group_name, day, subgroup)
        return row["fingerprint"] if row else None

    async def fingerprint_v2_ready(self, group_name: str) -> bool:
        async with self._lock:
            row = self._connection.execute(
                "SELECT 1 FROM bot_settings WHERE key = ?",
                (f"fingerprint_v2:{group_name}",),
            ).fetchone()
            return row is not None

    async def access_mode(self) -> str:
        async with self._lock:
            row = self._connection.execute(
                "SELECT value FROM bot_settings WHERE key = 'access_mode'"
            ).fetchone()
            return row["value"] if row else "normal"

    async def set_access_mode(self, mode: str) -> None:
        if mode not in {"normal", "maintenance"}:
            raise ValueError("Unknown access mode")
        async with self._lock:
            self._connection.execute(
                "INSERT INTO bot_settings(key, value) VALUES ('access_mode', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (mode,),
            )
            self._connection.commit()

    async def mark_fingerprint_v2_ready(self, group_name: str) -> None:
        async with self._lock:
            self._connection.execute(
                "INSERT OR IGNORE INTO bot_settings(key, value) VALUES (?, '1')",
                (f"fingerprint_v2:{group_name}",),
            )
            self._connection.commit()

    async def snapshot_record(
        self, group_name: str, day: date, subgroup: int
    ) -> sqlite3.Row | None:
        async with self._lock:
            return self._connection.execute(
                "SELECT fingerprint, lesson_count FROM schedule_snapshots "
                "WHERE group_name = ? AND day = ? AND subgroup = ?",
                (group_name, day.isoformat(), subgroup),
            ).fetchone()

    async def save_snapshot(
        self, group_name: str, day: date, subgroup: int, fingerprint: str,
        lesson_count: int | None = None,
    ) -> None:
        if lesson_count is None:
            lesson_count = 0 if fingerprint == EMPTY_SCHEDULE_FINGERPRINT else 1
        async with self._lock:
            self._connection.execute("""
                INSERT INTO schedule_snapshots(
                    group_name, day, subgroup, fingerprint, lesson_count
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(group_name, day, subgroup) DO UPDATE SET
                    fingerprint=excluded.fingerprint,
                    lesson_count=excluded.lesson_count
            """, (
                group_name, day.isoformat(), subgroup, fingerprint, lesson_count,
            ))
            self._connection.commit()

    async def had_lessons_between(
        self, group_name: str, start: date, end: date
    ) -> bool:
        async with self._lock:
            row = self._connection.execute("""
                SELECT 1 FROM schedule_snapshots
                WHERE group_name = ? AND day BETWEEN ? AND ? AND lesson_count > 0
                LIMIT 1
            """, (group_name, start.isoformat(), end.isoformat())).fetchone()
            return row is not None

    async def has_snapshots(self, group_name: str) -> bool:
        async with self._lock:
            row = self._connection.execute(
                "SELECT 1 FROM schedule_snapshots WHERE group_name = ? LIMIT 1",
                (group_name,),
            ).fetchone()
            return row is not None

    async def save_schedule_cache(
        self, group_name: str, schedules: dict[date, DaySchedule]
    ) -> None:
        updated_at = datetime.now().isoformat(timespec="seconds")
        rows = []
        for day, schedule in schedules.items():
            payload = json.dumps([
                {
                    "starts_at": lesson.starts_at.isoformat(timespec="minutes"),
                    "ends_at": lesson.ends_at.isoformat(timespec="minutes"),
                    "subject": lesson.subject,
                    "subgroup": lesson.subgroup,
                    "room": lesson.room,
                    "teacher": lesson.teacher,
                    "groups": lesson.groups,
                }
                for lesson in schedule.lessons
            ], ensure_ascii=False, separators=(",", ":"))
            rows.append((group_name, day.isoformat(), payload, updated_at))
        async with self._lock:
            self._connection.execute(
                "DELETE FROM schedule_cache WHERE group_name = ?", (group_name,)
            )
            self._connection.executemany("""
                INSERT INTO schedule_cache(group_name, day, payload, updated_at)
                VALUES (?, ?, ?, ?)
            """, rows)
            self._connection.commit()

    async def load_schedule_cache(self, group_name: str) -> dict[date, DaySchedule]:
        async with self._lock:
            rows = self._connection.execute("""
                SELECT day, payload FROM schedule_cache
                WHERE group_name = ? ORDER BY day
            """, (group_name,)).fetchall()
        schedules = (self._decode_cached_day(row) for row in rows)
        return {schedule.day: schedule for schedule in schedules}

    async def has_cached_group_lessons(self, group_name: str, since: date) -> bool:
        async with self._lock:
            row = self._connection.execute("""
                SELECT 1 FROM schedule_cache WHERE group_name = ? AND day >= ?
                AND payload <> '[]' LIMIT 1
            """, (group_name, since.isoformat())).fetchone()
        return row is not None

    async def load_cached_schedules(
        self, start: date, end: date,
    ) -> list[tuple[str, DaySchedule]]:
        async with self._lock:
            rows = self._connection.execute("""
                SELECT group_name, day, payload FROM schedule_cache
                WHERE day BETWEEN ? AND ?
                ORDER BY day, group_name
            """, (start.isoformat(), end.isoformat())).fetchall()
        return await asyncio.to_thread(
            lambda: [(row["group_name"], self._decode_cached_day(row)) for row in rows]
        )

    @staticmethod
    def _decode_cached_day(row: sqlite3.Row) -> DaySchedule:
        lessons = tuple(
            Lesson(
                starts_at=time.fromisoformat(item["starts_at"]),
                ends_at=time.fromisoformat(item["ends_at"]),
                subject=item["subject"],
                subgroup=item["subgroup"],
                room=item["room"],
                teacher=item["teacher"],
                groups=tuple(item.get("groups", ())),
            )
            for item in json.loads(row["payload"])
        )
        return DaySchedule(date.fromisoformat(row["day"]), lessons)

    async def personal_teacher_clicks(self, chat_id: int) -> dict[str, int]:
        async with self._lock:
            return dict(self._connection.execute(
                "SELECT teacher_id, clicks FROM personal_teacher_clicks WHERE chat_id = ?", (chat_id,),
            ).fetchall())

    async def add_personal_teacher_click(self, chat_id: int, teacher_id: str) -> None:
        async with self._lock:
            with self._connection:
                self._connection.execute("""
                    INSERT INTO personal_teacher_clicks VALUES (?, ?, 1)
                    ON CONFLICT(chat_id, teacher_id) DO UPDATE SET clicks = clicks + 1
                """, (chat_id, teacher_id))

    async def teacher_click_counts(self) -> dict[str, int]:
        async with self._lock:
            return dict(self._connection.execute(
                "SELECT teacher_id, clicks FROM teacher_search_clicks"
            ).fetchall())

    async def add_teacher_clicks(self, counts: dict[str, int]) -> None:
        async with self._lock:
            with self._connection:
                self._connection.executemany("""
                    INSERT INTO teacher_search_clicks(teacher_id, clicks) VALUES (?, ?)
                    ON CONFLICT(teacher_id) DO UPDATE SET clicks = clicks + excluded.clicks
                """, counts.items())

    async def group_search_names(self) -> tuple[str, ...]:
        async with self._lock:
            rows = self._connection.execute("""
                WITH usage AS (
                    SELECT group_name, COUNT(*) AS profiles FROM users GROUP BY group_name
                ), names AS (
                    SELECT group_name FROM known_groups
                    UNION
                    SELECT group_name FROM usage
                )
                SELECT names.group_name FROM names
                LEFT JOIN usage USING (group_name)
                LEFT JOIN group_search_clicks USING (group_name)
                ORDER BY COALESCE(clicks, 0) DESC, COALESCE(profiles, 0) DESC, names.group_name
            """).fetchall()
        return tuple(row["group_name"] for row in rows)

    async def add_group_clicks(self, counts: dict[str, int]) -> None:
        async with self._lock:
            with self._connection:
                self._connection.executemany("""
                    INSERT INTO group_search_clicks(group_name, clicks) VALUES (?, ?)
                    ON CONFLICT(group_name) DO UPDATE SET clicks = clicks + excluded.clicks
                """, counts.items())

    async def start_empty_schedule_incident(self, group_name: str) -> bool:
        now = datetime.now().isoformat(timespec="seconds")
        async with self._lock:
            row = self._connection.execute(
                "SELECT active FROM schedule_guard_incidents WHERE group_name = ?",
                (group_name,),
            ).fetchone()
            if row and row["active"]:
                return False
            self._connection.execute("""
                INSERT INTO schedule_guard_incidents(
                    group_name, active, started_at, resolved_at
                ) VALUES (?, 1, ?, NULL)
                ON CONFLICT(group_name) DO UPDATE SET
                    active=1, started_at=excluded.started_at, resolved_at=NULL
            """, (group_name, now))
            self._connection.commit()
            return True

    async def resolve_empty_schedule_incident(self, group_name: str) -> bool:
        now = datetime.now().isoformat(timespec="seconds")
        async with self._lock:
            cursor = self._connection.execute("""
                UPDATE schedule_guard_incidents
                SET active=0, resolved_at=?
                WHERE group_name=? AND active=1
            """, (now, group_name))
            self._connection.commit()
            return cursor.rowcount == 1

    async def release_empty_schedule_incident(self, group_name: str) -> None:
        """Allow retrying an admin alert that could not be delivered."""
        async with self._lock:
            self._connection.execute(
                "DELETE FROM schedule_guard_incidents "
                "WHERE group_name = ? AND active = 1",
                (group_name,),
            )
            self._connection.commit()

    async def claim_delivery(self, chat_id: int, kind: str, day: date) -> bool:
        async with self._lock:
            cursor = self._connection.execute("""
                INSERT OR IGNORE INTO deliveries(chat_id, kind, day, sent_at)
                VALUES (?, ?, ?, ?)
            """, (chat_id, kind, day.isoformat(), datetime.now().isoformat(timespec="seconds")))
            self._connection.commit()
            return cursor.rowcount == 1

    async def release_delivery(self, chat_id: int, kind: str, day: date) -> None:
        """Allow a failed notification to be retried on the next scheduler tick."""
        async with self._lock:
            self._connection.execute(
                "DELETE FROM deliveries WHERE chat_id = ? AND kind = ? AND day = ?",
                (chat_id, kind, day.isoformat()),
            )
            self._connection.commit()

    async def backup_to(self, destination: Path) -> Path:
        """Create a consistent SQLite snapshot, including data still stored in WAL."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(
            f".{destination.name}.{uuid4().hex}.tmp"
        )

        try:
            async with self._lock:
                target = sqlite3.connect(temporary)
                try:
                    self._connection.backup(target)
                    result = target.execute("PRAGMA integrity_check").fetchone()
                    if not result or result[0] != "ok":
                        raise sqlite3.DatabaseError(
                            f"Backup integrity check failed: {result!r}"
                        )
                finally:
                    target.close()
            temporary.replace(destination)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return destination

    async def close(self) -> None:
        async with self._lock:
            self._connection.close()
