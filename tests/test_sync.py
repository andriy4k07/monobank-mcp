"""Coverage-мапа (діри, відновлення після обриву), міграція схеми, WAL і CLI sync."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from monobank_mcp.__main__ import main
from monobank_mcp.cache import DB_NAME, CacheStore
from monobank_mcp.client import SafeError
from monobank_mcp.tools.crawler import _single_crawl, crawl_accounts, refresh_nbu_rates

from conftest import DAY, FIXTURES_DIR, NOW, make_client, make_config
from test_windows import FakeBank, crawl, ids, tx

HOLE = (NOW - 100 * DAY, NOW - 98 * DAY)


class HoleBank(FakeBank):
    """HTTP 400 на кожен запит, що зачіпає HOLE."""

    async def get_statement(self, account, from_ts, to_ts):
        if from_ts < HOLE[1] and to_ts > HOLE[0]:
            self.calls.append((from_ts, to_ts))
            raise SafeError("BANK_REJECTED_REQUEST", "HTTP 400")
        return await super().get_statement(account, from_ts, to_ts)


TXS = [tx("new", NOW - DAY), tx("lost", NOW - 99 * DAY), tx("old", NOW - 200 * DAY)]


async def test_hole_is_healed_by_next_crawl(tmp_path):
    store = CacheStore(str(tmp_path))
    await crawl(HoleBank(TXS), store)
    assert ids(store) == {"new", "old"}
    (gap,) = store.stats()["acct"]["gaps"]
    assert gap["dateFrom"] <= NOW - 99 * DAY <= gap["dateTo"]

    result = await crawl(FakeBank(TXS), store)
    assert result["stopReason"] == "incremental"
    assert ids(store) == {"new", "lost", "old"}
    assert store.stats()["acct"]["gaps"] == []


async def test_persistent_hole_is_reported_and_cheap_to_retry(tmp_path):
    store = CacheStore(str(tmp_path))
    await crawl(HoleBank(TXS), store)
    gaps = store.stats()["acct"]["gaps"]
    bank = HoleBank(TXS)
    result = await crawl(bank, store)
    assert len(bank.calls) == 2  # нове й діра, без бінарного дроблення
    assert result["rejectedRanges"]
    assert store.stats()["acct"]["gaps"] == gaps


async def test_interrupted_crawl_resumes(tmp_path):
    class Limited(FakeBank):
        async def get_statement(self, account, from_ts, to_ts):
            if len(self.calls) == 4:
                raise SafeError("RATE_LIMITED", "429")
            return await super().get_statement(account, from_ts, to_ts)

    store = CacheStore(str(tmp_path))
    with pytest.raises(SafeError):
        await crawl(Limited(TXS), store)
    ((start, end),) = store.coverage("acct")
    bank = FakeBank(TXS)
    await crawl(bank, store)
    assert not [c for c in bank.calls if c[0] < end and c[1] > start]
    assert ids(store) == {"new", "lost", "old"}
    assert store.synced_to("acct") == NOW


async def test_recent_holds_are_refreshed_and_full_ignores_coverage(tmp_path):
    store = CacheStore(str(tmp_path))
    await crawl(FakeBank([tx("h", NOW - 29 * DAY, hold=True)]), store)
    await crawl(FakeBank(), store)
    assert ids(store) == set()  # скасований холд прибрано докачуванням
    bank = FakeBank()
    await crawl(bank, store, full=True, since_ts=NOW - 90 * DAY)
    assert bank.calls[0][1] == NOW and bank.calls[-1][0] == NOW - 90 * DAY
    assert len(bank.calls) == 3


def test_coverage_intervals_are_merged(tmp_path):
    store = CacheStore(str(tmp_path))
    for span in [(10, 20), (40, 50), (20, 30), (60, 70), (45, 65)]:
        store.add_records("a", [], confirmed=[span], settled_before=68)
    assert store.coverage("a") == [(10, 30), (40, 68)]


def test_v1_database_is_migrated_in_place(tmp_path):
    db = sqlite3.connect(tmp_path / DB_NAME)
    db.executescript("""
        CREATE TABLE transactions (account TEXT NOT NULL, id TEXT NOT NULL, time INTEGER,
            hold INTEGER NOT NULL, record TEXT NOT NULL, PRIMARY KEY (account, id));
        CREATE TABLE accounts (account TEXT PRIMARY KEY, currency INTEGER, iban TEXT,
            last_crawl TEXT, stop_reason TEXT, synced_to INTEGER);
        CREATE TABLE category_rules (pattern TEXT PRIMARY KEY, category TEXT NOT NULL);
        CREATE TABLE currency_rates (fetched_at TEXT NOT NULL, rates TEXT NOT NULL);
        INSERT INTO transactions VALUES ('acct', 'a', 1, 0, '{"id": "a", "time": 1}');
        INSERT INTO accounts VALUES ('acct', 980, NULL, 'x', 'empty_stop', 1766000000);
        INSERT INTO category_rules VALUES ('atb', 'food');
        PRAGMA user_version = 1;
    """)
    db.close()
    store = CacheStore(str(tmp_path))
    assert ids(store) == {"a"}
    assert store.category_rules() == {"atb": "food"}
    assert store.synced_to("acct") is None
    assert store.coverage("acct") == []
    db = sqlite3.connect(tmp_path / DB_NAME)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 3
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    db.close()


def test_reader_is_not_blocked_by_writer(tmp_path):
    store = CacheStore(str(tmp_path))
    store.add_records("acct", [tx("a", NOW)])
    writer = sqlite3.connect(tmp_path / DB_NAME, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("DELETE FROM transactions")
    try:
        assert ids(store) == {"a"}
    finally:
        writer.execute("ROLLBACK")
        writer.close()


@pytest.fixture
def sync_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MONOBANK_FIXTURES_DIR", FIXTURES_DIR)
    monkeypatch.setenv("MONOBANK_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("MONOBANK_REQUEST_INTERVAL", "0")
    monkeypatch.setattr("monobank_mcp.__main__._setup_logging", lambda _dir: None)
    monkeypatch.setattr("os.umask", lambda _mask: 0)
    return tmp_path


def run_sync() -> int:
    with pytest.raises(SystemExit) as exit_info:
        main(["sync"])
    return exit_info.value.code


def test_sync_cli_success(sync_env, capsys):
    assert run_sync() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["accounts"] and not any("error" in a for a in out["accounts"])
    assert CacheStore(str(sync_env / "cache")).load_currency_rates()


def test_sync_cli_failure(sync_env, monkeypatch, capsys):
    empty = sync_env / "empty"
    empty.mkdir()
    monkeypatch.setenv("MONOBANK_FIXTURES_DIR", str(empty))
    assert run_sync() == 1
    err = capsys.readouterr().err
    assert "Sync failed" in err and "Traceback" not in err

    # Зламана лише виписка: JSON є, але код виходу 1.
    (empty / "client-info.json").write_text('{"accounts": [{"id": "x"}]}')
    assert run_sync() == 1
    assert "error" in json.loads(capsys.readouterr().out)["accounts"][0]


def test_unknown_argument_is_usage_error(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["snyc"])
    assert exit_info.value.code == 2


async def test_total_rejection_is_not_a_finished_history(tmp_path):
    class Down(FakeBank):
        async def get_statement(self, account, from_ts, to_ts):
            raise SafeError("BANK_REJECTED_REQUEST", "HTTP 400")

    store = CacheStore(str(tmp_path))
    old = tx("old", NOW - 100 * DAY)
    await crawl(Down(), store)
    assert store.synced_to("acct") is None
    await crawl(FakeBank([old]), store)
    assert ids(store) == {"old"}


def test_v2_upgrade_keeps_synced_history(tmp_path):
    store = CacheStore(str(tmp_path))
    store.add_records("a", [], confirmed=[(10, 20)], settled_before=20)
    store.mark_crawled("a", stop_reason="empty_stop", synced_to=NOW)
    db = sqlite3.connect(tmp_path / DB_NAME)
    db.executescript("DROP TABLE nbu_rates; PRAGMA user_version = 2;")
    db.close()
    assert store.load_nbu_rates() == []
    assert store.synced_to("a") == NOW and store.coverage("a") == [(10, 20)]


async def test_nbu_rates_cover_account_currencies_and_skip_unknown(tmp_path, monkeypatch):
    """T-04: крім USD/EUR — валюта рахунку; код без alpha-мітки пропускається."""
    cfg = make_config(tmp_path)
    client, store = make_client(cfg), CacheStore(cfg.cache_dir)
    for account, currency in (("uah", 980), ("pln", 985), ("gbp", 826), ("odd", 999)):
        store.set_account(account, currency=currency)
        store.add_records(account, [tx(account, NOW - DAY)])
    asked = []

    async def rates(alpha, start, end):
        asked.append(alpha)
        return []

    monkeypatch.setattr(client, "get_nbu_rates", rates)
    assert await refresh_nbu_rates(client, store) == "ok"
    assert asked == ["GBP", "USD", "EUR", "PLN"]  # злотий — 985 за ISO 4217


async def test_nbu_rates_are_fetched_once_and_failure_is_harmless(tmp_path):
    requests, status = [], [503]

    async def handler(request):
        requests.append(request)
        code = {"usd": 840, "eur": 978}[request.url.params["valcode"]]
        return httpx.Response(status[0], json=[
            {"exchangedate": "17.12.2025", "r030": code, "rate": 4250.5, "units": 100,
             "rate_per_unit": 42.505},
            {"exchangedate": "bad", "r030": code, "rate_per_unit": 1},
            {"exchangedate": "16.12.2025", "r030": 1, "rate_per_unit": 1},
        ])

    client = make_client(
        make_config(tmp_path, fixtures=False), transport=httpx.MockTransport(handler)
    )
    store = CacheStore(str(tmp_path))
    assert await refresh_nbu_rates(client, store) == "ok" and not requests  # кеш порожній
    store.add_records("a", [tx("t", NOW)])
    assert "НБУ" in await refresh_nbu_rates(client, store)
    status[0], requests[:] = 200, []
    assert await refresh_nbu_rates(client, store) == "ok"
    assert await refresh_nbu_rates(client, store) == "ok"
    assert len(requests) == 2  # USD і EUR; удруге все вже є
    assert all(r.url.host == "bank.gov.ua" and "X-Token" not in r.headers for r in requests)
    assert requests[0].url.params["start"] == "20251217"
    assert store.load_nbu_rates() == [
        (840, "2025-12-17", "42.505"), (978, "2025-12-17", "42.505"),
    ]


@pytest.mark.parametrize("age", [1, 10, 200, 215])
async def test_floor_of_young_account_is_found_cheaply(tmp_path, age):
    """Регресія живої банки: усе до її створення — 400, і дроблення з'їдало таймаут."""
    class Young(FakeBank):
        async def get_statement(self, account, from_ts, to_ts):
            if from_ts < NOW - age * DAY:
                self.calls.append((from_ts, to_ts))
                raise SafeError("BANK_REJECTED_REQUEST", "HTTP 400")
            return await super().get_statement(account, from_ts, to_ts)

    first = max(age - 3, 0) * DAY + 60
    store = CacheStore(str(tmp_path))
    bank = Young([tx("first", NOW - first), tx("last", NOW - 60)])
    result = await crawl(bank, store)
    assert result["stopReason"] == "reached_data_floor"
    assert len(bank.calls) <= age // 31 + 14
    if age > 2:
        assert ids(store) == {"first", "last"}
        assert store.synced_to("acct") == NOW
        bank.calls.clear()
        await crawl(bank, store)
        assert len(bank.calls) <= 8  # далі межу майже не чіпаємо


async def test_only_one_crawl_at_a_time(tmp_path):
    cfg = make_config(tmp_path)
    client = make_client(cfg)
    with _single_crawl(cfg.cache_dir):
        with pytest.raises(ToolError, match="вже триває"):
            await crawl_accounts(client, cfg)
    assert (await crawl_accounts(client, cfg))["accounts"]  # блокування знято


async def test_crawl_lock_unopenable_is_toolerror(tmp_path, monkeypatch):
    """F11: OperationalError на блокуванні, що не BUSY (bit-rot, права, диск),
    — ToolError людським текстом без сирого sqlite-винятку й шляхів ФС."""
    def broken_connect(path, *args, **kwargs):
        raise sqlite3.OperationalError(f"disk magic is wrong: {path}")

    monkeypatch.setattr("monobank_mcp.tools.crawler.sqlite3.connect", broken_connect)
    cfg = make_config(tmp_path)
    with pytest.raises(ToolError) as excinfo:
        await crawl_accounts(make_client(cfg), cfg)
    message = str(excinfo.value)
    assert str(tmp_path) not in message and "disk magic" not in message


def test_crawl_lock_dies_with_its_process(tmp_path):
    code = (
        "import os, sys; from monobank_mcp.tools.crawler import _single_crawl\n"
        "with _single_crawl(sys.argv[1]):\n"
        "    print('locked', flush=True); sys.stdin.read(1); os._exit(9)"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    assert child.stdout.readline().strip() == b"locked"
    with pytest.raises(ToolError), _single_crawl(str(tmp_path)):
        pass
    child.communicate(b"x")
    with _single_crawl(str(tmp_path)):
        pass
