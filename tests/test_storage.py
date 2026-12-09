import pytest

from exe_bot.storage import Database, StorageError


@pytest.fixture
def database(tmp_path):
    db = Database(str(tmp_path / "exe.sqlite3"))
    yield db
    db.close()


def test_database_expands_home_directory_path(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    db = Database("~/exe.sqlite3")
    try:
        assert db.path == str(tmp_path / "exe.sqlite3")
        assert (tmp_path / "exe.sqlite3").is_file()
        db.save_script(123, "home_path", '@send("ok");')
        assert db.get_script(123, "home_path") == '@send("ok");'
    finally:
        db.close()


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX file permissions only")
def test_database_and_wal_files_are_owner_only(tmp_path):
    import os
    import stat

    path = tmp_path / "private.sqlite3"
    path.touch()
    path.chmod(0o644)

    db = Database(str(path))
    try:
        db.save_script(123, "private", "send(1)")
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        wal_path = tmp_path / "private.sqlite3-wal"
        assert wal_path.exists()
        assert stat.S_IMODE(wal_path.stat().st_mode) == 0o600
    finally:
        db.close()


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX file permissions only")
def test_backup_file_is_owner_only(database, tmp_path):
    import stat

    destination = tmp_path / "private-backup.sqlite3"
    database.save_script(123, "private", "send(1)")
    database.backup(destination)

    assert stat.S_IMODE(destination.stat().st_mode) == 0o600


def test_whitelist_add_list_and_remove(database):
    db = database
    assert db.add_whitelist(123, 456) is True
    assert db.add_whitelist(123, 456) is False
    assert db.is_whitelisted(123)
    assert db.list_whitelist() == [123]
    assert db.remove_whitelist(123) is True
    assert db.remove_whitelist(123) is False
    assert not db.is_whitelisted(123)


def test_scripts_are_isolated_by_owner(database):
    db = database
    db.save_script(100, "hello", 'send("hello")')
    db.save_script(200, "hello", 'send("different")')
    assert db.get_script(100, "hello") == 'send("hello")'
    assert db.get_script(200, "hello") == 'send("different")'
    assert db.list_scripts(100) == ["hello"]
    assert db.delete_script(100, "hello")
    assert db.get_script(100, "hello") is None
    assert db.get_script(200, "hello") == 'send("different")'


def test_script_save_updates_existing_name(database):
    db = database
    db.save_script(100, "hello", 'send("one")')
    db.save_script(100, "hello", 'send("two")')
    assert db.get_script(100, "hello") == 'send("two")'


def test_invalid_names_are_rejected(database):
    db = database
    with pytest.raises(StorageError, match="Name must start"):
        db.save_script(100, "../oops", 'send("no")')


def test_empty_script_is_rejected(database):
    db = database
    with pytest.raises(StorageError, match="between 1 and 8000"):
        db.save_script(100, "empty", "   ")


def test_connection_is_reused_and_usable_from_worker_threads(database):
    import threading

    db = database
    connection = db._connection
    db.add_whitelist(1, 2)
    assert db._connection is connection

    errors = []

    def work(index):
        try:
            db.save_script(10 + index, "s", "send(1)")
            assert db.list_scripts(10 + index) == ["s"]
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors


def test_failed_write_is_rolled_back(database):
    db = database
    with pytest.raises(StorageError):
        db.save_script(1, "bad name!", "x")
    db.add_whitelist(5, 1)
    assert db.list_whitelist() == [5]


def test_wal_mode_enabled_on_file_database(database):
    db = database
    assert db._connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_full_synchronous_mode_enabled_for_durable_commits(database):
    db = database
    # SQLite reports FULL as integer value 2.
    assert db._connection.execute("PRAGMA synchronous").fetchone()[0] == 2


def test_online_backup_contains_committed_wal_data_and_can_be_restored(database, tmp_path):
    db = database
    db.add_whitelist(123, 456)
    db.save_script(123, "welcome", '@send("hello")')

    backup_path = db.backup(tmp_path / "nested" / "exe-backup.sqlite3")

    assert backup_path.exists()
    restored = Database(str(backup_path))
    try:
        assert restored.is_whitelisted(123)
        assert restored.get_script(123, "welcome") == '@send("hello")'
        assert restored._connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        restored.close()


def test_backup_refuses_to_overwrite_live_database(database, tmp_path):
    db = database
    db.add_whitelist(123, 456)

    with pytest.raises(StorageError, match="must not be the live database"):
        db.backup(db.path)

    assert db.is_whitelisted(123)


def test_backup_replaces_existing_destination_atomically(database, tmp_path):
    db = database
    db.add_whitelist(123, 456)
    destination = tmp_path / "backup.sqlite3"
    destination.write_text("old invalid contents", encoding="utf-8")

    db.backup(destination)

    restored = Database(str(destination))
    try:
        assert restored.is_whitelisted(123)
    finally:
        restored.close()


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX directory fsync only")
def test_backup_fsyncs_file_and_parent_directory(database, tmp_path, monkeypatch):
    import os
    from exe_bot import storage

    real_fsync = os.fsync
    synced_descriptors = []

    def recording_fsync(descriptor):
        synced_descriptors.append(descriptor)
        return real_fsync(descriptor)

    monkeypatch.setattr(storage.os, "fsync", recording_fsync)
    destination = tmp_path / "durable-backup.sqlite3"
    database.save_script(123, "durable", "send(1)")

    database.backup(destination)

    # One fsync for the completed backup file and one for the parent directory.
    assert len(synced_descriptors) >= 2
    restored = Database(str(destination))
    try:
        assert restored.get_script(123, "durable") == "send(1)"
    finally:
        restored.close()


def test_database_close_is_idempotent(database):
    database.close()
    database.close()
    with pytest.raises(StorageError, match="connection is closed"):
        database.list_whitelist()


def test_database_initialization_failure_closes_connection(tmp_path, monkeypatch):
    from exe_bot.storage import Database

    original_initialize = Database.initialize
    captured = {}

    def fail_initialize(self):
        captured["connection"] = self._connection
        raise RuntimeError("initialization failed")

    monkeypatch.setattr(Database, "initialize", fail_initialize)
    with pytest.raises(RuntimeError, match="initialization failed"):
        Database(str(tmp_path / "broken.sqlite3"))
    import sqlite3
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        captured["connection"].execute("SELECT 1")
    monkeypatch.setattr(Database, "initialize", original_initialize)


def test_backup_and_close_are_serialized(database, tmp_path, monkeypatch):
    import threading
    from exe_bot import storage

    backup_sync_started = threading.Event()
    allow_backup_to_finish = threading.Event()
    close_finished = threading.Event()
    errors = []
    destination = tmp_path / "concurrent-backup.sqlite3"

    def pause_directory_sync(directory):
        backup_sync_started.set()
        if not allow_backup_to_finish.wait(timeout=3):
            raise TimeoutError("test did not release backup")

    monkeypatch.setattr(storage, "_fsync_directory", pause_directory_sync)

    def run_backup():
        try:
            database.backup(destination)
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    def run_close():
        try:
            database.close()
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)
        finally:
            close_finished.set()

    backup_thread = threading.Thread(target=run_backup)
    backup_thread.start()
    assert backup_sync_started.wait(timeout=2)

    close_thread = threading.Thread(target=run_close)
    close_thread.start()
    assert not close_finished.wait(timeout=0.1)

    allow_backup_to_finish.set()
    backup_thread.join(timeout=2)
    close_thread.join(timeout=2)

    assert not backup_thread.is_alive()
    assert not close_thread.is_alive()
    assert not errors
    assert destination.exists()
    with pytest.raises(StorageError, match="connection is closed"):
        database.backup(tmp_path / "after-close.sqlite3")


def test_transaction_rolls_back_on_keyboard_interrupt(database):
    with pytest.raises(KeyboardInterrupt):
        with database._connect() as connection:
            connection.execute(
                "INSERT INTO whitelist (user_id, added_by) VALUES (?, ?)",
                (987, 654),
            )
            raise KeyboardInterrupt()

    assert not database.is_whitelisted(987)
    assert database.add_whitelist(987, 654)
    assert database.is_whitelisted(987)


def test_backup_reports_published_file_when_directory_fsync_fails(
    database, tmp_path, monkeypatch
):
    from exe_bot import storage

    destination = tmp_path / "published-backup.sqlite3"
    database.save_script(321, "published", "send(1)")

    def fail_directory_sync(directory):
        raise OSError("directory sync unavailable")

    monkeypatch.setattr(storage, "_fsync_directory", fail_directory_sync)
    with pytest.raises(StorageError, match="Backup was published"):
        database.backup(destination)

    assert destination.exists()
    restored = Database(str(destination))
    try:
        assert restored.get_script(321, "published") == "send(1)"
    finally:
        restored.close()


def test_backup_failure_before_publish_preserves_existing_destination(
    database, tmp_path, monkeypatch
):
    from exe_bot import storage

    destination = tmp_path / "existing-backup.sqlite3"
    original_contents = b"previous backup must remain untouched"
    destination.write_bytes(original_contents)
    database.save_script(654, "new-data", "send(1)")

    def fail_file_sync(descriptor):
        raise OSError("disk sync failed before publication")

    monkeypatch.setattr(storage.os, "fsync", fail_file_sync)
    with pytest.raises(StorageError, match="Could not create SQLite backup"):
        database.backup(destination)

    assert destination.read_bytes() == original_contents
    assert list(tmp_path.glob(".existing-backup.sqlite3.*.tmp")) == []



@pytest.mark.parametrize("invalid_id", [0, -1, True, (1 << 63), "123"])
def test_whitelist_rejects_invalid_sqlite_user_ids(database, invalid_id):
    with pytest.raises(StorageError, match="positive integer"):
        database.add_whitelist(invalid_id, 456)
    with pytest.raises(StorageError, match="positive integer"):
        database.add_whitelist(123, invalid_id)
    with pytest.raises(StorageError, match="positive integer"):
        database.remove_whitelist(invalid_id)
    with pytest.raises(StorageError, match="positive integer"):
        database.is_whitelisted(invalid_id)


@pytest.mark.parametrize("invalid_id", [0, -1, True, (1 << 63), "123"])
def test_script_storage_rejects_invalid_owner_ids(database, invalid_id):
    with pytest.raises(StorageError, match="positive integer"):
        database.save_script(invalid_id, "safe", '@send("ok");')
    with pytest.raises(StorageError, match="positive integer"):
        database.get_script(invalid_id, "safe")
    with pytest.raises(StorageError, match="positive integer"):
        database.list_scripts(invalid_id)
    with pytest.raises(StorageError, match="positive integer"):
        database.delete_script(invalid_id, "safe")


def test_storage_accepts_largest_signed_sqlite_integer(database):
    maximum = (1 << 63) - 1
    database.add_whitelist(maximum, maximum)
    assert database.is_whitelisted(maximum)
    database.save_script(maximum, "max_id", '@send("ok");')
    assert database.get_script(maximum, "max_id") == '@send("ok");'
