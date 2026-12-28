"""Місце сховища виписок: JSON-файл на акаунт + meta.json.

Записи атомарні (tmp + os.replace), дедуплікація за id, checkpoint після
кожного акаунта під час crawl. Дані належать тільки власнику: umask 0o077
ставиться в __main__, файли пишуться з 0600 через tmp-файл у тому ж каталозі.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

ACCOUNTS_SUBDIR = "accounts"
META_NAME = "meta.json"
CURRENCY_NAME = "currency-snapshot.json"


def _atomic_write(path: str, payload) -> None:
    """Запис tmp+rename: читач ніколи не бачить напіл записаний файл."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _load_json(path: str):
    """JSON з файла кешу; None — файла немає або він пошкоджений.

    Пошкоджений файл відкладається як <path>.bad: інакше наступний запис
    мовчки затер би його порожніми даними.
    """
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except OSError:
        return None
    except ValueError:
        logger.warning("corrupted cache file set aside: %s.bad", os.path.basename(path))
        os.replace(path, f"{path}.bad")
        return None


def _utc_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class CacheStore:
    """Просте файлов сховище транзакцій, кешованих crawler'ом."""

    def __init__(self, cache_dir: str) -> None:
        self.cache_dir = cache_dir
        self.accounts_dir = os.path.join(cache_dir, ACCOUNTS_SUBDIR)
        self.meta_path = os.path.join(cache_dir, META_NAME)

    # ------------------------------------------------------------- meta

    def _load_meta(self) -> dict:
        meta = _load_json(self.meta_path)
        if not isinstance(meta, dict):
            return {"accounts": {}}
        meta.setdefault("accounts", {})
        return meta

    def _save_meta(self, meta: dict) -> None:
        meta["updated"] = _utc_iso()
        _atomic_write(self.meta_path, meta)

    # --------------------------------------------------------- акаунти

    def account_path(self, account: str) -> str:
        return os.path.join(self.accounts_dir, f"{account}.json")

    def load_account(self, account: str) -> list[dict]:
        """Список збережених записів акаунта (порожній, якщо кешу немає)."""
        data = _load_json(self.account_path(account))
        records = data.get("records") if isinstance(data, dict) else None
        return records if isinstance(records, list) else []

    def save_records(self, account: str, records: list[dict]) -> None:
        """Checkpoint: повна перечитка-перезапис файла акаунта."""
        _atomic_write(
            self.account_path(account),
            {"account": account, "records": records, "savedAt": _utc_iso()},
        )

    def add_records(
        self,
        account: str,
        items: list[dict],
        *,
        window: tuple[int, int] | None = None,
    ) -> int:
        """Upsert за id (свіжа відповідь банку важливіша); повертає число нових.

        window — період, за який items є повною відповіддю банку: кешовані
        холди всередині нього, яких у відповіді вже немає (скасовані або
        проведені під іншим id), прибираються, щоб не рахувати їх двічі.
        """
        existing = self.load_account(account)
        fetched = {
            str(i["id"]): i for i in items if isinstance(i, dict) and i.get("id")
        }
        merged = {}
        for record in existing:
            key, ts = str(record.get("id")), record.get("time")
            stale_hold = (
                window is not None
                and record.get("hold")
                and key not in fetched
                and isinstance(ts, int)
                and window[0] < ts < window[1]
            )
            if not stale_hold:
                merged[key] = record
        added = len(fetched.keys() - merged.keys())
        merged.update(fetched)
        records = list(merged.values())
        if records != existing:
            self.save_records(account, records)
            meta = self._load_meta()
            entry = meta["accounts"].setdefault(account, {})
            times = [r["time"] for r in records if isinstance(r.get("time"), int)]
            entry["count"] = len(records)
            entry["oldest"] = min(times, default=None)
            entry["newest"] = max(times, default=None)
            self._save_meta(meta)
        return added

    def set_account_currency(self, account: str, currency_code: int) -> None:
        """Запам'ятовує валюту акаунта (980/840/978) для конвертацій у read_cache."""
        meta = self._load_meta()
        meta["accounts"].setdefault(account, {})["currencyCode"] = currency_code
        self._save_meta(meta)

    def account_currency(self, account: str) -> int | None:
        """Валюта акаунта зі збереженої мети (None, якщо невідома)."""
        entry = self._load_meta()["accounts"].get(account) or {}
        code = entry.get("currencyCode")
        return code if isinstance(code, int) else None

    def mark_crawled(
        self,
        account: str,
        *,
        count: int,
        oldest: int | None,
        newest: int | None,
        stop_reason: str,
    ) -> None:
        """Фіксує в meta.json результат crawl-у акаунта (checkpoint)."""
        meta = self._load_meta()
        entry = meta["accounts"].setdefault(
            account,
            {"count": 0, "oldest": None, "newest": None},
        )
        entry["count"] = count
        entry["oldest"] = oldest
        entry["newest"] = newest
        entry["lastCrawl"] = _utc_iso()
        entry["stopReason"] = stop_reason
        self._save_meta(meta)

    def iter_accounts(self) -> list[str]:
        """Ідентифікатори акаунтів із записами в кеші."""
        try:
            names = os.listdir(self.accounts_dir)
        except OSError:
            return []
        return sorted(n[: -len(".json")] for n in names if n.endswith(".json"))

    def stats(self) -> dict:
        """По-акаунтова статистика для cache_status."""
        meta = self._load_meta()
        accounts: dict[str, dict] = {}
        for account in self.iter_accounts():
            entry = dict(meta["accounts"].get(account, {}))
            records = self.load_account(account)
            times = [r.get("time") for r in records if isinstance(r.get("time"), int)]
            entry["count"] = len(records)
            entry["oldest"] = min(times) if times else entry.get("oldest")
            entry["newest"] = max(times) if times else entry.get("newest")
            accounts[account] = entry
        return {
            "cacheDir": self.cache_dir,
            "accounts": accounts,
            "updated": meta.get("updated"),
        }

    # --------------------------------------------------------- курси

    def save_currency_rates(self, rates: list[dict]) -> None:
        _atomic_write(
            os.path.join(self.cache_dir, CURRENCY_NAME),
            {"fetchedAt": _utc_iso(), "rates": rates},
        )

    def load_currency_rates(self) -> list[dict]:
        """Останній збережений знімок курсів (порожній список, якщо немає)."""
        data = _load_json(os.path.join(self.cache_dir, CURRENCY_NAME))
        rates = data.get("rates") if isinstance(data, dict) else None
        return rates if isinstance(rates, list) else []
