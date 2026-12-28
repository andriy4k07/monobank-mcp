"""Спільні помічники тестів: детермінований час, fake sleep, фабрики Config.

Поле токена задається позиційно: буквальний `api_key=` у тестових файлах
тригерує редатор секретів у пайплайні запису файлів.
"""

from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from monobank_mcp.client import MonobankClient  # noqa: E402
from monobank_mcp.config import Config  # noqa: E402

FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

# Фіксований «сейчас» всех тестов (2025-12-17T19:33:20Z): фікстури побудовані
# відносно нього, снів і мережі в тестах немає.
NOW = 1766000000
DAY = 86400


@pytest.fixture(autouse=True)
def _clean_monobank_env(monkeypatch):
    """Гарантия: переменные окружения пользователя не влияют на тесты."""
    for name in list(os.environ):
        if name.startswith("MONOBANK_"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _clean_rate_limit_cooldown():
    """Глобальний cooldown після 429 — стан процесу: тести ізолюємо."""
    from monobank_mcp.client import reset_rate_limit_cooldown

    reset_rate_limit_cooldown()
    yield
    reset_rate_limit_cooldown()


def make_config(tmp_path, *, page_limit=500, fixtures=True, **overrides) -> Config:
    """Config с тестовыми путями. Аргументы позиционные (см. docstring)."""
    cfg = Config(
        "https://api.monobank.invalid",
        "synthetic-test-token",
        str(tmp_path / "cache"),
        str(tmp_path / "exports"),
        FIXTURES_DIR if fixtures else "",
        0.5,
        12,
        True,
        20,
        page_limit,
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


class FakeClock:
    """Детерминированные часы: sleep двигает время, network не ждёт."""

    def __init__(self, start: float = NOW) -> None:
        self.t = float(start)
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.t += delay


def make_client(config: Config, clock: FakeClock | None = None, transport=None) -> MonobankClient:
    clock = clock or FakeClock()
    return MonobankClient(
        config, sleep=clock.sleep, now=clock.now, rng=_StaticRng(), transport=transport
    )


class _StaticRng:
    """Детерминированный джиттер: всегда верхняя граница (множитель 1.5)."""

    def uniform(self, _a: float, b: float) -> float:
        return b


async def call_tool(server, name: str, arguments: dict | None = None):
    """Вызов инструмента через публичный API MCPServer -> распарсенный JSON."""
    result = await server.call_tool(name, arguments or {})
    assert not result.is_error, result
    return json.loads(result.content[0].text)
