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
    transfer: str | None  # "iban", "pair", "possible" або None

    @property
    def own_transfer(self) -> bool:
        """Лише впевнені збіги; "possible" лишається витратою/надходженням."""
        return self.transfer in ("iban", "pair")


def categorize(record: dict, rules: dict[str, str]) -> str:
    """Категорія: найдовше правило, що входить в опис, інакше — за MCC."""
    text = str(record.get("description") or "").casefold()
    matched = max((p for p in rules if p in text), key=len, default=None)
    return rules[matched] if matched else mcc_label(record.get("mcc"))


def is_refund(record: dict) -> bool:
    """Скасування чи повернення покупки, а не дохід.

    Банк позначає скасування в описі; інакше зарахування з MCC магазину — це
    повернення. Фінансові MCC (перекази, готівка, 6xxx) і виграші — дохід.
    """
    if (record.get("amount") or 0) <= 0:
        return False
    if str(record.get("description") or "").strip().casefold().startswith("скасування"):
        return True
    mcc = record.get("mcc")
    # Банк дає лише цілі MCC; сміття в полі (рядок, bool, float) — не MCC:
    # не повернення й не TypeError в аналітиці (F6).
    if not isinstance(mcc, int) or isinstance(mcc, bool) or not mcc:
        return False
    return mcc not in TRANSFER_MCC and not 6000 <= mcc <= 6999 and mcc != 7995


def _money_keys(record: dict, currency: int | None) -> set[tuple[int, int]]:
    """Суми, за якими впізнається друга половина: у валюті рахунку та операції."""
    pairs = (
        (currency, record.get("amount")),
        (record.get("currencyCode"), record.get("operationAmount")),
    )
    return {(c, abs(a)) for c, a in pairs if c is not None and isinstance(a, int)}


def find_own_transfers(
    store: CacheStore, since: int | None = None, until: int | None = None
) -> dict[tuple[str, str], str]:
    """{(акаунт, id): причина} переказів між власними рахунками.

    Переказ — списання й зарахування однакової суми на різних рахунках кешу.
    "iban" — IBAN власного рахунку в записі або в його пари; "pair" — обидва
    з MCC переказу й майже одночасні; "possible" — обидва з MCC переказу без
    IBAN, але в межах доби: користувач має підтвердити.
    Якщо другого рахунку немає в кеші, без IBAN переказ не впізнати.
    """
    ibans = store.own_ibans()
    lo = None if since is None else since - DAY
    hi = None if until is None else until + DAY
    own: dict[tuple[str, str], str] = {}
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
                own[account, str(record["id"])] = "iban"
            side = (account, str(record["id"]), record["time"], record.get("mcc"), target)
            keys = _money_keys(record, currency)
            if amount < 0:
                debits.append((side, keys))
            else:
                for key in keys:
                    credits[key].append(side)
    debits.sort(key=lambda d: d[0][2])

    used = set()
    # Спершу всі впевнені пари, щоб сумнівна не забрала чужу половину.
    for possible in (False, True):
        for (account, tx_id, ts, mcc, target), keys in debits:
            if possible and (account, tx_id) in own:
                continue
            best = None
            for other in {c for key in keys for c in credits.get(key, ())}:
                other_account, other_id, other_ts, other_mcc, other_target = other
                partner = (other_account, other_id)
                if other_account == account or partner in used:
                    continue
                gap = abs(other_ts - ts)
                linked = target == other_account or other_target == account
                transfers = mcc in TRANSFER_MCC and other_mcc in TRANSFER_MCC
                if possible:
                    matched = transfers and partner not in own and gap <= DAY
                else:
                    matched = (
                        linked and gap <= IBAN_PAIR_SECONDS
                        or transfers and gap <= PAIR_SECONDS
                    )
                if matched:
                    rank = (not linked, gap, other_account, other_id)
                    best = rank if best is None else min(best, rank)
            if best is not None:
                partner = best[2:]
                used.add(partner)
                reason = "possible" if possible else "pair" if best[0] else "iban"
                for side_key in ((account, tx_id), partner):
                    if own.get(side_key) != "iban":
                        own[side_key] = reason
    return own


def load_entries(
    store: CacheStore,
    accounts: list[str],
    since: int | None = None,
    until: int | None = None,
) -> list[Entry]:
    """Записи вибраних акаунтів за період із категорією та причиною переказу."""
    rules = store.category_rules()
    own = find_own_transfers(store, since, until)
    entries = []
    for account in accounts:
        currency = store.account_currency(account)
        entries += [
            Entry(
                account, currency, record, categorize(record, rules),
                own.get((account, str(record["id"]))),
            )
            for record in store.load_account(account, since, until)
        ]
    return entries
