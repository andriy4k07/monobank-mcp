"""Локальне сховище виписок: одна база SQLite у MONOBANK_CACHE_DIR.

Кожна операція — окрема транзакція (запис — BEGIN IMMEDIATE, читання — BEGIN),
база у режимі WAL, тому кілька процесів можуть працювати з одним кешем і читання
не чекає на запис. Права лише для власника дає umask
0o077 з __main__. Старий кеш (JSON-файл на акаунт + meta.json) імпортується
під час створення бази; самі JSON-файли не змінюються й не видаляються.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

DB_NAME = "cache.sqlite3"

_SCHEMA = (
    """CREATE TABLE transactions (
        account TEXT NOT NULL,
        id TEXT NOT NULL,
        time INTEGER,
        hold INTEGER NOT NULL,
        record TEXT NOT NULL,
        PRIMARY KEY (account, id)
    )""",
    "CREATE INDEX transactions_time ON transactions (account, time)",
    # synced_to: уся історія до цього моменту завантажена (NULL — ще ні).
    """CREATE TABLE accounts (
        account TEXT PRIMARY KEY,
        currency INTEGER,
        iban TEXT,
        last_crawl TEXT,
        stop_reason TEXT,
        synced_to INTEGER
    )""",
    "CREATE TABLE category_rules (pattern TEXT PRIMARY KEY, category TEXT NOT NULL)",
    "CREATE TABLE currency_rates (fetched_at TEXT NOT NULL, rates TEXT NOT NULL)",
)
# v2. Злиті інтервали, які банк підтвердив повністю і де холди вже не зміняться.
_COVERAGE = """CREATE TABLE coverage (
    account TEXT NOT NULL,
    date_from INTEGER NOT NULL,
    date_to INTEGER NOT NULL,
    PRIMARY KEY (account, date_from)
)"""
# v3. Офіційний курс НБУ до гривні за одиницю валюти на кожен день.
_NBU_RATES = """CREATE TABLE nbu_rates (
    currency INTEGER NOT NULL,
    day TEXT NOT NULL,
    rate TEXT NOT NULL,
    PRIMARY KEY (currency, day)
)"""
_SCHEMA_VERSION = 3
_MAX_TS = 2**62


def _utc_iso() -> str:
    return datetime.fromtimestamp(time.time(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_cancellation(record: dict) -> bool:
    """Скасування покупки: банк назавжди лишає такий запис холдом."""
    return str(record.get("description") or "").strip().casefold().startswith("скасування")


def _read_legacy(path: str) -> dict:
    """JSON-об'єкт старого кешу; немає файла або він пошкоджений — порожньо."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except OSError:
        return {}
    except ValueError:
        logger.warning("legacy cache file is corrupted, skipped: %s", os.path.basename(path))
        return {}
    return data if isinstance(data, dict) else {}


def _upsert(db: sqlite3.Connection, account: str, items: list) -> None:
    db.executemany(
        "INSERT OR REPLACE INTO transactions VALUES (?, ?, ?, ?, ?)",
        [
            (
                account, str(i["id"]), i.get("time"), bool(i.get("hold")),
                json.dumps(i, ensure_ascii=False),
            )
            for i in items
            if isinstance(i, dict) and i.get("id")
        ],
    )


def _enable_wal(db: sqlite3.Connection) -> None:
    # Зміна режиму не чекає busy timeout, тож при одночасному відкритті повторюємо.
    # Не вдалося (файлова система без WAL) — працюємо далі у звичайному режимі.
    for _ in range(50):
        try:
            db.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError:
            time.sleep(0.1)
    logger.warning("cache: WAL mode is unavailable")


def _add_coverage(db: sqlite3.Connection, account: str, start: int, end: int) -> None:
    """Додає інтервал, зливаючи його з тими, що перетинаються чи дотикаються."""
    where = "WHERE account = ? AND date_from <= ? AND date_to >= ?"
    low, high = db.execute(
        f"SELECT MIN(date_from), MAX(date_to) FROM coverage {where}", (account, end, start)
    ).fetchone()
    db.execute(f"DELETE FROM coverage {where}", (account, end, start))
    db.execute(
        "INSERT INTO coverage VALUES (?, ?, ?)",
        (account, start if low is None else min(low, start),
         end if high is None else max(high, end)),
    )


def _coverage(db: sqlite3.Connection, account: str) -> list[tuple[int, int]]:
    return db.execute(
        "SELECT date_from, date_to FROM coverage WHERE account = ? ORDER BY date_from",
        (account,),
    ).fetchall()


class CacheStore:
    """Транзакції, стан рахунків, курси й правила категорій."""

    def __init__(self, cache_dir: str) -> None:
        self.cache_dir = cache_dir
        self.db_path = os.path.join(cache_dir, DB_NAME)

    @contextmanager
    def _db(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        os.makedirs(self.cache_dir, exist_ok=True)
        db = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
                _enable_wal(db)
                with self._transaction(db, "BEGIN IMMEDIATE"):
                    self._migrate(db)
            with self._transaction(db, "BEGIN IMMEDIATE" if write else "BEGIN"):
                yield db
        finally:
            db.close()

    @staticmethod
    @contextmanager
    def _transaction(db: sqlite3.Connection, begin: str) -> Iterator[None]:
        db.execute(begin)
        try:
            yield
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")

    def _migrate(self, db: sqlite3.Connection) -> None:
        # Версію перечитуємо під блокуванням: інший процес міг уже мігрувати.
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version >= _SCHEMA_VERSION:
            return
        if version == 0:
            for statement in _SCHEMA:
                db.execute(statement)
            self._import_legacy(db)
        if version < 2:
            db.execute(_COVERAGE)
            # v1 рухав synced_to через діри — історію треба один раз перечитати.
            db.execute("UPDATE accounts SET synced_to = NULL")
        db.execute(_NBU_RATES)
        db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def _import_legacy(self, db: sqlite3.Connection) -> None:
        """Переносить JSON-кеш. synced_to лишається NULL: старий crawler міг
        губити записи, тож перший crawl має перечитати всю історію."""
        for account, entry in (
            _read_legacy(os.path.join(self.cache_dir, "meta.json")).get("accounts") or {}
        ).items():
            db.execute(
                "INSERT INTO accounts (account, currency, last_crawl, stop_reason) "
                "VALUES (?, ?, ?, ?)",
                (account, entry.get("currencyCode"), entry.get("lastCrawl"),
                 entry.get("stopReason")),
            )
        directory = os.path.join(self.cache_dir, "accounts")
        for name in sorted(os.listdir(directory)) if os.path.isdir(directory) else ():
            if name.endswith(".json"):
                data = _read_legacy(os.path.join(directory, name))
                _upsert(db, name[: -len(".json")], data.get("records") or [])
        snapshot = _read_legacy(os.path.join(self.cache_dir, "currency-snapshot.json"))
        if snapshot.get("rates"):
            db.execute(
                "INSERT INTO currency_rates VALUES (?, ?)",
                (snapshot.get("fetchedAt") or _utc_iso(), json.dumps(snapshot["rates"])),
            )

    # ------------------------------------------------------ транзакції

    def load_account(
        self, account: str, since: int | None = None, until: int | None = None
    ) -> list[dict]:
        """Записи акаунта за період [since, until], новіші перші."""
        with self._db() as db:
            rows = db.execute(
                "SELECT record FROM transactions WHERE account = ? "
                "AND time BETWEEN ? AND ? ORDER BY time DESC, id",
                (account, 0 if since is None else since,
                 _MAX_TS if until is None else until),
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def add_records(
        self,
        account: str,
        items: list[dict],
        *,
        confirmed: list[tuple[int, int]] = (),
        settled_before: int = 0,
    ) -> int:
        """Upsert за id (свіжа відповідь банку важливіша); повертає число нових.

        confirmed — періоди, за які items є повною відповіддю банку: кешовані
        холди всередині них, яких у відповіді вже немає (скасовані або
        проведені під іншим id), прибираються, щоб не рахувати їх двічі.
        Частина періодів до settled_before запам'ятовується в coverage.
        """
        count = "SELECT COUNT(*) FROM transactions WHERE account = ?"
        fetched = {str(i["id"]) for i in items if isinstance(i, dict) and i.get("id")}
        with self._db(write=True) as db:
            for start, end in confirmed:
                holds = db.execute(
                    "SELECT id FROM transactions "
                    "WHERE account = ? AND hold AND time >= ? AND time < ?",
                    (account, start, end),
                ).fetchall()
                db.executemany(
                    "DELETE FROM transactions WHERE account = ? AND id = ?",
                    [(account, i) for (i,) in holds if i not in fetched],
                )
                if start < min(end, settled_before):
                    _add_coverage(db, account, start, min(end, settled_before))
            before = db.execute(count, (account,)).fetchone()[0]
            _upsert(db, account, items)
            return db.execute(count, (account,)).fetchone()[0] - before

    def coverage(self, account: str) -> list[tuple[int, int]]:
        """Підтверджені банком інтервали, за зростанням."""
        with self._db() as db:
            return _coverage(db, account)

    def oldest_hold(self, account: str, since: int) -> int | None:
        """Час найстарішого холду, що ще може провестися, не старішого за since."""
        with self._db() as db:
            rows = db.execute(
                "SELECT time, record FROM transactions "
                "WHERE account = ? AND hold AND time >= ? ORDER BY time",
                (account, since),
            )
            return next((t for t, r in rows if not is_cancellation(json.loads(r))), None)

    # --------------------------------------------------------- акаунти

    def set_account(
        self, account: str, *, currency: int | None = None, iban: str | None = None
    ) -> None:
        """Запам'ятовує валюту й IBAN рахунку; None не затирає відоме."""
        with self._db(write=True) as db:
            db.execute(
                "INSERT INTO accounts (account, currency, iban) VALUES (?, ?, ?) "
                "ON CONFLICT (account) DO UPDATE SET "
                "currency = COALESCE(excluded.currency, currency), "
                "iban = COALESCE(excluded.iban, iban)",
                (account, currency, iban),
            )

    def account_currency(self, account: str) -> int | None:
        with self._db() as db:
            row = db.execute(
                "SELECT currency FROM accounts WHERE account = ?", (account,)
            ).fetchone()
        return row[0] if row else None

    def own_ibans(self) -> dict[str, str]:
        """{IBAN: акаунт} для рахунків власника."""
        with self._db() as db:
            return dict(db.execute(
                "SELECT iban, account FROM accounts WHERE iban IS NOT NULL"
            ).fetchall())

    def synced_to(self, account: str) -> int | None:
        with self._db() as db:
            row = db.execute(
                "SELECT synced_to FROM accounts WHERE account = ?", (account,)
            ).fetchone()
        return row[0] if row else None

    def mark_crawled(self, account: str, *, stop_reason: str, synced_to: int | None) -> None:
        """Фіксує успішний crawl; synced_to=None лишає попереднє значення."""
        with self._db(write=True) as db:
            db.execute(
                "INSERT INTO accounts (account, last_crawl, stop_reason, synced_to) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (account) DO UPDATE SET "
                "last_crawl = excluded.last_crawl, stop_reason = excluded.stop_reason, "
                "synced_to = COALESCE(excluded.synced_to, synced_to)",
                (account, _utc_iso(), stop_reason, synced_to),
            )

    def iter_accounts(self) -> list[str]:
        """Акаунти, що мають записи або хоча б раз завантажені повністю."""
        with self._db() as db:
            return [row[0] for row in db.execute(
                "SELECT account FROM transactions "
                "UNION SELECT account FROM accounts WHERE last_crawl IS NOT NULL "
                "ORDER BY 1"
            )]

    def stats(self) -> dict[str, dict]:
        """По-акаунтова статистика для cache_status."""
        result = {}
        accounts = self.iter_accounts()
        with self._db() as db:
            for account in accounts:
                count, oldest, newest = db.execute(
                    "SELECT COUNT(*), MIN(time), MAX(time) FROM transactions "
                    "WHERE account = ?", (account,)
                ).fetchone()
                currency, last_crawl, stop_reason, synced_to = db.execute(
                    "SELECT currency, last_crawl, stop_reason, synced_to "
                    "FROM accounts WHERE account = ?", (account,)
                ).fetchone() or (None,) * 4
                spans = _coverage(db, account)
                result[account] = {
                    "count": count, "oldest": oldest, "newest": newest,
                    "currencyCode": currency, "lastCrawl": last_crawl,
                    "stopReason": stop_reason, "syncedTo": synced_to,
                    "gaps": [
                        {"dateFrom": end, "dateTo": start}
                        for (_, end), (start, _) in zip(spans, spans[1:])
                    ],
                }
        return result

    # ------------------------------------------------ правила категорій

    def category_rules(self) -> dict[str, str]:
        """{шаблон у нижньому регістрі: категорія}."""
        with self._db() as db:
            return dict(db.execute(
                "SELECT pattern, category FROM category_rules ORDER BY pattern"
            ).fetchall())

    def set_category_rule(self, pattern: str, category: str | None) -> None:
        """Додає чи замінює правило; category=None — видаляє."""
        with self._db(write=True) as db:
            if category is None:
                db.execute("DELETE FROM category_rules WHERE pattern = ?", (pattern,))
            else:
                db.execute(
                    "INSERT OR REPLACE INTO category_rules VALUES (?, ?)",
                    (pattern, category),
                )

    # --------------------------------------------------------- курси

    def save_currency_rates(self, rates: list[dict]) -> None:
        with self._db(write=True) as db:
            db.execute("DELETE FROM currency_rates")
            db.execute(
                "INSERT INTO currency_rates VALUES (?, ?)", (_utc_iso(), json.dumps(rates))
            )

    def load_currency_rates(self) -> list[dict]:
        """Останній збережений знімок курсів (порожній список, якщо немає)."""
        with self._db() as db:
            row = db.execute("SELECT rates FROM currency_rates").fetchone()
        return json.loads(row[0]) if row else []

    def save_nbu_rates(self, currency: int, rates: dict[str, str]) -> None:
        """rates — {день YYYY-MM-DD: курс}."""
        with self._db(write=True) as db:
            db.executemany(
                "INSERT OR REPLACE INTO nbu_rates VALUES (?, ?, ?)",
                [(currency, day, rate) for day, rate in rates.items()],
            )

    def load_nbu_rates(self) -> list[tuple[int, str, str]]:
        """[(валюта, день, курс)]."""
        with self._db() as db:
            return db.execute("SELECT currency, day, rate FROM nbu_rates").fetchall()

    def nbu_span(self, currency: int) -> tuple[str | None, str | None]:
        """Перший і останній збережені дні курсу НБУ."""
        with self._db() as db:
            return db.execute(
                "SELECT MIN(day), MAX(day) FROM nbu_rates WHERE currency = ?", (currency,)
            ).fetchone()
