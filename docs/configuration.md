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
| `MONOBANK_BASE_URL` | `https://api.monobank.ua` | Базова адреса API; лише `https://` (крім localhost) |
| `MONOBANK_TIMEOUT` | `20` | Таймаут одного запиту до банку, с; більше 0 |
| `MONOBANK_REQUEST_INTERVAL` | `1.0` | Крок спільного token bucket, с. Типово ~1 запит/с на всі інструменти; `0` вимикає паузу. Для тривалого добору історії — `3.0` |

На HTTP 429 сервер додатково вмикає експоненційну паузу (без `Retry-After` — від 5 до 60 с) й поважає `Retry-After`. Після двох поспіль 429 крок bucket подвоюється (стеля 10 с), а фінальна відмова `RATE_LIMITED` вмикає глобальну паузу 300 с для всіх наступних запитів процесу. Некоректні числа ігноруються — діє типове значення. Ліміти самого банку (період, записи, частота) — у [monobank-api-notes.md](monobank-api-notes.md).

## Краулер

| Змінна | Типово | Опис |
|--------|--------|------|
| `MONOBANK_EMPTY_STOP` | `12` | Після стількох поспіль порожніх вікон `crawl_transactions` зупиняється на цьому рахунку |
| `MONOBANK_FULL_EMPTY_STOP` | `24` | Стеля поспіль порожніх вікон для `full=true` без `since`: порожні вікна не ігноруються безмежно (не ~107 вікон до 2017-го), після стелі — `stopReason: empty_stop` |
| `MONOBANK_PAGE_LIMIT` | `500` | Скільки записів вважати повною сторінкою, яку треба дочитувати. Більше 500 (стеля банку) не застосовується |

Поведінку краулера описано в [architecture.md](architecture.md).

## Приватність

| Змінна | Типово | Опис |
|--------|--------|------|
| `MONOBANK_MASK_PII` | `true` | Маскування ПІБ та IBAN у `get_client_info`. Вимкнути може лише ця змінна, не модель. `webHookUrl` і `permissions` не повертаються ніколи, навіть при `false` |

## Шляхи

| Змінна | Типово | Опис |
|--------|--------|------|
| `MONOBANK_CACHE_DIR` | `~/.cache/monobank-mcp` | Дисковий кеш виписок, чекпоінти краулера, `server.log` (шлях поважає `XDG_CACHE_HOME`). У fixture-режимі типово `~/.cache/monobank-mcp-fixtures`. Для кожного токена — окремий каталог |
| `MONOBANK_EXPORT_DIR` | `<MONOBANK_CACHE_DIR>/exports` | Каталог `export_cache`. Запис можливий лише всередині нього; каталог створюється автоматично, вихід за межі (path traversal) відхиляється |
| `MONOBANK_FIXTURES_DIR` | — | Каталог заготовлених відповідей банку. Якщо задано — сервер відтворює їх замість реальних запитів: офлайн-демо й тести без токена |

## Приклад `.env`

Готовий шаблон — [.env.example](../.env.example). Сам сервер файл `.env` не читає — лише змінні оточення: передайте їх у блоці `env` MCP-клієнта, через `env_file` Docker Compose або `set -a; . ./.env; set +a` у shell. Для Docker токен краще тримати в secret-файлі:

```yaml
environment:
  MONOBANK_API_KEY_FILE: /run/secrets/monobank_token
volumes:
  - ~/.cache/monobank-mcp:/root/.cache/monobank-mcp
secrets:
  monobank_token:
    file: ~/.config/monobank/token
```
