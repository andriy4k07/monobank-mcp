"""Генератор синтетических фикстур statement (запускается один раз при
создании репозитория; значения в тестзах захардкожены вручную отсюда)."""

import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.path.join(HERE, "fixtures")
NOW = 1766000000
DAY = 86400


def tx(tx_id, t, amount, description, mcc, currency=980, balance=123456, hold=False):
    return {
        "id": tx_id,
        "time": t,
        "description": description,
        "mcc": mcc,
        "originalMcc": mcc,
        "amount": amount,
        "operationAmount": amount,
        "currencyCode": currency,
        "commissionRate": 0,
        "cashbackAmount": 0,
        "balance": balance,
        "hold": hold,
    }


uah = [
    tx("tx-001", NOW - 2 * DAY, 5000000, "Зарахування зарплатні: ТОВ Приклад", 6012),
    tx("tx-002", NOW - 1 * DAY, -250000, "Магазин Приклад", 5411),
    tx("tx-003", NOW - 1 * DAY - 3600, -15000, "Кафе Приклад", 5812),
    tx("tx-004", NOW - 3 * DAY, -100000, "Shell АЗС", 5541),
    tx("tx-005", NOW - 4 * DAY, -50000, "Rozetka онлайн", 5732),
    tx("tx-006", NOW - 5 * DAY, -20000, "Готівка ATM", 6011),
]
# 24 филера: -(idx*1000) коп., MCC 4829, дні -8..-31.
for idx in range(1, 25):
    uah.append(
        tx(
            f"tx-{10 + idx:03d}",
            NOW - (7 + idx) * DAY,
            -(idx * 1000),
            "Переказ: Іван П.",
            4829,
        )
    )

usd = [
    tx("usd-001", NOW - 2 * DAY, 10000, "Клієнт: Firm Example", 6012, currency=840, balance=10000),
    tx("usd-002", NOW - 3 * DAY, -5000, "Steam", 5734, currency=840, balance=5000),
    tx("usd-003", NOW - 10 * DAY, -1000, "Netflix", 5815, currency=840, balance=4000),
    tx("usd-004", NOW - 20 * DAY, 2500, "Повернення: Steam", 5734, currency=840, balance=6500),
]

# 10 записів для теста межі page_limit (у тестах page_limit=10).
big = [
    tx(f"big-{idx:03d}", NOW - (2 + idx) * DAY, -(idx * 1111), "Тест великого вікна", 5411)
    for idx in range(1, 11)
]

cursor = [
    {"account": "acct-uah-01", "balance": 123456, "oldest": uah[-1]},
    {"account": "acct-usd-02", "balance": 10000, "oldest": usd[-1]},
    {"account": "acct-big-01", "balance": 5000, "oldest": big[-1]},
]

files = {
    "statement-acct-uah-01-fixture.json": uah,
    "statement-acct-usd-02-fixture.json": usd,
    "statement-acct-big-01-fixture.json": big,
    "statement-jar-01-fixture.json": [],
    "transactions-cursor.json": cursor,
}
for name, payload in files.items():
    with open(os.path.join(FIX, name), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print("wrote", name, len(payload))

# Контрольные суммы для ручного сверения в тестах (UAH, курс USD=41.5):
out = sum(t["amount"] for t in uah if t["amount"] < 0)
inn = sum(t["amount"] for t in uah if t["amount"] > 0)
print("UAH totalOut kop:", out, "->", out / 100)
print("UAH totalIn kop:", inn, "->", inn / 100)
usd_out = sum(t["amount"] for t in usd if t["amount"] < 0)
usd_in = sum(t["amount"] for t in usd if t["amount"] > 0)
print("USD out units:", usd_out / 100, "in units:", usd_in / 100)
print("all-time totalOut UAH:", out / 100 + usd_out / 100 * 41.5)
print("all-time totalIn UAH:", inn / 100 + usd_in / 100 * 41.5)
recent = [t for t in uah if t["time"] >= NOW - 6 * DAY]
print("since 6d UAH out:", sum(t["amount"] for t in recent if t["amount"] < 0) / 100)
