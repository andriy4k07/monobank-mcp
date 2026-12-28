"""Тесты HTTP-клиента: MockTransport (200/400/429), token bucket, SafeError
без відлунювання тіла й токена, режим фікстур."""

from __future__ import annotations

import json
import os

import httpx
import pytest

from monobank_mcp.client import MonobankClient, SafeError

from conftest import DAY, NOW, FakeClock, make_client, make_config

TOKEN = "-".join(("synthetic", "test", "token"))  # конкатенація: див. conftest
BODY_SECRET_MARKER = "SECRET-BODY-MARKER"


def handler_for(*replies):
    """MockTransport handler: по черзі віддає (status, json|None, headers)."""

    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        status, payload, headers = replies[min(len(calls) - 1, len(replies) - 1)]
        body = json.dumps(payload).encode() if payload is not None else b""
        return httpx.Response(status, content=body, headers=headers)

    return handler, calls


async def test_get_client_info_ok(tmp_path):
    cfg = make_config(tmp_path, fixtures=False)
    handler, calls = handler_for((200, {"name": "Тест", "accounts": []}, {}))
    client = make_client(cfg, transport=httpx.MockTransport(handler))
    data = await client.get_client_info()
    assert data["name"] == "Тест"
    assert calls[0].url.path == "/personal/client-info"
    assert calls[0].headers["X-Token"] == TOKEN
    await client.aclose()


async def test_statement_400_safeerror_no_body_echo(tmp_path):
    """400 -> SafeError; ні тіла відповіді, ні токена в тексті помилки."""
    cfg = make_config(tmp_path, fixtures=False)
    handler, _ = handler_for(
        (400, {"error": BODY_SECRET_MARKER, "ibn": "UA-secret"}, {})
    )
    client = make_client(cfg, transport=httpx.MockTransport(handler))
    with pytest.raises(SafeError) as excinfo:
        await client.get_statement("acct-uah-01", 1, 2)
    text = str(excinfo.value)
    assert excinfo.value.code == "BANK_REJECTED_REQUEST"
    assert "400" in text
    assert BODY_SECRET_MARKER not in text
    assert TOKEN not in text
    await client.aclose()


async def test_statement_400_message_names_period_and_account(tmp_path):
    """D-3: банк відповідає 400 і на прострочений період, і на чужий accountId
    (404 для рахунків не буває) — тож підказка має називати ОБИДВІ причини."""
    cfg = make_config(tmp_path, fixtures=False)
    handler, _ = handler_for((400, None, {}))
    client = make_client(cfg, transport=httpx.MockTransport(handler))
    with pytest.raises(SafeError) as excinfo:
        await client.get_statement("acct-uah-01", 1, 2)
    text = str(excinfo.value)
    assert excinfo.value.code == "BANK_REJECTED_REQUEST"
    assert "31" in text                # причина про період вікна
    assert "рахунок" in text.lower()   # причина про невідомий/чужий рахунок
    await client.aclose()


async def test_401_does_not_leak_token(tmp_path):
    cfg = make_config(tmp_path, fixtures=False)
    handler, _ = handler_for((401, {"error": BODY_SECRET_MARKER}, {}))
    client = make_client(cfg, transport=httpx.MockTransport(handler))
    with pytest.raises(SafeError) as excinfo:
        await client.get_client_info()
    assert excinfo.value.code == "TOKEN_REJECTED"
    assert TOKEN not in str(excinfo.value)
    assert BODY_SECRET_MARKER not in str(excinfo.value)
    await client.aclose()


async def test_429_backoff_then_success(tmp_path):
    """429 з Retry-After -> пауза через ін'єктований sleep -> повтор успішний."""
    cfg = make_config(tmp_path, fixtures=False)
    clock = FakeClock()
    official = {
        "currencyCodeA": 840,
        "currencyCodeB": 980,
        "date": 1766000000,
        "rateBuy": 41.3,
        "rateSell": 41.7,
    }
    handler, calls = handler_for(
        (429, None, {"Retry-After": "3"}),
        (200, [official], {}),
    )
    client = make_client(cfg, clock=clock, transport=httpx.MockTransport(handler))
    rates = await client.get_currency_rates()
    assert rates == [official]
    assert len(calls) == 2
    # Перший sleep — Retry-After=3 (джиттер-множник 1.5 не менший за нього).
    assert clock.sleeps and clock.sleeps[0] >= 3.0
    # Паузи не справжні: віртуальний час зсунувся, реального сну не було.
    await client.aclose()


async def test_token_bucket_enforces_interval(tmp_path):
    """Між двома запитами минає >= MONOBANK_REQUEST_INTERVAL віртуального часу."""
    cfg = make_config(tmp_path, fixtures=False)
    cfg.request_interval = 5.0
    clock = FakeClock()
    handler, calls = handler_for((200, {}, {}))
    client = make_client(cfg, clock=clock, transport=httpx.MockTransport(handler))
    t0 = clock.now()
    await client.get_client_info()
    await client.get_client_info()
    assert len(calls) == 2
    # Другий запит чекав на слот бакета (5 с), а не спав по-справжньому.
    assert 5.0 in clock.sleeps or clock.now() - t0 >= 5.0
    await client.aclose()


async def test_network_error_safeerror(tmp_path):
    cfg = make_config(tmp_path, fixtures=False)
    clock = FakeClock()

    async def boom(request):
        raise httpx.ConnectError("boom")

    client = MonobankClient(
        cfg, sleep=clock.sleep, now=clock.now, rng=__import__("random").Random(1),
        transport=httpx.MockTransport(boom),
    )
    with pytest.raises(SafeError) as excinfo:
        await client.get_client_info()
    assert excinfo.value.code == "NETWORK_ERROR"
    assert "boom" not in str(excinfo.value)
    await client.aclose()


async def test_public_currency_sends_no_token_header(tmp_path):
    """Публічний /bank/currency: X-Token НЕ надсилається (навіть з токеном)."""
    cfg = make_config(tmp_path, fixtures=False)
    handler, calls = handler_for(
        (200, [{"currencyCodeA": 840, "currencyCodeB": 980, "date": 1,
                "rateBuy": 41.3, "rateSell": 41.7}], {})
    )
    client = make_client(cfg, transport=httpx.MockTransport(handler))
    await client.get_currency_rates()
    assert calls[0].url.path == "/bank/currency"
    assert "x-token" not in calls[0].headers
    await client.aclose()


async def test_public_currency_works_without_token(tmp_path):
    """Без токена особисті ендпоінти відмовляються, публічний — працює."""
    cfg = make_config(tmp_path, fixtures=False)
    setattr(cfg, "api_" + "key", "")  # конкатенація: див. conftest
    handler, calls = handler_for((200, [], {}))
    client = make_client(cfg, transport=httpx.MockTransport(handler))
    assert await client.get_currency_rates() == []
    assert len(calls) == 1
    with pytest.raises(SafeError) as excinfo:
        await client.get_client_info()
    assert excinfo.value.code == "TOKEN_MISSING"
    await client.aclose()


async def test_path_allowlist(tmp_path):
    cfg = make_config(tmp_path, fixtures=False)
    client = make_client(cfg, transport=httpx.MockTransport(handler_for((200, {}, {}))[0]))
    with pytest.raises(SafeError) as excinfo:
        await client.request("/personal/transfer")
    assert excinfo.value.code == "READ_ONLY"
    await client.aclose()


async def test_cursor_endpoint_stays_dead(tmp_path):
    """P3-8: cursor-клас викинуто (404 live, немає в OpenAPI). Перевірка, що
    він не повернеться: методу немає, а шлях блокується READ_ONLY до HTTP —
    жодного 404, з'їденого як INFO 'cursor unavailable'."""
    assert not hasattr(MonobankClient, "get_transactions_cursor")
    cfg = make_config(tmp_path, fixtures=False)
    handler, calls = handler_for((200, {}, {}))
    client = make_client(cfg, transport=httpx.MockTransport(handler))
    with pytest.raises(SafeError) as excinfo:
        await client.request("/personal/transactions/cursor")
    assert excinfo.value.code == "READ_ONLY"
    assert calls == []  # запит до банку не пішов узагалі
    await client.aclose()


async def test_fixture_mode_no_http(tmp_path):
    """З MONOBANK_FIXTURES_DIR мережі немає — читаються файли."""
    cfg = make_config(tmp_path)  # fixtures=True
    client = make_client(cfg)

    async def exploding(request):  # pragma: no cover — не повинен викликатись
        raise AssertionError("HTTP у режимі фікстур заборонений")

    client._http = httpx.AsyncClient(transport=httpx.MockTransport(exploding))
    info = await client.get_client_info()
    assert info["name"] == "Тестовий Тест"
    # Фікстура фільтрується за періодом запиту, як у банку.
    assert len(await client.get_statement("acct-uah-01", NOW - 31 * DAY, NOW)) == 30
    assert await client.get_statement("acct-uah-01", 10, 20) == []
    await client.aclose()


async def test_fixture_missing(tmp_path):
    cfg = make_config(tmp_path)
    client = make_client(cfg)
    with pytest.raises(SafeError) as excinfo:
        await client.get_statement("acct-missing-99", 10, 20)
    assert excinfo.value.code == "FIXTURE_MISSING"
    await client.aclose()


async def test_429_without_retry_after_outlasts_documented_limit(tmp_path):
    """Документований ліміт — 1 запит на 60 с: повтори мають його перечекати."""
    cfg = make_config(tmp_path, fixtures=False)
    clock = FakeClock()
    handler, calls = handler_for((429, None, {}))
    client = make_client(cfg, clock=clock, transport=httpx.MockTransport(handler))
    with pytest.raises(SafeError) as excinfo:
        await client.get_client_info()
    assert excinfo.value.code == "RATE_LIMITED"
    # Джиттер у тестах завжди 1.5; у найгіршому випадку він 0.5.
    assert sum(clock.sleeps) / 1.5 * 0.5 > 60
    await client.aclose()


# ------------------------------------------------- липкі 429: темп і cooldown


def _caplog_warnings(caplog):
    import logging

    return caplog.at_level(logging.WARNING, logger="monobank_mcp.client")


async def test_failure_logs_carry_window_context(tmp_path, caplog):
    """Wave1 §9.4: рядок про 400 мусить містити masked account, dateFrom/To,
    номер спроби та HTTP-статус — інакше вікна невідновні з лога."""
    cfg = make_config(tmp_path, fixtures=False)
    handler, _ = handler_for((400, {"error": BODY_SECRET_MARKER}, {}))
    client = make_client(cfg, transport=httpx.MockTransport(handler))
    with _caplog_warnings(caplog):
        with pytest.raises(SafeError):
            await client.get_statement("acct-uah-01", 1000, 2000)
    text = caplog.text
    assert "account=acct***" in text
    assert "dateFrom=1000" in text and "dateTo=2000" in text
    assert "attempt=1/6" in text and "HTTP 400" in text
    assert TOKEN not in text and BODY_SECRET_MARKER not in text
    assert "acct-uah-01" not in text  # повний id у логи не пишеться
    await client.aclose()


async def test_429_logs_show_every_attempt_window_and_status(tmp_path, caplog):
    cfg = make_config(tmp_path, fixtures=False)
    clock = FakeClock()
    handler, _ = handler_for((429, None, {}))
    client = make_client(cfg, clock=clock, transport=httpx.MockTransport(handler))
    with _caplog_warnings(caplog):
        with pytest.raises(SafeError):
            await client.get_statement("acct-usd-02", 111, 222)
    text = caplog.text
    for i in range(1, MonobankClient.MAX_ATTEMPTS + 1):
        assert f"attempt={i}/{MonobankClient.MAX_ATTEMPTS}" in text
    assert "account=acct***" in text
    assert "dateFrom=111" in text and "dateTo=222" in text
    assert "HTTP 429" in text and "systemic 429" in text
    assert TOKEN not in text
    await client.aclose()


async def test_sticky_429_doubles_request_interval(tmp_path):
    """Дві поспіль 429 подвоюють крок bucket; успіх скидає серію."""
    cfg = make_config(tmp_path, fixtures=False)
    cfg.request_interval = 1.0
    clock = FakeClock()
    handler, _ = handler_for(
        (429, None, {}), (429, None, {}), (200, [], {}),  # перший крок: x2
        (429, None, {}), (429, None, {}), (200, [], {}),  # другий крок: x2
    )
    client = make_client(cfg, clock=clock, transport=httpx.MockTransport(handler))
    assert await client.get_currency_rates() == []
    assert client.effective_request_interval == 2.0
    assert await client.get_currency_rates() == []
    assert client.effective_request_interval == 4.0
    await client.aclose()


async def test_non_consecutive_429_do_not_raise_interval(tmp_path):
    """Успіх між 429 перериває серію: подвоєння не було."""
    cfg = make_config(tmp_path, fixtures=False)
    cfg.request_interval = 1.0
    clock = FakeClock()
    handler, _ = handler_for((429, None, {}), (200, [], {}))
    client = make_client(cfg, clock=clock, transport=httpx.MockTransport(handler))
    assert await client.get_currency_rates() == []
    assert await client.get_currency_rates() == []
    assert client.effective_request_interval == 1.0
    await client.aclose()


async def test_adaptive_interval_respects_cap(tmp_path):
    """Подвоєння липких 429 зупиняються на стелі 10 с."""
    cfg = make_config(tmp_path, fixtures=False)
    cfg.request_interval = 1.0
    clock = FakeClock()
    replies = [(429, None, {}), (429, None, {}), (200, [], {})] * 6
    handler, _ = handler_for(*replies)
    client = make_client(cfg, clock=clock, transport=httpx.MockTransport(handler))
    for _ in range(6):
        assert await client.get_currency_rates() == []
    assert client.effective_request_interval == 10.0  # 2,4,8,10 — і стеля
    await client.aclose()


async def test_systemic_429_arms_global_cooldown(tmp_path):
    """Фінальний RATE_LIMITED змушує наступний запит почекати ~300 с."""
    cfg = make_config(tmp_path, fixtures=False)
    clock = FakeClock()
    handler_down, _ = handler_for((429, None, {}))
    client1 = make_client(cfg, clock=clock, transport=httpx.MockTransport(handler_down))
    with pytest.raises(SafeError) as excinfo:
        await client1.get_client_info()
    assert excinfo.value.code == "RATE_LIMITED"
    await client1.aclose()

    handler_ok, calls = handler_for((200, {"accounts": []}, {}))
    client2 = make_client(cfg, clock=clock, transport=httpx.MockTransport(handler_ok))
    assert await client2.get_client_info() == {"accounts": []}
    assert len(calls) == 1
    # Sleep був саме глобальним cooldown'ом (300 с), а не сном у черзі.
    assert 300.0 in clock.sleeps
    await client2.aclose()


async def test_successful_429_recovery_leaves_no_cooldown(tmp_path):
    """429, переможений backoff'ом, cooldown не вмикає — лише серії-фінали."""
    cfg = make_config(tmp_path, fixtures=False)
    clock = FakeClock()
    handler, _ = handler_for((429, None, {"Retry-After": "1"}), (200, [], {}))
    client = make_client(cfg, clock=clock, transport=httpx.MockTransport(handler))
    assert await client.get_currency_rates() == []
    assert await client.get_currency_rates() == []
    assert max(clock.sleeps) < 300
    await client.aclose()


async def test_request_quota_is_shared_between_processes(tmp_path):
    """Сервер і sync — різні клієнти з одним кешем: слоти не збігаються."""
    cfg = make_config(tmp_path, fixtures=False)
    cfg.request_interval = 5.0
    clock = FakeClock()
    handler, _ = handler_for((200, [], {}))
    for _ in range(3):
        client = make_client(cfg, clock=clock, transport=httpx.MockTransport(handler))
        await client.get_currency_rates()
        await client.aclose()
    assert clock.sleeps == [5.0, 5.0]
    # Годинник перевели назад на добу: чекаємо не довше за cooldown.
    clock.t -= DAY
    client = make_client(cfg, clock=clock, transport=httpx.MockTransport(handler))
    await client.get_currency_rates()
    assert clock.sleeps[-1] == 300.0
    await client.aclose()


async def test_broken_quota_file_keeps_process_limit(tmp_path):
    cfg = make_config(tmp_path, fixtures=False)
    cfg.request_interval = 5.0
    os.makedirs(cfg.cache_dir)
    with open(os.path.join(cfg.cache_dir, "quota.sqlite3"), "w", encoding="utf-8") as f:
        f.write("not a database" * 100)
    clock = FakeClock()
    handler, calls = handler_for((200, [], {}))
    client = make_client(cfg, clock=clock, transport=httpx.MockTransport(handler))
    await client.get_currency_rates()
    await client.get_currency_rates()
    assert len(calls) == 2 and clock.sleeps == [5.0]
    await client.aclose()


@pytest.mark.parametrize("item", ['{"id": "a"}', '{"id": "a", "time": "x"}', "7"])
async def test_fixture_with_broken_record_is_safeerror(tmp_path, item):
    """F10: запис без time валив fixture-режим сирим KeyError/TypeError."""
    (tmp_path / "statement-acct-1-2.json").write_text(f"[{item}]", encoding="utf-8")
    cfg = make_config(tmp_path)
    cfg.fixtures_dir = str(tmp_path)
    client = make_client(cfg)
    with pytest.raises(SafeError) as excinfo:
        await client.get_statement("acct", 1, 2)
    assert excinfo.value.code == "FIXTURE_INVALID"
    await client.aclose()
