"""Кешовані транзакції, підготовлені до аналітики: категорія за правилами
користувача та ознака переказу між власними рахунками."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from monobank_mcp.cache import CacheStore
from monobank_mcp.mcc import mcc_label

DAY = 86400

# MCC, під якими банк проводить перекази (а не покупки).
TRANSFER_MCC = frozenset({4829, 6012, 6536, 6537, 6538})
# Дві половини переказу між своїми рахунками проводяться майже одночасно...
PAIR_SECONDS = 120
# ...а коли є IBAN власного рахунку (виписка ФОП), збіг надійний і за добу.
IBAN_PAIR_SECONDS = DAY


@dataclass(slots=True)
class Entry:
    account: str
    currency: int | None
    record: dict
    category: str
    own_transfer: bool


def categorize(record: dict, rules: dict[str, str]) -> str:
    """Категорія: найдовше правило, що входить в опис, інакше — за MCC."""
    text = str(record.get("description") or "").casefold()
    matched = max((p for p in rules if p in text), key=len, default=None)
    return rules[matched] if matched else mcc_label(record.get("mcc"))


def _money_keys(record: dict, currency: int | None) -> set[tuple[int, int]]:
    """Суми, за якими впізнається друга половина: у валюті рахунку та операції."""
    pairs = (
        (currency, record.get("amount")),
        (record.get("currencyCode"), record.get("operationAmount")),
    )
    return {(c, abs(a)) for c, a in pairs if c is not None and isinstance(a, int)}


def find_own_transfers(
    store: CacheStore, since: int | None = None, until: int | None = None
) -> set[tuple[str, str]]:
    """{(акаунт, id)} переказів між власними рахунками.

    Переказ — списання й зарахування однакової суми на різних рахунках кешу:
    обидва з MCC переказу й майже одночасні або пов'язані IBAN-ом власника.
    Якщо другого рахунку немає в кеші, без IBAN переказ не впізнати.
    """
    ibans = store.own_ibans()
    lo = None if since is None else since - DAY
    hi = None if until is None else until + DAY
    own: set[tuple[str, str]] = set()
    debits = []
    credits = defaultdict(list)
    for account in store.iter_accounts():
        currency = store.account_currency(account)
        for record in store.load_account(account, lo, hi):
            amount = record.get("amount")
            if not isinstance(amount, int) or not amount:
                continue
            target = ibans.get(record.get("counterIban"))
            if target == account:
                target = None
            if target is not None:
                own.add((account, str(record["id"])))
            side = (account, str(record["id"]), record["time"], record.get("mcc"), target)
            keys = _money_keys(record, currency)
            if amount < 0:
                debits.append((side, keys))
            else:
                for key in keys:
                    credits[key].append(side)

    used = set()
    for (account, tx_id, ts, mcc, target), keys in sorted(debits, key=lambda d: d[0][2]):
        best = None
        for other in {c for key in keys for c in credits.get(key, ())}:
            other_account, other_id, other_ts, other_mcc, other_target = other
            if other_account == account or (other_account, other_id) in used:
                continue
            gap = abs(other_ts - ts)
            linked = target == other_account or other_target == account
            transfers = mcc in TRANSFER_MCC and other_mcc in TRANSFER_MCC
            if gap <= (IBAN_PAIR_SECONDS if linked else PAIR_SECONDS if transfers else -1):
                rank = (not linked, gap, other_account, other_id)
                best = rank if best is None else min(best, rank)
        if best is not None:
            used.add(best[2:])
            own.update({(account, tx_id), best[2:]})
    return own


def load_entries(
    store: CacheStore,
    accounts: list[str],
    since: int | None = None,
    until: int | None = None,
) -> list[Entry]:
    """Записи вибраних акаунтів за період із категорією та ознакою own_transfer."""
    rules = store.category_rules()
    own = find_own_transfers(store, since, until)
    entries = []
    for account in accounts:
        currency = store.account_currency(account)
        entries += [
            Entry(
                account, currency, record, categorize(record, rules),
                (account, str(record["id"])) in own,
            )
            for record in store.load_account(account, since, until)
        ]
    return entries
