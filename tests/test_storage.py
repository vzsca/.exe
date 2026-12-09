import pytest

from exe_bot.storage import Database, StorageError


def test_whitelist_add_list_and_remove(tmp_path):
    db = Database(str(tmp_path / "exe.sqlite3"))
    assert db.add_whitelist(123, 456) is True
    assert db.add_whitelist(123, 456) is False
    assert db.is_whitelisted(123)
    assert db.list_whitelist() == [123]
    assert db.remove_whitelist(123) is True
    assert db.remove_whitelist(123) is False
    assert not db.is_whitelisted(123)


def test_scripts_are_isolated_by_owner(tmp_path):
    db = Database(str(tmp_path / "exe.sqlite3"))
    db.save_script(100, "hello", 'send("hello")')
    db.save_script(200, "hello", 'send("different")')
    assert db.get_script(100, "hello") == 'send("hello")'
    assert db.get_script(200, "hello") == 'send("different")'
    assert db.list_scripts(100) == ["hello"]
    assert db.delete_script(100, "hello")
    assert db.get_script(100, "hello") is None
    assert db.get_script(200, "hello") == 'send("different")'


def test_script_save_updates_existing_name(tmp_path):
    db = Database(str(tmp_path / "exe.sqlite3"))
    db.save_script(100, "hello", 'send("one")')
    db.save_script(100, "hello", 'send("two")')
    assert db.get_script(100, "hello") == 'send("two")'


def test_invalid_names_are_rejected(tmp_path):
    db = Database(str(tmp_path / "exe.sqlite3"))
    with pytest.raises(StorageError, match="Name must start"):
        db.save_script(100, "../oops", 'send("no")')


def test_empty_script_is_rejected(tmp_path):
    db = Database(str(tmp_path / "exe.sqlite3"))
    with pytest.raises(StorageError, match="between 1 and 8000"):
        db.save_script(100, "empty", "   ")


def test_connection_is_reused_and_usable_from_worker_threads(tmp_path):
    import threading

    db = Database(str(tmp_path / "exe.sqlite3"))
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


def test_failed_write_is_rolled_back(tmp_path):
    db = Database(str(tmp_path / "exe.sqlite3"))
    with pytest.raises(StorageError):
        db.save_script(1, "bad name!", "x")
    db.add_whitelist(5, 1)
    assert db.list_whitelist() == [5]


def test_wal_mode_enabled_on_file_database(tmp_path):
    db = Database(str(tmp_path / "exe.sqlite3"))
    assert db._connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    db.close()
