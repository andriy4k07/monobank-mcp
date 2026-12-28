# Конфігурація

Усі змінні оточення мають префікс `MONOBANK_*`. Пріоритет: типові значення < змінні оточення. CLI-прапорів сервер не має — транспорт один, stdio.

## Токен

| Змінна | Типово | Опис |
|--------|--------|------|
| `MONOBANK_API_KEY` | — | Персональний токен (44 символи) з кабінету [api.monobank.ua](https://api.monobank.ua/). Надсилається у заголовку `X-Token` |
| `MONOBANK_PERSONAL_API` | — | Старіша назва того ж токена (зворотна сумісність), також приймається варіант `MONOBANK_PERSONAL_API_FILE`. Задавайте щось одне з `MONOBANK_API_KEY` |
| `MONOBANK_API_KEY_FILE` | — | Шлях до файлу з токеном (Docker secrets): `/run/secrets/monobank_token`. Замінює `MONOBANK_API_KEY`; з файла зрізаються кінцеві переводи рядка |

Без токена сервер не стартує: `monobank-mcp` відразу завершується зрозумілою помилкою `Configuration error: ...`. `get_currency_rates` — публічний ендпоінт на боці банку, але для запуску сервера все одно потрібен токен, крім fixture-режиму (`MONOBANK_FIXTURES_DIR`): з ним токен не потрібен узагалі.

## Мережа й ліміти

| Змінна | Типово | Опис |
|--------|--------|------|
| `MONOBANK_BASE_URL` | `https://api.monobank.ua` | Базова адреса API |
| `MONOBANK_TIMEOUT` | `20` | Таймаут одного запиту до банку, с |
| `MONOBANK_REQUEST_INTERVAL` | `0.5` | Крок спільного token bucket, с. Типово дає ~2 запити/с на всі інструменти |

На HTTP 429 сервер додатково вмикає експоненційну паузу й поважає `Retry-After`. Ліміти самого банку (період, записи, частота) — у [monobank-api-notes.md](monobank-api-notes.md).

## Краулер

| Змінна | Типово | Опис |
|--------|--------|------|
| `MONOBANK_EMPTY_STOP` | `12` | Після стількох поспіль порожніх вікон `crawl_transactions` зупиняється на цьому рахунку |

Поведінка краулера: 31-денні вікна (жорстка межа банку — 31 доба + 1 година на виклик), 7-денні зрізи, коли вікно влучило в ліміт записів (офіційна стеля сторінки — «не більше 500»; `possiblyTruncated` позначається при `len >= MONOBANK_PAGE_LIMIT`, типово 500), знедуплювання за `id`, чекпоінт на рахунок у кеш-каталозі.

## Приватність

| Змінна | Типово | Опис |
|--------|--------|------|
| `MONOBANK_MASK_PII` | `true` | Маскування ПДн у результатах: у `get_client_info` IBAN — частково замаскований. `webHookUrl` і `permissions` не повертаються ніколи, навіть при `false` |

## Шляхи

| Змінна | Типово | Опис |
|--------|--------|------|
| `MONOBANK_CACHE_DIR` | `~/.cache/monobank-mcp` | Дисковий кеш виписок, чекпоінти краулера, `server.log` (шлях поважає `XDG_CACHE_HOME`) |
| `MONOBANK_EXPORT_DIR` | `<MONOBANK_CACHE_DIR>/exports` | Каталог `export_cache`. Запис можливий лише всередині нього; каталог створюється автоматично, вихід за межі (path traversal) відхиляється |
| `MONOBANK_FIXTURES_DIR` | — | Каталог заготовлених відповідей банку. Якщо задано — сервер відтворює їх замість реальних запитів: офлайн-демо й тести без токена |

## Приклад `.env`

Готовий шаблон — [.env.example](../.env.example). Для Docker токен краще тримати в secret-файлі:

```yaml
environment:
  MONOBANK_API_KEY_FILE: /run/secrets/monobank_token
volumes:
  - ~/.cache/monobank-mcp:/root/.cache/monobank-mcp
secrets:
  monobank_token:
    file: ~/.config/monobank/token
```
