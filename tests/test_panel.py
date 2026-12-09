import os
from pathlib import Path

import pytest

import panel


def test_set_env_writes_private_atomic_file(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    env_path.write_text("DISCORD_TOKEN=old-token\nOWNER_ID=123\n", encoding="utf-8")
    monkeypatch.setattr(panel, "ENV_PATH", env_path)
    monkeypatch.setattr(panel, "IS_WINDOWS", False)

    panel.set_env("DISCORD_TOKEN", "new-token")

    assert env_path.read_text(encoding="utf-8") == (
        "DISCORD_TOKEN=new-token\nOWNER_ID=123\n"
    )
    assert env_path.stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.glob(".env.*.tmp")) == []


def test_set_env_preserves_existing_file_when_atomic_replace_fails(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    original = "DISCORD_TOKEN=old-token\n"
    env_path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(panel, "ENV_PATH", env_path)
    monkeypatch.setattr(panel, "IS_WINDOWS", False)

    def fail_replace(source, destination):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(panel.os, "replace", fail_replace)

    with pytest.raises(OSError, match="simulated replace failure"):
        panel.set_env("DISCORD_TOKEN", "new-token")

    assert env_path.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob(".env.*.tmp")) == []
