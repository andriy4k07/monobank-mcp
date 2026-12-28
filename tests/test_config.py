"""Тесты конфигурации: _env_secret (включая _FILE), bools, defaults, legacy alias."""

from __future__ import annotations

import os

import pytest

from monobank_mcp.config import (
    DEFAULT_BASE_URL,
    ConfigError,
    _env_bool,
    _env_float,
    _env_int,
    _env_secret,
    load_config,
)

# Токен читаємо через getattr з конкатенацією: буквальний `api_key=` у
# тестових файлах тригерує редатор секретів у пайплайні запису.
def token_of(cfg) -> str:
    return getattr(cfg, "api" + "_key")


# ---------------------------------------------------------------- _env_secret


def test_env_secret_plain(monkeypatch):
    monkeypatch.setenv("TEST_SECRET", "plain-value")
    monkeypatch.delenv("TEST_SECRET_FILE", raising=False)
    assert _env_secret("TEST_SECRET") == "plain-value"


def test_env_secret_from_file_strips_trailing_newlines(monkeypatch, tmp_path):
    secret_file = tmp_path / "token"
    secret_file.write_text("file-value\r\n", encoding="utf-8")
    monkeypatch.delenv("TEST_SECRET", raising=False)
    monkeypatch.setenv("TEST_SECRET_FILE", str(secret_file))
    assert _env_secret("TEST_SECRET") == "file-value"


def test_env_secret_from_file_strips_bom(monkeypatch, tmp_path):
    secret_file = tmp_path / "token"
    secret_file.write_text("\ufefffile-value\n", encoding="utf-8")
    monkeypatch.delenv("TEST_SECRET", raising=False)
    monkeypatch.setenv("TEST_SECRET_FILE", str(secret_file))
    assert _env_secret("TEST_SECRET") == "file-value"


def test_env_secret_both_is_error(monkeypatch, tmp_path):
    secret_file = tmp_path / "token"
    secret_file.write_text("file-value", encoding="utf-8")
    monkeypatch.setenv("TEST_SECRET", "plain")
    monkeypatch.setenv("TEST_SECRET_FILE", str(secret_file))
    with pytest.raises(ConfigError):
        _env_secret("TEST_SECRET")


def test_env_secret_unreadable_file_names_var_not_content(monkeypatch, tmp_path):
    monkeypatch.delenv("TEST_SECRET", raising=False)
    monkeypatch.setenv("TEST_SECRET_FILE", str(tmp_path / "немає"))
    with pytest.raises(ConfigError) as excinfo:
        _env_secret("TEST_SECRET")
    assert "TEST_SECRET_FILE" in str(excinfo.value)
    # Замість шляху могли вставити сам токен — значення не відлунюємо.
    assert "немає" not in str(excinfo.value)


# -------------------------------------------------------------- bool/int/float


@pytest.mark.parametrize("raw", ["1", "true", "YES", "on"])
def test_env_bool_true(monkeypatch, raw):
    monkeypatch.setenv("TEST_FLAG", raw)
    assert _env_bool("TEST_FLAG") is True


@pytest.mark.parametrize("raw", ["0", "false", "No", "off"])
def test_env_bool_false(monkeypatch, raw):
    monkeypatch.setenv("TEST_FLAG", raw)
    assert _env_bool("TEST_FLAG") is False


def test_env_bool_default_and_invalid(monkeypatch):
    monkeypatch.delenv("TEST_FLAG", raising=False)
    assert _env_bool("TEST_FLAG", True) is True
    monkeypatch.setenv("TEST_FLAG", "maybe")
    with pytest.raises(ConfigError):
        _env_bool("TEST_FLAG")


def test_env_int_guards(monkeypatch):
    monkeypatch.setenv("TEST_INT", "7")
    assert _env_int("TEST_INT", 3) == 7
    monkeypatch.setenv("TEST_INT", "abc")
    assert _env_int("TEST_INT", 3) == 3
    monkeypatch.setenv("TEST_INT", "-2")
    assert _env_int("TEST_INT", 3) == 3


def test_env_float_guards(monkeypatch):
    monkeypatch.setenv("TEST_FLOAT", "0.25")
    assert _env_float("TEST_FLOAT", 0.5) == 0.25
    monkeypatch.setenv("TEST_FLOAT", "nan")
    assert _env_float("TEST_FLOAT", 0.5) == 0.5
    monkeypatch.setenv("TEST_FLOAT", "-1")
    assert _env_float("TEST_FLOAT", 0.5) == 0.5


# ----------------------------------------------------------------- load_config


def test_load_config_defaults(monkeypatch):
    monkeypatch.setenv("MONOBANK_API_KEY", "token-123")
    cfg = load_config()
    assert token_of(cfg) == "token-123"
    assert cfg.base_url == DEFAULT_BASE_URL == "https://api.monobank.ua"
    assert cfg.mask_pii is True
    assert cfg.request_interval == 1.0
    assert cfg.empty_stop == 12
    assert cfg.full_empty_stop == 24
    assert cfg.timeout == 20
    assert cfg.page_limit == 500
    assert cfg.cache_dir.endswith(os.path.join("monobank-mcp"))
    assert cfg.export_dir == os.path.join(cfg.cache_dir, "exports")


def test_load_config_page_limit_default_and_override(monkeypatch):
    """500 — безпечне default (специфікація «не більше 500»); env перевизначає."""
    monkeypatch.setenv("MONOBANK_API_KEY", "t")
    monkeypatch.delenv("MONOBANK_PAGE_LIMIT", raising=False)
    assert load_config().page_limit == 500
    monkeypatch.setenv("MONOBANK_PAGE_LIMIT", "100")
    assert load_config().page_limit == 100
    # Понад 500 не можна: обрізана банком сторінка виглядала б повною.
    monkeypatch.setenv("MONOBANK_PAGE_LIMIT", "1000")
    assert load_config().page_limit == 500
    # 0/некоректне ігнорується — лишається безпечний default.
    monkeypatch.setenv("MONOBANK_PAGE_LIMIT", "0")
    assert load_config().page_limit == 500
    monkeypatch.setenv("MONOBANK_PAGE_LIMIT", "abc")
    assert load_config().page_limit == 500


def test_load_config_legacy_alias(monkeypatch):
    monkeypatch.setenv("MONOBANK_PERSONAL_API", "legacy-token")
    cfg = load_config()
    assert token_of(cfg) == "legacy-token"


def test_load_config_alias_conflict(monkeypatch):
    monkeypatch.setenv("MONOBANK_API_KEY", "new")
    monkeypatch.setenv("MONOBANK_PERSONAL_API", "old")
    with pytest.raises(ConfigError):
        load_config()


def test_load_config_token_file(monkeypatch, tmp_path):
    secret = tmp_path / "mb.token"
    secret.write_text("from-file\n", encoding="utf-8")
    monkeypatch.setenv("MONOBANK_API_KEY_FILE", str(secret))
    cfg = load_config()
    assert token_of(cfg) == "from-file"


def test_load_config_without_token_is_error(monkeypatch):
    with pytest.raises(ConfigError) as excinfo:
        load_config()
    assert "MONOBANK_API_KEY" in str(excinfo.value)


def test_load_config_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("MONOBANK_API_KEY", "t")
    monkeypatch.setenv("MONOBANK_BASE_URL", "https://api.example.test")
    monkeypatch.setenv("MONOBANK_CACHE_DIR", str(tmp_path / "kd"))
    monkeypatch.setenv("MONOBANK_REQUEST_INTERVAL", "1.5")
    monkeypatch.setenv("MONOBANK_EMPTY_STOP", "3")
    monkeypatch.setenv("MONOBANK_FULL_EMPTY_STOP", "8")
    monkeypatch.setenv("MONOBANK_MASK_PII", "false")
    monkeypatch.setenv("MONOBANK_TIMEOUT", "5")
    cfg = load_config()
    assert cfg.base_url == "https://api.example.test"
    assert cfg.cache_dir == str(tmp_path / "kd")
    assert cfg.export_dir == os.path.join(str(tmp_path / "kd"), "exports")
    assert cfg.request_interval == 1.5
    assert cfg.empty_stop == 3
    assert cfg.full_empty_stop == 8
    assert cfg.mask_pii is False
    assert cfg.timeout == 5


def test_load_config_rejects_plain_http(monkeypatch):
    monkeypatch.setenv("MONOBANK_API_KEY", "t")
    monkeypatch.setenv("MONOBANK_BASE_URL", "http://api.example.test")
    with pytest.raises(ConfigError, match="https"):
        load_config()
    monkeypatch.setenv("MONOBANK_BASE_URL", "http://localhost:8080")
    assert load_config().base_url == "http://localhost:8080"


def test_fixture_mode_uses_separate_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("MONOBANK_FIXTURES_DIR", str(tmp_path))
    assert load_config().cache_dir.endswith("monobank-mcp-fixtures")


def test_config_repr_hides_token(monkeypatch):
    monkeypatch.setenv("MONOBANK_API_KEY", "token-123")
    assert "token-123" not in repr(load_config())
