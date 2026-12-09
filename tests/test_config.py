import pytest

from exe_bot.config import _bounded_int, _positive_float, _positive_int


def test_script_timeout_accepts_five_minutes(monkeypatch):
    monkeypatch.setenv("SCRIPT_TIMEOUT_SECONDS", "300")
    assert _positive_float("SCRIPT_TIMEOUT_SECONDS", 60.0) == 300.0


def test_script_timeout_rejects_more_than_five_minutes(monkeypatch):
    monkeypatch.setenv("SCRIPT_TIMEOUT_SECONDS", "301")
    with pytest.raises(RuntimeError, match="at most 300"):
        _positive_float("SCRIPT_TIMEOUT_SECONDS", 60.0)


def test_action_budget_accepts_one_thousand(monkeypatch):
    monkeypatch.setenv("MAX_SCRIPT_ACTIONS", "1000")
    assert _positive_int("MAX_SCRIPT_ACTIONS", 20) == 1000


def test_action_budget_rejects_more_than_one_thousand(monkeypatch):
    monkeypatch.setenv("MAX_SCRIPT_ACTIONS", "1001")
    with pytest.raises(RuntimeError, match="between 1 and 1000"):
        _positive_int("MAX_SCRIPT_ACTIONS", 20)



def test_members_intent_is_disabled_by_default(monkeypatch):
    from exe_bot.config import load_settings

    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    monkeypatch.setenv("OWNER_ID", "123456789")
    monkeypatch.delenv("ENABLE_MEMBERS_INTENT", raising=False)
    assert load_settings().enable_members_intent is False


def test_members_intent_can_be_enabled_explicitly(monkeypatch):
    from exe_bot.config import load_settings

    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    monkeypatch.setenv("OWNER_ID", "123456789")
    monkeypatch.setenv("ENABLE_MEMBERS_INTENT", "true")
    assert load_settings().enable_members_intent is True


def test_members_intent_rejects_invalid_boolean(monkeypatch):
    from exe_bot.config import load_settings

    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    monkeypatch.setenv("OWNER_ID", "123456789")
    monkeypatch.setenv("ENABLE_MEMBERS_INTENT", "sometimes")
    with pytest.raises(RuntimeError, match="ENABLE_MEMBERS_INTENT must be a boolean"):
        load_settings()


def test_message_budget_defaults_to_ten_and_accepts_one_hundred(monkeypatch):
    monkeypatch.setenv("MAX_SCRIPT_MESSAGES", "100")
    assert _bounded_int("MAX_SCRIPT_MESSAGES", 10, 1, 100) == 100


def test_message_budget_rejects_values_outside_supported_range(monkeypatch):
    monkeypatch.setenv("MAX_SCRIPT_MESSAGES", "101")
    with pytest.raises(RuntimeError, match="between 1 and 100"):
        _bounded_int("MAX_SCRIPT_MESSAGES", 10, 1, 100)


def test_owner_id_accepts_maximum_sqlite_integer(monkeypatch):
    from exe_bot.config import load_settings

    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    monkeypatch.setenv("OWNER_ID", str((1 << 63) - 1))
    assert load_settings().owner_id == (1 << 63) - 1


def test_owner_id_rejects_value_above_sqlite_integer_range(monkeypatch):
    from exe_bot.config import load_settings

    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    monkeypatch.setenv("OWNER_ID", str(1 << 63))
    with pytest.raises(RuntimeError, match="OWNER_ID must be a positive Discord user ID"):
        load_settings()
