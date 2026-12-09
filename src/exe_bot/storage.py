"""Small SQLite persistence layer for user scripts, events, and access control."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
from typing import Iterator


_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
_SQLITE_MAX_INTEGER = (1 << 63) - 1


def _validate_discord_id(value: int, *, field: str = "Discord user ID") -> int:
    """Validate IDs before they reach SQLite's signed 64-bit INTEGER binding."""
    if type(value) is not int or not 0 < value <= _SQLITE_MAX_INTEGER:
        raise StorageError(
            f"{field} must be a positive integer no greater than {_SQLITE_MAX_INTEGER}."
        )
    return value


def _fsync_directory(directory: Path) -> None:
    """Persist directory-entry changes on POSIX filesystems."""
    if os.name != "posix":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(directory, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class StorageError(ValueError):
    """Raised when a stored item has an invalid name or cannot be found."""


class Database:
    def __init__(self, path: str = "data/exe.sqlite3") -> None:
        self.path = path if path == ":memory:" else str(Path(path).expanduser())
        if self.path != ":memory:":
            database_path = Path(self.path)
            database_path.parent.mkdir(parents=True, exist_ok=True)
            # Scripts and whitelist entries are sensitive application data. On
            # POSIX, create the DB as owner-only or tighten an existing file
            # before SQLite opens it. WAL/SHM sidecars inherit these permissions.
            if os.name == "posix":
                try:
                    descriptor = os.open(
                        self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                    )
                except FileExistsError:
                    os.chmod(self.path, 0o600)
                else:
                    os.close(descriptor)
        # One long-lived connection instead of connect/close on every call. It is
        # shared with worker threads (asyncio.to_thread), so access is serialised.
        self._lock = threading.RLock()
        self._closed = False
        self._connection = sqlite3.connect(self.path, timeout=5.0, check_same_thread=False)
        try:
            self._connection.row_factory = sqlite3.Row
            self._connection.execute("PRAGMA foreign_keys = ON")
            if self.path != ":memory:":
                # WAL + FULL: sync each committed transaction so a successful
                # write is durable across OS crashes and power loss.
                self._connection.execute("PRAGMA journal_mode = WAL")
                self._connection.execute("PRAGMA synchronous = FULL")
            self.initialize()
        except BaseException:
            self._connection.close()
            self._closed = True
            raise

    def close(self) -> None:
        """Close the shared connection once; safe for repeated shutdown calls."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._connection.close()

    def backup(self, destination: str | Path) -> Path:
        """Create an atomic, consistent SQLite snapshot, including active WAL data."""
        target = Path(destination).expanduser()
        if not str(destination).strip() or target.name in {"", ".", ".."}:
            raise StorageError("Backup destination must be a file path.")
        target.parent.mkdir(parents=True, exist_ok=True)
        if self.path != ":memory:" and target.resolve() == Path(self.path).expanduser().resolve():
            raise StorageError("Backup destination must not be the live database file.")
        if target.exists() and target.is_dir():
            raise StorageError("Backup destination must be a file, not a directory.")

        temporary_path: Path | None = None
        published = False
        with self._lock:
            if self._closed:
                raise StorageError("Database connection is closed.")
            try:
                # Create the temporary file beside the destination so os.replace
                # is atomic and never exposes a partially written backup.
                with tempfile.NamedTemporaryFile(
                    prefix=f".{target.name}.", suffix=".tmp",
                    dir=target.parent, delete=False,
                ) as temporary:
                    temporary_path = Path(temporary.name)

                backup_db = sqlite3.connect(str(temporary_path), timeout=5.0)
                try:
                    self._connection.backup(backup_db)
                    integrity = backup_db.execute("PRAGMA integrity_check").fetchone()
                    if integrity is None or integrity[0] != "ok":
                        raise sqlite3.DatabaseError("backup integrity check failed")
                finally:
                    backup_db.close()

                # Flush the completed database before publishing it. Then flush
                # the parent directory after the atomic rename so the new name is
                # durable across a host crash on filesystems that support fsync.
                with temporary_path.open("rb") as backup_file:
                    os.fsync(backup_file.fileno())
                os.replace(temporary_path, target)
                temporary_path = None
                published = True
                _fsync_directory(target.parent)
                return target
            except (OSError, sqlite3.Error) as exc:
                if published:
                    raise StorageError(
                        f"Backup was published at {target}, but its directory "
                        f"durability could not be confirmed: {exc}"
                    ) from exc
                raise StorageError(f"Could not create SQLite backup: {exc}") from exc
            finally:
                if temporary_path is not None:
                    try:
                        temporary_path.unlink(missing_ok=True)
                    except OSError:
                        pass

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._closed:
                raise StorageError("Database connection is closed.")
            connection = self._connection
            try:
                yield connection
                connection.commit()
            except BaseException:
                # Roll back even for process-level interruptions such as
                # KeyboardInterrupt; otherwise a later operation could commit
                # writes from the interrupted transaction.
                connection.rollback()
                raise

    def initialize(self) -> None:
        with self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS whitelist (
                    user_id INTEGER PRIMARY KEY CHECK (user_id > 0),
                    added_by INTEGER NOT NULL CHECK (added_by > 0),
                    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS scripts (
                    owner_id INTEGER NOT NULL CHECK (owner_id > 0),
                    name TEXT NOT NULL,
                    source TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (owner_id, name)
                );

                """
            )

    @staticmethod
    def _validate_name(name: str) -> str:
        if not _NAME_RE.fullmatch(name):
            raise StorageError(
                "Name must start with a letter and contain only letters, numbers, '_' or '-'."
            )
        return name

    def add_whitelist(self, user_id: int, added_by: int) -> bool:
        _validate_discord_id(user_id)
        _validate_discord_id(added_by, field="Added-by Discord user ID")
        with self._connect() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO whitelist (user_id, added_by) VALUES (?, ?)",
                (user_id, added_by),
            )
            return cursor.rowcount == 1

    def remove_whitelist(self, user_id: int) -> bool:
        _validate_discord_id(user_id)
        with self._connect() as db:
            cursor = db.execute("DELETE FROM whitelist WHERE user_id = ?", (user_id,))
            return cursor.rowcount == 1

    def list_whitelist(self) -> list[int]:
        with self._connect() as db:
            rows = db.execute("SELECT user_id FROM whitelist ORDER BY user_id").fetchall()
            return [int(row["user_id"]) for row in rows]

    def is_whitelisted(self, user_id: int) -> bool:
        _validate_discord_id(user_id)
        with self._connect() as db:
            row = db.execute(
                "SELECT 1 FROM whitelist WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            return row is not None

    def save_script(self, owner_id: int, name: str, source: str) -> None:
        self._validate_name(name)
        _validate_discord_id(owner_id, field="Owner Discord user ID")
        if not source.strip() or len(source) > 8000:
            raise StorageError("Script must contain between 1 and 8000 characters.")
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO scripts (owner_id, name, source, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(owner_id, name) DO UPDATE SET
                    source = excluded.source,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (owner_id, name, source),
            )

    def get_script(self, owner_id: int, name: str) -> str | None:
        _validate_discord_id(owner_id, field="Owner Discord user ID")
        self._validate_name(name)
        with self._connect() as db:
            row = db.execute(
                "SELECT source FROM scripts WHERE owner_id = ? AND name = ?",
                (owner_id, name),
            ).fetchone()
            return str(row["source"]) if row else None

    def list_scripts(self, owner_id: int) -> list[str]:
        _validate_discord_id(owner_id, field="Owner Discord user ID")
        with self._connect() as db:
            rows = db.execute(
                "SELECT name FROM scripts WHERE owner_id = ? ORDER BY name",
                (owner_id,),
            ).fetchall()
            return [str(row["name"]) for row in rows]

    def delete_script(self, owner_id: int, name: str) -> bool:
        _validate_discord_id(owner_id, field="Owner Discord user ID")
        self._validate_name(name)
        with self._connect() as db:
            cursor = db.execute(
                "DELETE FROM scripts WHERE owner_id = ? AND name = ?",
                (owner_id, name),
            )
            return cursor.rowcount == 1

